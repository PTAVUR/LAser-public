"""一次运行的事件总线。

Agent 跑在 worker 线程里（pandas 是阻塞的），前端通过 SSE 订阅事件。
线程 → asyncio 的桥接靠 `loop.call_soon_threadsafe`，这是本项目唯一的并发技巧。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from typing import Any

QUEUE_MAX = 4000


def _fire_to_plugins(event: dict) -> None:
    """把一条事件转给插件。**任何异常都吞掉** —— 插件出问题不能影响运行。

    懒加载 plugins：`runtime` 是执行链路最底层的模块之一，
    顶层 import 插件层会把"启动"和"插件是否正常"绑在一起。
    """
    global _PLUGIN_HOST
    try:
        if _PLUGIN_HOST is None:
            from .plugins import HOST as _H

            _PLUGIN_HOST = _H
        if _PLUGIN_HOST is not None:
            _PLUGIN_HOST.fire(event)
    except Exception:  # noqa: BLE001
        pass


_PLUGIN_HOST = None


class RunSession:
    def __init__(self, run_id: str, loop: asyncio.AbstractEventLoop, task: str,
                 mock: bool, model: str, conv_id: str = ""):
        self.run_id = run_id
        self.task = task
        self.mock = mock
        self.model = model
        self.loop = loop
        # 这一轮属于哪段对话。用来做"同一会话不许并发跑两轮"，也让清理时只动自己那份。
        self.conv_id = conv_id
        # 远程运行且没有写入租约时，工具层的直接落盘会被拒绝。
        self.remote_write_allowed = True
        self.remote_run = False
        # 这一轮从会话树的哪个节点出发（由发起请求那侧填）。分支树在跑的时候也能用，
        # 结果要回到这个节点下面，而不是跟着当时的 head 跑。
        self.home_node = ""
        # **每个订阅者一个队列**，不是共用一个。
        # 共用会出两个问题：① 两个标签页同时看，事件被瓜分，各拿一半；
        # ② "先补发 history 再消费队列"必然把交接处那几条发两遍。
        # 现在每次订阅 attach 到自己那条队列，起点用 history 当前长度记下来，
        # 补发到那里为止、之后只从自己的队列里取 —— 不重不漏，多端互不影响。
        self.feeders: list[asyncio.Queue] = []
        self._feeders_lock = threading.Lock()
        # 事件历史有上限：长轮次/多端重连补发时不能无限涨（单会话几百 MB
        # 的情况真实发生过）。4000 条足够覆盖普通重连；更早的从 trace 文件看。
        self.history: deque[dict] = deque(maxlen=4000)
        self.finished = False
        self.finished_at: float | None = None
        self.seq = 0
        # 序号与 history 的写入要串起来：多智能体并行时几个从 AI 会同时 emit
        # （`seq += 1` 不是原子操作，且 history.append 与 seq 必须一一对应），
        # 不加锁会出现两个事件同一个 seq、前端按 seq 去重时丢掉一条。
        self._seq_lock = threading.Lock()
        self.created = time.time()

        self.artifacts: list[dict] = []
        self._confirm_event = threading.Event()        # 确认过程串行化：见 confirm() 里的注释（并行时两个线程同时等确认会串答案）
        self._confirm_lock = threading.Lock()
        self._answer: str | None = None
        self._confirm_id: str = ""
        self.confirm_timeout = 120.0
        # 本次运行是否已获准联网（"仅本次允许"就记在这里，不落盘）
        self.net_ok = False
        # 用户点了"停止"。执行器在每个步骤边界检查它，而不是强杀线程 ——
        # 强杀会让文件写一半、meta 停在 running，比多等几秒更糟。
        self.cancelled = threading.Event()
        # 正在等用户确认时的请求内容（联网授权 / 覆盖确认 / 造工具），否则 None。
        # 界面靠它在这段对话上挂一条黑底"待确认" —— 人可能已经切到别的对话去了，
        # 不说一声就一直卡在等，最后 120 秒超时按拒绝处理。
        self.pending: dict[str, object] | None = None

    # ---------- 事件 ----------
    def emit(self, event: dict[str, Any]) -> None:
        event.setdefault("type", "event")
        event["ts"] = time.strftime("%H:%M:%S")
        # 编号与入列在同一个临界区里完成：并行时两个从 AI 同时走到这儿，
        # 不锁的话会各自读到同一个 seq，前端按 seq 去重就会吞掉一条。
        with self._seq_lock:
            event["seq"] = self.seq
            self.seq += 1
            self.history.append(event)
        # 转给插件（不阻塞：插件宿主自己有一条队列 + 后台线程，
        # 这里只做一次 put_nowait；没有插件时是个空集合判断，开销可以忽略）
        _fire_to_plugins(event)
        try:
            self.loop.call_soon_threadsafe(self._fanout, event)
        except RuntimeError:
            pass  # 事件循环已关闭（服务在运行中被停掉）

    # ---------- 订阅（SSE） ----------
    def attach(self) -> tuple[asyncio.Queue, int]:
        """订阅这次运行，返回 (队列, 已存在的事件条数)。

        调用方先补发 `history[:start]`，然后只从这条队列取新的 —— 交界处不会重复。
        必须在事件循环线程里调用（HTTP handler 里就是），因为要建 asyncio.Queue。
        """
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        with self._feeders_lock:
            start = len(self.history)
            self.feeders.append(q)
        return q, start

    def detach(self, q: asyncio.Queue) -> None:
        with self._feeders_lock:
            try:
                self.feeders.remove(q)
            except ValueError:
                pass

    def _fanout(self, event: dict[str, Any]) -> None:
        with self._feeders_lock:
            targets = list(self.feeders)
        for q in targets:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # 这个订阅者太久没读（页面卡住/断网但连接没断）：丢它的事件。
                # 历史里还留着，它重连时会补发；不能因为一个慢客户端拖住别人。
                pass

    def finish(self) -> None:
        """收尾。**幂等**：线程入口的 finally 和正常路径都会调，调两次不能出问题。

        `finished` 的检查与置位必须在同一把锁里：两个线程同时通过检查的话，
        `_fanout_end` 会执行两次，而它为了"腾一格"会丢一条真实事件。
        """
        with self._seq_lock:
            if self.finished:
                return
            self.finished = True
            self.finished_at = time.time()
        self.pending = None          # 收尾了就不再"待确认"，否则列表上会留一条假状态
        try:
            self.loop.call_soon_threadsafe(self._fanout_end)
        except RuntimeError:
            pass

    def cancel(self) -> bool:
        """请求停止本次运行。返回 False 表示它已经结束了，没什么可停的。

        正在等用户确认（联网授权 / 覆盖确认）时也要立刻放行，否则点了停止还要
        干等满 120 秒 —— 那段等待是 `threading.Event.wait()`，不看取消标记。
        叫醒它之后 ask_choice 会按"拒绝"返回，执行器随即收尾为 cancelled。
        """
        if self.finished:
            return False
        self.cancelled.set()
        if self._answer is None:
            self._answer = "deny"
        self._confirm_event.set()
        return True

    def _fanout_end(self) -> None:
        with self._feeders_lock:
            targets = list(self.feeders)
        for q in targets:
            if q.full():
                try:
                    q.get_nowait()          # 腾一格放结束标记，不然消费端会一直等
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass

    # ---------- 人工确认（危险操作二次确认 / 联网授权） ----------
    def ask(self, request: dict) -> bool:
        """老接口：是/否两选一。覆盖文件用它。"""
        return self.ask_choice(request, []) == "yes"

    def ask_choice(self, request: dict, choices: list[dict]) -> str:
        """多选一。联网授权需要「仅本次 / 以后都允许 / 拒绝」三档。

        choices 为空时前端按默认的是/否渲染，返回值是 yes 或 deny。
        超时按拒绝处理 —— 不能因为用户走开就默认放行联网。
        """
        if self.cancelled.is_set():      # 已经点了停止，不必再弹窗等人
            return "deny"
        # 一把锁兜住"同一时刻只能有一个确认在等"。并行批次里理论上不会有第二个
        # （会等确认的工具已被 `pick_parallel_batch` 排除），但天知道以后哪个工具
        # 又加了个确认 —— 不加锁的话两个线程会互相 clear 掉对方的 Event，
        # 后到的那个直接拿到前一个的答案（比等超时危险得多）。
        with self._confirm_lock:
            return self._confirm_locked(request, choices)

    def _confirm_locked(self, request: dict, choices: list[dict]) -> str:
        if self.cancelled.is_set():
            return "deny"
        self._confirm_event.clear()
        self._answer = None
        self._confirm_id = uuid.uuid4().hex[:8]
        # 先挂上"在等确认"，再发事件 —— 顺序反了的话，界面收到 confirm_request
        # 去问列表时会读到 None，那条"待确认"就闪一下没了。
        self.pending = {
            "kind": str(request.get("kind") or ""),
            "tool": str(request.get("tool") or ""),
            "target": str(request.get("target") or "")[:120],
            "path": str(request.get("path") or "")[:200],
            "confirm_id": self._confirm_id,
        }
        try:
            self.emit({"type": "confirm_request", "choices": choices,
                       "confirm_id": self._confirm_id, **request})
            got = self._confirm_event.wait(timeout=self.confirm_timeout)
            value = (self._answer or "") if got else ""
        finally:
            # 无论是用户答了、点了停止、还是等满超时，都要摘掉这个标记
            self.pending = None
            self._confirm_id = ""
        self.emit(
            {
                "type": "confirm_resolved",
                "approved": bool(value) and value != "deny",
                "choice": value,
                "path": request.get("path", ""),
                "reason": "" if got else "等待超时，按拒绝处理",
            }
        )
        return value

    def answer(self, approved: bool | str, confirm_id: str = "") -> bool:
        """前端回传：可以是布尔，也可以是 once / always / deny 这样的选项值。

        带 `confirm_id` 时必须与当前等待的请求一致；上一次超时/重复点击的
        迟到答复会被丢弃，不能拿去批准下一次覆盖/联网确认。
        """
        if confirm_id and confirm_id != self._confirm_id:
            return False
        if isinstance(approved, str):
            self._answer = approved.strip() or "deny"
        else:
            self._answer = "yes" if approved else "deny"
        self._confirm_event.set()
        return True
