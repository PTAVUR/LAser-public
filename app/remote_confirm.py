"""远程高风险动作的电脑端确认队列。

远程插件安装/更新/卸载不能只凭手机点一下：那等于运行第三方代码。
流程：
  1. 手机请求插件接口；
  2. 服务端登记一个待确认动作，HTTP 请求最多等 60 秒；
  3. 电脑页面轮询 `/api/remote/actions`，弹出确认框；
  4. 电脑点“允许”后，远程请求继续执行；超时/拒绝都按失败返回。

这是一个进程内队列，不落盘：程序重启后未确认的动作自然失效，
不会出现“重启后突然装了一个插件”。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Pending:
    id: str
    kind: str
    title: str
    detail: str
    peer: str
    created: float
    deadline: float
    event: threading.Event = field(default_factory=threading.Event)
    future: Any = None
    loop: Any = None
    approved: bool = False


_LOCK = threading.Lock()
_PENDING: dict[str, Pending] = {}
_TIMEOUT = 60.0
_MAX_PENDING = 8


def too_many_pending() -> bool:
    with _LOCK:
        return len(_PENDING) >= _MAX_PENDING


def _register(kind: str, title: str, detail: str, peer: str,
              timeout: float) -> tuple[Pending, float] | None:
    wait_s = max(1.0, float(timeout))
    now = time.time()
    item = Pending(
        id="act_" + uuid.uuid4().hex[:12],
        kind=str(kind)[:40],
        title=str(title)[:120],
        detail=str(detail)[:500],
        peer=str(peer)[:80],
        created=now,
        deadline=now + wait_s,
    )
    with _LOCK:
        if len(_PENDING) >= _MAX_PENDING:
            return None
        _PENDING[item.id] = item
    return item, wait_s


def request_action(kind: str, title: str, detail: str, peer: str,
                   timeout: float = _TIMEOUT) -> bool:
    """阻塞等待电脑确认；只给已经在线程池里的同步调用用。"""
    registered = _register(kind, title, detail, peer, timeout)
    if registered is None:
        return False
    item, wait_s = registered
    try:
        return bool(item.event.wait(timeout=wait_s) and item.approved)
    finally:
        with _LOCK:
            _PENDING.pop(item.id, None)


async def request_action_async(kind: str, title: str, detail: str, peer: str,
                               timeout: float = _TIMEOUT) -> bool:
    """异步等待：不占用 FastAPI 线程池，避免确认排队把其它请求饿死。"""
    registered = _register(kind, title, detail, peer, timeout)
    if registered is None:
        return False
    item, wait_s = registered
    loop = asyncio.get_running_loop()
    item.loop = loop
    item.future = loop.create_future()
    # 注册与建 future 之间电脑可能已经点了；event 已 set 就直接返回。
    if item.event.is_set():
        return bool(item.approved)
    try:
        return bool(await asyncio.wait_for(item.future, timeout=wait_s))
    except asyncio.TimeoutError:
        return False
    finally:
        with _LOCK:
            _PENDING.pop(item.id, None)
        item.future = None
        item.loop = None


def pending() -> list[dict]:
    now = time.time()
    out = []
    with _LOCK:
        stale = [k for k, v in _PENDING.items() if now > v.deadline + 5]
        for k in stale:
            _PENDING.pop(k, None)
        for item in _PENDING.values():
            out.append({
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "detail": item.detail,
                "peer": item.peer,
                "created": int(item.created),
                "remaining": max(0, int(item.deadline - now)),
            })
    return sorted(out, key=lambda x: x["created"])


def resolve(action_id: str, approved: bool) -> bool:
    with _LOCK:
        item = _PENDING.get(str(action_id or ""))
        if item is None or time.time() > item.deadline:
            return False
        item.approved = bool(approved)
        future, loop = item.future, item.loop
    item.event.set()
    if future is not None and loop is not None:
        def _wake():
            if not future.done():
                future.set_result(bool(approved))
        try:
            loop.call_soon_threadsafe(_wake)
        except RuntimeError:
            pass
    return True


def cancel_all() -> None:
    with _LOCK:
        items = list(_PENDING.values())
    for item in items:
        item.approved = False
        item.event.set()
        if item.future is not None and item.loop is not None:
            try:
                item.loop.call_soon_threadsafe(
                    lambda f=item.future: (not f.done()) and f.set_result(False))
            except RuntimeError:
                pass
