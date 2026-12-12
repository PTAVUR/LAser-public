# -*- coding: utf-8 -*-
"""手写主循环 · 版本 A：规划 → 执行 → 失败重规划 → 收尾

这个文件是 LAser 主循环的“教学外壳”，不是生产代码。
它保留真实程序的结构，但把 LLM、工具和沙箱换成了可运行的最小假实现。

对应生产代码：
    app/executor.py::_Run          —— 本文件的 PlanExecuteLoop
    app/planner.py::Planner        —— 本文件的 DemoPlanner
    app/registry.py::ToolRegistry  —— 本文件的 ToolRegistry
    app/schemas.py                 —— Step / Plan / ToolResult
    app/runtime.py::RunSession     —— 本文件的 RunSession

怎么用：
    1. 先运行 `python loop_plan_execute.py`，看事件顺序；
    2. 按下面标了“【手写顺序】”的顺序，把代码一段段抄到纸上；
    3. 每抄完一段，回答注释里的“这一段解决什么问题”；
    4. 最后再对照真实代码，补并行、授权、断点续跑、会话记忆。

语法说明会尽量就近写在代码旁边。
"""

from __future__ import annotations

import inspect

# dataclass：自动生成 __init__ / __repr__ / __eq__，适合放纯数据。
# field：给可变默认值用；不要写 `steps: list = []`，类级可变默认值会被所有实例共享。
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


# ============================================================
# 一、数据契约
# ============================================================


@dataclass
class Step:
    """一个可执行步骤。

    真实程序里这些字段会直接落进 plan.json，所以必须是可序列化的简单类型。
    `status` 只允许 pending / running / done / failed / skipped。
    """

    id: str
    title: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"
    note: str = ""


@dataclass
class Plan:
    """一次规划的结果。

    kind == "chat" 表示只是聊天，不进入工具循环；
    kind == "task" 才执行 steps。
    """

    goal: str
    steps: list[Step] = field(default_factory=list)
    kind: str = "task"
    reply: str = ""


@dataclass
class ToolResult:
    """工具的统一返回值。

    关键不变量：
      needs_replan == (not ok) or bool(warnings)

    也就是说：
      - ok=False：这一步真的失败，应该考虑重规划；
      - warnings 非空：结果能用但不可靠，也应该重规划；
      - notes / summary：只是给人看的信息，不能放 warnings，否则每一步都会白烧一次重规划。
    """

    ok: bool = True
    data: Any = None
    summary: str = ""
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    artifacts: list[str] = field(default_factory=list)
    # frame 只在进程内传，不写 JSON；真实程序里是 pandas.DataFrame。
    frame: Any = None

    @property
    def needs_replan(self) -> bool:
        # property：像字段一样访问，但每次访问都会重新计算。
        return (not self.ok) or bool(self.warnings)


# ============================================================
# 二、事件总线与会话
# ============================================================


class RunCancelled(Exception):
    """用户点了停止。它不是“程序失败”，收尾时状态应记为 cancelled。"""


class RunSession:
    """最小事件总线。

    真实程序里 session 还负责 SSE、seq/ts、确认请求、取消标记。
    这里只保留主循环需要的三件事：emit、cancelled、finish。
    """

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.cancelled = False
        self.finished = False

    def emit(self, event: dict[str, Any]) -> None:
        # 事件名是前端契约的一部分，不要随便改：
        # run_started / plan / step_start / step_end / assistant_reply / run_finished
        self.events.append(event)
        etype = event.get("type", "?")
        print(f"[event] {etype:<16} {event}")

    def finish(self) -> None:
        self.finished = True


# ============================================================
# 三、工具层
# ============================================================


@dataclass
class ToolContext:
    """工具能看到的全部运行时状态。

    为什么把 data_store / step_results / step_artifacts 放在这里：
    下一步工具可能要说“用 s1 的结果”，它不能自己去读上一步的局部变量，
    只能通过 context 拿。真实程序里这三个字段漏一个，后面的步骤就会断。
    """

    emit: Callable[[dict[str, Any]], None]
    cancelled: Callable[[], bool]
    confirm: Callable[[dict[str, Any]], bool]
    data_store: dict[str, Any] = field(default_factory=dict)
    step_results: dict[str, ToolResult] = field(default_factory=dict)
    step_artifacts: dict[str, list[str]] = field(default_factory=dict)
    network_allowed: bool = True


class ToolRegistry:
    """工具注册表。

    真实 registry.call 的一个关键承诺：**永不向外抛异常**。
    所有异常都翻译成 ToolResult(error_code=...)，主循环只按错误码分支。
    """

    def __init__(self) -> None:
        self._tools: dict[str, Callable[..., ToolResult]] = {}
        self._network: set[str] = set()
        self._interactive: set[str] = set()

    def register(
        self,
        name: str,
        fn: Callable[..., ToolResult],
        *,
        network: bool = False,
        interactive: bool = False,
    ) -> None:
        self._tools[name] = fn
        if network:
            self._network.add(name)
        if interactive:
            self._interactive.add(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def is_network(self, name: str) -> bool:
        return name in self._network

    def is_interactive(self, name: str) -> bool:
        return name in self._interactive

    def call(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        fn = self._tools.get(name)
        if fn is None:
            return ToolResult(
                ok=False,
                error_code="UNKNOWN_TOOL",
                error=f"没有这个工具：{name}",
            )

        # 联网授权：真实程序在调用前弹一次“是否允许联网”，这里用 ctx.network_allowed 模拟。
        if self.is_network(name) and not ctx.network_allowed:
            return ToolResult(
                ok=False,
                error_code="NET_DENIED",
                error=f"{name} 需要联网，用户还没有允许",
            )

        # 先只做“参数绑定”，不执行函数体：
        # 缺字段/多字段/字段名写错 -> BAD_ARGS；
        # 绑定成功后函数体里再抛 TypeError，才算 TOOL_ERROR。
        # 真实 registry 用 Pydantic args_model 做这件事，这里用 inspect 模拟。
        try:
            inspect.signature(fn).bind(ctx, **args)
        except TypeError as e:
            return ToolResult(
                ok=False,
                error_code="BAD_ARGS",
                error=f"{name} 参数不合法：{e}",
            )

        try:
            # **args 是字典展开：等价于 fn(ctx, path=..., title=...)
            result = fn(ctx, **args)
            if not isinstance(result, ToolResult):
                return ToolResult(
                    ok=False,
                    error_code="TOOL_ERROR",
                    error=f"{name} 没有返回 ToolResult",
                )
            return result
        except Exception as e:  # noqa: BLE001
            # 工具内部 bug：主循环不应该重规划，应该直接失败并保留行号。
            return ToolResult(
                ok=False,
                error_code="TOOL_ERROR",
                error=f"{name} 内部异常：{type(e).__name__}: {e}",
            )


# ---------- 演示工具：真实项目里换成 app/tools/ 下的实现 ----------


def _read_table(ctx: ToolContext, path: str) -> ToolResult:
    rows = [
        {"区域": "华东", "金额": 100},
        {"区域": "华北", "金额": 80},
        {"区域": "华东", "金额": 50},
    ]
    return ToolResult(
        ok=True,
        data=rows,
        frame=rows,
        summary=f"读取 {path}，{len(rows)} 行",
    )


def _aggregate(ctx: ToolContext, source: str, group_by: str, metric: str) -> ToolResult:
    rows = ctx.data_store.get(source)
    if not rows:
        return ToolResult(
            ok=False,
            error_code="NOT_FOUND",
            error=f"找不到上一步 {source} 的数据",
        )

    totals: dict[str, float] = {}
    for row in rows:
        key = str(row.get(group_by, ""))
        totals[key] = totals.get(key, 0) + float(row.get(metric, 0))

    out = [{group_by: k, metric: v} for k, v in sorted(totals.items())]
    return ToolResult(
        ok=True,
        data=out,
        frame=out,
        summary=f"按 {group_by} 汇总 {metric}，{len(out)} 组",
    )


def _render_report(ctx: ToolContext, source: str, title: str = "报告") -> ToolResult:
    result = ctx.step_results.get(source)
    if result is None or not result.ok:
        return ToolResult(
            ok=False,
            error_code="NOT_FOUND",
            error=f"找不到上一步 {source} 的结果",
        )

    artifact = f"output/{title}.html"
    return ToolResult(
        ok=True,
        data={"rows": result.data, "url": artifact},
        summary=f"生成 {artifact}",
        artifacts=[artifact],
    )


class DemoRegistry(ToolRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.register("read_table", _read_table)
        self.register("aggregate", _aggregate)
        self.register("render_report", _render_report)


# ============================================================
# 四、规划器
# ============================================================


class PlannerLike(Protocol):
    """规划器的接口。

    Protocol 是“结构化类型”：不要求继承，只要求有这两个方法。
    主循环只依赖接口，不依赖具体的 Planner 实现，方便替换成真实 Planner。
    """

    def make_plan(self, task: str) -> Plan:
        ...

    def replan(
        self,
        task: str,
        done: list[Step],
        failed: Step,
        result: ToolResult,
    ) -> tuple[list[Step], str]:
        ...


class DemoPlanner:
    """假规划器：只认“统计销售并生成报告”这一种任务。

    真实 Planner 会把任务、工具清单、环境探测结果一起发给 LLM，
    再解析 JSON 成 Plan；这里用固定计划演示结构。
    """

    def make_plan(self, task: str) -> Plan:
        if "聊天" in task or not task.strip():
            return Plan(goal=task, kind="chat", reply="你好，我是 LAser。")

        return Plan(
            goal=task,
            steps=[
                Step("s1", "读取销售表", "read_table", {"path": "sales.csv"}),
                Step(
                    "s2",
                    "按区域汇总金额",
                    "aggregate",
                    {"source": "s1", "group_by": "区域", "metric": "金额"},
                    depends_on=["s1"],
                ),
                Step(
                    "s3",
                    "生成报告",
                    "render_report",
                    {"source": "s2", "title": "销售汇总"},
                    depends_on=["s2"],
                ),
            ],
        )

    def replan(
        self,
        task: str,
        done: list[Step],
        failed: Step,
        result: ToolResult,
    ) -> tuple[list[Step], str]:
        # 这里故意只给一个最小重规划：真实程序会带着失败步骤、错误码、
        # 已完成步骤和用户任务重新问规划模型。
        source = done[-1].id if done else "s1"
        return (
            [
                Step(
                    "r1",
                    "改用报告工具重试",
                    "render_report",
                    {"source": source, "title": "重试报告"},
                )
            ],
            f"{failed.id} 失败（{result.error_code}），改为直接生成报告",
        )


# ============================================================
# 五、主循环
# ============================================================


class PlanExecuteLoop:
    """一次运行的生命周期：规划 → 执行 → 重规划 → 收尾。

    【手写顺序】
      1. __init__：只保存状态，不做耗时工作
      2. build_context：建工具上下文
      3. execute：总流程，必须 try/except/finally
      4. plan_phase：拿计划，chat 直接回
      5. run_steps：真正的执行循环
      6. exec_step：调一个工具并登记结果
      7. finish：写终态、发 run_finished
    """

    def __init__(
        self,
        session: RunSession,
        task: str,
        planner: PlannerLike,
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

    def build_context(self) -> ToolContext:
        """构造工具上下文。

        confirm 在真实程序里是 session.ask；cancelled 是函数，不是布尔值，
        因为工具会在长循环里反复调用它。
        """
        self.ctx = ToolContext(
            emit=self.emit,
            cancelled=lambda: self.session.cancelled,
            confirm=lambda req: True,  # 演示：默认同意；真实程序要弹确认
            network_allowed=True,      # 演示：默认允许联网
        )
        return self.ctx

    # -------------------------------------------------------- 总流程

    def execute(self) -> None:
        """总流程。

        语法重点：
          - try / except / finally：无论成功、失败、取消，finally 都必须收尾；
          - 只发一次 run_finished；
          - 取消不是 failed，而是 cancelled。
        """
        self.emit({"type": "run_started", "task": self.task})
        try:
            plan = self.plan_phase()
            if plan is None:
                self.status = "error"
                self.message = "规划阶段没有返回计划"
                return

            if plan.kind == "chat":
                self.emit({"type": "assistant_reply", "text": plan.reply})
                self.status = "done"
                self.message = plan.reply
                return

            self.steps = list(plan.steps)
            self.run_steps()
        except RunCancelled:
            self.status = "cancelled"
            self.message = "用户停止了这次运行"
        except Exception as e:  # noqa: BLE001
            # 这里是“主循环自身的 bug”，不是普通工具失败。
            # 真实程序要把 traceback 写进 meta / 日志，前端只显示一句人话。
            self.status = "error"
            self.message = f"主循环异常：{type(e).__name__}: {e}"
        finally:
            # 不管走哪条路，都必须收尾；漏了这一步前端会永远转圈。
            self.finish()

    def plan_phase(self) -> Plan | None:
        """规划阶段：只负责“拿到计划”，不执行工具。"""
        plan = self.planner.make_plan(self.task)
        self.plan = plan
        self.emit({
            "type": "plan",
            "goal": plan.goal,
            "kind": plan.kind,
            "steps": [s.id for s in plan.steps],
        })
        return plan

    # -------------------------------------------------------- 执行循环

    def run_steps(self) -> None:
        """逐步执行。

        这一段是主循环的心脏。手写时先写注释里的 1~5 步，
        再补错误码、重规划、并行和授权。
        """
        while self.idx < len(self.steps):
            # 1) 每步边界检查取消：长任务要能停下来。
            if self.session.cancelled:
                raise RunCancelled()

            # 2) 防止模型/重规划无限加步骤。
            if self.executed >= self.max_steps:
                self.status = "error"
                self.message = f"超过最大步骤数 {self.max_steps}"
                return

            step = self.steps[self.idx]

            # 3) 已经完成的步骤直接跳过（重规划后可能保留前缀）。
            if step.status == "done":
                self.idx += 1
                continue

            # 4) 依赖检查：依赖没完成，不能调用工具。
            missing = [d for d in step.depends_on if d not in self.done_ids]
            if missing:
                result = ToolResult(
                    ok=False,
                    error_code="DEPENDENCY_MISSING",
                    error=f"{step.id} 依赖的步骤还没完成：{missing}",
                )
            else:
                step.status = "running"
                result = self.exec_step(step)
                self.executed += 1

            # 5) 可信结果：ok=True 且 warnings 为空，才登记完成。
            # 注意不能只写 if result.ok：warnings 表示“能用但不可靠”，
            # 按契约也要重规划；否则这个字段就白定义了。
            if not result.needs_replan:
                step.status = "done"
                self.done_ids.add(step.id)
                self.idx += 1
                continue

            # 6) 失败/不可靠：先判断是不是“重试也没用”的内部错误。
            step.status = "failed"
            if result.warnings:
                reason = "结果不可靠：" + "；".join(result.warnings)
            else:
                reason = result.error or result.error_code or "未知错误"
            self.emit({
                "type": "notice",
                "level": "warn",
                "message": f"{step.id} 不可用：{reason}",
            })

            if result.error_code == "TOOL_ERROR":
                # 工具内部异常 = 代码 bug，重规划也修不好，直接停。
                # BAD_ARGS / NOT_FOUND / 业务码则交给 replan 或问用户，
                # 不要在这里一刀切。
                self.status = "error"
                self.message = f"{step.id} 工具内部错误，停止：{result.error}"
                return

            # 7) 还有重规划预算就重规划；否则保留失败终态。
            if self.replans >= self.max_replans:
                self.status = "error"
                self.message = f"{step.id} 失败，且已用完重规划次数：{result.error}"
                return

            new_steps, why = self.planner.replan(
                self.task, [s for s in self.steps if s.status == "done"], step, result
            )
            self.replans += 1
            if not new_steps:
                self.status = "error"
                self.message = f"{step.id} 失败，重规划没有给出新步骤：{why}"
                return

            # 用新步骤替换“当前失败步骤及之后”的部分，保留前面已完成的步骤。
            self.steps = self.steps[: self.idx] + new_steps
            if self.plan is not None:
                self.plan.steps = self.steps
            self.emit({
                "type": "plan",
                "goal": self.plan.goal if self.plan else self.task,
                "kind": "task",
                "steps": [s.id for s in self.steps],
                "source": "replan",
                "reason": why,
            })

    def exec_step(self, step: Step) -> ToolResult:
        """执行一个步骤，并登记三张表。

        漏掉任何一张表，后面的步骤都会缺数据：
          ctx.data_store[step.id]      -> 下一步 aggregate(source="s1")
          ctx.step_results[step.id]    -> write_file 引用 “s2 的结论”
          ctx.step_artifacts[step.id]  -> render_report(charts=["s3"])
        """
        if self.ctx is None:
            raise RuntimeError("先调用 build_context()")

        self.emit({"type": "step_start", "step_id": step.id, "title": step.title})
        result = self.registry.call(step.tool, step.args, self.ctx)

        if result.frame is not None:
            self.ctx.data_store[step.id] = result.frame
        self.ctx.step_results[step.id] = result
        self.ctx.step_artifacts[step.id] = list(result.artifacts)

        self.emit({
            "type": "step_end",
            "step_id": step.id,
            "ok": result.ok,
            "summary": result.summary,
            "error_code": result.error_code,
        })
        return result

    # -------------------------------------------------------- 收尾

    def finish(self) -> None:
        """只收尾一次：终态、事件、session.finish。"""
        if self._finished:
            return
        self._finished = True
        # dict.fromkeys 按首次出现顺序去重；同一产物可能被多个步骤登记。
        artifacts = list(dict.fromkeys(
            a for arts in (self.ctx.step_artifacts.values() if self.ctx else [])
            for a in arts
        ))
        self.emit({
            "type": "run_finished",
            "status": self.status,
            "message": self.message,
            "executed": self.executed,
            "replans": self.replans,
            "artifacts": artifacts,
        })
        self.session.finish()

    def emit(self, event: dict[str, Any]) -> None:
        # 只走 session.emit：真实程序里它负责线程安全、seq、插件转发。
        self.session.emit(event)


# ============================================================
# 六、演示入口
# ============================================================


if __name__ == "__main__":
    # 这一小段是“可运行的外壳”：真实项目里把 DemoPlanner / DemoRegistry
    # 换成 app/planner.py::Planner 和 app/registry.py::build_registry 即可。
    session = RunSession()
    loop = PlanExecuteLoop(
        session=session,
        task="统计销售并生成报告",
        planner=DemoPlanner(),
        registry=DemoRegistry(),
    )

    # 手写时先只写 build_context + execute + plan_phase + run_steps + exec_step + finish，
    # 跑通后再补重规划分支。
    loop.build_context()

    # 演示一次取消：把下面这行取消注释，run_steps 会在下一个步骤边界抛 RunCancelled。
    # session.cancelled = True

    loop.execute()

    assert session.finished, "必须调用 session.finish()"
    assert session.events[-1]["type"] == "run_finished", "最后一个事件必须是 run_finished"
    print("\n最终状态：", loop.status, "| 已执行：", loop.executed, "| 重规划：", loop.replans)
