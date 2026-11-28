# -*- coding: utf-8 -*-
"""主循环骨架 —— 自己重写 `app/executor.py` 时的空壳。

**这个文件目前没有被任何地方 import**，改它不会影响程序运行。
写完之后只改一处接线（见文件末尾注释），就能整体替换掉原来的循环。

配套文档：`docs/主循环契约.md`（接口、事件表、9 个分支、10 个坑）。

用法建议
--------
1. 先只实现 `execute()` 里标了 `[MVP]` 的那几步，让"规划 → 串行执行 → 收尾"跑通；
2. 每加一个分支，跑一次 `python scripts/selftest.py`；
3. 全部通过后再改 `app/api/runs.py` 的 import。

不要在这个文件里 import `app.executor`（会有循环依赖），需要的辅助函数
（`_remember_turn` / `ThinkPump` / `pick_parallel_batch` / `_fact_line`）在真正用到时
再按需从 `app.executor` 里取 —— 复制会漂，import 不会。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

# 这两个要在**运行时**真的拿到：`build_context()` 里 new ToolContext，
# `plan_phase()` 里 new Planner。放进 TYPE_CHECKING 会在跑到那里时 NameError。
from .planner import Planner
from .registry import ToolContext

if TYPE_CHECKING:                     # 只用于类型注解，运行时不需要
    from .config import Config
    from .registry import ToolRegistry
    from .runtime import RunSession
    from .sandbox import Sandbox
    from .schemas import Plan, Step, ToolResult


# ──────────────────────────────────────────────────────────── 入口


def run_agent(session: RunSession, task: str, cfg: Config,
              registry: ToolRegistry, sandbox: Sandbox,
              context: list[dict] | None = None,
              conversation: Any = None, home_node: str = "") -> None:
    """跑一整轮：规划 → 执行 → 收尾。**签名不能改**（接口层按它取）。

    必须在 `finally` 里保证：
      · `runs/<id>/meta.json` 到了终态；
      · `run_finished` 发过一次（只一次）；
      · `session.finish()` 被调用（否则前端永远转圈）。
    """
    Loop(session, task, cfg, registry, sandbox, context,
         conversation, home_node).execute()


class Loop:
    """一次运行的状态机。字段按"跨阶段要用"来分，别混。"""

    def __init__(self, session: RunSession, task: str, cfg: Config,
                 registry: ToolRegistry, sandbox: Sandbox,
                 context: list[dict] | None = None,
                 conversation: Any = None, home_node: str = "") -> None:
        self.session = session
        self.task = task
        self.cfg = cfg                      # 快照，不是全局 CONFIG
        self.registry = registry
        self.sandbox = sandbox
        self.context = context
        self.conversation = conversation
        self.home_node = home_node or getattr(conversation, "head", "")
        self.run_id = session.run_id
        # TODO: self.run_dir / self.out_dir = cfg.runs_dir/run_id、cfg.write_dir/run_id
        #       两个都要 mkdir(parents=True, exist_ok=True)，并把 task.txt 写进 run_dir
        self.plan: Plan | None = None
        self.planner: Planner | None = None    # build_context() 之后才有
        self.steps: list[Step] = []
        self.idx = 0
        self.executed = 0
        self.replans = 0
        self.status = "done"
        self.message = ""
        self.done_ids: set[str] = set()

    def build_context(self) -> ToolContext:
        """构造工具层要用的 `ToolContext`（工具只能通过它访问文件和数据）。

        必填：sandbox / artifacts_dir / run_id / conv_id / task / emit / confirm / cfg /
        cancelled。`confirm` 传 `self.session.ask`，`cancelled` 传
        `self.session.cancelled.is_set`（是函数，不是布尔值）。
        多智能体才需要 `ctx.spawn`；不实现就留空。
        """
        raise NotImplementedError("TODO: 参考 executor.py:448-459")

    # ──────────────────────────────────────────────────── 生命周期

    def execute(self) -> None:
        """规划 → 执行 → 收尾。

        [MVP] 顺序：
          1. emit(run_started)（字段见契约第 4 节）
          2. self.plan = self.plan_phase()
          3. kind == "chat" → 直接回话并收尾
          4. self.run_steps()
          5. finally: self.finish() + self.session.finish()

        异常必须兜住：`except BaseException` 里也要把 meta 打到终态、
        发一个 run_finished —— 否则磁盘上会留一条永远 running 的记录，
        下次用户说「继续」会被当成崩溃现场重放。
        """
        raise NotImplementedError("TODO: 照着契约第 6 节写 try/except/finally")

    def plan_phase(self) -> Plan | None:
        """调 `Planner.make_plan()`，发 `plan` 事件，返回 None 表示已失败收尾。

        要点：
          · 规划期间要发 `thinking_start/delta/end`（模型流式草稿）与 `wait_hint`；
          · 用户在规划途中点停止 → `RunCancelled`，按 cancelled 收尾（不是 failed）；
          · `PlanFailed` → status=error、写 meta、记会话节点、发 run_finished；
          · 计划一出来立刻 emit(plan)，并更新 meta 里的 kind（chat / task）。
        """
        raise NotImplementedError("TODO: 参考 executor.py:934")

    def run_steps(self) -> None:
        """执行阶段。**唯一**改 status/message 的地方。

        循环骨架见契约第 5 节；最低限度要先有：
          · 取消检查（每步边界）
          · MAX_STEPS 上限
          · registry.call + step_start/step_end
          · done_ids 维护
        剩下的分支（并行 / 授权 / 重规划 / 追问 / 归因）逐个补。
        """
        raise NotImplementedError("TODO: 参考 executor.py:1352")

    def finish(self) -> None:
        """收尾：报告产物、写 meta/plan.json、记会话节点、发 run_finished。

        [MVP] 最少要做的四件：
          1. `plan.json` 落盘；
          2. `meta.json` 写终态（status/message/finished_at/duration_ms）；
          3. `_remember_turn(...)` 记一轮会话（否则刷新后这句话消失）；
          4. `emit(run_finished)` + `session.finish()`。
        可选但界面上看得见：artifacts 汇总（大小/类型）、用量、自检（sanity）、脱敏计数。
        """
        raise NotImplementedError("TODO: 参考 executor.py:1655")

    # ──────────────────────────────────────────────────── 单步与批

    def exec_step(self, step: Step) -> ToolResult:
        """执行一步并登记结果。

        必须做的三件事（漏了后面全废）：
          · `if result.frame is not None: ctx.data_store[step.id] = result.frame`
          · `ctx.step_results[step.id] = result`
          · `ctx.step_artifacts[step.id] = list(result.artifacts)`
        另外发 step_start / step_end 两个事件（step_end 带 `result.trace_dict()`）。
        """
        raise NotImplementedError("TODO: 参考 executor.py:1409-1457")

    def run_parallel_batch(self, idxs: list[int]) -> int | None:
        """并行跑一批。返回 None = 全部成功；否则第一个失败步的下标。

        可选功能（`pick_parallel_batch` 决定哪些能同批）。注意：
          · `is_interactive` 的工具绝不能进批（确认槽只有一个）；
          · 事件要"批前统一 step_start、批后统一 step_end"，别让线程交错刷；
          · 失败步要打 `retry_solo`，否则会被反复重新成批。
        """
        raise NotImplementedError("TODO: 可选。参考 executor.py:1230")

    # ──────────────────────────────────────────────────── 事件与落盘

    def emit(self, event: dict) -> None:
        """发事件。**只走 session.emit**（它负责 seq/ts/插件转发/线程安全）。"""
        self.session.emit(event)

    def write_meta(self, **fields: Any) -> None:
        """改 `runs/<id>/meta.json`：读-合并-写，别整个覆盖（里面有 task/started_at）。"""
        raise NotImplementedError("TODO: 参考 executor.py:578")


# ──────────────────────────────────────────────────────────── 接线

# 写完之后，改这一处就完成替换（`_remember_turn` 仍从 executor 取，或一并搬过来）：
#
#   app/api/runs.py
#   - from ..executor import _remember_turn, run_agent
#   + from ..executor import _remember_turn
#   + from ..executor_loop import run_agent
#
# 然后跑：
#   python scripts/selftest.py
#   python main.py --headless
