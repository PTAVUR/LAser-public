"""私有格式：认得出、解得开、转得走、还能从样本里学一个新的。

这是「格式转换」技能里唯一**不依赖第三方程序**的一块 —— 飞鼠那套负责通用格式互转，
这里负责它管不了的那一半：某个软件自己定义的二进制文件。

## 为什么是"适配器 + 路由"而不是一堆 if

每支持一个私有格式，就多一份 spec（`workspace/formats/<名字>.json`）。
spec 只声明结构（头怎么排、记录多长、字段什么类型、校验位在哪），不写代码；
转换时全部落到同一个**表格模型**上，于是：

    私有 A ──▶ 表格模型 ──▶ 私有 B        （同类变体，直接转）
                 │
                 ├──▶ csv / xlsx / json    （落通用格式）
                 └◀── csv / xlsx / json    （从通用格式写回去）

"两个私有格式是不是同一个通用格式的变体"不需要判断：能落到同一层就是直接转，
落不到就先走通用格式。路由会写在结果里，用户能看见它走了哪条路。

## 学出来的 spec 必须自证

`format_learn` 学完会立刻做一遍"解 → 编 → 逐字节比"，只有 100% 一致才敢说能用；
不是 100% 就如实报出第一个不一致的偏移。这一步不能省 —— 一个能解不能编的
spec，拿去转格式只会把用户的文件写坏。
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from app import formats, ncm, prst
from app.registry import Tool, ToolContext
from app.schemas import ToolResult


class KindsArgs(BaseModel):
    pass


class ProbeArgs(BaseModel):
    path: str = Field(description="文件路径（读区里的相对路径，或绝对路径）")


class ConvertArgs(BaseModel):
    source: str = Field(description="源文件路径")
    target: str = Field(description=(
        "目标：已登记的私有格式名（如 pfs2），或通用格式 csv / tsv / xlsx / json"))
    out: str = Field(default="", description="输出文件名；留空自动按目标格式起名")


class LearnArgs(BaseModel):
    paths: list[str] = Field(min_length=2, description="同一种格式的 2 份以上样本，最好条数不同")
    name: str = Field(description="给这个格式起个短名字（会成为 spec 文件名，如 pfs）")
    save: bool = Field(default=True, description="是否把学到的 spec 存进 workspace/formats")


def _read_path(ctx: ToolContext, raw: str) -> tuple[Path, str]:
    """读区里的文件。越界会抛 SandboxError —— 让用户自己决定要不要放开读区，
    不要在这里偷偷绕过。"""
    p = ctx.sandbox.resolve(str(raw).strip(), must_exist=True)
    return p, ctx.sandbox.rel(p)


def _read_small(p: Path, limit: int = 64 << 20) -> bytes:
    """整份读入前先看大小：2GB 的假 .prst 不能把内存打满。"""
    try:
        size = p.stat().st_size
    except OSError as e:
        raise formats.FormatError(f"{p.name} 读不到：{e}", code="UNREADABLE") from e
    if size > limit:
        raise formats.FormatError(
            f"{p.name} 有 {size / 1048576:.1f}MB，超过 {limit // 1048576}MB，不能整份读入",
            code="TOO_BIG")
    return p.read_bytes()


def _kinds(ctx: ToolContext, **_) -> ToolResult:
    specs = formats.load_all()
    if not specs:
        return ToolResult(
            ok=True, data={"kinds": []},
            summary="还没有登记任何私有格式。用 format_learn 拿 2 份以上样本学一个。")
    rows = [{"name": s["name"], "title": s["title"], "ext": s["ext"],
             "magic": s["magic"], "fields": len(s["record"]["fields"]),
             "stride": s["record"]["stride"]} for s in specs]

    def label(r: dict) -> str:
        # 学出来的 spec 标题是「pfs（自动推断）」，跟名字一起念就成了
        # "pfs（pfs（自动推断），16 字节/条）"。标题以名字开头时只念一次名字。
        title = str(r["title"] or "").strip()
        head = r["name"] if not title or title.startswith(r["name"]) else f"{r['name']} {title}"
        return f"{head}（{r['stride']} 字节/条，{r['fields']} 个字段）"

    return ToolResult(
        ok=True, data={"kinds": rows},
        summary="已登记 " + str(len(rows)) + " 种私有格式：" +
                "；".join(label(r) for r in rows))


def _probe(ctx: ToolContext, path: str) -> ToolResult:
    p, rel = _read_path(ctx, path)
    info = formats.probe(p)
    if info.get("adapter"):
        summary = (f"{rel} 是「{info['title']}」：{info['size']} 字节，"
                   f"字段 {', '.join(info['columns']) or '（未声明）'}")
    else:
        summary = (f"{rel} 没有对应的私有格式适配器：{info['size']} 字节，"
                   f"开头 {info['magic_ascii']!r}，可打印率 {info['printable_ratio']}。"
                   + (info.get("hint") or ""))
    return ToolResult(ok=True, data=info, summary=summary)


def _convert(ctx: ToolContext, source: str, target: str, out: str = "") -> ToolResult:
    src, rel = _read_path(ctx, source)
    tkey = str(target).strip().lstrip(".")
    target_spec = None if tkey.lower() in formats.COMMON else formats.find(tkey)
    ext = (target_spec["ext"][0] if target_spec and target_spec["ext"] else "." + tkey.lower())
    name = (out or "").strip() or f"{src.stem}_converted{ext}"
    # 手滑给绝对路径时给句人话：`out` 只决定文件名，位置永远是成品目录
    if Path(name).is_absolute():
        raise formats.FormatError("out 只写文件名，位置由成品目录决定")
    dest = Path(ctx.out_path(name))
    try:
        res = formats.convert(src, tkey, dest)
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          warnings=[e.hint] if e.hint else [])
    vpath = ctx.sandbox.rel(dest)
    summary = (f"{rel} → {dest.name}：走 {res['route']}，{res['rows']} 条记录，"
               f"列 {', '.join(res['columns'][:8])}")
    if res.get("notes"):
        summary += "；" + "；".join(res["notes"][:2])
    return ToolResult(ok=True, summary=summary,
                      data={"route": res["route"], "rows": res["rows"],
                            "columns": res["columns"], "notes": res["notes"]},
                      artifacts=[vpath], warnings=[])


def _learn(ctx: ToolContext, paths: list[str], name: str, save: bool = True) -> ToolResult:
    clean = [str(x).strip() for x in paths if str(x).strip()]
    if len(clean) < 2:
        return ToolResult(ok=False, error_code="NEED_SAMPLES",
                          error="至少要 2 份样本：1 份连「变没变」都判断不了")
    real = [ctx.sandbox.resolve(x, must_exist=True) for x in clean]
    try:
        got = formats.learn(real, str(name).strip(), save=bool(save))
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          warnings=[e.hint] if e.hint else [])
    if got.get("error"):
        return ToolResult(ok=False, error_code="LEARN_FAILED", error=got["error"],
                          data={"spec": got.get("spec")},
                          warnings=["草稿没保存；把样本（尤其是条数不同的几份）补齐再来"])
    ratio = got["roundtrip"]
    # 以 learn 自己的判定为准：它只在**逐字节一致**时才写正式 spec。
    # 这里再用 0.999 判一次的话，99.95% 那种会一边说"已保存"一边只落了个草稿。
    saved = bool(got.get("saved"))
    head = (f"学出来了：{got['stride']} 字节/条、头 {got['header']} 字节、"
            f"字段 {len(got['fields'])} 个" + ("、带 crc32" if got["checksum"] else ""))
    if saved:
        summary = head + f"；解→编逐字节一致，已保存到 formats/{name}.json"
        if got.get("replaced"):
            summary += "（原来的同名 spec 已备份为 .json.bak）"
    else:
        draft = got.get("draft_path") or f"{name}.draft.json"
        summary = (head + f"；但解→编只有 {ratio * 100:.2f}% 一致"
                   f"（第一处不一致在偏移 {got['first_bad_offset']}），**别拿去写文件**："
                   f"只存了草稿 formats/{draft}，修好它或补齐样本再来一次")
    fields = [{"name": f["name"], "type": f["type"], "size": f["size"]} for f in got["fields"]]
    return ToolResult(
        ok=saved, summary=summary,
        data={"spec": got["spec"], "roundtrip": ratio, "fields": fields,
              "stride": got["stride"], "header": got["header"],
              "saved": saved, "draft": "" if saved else got.get("draft_path", "")},
        warnings=[] if saved else ["自证没过：转出来的文件和原文件不一致"],
    )


class UnpackNcmArgs(BaseModel):
    paths: list[str] = Field(min_length=1,
                             description="一个或多个 .ncm 文件（读区里的路径或绝对路径）")
    target: str = Field(default="keep",
                        description="keep = 解出来是什么格式就存什么；flac = 要 FLAC（MP3 会转码）")


def _unpack_ncm(ctx: ToolContext, paths: list[str], target: str = "keep") -> ToolResult:
    """NCM 是加密容器，不走表格模型 —— 直接解出里面的音频。

    只读本地文件、不联网、不碰账号。里面本来就是 FLAC 的话是**无损直取**；
    是 MP3 而用户要 FLAC 那是转码（有损转无损，音质不会变好），结果里会写明。
    """
    outs: list[str] = []
    notes: list[str] = []
    fails: list[str] = []
    out_dir = Path(ctx.sandbox.write_root)
    for raw in [str(x).strip() for x in paths if str(x).strip()]:
        try:
            src = ctx.sandbox.resolve(raw, must_exist=True)
        except Exception as e:  # noqa: BLE001
            fails.append(f"{raw}：读不到（{type(e).__name__}）")
            continue
        try:
            res = ncm.unpack(src, out_dir, target=target)
        except ncm.NcmError as e:
            fails.append(f"{src.name}：{e.message}")
            continue
        except Exception as e:  # noqa: BLE001 —— 少一个 Crypto 依赖不该把整批带崩
            fails.append(f"{src.name}：{type(e).__name__}: {e}")
            continue
        outs.append(ctx.sandbox.rel(res["out"]))
        notes.extend(res.get("notes") or [])
        size_mb = res["out"].stat().st_size / 1048576
        notes.append(f"{res['out'].name}（{res['format'].upper()}，{size_mb:.1f}MB）")

    if not outs:
        return ToolResult(ok=False, error_code="NCM_FAILED",
                          error="这些文件都没解出来：" + "；".join(fails[:3]),
                          warnings=["确认是 .ncm 原文件（没被改名或截断）"])
    summary = f"解出 {len(outs)} 个：" + "、".join(notes[:3])
    if len(notes) > 3:
        summary += f" 等 {len(notes)} 项"
    if fails:
        summary += "；失败：" + "；".join(fails[:2])
    return ToolResult(ok=True, summary=summary, artifacts=outs,
                      data={"files": outs, "notes": notes, "failed": fails})


class PocketMasterArgs(BaseModel):
    action: str = Field(default="decode",
                        description="decode=转成 JSON；encode=JSON 转回 .prst；verify=只检查")
    path: str = Field(description=".prst 文件（decode/verify）或 JSON（encode）")
    out: str = Field(default="", description="输出文件名；留空自动起名")


def _pocket_master(ctx: ToolContext, action: str = "decode", path: str = "",
                   out: str = "") -> ToolResult:
    """Sonicake Pocket Master 的 `.prst`：转 JSON、改完转回去、或者只做体检。

    为什么不做成 `format_learn` 的样本学习：它是**块 → 记录 → 变长值**的三层结构，
    不是定长记录。靠文件大小差推不出来，硬套只会把参数读错。
    """
    act = str(action or "decode").strip().lower()
    p, rel = _read_path(ctx, path)
    try:
        if act == "decode":
            r = prst.verify(_read_small(p, 16 << 20))
            name = (out or "").strip() or f"{p.stem}.json"
            dest = Path(ctx.out_path(name))
            dest.write_text(
                json.dumps(prst.to_json(r["model"]), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            m = r["model"]
            used = "、".join(f"{x['role']} {x['used']}" for x in m["modules"] if x["used"])
            summary = (f"{rel} → {dest.name}：预设 {m['preset_name']!r}，音量 {m['volume']}，"
                       f"BPM {m['tempo']}；各模块参数个数 {used}")
            warns = [c["detail"] for c in r["checks"] if not c["ok"]]
            if m.get("unknown", {}).get("module_blob_hex"):
                warns.append("有 40 字节模块块没解开，已原样保留在 JSON 的 unknown 里")
            return ToolResult(ok=r["ok"], summary=summary, artifacts=[ctx.sandbox.rel(dest)],
                              data={"json": ctx.sandbox.rel(dest), "model": prst.to_json(m),
                                    "checks": r["checks"]}, warnings=warns)

        if act == "encode":
            d = json.loads(_read_small(p, 16 << 20).decode("utf-8-sig"))
            target = prst.from_json(d)
            data = prst.build(target)
            # verify 是"刚生成的文件能自我往返"，不等于"它符合用户 JSON 的意图"。
            # 先逐字段对一遍目标模型，避免 JSON 里的 chain/params/counts 被静默忽略。
            parsed = prst.parse(data)
            diff = [k for k in ("preset_name", "volume", "tempo", "counts", "chain", "params")
                    if parsed.get(k) != target.get(k)]
            if diff:
                return ToolResult(
                    ok=False, error_code="PRST_INVALID",
                    error="编出来的预设与 JSON 目标不一致，没有写文件",
                    data={"mismatch": diff},
                    warnings=["这些字段在写回时被忽略了：" + "、".join(diff)])
            r = prst.verify(data)
            # 先自检再落盘：以前是"写文件 → 再 verify"，自检不过时用户手上
            # 已经多了一个被改坏的 .prst。编不出来就什么都不写。
            if not r["ok"]:
                return ToolResult(
                    ok=False, error_code="PRST_INVALID",
                    error="编出来的预设没通过自检，没有写文件",
                    data={"checks": r["checks"]},
                    warnings=[c["detail"] for c in r["checks"] if not c["ok"]])
            name = (out or "").strip() or f"{p.stem}.prst"
            dest = Path(ctx.out_path(name))
            dest.write_bytes(data)
            summary = f"{rel} → {dest.name}：{len(data)} 字节，自检通过"
            return ToolResult(ok=True, summary=summary, artifacts=[ctx.sandbox.rel(dest)],
                              data={"prst": ctx.sandbox.rel(dest), "checks": r["checks"]})

        if act == "verify":
            r = prst.verify(_read_small(p, 16 << 20))
            lines = [f"{c['name']}：{'通过' if c['ok'] else '不通过'}（{c['detail']}）"
                     for c in r["checks"]]
            return ToolResult(ok=r["ok"], summary=f"{rel} —— " + "；".join(lines),
                              data={"checks": r["checks"], "sha256": r["sha256"]},
                              warnings=[] if r["ok"] else ["文件结构有问题，别拿去导入"])
    except formats.FormatError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message,
                          warnings=[e.hint] if e.hint else [])
    except prst.PrstError as e:
        return ToolResult(ok=False, error_code="PRST_FORMAT", error=e.message,
                          warnings=[e.hint] if e.hint else [])
    except ValueError as e:      # JSON 读坏了
        return ToolResult(ok=False, error_code="BAD_JSON",
                          error=f"JSON 读不了：{e}",
                          warnings=["确认这份 JSON 没被截断、也没手改坏"])

    return ToolResult(ok=False, error_code="BAD_ARGS",
                      error=f"action 只能是 decode / encode / verify，收到 {action!r}")


TOOLS = [
    Tool(
        name="format_kinds",
        description="列出已经登记过的私有二进制格式（名字、扩展名、每条记录多少字节）",
        category="read",
        args_model=KindsArgs,
        fn=_kinds,
    ),
    Tool(
        name="format_probe",
        description=("看一个文件是不是已登记的私有格式；不是的话给出大小、开头字节、"
                     "可打印率，判断该不该走 format_learn"),
        category="read",
        args_model=ProbeArgs,
        fn=_probe,
    ),
    Tool(
        name="format_convert",
        description=("私有格式与通用格式互转，或两个私有格式直转（自动走表格模型）。"
                     "target 写私有格式名或 csv/tsv/xlsx/json"),
        category="compute",
        args_model=ConvertArgs,
        fn=_convert,
        write=True,
    ),
    Tool(
        name="format_unpack_ncm",
        description=("解开网易云 .ncm 加密容器，取出里面的音频（FLAC/MP3）。"
                     "target=keep 保持原格式，flac 则必要时转码。只处理本地文件，不联网"),
        category="compute",
        args_model=UnpackNcmArgs,
        fn=_unpack_ncm,
        write=True,
    ),
    Tool(
        name="format_pocket_master",
        description=("Sonicake Pocket Master 的 .prst 预设：decode 转 JSON、encode 把 JSON 转回去、"
                     "verify 做结构与往返检查（JSON 可改音量/BPM/各模块参数）"),
        category="compute",
        args_model=PocketMasterArgs,
        fn=_pocket_master,
        write=True,
    ),
    Tool(
        name="format_learn",
        description=("从 2 份以上同类样本里推一份私有格式的 spec 草稿（定长记录），"
                     "并当场做解→编自证；不一致会明说"),
        category="compute",
        args_model=LearnArgs,
        fn=_learn,
        write=True,
    ),
]
