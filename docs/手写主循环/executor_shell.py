# -*- coding: utf-8 -*-
# ruff: noqa: F401  # 手写壳：方法体还是 TODO，import 先留着，填完自然用到
"""手写主循环 · 经典 executor 生产级外壳。

参考实现：app/executor.py（当前 2144 行，_Run 29 个方法）。
本文件保留入口、类常量、字段清单、方法签名，以及 execute / _finish_fallback
的完整收尾状态机；其余方法体留 TODO，用来手写。
复制到 app/executor_loop.py 后再填；填完前不要接到 app/api/runs.py。

辅助函数一律从 app.executor import，不复制：
  _now / memory_for_prompt / _sanity_block / _fact_line / _remember_turn /
  _diagnose / pick_parallel_batch / _ensure_network / ThinkPump / WaitHint

检查：
  python docs/手写主循环/check_executor_shell.py
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import attempts, evidence, log, resume
from .atomic import atomic_write_json
from .config import Config, apply_network
from .context_window import info as context_info
from .executor import (KIND_MAP, THINK_FLUSH, ThinkPump, WaitHint,
                       _diagnose, _ensure_network, _fact_line, _now,
                       _remember_turn, _sanity_block, memory_for_prompt,
                       pick_parallel_batch)
from .llm import LLM
from .planner import (PlanAbort, PlanFailed, PlanProgress, PlanRedirected,
                      Planner, RunCancelled, _arg_refs, answer_insufficient)
from .progress import ProgressLedger
from .registry import ToolContext, ToolRegistry
from .runtime import RunSession
from .sandbox import Sandbox
from .schemas import Plan, Step, ToolResult
from .subagent import (SubResult, run_step as run_sub_step, run_sub_task,
                       sub_config)

TITLE_SYSTEM = (
    "把用户这句话缩成一个标题，用来认出这段对话。"
    "只输出标题：8–16 个汉字，不要引号、不要标点、不要解释。"
    "去掉「帮我」「关于」这类空话，说清做什么、对什么。"
)


class _Run:
    """一次运行的完整生命周期：规划 → 执行 → 收尾。

    为什么是个类而不是一个大函数：状态有近 30 项（每步摘要、并行计数、
    产物表、会话事实…），塞在一个函数里时 ruff 的圈复杂度是 74，
    改一个分支要在六百行里找上下文。拆成方法后每条分支只属于一个阶段，
    `_finish` 只关心"怎么讲结果"，`_run_steps` 只关心"怎么跑"。
    """

    _PLAN_CHOICES = [
        {"value": "wait", "label": "继续等"},
        {"value": "quick", "label": "先给个粗计划"},
        {"value": "stop", "label": "停下来，我换个说法"},
    ]
    _FAIL_CHOICES = [
        {"value": "retry", "label": "重试这步", "cls": "primary2"},
        {"value": "skip", "label": "跳过这步，继续"},
        {"value": "stop", "label": "停下来"},
    ]
    _MAX_STEP_RETRY = 2
    _QUICK_GUIDE = (
        "先给一个最小可行的计划：最多 3 步，第一步就要是能直接执行的工具调用，"
        "细节留到后面边做边补；不要再权衡方案、不要再补充背景。"
    )
    _PLAN_REDIRECT_MAX = 3
    _TITLE_SYSTEM = TITLE_SYSTEM

    def __init__(self, session: RunSession, task: str, cfg: Config, registry: ToolRegistry, sandbox: Sandbox, context: list[dict] | None=None, conversation=None, home_node: str='') -> None:
        # TODO: see app/executor.py:408-528
        # 30 fields: session/task/cfg/registry/sandbox/context/conversation/home_node/
        # run_id/run_dir/out_dir/trace_path/answer_text/plan/_finished_emitted/_emit_lock/
        # _agent_lock/started/started_at/ctx/planner/sub_ready/_resume_*/done_ids/
        # agent_seq/_sub_llms/_redact0
        raise NotImplementedError("TODO: __init__()")

    def _init_state(self) -> None:
        # TODO: see app/executor.py:531
        raise NotImplementedError("TODO: _init_state()")

    def emit(self, event: dict) -> None:
        # TODO: see app/executor.py:595
        raise NotImplementedError("TODO: emit()")

    def write_meta(self, **fields) -> None:
        # TODO: see app/executor.py:609
        raise NotImplementedError("TODO: write_meta()")

    def new_sub_llm(self) -> LLM:
        # TODO: see app/executor.py:635
        raise NotImplementedError("TODO: new_sub_llm()")

    def _spawn(self, goal: str, hint: str='') -> ToolResult:
        # TODO: see app/executor.py:646
        raise NotImplementedError("TODO: _spawn()")

    def _plan_tap(self, think, progress: PlanProgress):
        # TODO: see app/executor.py:691
        raise NotImplementedError("TODO: _plan_tap()")

    def _compact_context(self) -> None:
        # TODO: see app/executor.py:698
        raise NotImplementedError("TODO: _compact_context()")

    def _plan_with_checks(self, think) -> Plan:
        # TODO: see app/executor.py:720
        raise NotImplementedError("TODO: _plan_with_checks()")

    def _watch_plan(self, th, box, progress: PlanProgress, abort: PlanAbort):
        # TODO: see app/executor.py:771
        raise NotImplementedError("TODO: _watch_plan()")

    def _check_plan_progress(self, progress: PlanProgress, abort: PlanAbort, th):
        # TODO: see app/executor.py:798
        raise NotImplementedError("TODO: _check_plan_progress()")

    def _ask_plan_stall(self, waited: float, progress: PlanProgress, th) -> str:
        # TODO: see app/executor.py:826
        raise NotImplementedError("TODO: _ask_plan_stall()")

    def _ask_step_fail(self, step, result) -> str:
        # TODO: see app/executor.py:868
        raise NotImplementedError("TODO: _ask_step_fail()")

    def _kick_title(self) -> None:
        # TODO: see app/executor.py:896
        raise NotImplementedError("TODO: _kick_title()")

    def _plan_phase(self) -> Plan | None:
        # TODO: see app/executor.py:956
        raise NotImplementedError("TODO: _plan_phase()")

    def _save_resume(self, status: str | None=None) -> dict:
        # TODO: see app/executor.py:1055
        raise NotImplementedError("TODO: _save_resume()")

    def _crashed_run(self) -> str:
        # TODO: see app/executor.py:1094
        raise NotImplementedError("TODO: _crashed_run()")

    def _try_resume(self) -> Plan | None:
        # TODO: see app/executor.py:1128
        raise NotImplementedError("TODO: _try_resume()")

    def record_step(self, st: Step, res: ToolResult, tool: str, args: dict) -> None:
        # TODO: see app/executor.py:1214
        raise NotImplementedError("TODO: record_step()")

    def _drop_new_written(self, before: int, protected: set[str]) -> list[str]:
        # TODO: see app/executor.py:1249
        raise NotImplementedError("TODO: _drop_new_written()")

    def run_batch(self, idxs: list[int]) -> int | None:
        # TODO: see app/executor.py:1268
        raise NotImplementedError("TODO: run_batch()")

    def _missing_escalate(self, step, result) -> str | None:
        # TODO: see app/executor.py:1378
        raise NotImplementedError("TODO: _missing_escalate()")

    def _ask_text(self, tool: str, fields: list) -> str:
        # TODO: see app/executor.py:1402
        raise NotImplementedError("TODO: _ask_text()")

    def _run_steps(self) -> None:
        # TODO: see app/executor.py:1415
        raise NotImplementedError("TODO: _run_steps()")

    def _usage_report(self) -> dict:
        # TODO: see app/executor.py:1726
        raise NotImplementedError("TODO: _usage_report()")

    def _over_budget(self) -> str:
        # TODO: see app/executor.py:1764
        raise NotImplementedError("TODO: _over_budget()")

    def _finish(self) -> None:
        # TODO: see app/executor.py:1783
        raise NotImplementedError("TODO: _finish()")

    def execute(self) -> None:
        """跑一整轮：规划 → 执行 → 收尾。

        每一步的失败都在各自阶段里处理完（写 meta、发事件、记会话节点），
        走到这里只剩"按顺序调用"，不再有分支 —— 但**收尾必须有 finally**：
        一次逃逸的异常如果跳过了 `_finish()`，会话会永远停在"运行中"，
        `resume.json` 也会留在磁盘上，下一句「继续」就被当成崩溃现场重放。
        """
        state_ready = False
        crashed: BaseException | None = None
        try:
            # 先看是不是"接着上一轮"：用户点了停止/某步失败之后说「继续」，
            # 不能把已经做完的步骤再跑一遍（见 app/resume.py）。
            self.plan = self._try_resume() or self._plan_phase()
            if self.plan is None:
                return                    # 规划阶段已经自己写过 meta、发过事件了
            self._init_state()
            state_ready = True
            self._run_steps()
        except BaseException as e:  # noqa: BLE001 —— 兜底，不让异常带走收尾
            crashed = e
            log.exc(f"run_agent/{self.run_id}", e)
            if getattr(self, "status", "") != "cancelled":
                self.status = "cancelled" if self.session.cancelled.is_set() else "failed"
            self.message = (getattr(self, "message", "")
                            or f"运行中断：{type(e).__name__}: {e}")
            try:
                self.emit({"type": "notice", "level": "err", "message": self.message})
            except Exception:  # noqa: BLE001
                pass
        finally:
            if state_ready and self.plan is not None:
                try:
                    self._finish()
                except BaseException as e:  # noqa: BLE001
                    log.exc(f"run_agent/{self.run_id}/finish", e)
                    self._finish_fallback(e)
            elif crashed is not None:
                # 规划/初始化就挂了：没有 plan 也没有计数器，`_finish()` 写不了，
                # 但 meta 和结束事件得补上，否则界面永远转圈、下次「继续」还会重放。
                self._finish_fallback(crashed)
            try:
                # 兜底关掉原件保护（规划阶段失败时不会走到 `_finish`）
                self.sandbox.end_run()
            except Exception:  # noqa: BLE001
                pass
            self.session.finish()

    def _finish_fallback(self, e: BaseException) -> None:
        """收尾本身失败（或根本没走到收尾）时的最小补救：meta 到终态 + 发结束事件。"""
        # 原件保护由 run_agent 的 finally 统一关掉，这里不再重复
        if self._finished_emitted:
            return                    # 结束事件已经发出去了，别再补一个"失败"去打脸
        message = f"运行失败：{type(e).__name__}: {e}"
        try:
            self.write_meta(status="failed", message=message, finished_at=_now())
        except Exception:  # noqa: BLE001
            pass
        try:
            self.emit({"type": "run_finished", "run_id": self.run_id, "status": "failed",
                       "kind": getattr(self.plan, "kind", "task"), "message": message,
                       "node_id": "", "duration_ms": int((time.time() - self.started) * 1000),
                       "artifacts": [], "replans": 0, "steps": 0})
        except Exception:  # noqa: BLE001
            pass


def run_agent(session: RunSession, task: str, cfg: Config,
              registry: ToolRegistry, sandbox: Sandbox,
              context: list[dict] | None = None,
              conversation=None, home_node: str = "") -> None:
    """跑一整轮任务的入口。真正的活都在 `_Run` 里 —— 这里只建对象、跑一次。

    保留这个函数名是为了不惊动调用方（server / cli / 自测都按它取）。
    """
    _Run(session, task, cfg, registry, sandbox, context, conversation, home_node).execute()