"""离线逆向：没有网络、也没有现成实现时，LAser 自己还能走到哪一步。

这个模块**不联网、不执行目标程序**，只读字节。它回答三个问题：

1. 现在我能不能自己往下做？（认得出来 / 切得开 / 推得出记录长度）
2. 我能确定到什么程度？（给偏移、块数、步长、往返比例，全部可核对）
3. 还差什么、要用户给什么？（**具体到"再导一份条数不同的"**，不是"数据不够"）

一条必须守住的边界：**结构 ≠ 语义**。
"偏移 8 处是个 f32、跨样本都落在 -90~90" 是结构，能自己推；
"这个 f32 叫纬度" 是语义，只能由人（或原程序界面）给。
把猜的语义说成确定的，比说"不知道"害人得多。
"""
from __future__ import annotations

from pathlib import Path

from . import formats, identify, tlv

# 离线能做的四类事。写在返回里，让用户知道"不联网也能干什么"。
CAPABILITIES = [
    "认出已知格式 / 容器，以及容器里套着什么（zip→xlsx、ncm→mp3）",
    "自动切分「块 + 记录」结构（[tag][len][payload] + [id][type][len][value]），单份文件即可",
    "从 2 份以上条数不同的样本推定长记录：头长度、记录步长、字段边界、crc32、逐字节往返",
    "给字段的形态证据：取值范围、基数、单调性、像不像时间戳/经纬度/枚举",
]

LIMITS = [
    "只看静态结构，不执行目标程序；没有反编译器，所以拿不到「这段代码在干什么」",
    "定长记录至少要 2 份**条数不同**的样本；只有 1 份时连步长都推不出来",
    "变长记录（TLV 之外的长度前缀/分隔符/索引表）目前不自动推",
    "压缩或加密（熵接近 8）只能拆到容器层，密钥必须从程序侧或人那里来",
    "字段的**语义**（叫什么、单位是什么）不会凭空得出，只能给形态证据",
]

_TEXT_SUFFIX = {".csv", ".tsv", ".txt", ".md", ".json", ".xml", ".yaml", ".yml",
                ".log", ".ini", ".html", ".htm", ".lua", ".js"}


def _sig(info: dict) -> tuple:
    """把"同一个格式"的文件归成一组。

    已认出来的按 kind；认不出来的按「扩展名 + 开头 4 字节」——
    同一软件导出的文件，这几个字节通常是它自己的特征码。
    """
    head = bytes.fromhex((info.get("magic_hex") or "").replace(" ", ""))[:4]
    if info.get("kind"):
        return ("kind", info["kind"], info.get("ext") or "")
    return ("prefix", head.hex(), info.get("ext") or "")


def _ask(need: str, why: str, how: str, unlocks: str, priority: int = 2) -> dict:
    return {"need": need, "why": why, "how": how, "unlocks": unlocks,
            "priority": priority}


def _learn(paths: list[Path]) -> tuple[dict | None, dict | None]:
    """试着从这组样本推 spec。**不落盘**：体检不该往档案里塞草稿。"""
    try:
        got = formats.learn(paths, "_triage", save=False)
        # 自证失败时 learn 返回 {"error":...}，没有 stride/header/roundtrip；
        # 不能把它当成 fixed_record 放进 group，否则 verdict/_group_asks 会 KeyError。
        if got.get("error") or "stride" not in got:
            return None, {"code": "LEARN_FAILED",
                          "message": str(got.get("error") or "没有推出结构"), "hint": ""}
        return got, None
    except formats.FormatError as e:
        return None, {"code": e.code, "message": e.message, "hint": e.hint}
    except Exception as e:  # noqa: BLE001 —— 体检不能因为一份怪文件整个失败
        return None, {"code": "ERROR", "message": f"{type(e).__name__}: {e}", "hint": ""}


def _group_asks(group: dict, target: str, have_target_sample: bool) -> list[dict]:
    asks: list[dict] = []
    info = group["files"][0]
    n = len(group["files"])
    learned = group.get("fixed_record")
    err = group.get("learn_error") or {}
    # 不要叫 struct：这个模块将来一 import struct 就会被局部名遮蔽
    structure = group.get("structure")

    # ① 压缩 / 加密：给样本数量没用，先要"解开的东西"或程序侧信息
    if group.get("blocked") == "encrypted":
        asks.append(_ask(
            "一份解开过一层的内容（或它用的加密/压缩方式）",
            f"整体熵 {info['entropy']}，长度也不像定长记录 —— 这是压缩或加密后的字节，"
            f"靠样本差异推不出密钥",
            "能拿到明文导出（比如软件里的「导出 CSV/JSON」）最好；"
            "拿不到就告诉我它用的算法/密钥，或把程序里处理这个文件的那段指给我",
            "容器里面的真实结构；在此之前只能做到「认出是加密容器」",
            priority=1))
        return asks

    # ② 纯文本：别按二进制拆
    if group.get("text"):
        asks.append(_ask(
            "这文件是给哪个程序用的、按什么分隔",
            "可打印率超过 95%，它是文本，不是二进制；文本的关键是分隔符和编码",
            "把文件开头几行贴给我，或告诉我用什么软件打开它",
            "按列/按行解析，通常一分钟内就能转成表格",
            priority=2))
        return asks

    # ③ 扩展名撞了但内容不符：先让人确认是不是同一种格式
    if group.get("ext_conflict"):
        asks.append(_ask(
            "确认这份文件和已登记的那个格式是不是同一种东西",
            group["ext_conflict"] + "。按扩展名硬套会用错解析器，比不解析更糟",
            "看一下两个文件是不是同一个软件/设备导出的；或者把软件名告我",
            "决定是复用已有处理器，还是当成一个全新格式重新推",
            priority=1))

    # ④ 已有处理器：什么都不用要，直接用
    if group.get("known", {}).get("handler"):
        return asks

    # ⑤ 切得开（块 + 记录）
    if structure:
        asks.append(_ask(
            "这些字段在软件界面上分别叫什么（有截图/菜单名更好）",
            f"结构能自己切：{structure['blocks']} 个块、{structure['records']} 条记录、"
            f"头 {structure['start']} 字节；但每条记录里的数值代表什么，字节里没有写",
            "对着软件的参数页念一遍，或者告诉我这是哪个设备的什么配置",
            "把「偏移 12 的 u32」变成「音量」这类可读字段，转出来的文件才能被人看懂",
            priority=2))
        if n < 2:
            asks.append(_ask(
                "同一软件再导一份文件（内容不同即可）",
                "只有 1 份时，切分方式可能是巧合；第二份能证明这套边界是稳定的",
                "随便改一个设置再导出一次，越小越好",
                "确认块/记录布局不是这一份文件的偶然",
                priority=3))
        return asks

    # ⑥ 定长记录推出来了
    if learned:
        rt = learned.get("roundtrip", 0)
        if rt >= 0.999:
            asks.append(_ask(
                "这些字段在软件界面上分别叫什么（或告诉我这是哪个软件）",
                f"长度能自己推：每条 {learned['stride']} 字节、头 {learned['header']} 字节，"
                f"解→编逐字节一致；但字段名只能是偏移量（f4 = 偏移 4 的浮点）",
                "对着界面念一遍参数名，或者把软件名/型号告诉我",
                "可读的字段名和单位，转换结果才能直接用",
                priority=2))
        else:
            bad = learned.get("first_bad_offset")
            asks.append(_ask(
                "再补一份样本，最好只改一个字段",
                f"推出来的布局编回去只有 {rt * 100:.1f}% 字节一致"
                + (f"，第一处对不上在偏移 {bad}" if bad is not None else "")
                + "，说明有字段被读错或漏掉",
                "在原软件里只改一个数值再导出，两份文件的差异就是那个字段",
                "定位到读错的字段，把往返补到 100%",
                priority=1))
        return asks

    # ⑦ 推不出来：按错误码给**对应**的要求，不要笼统说"多给点数据"
    code = err.get("code")
    if code == "NEED_SAMPLES" or n < 2:
        asks.append(_ask(
            "同一格式再来一份文件，**记录条数要和这份不同**",
            f"现在只有 {n} 份。定长记录靠「文件大小差 ÷ 条数差」求步长，单份文件只能看到总长度",
            "在原软件里加一条/删一条记录再导出；只改内容不改条数没用",
            "记录步长、头长度、字段边界 —— 这是后面所有推断的前提",
            priority=1))
    elif code == "SAME_SIZE":
        asks.append(_ask(
            "两份**条数不同**的同格式文件",
            "手上几份大小完全一样，长度差是 0，推不出步长",
            "导出 5 条一份、8 条一份，两份就够",
            "记录步长与头长度",
            priority=1))
    elif code in ("BAD_STRIDE", "BAD_HEADER"):
        asks.append(_ask(
            "一份**只有 1~2 条记录**的同格式文件",
            "现有样本的长度差算不出合理的记录长度（步长不在 2~4096 字节之间，"
            "或找不到能整除的头长度）",
            "在原软件里只留一条数据导出，越短越好",
            "把「头 + N 条记录」拆开，确定头长度",
            priority=1))
    else:
        asks.append(_ask(
            "这个文件是哪个软件/设备产生的、里面大概装什么",
            "没有已知特征，长度差也推不出定长记录，块/记录切分同样没成功",
            "给我软件名和一句话说明（比如「录音笔的工程文件，含多条音频片段」）",
            "决定往哪个方向试：定长记录、变长记录、还是容器",
            priority=1))

    # ⑧ 要转成另一个私有格式：没有目标样本，单位换算只能猜
    if target and not have_target_sample:
        asks.append(_ask(
            f"用目标格式（{target}）导出一份**同一批数据**，一条记录也行",
            "两个软件的字段名往往对不上。有了同批数据，就能靠「逐值相等」配对字段，"
            "并反推单位换算（元→分 ×100、秒→毫秒 ×1000）",
            "在目标软件里手工录一条同样的数据再导出",
            "字段映射的置信度从「猜」变成「几乎铁证」，并自动算出换算倍数",
            priority=1))
    return asks


def triage(paths: list[Path | str], goal: str = "", target: str = "",
           target_paths: list[Path | str] | None = None) -> dict:
    """离线体检：能做什么、做到什么程度、还缺什么。

    `target_paths` 是目标格式的样本（同一批数据由另一个软件导出）。
    给了它才谈得上"单位换算"和"对真值核验"；没给就只能自证。
    """
    files: list[dict] = []
    bad: list[str] = []
    for raw in paths or []:
        p = Path(raw)
        try:
            files.append(identify.identify(p))
        except Exception as e:  # noqa: BLE001
            bad.append(f"{p.name}：{type(e).__name__}")
    if not files:
        return {"ok": False, "error": "没有可读的文件", "files": [], "groups": [],
                "asks": [], "can_do_now": [], "bad": bad,
                "capabilities": CAPABILITIES, "limits": LIMITS}

    have_target_sample = bool(target_paths)
    groups: list[dict] = []
    seen: dict[tuple, dict] = {}
    for info in files:
        key = _sig(info)
        g = seen.get(key)
        if g is None:
            g = {"signature": " / ".join(x for x in key[1:] if x) or "unknown",
                 "files": [], "paths": []}
            seen[key] = g
            groups.append(g)
        g["files"].append(info)
        g["paths"].append(Path(info["path"]))

    # 内置处理器只登记一次：以前藏在 _known 里，N 个分组就重扫 N 遍 spec 目录
    try:
        from . import format_kb

        format_kb.ensure_builtins()
    except Exception:  # noqa: BLE001 —— 档案库坏了不该让体检失败
        pass

    for g in groups:
        info = g["files"][0]
        first = g["paths"][0]
        g["known"], g["ext_conflict"] = _known(info)
        g["text"] = (info["printable"] > 0.95 and info["entropy"] < 7.0) or \
            (info["ext"] in _TEXT_SUFFIX and info["entropy"] < 7.0)
        g["blocked"] = ""
        if (info["entropy"] >= 7.6 and not g["text"]
                and info["kind"] not in identify.COMPRESSED_KINDS):
            g["blocked"] = "encrypted"

        g["structure"] = None
        g["fixed_record"] = None
        g["learn_error"] = None
        if not g["known"].get("handler") and not g["text"] and not g["blocked"]:
            det = None
            blob = b""
            try:
                # 上限跟 tlv 自己的一致；先按它判，别把 8MB 读进来再被拒
                if info["size"] <= tlv.MAX_BYTES:
                    blob = first.read_bytes()
                    det = tlv.detect(blob)
            except Exception:  # noqa: BLE001 —— 文件被占用/删除只影响这一项
                det, blob = None, b""
            if det:
                try:
                    # build/比较也在保护里：文件在体检过程中被删掉过（Windows 上很常见）
                    roundtrip = tlv.build(det) == blob
                except Exception:  # noqa: BLE001
                    roundtrip = False
                g["structure"] = {"blocks": det["stats"]["blocks"],
                                  "records": det["stats"]["records"],
                                  "start": det["container"]["start"],
                                  "roundtrip": roundtrip,
                                  "types": sorted({r["kind"] for b in det["blocks"]
                                                   for r in b["records"]})}
            elif len(g["paths"]) >= 2:
                g["fixed_record"], g["learn_error"] = _learn(g["paths"])

        g["asks"] = _group_asks(g, target, have_target_sample)
        g["can_do_now"] = _can_do(g, target)

    # 合并 asks：同一句要求只出现一次，按优先级排
    merged: list[dict] = []
    for g in groups:
        for a in g["asks"]:
            key = (a["need"], a["unlocks"])
            if not any((x["need"], x["unlocks"]) == key for x in merged):
                merged.append(a)
    if target and not have_target_sample and not any(
            "同一批数据" in a["need"] for a in merged):
        merged.append(_ask(
            f"用目标格式（{target}）导出一份同一批数据，一条记录也行",
            "没有目标样本时，单位换算和字段映射都只能靠猜，转完也只能自证",
            "在目标软件里手工录一条同样的数据再导出",
            "字段映射与单位换算能落到证据上",
            priority=1))
    merged.sort(key=lambda a: a["priority"])

    can_do = []
    for g in groups:
        can_do.extend(g["can_do_now"])
    if target and have_target_sample:
        can_do.append("有目标样本：可以用 format_map 建映射、算换算、并与真值逐值核对")

    return {
        "ok": True,
        "goal": str(goal or ""),
        "files": files,
        "groups": groups,
        "asks": merged,
        "can_do_now": list(dict.fromkeys(can_do)),
        "bad": bad,
        "target": target,
        "has_target_sample": have_target_sample,
        "capabilities": CAPABILITIES,
        "limits": LIMITS,
        "verdict": verdict({"groups": groups, "target": target,
                            "has_target_sample": have_target_sample}),
    }


def _known(info: dict) -> tuple[dict, str]:
    """查档案：这个格式是不是已经登记过（有处理器就什么都不用要）。

    扩展名只当**线索**，不当证据：`x.prst` 这个名字谁都能起，内容却可能完全不是
    Pocket Master 的预设。魔数对不上时不认，并且把"扩展名撞了但内容不符"说出来 ——
    这本身就是用户该确认的一件事。
    """
    head = bytes.fromhex((info.get("magic_hex") or "").replace(" ", ""))[:64]
    try:
        from . import format_kb

        # ensure_builtins 由 triage 在循环外调一次；这里每组都调一遍会重扫全部 spec
        rec = format_kb.match(prefix=head, ext="")
        if rec:
            return rec, ""
        by_ext = format_kb.match(prefix=b"", ext=info.get("ext") or "")
    except Exception:  # noqa: BLE001 —— 档案库坏了不该让体检失败
        return {}, ""
    if not by_ext:
        return {}, ""
    if not (by_ext.get("magic") or ""):
        return by_ext, ""       # 登记的格式本来就没有魔数，只能靠扩展名
    return {}, (f"扩展名 {info.get('ext')} 和已登记的 {by_ext['id']} 一样，"
                f"但开头不是它声明的特征（{by_ext.get('magic')}）")


def _can_do(group: dict, target: str) -> list[str]:
    out: list[str] = []
    info = group["files"][0]
    name = info["name"]
    handler = (group.get("known") or {}).get("handler") or {}
    if handler.get("module"):
        # "能解"和"能写回"是两件事：.ncm 只登记了 decode，写回去不可能。
        # 以前只要有 module 就说"可以直接转"，用户会以为能转成 ncm。
        if handler.get("encode"):
            out.append(f"{name}：档案里有处理器 {handler['module']}，可以解也可以写回")
        else:
            out.append(f"{name}：档案里有处理器 {handler['module']}，能解开取出内容"
                       f"（写不回这个格式）")
    elif handler.get("type") == "tlv":
        out.append(f"{name}：档案里有 TLV 布局，可以直接拆/编")
    elif handler.get("type") == "spec":
        out.append(f"{name}：档案里有定长 spec，可以直接读/写")
    if info.get("inner"):
        out.append(f"{name}：能解出内层 {str(info['base']).upper()}（用专用处理器）")
    if group.get("structure"):
        s = group["structure"]
        out.append(f"{name}：可切 {s['blocks']} 块 / {s['records']} 条记录"
                   + ("，往返一致" if s["roundtrip"] else "，但编回去不一致")
                   + " → format_tlv decode")
    if group.get("fixed_record"):
        r = group["fixed_record"]
        out.append(f"{name}：每条 {r['stride']} 字节、头 {r['header']} 字节、"
                   f"往返 {r['roundtrip'] * 100:.0f}% → 可存成 spec 后 format_convert")
    if group.get("text"):
        out.append(f"{name}：是文本，直接 read_text 就能看")
    if target and group.get("fixed_record"):
        out.append(f"{name}：可继续用 format_map 尝试转 {target}")
    return out


def verdict(result: dict) -> str:
    """一句话说清"现在到哪一步了"。"""
    groups = result.get("groups") or []
    if not groups:
        return "没有可读文件"
    done: list[str] = []
    blocked: list[str] = []
    for g in groups:
        name = g["files"][0]["name"]
        if (g.get("known") or {}).get("handler"):
            # "能解"和"能写回"是两件事：ncm 这类只登记了 decode，
            # 说成"可直接转"会让用户以为能转成它。
            if (g["known"]["handler"] or {}).get("encode"):
                done.append(f"{name} 已登记可直接转")
            else:
                done.append(f"{name} 已登记可解开（这个格式写不回去）")
        elif g.get("structure"):
            done.append(f"{name} 能自动切块（{g['structure']['blocks']} 块）")
        elif g.get("fixed_record"):
            done.append(f"{name} 推出定长记录 {g['fixed_record']['stride']} 字节"
                        f"、往返 {g['fixed_record']['roundtrip'] * 100:.0f}%")
        elif g.get("text"):
            done.append(f"{name} 是文本")
        elif g.get("blocked") == "encrypted":
            blocked.append(f"{name} 疑似压缩/加密")
        else:
            blocked.append(f"{name} 没推出结构")
    bits = []
    if done:
        bits.append("已确定：" + "；".join(done))
    if blocked:
        bits.append("卡住：" + "；".join(blocked))
    return "。".join(bits)


def summary(result: dict) -> str:
    """给用户看的一段话：**先说能做到哪，再列要什么**。"""
    if not result.get("ok"):
        return str(result.get("error") or "体检失败")
    lines = [result.get("verdict") or ""]
    asks = result.get("asks") or []
    if asks:
        lines.append("")
        lines.append(f"要继续下去，需要你提供 {len(asks)} 项：")
        for i, a in enumerate(asks, 1):
            lines.append(f"{i}. **{a['need']}**")
            lines.append(f"   为什么：{a['why']}")
            lines.append(f"   怎么给：{a['how']}")
    else:
        lines.append("")
        lines.append("不需要额外信息，现有文件已经够用。")
    return "\n".join(x for x in lines if x is not None)
