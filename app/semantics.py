"""字段语义与等价校验：两个私有格式之间，转的是**含义**，不是字节。

为什么需要这一层：`formats.convert` 只保证"名字能对上或位置能对上"，它不懂
"金额是分还是元""时间是秒还是毫秒""0/1 是男是女"。两个软件各自的私有格式
往往字段顺序都不一样，硬按位置搬过去，文件能生成、打开就全是错的。

所以这里做三件事：
1. `describe()`  —— 把每个字段的取值摊开，给"像什么"的**证据**（时间戳区间、
   基数很低像枚举、严格递增像编号、浮点在经纬度范围…），不猜语义。
2. `suggest_mapping()` —— 两个 spec 之间按"名字 → 同义词 → 类型+取值范围 → 位置"
   逐级匹配，给出置信度**和量纲换算**（×100 / ÷1000 这种）。
3. `verify_pair()` —— 转完拿两份数据逐值比，说清哪几个字段对不上、差多少。
"""

from __future__ import annotations

import json
import math
import re
import subprocess

from .childenv import clean_env
from pathlib import Path

# 同义词组：中文名/英文名混着写，用来跨"人名"和"字段名"匹配。
SYNONYMS: dict[str, set[str]] = {
    "id": {"id", "编号", "序号", "编码", "code", "no", "index", "idx", "key", "标识"},
    "name": {"name", "名称", "姓名", "名字", "标题", "品名", "title", "label", "caption", "nm"},
    "amount": {"amount", "金额", "销售额", "总额", "合计", "总价", "money", "amt",
               "total", "sum", "revenue", "sales", "gmv", "成交额"},
    "price": {"price", "单价", "价格", "售价", "价", "unitprice", "cost"},
    "count": {"count", "数量", "件数", "次数", "笔数", "qty", "quantity", "num", "cnt"},
    "time": {"time", "date", "日期", "时间", "时刻", "timestamp", "ts", "datetime",
             "created", "createdat", "updated"},
    "x": {"x", "经度", "横坐标", "lon", "lng", "longitude", "east"},
    "y": {"y", "纬度", "纵坐标", "lat", "latitude", "north"},
    "status": {"status", "state", "状态", "类型", "类别", "type", "kind", "category", "flag"},
    "phone": {"phone", "mobile", "tel", "电话", "手机", "手机号", "联系方式"},
    "address": {"address", "地址", "addr", "位置", "location"},
    "note": {"note", "remark", "备注", "说明", "comment", "desc", "description"},
}

# 常见量纲：值域比例 ≈ 这些数，多半是单位不同（元/分、秒/毫秒、米/厘米、%/小数）
_SCALES = (10, 100, 1000, 10000, 60, 3600, 1024)


def _norm(name: str) -> str:
    return re.sub(r"[\s_\-\.]+", "", str(name or "").lower())


def _group(name: str) -> str:
    n = _norm(name)
    for g, words in SYNONYMS.items():
        if n in {_norm(w) for w in words}:
            return g
    return ""


def _offsets(spec: dict) -> dict:
    out, cur = {}, 0
    endian = spec["endian"]
    from . import formats

    for f in spec["record"].get("fields") or []:
        size = formats.field_size(f, endian)
        out[str(f.get("name"))] = (cur, size)
        cur += size
    return out


def describe(spec: dict, blobs: list[bytes], max_examples: int = 3) -> dict:
    """摊开每个字段的取值形态，给"可能是什么"的证据。

    样本可以一份都没有：那就只报结构（类型/偏移/长度），不报取值特征。
    **给错了格式的样本不算错**（另一个私有格式的样本常被顺手传进来），
    跳过并在 `note` 里说一声，别让整次分析因为一份样本直接失败。
    """
    from . import formats

    cols, all_rows = [], []
    per_file: list[list[dict]] = []
    skipped = 0
    for b in blobs or []:
        try:
            c, rows, _meta, _notes = formats.decode(spec, b)
        except formats.FormatError:
            skipped += 1
            continue
        cols = c or cols
        per_file.append(rows)
        all_rows.extend(rows)

    offs = _offsets(spec)
    fields: list[dict] = []
    for f in spec["record"].get("fields") or []:
        name = str(f.get("name"))
        t = str(f.get("type") or "").lower()
        vals = [r.get(name) for r in all_rows if name in r]
        nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        off, size = offs.get(name, (0, 0))
        item: dict = {
            "name": name, "type": t, "offset": off, "size": size,
            "n": len(vals), "distinct": len(set(map(str, vals))),
            "zero": bool(vals) and all(v == 0 for v in vals),
            "guesses": [], "examples": [],
        }
        if nums:
            item["min"] = min(nums)
            item["max"] = max(nums)
        if t == "ascii":
            examples = [v for v in dict.fromkeys(str(x) for x in vals) if v][:max_examples]
            item["examples"] = examples
            if any(any("\u4e00" <= ch <= "\u9fff" for ch in e) for e in examples):
                item["guesses"].append("中文文本")
            else:
                item["guesses"].append("文本")
        elif nums:
            item["examples"] = [round(x, 4) if isinstance(x, float) else x
                                for x in list(dict.fromkeys(nums))[:max_examples]]
            item["guesses"].extend(_num_guesses(nums, per_file, name))
        else:
            item["examples"] = [str(v)[:24] for v in list(dict.fromkeys(map(str, vals)))[:max_examples]]
        item["guesses"] = list(dict.fromkeys(item["guesses"]))
        fields.append(item)

    return {
        "spec": spec.get("name"), "endian": spec.get("endian", "little"),
        "header": (spec.get("header") or []),
        "stride": spec["record"].get("stride"),
        "rows": len(all_rows), "files": len(per_file), "fields": fields,
        "note": ("" if per_file else
                 f"没有 {spec.get('name')} 的样本" + (f"（跳过 {skipped} 份不是这个格式的）" if skipped else "")
                 + "，只能报结构、报不出取值范围"),
    }


def _num_guesses(nums: list, per_file: list[list[dict]], name: str) -> list[str]:
    out: list[str] = []
    lo, hi = min(nums), max(nums)
    ints = all(float(v).is_integer() for v in nums)

    # 时间戳：秒级落在 2000~2100，毫秒级则是它的 1000 倍
    if ints and all(0 <= v <= 1e13 for v in nums[:2000]):
        if 946_684_800 <= lo and hi <= 4_102_444_800:
            out.append("像秒级时间戳")
        elif 946_684_800_000 <= lo and hi <= 4_102_444_800_000:
            out.append("像毫秒级时间戳")

    # 编号：同一份文件里严格递增
    mono = True
    for rows in per_file:
        seq = [r.get(name) for r in rows if isinstance(r.get(name), (int, float))]
        if len(seq) > 2 and any(seq[i] >= seq[i + 1] for i in range(len(seq) - 1)):
            mono = False
            break
    if ints and mono and len(per_file) and len(per_file[0]) > 2:
        out.append("像递增编号/计数")

    # 枚举：基数很低，但又不是全 0/全 1
    distinct = len(set(nums))
    if ints and 1 < distinct <= 8 and len(nums) >= distinct * 2:
        out.append(f"像枚举/标志位（只有 {distinct} 种取值）")

    # 坐标
    if not ints:
        if all(-180 <= v <= 180 for v in nums) and lo < -20 and hi > 20:
            out.append("像经度（-180~180 的浮点）")
        elif all(-90 <= v <= 90 for v in nums) and lo < -10 and hi > 10:
            out.append("像纬度（-90~90 的浮点）")
        elif all(0 <= v <= 1 for v in nums):
            out.append("像比例/概率（0~1）")
        else:
            out.append("浮点数")
    elif all(0 <= v for v in nums) and not out:
        out.append("非负整数")
    return out


def _type_ok(a: str, b: str) -> bool:
    numa = a in ("u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64", "f32", "f64")
    numb = b in ("u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64", "f32", "f64")
    if numa and numb:
        return True                     # 数字之间可以换算
    return a == b


def _range(d: dict, name: str) -> tuple[float, float] | None:
    for f in d["fields"]:
        if f["name"] == name and "min" in f:
            return float(f["min"]), float(f["max"])
    return None


def _signature(f: dict) -> set[str]:
    """只保留**有区分度**的形态：时间戳、经纬度、文本。

    "像递增编号"不能进来 —— 只要字段是 1,2,3… 就会命中，
    拿它配对等于随便挑一个，实测会把时间戳配到金额上。
    """
    keep = {"像秒级时间戳", "像毫秒级时间戳",
            "像经度（-180~180 的浮点）", "像纬度（-90~90 的浮点）",
            "中文文本", "文本"}
    return {g for g in f.get("guesses", []) if g in keep}


def _scale_between(rs, rt) -> tuple[float | None, str]:
    if not rs or not rt or not rs[1] or not rt[1]:
        return None, ""
    ratio = rs[1] / rt[1]
    for k in _SCALES:
        if ratio and abs(ratio / k - 1) < 0.02:
            return round(1 / k, 6), f"来源最大值是目标的 {k} 倍，像是单位不同（×1/{k}）"
        if ratio and abs(ratio * k - 1) < 0.02:
            return float(k), f"目标最大值是来源的 {k} 倍，换算时要 ×{k}"
    return None, ""


_VAL_SCALES = (1.0, 100.0, 0.01, 1000.0, 0.001, 0.0001, 60.0, 1 / 60, 3600.0)
# "逐值相等"只在前这么多行上判断：判断两列是不是同一批数据不需要全表，
# 而这一步是 字段² × 文件² × 行 × 9 种换算，全表跑会卡死。
_MATCH_ROWS = 2000


def _values_match(sv: list, tv: list) -> float | None:
    """两份样本的某一列，值是不是同一批数据（允许单位换算）。

    先按行对、再按排序对 —— 两个软件导出的记录顺序经常不一样。
    """
    # 条数不同就不是同一批数据。原来取 min(len) 只比前缀，8 行对 3 行
    # 只要前 3 个字符串一样就返回 1.0，映射直接按错的置信度建立。
    if len(sv) != len(tv):
        return None
    n = len(sv)
    if n < 3:
        return None
    if all(isinstance(x, str) for x in sv + tv):
        if len(set(map(str, sv))) <= 1:
            return None          # 全是同一个字符串（含全空）：没有证据价值
        return 1.0 if [str(x) for x in sv] == [str(x) for x in tv] else (
            1.0 if sorted(map(str, sv)) == sorted(map(str, tv)) else None)
    if not all(isinstance(x, (int, float)) for x in sv + tv):
        return None
    nums = [float(x) for x in sv]
    if max(nums) == min(nums):
        # 全 0 或全常数：任何两列都能"乘个系数对上"，这是假证据
        return None
    for k in _VAL_SCALES:
        ok = True
        for a, b in zip(sv[:n], tv[:n]):
            want = float(a) * k
            if abs(want - float(b)) > max(1e-6, abs(float(b)) * 1e-5):
                ok = False
                break
        if ok:
            return k
    # 顺序不同：排序后比（只在 k=1 和常见倍数上试，避免组合爆炸）
    for k in (1.0, 100.0, 0.01, 1000.0, 0.001):
        a_sorted = sorted(float(x) * k for x in sv)
        b_sorted = sorted(float(x) for x in tv)
        if len(a_sorted) == len(b_sorted) and all(
                abs(x - y) <= max(1e-6, abs(y) * 1e-5) for x, y in zip(a_sorted, b_sorted)):
            return k
    return None


def _decode_rows(spec: dict, blobs: list[bytes]) -> list[list[dict]]:
    from . import formats

    out = []
    for b in blobs or []:
        try:
            _c, rows, _m, _n = formats.decode(spec, b)
        except formats.FormatError:
            continue
        out.append(rows)
    return out


def suggest_mapping(src: dict, dst: dict, src_blobs: list[bytes],
                    dst_blobs: list[bytes] | None = None) -> dict:
    """给目标格式的每个字段找来源，并给出需要做的换算。

    匹配顺序（越靠前越可信）：
      1. 同名；
      2. **逐值相等** —— 两份样本是同一批数据时，这一条几乎是铁证，
         顺带把单位换算（元/分、秒/毫秒）算出来；
      3. 同义（金额/销售额、时间/日期…）；
      4. 形态吻合（都像时间戳、都在经纬度范围内）；
      5. 位置对齐 —— 只有 0.3，等于"我猜的，请你确认"。

    没有目标样本时，第 2 条用不了，`scale` 也不会凭空给。
    """
    sd = describe(src, src_blobs)
    # 没有目标样本就**不要**拿源字节去套目标 spec：magic 不一致时会被
    # describe 跳过（还算安全），magic 为空的草稿则会被硬解成垃圾区间，
    # 进而推出一组假的换算系数（×100 / ÷1000）。
    td = describe(dst, dst_blobs or [])
    sfields = list(sd["fields"])
    used: set[str] = set()
    mapping: list[dict] = []
    pending = list(td["fields"])

    src_rows = _decode_rows(src, src_blobs)
    dst_rows = _decode_rows(dst, dst_blobs or [])

    def take(t: dict, s: dict, score: float, why: str, scale: float | None = None) -> None:
        item = _pair(s, t, score, why)
        # 只有"逐值相等"算出来的系数才记下来；1.0 不记（记了会让下游以为
        # 需要乘一下，而 apply_mapping 里的 val * 1.0 会把大整数变成 float）。
        if scale is not None and abs(scale - 1.0) > 1e-9:
            item["scale"] = round(scale, 6)
            item["scale_why"] = f"值与目标样本逐行相等，但相差 {round(scale, 6)} 倍，按此换算"
        mapping.append(item)
        used.add(s["name"])

    # 1) 同名（类型兼容才算）
    rest: list[dict] = []
    for t in pending:
        hit = next((s for s in sfields
                    if s["name"] not in used and _norm(s["name"]) == _norm(t["name"])
                    and _type_ok(s["type"], t["type"])), None)
        if hit:
            take(t, hit, 1.0, "同名、类型兼容")
        else:
            rest.append(t)
    pending = rest

    # 2) 逐值相等（需要两边都有样本）
    # 列向量先抽一遍：原来在内层循环里现抽，20 字段 × 20 万行会卡死；
    # 再截到 _MATCH_ROWS 行 —— 判断"是不是同一批数据"不需要全部行。
    svec = {s["name"]: [[r.get(s["name"]) for r in sr[:_MATCH_ROWS]] for sr in src_rows]
            for s in sfields}
    tvec = {t["name"]: [[r.get(t["name"]) for r in dr[:_MATCH_ROWS]] for dr in dst_rows]
            for t in td["fields"]}
    rest = []
    for t in pending:
        best = None
        for s in sfields:
            if s["name"] in used or not _type_ok(s["type"], t["type"]):
                continue
            for sv in svec.get(s["name"]) or []:
                for tv in tvec.get(t["name"]) or []:
                    k = _values_match(sv, tv)
                    if k is not None:
                        best = (s, k)
                        break
                if best:
                    break
            if best:
                break
        if best:
            s, k = best
            take(t, s, 0.95, "两份样本逐行相等（同一批数据）", k)
        else:
            rest.append(t)
    pending = rest

    # 3) 同义 / 名字包含
    rest = []
    for t in pending:
        best = None
        for s in sfields:
            if s["name"] in used:
                continue
            score, why = 0.0, ""
            if _group(s["name"]) and _group(s["name"]) == _group(t["name"]):
                score, why = 0.85, f"同义（{_group(t['name'])}）"
            elif len(_norm(s["name"])) >= 2 and (
                    _norm(s["name"]) in _norm(t["name"]) or _norm(t["name"]) in _norm(s["name"])):
                score, why = 0.6, "名字包含"
            if not score:
                continue
            if _type_ok(s["type"], t["type"]):
                score += 0.05
            else:
                score -= 0.2
                why += "，但类型不同"
            if best is None or score > best[0]:
                best = (score, s, why)
        if best and best[0] >= 0.5:
            take(t, best[1], best[0], best[2])
        else:
            rest.append(t)
    pending = rest

    # 4) 形态吻合
    rest = []
    for t in pending:
        best = None
        for s in sfields:
            if s["name"] in used or not _type_ok(s["type"], t["type"]):
                continue
            common = _signature(s) & _signature(t)
            if not common:
                continue
            scale, why_scale = _scale_between(_range(sd, s["name"]), _range(td, t["name"]))
            score = 0.55 if common & {"像秒级时间戳", "像毫秒级时间戳"} else 0.45
            if scale:
                score += 0.1
            why = "形态吻合（" + "、".join(sorted(common)) + "）" + (f"，{why_scale}" if why_scale else "")
            if best is None or score > best[0]:
                best = (score, s, why, scale)
        if best:
            # 换算系数只记在 why 里（提示"可能是单位不同"），**不自动应用**：
            # 形态吻合不等于数值能对上，乘错了会静默改值。要乘就让用户确认后走 override。
            take(t, best[1], best[0], best[2])
        else:
            rest.append(t)
    pending = rest

    # 5) 位置兜底
    for idx, t in enumerate(td["fields"]):
        if t not in pending:
            continue
        same_pos = sfields[idx] if idx < len(sfields) else None
        if same_pos and same_pos["name"] not in used:
            take(t, same_pos, 0.3, "按位置对齐（名字、值、形态都没对上，需人工确认）")
        else:
            mapping.append({"target": t["name"], "source": "", "confidence": 0.0,
                            "why": "目标格式有这个字段，来源里找不到对应项"})

    order = {str(f["name"]): i for i, f in enumerate(td["fields"])}
    mapping.sort(key=lambda m: order.get(m["target"], 99))
    uncovered = [m["target"] for m in mapping if not m["source"]]
    weak = [m["target"] for m in mapping if 0 < m["confidence"] < 0.6]
    dropped = [s["name"] for s in sfields if s["name"] not in used]
    notes: list[str] = []
    if not dst_blobs:
        notes.append("没有目标格式的样本：单位换算（元→分、秒→毫秒）判不出来，"
                     "要么补一份目标格式的样本，要么让用户确认换算倍数")
    if sd.get("note"):
        notes.append(sd["note"])
    if dropped:
        notes.append("源里有、目标用不上的字段：" + "、".join(dropped[:6])
                     + "（要么舍弃，要么目标格式确实没有这个概念）")
    return {
        "source": src.get("name"), "target": dst.get("name"),
        "mapping": mapping, "uncovered": uncovered, "weak": weak,
        "dropped": dropped,
        "fields": {"source": sd, "target": td}, "notes": notes,
    }


def _pair(s: dict, t: dict, score: float, why: str) -> dict:
    """只描述"哪个配哪个"。**不在这里猜换算系数**。

    以前这里按两列最大值之比推 ×100/÷1000，连带套到"同名/同义/按位置"这些
    没有值的证据上：源"数量"最大 1000、目标"金额"最大 100000，就会被整体乘 100，
    而 why 里还写着"按位置对齐（需人工确认）"。换算只能来自第 2 步的逐值相等。
    """
    return {"target": t["name"], "source": s["name"], "confidence": round(score, 2),
            "why": why, "source_type": s["type"], "target_type": t["type"]}


def _scale_of(m: dict) -> float | None:
    """映射里的换算系数。拿不到/不是有限数/为 0 时当"没有"。

    映射可能来自用户手改的 JSON（`override`），所以不能直接拿去做乘法：
    一个 `"scale": "x100"` 会让整次转换抛 ValueError。
    """
    raw = m.get("scale")
    if raw is None:
        return None
    try:
        s = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(s) or s == 0:
        return None
    return s


def apply_mapping(mapping: dict, src_spec: dict, dst_spec: dict, data: bytes) -> bytes:
    """按映射把源数据转成目标格式。换算过的字段会记在返回里（调用方拿去核对）。"""
    from . import formats

    cols, rows, meta, _notes = formats.decode(src_spec, data)
    pairs = [m for m in mapping["mapping"] if m.get("source") and m.get("target")]
    mapped_from = {m["source"] for m in pairs}
    renamed: list[dict] = []
    for row in rows:
        out: dict = {}
        for m in pairs:
            src, dst = m["source"], m["target"]
            if src not in row:
                continue
            val = row[src]
            scale = _scale_of(m)
            # 没有换算系数就**原样搬**：以前哪怕 scale=1.0 也走 val * 1.0，
            # 把 int 变成 float，>2^53 的雪花 ID / 纳秒时间戳会被悄悄改写。
            if scale is None or abs(scale - 1.0) < 1e-12 or not isinstance(val, (int, float)):
                out[dst] = val
                continue
            if isinstance(val, int) and not isinstance(val, bool) and float(scale).is_integer():
                out[dst] = val * int(scale)      # 全整数运算，不经过 float
                continue
            scaled = val * scale
            if isinstance(row[src], int) and float(scaled).is_integer():
                scaled = int(round(scaled))
            out[dst] = scaled
        # 没被映射覆盖的源字段照样带过去（名字保留），免得静默丢数据
        for k, v in row.items():
            if k.startswith("_"):
                continue
            if k not in mapped_from:
                out.setdefault(k, v)
        renamed.append(out)

    dst_cols = [str(f.get("name")) for f in dst_spec["record"].get("fields") or []]
    return formats.encode(dst_spec, dst_cols, renamed, _dst_meta(dst_spec, meta))


def _dst_meta(spec: dict, src_meta: dict) -> dict:
    """目标头里的**数值常量**（版本号之类）沿用源文件；magic/ascii 一律不沿用。

    踩过：把源头的 magic 抄进目标头，写出来的文件开头是源格式的特征码，
    自己都认不出来（decode 直接 BAD_MAGIC）。
    """
    out = {}
    for f in spec.get("header") or []:
        name = str(f.get("name"))
        t = str(f.get("type") or "").lower()
        if t in ("ascii", "bytes") or name == "magic":
            continue
        if name in src_meta:
            out[name] = src_meta[name]
    return out


def compare_rows(mapping: dict, src_spec: dict, dst_spec: dict,
                 src_data: bytes, dst_data: bytes,
                 dst_ref: bytes | None = None) -> dict:
    """转完逐值比。

    `dst_ref` 是**另一个软件导出的同一批数据**（目标格式的真值）。给了它，
    比的是"产物 vs 真值"—— 这才能证明字段映射对、单位换算对。
    没给只能拿"源 × 换算"去对产物，那是**自证**：只能发现编码写错，
    发现不了"把时间戳配到了金额上"。这一点必须在结果里说清楚。
    """
    from . import formats

    _c1, ra, _m1, _n1 = formats.decode(src_spec, src_data)
    _c2, rb, _m2, _n2 = formats.decode(dst_spec, dst_data)
    mismatches: list[dict] = []
    checked = 0
    if len(ra) != len(rb):
        return {"ok": False, "checked": 0, "self_proof": dst_ref is None,
                "mismatches": [{"field": "*", "row": -1,
                                "detail": f"行数不同：源 {len(ra)}，产物 {len(rb)}"}]}

    if dst_ref is not None:
        _c3, ref, _m3, _n3 = formats.decode(dst_spec, dst_ref)
        fields = [m["target"] for m in mapping["mapping"] if m.get("target")]
        if not fields:
            # 没有目标字段时 key() 对每行都返回 ()，两边恒等 —— 会给出"核对通过"
            return {"ok": False, "checked": 0, "self_proof": False, "order": "",
                    "note": "映射里没有目标字段，没有可比较的东西",
                    "mismatches": []}
        if len(ref) != len(rb):
            return {"ok": False, "checked": 0, "self_proof": False, "order": "",
                    "mismatches": [{"field": "*", "row": -1,
                                    "detail": f"产物 {len(rb)} 行，目标真值 {len(ref)} 行"}]}

        def key(row: dict) -> tuple:
            out = []
            for name in fields:
                v = row.get(name)
                if isinstance(v, bool):
                    out.append(str(v))
                elif isinstance(v, int):
                    # 整数保留原值：round(float(雪花ID), 5) 会把相邻两个 id 判成同一个
                    out.append(v)
                elif isinstance(v, float):
                    out.append(round(v, 5))
                else:
                    out.append(str(v))
            return tuple(out)

        ka = [key(r) for r in ref]
        kb = [key(r) for r in rb]
        if ka == kb:
            return {"ok": True, "checked": len(ka), "self_proof": False,
                    "order": "same", "mismatches": []}

        # 顺序不同不算错：两个软件导出同一批数据，行序本来就可能不一样。
        # 只有"集合对不上"才是真的数据不一致。
        from collections import Counter

        ca, cb = Counter(ka), Counter(kb)
        missing = list((ca - cb).elements())
        extra = list((cb - ca).elements())
        if not missing and not extra:
            return {"ok": True, "checked": len(ka), "self_proof": False,
                    "order": "permuted", "mismatches": [],
                    "note": "数据一致，只是行的顺序不同（真值按原顺序、产物按源顺序）"}

        # 定位到字段：逐列比较，看是哪一列在集合层面就不一样
        for idx, name in enumerate(fields):
            va = Counter(r[idx] for r in ka)
            vb = Counter(r[idx] for r in kb)
            d = (va - vb) + (vb - va)
            if d:
                sample = list(d.keys())[:2]
                mismatches.append({"field": name, "bad": sum(d.values()) // 2,
                                   "detail": f"{name} 在集合层面不一致，样例：{sample}"})
        return {"ok": False, "checked": len(ka), "self_proof": False,
                "order": "permuted", "mismatches": mismatches[:6]}

    for m in mapping["mapping"]:
        src, dst = m.get("source"), m.get("target")
        if not src or not dst:
            continue
        scale = _scale_of(m) or 1.0
        bad, first = 0, None
        for i, (a, b) in enumerate(zip(ra, rb)):
            va, vb = a.get(src), b.get(dst)
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                # 全整数时不要经过 float：大整数一进 float 就已被舍入，
                # 之后的相等判断失去意义。
                if (scale == 1.0 and isinstance(va, int)
                        and not isinstance(va, bool)):
                    want = va
                elif isinstance(va, int) and not isinstance(va, bool) and float(scale).is_integer():
                    want = va * int(scale)
                else:
                    want = va * scale
                if not _same_number(want, vb, isinstance(vb, int)):
                    bad += 1
                    first = first or {"row": i, "source": va, "target": vb}
            elif str(va) != str(vb):
                bad += 1
                first = first or {"row": i, "source": va, "target": vb}
            checked += 1
        if bad:
            mismatches.append({"field": f"{src}→{dst}", "bad": bad,
                               "detail": f"{bad}/{len(ra)} 行对不上，首例：{first}"})
    if not checked:
        # 一行都没比过就别说"通过"：源文件被解成 0 行、或者映射为空时，
        # 原来的实现返回 ok=True，用户看到的是"逐值核对通过"。
        return {"ok": False, "checked": 0, "self_proof": True, "mismatches": [],
                "note": "没有可比较的字段（映射为空，或解出来的行数是 0）"}
    return {"ok": not mismatches, "checked": checked, "self_proof": True,
            "mismatches": mismatches}


def _same_number(a, b, target_is_int: bool) -> bool:
    """整数目标要求**严格相等**。

    原来一律用相对容差 `abs(want)*1e-6`：1e12 量级的金额/时间戳允许差 100 万，
    "把金额按 100 倍配错"都能通过核对。浮点才用相对容差，且收紧到 1e-9。
    """
    if target_is_int:
        # `a` 已经是整数就**别再走 float**：float(9007199254740993) 会被舍入成
        # …992，于是正确的数据也被判成"对不上"。
        ai = a if isinstance(a, int) else round(float(a))
        return int(ai) == int(b)
    return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-6)


# ── 文件级等价校验 ────────────────────────────────────────────────────────

_AUDIO_EXT = {".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
_TABLE_EXT = {".csv", ".tsv", ".xlsx", ".xls", ".json"}


def _ffprobe(path: Path) -> dict:
    exe = "ffprobe"
    try:
        proc = subprocess.run(
            [exe, "-v", "error", "-show_entries",
             "format=format_name,duration,bit_rate:stream=codec_name,sample_rate,channels",
             "-of", "json", str(path)],
            capture_output=True, timeout=60, env=clean_env())
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return {"error": type(e).__name__}
    if proc.returncode != 0:
        return {"error": (proc.stderr or b"").decode("utf-8", "replace")[:200]}
    try:
        return json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        return {"error": "ffprobe 输出无法解析"}


def _audio_facts(info: dict) -> dict:
    fmt = (info.get("format") or {})
    st = ((info.get("streams") or [{}])[0]) or {}
    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    return {"format": fmt.get("format_name"), "duration": num(fmt.get("duration")),
            "bit_rate": num(fmt.get("bit_rate")), "codec": st.get("codec_name"),
            "sample_rate": num(st.get("sample_rate")), "channels": num(st.get("channels"))}


def _image_size(path: Path) -> tuple[int, int] | None:
    try:
        f = path.open("rb")
    except OSError:
        return None
    with f:
        head = f.read(32)
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
        if head.startswith(b"BM"):
            return (int.from_bytes(head[18:22], "little"),
                    int.from_bytes(head[22:26], "little"))
        if head.startswith(b"\xff\xd8"):
            f.seek(2)
            while True:
                b = f.read(1)
                if not b:
                    return None
                if b != b"\xff":
                    continue
                marker = f.read(1)
                if marker in (b"\xc0", b"\xc1", b"\xc2"):
                    f.read(3)
                    h = int.from_bytes(f.read(2), "big")
                    w = int.from_bytes(f.read(2), "big")
                    return w, h
                seg = f.read(2)
                if len(seg) < 2:
                    return None
                mlen = int.from_bytes(seg, "big")
                if mlen < 2:
                    # 段长写 0/1 时 seek(-2/-1) 会往回跳，原地死循环（截断的截图会撞上）
                    return None
                f.seek(mlen - 2, 1)
    return None


def _same_bytes(a: Path, b: Path) -> bool:
    """逐块比两个文件。整份 read_bytes() 在几百 MB 的视频上会把内存吃满。"""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        with a.open("rb") as fa, b.open("rb") as fb:
            while True:
                x = fa.read(1 << 20)
                if x != fb.read(1 << 20):
                    return False
                if not x:
                    return True
    except OSError:
        return False


def verify_pair(a: Path, b: Path) -> dict:
    """两个文件"效果是否一致"。媒体比时长/参数，表格比逐格，图片比尺寸。"""
    a, b = Path(a), Path(b)
    ea, eb = a.suffix.lower(), b.suffix.lower()
    checks: list[dict] = []
    notes: list[str] = []

    if ea in _AUDIO_EXT or eb in _AUDIO_EXT:
        # `_audio_facts` 里**没有** "error" 这个键（错误在 _ffprobe 那层），
        # 原来那句 `fa.get("error")` 恒为假，b 坏掉时 `fb["duration"]` 直接 TypeError。
        ra, rb = _ffprobe(a), _ffprobe(b)
        if ra.get("error") or rb.get("error"):
            return {"ok": False, "kind": "audio", "checks": [],
                    "notes": [f"ffprobe 读不出音频参数：{ra.get('error') or rb.get('error')}"]}
        fa, fb = _audio_facts(ra), _audio_facts(rb)
        if fa.get("duration") is None or fb.get("duration") is None:
            return {"ok": False, "kind": "audio", "checks": [],
                    "notes": ["文件里没有时长信息（可能是 0 字节或不完整的下载）"]}
        d1, d2 = fa["duration"], fb["duration"]
        tol = max(0.08, d1 * 0.002)
        same_dur = abs(d1 - d2) <= tol
        checks.append({"name": "时长", "ok": same_dur,
                       "detail": f"{d1:.2f}s vs {d2:.2f}s（允许 {tol:.2f}s 误差）"})
        checks.append({"name": "声道", "ok": fa["channels"] == fb["channels"],
                       "detail": f"{fa['channels']} vs {fb['channels']}"})
        checks.append({"name": "采样率", "ok": fa["sample_rate"] == fb["sample_rate"],
                       "detail": f"{fa['sample_rate']} vs {fb['sample_rate']}"})
        if fa.get("codec") != fb.get("codec"):
            notes.append(f"编码不同（{fa.get('codec')} → {fb.get('codec')}），"
                         f"这是格式转换的预期结果，不算不一致")
        return {"ok": all(c["ok"] for c in checks), "kind": "audio",
                "checks": checks, "notes": notes,
                "facts": {"source": fa, "target": fb}}

    if ea in _IMAGE_EXT or eb in _IMAGE_EXT:
        sa, sb = _image_size(a), _image_size(b)
        if not sa or not sb:
            return {"ok": False, "kind": "image", "checks": [],
                    "notes": ["读不出图片尺寸"]}
        checks.append({"name": "尺寸", "ok": sa == sb,
                       "detail": f"{sa[0]}×{sa[1]} vs {sb[0]}×{sb[1]}"})
        return {"ok": sa == sb, "kind": "image", "checks": checks, "notes": notes}

    if ea in _TABLE_EXT or eb in _TABLE_EXT:
        import pandas as pd

        def read(p: Path):
            if p.suffix.lower() in (".xlsx", ".xls"):
                return pd.read_excel(p)
            if p.suffix.lower() == ".json":
                return pd.read_json(p)
            return pd.read_csv(p, sep="\t" if p.suffix.lower() == ".tsv" else ",")

        try:
            da, db = read(a), read(b)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "kind": "table", "checks": [],
                    "notes": [f"读表失败：{type(e).__name__}: {e}"]}
        checks.append({"name": "行列数", "ok": da.shape == db.shape,
                       "detail": f"{da.shape} vs {db.shape}"})
        if da.shape == db.shape:
            diff = (da.fillna("") != db.fillna(""))
            mask = diff.values
            n = int(mask.sum())
            first = ""
            if n:
                # 不用 diff.stack()：全 False 的帧上它返回空表，再取 index 会抛 KeyError
                for r in range(mask.shape[0]):
                    row = mask[r]
                    hit = next((c for c in range(len(row)) if row[c]), None)
                    if hit is not None:
                        first = f"，首处 {diff.index[r]}/{diff.columns[hit]}"
                        break
            checks.append({"name": "逐格", "ok": n == 0,
                           "detail": f"{n} 个单元格不同{first}"})
        return {"ok": all(c["ok"] for c in checks), "kind": "table",
                "checks": checks, "notes": notes}

    # 兜底：按字节（分块比，别把两个大文件同时读进内存）
    same = _same_bytes(a, b)
    checks.append({"name": "字节", "ok": same,
                   "detail": "完全一致" if same else "字节不同（不同格式之间正常）"})
    return {"ok": same, "kind": "binary", "checks": checks, "notes": notes}
