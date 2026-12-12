# -*- coding: utf-8 -*-
"""手写主循环 · 版本 B：ReAct（思考 → 行动 → 观察）循环

和版本 A 的区别
----------------
版本 A（当前 LAser）：
    先让规划模型一次性给出完整 steps，再逐步执行；失败才回去重规划。

版本 B（本文件）：
    不预先给出完整计划。每一轮把“任务 + 已发生的观察”交给模型，
    模型只决定“下一步调哪个工具”或“已经可以回答”。
    也就是说，计划是**边做边长出来的**，不是一开始就固定的。

这不是说 B 更好。两者取舍：
    A：可预览、可断点、可并行、计划稳定；适合多步骤数据任务。
    B：灵活、少一次大规划、遇到新情况能立刻改；适合开放式调查/排错。
    真实产品常用混合：先粗计划，再在每一步用 ReAct 微调。

对应生产代码的思路：
    app/executor.py::_Run          —— 计划-执行-重规划（版本 A）
    app/orchestrator.py            —— 规划模型 / 执行模型分工（另一种变体）
    本文件                         —— 最小 ReAct 循环，用于对照学习

运行：
    python loop_react.py

语法提示：
    Protocol  —— 只描述“必须有哪些方法”，不要求继承；
    dataclass —— 自动生成构造器；
    for/while —— 这里用 for + max_steps 做硬上限，避免模型无限调工具。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

# 复用版本 A 的契约和演示工具，保证两个循环面对同一套 ToolResult / ToolContext。
# 真正手写时，可以把这些契约拆到 contracts.py。
from loop_plan_execute import (
    DemoPlanner,
    DemoRegistry,
    Plan,
    PlannerLike,
    RunCancelled,
    RunSession,
    Step,
    ToolContext,
    ToolRegistry,
)


# ============================================================
# 一、ReAct 的数据：动作 + 观察
# ============================================================


@dataclass
class AgentAction:
    """模型这一轮的决定。

    三种合法形态：
      1. tool 有值、final 为空  -> 调工具；
      2. tool 为空、final 有值  -> 直接回答，循环结束；
      3. 两者都为空             -> 非法，主循环要报错，不能静默继续。
    """

    thought: str = ""
    tool: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    final: str | None = None
    # 混合版专用：模型可以声明“这一步对应计划里的哪个步骤”。
    # 纯 ReAct（ReActLoop）可以不填，主循环不会强制要求。
    step_id: str | None = None
    # 计划还有未完成项时，模型是否可以提前结束。
    # 默认 False：必须先完成，或者显式允许“部分完成”。
    allow_partial: bool = False


@dataclass
class Observation:
    """一次工具调用的结果，喂回给模型。

    这是 ReAct 和“一次性计划”的关键差别：
    模型下一轮能看到真实结果，而不是只能按原计划往下走。
    """

    call_id: str
    tool: str
    args: dict[str, Any]
    ok: bool
    summary: str = ""
    error: str = ""
    error_code: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def needs_replan(self) -> bool:
        # 和 ToolResult 同一口径：ok=False 或 warnings 非空都算不可靠。
        return (not self.ok) or bool(self.warnings)


class ReActModel(Protocol):
    """模型接口：只要求一个 next_action。

    真实实现里，这里通常会：
      - 把 tools 的 JSON Schema 一起发给模型；
      - 要求模型返回 tool_calls 或 final；
      - 把 Observation 转成 tool role 的消息。
    """

    def next_action(
        self,
        task: str,
        history: list[Observation],
        tool_names: list[str],
    ) -> AgentAction:
        ...


class FakeReActModel:
    """假模型：按观察数量决定下一步，用来演示循环。

    真实模型不会这么死板；它可能第一次读表，发现数据不对，
    第二轮改去 web_search，第三轮再决定要不要出报告。
    """

    def next_action(
        self,
        task: str,
        history: list[Observation],
        tool_names: list[str],
    ) -> AgentAction:
        if not history:
            return AgentAction(
                thought="先看数据长什么样",
                tool="read_table",
                args={"path": "sales.csv"},
            )

        if len(history) == 1:
            return AgentAction(
                thought="数据读到了，按区域汇总金额",
                tool="aggregate",
                args={
                    "source": history[0].call_id,
                    "group_by": "区域",
                    "metric": "金额",
                },
            )

        if len(history) == 2:
            return AgentAction(
                thought="汇总完成，生成报告",
                tool="render_report",
                args={"source": history[1].call_id, "title": "销售汇总"},
            )

        return AgentAction(
            thought="报告已经生成，可以回答用户",
            final="已完成：读取销售表、按区域汇总金额，并生成销售汇总报告。",
        )


class PlanAwareReActModel(Protocol):
    """混合版模型接口：比纯 ReAct 多一份“计划进度”。

    `plan` 不是完整 Step 对象，而是：
        [{"id": "s1", "title": "...", "tool": "...", "status": "pending"}, ...]
    这样每轮 prompt 不会因为 JSON 太大而爆炸。
    """

    def next_action(
        self,
        task: str,
        history: list[Observation],
        tool_names: list[str],
        plan: list[dict[str, Any]],
    ) -> AgentAction:
        ...


class FakeHybridModel:
    """假混合模型：按计划走，但每一步都能看到上一步的真实观察。

    真实模型可以在这里做三件事：
      1. 按计划选下一步；
      2. 发现计划不对，改调别的工具；
      3. 所有步骤完成后给 final。
    """

    def next_action(
        self,
        task: str,
        history: list[Observation],
        tool_names: list[str],
        plan: list[dict[str, Any]],
    ) -> AgentAction:
        pending = [p for p in plan if p["status"] == "pending"]
        failed = [p for p in plan if p["status"] == "failed"]

        if not pending:
            if failed:
                return AgentAction(
                    thought="有步骤失败，先如实告诉用户，不假装完成",
                    final="计划里有些步骤没有完成：" + "、".join(p["title"] for p in failed),
                    allow_partial=True,
                )
            return AgentAction(
                thought="计划上的步骤都完成了",
                final="已完成：读取销售表、按区域汇总金额，并生成销售汇总报告。",
            )

        step = pending[0]
        tool = step["tool"]
        args = dict(step.get("args") or {})

        # 计划里的 source 写的是计划步骤 id（s1/s2）；
        # 执行后真实结果 id 是 a1/a2。演示里用最近一次观察的 call_id 替换。
        if tool == "aggregate" and history:
            args["source"] = history[-1].call_id
        if tool == "render_report" and history:
            args["source"] = history[-1].call_id

        return AgentAction(
            thought=f"按计划执行：{step['title']}",
            tool=tool,
            args=args,
            step_id=step["id"],
        )


# ============================================================
# 二、ReAct 主循环
# ============================================================


class ReActLoop:
    """不预先规划，每一轮“想一下 → 调一个工具 → 看结果”。

    【手写顺序】
      1. __init__：保存 session / model / registry / 上限
      2. build_context：和版本 A 一样，建工具上下文
      3. execute：for 循环 + try/finally
      4. act：执行一个动作，把结果变成 Observation
      5. finish：只收尾一次
    """

    def __init__(
        self,
        session: RunSession,
        task: str,
        model: ReActModel,
        registry: ToolRegistry,
        *,
        max_steps: int = 8,
    ) -> None:
        self.session = session
        self.task = task
        self.model = model
        self.registry = registry
        self.max_steps = max_steps

        self.ctx: ToolContext | None = None
        self.history: list[Observation] = []
        self.status = "done"
        self.message = ""
        self._finished = False
        self._seen_actions: set[tuple[str, str]] = set()

    def build_context(self) -> ToolContext:
        self.ctx = ToolContext(
            emit=self.emit,
            cancelled=lambda: self.session.cancelled,
            confirm=lambda req: True,   # 演示默认同意
            network_allowed=True,       # 演示默认允许联网
        )
        return self.ctx

    # -------------------------------------------------------- 总流程

    def execute(self) -> None:
        """ReAct 主循环。

        注意它不是“for step in plan.steps”，而是：
            for 轮次 in range(max_steps):
                动作 = 模型看历史后决定
                如果不是 final：执行动作，把观察追加进历史
                如果是 final：结束

        语法重点：
          - for ... else：循环正常跑完（没有 break）才执行 else；
            这里用 else 表示“跑满 max_steps 还没 final”，要报错。
          - try/finally：无论模型报错、工具报错、用户取消，都收尾。
        """
        self.emit({"type": "run_started", "task": self.task, "mode": "react"})
        try:
            if self.ctx is None:
                self.build_context()

            for round_no in range(1, self.max_steps + 1):
                # 每轮边界检查取消，保证长任务能停。
                if self.session.cancelled:
                    raise RunCancelled()

                action = self.model.next_action(
                    self.task, self.history, self.registry.names()
                )
                self.emit({
                    "type": "thought",
                    "round": round_no,
                    "text": action.thought,
                })

                # 形态 1：直接回答。
                if action.final is not None:
                    self.emit({"type": "assistant_reply", "text": action.final})
                    self.status = "done"
                    self.message = action.final
                    return

                # 形态 2/3：必须有工具；没有就是模型输出不合法。
                if not action.tool:
                    self.status = "error"
                    self.message = "模型既没有给工具，也没有给最终回答"
                    return

                # 防复读：同一工具 + 同一参数，第二次出现就直接停。
                # 这就是“没有火车站的城市反复调用”在循环层的最后一道保险。
                signature = (
                    action.tool,
                    json.dumps(action.args, ensure_ascii=False, sort_keys=True),
                )
                if signature in self._seen_actions:
                    self.status = "error"
                    self.message = (
                        f"检测到重复动作：{action.tool} 的参数没有变化。"
                        "请换工具/换参数，或者直接回答用户。"
                    )
                    return
                self._seen_actions.add(signature)

                observation = self.act(round_no, action)
                self.history.append(observation)
                if not observation.ok:
                    # ReAct 允许“失败也是观察”：模型下一轮可以换工具。
                    # 但如果是工具自身 bug，继续循环只会烧钱，直接停。
                    if observation.error_code == "TOOL_ERROR":
                        self.status = "error"
                        self.message = f"工具内部错误：{observation.error}"
                        return

            # for 正常结束 = 跑满 max_steps 还没有 final。
            # 如果这里写了 break，就不会进 else。
            self.status = "error"
            self.message = f"超过最大轮数 {self.max_steps}，模型还没有给出最终回答"
        except RunCancelled:
            self.status = "cancelled"
            self.message = "用户停止了这次运行"
        except Exception as e:  # noqa: BLE001
            self.status = "error"
            self.message = f"ReAct 主循环异常：{type(e).__name__}: {e}"
        finally:
            self.finish()

    # -------------------------------------------------------- 单个动作

    def act(self, round_no: int, action: AgentAction) -> Observation:
        """执行一个工具动作，并把 ToolResult 转成 Observation。"""
        if self.ctx is None:
            raise RuntimeError("先调用 build_context()")

        call_id = f"a{round_no}"

        # 交互式工具（覆盖写、造工具）不能悄悄跑；真实程序这里要弹确认。
        if self.registry.is_interactive(action.tool) and not self.ctx.confirm({
            "type": "confirm",
            "tool": action.tool,
            "args": action.args,
        }):
            return Observation(
                call_id=call_id,
                tool=action.tool,
                args=action.args,
                ok=False,
                error="用户没有确认这个交互式工具",
                error_code="USER_REJECTED",
            )

        self.emit({
            "type": "step_start",
            "step_id": call_id,
            "tool": action.tool,
            "args": action.args,
        })
        result = self.registry.call(action.tool, action.args, self.ctx)

        # 和版本 A 一样：这三张表必须登记。
        if result.frame is not None:
            self.ctx.data_store[call_id] = result.frame
        self.ctx.step_results[call_id] = result
        self.ctx.step_artifacts[call_id] = list(result.artifacts)

        observation = Observation(
            call_id=call_id,
            tool=action.tool,
            args=action.args,
            ok=result.ok,
            summary=result.summary,
            error=result.error or "",
            error_code=result.error_code,
            warnings=list(result.warnings),
        )
        self.emit({
            "type": "step_end",
            "step_id": call_id,
            "ok": result.ok,
            "summary": result.summary,
            "error_code": result.error_code,
            "observation": observation.summary,
        })
        return observation

    # -------------------------------------------------------- 收尾

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        artifacts = list(dict.fromkeys(
            a for arts in (self.ctx.step_artifacts.values() if self.ctx else [])
            for a in arts
        ))
        self.emit({
            "type": "run_finished",
            "status": self.status,
            "message": self.message,
            "rounds": len(self.history),
            "artifacts": artifacts,
        })
        self.session.finish()

    def emit(self, event: dict[str, Any]) -> None:
        self.session.emit(event)


class ReActPlanLoop:
    """混合版：ReAct + Plan steps。

    和纯 ReAct 的区别：
      - 开始先让 planner 给一个 Plan；
      - 每轮把 plan 的进度（id / title / status）交给模型；
      - 模型仍然可以看 observation 改工具；
      - 完成动作时把对应的计划步骤标成 done；
      - final 前检查计划里还有没有未完成项。

    和 A 的区别：
      - 不按 `steps[idx]` 硬推进；
      - 模型可以选择计划里的任意 pending 步骤，也可以调计划外的工具；
      - 计划是“软约束”，不是铁轨。
    """

    def __init__(
        self,
        session: RunSession,
        task: str,
        planner: PlannerLike,
        model: PlanAwareReActModel,
        registry: ToolRegistry,
        *,
        max_steps: int = 10,
        max_replans: int = 2,
    ) -> None:
        self.session = session
        self.task = task
        self.planner = planner
        self.model = model
        self.registry = registry
        self.max_steps = max_steps
        self.max_replans = max_replans

        self.ctx: ToolContext | None = None
        self.plan: Plan | None = None
        self.steps: dict[str, Step] = {}
        self.history: list[Observation] = []
        self.executed = 0
        self.replans = 0
        self.done_ids: set[str] = set()
        self.status = "done"
        self.message = ""
        self._finished = False
        self._seen_actions: set[tuple[str, str]] = set()
        self._completion_warnings = 0

    def build_context(self) -> ToolContext:
        self.ctx = ToolContext(
            emit=self.emit,
            cancelled=lambda: self.session.cancelled,
            confirm=lambda req: True,
            network_allowed=True,
        )
        return self.ctx

    def plan_view(self) -> list[dict[str, Any]]:
        """只把计划进度给模型，不把整个 Step 对象每轮重复塞进去。"""
        return [
            {
                "id": s.id,
                "title": s.title,
                "tool": s.tool,
                "args": dict(s.args),
                "status": s.status,
            }
            for s in self.steps.values()
        ]

    # -------------------------------------------------------- 总流程

    def execute(self) -> None:
        self.emit({"type": "run_started", "task": self.task, "mode": "react-plan"})
        try:
            if self.ctx is None:
                self.build_context()

            plan = self.planner.make_plan(self.task)
            self.plan = plan
            self.steps = {s.id: s for s in plan.steps}
            self.emit({
                "type": "plan",
                "goal": plan.goal,
                "kind": plan.kind,
                "steps": [s.id for s in plan.steps],
                "source": "react-plan",
            })

            if plan.kind == "chat":
                self.emit({"type": "assistant_reply", "text": plan.reply})
                self.status = "done"
                self.message = plan.reply
                return

            for round_no in range(1, self.max_steps + 1):
                if self.session.cancelled:
                    raise RunCancelled()

                action = self.model.next_action(
                    self.task, self.history, self.registry.names(), self.plan_view()
                )
                self.emit({
                    "type": "thought",
                    "round": round_no,
                    "text": action.thought,
                })

                # final 前先做“计划完成度”检查。
                if action.final is not None:
                    unfinished = [
                        s for s in self.steps.values()
                        if s.status not in ("done", "skipped")
                    ]
                    if unfinished and not action.allow_partial:
                        self._completion_warnings += 1
                        msg = (
                            "计划里还有未完成步骤："
                            + "、".join(f"{s.id} {s.title}" for s in unfinished)
                            + "。请继续完成，或在 final 里明确 allow_partial=True 并说明哪些没做。"
                        )
                        self.emit({"type": "notice", "level": "warn", "message": msg})
                        # 把“计划未完成”当作一条观察喂回模型；不是工具错误。
                        self.history.append(Observation(
                            call_id=f"gate{self._completion_warnings}",
                            tool="plan_gate",
                            args={},
                            ok=False,
                            summary=msg,
                            error=msg,
                            error_code="PLAN_INCOMPLETE",
                        ))
                        if self._completion_warnings >= 2:
                            self.status = "error"
                            self.message = msg
                            return
                        continue

                    self.emit({"type": "assistant_reply", "text": action.final})
                    self.status = "done"
                    self.message = action.final
                    return

                if not action.tool:
                    self.status = "error"
                    self.message = "模型既没有给工具，也没有给最终回答"
                    return

                # 防复读：同一工具 + 同一参数第二次出现，直接停止。
                signature = (
                    action.tool,
                    json.dumps(action.args, ensure_ascii=False, sort_keys=True),
                )
                if signature in self._seen_actions:
                    self.status = "error"
                    self.message = (
                        f"检测到重复动作：{action.tool} 的参数没有变化。"
                        "请换工具/换参数，或者直接回答用户。"
                    )
                    return
                self._seen_actions.add(signature)

                observation = self.act(round_no, action)
                self.history.append(observation)
                self.executed += 1

                if observation.error_code == "TOOL_ERROR":
                    self.status = "error"
                    self.message = f"工具内部错误：{observation.error}"
                    return

                # 失败/不可靠步骤可以重规划；成功步骤已经在 act() 里标 done。
                if observation.needs_replan and action.step_id in self.steps:
                    self._maybe_replan(action.step_id, observation)

            # for 正常跑完 = 到 max_steps 还没有 final
            self.status = "error"
            self.message = f"超过最大轮数 {self.max_steps}，还没有给出最终回答"
        except RunCancelled:
            self.status = "cancelled"
            self.message = "用户停止了这次运行"
        except Exception as e:  # noqa: BLE001
            self.status = "error"
            self.message = f"混合主循环异常：{type(e).__name__}: {e}"
        finally:
            self.finish()

    # -------------------------------------------------------- 单个动作

    def act(self, round_no: int, action: AgentAction) -> Observation:
        if self.ctx is None:
            raise RuntimeError("先调用 build_context()")

        call_id = f"a{round_no}"
        if self.registry.is_interactive(action.tool) and not self.ctx.confirm({
            "type": "confirm", "tool": action.tool, "args": action.args,
        }):
            return Observation(
                call_id=call_id, tool=action.tool, args=action.args,
                ok=False, error="用户没有确认这个交互式工具",
                error_code="USER_REJECTED",
            )

        self.emit({
            "type": "step_start",
            "step_id": call_id,
            "plan_step_id": action.step_id,
            "tool": action.tool,
            "args": action.args,
        })
        result = self.registry.call(action.tool, action.args, self.ctx)

        if result.frame is not None:
            self.ctx.data_store[call_id] = result.frame
            # 计划里的 args 常写 source="s1"；执行后的真实 id 是 a1。
            # 两个都存，模型按计划写参数也能取到数据。
            if action.step_id:
                self.ctx.data_store[action.step_id] = result.frame
        self.ctx.step_results[call_id] = result
        self.ctx.step_artifacts[call_id] = list(result.artifacts)
        if action.step_id:
            self.ctx.step_results[action.step_id] = result
            self.ctx.step_artifacts[action.step_id] = list(result.artifacts)

        # 计划步骤状态：只有模型明确声明 step_id 才更新。
        if action.step_id and action.step_id in self.steps:
            step = self.steps[action.step_id]
            # warnings 也算“不可靠”，不能直接标 done。
            step.status = "done" if not result.needs_replan else "failed"
            if step.status == "done":
                self.done_ids.add(step.id)

        observation = Observation(
            call_id=call_id,
            tool=action.tool,
            args=action.args,
            ok=result.ok,
            summary=result.summary,
            error=result.error or "",
            error_code=result.error_code,
            warnings=list(result.warnings),
        )
        self.emit({
            "type": "step_end",
            "step_id": call_id,
            "plan_step_id": action.step_id,
            "ok": result.ok,
            "summary": result.summary,
            "error_code": result.error_code,
        })
        return observation

    def _maybe_replan(self, failed_id: str, observation: Observation) -> None:
        """失败步骤的轻量重规划：只替换失败的那一项，不推翻整个计划。"""
        if self.ctx is None or self.replans >= self.max_replans:
            return
        failed = self.steps.get(failed_id)
        result = self.ctx.step_results.get(observation.call_id)
        if failed is None or result is None:
            return

        done = [s for s in self.steps.values() if s.status == "done"]
        new_steps, why = self.planner.replan(self.task, done, failed, result)
        if not new_steps:
            return

        self.replans += 1
        # 保留其它计划步骤，只把失败项换成新步骤。
        self.plan.steps = [
            s for s in self.plan.steps if s.id != failed_id
        ] + new_steps
        self.steps = {s.id: s for s in self.plan.steps}
        self.emit({
            "type": "plan",
            "goal": self.plan.goal,
            "kind": "task",
            "steps": [s.id for s in self.plan.steps],
            "source": "react-plan-replan",
            "reason": why,
        })

    # -------------------------------------------------------- 收尾

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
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
            "plan": [
                {"id": s.id, "status": s.status, "title": s.title}
                for s in self.steps.values()
            ],
            "artifacts": artifacts,
        })
        self.session.finish()

    def emit(self, event: dict[str, Any]) -> None:
        self.session.emit(event)


# ============================================================
# 三、演示入口
# ============================================================


def run_pure_react_demo() -> None:
    session = RunSession()
    loop = ReActLoop(
        session=session,
        task="统计销售并生成报告",
        model=FakeReActModel(),
        registry=DemoRegistry(),
        max_steps=6,
    )
    loop.build_context()
    loop.execute()

    assert session.finished
    assert session.events[-1]["type"] == "run_finished"
    print("\n纯 ReAct 最终状态：", loop.status, "| 轮数：", len(loop.history))


def run_hybrid_demo() -> None:
    session = RunSession()
    loop = ReActPlanLoop(
        session=session,
        task="统计销售并生成报告",
        planner=DemoPlanner(),
        model=FakeHybridModel(),
        registry=DemoRegistry(),
        max_steps=8,
    )
    loop.build_context()
    loop.execute()

    assert session.finished
    assert session.events[-1]["type"] == "run_finished"
    assert all(s.status in ("done", "skipped") for s in loop.steps.values()), loop.steps
    print("\n混合版最终状态：", loop.status, "| 已执行：", loop.executed)


if __name__ == "__main__":
    import sys

    # python loop_react.py           -> 纯 ReAct
    # python loop_react.py hybrid    -> 混合版（Plan + ReAct）
    if "hybrid" in sys.argv:
        run_hybrid_demo()
    else:
        run_pure_react_demo()
