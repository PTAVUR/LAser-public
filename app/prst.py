"""Sonicake Pocket Master 的 `.prst` 预设：解析成结构化数据，再编回去。

## 为什么值得单独写一个

这个格式本身不难，难在它**不是定长记录**：`formats.py` 那套 spec 描述不了
「块 → 记录 → 变长值」的三层结构。硬套只会把文件读错，所以单独一个编解码器。

## 结构（从真实文件 + PocketEdit 的 SysEx 文档对出来的）

    0x00  16 字节   设备名 "Pocket Master"
    0x10  u32       保留（0）
    0x14  u8        版本（2）
    0x15  4 字节    标志（ff ff ff ff）
    0x19  16 字节   预设名
    0x29  开始，块序列，直到文件结束：
          [tag u16 LE][len u16 LE][payload]
          payload 里是记录序列：
          [id u8][type u8][len u16 LE][value len 字节]

已知的块（Pocket Master）：

| tag    | 内容 |
|--------|------|
| 0x00ff | 2 条元信息，第 2 条带 4 字节 "…EMQ" |
| 0x0000 | 3 个计数：10 个模块 / 8 个参数槽 / 2 |
| 0x0001 | 2 个值：音量（0-100）、BPM |
| 0x0002 | 预设号、10 字节信号链、40 字节模块块、80 个 float |
| 0x0003 | 8 字节尾部（本样本全 0） |

80 个 float = 10 个模块 × 8 个参数槽，按模块顺序排。这一点不是猜的：
EQ 那组是 `0, -10, -4, 0, 8, 50`，正好对应 GT EQ 的 125Hz/400Hz/800Hz/
1.6kHz/4kHz/Vol 六个参数；延迟那组 `13, 400, 30` 对应 Mix/Time/F.Back。

## 40 字节模块块没有解开

`1b 00 00 00 1a 00 00 00 …` 这 40 字节，既不像效果库里的签名（签名的前缀是
03=AMP、07=IR、0A=EQ，长度 2-8 字节不等），也对不上 10×4 的任何整齐分组。
公开资料里没有说明，样本又只有一份（没法靠差异定位）。所以**原样保留**，
不假装知道它是什么 —— 写回去时按字节照抄，保证不破坏预设。

## 能保证什么

`build(parse(x)) == x`：解出来的每个字段（包括没解释的那 40 字节）都参与编码，
逐字节一致。这能证明"转换没丢东西"，但**证明不了"装到效果器上能响"** ——
那要真机导入，程序这边做不到。
"""

from __future__ import annotations

import hashlib
import struct

MAGIC = b"Pocket Master"
HEADER_LEN = 0x29
MODULES = ["NR", "FX1", "DRV", "AMP", "IR", "EQ", "FX2", "DLY", "RVB", "Clone"]
PARAM_SLOTS = 8
TAG_META, TAG_COUNTS, TAG_GLOBAL, TAG_PRESET, TAG_TAIL = 0x00FF, 0x0000, 0x0001, 0x0002, 0x0003


class PrstError(Exception):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint


def _u16(b: bytes) -> int:
    return int.from_bytes(b[:2], "little")


def _u32(b: bytes) -> int:
    return int.from_bytes(b[:4], "little")


def _name(raw: bytes) -> str:
    return raw.split(b"\x00")[0].decode("utf-8", "replace").strip()


def parse(data: bytes) -> dict:
    """→ 结构化模型。所有已知字段解码，未知的保持 hex。"""
    if len(data) > 64 * 1024 * 1024:
        raise PrstError("预设文件超过 64MB，拒绝解析", "确认选的是预设文件")
    if len(data) < HEADER_LEN:
        raise PrstError(f"文件只有 {len(data)} 字节，连头都不够", "确认文件没被截断")
    if not data.startswith(MAGIC):
        raise PrstError(f"开头不是 {MAGIC!r}", "这多半不是 Pocket Master 的预设文件")

    device = _name(data[0:16])
    reserved = _u32(data[16:20])
    version = data[20]
    flags = data[21:25].hex()
    preset_name = _name(data[25:41])

    blocks: list[dict] = []
    off = HEADER_LEN
    total_records = 0
    while off < len(data):
        if len(blocks) >= 100000:
            raise PrstError("块数超过上限，拒绝解析", "文件可能被构造过")
        if off + 4 > len(data):
            raise PrstError(f"块头在 {off:#x} 处断了", "文件可能被截断")
        tag = _u16(data[off:off + 2])
        ln = _u16(data[off + 2:off + 4])
        body = data[off + 4:off + 4 + ln]
        if len(body) != ln:
            raise PrstError(f"块 {tag:#06x} 声明 {ln} 字节，实际只有 {len(body)}",
                            "文件被截断，或者不是这个格式")
        recs, pos = [], 0
        while pos < len(body):
            if total_records >= 1_000_000:
                raise PrstError("记录数超过上限，拒绝解析", "文件可能被构造过")
            if pos + 4 > len(body):
                raise PrstError(f"块 {tag:#06x} 里第 {len(recs) + 1} 条记录头不完整")
            rid, typ = body[pos], body[pos + 1]
            rlen = _u16(body[pos + 2:pos + 4])
            val = body[pos + 4:pos + 4 + rlen]
            if len(val) != rlen:
                raise PrstError(f"块 {tag:#06x} 的记录 {rid} 值不完整")
            recs.append({"id": rid, "type": typ, "value": val})
            total_records += 1
            pos += 4 + rlen
        blocks.append({"tag": tag, "records": recs})
        off += 4 + ln

    model: dict = {
        "format": "sonicake-pocket-master",
        "device": device,
        "reserved": reserved,
        "version": version,
        "flags": flags,
        "preset_name": preset_name,
        "blocks": blocks,
        "counts": None, "volume": None, "tempo": None,
        "preset_ref": None, "chain": [], "module_blob": "",
        "params": [], "unknown": {},
    }

    by_tag = {b["tag"]: b for b in blocks}
    if TAG_COUNTS in by_tag:
        model["counts"] = [_u32(r["value"]) if len(r["value"]) >= 4 else int.from_bytes(r["value"], "little")
                           for r in by_tag[TAG_COUNTS]["records"]]
    if TAG_GLOBAL in by_tag:
        g = [_u32(r["value"]) if len(r["value"]) >= 4 else int.from_bytes(r["value"], "little")
             for r in by_tag[TAG_GLOBAL]["records"]]
        if g:
            model["volume"] = g[0]
        if len(g) > 1:
            model["tempo"] = g[1]
    if TAG_PRESET in by_tag:
        recs = by_tag[TAG_PRESET]["records"]
        if recs:
            model["preset_ref"] = _u32(recs[0]["value"]) if len(recs[0]["value"]) >= 4 else None
            model["unknown"]["block_0x02_value1"] = model["preset_ref"]
        if len(recs) > 1:
            model["chain"] = list(recs[1]["value"])
        if len(recs) > 2:
            model["module_blob"] = recs[2]["value"].hex()
            model["unknown"]["module_blob_hex"] = model["module_blob"]
        if len(recs) > 3 and len(recs[3]["value"]) % 4 == 0:
            model["params"] = list(struct.unpack(f"<{len(recs[3]['value']) // 4}f",
                                                 recs[3]["value"]))
    if TAG_META in by_tag:
        model["unknown"]["meta_hex"] = [r["value"].hex() for r in by_tag[TAG_META]["records"]]
    if TAG_TAIL in by_tag:
        model["unknown"]["tail_hex"] = [r["value"].hex() for r in by_tag[TAG_TAIL]["records"]]

    model["modules"] = _modules(model)
    return model


def _modules(model: dict) -> list[dict]:
    """把 80 个 float 按 10 个模块切开，并标出用了几个参数槽。"""
    params = model.get("params") or []
    out = []
    for i, role in enumerate(MODULES):
        vals = params[i * PARAM_SLOTS:(i + 1) * PARAM_SLOTS]
        used = 0
        for n, v in enumerate(vals):
            if v != 0:
                used = n + 1
        out.append({"slot": i, "role": role,
                    "params": vals, "used": used,
                    # 没用的槽位是不是 0，能看出"参数个数"这个推断对不对
                    "trailing_zero": all(v == 0 for v in vals[used:])})
    return out


def _record(rid: int, typ: int, value: bytes) -> bytes:
    """[id u8][type u8][len u16][value]。长度超 u16 会抛 OverflowError，
    换成一句人话 —— 用户改 JSON 时很容易把某个值写长。"""
    if len(value) > 0xFFFF:
        raise PrstError(f"记录 {rid} 的值有 {len(value)} 字节，超过 65535 的上限",
                        hint="检查 JSON 里这个块是不是被拼长了")
    return bytes([rid, typ]) + len(value).to_bytes(2, "little") + value


def _int_record(rid: int, typ: int, value: int) -> bytes:
    return _record(rid, typ, value.to_bytes(4, "little"))


def build(model: dict) -> bytes:
    """从模型编回字节。所有字段都参与，包括没解释的 40 字节与尾部。"""
    name = str(model.get("preset_name") or "").encode("utf-8")[:16]
    device = str(model.get("device") or "Pocket Master").encode("utf-8")[:16]
    out = bytearray(device.ljust(16, b"\x00"))
    out += int(model.get("reserved") or 0).to_bytes(4, "little")
    out += bytes([int(model.get("version") or 2)])
    out += bytes.fromhex(str(model.get("flags") or "ffffffff"))
    out += name.ljust(16, b"\x00")

    # 块按原顺序写；已知块用解码后的值重编码，未知块用原记录
    for blk in model["blocks"]:
        tag = int(blk["tag"])
        recs = blk["records"]
        if tag == TAG_COUNTS and model.get("counts") is not None:
            body = b"".join(_int_record(r["id"], r["type"], int(v))
                            for r, v in zip(recs, model["counts"]))
        elif tag == TAG_GLOBAL and model.get("volume") is not None:
            vals = [model.get("volume"), model.get("tempo")]
            body = b"".join(_int_record(r["id"], r["type"], int(v))
                            for r, v in zip(recs, vals) if v is not None)
        elif tag == TAG_PRESET and model.get("chain"):
            # 记录条数必须够：`parse` 在只有 2 条记录时也会设上 chain，
            # 这里原来直接取 recs[2]/recs[3]，一个畸形预设就能把 verify 打成 IndexError。
            if len(recs) < 4:
                raise PrstError(
                    f"预设块（0x0002）只有 {len(recs)} 条记录，正常应有 4 条",
                    hint="文件结构和已知样本不一致，别用它写回；先在目标软件里重新导一份")
            body = _int_record(recs[0]["id"], recs[0]["type"], int(model.get("preset_ref") or 0))
            body += _record(recs[1]["id"], recs[1]["type"], bytes(model["chain"]))
            blob = bytes.fromhex(str(model.get("module_blob") or ""))
            body += _record(recs[2]["id"], recs[2]["type"], blob)
            vals = model.get("params") or []
            body += _record(recs[3]["id"], recs[3]["type"],
                            struct.pack(f"<{len(vals)}f", *vals))
        else:
            body = b"".join(_record(r["id"], r["type"], bytes(r["value"])) for r in recs)
        if len(body) > 0xFFFF:
            raise PrstError(f"块 {tag:#06x} 编出来 {len(body)} 字节，超过 u16 上限",
                            hint="JSON 里这个块的记录太多了")
        out += tag.to_bytes(2, "little") + len(body).to_bytes(2, "little") + body
    return bytes(out)


def verify(data: bytes) -> dict:
    """结构检查 + 往返。返回一份能直接给人看的结论。"""
    m = parse(data)
    rebuilt = build(m)
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, level: str = "error") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail, "level": level})

    chain = m.get("chain") or []
    add("块结构", True, f"{len(m['blocks'])} 个块，首尾相接覆盖 {len(data)} 字节")
    add("信号链", sorted(chain) == list(range(len(MODULES))),
        "顺序 " + "→".join(MODULES[i] for i in chain if i < len(MODULES))
        if chain else "没有链数据")
    params = m.get("params") or []
    finite = all(v == v and abs(v) != float("inf") for v in params)
    add("参数数值", finite, f"{len(params)} 个参数全部是有限数")
    used = [x for mod in m["modules"] for x in mod["params"][:mod["used"]]]
    spread = (min(used), max(used)) if used else (0, 0)
    add("参数范围", -60 <= spread[0] and spread[1] <= 1000,
        f"已用参数 {spread[0]:g} … {spread[1]:g}", "warn")
    add("音量", m.get("volume") is not None and 0 <= m["volume"] <= 100,
        f"{m.get('volume')}（0-100）")
    add("BPM", m.get("tempo") is not None and 40 <= m["tempo"] <= 240,
        f"{m.get('tempo')}（40-240）")
    add("预设名", bool(m.get("preset_name")), repr(m.get("preset_name")))
    add("往返", rebuilt == data,
        "JSON → .prst 逐字节一致" if rebuilt == data
        else f"不一致：重建 {len(rebuilt)} 字节，原文件 {len(data)} 字节")
    return {
        "ok": all(c["ok"] for c in checks if c["level"] == "error"),
        "checks": checks,
        "model": m,
        "sha256": hashlib.sha256(data).hexdigest(),
        "rebuilt_sha256": hashlib.sha256(rebuilt).hexdigest(),
    }


def to_json(model: dict) -> dict:
    """可读 + 可逆的 JSON。

    一半是给人看的（模块、参数、音量、链），一半是给编解码器用的（块骨架）。
    两块都留着，是因为**没解释的 40 字节和尾部必须原样带回去** ——
    只留"看得懂的字段"会让 JSON 变成一个不能还原的摘要。
    """
    out = {
        "format": "sonicake-pocket-master-preset",
        "device": model.get("device"),
        # 0x10 处那个 u32 至今没解释，但**必须原样带回去**：
        # 早期版本漏了它，JSON → .prst 之后这个字段被抹成 0，
        # 而"先写文件再自检"的顺序又让用户先拿到了那个坏文件。
        "reserved": model.get("reserved"),
        "version": model.get("version"),
        "flags": model.get("flags"),
        "preset_name": model.get("preset_name"),
        "counts": model.get("counts"),
        "volume": model.get("volume"),
        "tempo_bpm": model.get("tempo"),
        "chain": [MODULES[i] if 0 <= i < len(MODULES) else i for i in (model.get("chain") or [])],
        "modules": [{"slot": m["slot"], "role": m["role"], "used": m["used"],
                     "params": m["params"]} for m in model.get("modules") or []],
        "params": list(model.get("params") or []),
        "unknown": model.get("unknown") or {},
        "raw_blocks": [
            {"tag": b["tag"],
             "records": [{"id": r["id"], "type": r["type"], "value_hex": r["value"].hex()}
                         for r in b["records"]]}
            for b in model.get("blocks") or []
        ],
    }
    return out


def _chain_from_json(items) -> list[int]:
    """信号链：认模块名，也认序号。写错名字时报可选项，而不是 `int("Delay")` 的 ValueError。"""
    out: list[int] = []
    for x in items:
        if isinstance(x, str):
            name = x.strip()
            if name in MODULES:
                out.append(MODULES.index(name))
                continue
            raise PrstError(f"信号链里没有叫「{name}」的模块",
                            hint="可用：" + "、".join(MODULES))
        try:
            out.append(int(x))
        except (TypeError, ValueError) as e:
            raise PrstError(f"信号链里的 {x!r} 既不是模块名也不是序号",
                            hint="可用：" + "、".join(MODULES)) from e
    return out


def from_json(d: dict) -> dict:
    """JSON 还原成模型（value_hex → bytes），之后直接 `build()`。"""
    m = {
        "format": d.get("format") or "sonicake-pocket-master",
        "device": d.get("device") or "Pocket Master",
        "reserved": int(d.get("reserved") or 0),
        "version": d.get("version") or 2,
        "flags": d.get("flags") or "ffffffff",
        "preset_name": d.get("preset_name") or "",
        "counts": d.get("counts"),
        "volume": d.get("volume"),
        "tempo": d.get("tempo_bpm"),
        "preset_ref": (d.get("unknown") or {}).get("block_0x02_value1"),
        "chain": _chain_from_json(d.get("chain") or []),
        "module_blob": (d.get("unknown") or {}).get("module_blob_hex") or "",
        "params": list(d.get("params") or []),
        "unknown": d.get("unknown") or {},
        "blocks": [
            {"tag": b["tag"],
             "records": [{"id": r["id"], "type": r["type"],
                          "value": bytes.fromhex(r.get("value_hex") or "")}
                         for r in b.get("records") or []]}
            for b in d.get("raw_blocks") or []
        ],
    }
    m["modules"] = _modules(m)
    return m
