"""极小工具：把文本/JSON 以"临时文件 + 原子替换"写盘。

executor / orchestrator 的 meta.json、plan.json 原来直接 write_text：
断电或磁盘满时会留下半个 JSON，下一次启动找不到 running 记录，还原清单也丢了。
"""
from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8",
                      preserve_mode: bool = False) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if preserve_mode:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = None
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            # flush 只把数据交给操作系统缓存；断电时仍可能只留下半个 JSON。
            # fsync 之后再做 os.replace，磁盘上要么是旧完整文件，要么是新完整文件。
            os.fsync(f.fileno())
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data, indent: int = 1) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent))
