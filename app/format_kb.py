"""格式档案：把"这个格式是什么、谁来解、有什么坑"存下来，下次直接查。

## 为什么要有这个

每遇到一个新的私有格式，都要重新搜资料、重新试结构、重新写解析器 ——
最贵的不是写代码，是**重复发现同一件事**。`formats/` 目录只存了
"定长记录"的 spec，其余知识（这是加密容器、里面有 40 字节没解开、
参考实现是谁、上次验证的哈希）散落在对话里，换一次会话就没了。

这里把它们收成一份 `workspace/formats/registry.json`：

    formats: 格式 → 识别特征 + 处理器 + 结构说明 + 已知的坑 + 来源 + 验证记录
    routes:  转换路线（A → B 用哪个处理器，验证过没有）

处理器有三种：
- `module`：专用编解码器（`app.prst`、`app.ncm`），适合语义复杂的格式；
- `spec`：`formats/` 里的定长记录 spec，由 `app.formats` 解释；
- `tlv`：`app.tlv` 探测出来的块/记录布局，换一个同结构的文件也不用改代码。

## 一条规矩

`remember` 只能往库里**加或补充**，不删除别人写的字段；每次验证过就更新
`verified`，让下一个人（或下一次会话）知道"这份记录是不是还靠谱"。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path

from .config import CONFIG

_LOCK = threading.Lock()
_VERSION = 1


def _dir() -> Path:
    d = Path(CONFIG.workspace) / "formats"
    d.mkdir(parents=True, exist_ok=True)
    return d


def path() -> Path:
    return _dir() / "registry.json"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load() -> dict:
    p = path()
    if not p.is_file():
        return {"version": _VERSION, "updated": "", "formats": {}, "routes": []}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 坏文件不该让整个功能挂掉：留个 .bad 备份，从空库继续
        try:
            p.replace(p.with_suffix(".bad"))
        except OSError:
            pass
        return {"version": _VERSION, "updated": "", "formats": {}, "routes": []}
    d.setdefault("version", _VERSION)
    d.setdefault("formats", {})
    d.setdefault("routes", [])
    return d


def save(db: dict) -> None:
    db["version"] = _VERSION
    db["updated"] = _now()
    p = path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def upsert(record: dict) -> dict:
    """加一条或补一条。已有字段不删，只覆盖这次明确给出的。"""
    rid = str(record.get("id") or "").strip()
    if not rid:
        raise ValueError("格式记录必须有 id")
    with _LOCK:
        db = load()
        old = db["formats"].get(rid) or {}
        merged = {**old, **{k: v for k, v in record.items() if v not in (None, "", [], {})}}
        merged["id"] = rid
        merged.setdefault("created_at", old.get("created_at") or _now())
        merged["updated_at"] = _now()
        db["formats"][rid] = merged
        save(db)
    _write_note(merged)
    return merged


def get(name: str) -> dict | None:
    db = load()
    if name in db["formats"]:
        return db["formats"][name]
    low = str(name).lower()
    for r in db["formats"].values():
        if low in (r.get("id", "").lower(), str(r.get("title", "")).lower()):
            return r
    return None


def match(prefix: bytes = b"", ext: str = "", name: str = "") -> dict | None:
    """按魔数 / 扩展名 / 路径找一个已登记的格式。魔数优先，长魔数更优先。"""
    db = load()

    def magic_bytes(r: dict) -> bytes:
        magic = r.get("magic") or ""
        if not isinstance(magic, str) or not magic:
            return b""
        return bytes.fromhex(magic[4:]) if magic.startswith("hex:") else magic.encode("utf-8")

    for r in sorted(db["formats"].values(), key=lambda x: len(magic_bytes(x)), reverse=True):
        raw = magic_bytes(r)
        if raw and prefix.startswith(raw):
            return r
    if ext:
        for r in db["formats"].values():
            if str(ext).lower() in [str(x).lower() for x in (r.get("ext") or [])]:
                return r
    if name:
        return get(name)
    return None


def add_route(from_id: str, to_id: str, handler: str, note: str = "",
              verified: bool = False, sample_sha: str = "") -> dict:
    with _LOCK:
        db = load()
        key = (from_id, to_id, handler)
        for r in db["routes"]:
            if (r.get("from"), r.get("to"), r.get("handler")) == key:
                r["note"] = note or r.get("note", "")
                r["verified_at"] = _now() if verified else r.get("verified_at", "")
                r["sample_sha256"] = sample_sha or r.get("sample_sha256", "")
                save(db)
                return r
        rec = {"from": from_id, "to": to_id, "handler": handler, "note": note,
               "verified_at": _now() if verified else "", "sample_sha256": sample_sha}
        db["routes"].append(rec)
        save(db)
        return rec


def routes_for(fmt: str) -> list[dict]:
    return [r for r in load()["routes"] if r.get("from") == fmt]


def ensure_builtins() -> dict:
    """把已经写好的处理器登记进来。只补缺，不覆盖用户改过的记录。"""
    db = load()
    have = set(db["formats"])
    builtins = [
        {
            "id": "pocket_prst", "title": "Sonicake Pocket Master 效果器预设",
            "ext": [".prst"], "magic": "Pocket Master", "kind": "tlv2+records",
            "handler": {"type": "module", "module": "app.prst",
                        "decode": "parse", "encode": "build", "verify": "verify"},
            "structure": "41 字节头 + 5 个块 [tag u16][len u16][记录]；"
                         "记录 [id u8][type u8][len u16][value]；80 个 float = 10 模块 × 8 参数",
            "fields": [
                {"name": "volume", "where": "block 0x0001 / record 1", "meaning": "音量 0-100"},
                {"name": "tempo_bpm", "where": "block 0x0001 / record 2", "meaning": "BPM 40-240"},
                {"name": "chain", "where": "block 0x0002 / record 2", "meaning": "10 字节信号链"},
                {"name": "params", "where": "block 0x0002 / record 4", "meaning": "80 个 float，10×8"},
            ],
            "unknowns": ["40 字节模块块（末 8 字节是 0f）",
                         "block 0x0002 record 1 的整数 445",
                         "文件内未找到校验字节（可能只在 SysEx 层）"],
            "sources": [{"url": "https://github.com/suckyble/PocketEdit",
                         "what": "JSON 预设格式、SysEx 指令表、效果库与签名表"},
                        {"url": "https://www.vguitarforums.com/smf/index.php?topic=38308.75",
                         "what": "模块顺序、9 个同时效果块、50+50 预设槽"}],
            "verified": {"at": "2026-11-17", "roundtrip": True,
                         "note": "真实 P01-PoketMastr.prst，JSON → .prst 字节一致"},
        },
        {
            "id": "ncm", "title": "网易云音乐 .ncm 加密容器",
            "ext": [".ncm"], "magic": "CTENFDAM", "kind": "encrypted-container",
            "handler": {"type": "module", "module": "app.ncm",
                        "decode": "open_ncm", "encode": "", "verify": ""},
            "structure": "CTENFDAM 头 + AES 密钥区 + AES 元数据 + RC4 变体音频；"
                         "里面是 FLAC/MP3，可无损直取或转码",
            "unknowns": ["封面区长度有客户端变体，必要时在 ±4KB 内扫音频起点"],
            "sources": [{"url": "https://github.com/taurusxin/ncmdump",
                         "what": "核心密钥与 XOR 分块算法的公开实现"}],
            "verified": {"at": "2026-11-17", "decode_real": True,
                         "note": "真实 .ncm 解出 320kbps MP3，转 FLAC 通过"},
        },
    ]
    added = []
    for rec in builtins:
        if rec["id"] not in have:
            upsert(rec)
            added.append(rec["id"])

    # 定长记录 spec 也登记进来（它们的处理器是 app.formats）
    try:
        from . import formats

        for spec in formats.load_all():
            if spec.get("error") or spec["name"] in have:
                continue
            upsert({
                "id": spec["name"], "title": spec.get("title") or spec["name"],
                "ext": spec.get("ext") or [], "magic": spec.get("magic") or "",
                "kind": "fixed-record",
                "handler": {"type": "spec", "path": str(spec.get("_path") or ""),
                            "decode": "formats.decode", "encode": "formats.encode"},
                "structure": f"{spec['record']['stride']} 字节/条，"
                             f"{len(spec['record'].get('fields') or [])} 个字段",
                # 只有自证通过的 spec 才会被 load_all 读进来（草稿是 .draft.json），
                # 但手写 spec 没经过自证 —— 别替它宣称"已验证"。
                "verified": {"at": _now(), "roundtrip": None,
                             "note": "登记时未做往返自证；用 format_convert 跑一次会更新"},
            })
            added.append(spec["name"])
    except Exception:  # noqa: BLE001 —— 档案库不该因为读 spec 失败而崩
        pass
    return {"added": added, "formats": len(load()["formats"])}


def summary() -> str:
    db = load()
    fs = db["formats"]
    if not fs:
        return "格式档案还是空的（用 format_registry remember 或 format_tlv decode 记一条）"
    lines = [f"已登记 {len(fs)} 种格式、{len(db['routes'])} 条转换路线"]
    for r in fs.values():
        h = (r.get("handler") or {}).get("type", "")
        v = (r.get("verified") or {}).get("at", "")
        lines.append(f"· {r['id']}（{r.get('title', '')}）{r.get('kind', '')}"
                     f" 处理器 {h or '—'}" + (f"，验证 {v}" if v else ""))
    return "；".join(lines)


def _slug(text: str) -> str:
    """文件名只用安全字符。`id` 是外部输入（模型/用户给的），
    直接拼进路径时 `../` 能写到 workspace 外面，`a:b` 在 Windows 上直接抛 OSError。"""
    out = re.sub(r"[^A-Za-z0-9_.\-\u4e00-\u9fff]+", "_", str(text or "")).strip("._")[:60]
    return out or "format"


def _write_note(rec: dict) -> None:
    """同时写一份人看的 Markdown。JSON 给程序，Markdown 给人翻。"""
    d = _dir() / "notes"
    d.mkdir(parents=True, exist_ok=True)
    lines = [f"# {rec.get('title') or rec['id']}", "",
             f"- id：`{rec['id']}`",
             f"- 类型：{rec.get('kind', '—')}",
             f"- 扩展名：{' '.join(rec.get('ext') or []) or '—'}",
             f"- 魔数：`{rec.get('magic') or '—'}`",
             f"- 处理器：`{(rec.get('handler') or {}).get('type', '—')}` "
             f"`{(rec.get('handler') or {}).get('module', '')}`",
             f"- 更新时间：{rec.get('updated_at', '')}", ""]
    if rec.get("structure"):
        lines += ["## 结构", "", rec["structure"], ""]
    if rec.get("fields"):
        lines += ["## 字段", "", "| 名称 | 位置 | 含义 |", "|---|---|---|"]
        lines += [f"| {f.get('name')} | {f.get('where')} | {f.get('meaning')} |"
                  for f in rec["fields"]]
        lines.append("")
    if rec.get("unknowns"):
        lines += ["## 还没解开", ""] + [f"- {x}" for x in rec["unknowns"]] + [""]
    if rec.get("sources"):
        lines += ["## 来源", ""] + [f"- {s.get('what')}：{s.get('url')}" for s in rec["sources"]] + [""]
    if rec.get("notes"):
        lines += ["## 备注", "", rec["notes"], ""]
    (d / f"{_slug(rec['id'])}.md").write_text("\n".join(lines), encoding="utf-8")
