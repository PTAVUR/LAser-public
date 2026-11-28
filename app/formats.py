"""私有二进制格式适配器：声明式 spec + 双向编解码 + 从样本里学草稿。

## 为什么是"声明式 spec"而不是生成的 Python 代码

从样本里学出来的东西如果是代码，就等于让程序**执行一段它自己刚编出来的逻辑**：
学歪了、样本带毒，代价不是"结果不对"而是"进程被接管"。所以学出来的产物是一份
JSON（头怎么排、记录多长、每个字段什么类型、校验位在哪），由这里的解释器执行。
spec 人能读、能改、能进版本库，出错时也是"第 17 条记录的 crc 对不上"这种话。

## 三个中间层，一条路

    私有 A ──decode──▶ 表格模型 ──encode──▶ 私有 B
                          │
                          ├──▶ csv / xlsx / json（通用格式）
                          └◀── csv / xlsx / json

"两个私有格式是不是同一个通用格式的变体"这件事，在这里不需要判断：
只要两边都能落到**表格模型**，就是直接转（A→模型→B）；落不到同一层的
（比如一个是表格、一个是键值 JSON），就先落通用格式再读回来 —— 路由会写明走了哪条。

## 边界

只支持**定长记录**（fixed stride）。变长记录（长度前缀、TLV、嵌套）现在学不出来，
`learn` 会明确说"这段形状不支持"，而不是硬编一个错的 spec。压缩/加密同理：
熵太高时直接拒绝，让人去走程序侧（Ghidra 那条线）。
"""
from __future__ import annotations

import csv
import json
import math
import re
import struct
import zlib
from functools import reduce
from pathlib import Path

from . import log

SCHEMA = 1
ADAPTER_DIR = "formats"          # workspace/formats/*.json
MAX_ROWS = 200000

# 字段类型 → (struct 格式字符, 字节数)。字节序单独加前缀。
_TYPES = {
    "u8": ("B", 1), "u16": ("H", 2), "u32": ("I", 4), "u64": ("Q", 8),
    "i8": ("b", 1), "i16": ("h", 2), "i32": ("i", 4), "i64": ("q", 8),
    "f32": ("f", 4), "f64": ("d", 8),
}


class FormatError(Exception):
    """给用户看的错误：message 说清哪一步不对，hint 说下一步该干什么。"""

    def __init__(self, message: str, hint: str = "", code: str = "FORMAT"):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.code = code


# ──────────────────────────────────────────────────────────── spec 装载

def spec_dirs() -> list[Path]:
    from .config import CONFIG

    return [Path(CONFIG.workspace) / ADAPTER_DIR,
            Path(__file__).resolve().parent.parent / "skills" / "convert" / "adapters"]


def _norm(spec: dict, path: Path | None = None) -> dict:
    """补默认值 + 基本校验。结构性问题返回带 error 的字典。

    **注意**：这里不吞掉所有异常 —— `int("36 字节")`、未知字段类型（`field_size`
    抛 FormatError）都会往外冒。`load_all` 必须自己兜住，否则一个手写坏的 spec
    会让整个技能不可用。
    """
    if not isinstance(spec, dict):
        return {"error": "spec 不是对象"}
    name = str(spec.get("name") or "").strip()
    rec = spec.get("record") or {}
    if not name:
        return {"error": "缺 name"}
    stride = int(rec.get("stride") or 0)
    if stride <= 0:
        return {"error": "record.stride 必须是正整数"}
    out = dict(spec)
    out["schema"] = int(spec.get("schema") or SCHEMA)
    out["name"] = name
    out["title"] = str(spec.get("title") or name)
    # 手写 spec 的人爱写 ">" / "<"（struct 的写法），学出来的写 "little"/"big"。
    # 两种都认：只认单词的话，手写的 `">"` 会被当成小端，解出来的记录数离谱，
    # 报错还只会说"记录数超上限"（实测踩过，查了半天）。
    _e = str(spec.get("endian") or "little").strip().lower()
    out["endian"] = ">" if (_e in (">", "be", "big", "bigendian")
                            or _e.startswith("big")) else "<"
    out["ext"] = [str(x).lower() if str(x).startswith(".") else "." + str(x).lower()
                  for x in (spec.get("ext") or [])]
    out["magic"] = str(spec.get("magic") or "")
    out["header"] = list(spec.get("header") or [])
    out["intermediate"] = str(spec.get("intermediate") or "table")
    out["record"] = dict(rec)
    out["record"]["stride"] = stride
    out["record"]["fields"] = list(rec.get("fields") or [])
    out["_path"] = str(path) if path else ""
    sizes = sum(field_size(f, out["endian"]) for f in out["record"]["fields"])
    check = out["record"].get("checksum")
    if check:
        sizes += int(check.get("length") or 4)
    if sizes != stride:
        out["error"] = (f"字段加起来 {sizes} 字节，但 stride 写的是 {stride}"
                        f"（有 {abs(stride - sizes)} 字节对不上）")
    return out


def load_all() -> list[dict]:
    """读所有 spec。坏文件跳过并记日志 —— 一个坏 spec 不能让整个技能不可用。

    `*.draft.json` 是自证没过的草稿（见 `learn`），**默认不加载**：
    它们能解不能编，被 `detect()` 命中后会把文件写坏。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for d in spec_dirs():
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.json")):
            if p.name.endswith(".draft.json"):
                continue
            try:
                raw = json.loads(p.read_text(encoding="utf-8-sig"))
                spec = _norm(raw, p)          # 也在 try 里：坏字段类型会抛 FormatError
            except Exception as e:  # noqa: BLE001
                log.exc("[formats]", e, note=f"spec 读不了或不合格式：{p.name}")
                continue
            if spec.get("error") or spec["name"] in seen:
                continue
            seen.add(spec["name"])
            out.append(spec)
    return out


def find(name_or_path: str) -> dict | None:
    """按名字、扩展名或文件内容找一个 spec。"""
    key = str(name_or_path or "").strip().lower()
    if not key:
        return None
    specs = load_all()
    for s in specs:
        if s["name"].lower() == key or s["title"].lower() == key:
            return s
    ext = "." + key.rsplit(".", 1)[-1] if "." in key else ""
    for s in specs:
        if ext and ext in s["ext"]:
            return s
    return None


def detect(data: bytes) -> dict | None:
    """按 magic 认。magic 为空的不参与自动识别（否则会乱认）。

    长 magic 优先：学出来的草稿可能只有 1 个字符（"P"），它排在前面就会
    把 "PFS1…" 认领走，之后按错的 stride 切。
    """
    specs = sorted(load_all(), key=lambda s: len(s.get("magic") or ""), reverse=True)
    for s in specs:
        m = s.get("magic") or ""
        if m and data.startswith(m.encode("utf-8", "replace")):
            return s
    return None


def field_size(f: dict, endian: str = "<") -> int:
    t = str(f.get("type") or "").lower()
    if t in _TYPES:
        return _TYPES[t][1]
    if t in ("ascii", "bytes"):
        n = int(f.get("size") or 0)
        if n <= 0:
            raise FormatError(f"字段 {f.get('name')} 是 {t}，必须写 size")
        return n
    raise FormatError(f"不认识的字段类型：{t or '（空）'}",
                      hint="可用：u8/u16/u32/u64/i8…i64/f32/f64/ascii/bytes")


# ──────────────────────────────────────────────────────────── 编解码

def _pack_field(f: dict, val, size: int, endian: str) -> bytes:
    """把一个值编成定长字节，越界/类型不对时抛 FormatError（不是 struct.error）。

    以前是裸 `struct.pack` + `int(float(val))`：
    - ascii 超长按**字节**截断，中文会被切成半个 UTF-8，写出去的文件再读回来是乱码；
    - 数字越界抛 struct.error，绕过 FormatError 的分类，用户看到 traceback；
    - 空单元格 `""` → `int(float(""))` → ValueError，同样不是 FormatError。
    转换工具最怕的就是"写坏了还报成功"，所以宁可在这里明确报错。
    """
    t = str(f.get("type") or "").lower()
    label = str(f.get("name") or t)
    if t == "ascii":
        raw = str("" if val is None else val).encode("utf-8")
        if len(raw) > size:
            raise FormatError(
                f"字段 {label} 的内容有 {len(raw)} 字节，超过能放的 {size} 字节",
                hint="中文一个字占 3 字节；缩短内容或把 spec 里的 size 改大",
                code="VALUE_TOO_LONG")
        return raw.ljust(size, b"\x00")
    if t == "bytes":
        try:
            raw = bytes.fromhex(str(val)) if isinstance(val, str) else bytes(val or b"")
        except (TypeError, ValueError) as e:
            raise FormatError(f"字段 {label} 不是合法的十六进制字节串：{val!r}",
                              code="BAD_VALUE") from e
        if len(raw) > size:
            raise FormatError(f"字段 {label} 有 {len(raw)} 字节，超过能放的 {size} 字节",
                              code="VALUE_TOO_LONG")
        return raw.ljust(size, b"\x00")

    try:
        if t.startswith("f"):
            num: float = float(val)
        elif isinstance(val, int) and not isinstance(val, bool):
            # 已经是 int 就**原样用**：走一遍 float 会把 >2^53 的值改写
            # （雪花 ID、纳秒时间戳会悄悄变成相邻的数）。
            num = val
        else:
            # 空字符串走 float() 会抛 ValueError，这里统一成 FormatError
            num = int(round(float(val)))
    except (TypeError, ValueError, OverflowError) as e:
        # OverflowError：整数大到 float() 都装不下（f32 字段收到天文数字时）
        raise FormatError(f"字段 {label} 的值 {val!r} 不是数字", code="BAD_VALUE") from e
    if t.startswith("f") and not math.isfinite(num):
        raise FormatError(f"字段 {label} 的值是 NaN/Inf，存不进 {t}", code="BAD_VALUE")
    try:
        return struct.pack(endian + _TYPES[t][0], num)
    except (struct.error, OverflowError) as e:
        raise FormatError(f"字段 {label} 的值 {val!r} 放不进 {t}（{e}）",
                          hint="检查这一列有没有超出类型的取值范围，或 spec 的类型选小了",
                          code="OUT_OF_RANGE") from e


def _read_header(spec: dict, data: bytes) -> tuple[dict, int]:
    endian, off, meta = spec["endian"], 0, {}
    for i, f in enumerate(spec["header"]):
        size = field_size(f, endian)
        if off + size > len(data):
            raise FormatError("文件比头还短", code="TRUNCATED")
        raw = data[off:off + size]
        name = str(f.get("name") or f"h{i}")
        t = str(f.get("type") or "").lower()
        if t == "ascii":
            meta[name] = raw.split(b"\x00")[0].decode("utf-8", "replace")
        elif t == "bytes":
            meta[name] = raw.hex()
        else:
            meta[name] = struct.unpack(endian + _TYPES[t][0], raw)[0]
        off += size
    return meta, off


def _header_bytes(spec: dict, meta: dict, count: int) -> bytes:
    endian, out = spec["endian"], bytearray()
    count_from = str(spec["record"].get("count_from") or "")
    for i, f in enumerate(spec["header"]):
        name = str(f.get("name") or f"h{i}")
        t = str(f.get("type") or "").lower()
        size = field_size(f, endian)
        is_count = bool(count_from) and name == count_from
        val = count if is_count else meta.get(name)
        if val is None:
            val = f.get("default")
        if val is None:
            # magic 字段的"默认值"就是 spec 自己声明的 magic；
            # 其余 ascii/bytes 默认空，数字默认 0。以前这里一律 0，
            # 写出来的文件开头是 "0\x00\x00\x00"，自己都认不出来。
            val = spec.get("magic", "") if name == "magic" else ("" if t in ("ascii", "bytes") else 0)
        try:
            out += _pack_field(f, val, size, endian)
        except FormatError as e:
            if not is_count:
                raise
            # 记录数放不进头里的字段：u16 头 + 70000 行这类，报清楚是哪件事
            raise FormatError(
                f"记录数 {val} 放不进头里的 {t} 字段（{e.message}）",
                hint="目标格式的记录数字段太窄，或者要写的行数真的超了",
                code="COUNT_OVERFLOW") from e
    return bytes(out)


def _checksum(spec: dict, rec: bytes) -> int | None:
    ck = spec["record"].get("checksum")
    if not ck:
        return None
    algo = str(ck.get("algo") or "crc32").lower()
    a, b = int(ck.get("over_from", 0)), int(ck.get("over_to", ck.get("at", len(rec))))
    chunk = rec[a:b]
    if algo == "crc32":
        return zlib.crc32(chunk) & 0xFFFFFFFF
    if algo == "sum":
        return sum(chunk) & int(ck.get("mask", 0xFFFFFFFF))
    if algo == "xor":
        v = 0
        for byte in chunk:
            v ^= byte
        return v
    raise FormatError(f"不认识的校验算法：{algo}")


def decode(spec: dict, data: bytes) -> tuple[list[str], list[dict], dict, list[str]]:
    """→ (列名, 行, meta, notes)。行里保存 checksum 之外的所有字段。"""
    endian = spec["endian"]
    rec = spec["record"]
    stride = int(rec["stride"])
    fields = rec.get("fields") or []
    ck = rec.get("checksum") or None
    ck_len = int(ck.get("length") or 4) if ck else 0
    notes: list[str] = []

    magic = spec.get("magic") or ""
    if magic and not data.startswith(magic.encode("utf-8", "replace")):
        raise FormatError(f"不是 {spec['name']} 的文件：开头不是 {magic!r}",
                          hint="先用 format_probe 确认它是哪种格式", code="BAD_MAGIC")

    meta, off = _read_header(spec, data)
    count = meta.get(str(rec.get("count_from"))) if rec.get("count_from") else None
    avail = (len(data) - off) // stride if stride else 0
    if count is None:
        count = avail
        notes.append("spec 没写记录数字段，按文件长度推算")
    count = int(count)
    if count < 0:
        # 负数是"字段按有符号读了"的典型症状。以前只在最后说一句"末尾还有 N 字节"，
        # 导出的是一张空表，而逐值核对又会把空表判成"通过"。
        raise FormatError(
            f"头里的记录数读出来是负数（{count}）",
            hint="spec 里记录数字段的类型多半写成了有符号（i16/i32），或者 endian 写反了",
            code="BAD_COUNT")
    if count > MAX_ROWS:
        raise FormatError(f"记录数 {count} 超过上限 {MAX_ROWS}", code="TOO_MANY")
    if count * stride > len(data) - off:
        raise FormatError(
            f"头里写 {count} 条，但文件只剩 {len(data) - off} 字节"
            f"（需要 {count * stride}）",
            hint=("数字离谱时先看 spec 的 endian 是不是写反了 —— 大小端读错，"
                  "记录数会变成一个天文数字"),
            code="TRUNCATED")

    columns = [str(f.get("name") or f"f{i}") for i, f in enumerate(fields)]
    rows: list[dict] = []
    bad_ck = 0
    for n in range(count):
        base = off + n * stride
        rec_bytes = data[base:base + stride]
        cur = 0
        row: dict = {"_idx": n}
        for i, f in enumerate(fields):
            size = field_size(f, endian)
            # 必须用 columns[i]：以前用 f"f{len(row)}"，而 row 里已经有 _idx，
            # 于是第一个没起名的字段的行键是 f1、列名是 f0 —— 导出时整列是空的。
            name = columns[i]
            t = str(f.get("type") or "").lower()
            raw = rec_bytes[cur:cur + size]
            if t == "ascii":
                row[name] = raw.split(b"\x00")[0].decode("utf-8", "replace").rstrip()
            elif t == "bytes":
                row[name] = raw.hex()
            else:
                row[name] = struct.unpack(endian + _TYPES[t][0], raw)[0]
            cur += size
        if ck:
            expect = _checksum(spec, rec_bytes)
            got = int.from_bytes(rec_bytes[cur:cur + ck_len],
                                 "big" if endian == ">" else "little")
            if expect != got:
                bad_ck += 1
            row["_crc_ok"] = expect == got
        rows.append(row)

    tail = len(data) - (off + count * stride)
    if tail:
        notes.append(f"末尾还有 {tail} 字节没被 spec 覆盖（可能是对齐填充或第 {count + 1} 条记录）")
    if bad_ck:
        notes.append(f"{bad_ck}/{count} 条记录的校验对不上 —— spec 里某个字段可能认错了")
    return columns, rows, meta, notes


def encode(spec: dict, columns: list[str], rows: list[dict], meta: dict | None = None) -> bytes:
    endian = spec["endian"]
    rec = spec["record"]
    stride = int(rec["stride"])
    fields = rec.get("fields") or []
    ck = rec.get("checksum") or None
    ck_len = int(ck.get("length") or 4) if ck else 0
    ck_at = int(ck.get("at", stride - ck_len)) if ck else stride

    if len(rows) > MAX_ROWS:
        raise FormatError(f"要写 {len(rows)} 行，超过上限 {MAX_ROWS}", code="TOO_MANY")
    out = bytearray(_header_bytes(spec, meta or {}, len(rows)))
    for n, row in enumerate(rows):
        buf = bytearray()
        for i, f in enumerate(fields):
            name = str(f.get("name") or f"f{i}")
            size = field_size(f, endian)
            # 两个私有格式的字段名往往对不上（一个是学出来的 f4，一个是人手写的 amount）。
            # 先按名字找，找不到就按**位置**对齐 —— "同一个通用格式的变体"通常字段顺序一致，
            # 位置对齐比报错放弃实用得多。真对不上时，调用方可以显式给 mapping。
            if name in row:
                val = row[name]
            elif i < len(columns) and columns[i] in row:
                val = row[columns[i]]
            else:
                val = f.get("default", 0)
            buf += _pack_field(f, val, size, endian)
        if ck:
            pad = ck_at - len(buf)
            if pad > 0:
                buf += b"\x00" * pad
            val = _checksum(spec, bytes(buf))
            buf += int(val).to_bytes(ck_len, "big" if endian == ">" else "little")
        if len(buf) != stride:
            raise FormatError(f"第 {n + 1} 条编出来 {len(buf)} 字节，stride 是 {stride}")
        out += buf
    return bytes(out)


# ──────────────────────────────────────────────────────────── 通用格式

COMMON = {"csv", "xlsx", "json", "tsv"}


def _to_common(columns: list[str], rows: list[dict], fmt: str, out: Path) -> Path:
    cols = [c for c in columns]
    if fmt in ("csv", "tsv"):
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter="\t" if fmt == "tsv" else ",")
            w.writerow(cols)
            for r in rows:
                w.writerow([r.get(c, "") for c in cols])
        return out
    if fmt == "json":
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps([{c: r.get(c) for c in cols} for r in rows],
                                  ensure_ascii=False, indent=1), encoding="utf-8")
        return out
    if fmt == "xlsx":
        import pandas as pd

        out.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{c: r.get(c) for c in cols} for r in rows]).to_excel(out, index=False)
        return out
    raise FormatError(f"还不支持写 {fmt}", hint="可用：csv / tsv / json / xlsx")


def _from_common(src: Path) -> tuple[list[str], list[dict]]:
    suf = src.suffix.lower()
    if suf in (".csv", ".tsv"):
        # 只认 UTF-8 时，中文 Excel 导出的 GBK CSV 会直接 UnicodeDecodeError ——
        # Windows 上这是最常见的一种"读不了"。
        last: Exception | None = None
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                with src.open("r", encoding=enc, newline="") as f:
                    rd = csv.DictReader(f, delimiter="\t" if suf == ".tsv" else ",")
                    return list(rd.fieldnames or []), [dict(r) for r in rd]
            except UnicodeDecodeError as e:
                last = e
        raise FormatError(f"{src.name} 的编码认不出来（试过 UTF-8 / GBK）",
                          hint="用记事本「另存为」选 UTF-8 再试一次",
                          code="BAD_ENCODING") from last
    if suf == ".json":
        data = json.loads(src.read_text(encoding="utf-8-sig"))
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise FormatError("JSON 中间格式必须是非空对象数组", code="BAD_COMMON")
        cols: list[str] = []
        for row in data:
            for k in row:
                if k not in cols:
                    cols.append(k)
        return cols, data
    if suf == ".xlsx":
        import pandas as pd

        df = pd.read_excel(src)
        return [str(c) for c in df.columns], df.to_dict(orient="records")
    raise FormatError(f"读不了这种中间格式：{suf}", hint="可用：csv / tsv / json / xlsx")


# ──────────────────────────────────────────────────────────── 转换 / 探测

def convert(src: Path, target: str, out: Path) -> dict:
    """私有 ↔ 通用、私有 ↔ 私有，全走表格模型。返回带 route 的结果。"""
    try:
        size = src.stat().st_size
    except OSError as e:
        raise FormatError(f"读不到源文件：{src.name}", code="SOURCE_UNREADABLE") from e
    if size > 256 * 1024 * 1024:
        raise FormatError("源文件超过 256MB，先抽样/拆分再转换",
                          code="SOURCE_TOO_BIG")
    if src.suffix.lower() in (".xlsx", ".xlsm") and size > 64 * 1024 * 1024:
        raise FormatError("Excel 源文件超过 64MB，先另存为 csv 或抽样再转换",
                          code="SOURCE_TOO_BIG")
    if src.suffix.lower() in (".xlsx", ".xlsm"):
        from .preview import _office_guard
        bad = _office_guard(src)
        if bad:
            raise FormatError(bad, code="SOURCE_TOO_BIG")
    tkey = target.lower().lstrip(".")
    # 源已经是通用格式时不必整份读进来：`_from_common` 会自己流式读一遍。
    # 以前不管什么源都先 read_bytes()，一个 500MB 的 CSV 等于读两遍、占两份内存。
    if src.suffix.lower().lstrip(".") in COMMON:
        data = b""
        spec = None
    else:
        data = src.read_bytes()
        spec = detect(data) or find(src.name) or find(src.suffix)
    target_spec = None if tkey in COMMON else (
        find(target) or find("." + target.lower().lstrip(".")))

    if spec is None and target_spec is None:
        raise FormatError("这个源文件和目标都不是已登记的私有格式",
                          hint="先用 format_probe 看看它是什么；不认识就让 format_learn 学一个",
                          code="NO_ADAPTER")

    # 源：私有 → 表格；通用 → 表格
    if spec is not None:
        columns, rows, meta, notes = decode(spec, data)
        route = [spec["name"], "表格模型"]
    else:
        columns, rows = _from_common(src)
        notes, route = [], [src.suffix.lstrip("."), "表格模型"]

    # 目标：通用 / 私有
    if target_spec is not None:
        payload = encode(target_spec, columns, rows, meta=None)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(payload)
        route += [target_spec["name"]]
        ext = (target_spec["ext"] or [".bin"])[0]
    elif tkey in COMMON:
        _to_common(columns, rows, tkey, out)
        route += [tkey]
        ext = "." + tkey
    else:
        raise FormatError(f"没有叫「{target}」的私有格式，也不在 csv/tsv/json/xlsx 里",
                          hint="先 format_kinds 看有哪些；要新增就用 format_learn",
                          code="NO_TARGET")

    return {"out": str(out), "route": " → ".join(route), "rows": len(rows),
            "columns": columns, "notes": notes,
            "out_name": out.name, "ext": ext}


def probe(path: Path) -> dict:
    # 只读前 4KB：以前是 read_bytes()，一个 2GB 的候选文件会被整份读进内存，
    # 而这里用到的只有魔数和可打印率。
    size = path.stat().st_size
    with path.open("rb") as f:
        data = f.read(4096)
    spec = detect(data)
    head = data[:256]
    printable = sum(1 for b in data if 32 <= b < 127 or b in (9, 10, 13))
    ratio = printable / max(1, len(data))
    info = {
        "size": size,
        "magic_hex": head[:16].hex(" "),
        "magic_ascii": "".join(chr(b) if 32 <= b < 127 else "." for b in head[:16]),
        "printable_ratio": round(ratio, 3),
        "adapter": spec["name"] if spec else "",
        "title": spec["title"] if spec else "",
        "columns": [str(f.get("name") or f"f{i}")
                    for i, f in enumerate((spec or {}).get("record", {}).get("fields") or [])],
    }
    if not spec and ratio > 0.95:
        info["hint"] = "看起来是纯文本，直接用 read_text；不用当二进制拆"
    elif not spec:
        info["hint"] = "没有适配器：format_learn 拿 2 份以上样本学一个草稿"
    return info


# ──────────────────────────────────────────────────────────── 从样本里学

def _divisors(n: int) -> list[int]:
    """n 的所有因数（从大到小），用来枚举"真实步长可能是 gcd 的几分之一"。"""
    out = [d for d in range(min(n, 4096), 3, -1) if n % d == 0]
    return out or [n]


def _find_count(blobs: list[bytes], ns: list[int], header: int):
    """头里哪个偏移上的 u32/u16 等于记录条数。"""
    for off in range(0, max(0, header - 1)):
        for t, size in (("u32", 4), ("u16", 2)):
            if off + size > header:
                continue
            if all(int.from_bytes(b[off:off + size], "little") == n
                   for b, n in zip(blobs, ns)):
                return off, t
    return None


def _printable_run(data: bytes, base: int, rel: int, stride: int, limit: int,
                   n: int) -> int:
    """从第 base+rel 字节起，判断这里是不是一个定长字符串字段。

    三条都要满足，少一条就宁可当二进制（当二进制是**无损**的，当字符串会把
    编码不回去的字节悄悄改掉）：
      1. 每一格都是可打印字符 / NUL / UTF-8 高位字节；
      2. 第一格不是 NUL —— 否则说明这是上一个字段的尾巴；
      3. 截到第一个 NUL 之后能**严格**按 UTF-8 解出来。
    """
    # 记录数按"扣掉头之后还剩几条"算。调用方传进来的 n 曾用 len//stride（没扣头），
    # 头部比一条记录还长时就会越界读（实测 IndexError）。
    if stride <= 0 or n <= 0 or base < 0 or rel < 0:
        return 0
    n = min(n, (len(data) - base - rel) // stride)
    if n <= 0:
        return 0
    width = 0
    while width < 32 and rel + width < limit:
        ok = 0
        for k in range(n):
            b = data[base + k * stride + rel + width]
            if 32 <= b < 127 or b == 0 or b >= 0x80:
                ok += 1
        if ok < max(1, int(n * 0.8)):
            break
        width += 1
    if width < 3:
        return 0
    firsts = [data[base + k * stride + rel] for k in range(n)]
    if sum(1 for b in firsts if b >= 32) < max(1, int(n * 0.8)):
        return 0
    good = 0
    for k in range(n):
        chunk = data[base + k * stride + rel: base + k * stride + rel + width]
        try:
            if len(chunk.split(b"\x00")[0].decode("utf-8")) >= 2:
                good += 1
        except UnicodeDecodeError:
            continue
    return width if good >= max(1, int(n * 0.8)) else 0


def learn(paths: list[Path], name: str, save: bool = True) -> dict:
    """从多份样本推一份 spec 草稿。只做定长记录；不确定就明说。"""
    name = str(name or "").strip()
    if (not name or len(name) > 40 or name in (".", "..")
            or not re.fullmatch(r"[\w.\- ]+", name)
            or ".." in Path(name).parts or Path(name).is_absolute()):
        raise FormatError("格式名只能包含字母/数字/下划线/点/连字符，不能是路径",
                          code="BAD_NAME")
    if len(paths) > 8:
        raise FormatError("一次最多用 8 份样本学习", code="TOO_MANY_SAMPLES")
    # 样本是要整份读进来做差分的：给一个 2GB 的库文件会直接把内存吃满
    total = 0
    for p in paths:
        try:
            size = p.stat().st_size
        except OSError as e:
            raise FormatError(f"样本读不到：{p.name}", code="SAMPLE_UNREADABLE") from e
        if size > 64 << 20:
            raise FormatError(
                f"样本 {p.name} 有 {size / 1048576:.0f}MB，太大",
                hint="用原程序只导出几十条记录的一小份（同一种格式）再学",
                code="SAMPLE_TOO_BIG")
        total += size
    if total > 128 << 20:
        raise FormatError("样本总大小超过 128MB，先裁小一点", code="SAMPLES_TOO_BIG")
    blobs = [p.read_bytes() for p in paths]
    if len(blobs) < 2:
        raise FormatError("至少要 2 份样本才谈得上推断",
                          hint="最好让原程序只改一个选项再导一份，差异越小越好",
                          code="NEED_SAMPLES")
    sizes = sorted(len(b) for b in blobs)
    # `ns` 是按 sizes（已排序）算出来的，拿去比对的 blobs 必须同序。
    # 以前直接传 blobs，用户给的顺序一大一小就永远匹配不上，退化成
    # "整块头当常量"，第二份样本的条数当场就错，而且这份 spec 会被保存。
    blobs_by_size = sorted(blobs, key=len)
    deltas = [b - a for a, b in zip(sizes, sizes[1:]) if b > a]
    if not deltas:
        raise FormatError("几份样本大小完全一样，靠长度推不出记录步长",
                          hint="换一组记录条数不同的样本；或者手动写 spec",
                          code="SAME_SIZE")
    stride = reduce(math.gcd, deltas)
    if stride < 2 or stride > 4096:
        raise FormatError(f"推出来的步长 {stride} 不像记录长度", code="BAD_STRIDE")

    # gcd 只是"真实步长的整数倍"的可能性很大：样本条数都差 3 条时，差值 gcd
    # 会是 3×步长（第一次实测就撞上：9/12/15/18 条 → gcd 108，真实 36）。
    # 用头里的**记录数字段**来定夺：只有正确的步长，算出来的条数才等于头里那个数。
    base = blobs[0]
    picked = None
    for s_cand in _divisors(stride):
        for h in range(0, min(s_cand * 2, 512)):
            if any((size - h) % s_cand for size in sizes):
                continue
            ns = [(size - h) // s_cand for size in sizes]
            if min(ns) <= 0:
                continue
            hit = _find_count(blobs_by_size, ns, h)
            if hit:
                picked = (s_cand, h, ns, hit)
                break
        if picked:
            break
    if picked:
        stride, header, n_recs, (count_off, count_type) = picked
    else:
        header = next((off for off in range(0, min(stride * 2 + 1, 512))
                       if all((s - off) % stride == 0 for s in sizes)), None)
        if header is None:
            raise FormatError("找不到能整除的头长度", code="BAD_HEADER")
        n_recs = [(s - header) // stride for s in sizes]
        if min(n_recs) <= 0:
            raise FormatError("推算出来的记录数是 0", code="BAD_HEADER")
        count_off, count_type = None, "u32"

    header_spec: list[dict] = []
    if count_off is None:
        header_spec.append({"name": "head", "type": "bytes", "size": header,
                            "default": base[:header].hex()})
    else:
        if count_off:
            header_spec.append({"name": "head", "type": "bytes", "size": count_off,
                                "default": base[:count_off].hex()})
        header_spec.append({"name": "count", "type": count_type})
        tail = header - count_off - (4 if count_type == "u32" else 2)
        if tail:
            start = count_off + (4 if count_type == "u32" else 2)
            header_spec.append({"name": "head_tail", "type": "bytes", "size": tail,
                                "default": base[start:header].hex()})

    # magic 只认开头连续的可见 ASCII：认出来才能自动识别，认不出就留空
    magic = ""
    pre = 0
    while pre < min(len(b) for b in blobs) and blobs[0][pre] == blobs[min(1, len(blobs)-1)][pre] \
            and all(b[pre] == blobs[0][pre] for b in blobs):
        pre += 1
    lead = blobs[0][:pre]
    cut = 0
    while cut < len(lead) and 32 <= lead[cut] < 127:
        cut += 1
    if cut >= 2:
        magic = lead[:cut].decode("ascii")

    # 校验位：记录末尾 4 字节是不是 crc32(前面)
    ck = None
    if stride >= 8:
        ok = sum(1 for b in blobs for i in range(((len(b) - header) // stride))
                 if int.from_bytes(b[header + i * stride + stride - 4: header + (i + 1) * stride],
                                   "little") == (zlib.crc32(b[header + i * stride:
                                                             header + i * stride + stride - 4]) & 0xFFFFFFFF))
        total = sum((len(b) - header) // stride for b in blobs)
        if total and ok / total > 0.95:
            ck = {"algo": "crc32", "at": stride - 4, "length": 4,
                  "over_from": 0, "over_to": stride - 4}

    data_len = stride - (ck["length"] if ck else 0)
    fields: list[dict] = []
    off = 0
    while off < data_len:
        width = _printable_run(base, header, off, stride, data_len,
                               min(max(1, (len(base) - header) // stride), 8))
        if width:
            fields.append({"name": f"s{off}", "type": "ascii", "size": width})
            off += width
            continue
        remain = data_len - off
        if remain >= 4:
            vals = [b[header + i * stride + off: header + i * stride + off + 4]
                    for b in blobs for i in range(min(8, (len(b) - header) // stride))]
            first_ints = [int.from_bytes(base[header + i * stride + off:
                                              header + i * stride + off + 4], "little")
                          for i in range(min(8, (len(base) - header) // stride))]
            ints = [int.from_bytes(v, "little") for v in vals]
            floats = [struct.unpack("<f", v)[0] for v in vals]
            # 单调性只在同一份文件里看：跨文件比会被"编号从头开始"打断
            mono = (all(first_ints[i] < first_ints[i + 1] for i in range(len(first_ints) - 1))
                    if len(first_ints) > 2 else False)
            sane_f = all(math.isfinite(x) and abs(x) < 1e9 for x in floats)
            if mono and ints[0] < 1000:
                fields.append({"name": f"id{off}", "type": "u32"})
            elif sane_f and any(abs(x - round(x)) > 1e-6 for x in floats):
                fields.append({"name": f"f{off}", "type": "f32"})
            else:
                fields.append({"name": f"u{off}", "type": "u32"})
            off += 4
        else:
            fields.append({"name": f"b{off}", "type": "bytes", "size": remain})
            off += remain

    spec = {
        "schema": SCHEMA, "name": name, "title": f"{name}（自动推断）",
        "ext": sorted({p.suffix.lower() for p in paths if p.suffix}), "magic": magic,
        "endian": "little", "header": header_spec,
        "record": {"stride": stride, "count_from": "count" if count_off is not None else "",
                   "fields": fields},
        "intermediate": "table",
        "note": "自动推断的草稿：字段名是偏移量，语义要人来补；改完用 format_convert 验一遍",
    }
    if ck:
        spec["record"]["checksum"] = ck
    norm = _norm(spec)

    # 自证：解 → 编 → 逐字节比。过不了就还是草稿，别让人以为能用
    exact = 0
    total_bytes = 0
    first_bad = None
    for p, blob in zip(paths, blobs):
        try:
            cols, rows, meta, _ = decode(norm, blob)
            again = encode(norm, cols, rows, meta)
        except Exception as e:  # noqa: BLE001
            return {"spec": norm, "error": f"自证失败（{p}）：{type(e).__name__}: {e}",
                    "saved": False}
        total_bytes += len(blob)
        if again == blob:
            exact += len(blob)
        elif first_bad is None:
            first_bad = next((i for i in range(min(len(again), len(blob)))
                              if again[i] != blob[i]), min(len(again), len(blob)))
    ratio = exact / max(1, total_bytes)

    # 自证没过**不能**存成正式 spec：它会立刻被 `detect()` 按 magic 命中，
    # 下一次转换就静默使用一份"能解不能编"的规则，把用户的文件写坏。
    # 存成 `.draft.json`（`load_all` 默认跳过）既留了可编辑的草稿，又不会被误用。
    saved = False
    replaced = False
    if save:
        d = spec_dirs()[0]
        d.mkdir(parents=True, exist_ok=True)
        fname = f"{name}.json" if ratio >= 1.0 else f"{name}.draft.json"
        target = d / fname
        text = json.dumps(norm, ensure_ascii=False, indent=1)
        if target.is_file():
            # 同名 spec 已存在（可能是用户手改过的）：先留一份 .bak 再覆盖，
            # 否则"再学一次"会把手工补的字段名/类型静默冲掉。
            try:
                same = target.read_text(encoding="utf-8") == text
            except OSError:
                same = False
            if not same:
                try:
                    target.replace(target.with_name(fname + ".bak"))
                    replaced = True
                except OSError:
                    pass
        target.write_text(text, encoding="utf-8")
        saved = ratio >= 1.0

    return {"spec": norm, "saved": saved, "replaced": replaced,
            "draft_path": "" if ratio >= 1.0 else f"{name}.draft.json",
            "roundtrip": round(ratio, 4),
            "first_bad_offset": first_bad,
            "stride": stride, "header": header,
            "fields": [{"name": f["name"], "type": f["type"],
                        "size": field_size(f, "<")} for f in fields],
            "checksum": bool(ck), "count_field": count_off is not None}
