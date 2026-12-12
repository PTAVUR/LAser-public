# -*- coding: utf-8 -*-
# ruff: noqa: F401  # 方法体还是 TODO，import 先留着；填完自然会用到
"""手写主循环 · 最新架构（Orchestrator）生产级外壳。

完整参考实现：app/orchestrator.py（2166 行，规划模型 + 执行模型 + 复核）。
这个文件已经按生产复制了入口 `run_agent`、生命周期 `execute`、收尾兜底
`_finish_fallback` 和两段提示词；其余方法体留 TODO，用来手写。
填完之前不要直接接到 `app/api/runs.py`。

> 真实 import 已经在文件顶部打开；复制到 `app/orchestrator_loop.py` 后
> 不需要再手动取消注释。`execute` 用到的 `log` / `_now`、`run_agent` 用到的
> `sub_config` 都能直接解析。

手写顺序：
  1. __init__ / _init_state
  2. _plan_phase / _plan_with_checks
  3. _run_steps / run_batch / record_step
  4. _exec_self_fix / _missing_escalate / _ask_step_fail
  5. _verify_phase / _finish
  6. 最后补续跑、标题、上下文压缩、并行、事件。

辅助函数不要复制，直接从 app.executor 导入：
  _remember_turn / memory_for_prompt / _fact_line / _diagnose /
  _ensure_network / pick_parallel_batch / ThinkPump / WaitHint
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import attempts, board, evidence, log, resume
from .atomic import atomic_write_json
from .config import Config
from .context_window import info as context_info
from .executor import (DELIVERABLE_KINDS, DIAG_LABELS, INTERNAL_ERROR_CODES,
                       NEED_INPUT_CODES, TITLE_SYSTEM, ThinkPump, WaitHint,
                       _diagnose, _ensure_network, _fact_line, _now,
                       _remember_turn, memory_for_prompt, pick_parallel_batch)
from .llm import TIMEOUT, LLM, call_with_timeout
from .planner import (PlanAbort, PlanFailed, PlanProgress, PlanRedirected,
                      Planner, RunCancelled, _arg_refs, answer_insufficient,
                      env_text)
from .progress import ProgressLedger
from .registry import ToolContext, ToolRegistry
from .runtime import RunSession
from .sandbox import Sandbox
from .schemas import KIND_MAP, Plan, Step, ToolResult
from .subagent import _FIXABLE, _ask, sub_config, run_step, run_sub_task


def run_agent(session: RunSession, task: str, cfg: Config,
              registry: ToolRegistry, sandbox: Sandbox,
              context: list[dict] | None = None,
              conversation=None, home_node: str = "") -> None:
    """跑一整轮：规划（规划模型）→ 执行（执行模型）→ 复核（规划模型）→ 收尾。

    签名与 `executor.run_agent` 完全一致 —— 接口层按同一个契约取（见契约第 1 节）。

    起跑前再预检一次模型组合：设置保存时查过，但模型库可能在另一个窗口被改过，
    或者用户手改了 .env。预检失败抛 `OrchestratorConfigError`，接口层转成一条
    带错误码的用户可读消息（修错助手直接读这条）。
    """
    planner_cfg = cfg
    worker_cfg = None
    planner_enabled = bool(getattr(cfg, "orch_planner", True))
    if not cfg.mock:
        from .model_check import OrchestratorConfigError, validate_orchestrator
        from .models import ModelError, config_for_id

        # 起跑只做静态预检：设置页保存时已经做过并发探测；
        # 这里再 probe 一次会把一次网络抖动/429 当成“模型不可用”，整轮直接起不来。
        check = validate_orchestrator(
            cfg, getattr(cfg, "orch_planner_model", ""),
            getattr(cfg, "orch_worker_model", ""), probe=False,
            planner_enabled=planner_enabled)
        if check.get("errors"):
            raise OrchestratorConfigError(check["errors"])
        try:
            if planner_enabled and getattr(cfg, "orch_planner_model", ""):
                planner_cfg = config_for_id(cfg, cfg.orch_planner_model)
            if getattr(cfg, "orch_worker_model", ""):
                worker_cfg = config_for_id(cfg, cfg.orch_worker_model)
        except ModelError as e:
            raise OrchestratorConfigError([{
                "code": "MODEL_NOT_FOUND", "message": str(e),
                "hint": "在「设置 → 多机器人」重新选择规划/执行模型。",
            }]) from e

    if not planner_enabled:
        # 规划器关闭：不进入 Orchestrator 的「规划 → 执行 → 复核」循环，
        # 直接把执行模型当成唯一主 AI 跑一轮。这样用户仍然是在协作模式里，
        # 但不会多调用一次规划模型，也不会被失效的规划模型卡住。
        session.emit({
            "type": "notice", "level": "info",
            "message": "规划器已关闭：由执行模型直接完成本轮任务。",
        })
        from .executor import run_agent as run_worker_agent

        run_worker_agent(session, task, worker_cfg or sub_config(cfg),  # noqa: F821
                         registry, sandbox, context, conversation, home_node)
        return

    Orchestrator(session, task, cfg, registry, sandbox, context,
                 conversation, home_node, planner_cfg=planner_cfg,
                 worker_cfg=worker_cfg).execute()


class Orchestrator:
    """最新 Orchestrator 架构的手写外壳。

    字段分三摞（照 app/orchestrator.py:203-332 抄）：
      A. 跨阶段：session / task / cfg / planner_cfg / registry / sandbox /
         conversation / home_node / run_id / run_dir / out_dir / trace_path /
         answer_text / ctx / planner / exec_cfg / started / started_at /
         _redact0 / _emit_lock / _agent_lock / agent_seq / _finished_emitted
      B. 计划与执行：plan / steps / idx / executed / replans / status / message /
         degraded / skipped / done_ids / replied / need_input / _retry_count /
         _missing_seen / step_briefs / step_summaries / turn_facts / par_*
      C. Orchestrator 专属：verify_rounds / _verify_note / _fix_seen /
         _fix_attempts / _fix_tools / _handoffs / _fail_sig / _sub_llms /
         _plan_llms / _resume_data / _resume_done / _resume_credit

    完整实现见 app/orchestrator.py（2166 行）；本文件保留入口、常量、
    生命周期骨架和方法签名，方法体按 TODO 逐个手写。
    """

    # ── 常量（照 app/orchestrator.py:135-201 抄；数值不要随手改）──
    # 标题提示词与 executor.TITLE_SYSTEM 同步；check 会比对值。
    _TITLE_SYSTEM = (
        "把用户这句话缩成一个标题，用来认出这段对话。"
        "只输出标题：8–16 个汉字，不要引号、不要标点、不要解释。"
        "去掉「帮我」「关于」这类空话，说清做什么、对什么。"
    )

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
    _MAX_SELF_FIX = 8
    _FAIL_SIG_MAX = 3
    _FIX_SPEC_TOOLS = 10
    _HANDOFF_CHARS = 700
    _PLAN_HANDOFF_CHARS = 1600
    _VERIFY_HANDOFF_CHARS = 2200
    _QUICK_GUIDE = (
        "先给一个最小可行的计划：最多 3 步，第一步就要是能直接执行的工具调用，"
        "细节留到后面边做边补；不要再权衡方案、不要再补充背景。"
    )
    _PLAN_REDIRECT_MAX = 3

    # 复核提示词原文见 app/orchestrator.py:182；手写时整段抄过来，
    # 它决定“什么算缺口、什么不算”，改措辞会直接改变复核行为。
    VERIFY_SYSTEM = """你是 LAser 的规划模型。执行模型刚按你的计划把活干完，现在由你复核。
只输出一个 JSON 对象，不要任何解释文字：

{"ok": true}
或
{"ok": false, "why": "一句话缺口", "steps": [ ...按规划格式补的步骤... ]}

判定要点：
- 任务需要报告 / 表格产物，而产物清单里没有 → 补 render_report / export_table；
  补报告时把已完成聚合/对比步骤的 id 填进 **conclusion_from**，不要手写猜的数字；
- 用户问的是结论（谁最高、哪个最好），执行记录里却没算出来 → 补 aggregate / contrast；
- 有步骤失败且影响结论 → 补替代做法（失败原因见【失败的步骤】）；
- `profile_data` 已经返回 `duplicate_rows` / `missing_cells`；不要补 aggregate 把全部列
  当 group_by 去查重复（会把 metric 和分组列撞在一起，工具会报 BAD_ARGS）；
- **用户主动跳过的步骤不要重做** —— 那是用户的明确选择，除非整份交付物因此缺失；
- 工具 summary 里带「结论：…」「正文：…」时，那就是文档真实内容的一部分；
  不要因为看不到 docx/html 内部就假设它没写，先按 summary 判断，避免重复导出；
- 工具名必须来自【工具清单】，写错的步骤会被直接丢弃；
- 措辞、样式这类小瑕疵**不算缺口** —— 每补一轮都要花真金白银，别为了完美再跑一轮；
- 实在没得补就 ok:true。步骤格式与规划时相同（id/tool/args/title/depends_on）。"""

    def __init__(self, session: RunSession, task: str, cfg: Config, registry: ToolRegistry, sandbox: Sandbox, context: list[dict] | None=None, conversation=None, home_node: str='', planner_cfg: Config | None=None, worker_cfg: Config | None=None) -> None:
        # 初始化顺序（照 app/orchestrator.py:203-332）：
        #   1. 保存 10 个入参（planner_cfg/worker_cfg 可空）；home_node 缺省取
        #      conversation.head；
        #   2. run_id / run_dir / out_dir / trace_path；建目录、写 task.txt；
        #   3. sandbox.begin_run(...)，把本轮写目录纳入原件保护；
        #   4. 初始化 _redact0 / _emit_lock / _agent_lock / agent_seq /
        #      _finished_emitted 等并发与收尾字段；
        #   5. ToolContext（含 ask_choice / allow_write / remote / progress / spawn）
        #      + Planner（规划模型 = planner_cfg）；
        #   6. exec_cfg = worker_cfg or sub_config(cfg)（执行模型 = SUB_*）；
        #   7. 初始化 resume / 计数 / 交接账等字段；
        #   8. write_meta(status="running", ...) + emit run_started。
        # TODO: 对照 app/orchestrator.py:203
        raise NotImplementedError("TODO: __init__()")

    def emit(self, event: dict) -> None:
        # 与 executor._Run.emit 同一契约：回话捕获 + trace 落盘 + session.emit。
        # TODO: 对照 app/orchestrator.py:334
        raise NotImplementedError("TODO: emit()")

    def write_meta(self, **fields) -> None:
        # 运行一开始就写 running（移植自 executor.py:578）。
        # TODO: 对照 app/orchestrator.py:344
        raise NotImplementedError("TODO: write_meta()")

    def new_exec_llm(self) -> LLM:
        # 给执行侧（自救 / 并行批 / 子任务 / 收尾汇总）单独造一个 LLM 实例。
        # 与 executor.new_sub_llm 同职责：实例隔离（last_finish_reason）+ 用量可加总。
        # TODO: 对照 app/orchestrator.py:364
        raise NotImplementedError("TODO: new_exec_llm()")

    def _snap(self) -> board.Snap:
        # 当前现场的快照。纯读，随时可调。
        # TODO: 对照 app/orchestrator.py:382
        raise NotImplementedError("TODO: _snap()")

    @staticmethod
    def _usage_snap(llm) -> tuple[int, int, int]:
        # TODO: 对照 app/orchestrator.py:396
        raise NotImplementedError("TODO: _usage_snap()")

    def _note_handoff(self, phase: str, llm, chars: int=0, before: tuple[int, int, int] | None=None) -> None:
        # 记一次「交接」：发了多少字、模型回了多少 token。
        # 为什么记：Orchestrator 的全部卖点是"高频摩擦交给便宜模型消化"，
        # TODO: 对照 app/orchestrator.py:402
        raise NotImplementedError("TODO: _note_handoff()")

    def _handoff_report(self) -> dict:
        # 交接成本汇总：按阶段分，另给一个总数。
        # TODO: 对照 app/orchestrator.py:426
        raise NotImplementedError("TODO: _handoff_report()")

    def _spawn(self, goal: str, hint: str='') -> ToolResult:
        # `spawn_task` 的落地：一整件事交给**执行模型**独立做完。
        # 与 executor._spawn 的唯一区别：这里的子智能体天然就是执行侧 ——
        # TODO: 对照 app/orchestrator.py:440
        raise NotImplementedError("TODO: _spawn()")

    def _init_state(self) -> None:
        # 计数器清零；闲聊在这里直接把话回掉（移植自 executor.py:500）。
        # 必做：plan 拆成 steps；idx=0；executed/replans=0；status="done"；
        #      done_ids/_retry_count/_missing_seen 清空；resume_credit 只在续跑时非 0。
        # 闲聊：plan.kind == "chat" -> emit assistant_reply + replied=True。
        # TODO: 对照 app/orchestrator.py:465
        raise NotImplementedError("TODO: _init_state()")

    def execute(self) -> None:
        """规划 → 执行 → 复核 → 收尾（契约第 6 节：finally 里必须收尾）。"""
        state_ready = False
        crashed: BaseException | None = None
        try:
            self.plan = self._try_resume() or self._plan_phase()
            if self.plan is None:
                return                    # 规划阶段已经自己写过 meta、发过事件了
            self._init_state()
            state_ready = True
            self._run_steps()
            # ── Orchestrator 特有：执行模型跑完 → 规划模型复核（缺则补步重跑）──
            # 内部自带开关判断与轮次上限，status 不是 done（失败/取消/缺输入）就不进。
            if self.status == "done" and self.plan.kind == "task" and not self.need_input:
                self._verify_phase()
        except BaseException as e:  # noqa: BLE001 —— 兜底，不让异常带走收尾
            crashed = e
            log.exc(f"orchestrator/{self.run_id}", e)  # noqa: F821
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
                    log.exc(f"orchestrator/{self.run_id}/finish", e)  # noqa: F821
                    self._finish_fallback(e)
            elif crashed is not None:
                self._finish_fallback(crashed)
            try:
                # 兜底关掉原件保护：规划阶段就失败时不会走到 `_finish`，
                # 留着 guard 会让下一轮的备份目录指到一个已经结束的 run。
                self.sandbox.end_run()
            except Exception:  # noqa: BLE001
                pass
            self.session.finish()

    def _finish_fallback(self, e: BaseException) -> None:
        """收尾本身失败时的最小补救（移植自 executor.py:1948）。

        原件保护由 `execute()` 的 finally 统一关掉，这里不再重复（2026-11-23 清理）。
        """
        if self._finished_emitted:
            return
        message = f"运行失败：{type(e).__name__}: {e}"
        try:
            self.write_meta(status="failed", message=message, finished_at=_now())  # noqa: F821
        except Exception:  # noqa: BLE001
            pass
        try:
            self.emit({"type": "run_finished", "run_id": self.run_id, "status": "failed",
                       "kind": getattr(self.plan, "kind", "task"), "message": message,
                       "node_id": "", "duration_ms": int((time.time() - self.started) * 1000),  # noqa: F821
                       "artifacts": [], "replans": 0, "steps": 0})
        except Exception:  # noqa: BLE001
            pass

    def _compact_context(self) -> None:
        # 规划前压缩旧历史（移植自 executor.py:669，行为一致）。
        # TODO: 对照 app/orchestrator.py:569
        raise NotImplementedError("TODO: _compact_context()")

    def _kick_title(self) -> None:
        # 第一轮给会话起名（移植自 executor.py:874）。
        # 同步放在规划前、单独一个 LLM 实例 —— 理由见原注释：网关单并发 + 实例属性隔离。
        # TODO: 对照 app/orchestrator.py:586
        raise NotImplementedError("TODO: _kick_title()")

    def _plan_with_checks(self, think) -> Plan:
        # 跑一次规划，中途按 PLAN_CHECK_S 查方向（移植自 executor.py:691）。
        # TODO: 对照 app/orchestrator.py:623
        raise NotImplementedError("TODO: _plan_with_checks()")

    def _plan_tap(self, think, progress: PlanProgress):
        # TODO: 对照 app/orchestrator.py:662
        raise NotImplementedError("TODO: _plan_tap()")

    def _watch_plan(self, th, box, progress: PlanProgress, abort: PlanAbort):
        # 等规划结果并按点巡检（移植自 executor.py:742）。
        # TODO: 对照 app/orchestrator.py:668
        raise NotImplementedError("TODO: _watch_plan()")

    def _check_plan_progress(self, progress: PlanProgress, abort: PlanAbort, th):
        # 到点：有方向就放行，没方向就问用户（移植自 executor.py:769）。
        # TODO: 对照 app/orchestrator.py:691
        raise NotImplementedError("TODO: _check_plan_progress()")

    def _ask_plan_stall(self, waited: float, progress: PlanProgress, th) -> str:
        # 问用户"还等不等"；计划出来了立刻收弹窗（移植自 executor.py:797）。
        # TODO: 对照 app/orchestrator.py:719
        raise NotImplementedError("TODO: _ask_plan_stall()")

    def _plan_phase(self) -> Plan | None:
        # 规划阶段（移植自 executor.py:934，三条出口都在这里收干净）：
        #   1. 用户已取消 -> cancelled，返回 None；
        #   2. 规划成功 -> emit plan，返回 Plan；
        #   3. 规划失败 / 等太久用户喊停 -> 已发 assistant_reply + need_input，
        #      返回 None，由 execute() 直接结束。
        # 旁路：_compact_context() / _kick_title() / 流式思考 / wait_hint。
        # TODO: 对照 app/orchestrator.py:752
        raise NotImplementedError("TODO: _plan_phase()")

    def _save_resume(self, status: str | None=None) -> dict:
        # 每步都落一份断点（移植自 executor.py:1035）。
        # TODO: 对照 app/orchestrator.py:835
        raise NotImplementedError("TODO: _save_resume()")

    def _crashed_run(self) -> str:
        # 找上一轮没能正常收尾的运行（移植自 executor.py:1074）。
        # TODO: 对照 app/orchestrator.py:864
        raise NotImplementedError("TODO: _crashed_run()")

    def _try_resume(self) -> Plan | None:
        # 「继续」接着旧计划跑（移植自 executor.py:1108）。
        # TODO: 对照 app/orchestrator.py:892
        raise NotImplementedError("TODO: _try_resume()")

    def record_step(self, st: Step, res: ToolResult, tool: str, args: dict) -> None:
        # 一步结果登记四处（移植自 executor.py:1195）。
        # TODO: 对照 app/orchestrator.py:965
        raise NotImplementedError("TODO: record_step()")

    def run_batch(self, idxs: list[int]) -> int | None:
        # 并行跑一批（移植自 executor.py:1230；从 AI 在这里就是执行模型）。
        # TODO: 对照 app/orchestrator.py:987
        raise NotImplementedError("TODO: run_batch()")

    def _fixable_tools(self) -> set[str]:
        # 自救时允许换上的工具：排除 spawn_task / 联网 / 要确认的三类。
        # 与 `subagent.sub_tools()` 的三条硬排除同口径，但**不**收窄到那份常用清单 ——
        # TODO: 对照 app/orchestrator.py:1093
        raise NotImplementedError("TODO: _fixable_tools()")

    def _fix_candidates(self, step: Step, code: str | None, allowed: set[str] | None=None) -> set[str]:
        # 自救时**实际塞进提示词**的工具集：本步工具 + 同类工具，最多 10 个。
        # 为什么要再收一层：`_fixable_tools()` 还有 35 个左右，全量清单 6003 字
        # TODO: 对照 app/orchestrator.py:1119
        raise NotImplementedError("TODO: _fix_candidates()")

    def _exec_self_fix(self, step: Step, result: ToolResult) -> tuple[ToolResult, str, str | None, dict | None]:
        # 执行模型自救：碰壁的步骤先由执行侧改做法重试一次。
        # 这是 Antigravity "Hydrogen hits friction" 的对应物 —— 便宜的执行模型
        # TODO: 对照 app/orchestrator.py:1155
        raise NotImplementedError("TODO: _exec_self_fix()")

    def _missing_escalate(self, step, result) -> str | None:
        # 缺必填参数两段式（移植自 executor.py:1315）。
        # TODO: 对照 app/orchestrator.py:1222
        raise NotImplementedError("TODO: _missing_escalate()")

    def _ask_text(self, tool: str, fields: list) -> str:
        # TODO: 对照 app/orchestrator.py:1240
        raise NotImplementedError("TODO: _ask_text()")

    def _ask_step_fail(self, step, result) -> str:
        # 问用户重试 / 跳过 / 停（移植自 executor.py:839）。
        # TODO: 对照 app/orchestrator.py:1252
        raise NotImplementedError("TODO: _ask_step_fail()")

    def _over_budget(self) -> str:
        # 墙钟 / 金额两道闸门（0 = 不限）。返回"为什么停"，没超就返回空串。
        # 为什么要有：步数和重规划次数管不住"一步挂很久"——网关慢、模型空转、
        # TODO: 对照 app/orchestrator.py:1266
        raise NotImplementedError("TODO: _over_budget()")

    def _run_steps(self) -> None:
        # 执行阶段（契约第 5 节的 9 个分支 + Orchestrator 的执行侧自救）。
        # 每轮 while，严格按这个顺序判断：
        #   1. 步骤已 done -> idx++ 跳过；
        #   2. session.cancelled -> cancelled，break；
        #   3. executed - resume_credit >= MAX_STEPS -> aborted，break；
        #   4. _over_budget() -> aborted，break（步与步之间查，不杀正在跑的步）；
        #   5. pick_parallel_batch 命中 -> run_batch()；失败步改 retry_solo，idx=第一个失败；
        #   6. registry.is_network() -> _ensure_network()；拒绝 -> aborted，break；
        #   7. registry.call() -> executed++；
        #   8. 失败 -> _exec_self_fix()；成功则换掉 result/tool/args；
        #   9. 清掉失败尝试留下的半成品（attempts.touched/discard/purge）；
        #  10. frame 入库；step.status；step_end；record_step()（记实际用的工具/参数）；
        #  11. 再查一次取消（工具跑的过程中用户可能点了停止）；
        #  12. INTERNAL_ERROR_CODES -> failed，break；
        #  13. NEED_INPUT_CODES -> assistant_reply + need_input，break；
        #  14. _missing_escalate() -> 同上；
        #  15. _diagnose()；perm/dep 且 retry_useful=False -> failed，break；
        #  16. result.needs_replan：
        #        联网失败但已有 web_notes -> degraded，跳过继续；
        #        _fail_sig 同一「工具|错误码」>= _FAIL_SIG_MAX -> stuck，不再 replan；
        #        can_replan -> planner.replan()，保留 done 兄弟步，continue；
        #        否则 _ask_step_fail()：retry / skip / stop；
        #  17. done -> done_ids.add；idx++。
        # TODO: 对照 app/orchestrator.py:1292
        raise NotImplementedError("TODO: _run_steps()")

    def _verify_ok_to_run(self) -> bool:
        # 复核要不要跑：开关 + 状态 + **预算**。
        # `replans < max_replans` 与"还剩几步预算"都放在这里（2026-11-23）：
        # TODO: 对照 app/orchestrator.py:1573
        raise NotImplementedError("TODO: _verify_ok_to_run()")

    def _deliverables_satisfied(self) -> bool:
        # 交付物已存在，且工具 summary 明确带结论/正文时，跳过复核模型。
        # TODO: 对照 app/orchestrator.py
        raise NotImplementedError("TODO: _deliverables_satisfied()")

    def _verify_phase(self) -> None:
        # 执行跑完 → 规划模型复核；有缺口就补几步重跑（至多一轮）。
        # 这是"planner steps back in"。为什么有轮次上限：复核本身是一次规划模型的
        # 调用，补步又要再跑执行，不设上限会自己烧成无底洞。
        # 顺序：_verify_ok_to_run() -> _verify_user() -> 规划模型 JSON ->
        #       ok:true 收工；ok:false 且 steps 合法 -> 追加计划 -> 再跑 _run_steps()。
        # TODO: 对照 app/orchestrator.py:1643
        raise NotImplementedError("TODO: _verify_phase()")

    def _verify_user(self) -> str:
        # 复核提示词的用户段：现场投影 + 工具清单 + 数据环境。
        # 这里原来是 10 条摘要 × 800 字（最多 8000 字）——**失败步根本没有摘要**
        # TODO: 对照 app/orchestrator.py:1749
        raise NotImplementedError("TODO: _verify_user()")

    def _usage_report(self) -> dict:
        # 这一轮用了多少 token。规划侧 / 执行侧**分开算**（2026-11-23 修）。
        # 为什么要分：Orchestrator 的两侧可能配的是不同模型、不同单价（SUB_* 那套）。
        # TODO: 对照 app/orchestrator.py:1783
        raise NotImplementedError("TODO: _usage_report()")

    def _self_checks(self) -> dict:
        # 数字自检（sanity）+ 交付验收（accept），合并成一份。
        # 为什么合并：前端只有一块"自检"卡片，`sanity` 事件是**覆盖**渲染的 ——
        # TODO: 对照 app/orchestrator.py:1865
        raise NotImplementedError("TODO: _self_checks()")

    def _sanity_block(self, sanity: dict) -> str:
        # 自检结果压成给收尾模型看的一段（与 executor._sanity_block 同构）。
        # TODO: 对照 app/orchestrator.py:1892
        raise NotImplementedError("TODO: _sanity_block()")

    def _finish(self) -> None:
        # 收尾清单（照 app/orchestrator.py:1901；少一样前端就缺东西）：
        #   1. 终态：status / message / kind / duration / steps / replans / usage；
        #   2. plan.json + meta.json（atomic_write_json）；
        #   3. assistant_reply 已由 emit() 捕获；这里补最终回复兜底；
        #   4. _remember_turn(...) 写会话节点；
        #   5. artifacts 去重 + 真实路径 + 大小 + kind；
        #   6. sanity / 脱敏 / 自检 / 交接账（全部 try/except）；
        #   7. emit run_finished（**只发一次**）+ session.finish()；
        #   8. sandbox.end_run()。
        # TODO: 对照 app/orchestrator.py:1901
        raise NotImplementedError("TODO: _finish()")
