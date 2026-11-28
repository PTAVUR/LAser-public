"""通用 TLV / 块-记录 编解码：不写代码也能处理一类私有格式。

## 为什么需要它

`formats.py` 只认"定长记录"（每条的字节数一样）。但嵌入式设备、配置文件的
私有格式大量是另一种样子：

    [tag u16][len u16][payload]          ← 块
    payload 里：[id u8][type u8][len u16][value]   ← 记录

Pocket Master 的 `.prst` 就是这样。每遇到一个就手写一份 Python 解析器，
既慢又容易错，而且下次换个设备又要重写。

这里做的是**结构探测**：扫开头一小段，找出一种"能正好把整个文件切完"的
分块方式，再试着把每块切成记录。切得干净就说明框架对了 —— 这是可验证的，
不是猜。切完存成 JSON，下次同一个格式直接按 JSON 编回去。

## 边界

- 只探测**一种**最常见的形状：定长 tag + 定长 len + 顺序排列，中间没有对齐填充。
- 不解释语义：`value` 会被分成整数 / 浮点数组 / 字符串 / 原始字节，
  但"这个字段叫音量"仍然要人（或上层代码）补。
- 探测失败就明说失败，不硬切。
"""

from __future__ import annotations

import struct
from typing import Any

MAX_BYTES = 4 * 1024 * 1024      # 超过 4MB 不做探测（扫一遍不值）
# 探测是"把文件按 8 种布局各切一遍、起点再扫 128 个"，所以**必须有硬上限**：
# 一个 32KB 的零填充文件曾让 detect 跑了 6 秒（4MB 要十几分钟）—— 每 2 字节切出
# 一个空块，块数随文件线性涨。真实格式的块数远小于这个量级。
MAX_BLOCKS = 4096        # 单次切分能得到的最多块数，超了就当"不是这种结构"
MAX_EMPTY_BLOCKS = 16    # 允许少量空块（真格式偶尔有），多了说明切错了


class TlvError(Exception):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint


def _walk(data: bytes, start: int, tag_len: int, len_len: int, endian: str):
    """从 start 开始按 [tag][len][payload] 走，必须正好走到文件末尾。

    切到 `MAX_BLOCKS` 个块、或空块超过 `MAX_EMPTY_BLOCKS` 就立刻放弃 ——
    零填充文件会切出上百万个空块，不设上限时一次探测能跑几分钟。
    """
    if start >= len(data):
        return None
    off, blocks, header = start, [], tag_len + len_len
    empty = 0
    while off < len(data):
        if off + header > len(data):
            return None
        tag = int.from_bytes(data[off:off + tag_len], endian)
        ln = int.from_bytes(data[off + tag_len:off + header], endian)
        if ln < 0 or off + header + ln > len(data):
            return None
        if ln == 0:
            empty += 1
            if empty > MAX_EMPTY_BLOCKS:
                return None
        blocks.append({"tag": tag, "value": data[off + header:off + header + ln]})
        if len(blocks) > MAX_BLOCKS:
            return None
        off += header + ln
    if off != len(data) or len(blocks) < 2:
        return None
    return blocks


def _walk_records(body: bytes):
    """把一块的 payload 切成 [id][type][len u16le][value]。全部切完才算数。"""
    off, recs = 0, []
    while off < len(body):
        if len(recs) >= 200000:
            return None          # 畸形/构造文件：别让 _score 反复生成百万级 dict
        if off + 4 > len(body):
            return None
        rid, typ = body[off], body[off + 1]
        ln = int.from_bytes(body[off + 2:off + 4], "little")
        if off + 4 + ln > len(body):
            return None
        recs.append({"id": rid, "type": typ, "value": body[off + 4:off + 4 + ln]})
        off += 4 + ln
    return recs          # 空块返回 []，解析失败返回 None —— 两者不能混


def _score(blocks: list[dict], start: int) -> tuple:
    """切得越整齐、**总记录数**越多、块越多，分数越高。

    这里数的是记录总数，不是"有记录的块数" —— 后者会让"把文件从更后面开始切、
    切出更多小块"的错误方案赢（实测把 .prst 切成 6 块 11 条，而不是 5 块 13 条）。
    """
    parsed = [_walk_records(b["value"]) for b in blocks]
    all_ok = all(x is not None for x in parsed)
    total = sum(len(x) for x in parsed if x)
    recs = [r for x in parsed if x for r in x]
    types = {r["type"] for r in recs}
    ids = [r["id"] for r in recs]

    # "长得像记录"的两条硬指标：
    # 1) 记录 id 通常很小（一个模块里几十条），出现 192 这种多半是切错了；
    # 2) type 是枚举，应该被复用；每条记录的 type 都不一样，说明这不是记录边界。
    id_ok = 1 if (not ids or max(ids) <= 64) else 0
    type_reuse = 1 if (len(recs) <= 1 or len(types) <= max(2, len(recs) // 2)) else 0
    plaus = id_ok + type_reuse

    # 空块是"切错位置"的典型症状：从头里多切出来的假块往往长度为 0。
    empty = sum(1 for b in blocks if not b["value"])
    return (1 if all_ok else 0, plaus, total, -empty, -len(blocks), -start)


def detect(data: bytes) -> dict | None:
    """探测分块方式。返回 None 表示"不是这种结构"，不抛异常。"""
    if not data or len(data) > MAX_BYTES:
        return None
    best = None
    # start 最多扫到 128：文件头通常很短，再长就不是"头"而是数据了
    for start in range(0, min(128, len(data) - 8)):
        for tag_len in (2, 1):
            for len_len in (2, 1):
                for endian in ("little", "big"):
                    blocks = _walk(data, start, tag_len, len_len, endian)
                    if not blocks:
                        continue
                    sc = _score(blocks, start)
                    if best is None or sc > best[0]:
                        best = (sc, start, tag_len, len_len, endian, blocks)
    if not best:
        return None
    sc, start, tag_len, len_len, endian, blocks = best
    # 至少要能切出 2 个块，而且其中一半以上能切成记录，才值得报告
    parsed = [_walk_records(b["value"]) for b in blocks]
    recs_ok = sum(1 for x in parsed if x is not None)
    total_recs = sum(len(x) for x in parsed if x)
    if len(blocks) < 2 or recs_ok < max(1, len(blocks) // 2):
        return None
    # **一条记录都没有 = 没有证据**。定长记录的文件几乎总能被"切"成几个空块：
    # 空 payload 会被 _walk_records 当成 []（合法），于是假阳性就赢了真正的
    # 定长推断（实测：PFS 定长文件被报成"4 块 0 条记录"）。
    # 真空块在真结构里是少数，整体 0 条记录说明这个切法没解释任何东西。
    if total_recs == 0:
        return None
    return {
        "format": "generic-tlv",
        "header_hex": data[:start].hex(),
        "container": {"start": start, "tag_bytes": tag_len,
                      "len_bytes": len_len, "endian": endian},
        "blocks": [
            {"tag": b["tag"],
             "records": [_encode_record(r) for r in (parsed[i] or [])],
             "raw_hex": "" if parsed[i] is not None else b["value"].hex()}
            for i, b in enumerate(blocks)
        ],
        "stats": {"blocks": len(blocks),
                  "records": sum(len(x) for x in parsed if x)},
    }


def _classify(value: bytes) -> tuple[str, Any]:
    """把一段值分成能编辑的类型。只做形态判断，不做语义判断。"""
    n = len(value)
    if n == 0:
        return "empty", None
    if n in (1, 2):
        return f"uint{n * 8}", int.from_bytes(value, "little")
    if n == 4:
        v = int.from_bytes(value, "little")
        # 4 字节既可能是计数，也可能是一段短字符串/一个 float。
        # 数值离谱（>1e7）就不当计数，免得把 "…EMQ" 显示成 1364018442。
        if v <= 10_000_000:
            return "uint32", v
        return "bytes", None
    if n == 8:
        v = int.from_bytes(value, "little")
        return ("uint64", v) if v < 2 ** 53 else ("bytes", None)
    if n % 4 == 0 and n >= 8:
        vals = struct.unpack(f"<{n // 4}f", value)
        finite = all(v == v and abs(v) != float("inf") for v in vals)
        # 0 是正常值（未使用的参数槽），不能因为 0 就判成"次正规数"；
        # 只拒绝**非零但极小**的，那是把整数硬读成浮点的典型征兆。
        sane = finite and all(abs(v) < 1e6 for v in vals)
        if sane and all(v == 0 or abs(v) > 1e-20 for v in vals):
            # 不要 round：f32 → double → f32 是精确往返，round 会改掉最低位
            return "float32[]", list(vals)
    stripped = value.rstrip(b"\x00")
    if stripped and all(32 <= b < 127 for b in stripped):
        return "ascii", stripped.decode("ascii")
    if all(b <= 32 for b in value):
        return "uint8[]", list(value)
    return "bytes", None


def _encode_record(rec: dict) -> dict:
    kind, val = _classify(rec["value"])
    item = {"id": rec["id"], "type": rec["type"], "size": len(rec["value"]),
            "kind": kind, "value": val, "hex": rec["value"].hex()}
    if kind == "bytes" and len(rec["value"]) in (4, 8):
        # 顺手给个人类提示：这 4 个字节如果按 float 读是多少（不参与编码）
        f = struct.unpack(f"<{len(rec['value']) // 4}f", rec["value"])[0]
        if f == f and abs(f) != float("inf") and 0 < abs(f) < 1e9:
            item["as_float"] = round(f, 6)
    return item


def describe(detected: dict) -> str:
    s = detected.get("stats") or {}
    c = detected["container"]
    return (f"{s.get('blocks', 0)} 个块、{s.get('records', 0)} 条记录；"
            f"头 {c['start']} 字节，tag {c['tag_bytes']} 字节 / len {c['len_bytes']} 字节"
            f"（{c['endian']}）")


def build(model: dict) -> bytes:
    """按 JSON 编回字节。所有值都参与，未知/原始字节用 hex 兜底。"""
    if not model.get("blocks"):
        raise TlvError("没有块数据，编不出来")
    c = model.get("container") or {}
    tag_len = int(c.get("tag_bytes") or 2)
    len_len = int(c.get("len_bytes") or 2)
    endian = c.get("endian") or "little"
    out = bytearray(bytes.fromhex(model.get("header_hex") or ""))
    for blk in model["blocks"]:
        if blk.get("records"):
            body = b"".join(_build_record(r) for r in blk["records"])
        else:
            body = bytes.fromhex(blk.get("raw_hex") or "")
        out += int(blk["tag"]).to_bytes(tag_len, endian)
        out += len(body).to_bytes(len_len, endian)
        out += body
    return bytes(out)


def _build_record(r: dict) -> bytes:
    size = int(r.get("size") or 0)
    kind = r.get("kind") or ""
    val = r.get("value")
    if kind.startswith("uint") and kind[4:].isdigit():
        n = int(kind[4:]) // 8
        raw = int(val or 0).to_bytes(n, "little", signed=False)
    elif kind == "float32[]":
        vals = list(val or [])
        raw = struct.pack(f"<{len(vals)}f", *[float(x) for x in vals])
    elif kind == "uint8[]":
        raw = bytes(int(x) & 0xFF for x in (val or []))
    elif kind == "ascii":
        raw = str(val or "").encode("ascii", "replace")
    elif kind == "empty":
        raw = b""
    else:
        raw = bytes.fromhex(r.get("hex") or "")
    if size and len(raw) < size:
        raw = raw.ljust(size, b"\x00")
    return bytes([int(r["id"]), int(r["type"])]) + len(raw).to_bytes(2, "little") + raw


def verify(data: bytes) -> dict:
    model = detect(data)
    if not model:
        return {"ok": False, "model": None,
                "error": "没探测出块/记录结构（可能不是 TLV，或中间有对齐填充）"}
    rebuilt = build(model)
    return {"ok": rebuilt == data, "model": model,
            "rebuilt": len(rebuilt), "size": len(data),
            "error": "" if rebuilt == data else "编回去的字节和原文件不一致"}
