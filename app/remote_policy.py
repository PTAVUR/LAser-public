"""远程写入租约与审计。

真正的“哪些路由要租约”集中在 `server.py` 和具体 API 里；这里只做两件事：

1. 管理 30 分钟临时写入租约（只能由电脑本机开启）；
2. 写审计日志（动作、来源、允许/拒绝，不含密钥）。

本模块不依赖 FastAPI。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .config import CONFIG

class WriteLease:
    """一个进程内的临时写入窗口。

    不做“每台设备一个租约”：当前是单用户应用，电脑端开启后所有已配对
    设备共享这 30 分钟；要按设备隔离，需要先把会话 Cookie 升级成设备 token，
    那是另一轮改造。租约过期时间写进状态接口，前端能显示倒计时。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0

    def enable(self, seconds: int = 1800) -> dict:
        seconds = max(30, min(int(seconds), 24 * 3600))
        with self._lock:
            self._until = time.time() + seconds
        return self.status()

    def disable(self) -> dict:
        with self._lock:
            self._until = 0.0
        return self.status()

    def active(self) -> bool:
        with self._lock:
            return self._until > time.time()

    def status(self) -> dict:
        with self._lock:
            now = time.time()
            until = self._until
        return {
            "active": until > now,
            "until": int(until) if until > now else 0,
            "remaining": max(0, int(until - now)) if until > now else 0,
        }


LEASE = WriteLease()

_AUDIT_LOCK = threading.Lock()
_AUDIT_MAX_BYTES = 2 * 1024 * 1024


def _audit_path() -> Path:
    """审计文件位置；自测用 LASER_AUDIT_PATH 隔离开，别污染用户历史。"""
    override = (os.getenv("LASER_AUDIT_PATH") or "").strip()
    return Path(override) if override else Path(CONFIG.workspace) / "remote-audit.jsonl"


def audit(action: str, allowed: bool, *, peer: str = "", path: str = "",
          detail: str = "") -> None:
    """追加一行审计；任何异常都吞掉，审计不能影响主流程。"""
    try:
        record = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "action": str(action)[:80],
            "allowed": bool(allowed),
            "peer": str(peer)[:80],
            "path": str(path)[:240],
            "detail": str(detail)[:300],
        }
        target = _audit_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with _AUDIT_LOCK:
            try:
                if target.is_file() and target.stat().st_size > _AUDIT_MAX_BYTES:
                    target.replace(target.with_suffix(".jsonl.old"))
            except OSError:
                pass
            with target.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:  # noqa: BLE001
        pass


