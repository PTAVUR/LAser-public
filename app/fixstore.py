"""按「错误指纹」把修错对话存到本地。

## 为什么按指纹，而不是按时间排一列

同一个故障会反复出现（代理没关、模型名写错、端口被占）。按时间存的话，
用户下次还得在列表里翻"上次那个是不是这个"；按指纹存，**同一个错误直接命中同一条记录**，
打开就是一问一答地接着聊。

## 指纹怎么算

不取原文哈希 —— 原文里全是会变的东西：时间戳、行号、端口、进程 id、堆栈里的临时路径。
先把这些抹平，再折空白、取 sha1 前 12 位。这样：

- `Connection error (line 214)` 和 `Connection error (line 219)` → 同一条
- `2026-10-29 23:00:11 ERROR ...` 和 `23:31:02 ERROR ...` → 同一条

## 存在哪

`workspace/fix_history/<指纹>.json`，和用户数据放在一起（删程序就一起走了，
备份也就是拷这个目录）。刻意**不**放 `.env` 旁边：那里是配置，这里是记录。

单个记录只保留最近 40 条消息、错误原文 8k 字以内；整个目录最多 200 条，
超了删最久没碰的那条 —— 修错记录是"辅助记忆"，不该无限膨胀。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path

MAX_FILES = 200
MAX_TURNS = 40
MAX_ERROR = 8000

_LOCK = threading.Lock()

# 会变、但和"是哪个错"无关的东西
_NOISE = [
    (re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}[.,]?\d*"), "<ts>"),   # 时间戳
    (re.compile(r"\b\d{1,2}:\d{2}:\d{2}\b"), "<time>"),
    (re.compile(r"0x[0-9a-fA-F]{6,}"), "<addr>"),                              # 内存地址
    (re.compile(r"\bline \d+\b", re.I), "line <n>"),                            # Python 堆栈行号
    (re.compile(r":\d{2,5}\b"), ":<port>"),                                     # 端口
    (re.compile(r"\b\d{4,}\b"), "<n>"),                                         # 其它长数字（id）
]


def _root() -> Path:
    """记录目录。优先放在 workspace 下（跟着数据走）。"""
    from .config import CONFIG

    try:
        base = Path(CONFIG.workspace)
    except Exception:  # noqa: BLE001
        from .config import BASE_DIR

        base = Path(BASE_DIR)
    return base / "fix_history"


def normalize(text: str) -> str:
    """把会变的部分抹平，留下"这个错误长什么样"。"""
    t = str(text or "").strip()
    for pat, repl in _NOISE:
        t = pat.sub(repl, t)
    t = re.sub(r"\s+", " ", t)          # 折空白（含换行）
    return t.strip()[:2000]


def fingerprint(error_text: str) -> str:
    """错误指纹：12 位十六进制。空文本返回空串（调用方自行判断）。"""
    norm = normalize(error_text)
    if not norm:
        return ""
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def _title(error_text: str) -> str:
    """列表里显示的一行标题：取第一行有内容的，砍到 120 字。"""
    for line in str(error_text or "").splitlines():
        line = line.strip()
        if line:
            return line[:120]
    return "（没有标题）"


_FP_RE = re.compile(r"^[0-9a-f]{12}$")


def _path(fp: str) -> Path:
    fp = str(fp or "").strip()
    if not _FP_RE.fullmatch(fp):
        raise ValueError("指纹格式不对")
    return _root() / f"{fp}.json"


def _read(fp: str) -> dict | None:
    try:
        f = _path(fp)
    except ValueError:
        return None
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(data: dict) -> None:
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    f = _path(data["fp"])
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(f)                       # 先写临时文件再原子替换，断电不会留半个 json


def _trim_files() -> None:
    """超过上限时删最久没更新的，避免用户几个月后发现目录塞满。"""
    root = _root()
    if not root.is_dir():
        return
    files = [(p.stat().st_mtime, p) for p in root.glob("*.json") if p.is_file()]
    if len(files) <= MAX_FILES:
        return
    files.sort()
    for _, p in files[: len(files) - MAX_FILES]:
        try:
            p.unlink()
        except OSError:
            pass


def save(error_text: str, messages: list[dict], model: str = "") -> str:
    """保存/追加一条记录，返回指纹。

    `messages` 是完整对话（含这次的问与答）。同名指纹会**合并**：
    老的在前、新的去重追加，超长只留最近 40 条。
    """
    fp = fingerprint(error_text)
    if not fp:
        return ""
    turns = [{"role": str(m.get("role") or "user"),
              "content": str(m.get("content") or "")[:MAX_ERROR]}
             for m in (messages or []) if str(m.get("content") or "").strip()]
    if not turns:
        return fp

    with _LOCK:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        old = _read(fp) or {}
        data = {
            "fp": fp,
            "title": _title(error_text),
            "error": str(error_text or "")[:MAX_ERROR],
            "model": model or old.get("model", ""),
            "created_at": old.get("created_at") or now,
            "updated_at": now,
            "turns": turns[-MAX_TURNS:],
        }
        _write(data)
        _trim_files()
    return fp


def load(error_text: str = "", fp: str = "") -> dict | None:
    """按错误原文或指纹取记录。"""
    key = fp or fingerprint(error_text)
    if not key:
        return None
    data = _read(key)
    if not data:
        return None
    # 列表页不需要全文，这里统一裁剪一下，避免有人把 8k 的错误整段丢给界面
    data["preview"] = (data.get("error") or "")[:300]
    return data


def recent(limit: int = 20) -> list[dict]:
    """最近碰过的几条（不含对话全文），设置页用来显示"记住几个"。"""
    root = _root()
    if not root.is_dir():
        return []
    items = []
    for p in root.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items.append({
            "fp": d.get("fp", p.stem),
            "title": d.get("title", ""),
            "updated_at": d.get("updated_at", ""),
            "turns": len(d.get("turns") or []),
        })
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return items[:limit]


def count() -> int:
    root = _root()
    return len(list(root.glob("*.json"))) if root.is_dir() else 0


def clear() -> int:
    """清空所有记录，返回删掉的条数。只删 fix_history 目录里的 json。"""
    import shutil

    root = _root()
    if not root.is_dir():
        return 0
    n = count()
    shutil.rmtree(root, ignore_errors=True)
    return n
