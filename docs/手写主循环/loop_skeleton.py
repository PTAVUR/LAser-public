# -*- coding: utf-8 -*-
"""手写主循环 · 空白外壳（先抄这个，再对照 loop_plan_execute.py）

这个文件故意不实现任何业务逻辑，只留下：
    - 状态字段
    - 方法签名
    - 每个方法应该做什么的注释

手写建议：
    1. 先把下面每个 `raise NotImplementedError` 换成你的代码；
    2. 每写完一个方法，对照 `loop_plan_execute.py` 同名方法；
    3. 全部跑通后，再去看 `docs/主循环契约.md` 补生产细节。

不要直接把这个文件接到 app/api/runs.py；它只是练习壳。
真实替换入口见 `app/executor_loop.py` 和 `docs/主循环契约.md`。

想写混合版（Plan + ReAct）时，先看 `loop_react.py::ReActPlanLoop`：
它的字段比这里多了 plan / steps / plan_view / completion gate。
"""

from __future__ import annotations

from typing import Any

# 复用版本 A 已经定义好的数据契约，避免三份重复。
from loop_plan_execute import (
    Plan,
    RunSession,
    Step,
    ToolContext,
    ToolRegistry,
    ToolResult,
)


class HandwrittenLoop:
    """一次运行的完整生命周期：规划 → 执行 → 失败重规划 → 收尾。

    字段分三类：
      1. 外部依赖：session / task / planner / registry
      2. 运行状态：plan / steps / idx / executed / replans / done_ids
      3. 终态：status / message / _finished
    """

    def __init__(
        self,
        session: RunSession,
        task: str,
        planner: Any,
        registry: ToolRegistry,
        *,
        max_steps: int = 10,
        max_replans: int = 2,
    ) -> None:
        self.session = session
        self.task = task
        self.planner = planner
        self.registry = registry
        self.max_steps = max_steps
        self.max_replans = max_replans

        self.plan: Plan | None = None
        self.steps: list[Step] = []
        self.idx = 0
        self.executed = 0
        self.replans = 0
        self.done_ids: set[str] = set()
        self.status = "done"
        self.message = ""
        self.ctx: ToolContext | None = None
        self._finished = False

    # -------------------------------------------------------- 工具上下文

    def build_context(self) -> ToolContext:
        """构造 ToolContext。

        必须填：
          - sandbox / artifacts_dir（本练习可省略）
          - emit=self.emit
          - confirm=self.session.ask（练习可用 lambda: True）
          - cancelled=self.session.cancelled.is_set（是函数，不是布尔值）
          - cfg（真实程序）

        然后主循环要维护三张表：
          ctx.data_store / ctx.step_results / ctx.step_artifacts
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::build_context")

    # -------------------------------------------------------- 总流程

    def execute(self) -> None:
        """总流程。

        顺序：
          1. emit run_started
          2. self.plan = self.plan_phase()
          3. kind == "chat" → assistant_reply + return
          4. self.steps = list(plan.steps)
          5. self.run_steps()
          6. except RunCancelled → status="cancelled"
          7. except Exception → status="error"
          8. finally → self.finish()

        注意：finish 只发一次 run_finished；取消不是 error。
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::execute")

    def plan_phase(self) -> Plan | None:
        """规划阶段。

        调 self.planner.make_plan(self.task)；
        发 {"type": "plan", ...} 事件；
        返回 None 表示已经失败收尾（真实程序里 PlanFailed 分支）。
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::plan_phase")

    # -------------------------------------------------------- 执行循环

    def run_steps(self) -> None:
        """逐步执行。

        最低限度要写：
          1. while self.idx < len(self.steps)
          2. 每步边界检查 self.session.cancelled
          3. max_steps 上限
          4. depends_on 检查
          5. step.status = "running" + exec_step
          6. not result.needs_replan → done / done_ids / idx++
          7. 失败 → 错误码分流
          8. 还有预算 → planner.replan(...) → 替换失败步骤之后的部分
        参考 loop_plan_execute.py::run_steps 里的 1~7 号注释。
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::run_steps")

    def exec_step(self, step: Step) -> ToolResult:
        """执行一步并登记结果。

        必须：
          - registry.call(step.tool, step.args, self.ctx)
          - result.frame → ctx.data_store[step.id]
          - ctx.step_results[step.id] = result
          - ctx.step_artifacts[step.id] = list(result.artifacts)
          - 发 step_start / step_end
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::exec_step")

    # -------------------------------------------------------- 收尾

    def finish(self) -> None:
        """收尾，只执行一次。

        必须：
          - emit run_finished（status / message / executed / replans / artifacts）
          - self.session.finish()
        """
        raise NotImplementedError("TODO：参考 loop_plan_execute.py::finish")

    # -------------------------------------------------------- 事件

    def emit(self, event: dict[str, Any]) -> None:
        """只走 session.emit；不要自己 print 或写 SSE。"""
        self.session.emit(event)
