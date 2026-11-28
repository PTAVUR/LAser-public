"""极小工具：把文本/JSON 以"临时文件 + 原子替换"写盘。

executor / orchestrator 的 meta.json、plan.json 原来直接 write_text：
断电或磁盘满时会留下半个 JSON，下一次启动找不到 running 记录，还原清单也丢了。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)


def atomic_write_json(path: Path, data, indent: int = 1) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent))
