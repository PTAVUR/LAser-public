# -*- coding: utf-8 -*-
"""Orchestrator 主循环（**参考实现**，生产用 `app.orchestrator_loop.py`）。

注意：下面的“executor_loop.py 是空壳”是 2026-11-22 的旧说明；现在
`executor_loop.py` 已是 classic 生产实现，`orchestrator_loop.py` 是多机器人
生产实现。改主循环请改 `*_loop.py`，本文件只保留作对照。

从哪来：`app/executor_loop.py` 是项目给"人工重写主循环"预留的空壳，
**那个文件保持原样**（留给手写循环用）；本文件是复制出来之后的填空实现。
契约见 `docs/主循环契约.md`：入口签名、事件表、9 个分支、收尾清单全部照办，
所以它与原程序共用同一个前端，切换由 `AGENT_ARCH=orchestrator` 控制
（接线在 `app/api/runs.py::_run_thread`，老路径一行没动）。

## 与 Antigravity Orchestrator 的对照（这就是同一个分工）

| Antigravity | 本文件 |
|---|---|
| Carbon/Argon（重推理）规划：先只读探索、给具体计划、定好重规划触发器 | 规划模型 = **当前主模型**：环境探测（Planner 自带）→ make_plan；触发器就是执行侧的错误码分流表（见 `_run_steps`） |
| Hydrogen（轻快）执行：写代码、跑测试 | 执行模型 = **「多智能体」里那套 SUB_* 凭据**（留空逐项继承主模型）：步骤碰壁先自救一次（`_exec_self_fix`）、并行批、spawn_task 子任务、收尾汇总（`summarize_run(llm=执行模型)`） |
| 执行遇摩擦 → 交回规划模型检查现场、修计划、再继续 | 自救失败 → `planner.replan`（ThinkPump 相位 replan）→ 计划修好接着跑 —— 双向动态换手，单轮内自动交接 |
| planner steps back in：跑完复核，测试挂了就回来修 | `_verify_phase`：执行模型跑完后，规划模型复核一遍结果，发现缺报告 / 缺结论就补几步再跑（至多一轮，避免复核自己烧成无底洞） |
| 快路径不浪费重模型 | 串行步骤照旧是**确定性工具调用**，一次模型都不调；执行模型的调用只发生在"碰壁、并行、子任务、汇总"这四个地方 |

## 与原多智能体（2026-10-31）的区别 —— 这是"替换"而不是"叠加"

原来的从 AI 只在"并行批 / spawn"时出场，串行路径上根本见不到它，纠错也只为自己那一步。
本架构把执行侧**所有**的模型调用统一收到执行模型一个通道上，规划侧与执行侧在每一轮里
成对出现、随时换手 —— 用户看到的是同一个界面、同一份事件流（事件契约没加新类型）。

## 复用纪律（照契约第 9 节执行）

辅助函数一律从 `app.executor` / `app.planner` / `app.subagent` **import，不复制**：
`_remember_turn` / `_fact_line` / `_diagnose` / `_ensure_network` / `pick_parallel_batch` /
`ThinkPump` / `WaitHint` / `memory_for_prompt` 等等。只有 `_Run` 的**方法**（它们挂在
实例状态上）按契约"参考实现的位置"逐段移植，移植处都标了原位置。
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
                       _remember_turn, memory_for_prompt,
                       pick_parallel_batch)
from .llm import TIMEOUT, LLM, call_with_timeout
from .planner import (PlanAbort, PlanFailed, PlanProgress, PlanRedirected,
                      Planner, RunCancelled, _arg_refs, answer_insufficient,
                      env_text, PPT_FIELD_HINT, _looks_like_ppt,
                      _ppt_depth_hint)
from .progress import ProgressLedger
from .registry import ToolContext, ToolRegistry
from .runtime import RunSession
from .sandbox import Sandbox
from .schemas import KIND_MAP, Plan, Step, ToolResult
from .subagent import _FIXABLE, _ask, sub_config, run_step, run_sub_task


# ──────────────────────────────────────────────────────────── 入口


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

        run_worker_agent(session, task, worker_cfg or sub_config(cfg),
                         registry, sandbox, context, conversation, home_node)
        return

    Orchestrator(session, task, cfg, registry, sandbox, context,
                 conversation, home_node, planner_cfg=planner_cfg,
                 worker_cfg=worker_cfg).execute()


class Orchestrator:
    """一次运行的完整生命周期。状态分三摞（跨阶段 / 阶段内 / 并行统计），别混。

    与 `_Run` 的字段差异：
      · `self.planner_cfg` / `self.exec_cfg` —— 设置里选的规划 / 执行模型；
        没选时分别沿用主模型 / SUB_*（再留空继承主模型）；
      · `self.verify_rounds` / `self._verify_note` —— 复核补步已用几轮、复核结论；
      · `self._fix_seen` —— 串行路径上已经自救过的步骤（同一步一轮内只救一次）；
      · `self._fix_attempts` —— 自救一共试了几次（**不占 MAX_STEPS**，见 `_exec_self_fix`）。
    """

    # 标题提示词与 `executor._Run` 共用一份（2026-11-23 从 executor 提到模块级，
    # 免得改文案时两处对不上）。
    _TITLE_SYSTEM = TITLE_SYSTEM

    # 看门狗与失败询问的选项 —— 与 executor._Run 同一套约定：
    # value 回传后端、label 给前端，两边不共享措辞。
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
    # 一次运行里最多允许几次"自救"。同一步已经只救一次（`_fix_seen`），
    # 这里再兜一层总量：自救不占 MAX_STEPS 之后，得有一个自己的闸门，
    # 免得某个反复失败的流程把执行模型调用刷爆。
    _MAX_SELF_FIX = 8
    # 同一个「工具 + 错误码」出现几次之后就不再重规划（2026-11-23）。
    # 为什么需要：`_retry_count` 按步骤 id 计，**跨重规划会重置**（新步骤新 id），
    # 于是"换个说法、同一个错"这条路径只能靠 MAX_REPLANS 兜，而它兜的是次数、
    # 不是"是不是同一个错"。3 次 = 首次 + 换一次 + 再确认一次。
    _FAIL_SIG_MAX = 3
    # 自救提示词里最多列几个工具。全量清单 6003 字（约 3~4k token），
    # 而失败九成是"列名/参数不对"，能修的通常就是本步工具或同类工具 ——
    # 给 10 个足够，一次自救能省下 2/3 的 prompt。
    _FIX_SPEC_TOOLS = 10
    # 执行侧单次交接的提示词字数上限（含前置结论/列名/用户任务）。
    _HANDOFF_CHARS = 700
    # 规划侧投影（复核 / 重规划）的字数上限。旧版是 10 条 × 800 = 8000 字。
    _PLAN_HANDOFF_CHARS = 1600
    # 复核要判断"结论对不对"，多给一点（失败原因 + 产物 + 表结构都在里面）。
    _VERIFY_HANDOFF_CHARS = 2200
    _QUICK_GUIDE = (
        "先给一个最小可行的计划：最多 3 步，第一步就要是能直接执行的工具调用，"
        "细节留到后面边做边补；不要再权衡方案、不要再补充背景。"
    )
    _PLAN_REDIRECT_MAX = 3

    # 复核阶段的提示词。这是 Antigravity 里 "planner steps back in" 的那一步：
    # 执行模型干完了，规划模型回来对一眼"任务兑现了没有"，缺什么补什么。
    #
    # 【2026-11-23 修】原来这里只有判定规则、不给工具清单，模型补步只能猜工具名，
    # 而 `_prepare_replan_steps` 对未知工具是**静默丢弃**的 —— 结果是每次都花钱、
    # 大概率一步也补不出来。现在工具清单由 `_verify_user` 提供，提示词里明确要求
    # 只能从清单里选；同时把"用户主动跳过的步骤不要重做"写进规则（那是用户的决定）。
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

    def __init__(self, session: RunSession, task: str,
                 cfg: Config, registry: ToolRegistry,
                 sandbox: Sandbox,
                 context: list[dict] | None = None,
                 conversation=None, home_node: str = "",
                 planner_cfg: Config | None = None,
                 worker_cfg: Config | None = None) -> None:
        self.session = session
        self.task = task
        # `cfg` 仍是全局运行边界（目录/步数/超时/并行开关）；
        # 模型凭据单独用 planner_cfg / worker_cfg，避免换模型把边界也换掉。
        self.cfg = cfg
        self.planner_cfg = planner_cfg or cfg
        self.exec_cfg = worker_cfg or sub_config(cfg)
        self.registry = registry
        self.sandbox = sandbox
        self.context = context
        self.conversation = conversation
        self.home_node = home_node or (
            getattr(conversation, "head", "") if conversation is not None else "")

        self.run_id = self.session.run_id
        self.run_dir = self.cfg.runs_dir / self.run_id
        self.out_dir = self.cfg.write_dir / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # task 已在 meta.json 里；不再单独写 task.txt。
        # 读区与写区重叠时打开"原件保护"：运行前就存在的文件，改写前先备份到
        # runs/<run_id>/backup/（放在运行记录里，不污染产物目录）。
        # 不重叠时这是一次空操作（guard 为 None）。
        self.sandbox.begin_run(self.run_dir / "backup", time.time_ns(),
                               getattr(self.cfg, "source_write", "backup"))
        self.trace_path = self.run_dir / "trace.jsonl"
        self.answer_text = ""
        self.plan: Plan | None = None
        self._finished_emitted = False
        try:
            from . import redact as _redact

            self._redact0 = _redact.hits()
        except Exception:  # noqa: BLE001
            self._redact0 = 0

        self._emit_lock = threading.Lock()
        # `agent_seq` 会被主线程（并行批预分配）和执行侧（spawn_task）同时修改。
        self._agent_lock = threading.Lock()

        self.started = time.time()
        self.started_at = _now()
        self.write_meta()

        self.ctx = ToolContext(
            sandbox=self.sandbox,
            artifacts_dir=self.out_dir,
            run_id=self.run_id,
            conv_id=getattr(self.conversation, "id", "") if self.conversation else "",
            task=self.task,
            emit=self.emit,
            confirm=self.session.ask,
            ask_choice=self.session.ask_choice,
            cfg=self.cfg,
            cancelled=self.session.cancelled.is_set,
            allow_write=getattr(self.session, "remote_write_allowed", True),
            remote=getattr(self.session, "remote_run", False),
            progress=ProgressLedger(),
        )
        self.ctx.spawn = self._spawn

        # 规划模型：设置里选的规划模型；没选才沿用当前主模型。
        self.planner = Planner(self.planner_cfg, self.registry, self.ctx)
        self.ctx.llm = getattr(self.planner, "llm", None)

        # 执行模型：设置里选的执行模型；没选才沿用 SUB_* 那套凭据。
        # **每次调用都新建 LLM 实例**：`last_finish_reason` / `usage` 是实例属性，
        # 并行时共用会互相覆盖（见 executor.py 的实测注释）。底层 HTTP 客户端仍复用。

        # 断点续跑（契约第 5 节）
        self._resume_data: dict | None = None
        self._resume_start = 0
        self._resume_done: list[str] = []
        self._resume_credit = 0

        self.done_ids: set[str] = set()
        self.agent_seq = 0
        # 旁路实例分两摞：执行侧（自救/并行/子任务/收尾汇总）与规划侧（起标题）。
        # 收尾算用量时分开算 —— 两边可能配的是不同模型、不同单价（2026-11-23）。
        self._sub_llms: list[LLM] = []
        self._plan_llms: list[LLM] = []

        # ── Orchestrator 专属状态 ──
        self.verify_rounds = 0              # 复核补步已用几轮（上限 1）
        self._verify_note = ""              # 复核给出的缺口/补步结论，收尾时告诉用户
        self._fix_seen: set[str] = set()    # 串行路径已自救过的步骤 id
        self._fix_attempts = 0              # 自救尝试次数（只做统计与总量闸门，不占步数）
        self._fix_tools: set[str] | None = None   # 自救候选工具（首次用时算一次）
        # 每一次"交接"发了多少字、模型回了多少 token —— 双模型架构的成本证据。
        self._handoffs: list[dict] = []
        # 「工具|错误码」出现次数：跨重规划累计，用来识别"换汤不换药"的反复失败。
        self._fail_sig: dict[str, int] = {}

        # run_started：前端只显示 ev.model，这里把配对写成一行；
        # sub_model 字段照旧单独给（老契约字段，前端 6323 行只用 model）。
        exec_model = self.exec_cfg.model
        label = ("内置规则规划器" if self.cfg.mock
                 else f"{self.planner_cfg.model} ▸ {exec_model}")
        self.emit({
            "type": "run_started",
            "task": self.task,
            "mock": self.cfg.mock,
            "model": label,
            "tools": self.registry.names(),
            "parallel": bool(getattr(self.cfg, "parallel", False)),
            "sub_model": exec_model,
            # 新字段：老前端不认识会被忽略，只是给以后留个可识别的记号。
            "arch": "orchestrator",
        })

        # 读区/写区重叠（只有手改 .env 才会出现）：先说清这一轮怎么对待原件，
        # 否则用户遇到"不许改"或"多出一份备份"时不知道该看哪。
        if self.sandbox.overlap:
            mode = str(getattr(self.cfg, "source_write", "backup") or "backup").lower()
            if mode == "deny":
                self.emit({"type": "notice", "level": "warn",
                           "message": "读区与写区重叠：原有文件这轮**不允许改写**"
                                      "（只能新建；要允许改写把 SOURCE_WRITE 设成 backup）"})
            elif mode != "allow":
                self.emit({"type": "notice", "level": "info",
                           "message": "读区与写区重叠：原有文件改写前会先备份到运行记录，"
                                      "收尾会列出改动了哪几个。"})

    # ──────────────────────────────────────────────────── 事件与落盘

    def emit(self, event: dict) -> None:
        """与 executor._Run.emit 同一契约：回话捕获 + trace 落盘 + session.emit。"""
        if event.get("type") == "assistant_reply":
            # 回复有三个出口（复核 / 执行汇总 / 成品播报），统一在这里抓一次。
            self.answer_text = str(event.get("text") or "")
        event["ts_iso"] = _now()
        if (event.get("type") == "thinking_delta"
                and not getattr(self.cfg, "run_debug", False)):
            self.session.emit(event)
            return
        with self._emit_lock, self.trace_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        self.session.emit(event)

    def _save_plan(self, plan) -> None:
        if getattr(self.cfg, "run_debug", False):
            atomic_write_json(self.run_dir / "plan.json", plan.public(), indent=2)

    def write_meta(self, **fields) -> None:
        """运行一开始就写 running（移植自 executor.py:578）。"""
        payload = {
            "task": self.task,
            "status": "running",
            "kind": "unknown",
            "message": "",
            "duration_ms": 0,
            "replans": 0,
            "steps": 0,
            "artifacts": [],
            "started_at": self.started_at,
            "conversation_id": getattr(self.conversation, "id", "") if self.conversation else "",
        }
        payload.update(fields)
        try:
            atomic_write_json(self.run_dir / "meta.json", payload, indent=1)
        except OSError:
            pass

    def new_exec_llm(self) -> LLM:
        """给执行侧（自救 / 并行批 / 子任务 / 收尾汇总）单独造一个 LLM 实例。

        与 executor.new_sub_llm 同职责：实例隔离（last_finish_reason）+ 用量可加总。
        """
        llm = LLM(self.exec_cfg)
        with self._agent_lock:
            self._sub_llms.append(llm)
        return llm

    # ── 两个模型之间的「黑板」（共享上下文 + 交接成本）──────────────────
    #
    # 现状：两侧不共享对话，只共享现场。现场以前靠"前 6 条摘要各 300 字"手搓，
    # 既带无关信息（第 3 步塞给第 7 步），又漏掉关键信息（失败步没有摘要、
    # 表有哪些列从来没有）。`app/board.py` 把现场做成两套**不对称投影**：
    # 规划侧看全局（有预算上限），执行侧只看本步依赖（约 700 字）。
    # 这里负责调用与记账。

    def _snap(self) -> board.Snap:
        """当前现场的快照。纯读，随时可调。"""
        return board.snapshot(
            steps=getattr(self, "steps", None) or [],
            results=self.ctx.step_results,
            artifacts=self.session.artifacts,
            task=self.task,
            goal=getattr(self.plan, "goal", "") or "",
            skipped=getattr(self, "skipped", None) or [],
            facts=getattr(self, "turn_facts", None) or [],
            assumptions=getattr(getattr(self, "plan", None), "assumptions", None) or [],
        )

    @staticmethod
    def _usage_snap(llm) -> tuple[int, int, int]:
        raw = getattr(llm, "usage", None) or {}
        return (int(raw.get("prompt", 0) or 0),
                int(raw.get("completion", 0) or 0),
                int(raw.get("calls", 0) or 0))

    def _note_handoff(self, phase: str, llm, chars: int = 0,
                      before: tuple[int, int, int] | None = None) -> None:
        """记一次「交接」：发了多少字、模型回了多少 token。

        为什么记：Orchestrator 的全部卖点是"高频摩擦交给便宜模型消化"，
        但这个说法必须能用数字回答"每轮给执行侧发了多少 prompt、占总量多少"。
        没有这层记账，成本对比只能靠估。失败一律吞掉 —— 统计不该影响任务。
        """
        try:
            prompt, comp, calls = self._usage_snap(llm)
            if before is not None:
                prompt -= before[0]
                comp -= before[1]
                calls -= before[2]
            if calls <= 0:
                return
            rec = {"phase": phase, "calls": calls,
                   "prompt": max(0, prompt), "completion": max(0, comp),
                   "chars": int(chars or 0)}
            with self._agent_lock:
                self._handoffs.append(rec)
        except Exception:  # noqa: BLE001
            pass

    def _handoff_report(self) -> dict:
        """交接成本汇总：按阶段分，另给一个总数。"""
        keys = ("calls", "prompt", "completion", "chars")
        by: dict[str, dict] = {}
        for r in getattr(self, "_handoffs", []):
            d = by.setdefault(str(r.get("phase") or "?"), dict.fromkeys(keys, 0))
            for k in keys:
                d[k] += int(r.get(k, 0) or 0)
        total = dict.fromkeys(keys, 0)
        for d in by.values():
            for k in keys:
                total[k] += d[k]
        return {"total": total, "by_phase": by}

    def _spawn(self, goal: str, hint: str = "") -> ToolResult:
        """`spawn_task` 的落地：一整件事交给**执行模型**独立做完。

        与 executor._spawn 的唯一区别：这里的子智能体天然就是执行侧 ——
        Orchestrator 架构下不存在"另一个从 AI"，只有规划 / 执行这一对。
        闸门与老架构同口径（parallel OR delegate）：PARALLEL=1 但没开
        delegate 时，重规划仍可能产出 spawn 步骤（工具清单只在规划时
        按 delegate 过滤，重规划校验认的是全量注册表），老架构能跑、
        这里就不能更严，否则同一个计划两边行为不一样。
        """
        if not (getattr(self.cfg, "parallel", False)
                or getattr(self.cfg, "parallel_delegate", False)):
            return ToolResult(ok=False, error_code="NO_SPAWN",
                              error="并行开关都关着，没有执行模型可派")
        with self._agent_lock:
            self.agent_seq += 1
            agent_no = self.agent_seq
        llm = self.new_exec_llm()
        out = run_sub_task(goal, hint, self.ctx, self.registry,
                           llm, self.cfg, agent=f"task-{agent_no}")
        self._note_handoff("spawn", llm, chars=len(goal) + len(hint))
        return out

    # ──────────────────────────────────────────────────── 生命周期

    def _init_state(self) -> None:
        """计数器清零；闲聊在这里直接把话回掉（移植自 executor.py:500）。"""
        if self.plan is None:
            return

        self.steps: list[Step] = [] if self.plan.kind == "chat" else self.plan.steps
        self.idx = 0
        self.executed = 0
        self.replans = 0
        self.status = "done"
        self.message = ""
        self.degraded: list[str] = []
        self.skipped: list[str] = []
        self._retry_count: dict[str, int] = {}
        self.step_summaries: list[str] = []
        self.step_briefs: list[str] = []
        self.need_input = False
        self._missing_seen: dict[str, int] = {}
        self.replied = False
        self.turn_facts: list[str] = []
        self.par_wall_ms = 0
        self.par_batches = 0
        self.par_steps = 0

        if self._resume_data:
            self.idx = self._resume_start
            self.done_ids |= set(self._resume_done)
            self.executed = len(self._resume_done)
            self._resume_credit = len(self._resume_done)
            self.step_briefs = [str(x) for x in (self._resume_data.get("briefs") or [])]
            self.step_summaries = [str(x) for x in (self._resume_data.get("summaries") or [])]
            self.turn_facts = [str(x) for x in (self._resume_data.get("facts") or [])]

        if self.plan.kind == "chat":
            self.message = "对话结束"
            self.emit({"type": "assistant_reply",
                       "text": self.plan.reply or "我在，你说。"})
            self.replied = True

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
            log.exc(f"orchestrator/{self.run_id}", e)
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
                    log.exc(f"orchestrator/{self.run_id}/finish", e)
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

    # ──────────────────────────────────────────────────── 规划阶段（规划模型）

    def _compact_context(self) -> None:
        """规划前压缩旧历史（移植自 executor.py:669，行为一致）。"""
        conv = self.conversation
        if conv is None or self.cfg.mock:
            return
        try:
            from .compaction import run as compact_run

            got = compact_run(conv, self.planner_cfg, emit=self.emit,
                              cancel=self.session.cancelled)
            if got:
                log.info("orchestrator/compact",
                         f"压缩到第 {got['cut']} 轮（{got['kind']}）："
                         f"{got['before']:.0f}% → {got['after']:.0f}%")
        except Exception as e:  # noqa: BLE001
            log.warn("orchestrator/compact", f"压缩没做成（不影响这一轮）：{type(e).__name__}: {e}")

    def _kick_title(self) -> None:
        """第一轮给会话起名（移植自 executor.py:874）。

        同步放在规划前、单独一个 LLM 实例 —— 理由见原注释：网关单并发 + 实例属性隔离。
        """
        conv = self.conversation
        if conv is None or self.cfg.mock:
            return
        if conv.custom_title or conv.auto_title:
            return
        try:
            if len([t for t in conv.active() if (t.task or "").strip()]) > 1:
                return
        except Exception:  # noqa: BLE001
            return
        task = (self.task or "").strip()
        if len(task) < 4:
            return
        try:
            llm = LLM(self.planner_cfg)
            with self._agent_lock:
                self._plan_llms.append(llm)      # 标题用的是规划模型，记在规划侧
            raw = llm.chat_with_messages(
                [{"role": "system", "content": self._TITLE_SYSTEM},
                 {"role": "user", "content": task[:600]}],
                max_tokens=600, timeout=8, thinking=False,
            )
            title = " ".join(str(raw or "").split()).split("。")[0]
            if title and conv.set_auto_title(title):
                log.info("orchestrator/title", f"标题定为：{conv.auto_title}")
                self.emit({"type": "title", "conversation_id": conv.id,
                           "title": conv.title})
            else:
                log.warn("orchestrator/title", f"标题没写进去（原文 {str(raw or '')[:40]!r}）")
        except Exception as e:  # noqa: BLE001
            log.warn("orchestrator/title", f"起标题失败：{type(e).__name__}: {e}")

    def _plan_with_checks(self, think) -> Plan:
        """跑一次规划，中途按 PLAN_CHECK_S 查方向（移植自 executor.py:691）。"""
        guide = ""
        for attempt in range(self._PLAN_REDIRECT_MAX):
            progress = PlanProgress()
            abort = PlanAbort()
            box: dict[str, object] = {}

            def work(box=box, progress=progress, abort=abort, guide=guide) -> None:
                try:
                    box["plan"] = self.planner.make_plan(
                        self.task,
                        on_delta=self._plan_tap(think, progress),
                        context=self.context,
                        memory=memory_for_prompt(self.conversation, self.planner_cfg),
                        guide=guide, abort=abort,
                    )
                except BaseException as e:  # noqa: BLE001
                    box["err"] = e

            th = threading.Thread(target=work, daemon=True, name="orch-plan-call")
            th.start()
            verdict, payload = self._watch_plan(th, box, progress, abort)
            if verdict == "ok":
                return box["plan"]                      # type: ignore[return-value]
            if verdict == "fail":
                raise payload                           # type: ignore[misc]
            guide = str(payload)
            th.join(5.0)
            if th.is_alive():
                log.warn("orchestrator/plan-redirect",
                         "上一轮规划线程 5 秒内没退出，仍按新说明重排")
            if attempt + 1 < self._PLAN_REDIRECT_MAX:
                self.emit({"type": "notice", "level": "info",
                           "message": "好，按你说的重新排一遍步骤。"})
        raise PlanFailed(
            "按你的说明重排了几次，还是没定下来。"
            "先把范围缩小一点（比如只做第一章），再试一次。")

    def _plan_tap(self, think, progress: PlanProgress):
        def tap(kind: str, text: str) -> None:
            progress.feed(kind, text)
            think(kind, text)
        return tap

    def _watch_plan(self, th, box, progress: PlanProgress, abort: PlanAbort):
        """等规划结果并按点巡检（移植自 executor.py:742）。"""
        check_s = float(getattr(self.cfg, "plan_check_s", 240.0) or 0)
        next_check = time.time() + check_s if check_s > 0 else 0.0
        while th.is_alive():
            if self.session.cancelled.is_set():
                abort.set("")
                return "fail", RunCancelled("已按你的要求停止本次运行")
            if next_check and time.time() >= next_check:
                next_check = time.time() + check_s
                got = self._check_plan_progress(progress, abort, th)
                if got is not None:
                    return got
            time.sleep(0.2)
        err = box.get("err")
        if isinstance(err, PlanRedirected):
            return "redirect", err.guide
        if err is not None:
            return "fail", err
        if "plan" not in box:
            return "fail", PlanFailed("规划调用结束了，但没有拿到计划")
        return "ok", box["plan"]

    def _check_plan_progress(self, progress: PlanProgress, abort: PlanAbort, th):
        """到点：有方向就放行，没方向就问用户（移植自 executor.py:769）。"""
        waited = time.time() - self._plan_t0
        direction = progress.direction()
        if direction:
            what = {"steps": "已经在拆步骤", "goal": "已经定了目标",
                    "kind": "已经判断出这是聊天还是干活",
                    "reason": "思考里已经在排步骤", "tools": "思考里已经在点工具"}.get(
                direction, "方向已经清楚")
            self.emit({"type": "notice", "level": "info",
                       "message": f"它{what}（已等 {waited:.0f} 秒），继续等它写完就行。"})
            return None

        choice = self._ask_plan_stall(waited, progress, th)
        if choice in ("stop", "deny"):
            self.session.cancel()
            return "fail", RunCancelled("已按你的要求停止本次运行")
        if choice.startswith("custom:"):
            text = choice.split(":", 1)[1].strip()
            if text:
                abort.set(text)
                return "redirect", text
            return None
        if choice == "quick":
            abort.set(self._QUICK_GUIDE)
            return "redirect", self._QUICK_GUIDE
        return None

    def _ask_plan_stall(self, waited: float, progress: PlanProgress, th) -> str:
        """问用户"还等不等"；计划出来了立刻收弹窗（移植自 executor.py:797）。"""
        request = {
            "kind": "plan_stall", "tool": "", "target": "",
            "title": "还在拆解步骤",
            "waited": int(waited), "chars": progress.content_len(),
            "snippet": progress.snippet(140),
            "allow_custom": True,
            "placeholder": "也可以直接写你的想法，比如「先只做第一章」",
        }
        box: dict[str, object] = {}
        started = threading.Event()

        def ask() -> None:
            started.set()
            try:
                box["v"] = self.session.ask_choice(request, list(self._PLAN_CHOICES))
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        at = threading.Thread(target=ask, daemon=True, name="orch-plan-ask")
        at.start()
        started.wait(2.0)
        while at.is_alive():
            if not th.is_alive():
                self.session.answer("wait")
                return "wait"
            if self.session.cancelled.is_set():
                self.session.answer("deny")
                return "stop"
            time.sleep(0.2)
        return str(box.get("v") or "wait")

    def _plan_phase(self) -> Plan | None:
        """规划阶段（移植自 executor.py:934，三条出口都在这里收干净）。"""
        self._kick_title()
        think = ThinkPump(self.emit, "plan", "规划模型正在理解任务、检查数据并拆解步骤")
        hint = WaitHint(self.emit, self.cfg.wait_hint_s if self.cfg.wait_hint else 0,
                        music=self.cfg.wait_hint_music)
        hint.start()
        self._compact_context()
        slow_after = float(getattr(self.cfg, "plan_hint_s", 60.0) or 0)

        t_plan_start = time.time()
        self._plan_t0 = t_plan_start

        def _still_thinking() -> None:
            waited = time.time() - t_plan_start
            check_s = float(getattr(self.cfg, "plan_check_s", 240.0) or 0)
            tail = ("再等一会儿我会把进度摆给你看，要不要接着等由你定。"
                    if check_s > 0 else "可以继续等，也可以点「停止」——现在能立刻停下来。")
            self.emit({"type": "notice", "level": "info",
                       "message": f"还在拆解步骤（已经等了 {waited:.0f} 秒）。{tail}"})

        slow = threading.Timer(slow_after, _still_thinking) if slow_after > 0 else None
        if slow is not None:
            slow.daemon = True
            slow.start()
        try:
            self.plan = self._plan_with_checks(think)
            think.close(True)
            self.emit({"type": "plan", "plan": self.plan.public(),
                       "source": self.planner.last_source})
        except RunCancelled:
            think.close(False)
            msg = "已按你的要求停止本次运行"
            self.emit({"type": "assistant_reply", "text": msg})
            self.write_meta(status="cancelled", kind="task", message=msg,
                            duration_ms=int((time.time() - self.started) * 1000),
                            finished_at=_now())
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                     "cancelled", msg, [], [], parent=self.home_node)
            self.emit({"type": "run_finished", "status": "cancelled", "message": msg,
                       "node_id": node_id,
                       "duration_ms": int((time.time() - self.started) * 1000),
                       "artifacts": [], "replans": 0, "steps": 0})
            return None
        except PlanFailed as e:
            think.close(False)
            msg = f"这一轮没能开始，没有产出任何结果。\n{e}"
            self.write_meta(status="error", kind="task", message=msg,
                            duration_ms=int((time.time() - self.started) * 1000),
                            finished_at=_now())
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                     "error", msg, [], [], parent=self.home_node)
            self.emit({"type": "assistant_reply", "text": msg})
            self.emit({"type": "run_finished", "status": "error", "message": msg,
                       "node_id": node_id,
                       "duration_ms": int((time.time() - self.started) * 1000),
                       "artifacts": []})
            return None
        except Exception as e:  # noqa: BLE001
            think.close(False)
            msg = f"规划失败：{type(e).__name__}: {e}"
            self.write_meta(status="error", kind="task", message=msg,
                            duration_ms=int((time.time() - self.started) * 1000),
                            finished_at=_now())
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                     "error", msg, [], [], parent=self.home_node)
            self.emit({"type": "assistant_reply", "text": msg})
            self.emit({"type": "run_finished", "status": "error", "message": msg,
                       "node_id": node_id,
                       "duration_ms": int((time.time() - self.started) * 1000),
                       "artifacts": []})
            return None
        finally:
            hint.cancel()
            if slow is not None:
                slow.cancel()

        self.write_meta(kind=self.plan.kind)
        self._save_plan(self.plan)
        return self.plan

    # ──────────────────────────────────────────────────── 断点续跑（契约第 5 节）

    def _save_resume(self, status: str | None = None) -> dict:
        """每步都落一份断点（移植自 executor.py:1035）。"""
        if self.plan is None or self.plan.kind != "task" or not self.steps:
            return {}
        done = [st.id for st in self.steps if st.status == "done"]
        needed: set[str] = set()
        for st in self.steps:
            if st.status != "done":
                needed |= set(st.depends_on) | _arg_refs(st.args)
        frame_ids = [sid for sid in done if sid in needed]
        payload = {
            "run_id": self.run_id,
            "task": self.task,
            "status": status or getattr(self, "status", "") or "running",
            "message": getattr(self, "message", "") or "",
            "plan": self.plan.public(),
            "done": done,
            "total": len(self.steps),
            "briefs": self.step_briefs[-8:],
            "summaries": self.step_summaries[-8:],
            "facts": self.turn_facts[-6:],
            "results": resume.pack_results(
                {sid: r.trace_dict() for sid, r in self.ctx.step_results.items()}, done),
            "frames": resume.pack_frames(self.ctx.step_results, frame_ids),
            "artifacts": [a.get("path", "") for a in self.session.artifacts][-12:],
        }
        resume.save(self.run_dir, payload)
        return payload

    def _crashed_run(self) -> str:
        """找上一轮没能正常收尾的运行（移植自 executor.py:1074）。"""
        conv = self.conversation
        if conv is None:
            return ""
        try:
            metas = sorted(self.cfg.runs_dir.glob("*/meta.json"),
                           key=lambda p: p.stat().st_mtime, reverse=True)[:30]
        except OSError:
            return ""
        for meta_path in metas:
            run_dir = meta_path.parent
            if run_dir.name == self.run_id:
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if str(meta.get("conversation_id") or "") != conv.id:
                continue
            if str(meta.get("status") or "") != "running":
                continue
            snap = resume.load(run_dir)
            if not snap or not snap.get("done"):
                continue
            return run_dir.name
        return ""

    def _try_resume(self) -> Plan | None:
        """「继续」接着旧计划跑（移植自 executor.py:1108）。"""
        conv = self.conversation
        if conv is None:
            return None
        if not resume.is_continue(self.task):
            return None
        turn = conv.head_turn()
        info = dict(getattr(turn, "resume", {}) or {}) if turn else {}
        run_id = str(info.get("run_id") or "")
        if not run_id:
            run_id = self._crashed_run()
        if not run_id:
            return None

        data = resume.load(self.cfg.runs_dir / run_id)
        if not data or str(data.get("status") or "") == "done":
            return None
        try:
            plan = Plan.model_validate(data.get("plan") or {})
        except Exception:  # noqa: BLE001
            return None
        if plan.kind != "task" or not plan.steps:
            return None

        done = [sid for sid in (data.get("done") or [])
                if any(st.id == sid for st in plan.steps)]
        if not done:
            return None

        for st in plan.steps:
            st.status = "done" if st.id in done else "pending"
        for sid, raw in (data.get("results") or {}).items():
            try:
                self.ctx.step_results[sid] = ToolResult(**raw)
            except Exception:  # noqa: BLE001
                continue
            arts = list(raw.get("artifacts") or []) if isinstance(raw, dict) else []
            if arts:
                self.ctx.step_artifacts[sid] = arts
                for a in arts:
                    entry = {"path": a, "step": sid}
                    if entry not in self.session.artifacts:
                        self.session.artifacts.append(entry)
        for sid, raw in (data.get("frames") or {}).items():
            frame = resume.unpack_frame(raw)
            if frame is not None:
                self.ctx.data_store[str(sid)] = frame

        pending = [i for i, st in enumerate(plan.steps) if st.id not in done]
        self._resume_data = data
        self._resume_start = pending[0] if pending else len(plan.steps)
        self._resume_done = list(done)

        nxt = plan.steps[self._resume_start] if self._resume_start < len(plan.steps) else None
        self.emit({"type": "notice", "level": "info",
                   "message": f"接着上一轮继续：已完成 {len(done)}/{len(plan.steps)} 步"
                              + (f"，从「{nxt.title}」往下做。" if nxt else "。")})
        self.emit({"type": "plan", "plan": plan.public(), "source": "resume"})
        results = data.get("results") or {}
        for st in plan.steps:
            if st.status != "done":
                continue
            res = results.get(st.id) or {}
            self.emit({"type": "step_end", "step_id": st.id, "status": "done",
                       "duration_ms": None, "summary": str(res.get("summary") or ""),
                       "result": res or None, "resumed": True})
        self._save_plan(plan)
        self.write_meta(kind=plan.kind)
        return plan

    # ──────────────────────────────────────────────────── 执行阶段（执行模型为主）

    def record_step(self, st: Step, res: ToolResult, tool: str, args: dict) -> None:
        """一步结果登记四处（移植自 executor.py:1195）。"""
        if res.ok and (res.summary or res.warnings):
            text = (res.summary or "；".join(res.warnings))[:1200]
            ev = ""
            if isinstance(res.data, dict):
                ev = str(res.data.get("evidence") or "")
            if ev:
                text = f"{text[:500]}\n{ev[:2400]}"
            self.step_briefs.append(f"[{st.id}] {st.title}：{text}")
            self.step_summaries.append(text)
        if res.ok:
            self.turn_facts.append(_fact_line(tool, args, res.summary))
        if res.artifacts:
            self.ctx.step_artifacts[st.id] = list(res.artifacts)
        self.ctx.step_results[st.id] = res
        for a in res.artifacts:
            entry = {"path": a, "step": st.id}
            if entry not in self.session.artifacts:
                self.session.artifacts.append(entry)
        self._save_resume()

    def run_batch(self, idxs: list[int]) -> int | None:
        """并行跑一批（移植自 executor.py:1230；从 AI 在这里就是执行模型）。"""
        with self._agent_lock:
            base = self.agent_seq
            self.agent_seq += len(idxs)

        for k, j in enumerate(idxs):
            st = self.steps[j]
            st.status = "running"
            self.emit({
                "type": "step_start", "step_id": st.id, "title": st.title,
                "tool": st.tool, "args": st.args, "index": j, "total": len(self.steps),
                "agent": f"sub-{base + k + 1}", "parallel": True,
            })

        out: dict[int, object] = {}
        batch_t0 = time.time()
        # 批内共享同一份快照：这批步骤是同时开跑的，谁也不会先看到别人的结果；
        # 逐线程各算一次只会白花 CPU。等这批收完，下一批自然拿到新快照。
        snap = self._snap()
        files_before = attempts.snapshot(self.out_dir)

        def one(j: int, agent: str) -> tuple[int, object]:
            st = self.steps[j]
            if getattr(self.session, "remote_run", False):
                from .remote_policy import LEASE
                self.ctx.allow_write = LEASE.active()
            llm = self.new_exec_llm()
            hints = board.step_lines(snap, st, budget=self._HANDOFF_CHARS)
            try:
                got = run_step(
                    llm, st, self.ctx, self.registry, self.cfg, agent,
                    hints=hints,
                    cancel=self.session.cancelled.is_set,
                )
                self._note_handoff("batch", llm, chars=sum(len(h) for h in hints))
                return j, got
            except Exception as e:      # noqa: BLE001
                log.exc("[orch/exec]", e, note=f"步骤 {st.id}（{st.tool}）")
                return j, None

        with ThreadPoolExecutor(max_workers=max(1, len(idxs))) as pool:
            futures = [pool.submit(one, j, f"sub-{base + k + 1}")
                      for k, j in enumerate(idxs)]
            for f in as_completed(futures):
                j, r = f.result()
                out[j] = r

        first_bad: int | None = None
        claimed: set[str] = set()       # 被成功步骤认领的产物文件名
        for j in idxs:
            st = self.steps[j]
            r = out.get(j)
            if r is None:
                st.status = "failed"
                self.emit({"type": "step_end", "step_id": st.id, "status": "failed",
                           "duration_ms": 0, "summary": "执行模型内部出错",
                           "result": ToolResult(ok=False, error_code="SUBAGENT_ERROR",
                                                error="执行模型内部出错").trace_dict(),
                           "parallel": True})
                if first_bad is None:
                    first_bad = j
                continue

            res = r.result
            if res.frame is not None:
                self.ctx.data_store[st.id] = res.frame
            st.status = "done" if res.ok else "failed"
            self.executed += 1
            # 自救换过工具时把实际调用写回 Step，否则 plan/manifest/board
            # 看到的还是旧工具，后续重规划会照着错误方向修。
            if r.fixed:
                st.tool, st.args = r.tool, dict(r.args)
            self.emit({
                "type": "step_end", "step_id": st.id, "status": st.status,
                "duration_ms": r.duration_ms, "summary": res.summary,
                "result": res.trace_dict(), "parallel": True, "agent": r.agent,
                "tool": r.tool, "fixed": r.fixed, "note": r.note,
                "attempts": r.attempts,
            })
            self.record_step(st, res, r.tool, r.args)
            if res.ok:
                self.done_ids.add(st.id)
                claimed |= attempts.basenames(res.artifacts)
            elif first_bad is None:
                first_bad = j

        # 批里有失败：把"这批新出现、又不属于任何成功步骤"的文件清掉。
        # 并行时无法精确归到某一步，但"没人认领的产物"只可能来自失败的那几步。
        if first_bad is not None:
            touched = attempts.touched(files_before, attempts.snapshot(self.out_dir))
            dropped = attempts.discard(
                self.out_dir, [n for n in touched if n not in claimed])
            if dropped:
                attempts.purge(self.session.artifacts, self.ctx.step_artifacts, dropped)
                self.emit({"type": "notice", "level": "info",
                           "message": f"这一批里有步骤没做成，已清掉没被认领的 "
                                      f"{len(dropped)} 个半成品："
                                      f"{'、'.join(dropped[:3])}"
                                      + ("…" if len(dropped) > 3 else "")})

        self.par_batches += 1
        self.par_steps += len(idxs)
        self.par_wall_ms += int((time.time() - batch_t0) * 1000)
        return first_bad

    def _fixable_tools(self) -> set[str]:
        """自救时允许换上的工具：排除 spawn_task / 联网 / 要确认的三类。

        与 `subagent.sub_tools()` 的三条硬排除同口径，但**不**收窄到那份常用清单 ——
        串行路径上失败的可能就是 export_table / write_file 这类不在清单里的工具，
        把候选砍到 6 个反而让它无路可走。

        为什么联网工具必须排除：调它之前要经 `_ensure_network` 拿用户授权，而
        `_ask` 这条路上没有确认流程；工具自己会拒绝（`ctx.network_allowed` 仍是 False），
        结果只是白试一次。要联网就让规划模型重排一步 —— 那条路才有授权弹窗。

        结果缓存一次：注册表在一次运行内不变，而自救可能发生很多次。
        """
        cached = getattr(self, "_fix_tools", None)
        if cached is not None:
            return cached
        out: set[str] = set()
        for name in self.registry.names():
            if name == "spawn_task":
                continue
            if self.registry.is_network(name) or self.registry.is_interactive(name):
                continue
            out.add(name)
        self._fix_tools = out
        return out

    def _fix_candidates(self, step: Step, code: str | None,
                        allowed: set[str] | None = None) -> set[str]:
        """自救时**实际塞进提示词**的工具集：本步工具 + 同类工具，最多 10 个。

        为什么要再收一层：`_fixable_tools()` 还有 35 个左右，全量清单 6003 字
        （约 3~4k token），而一次自救的其余内容只有几百字 —— 工具清单是这笔
        账的绝对大头。而这些失败九成是"列名/参数不对"，能修的通常是本步工具
        或同类工具，给 10 个足够。

        `UNKNOWN_TOOL` 是唯一例外：模型编了个不存在的名字，必须看到真实菜单，
        否则它下一次还是编。`sort` 是为了让提示词**逐字稳定**（利于前缀缓存，
        也让复现问题时两次 prompt 完全一致）。
        """
        allowed = allowed if allowed is not None else self._fixable_tools()
        if (code or "") == "UNKNOWN_TOOL":
            return set(allowed)
        names = sorted(allowed)
        cur = str(getattr(step, "tool", "") or "")
        tool = self.registry.get(cur)
        cat = str(getattr(tool, "category", "") or "") if tool else ""

        picked: list[str] = [cur] if cur in allowed else []
        if cat:
            for name in names:
                if len(picked) >= self._FIX_SPEC_TOOLS:
                    break
                t = self.registry.get(name)
                if t is not None and t.category == cat and name not in picked:
                    picked.append(name)
        for name in names:              # 同类不够就用其余工具补齐
            if len(picked) >= self._FIX_SPEC_TOOLS:
                break
            if name not in picked:
                picked.append(name)
        return set(picked)

    def _exec_self_fix(self, step: Step, result: ToolResult) -> tuple[ToolResult, str, str | None, dict | None]:
        """执行模型自救：碰壁的步骤先由执行侧改做法重试一次。

        这是 Antigravity "Hydrogen hits friction" 的对应物 —— 便宜的执行模型
        先消化一次摩擦，消化不了才把控制权交回规划模型（重规划）。
        同一步一轮内只救一次：救两次还救不回来就该换算法了，那是规划的活。

        **自救不占 `MAX_STEPS`**（2026-11-23 修）：`executed` 的口径是"跑了几步"，
        自救是"同一步多试一次"。原来这里也 `executed += 1`，于是一个 10 步计划
        只要自救 3 次，就会在 MAX_STEPS=12 时被强制停掉；界面上还写着"共 13 步"，
        而步骤卡只有 10 张。现在改记 `_fix_attempts`，另用 `_MAX_SELF_FIX` 兜总量。

        另外三条闸门（同一轮修复）：
          · 用户点了停止就不再花执行模型的调用；
          · 并行批里失败过的步（`retry_solo`）不再救 —— `run_step` 内部已经救过；
          · 候选工具先过 `_fixable_tools`，避免模型改叫联网/交互工具白试一次。

        返回 (新 result, 事件用 note, 实际用的 tool|None, 实际用的 args|None)。
        """
        allowed = self._fixable_tools()
        if (result.ok or self.cfg.mock
                or (result.error_code or "") not in _FIXABLE
                or max(0, int(getattr(self.cfg, "sub_retries", 1) or 0)) < 1
                or step.id in self._fix_seen
                or self._fix_attempts >= self._MAX_SELF_FIX
                or getattr(step, "retry_solo", False)
                or self.session.cancelled.is_set()
                or not allowed):
            return result, "", None, None
        self.emit({"type": "notice", "level": "info",
                   "message": f"第 {step.id} 步碰壁（{result.error_code}），"
                              "执行模型正在调整做法重试…"})
        llm = self.new_exec_llm()
        # 给执行侧的现场：用户任务 + 本步依赖的结论 + 要用的列（约 700 字封顶），
        # 不再是"前 6 条摘要各 300 字"——那既带无关步骤，又漏掉最关键的列名。
        hints = board.step_lines(
            self._snap(), step, budget=self._HANDOFF_CHARS,
            extra=board.fault_patch(self.ctx.step_results, step, result.error_code))
        try:
            fix = _ask(llm, step, step.tool, step.args, result,
                       self.registry, hints,
                       only=self._fix_candidates(step, result.error_code, allowed))
        except Exception:  # noqa: BLE001 —— 自救失败不该带走主流程
            fix = None
        self._note_handoff("fix", llm, chars=sum(len(h) for h in hints))
        if not fix:
            return result, "", None, None
        new_tool, new_args = fix["tool"], fix["args"]
        if new_tool == step.tool and new_args == step.args:
            return result, "", None, None          # 原样重发不算修正
        # 真正要改了才算"救过"：`_ask` 失败/放弃时别占用这一轮唯一的机会，
        # 否则用户手动点「重试这步」也救不了了。
        self._fix_seen.add(step.id)
        self._fix_attempts += 1
        if getattr(self.session, "remote_run", False):
            from .remote_policy import LEASE

            self.ctx.allow_write = LEASE.active()
        retry = self.registry.call(new_tool, new_args, self.ctx)
        note = f"改了做法：改用 {new_tool}" + (f"（{fix.get('why') or ''}）"
                                              if fix.get("why") else "")
        # 把实际用的工具/参数写回步骤：后面若交回 replan，提示词里的「出问题的步骤」
        # 必须与真实报错的来源一致，否则规划模型照着旧工具去修，方向就错了。
        step.tool, step.args = new_tool, dict(new_args)
        step.note = note
        return retry, note, new_tool, new_args

    def _missing_escalate(self, step, result) -> str | None:
        """缺必填参数两段式（移植自 executor.py:1315）。"""
        if result.error_code != "MISSING_ARGS" or not result.notes:
            return None
        key = f"{step.tool}:{','.join(result.notes)}"
        self._missing_seen[key] = self._missing_seen.get(key, 0) + 1
        escalate = self._missing_seen[key] >= 2
        try:
            from . import metrics

            metrics.note("missing", tool=step.tool, field=",".join(result.notes),
                         nth=self._missing_seen[key], escalated=escalate)
        except Exception:  # noqa: BLE001
            pass
        if not escalate:
            return None
        return self._ask_text(step.tool, result.notes)

    def _ask_text(self, tool: str, fields: list) -> str:
        t = self.registry.get(tool)
        bits = []
        for f in fields:
            desc = ""
            if t is not None:
                fi = (getattr(t.args_model, "model_fields", {}) or {}).get(f)
                desc = (getattr(fi, "description", "") or "").split("，")[0].strip()
            bits.append(desc if desc else f)
        need = "、".join(dict.fromkeys(bits))
        return f"要往下做，还差一点信息：{need}。能说一下具体是什么吗？"

    def _ask_step_fail(self, step, result) -> str:
        """问用户重试 / 跳过 / 停（移植自 executor.py:839）。"""
        request = {
            "kind": "step_fail", "tool": step.tool,
            "target": step.title or step.tool, "step_id": step.id,
            "error": str(result.error or "")[:300],
            "code": str(result.error_code or ""),
            "done": self.idx, "total": len(self.steps),
        }
        try:
            return self.session.ask_choice(request, list(self._FAIL_CHOICES))
        except Exception:  # noqa: BLE001
            return "stop"

    def _over_budget(self) -> str:
        """墙钟 / 金额两道闸门（0 = 不限）。返回"为什么停"，没超就返回空串。

        为什么要有：步数和重规划次数管不住"一步挂很久"——网关慢、模型空转、
        网络请求卡到 `LLM_TIMEOUT`（默认 900 秒）都可能发生。演示现场最怕的
        不是慢，而是"停不下来、也不知道还要多久"。

        超了按 `aborted` 收尾（不是 failed）：断点快照照常写，说「继续」能接着做。
        """
        wall = float(getattr(self.cfg, "max_wall_s", 0) or 0)
        if wall > 0:
            spent = time.time() - self.started
            if spent >= wall:
                return (f"这一轮已经跑了 {spent:.0f} 秒，达到上限 MAX_WALL_S={wall:.0f} 秒，"
                        "已停在当前进度；说「继续」可以接着做。")
        cap = float(getattr(self.cfg, "max_cost", 0) or 0)
        if cap > 0:
            try:
                cost = float((self._usage_report() or {}).get("cost") or 0.0)
            except Exception:  # noqa: BLE001 —— 算不出钱就别拦
                cost = 0.0
            if cost >= cap:
                return (f"这一轮已经花掉约 ¥{cost:.2f}，达到上限 MAX_COST={cap:.2f}，"
                        "已停在当前进度；说「继续」可以接着做。")
        return ""

    def _run_steps(self) -> None:
        """执行阶段（契约第 5 节的 9 个分支 + Orchestrator 的执行侧自救）。"""
        while self.idx < len(self.steps):
            while self.idx < len(self.steps) and self.steps[self.idx].status == "done":
                self.idx += 1
            if self.idx >= len(self.steps):
                break
            if self.session.cancelled.is_set():
                self.status = "cancelled"
                self.message = "已按你的要求停止本次运行"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break
            if self.executed - self._resume_credit >= self.cfg.max_steps:
                self.status = "aborted"
                self.message = f"已执行 {self.executed} 步，达到上限 MAX_STEPS={self.cfg.max_steps}，强制停止"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break
            # 墙钟 / 金额闸门（MAX_WALL_S / MAX_COST，0 = 不限）。
            # 放在步与步之间：正在跑的那一步不强杀（会留下写了一半的文件）。
            over = self._over_budget()
            if over:
                self.status = "aborted"
                self.message = over
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break

            # 并行批（能同批的交给多个执行侧线程）
            net_ok = bool(self.ctx.network_allowed and getattr(self.cfg, "parallel_net", False))
            batch = pick_parallel_batch(self.steps, self.idx, self.done_ids,
                                        self.cfg, self.registry, net_ok)
            if len(batch) > 1:
                self.emit({"type": "parallel_start",
                           "steps": [self.steps[j].id for j in batch], "count": len(batch)})
                bad = self.run_batch(batch)
                if bad is None:
                    self.idx = batch[-1] + 1
                    continue
                for j in batch:
                    if self.steps[j].status == "failed":
                        self.steps[j].status = "pending"
                        self.steps[j].parallel = False
                        self.steps[j].retry_solo = True
                self.idx = bad
                continue

            step: Step = self.steps[self.idx]
            step.status = "running"
            self.emit({
                "type": "step_start", "step_id": step.id, "title": step.title,
                "tool": step.tool, "args": step.args,
                "index": self.idx, "total": len(self.steps),
            })
            if self.registry.is_network(step.tool):
                if not _ensure_network(self.session, self.cfg, self.registry, step, self.emit):
                    denied = ToolResult(ok=False, error_code="USER_REJECTED",
                                        error="用户未允许联网，这一步没有执行")
                    step.status = "failed"
                    self.emit({"type": "step_end", "step_id": step.id, "status": "failed",
                               "duration_ms": 0, "summary": "已取消：未获得联网授权",
                               "result": denied.trace_dict()})
                    self.status = "aborted"
                    self.message = "你拒绝了联网访问，任务已停下。想继续的话告诉我一声，我重新跑。"
                    break
                self.ctx.network_allowed = True

            # 与 classic 同一条纪律：远程租约每一步重新校验，过期立即停写。
            if getattr(self.session, "remote_run", False):
                from .remote_policy import LEASE

                self.ctx.allow_write = LEASE.active()
            t0 = time.time()
            files_before = attempts.snapshot(self.out_dir)
            result = self.registry.call(step.tool, step.args, self.ctx)
            cost = int((time.time() - t0) * 1000)
            self.executed += 1

            # ── Orchestrator：执行模型先自救，救不了才走"交回规划模型"那条路 ──
            fixed_note, used_tool, used_args = "", None, None
            if not result.ok:
                result, fixed_note, used_tool, used_args = self._exec_self_fix(step, result)
                if used_tool is not None:
                    cost = int((time.time() - t0) * 1000)

            # 失败尝试写出的半成品要清掉：它们不在产物清单里，却真实躺在产物目录，
            # 既会骗过"报告有没有内容"的判断，也会和后面重试写的文件混在一起。
            # 判据是"这一步前后目录里变了哪些文件"，再排除最终被登记成产物的那些
            # （自救换做法成功时，上一次的残留正好在这一步被清掉）。
            if not result.ok or used_tool is not None:
                touched = attempts.touched(files_before, attempts.snapshot(self.out_dir))
                keep = attempts.basenames(result.artifacts) if result.ok else set()
                dropped = attempts.discard(
                    self.out_dir, [n for n in touched if n not in keep])
                if dropped:
                    # 文件没了，产物清单也得跟着清：失败步可能先上报过它
                    result.artifacts = attempts.without(result.artifacts, dropped)
                    attempts.purge(self.session.artifacts, self.ctx.step_artifacts, dropped)
                    tail = "、".join(dropped[:3]) + ("…" if len(dropped) > 3 else "")
                    if result.ok:
                        msg = (f"第 {step.id} 步换了做法后成功了，已清掉上一次尝试留下的 "
                               f"{len(dropped)} 个文件：{tail}")
                    else:
                        msg = (f"第 {step.id} 步没做成，已清掉它写出的 "
                               f"{len(dropped)} 个半成品：{tail}")
                    self.emit({"type": "notice", "level": "info", "message": msg})

            if result.frame is not None:
                self.ctx.data_store[step.id] = result.frame
            step.status = "done" if result.ok else "failed"

            end_event = {
                "type": "step_end", "step_id": step.id, "status": step.status,
                "duration_ms": cost, "summary": result.summary,
                "result": result.trace_dict(),
            }
            if used_tool is not None:
                # 前端 6370 行本来就认这几个字段（从 AI 改做法的展示），照用。
                end_event.update({"tool": used_tool, "fixed": True, "note": fixed_note})
            self.emit(end_event)
            # 事实行记**实际**用的工具与参数：下一轮"只改一处"靠的就是它。
            self.record_step(step, result, used_tool or step.tool,
                             used_args if used_args is not None else step.args)

            if self.session.cancelled.is_set():
                self.status = "cancelled"
                self.message = "已按你的要求停止本次运行"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break

            if result.error_code in INTERNAL_ERROR_CODES:
                self.status = "failed"
                self.message = f"第 {step.id} 步执行失败：{result.error}"
                self.emit({"type": "notice", "level": "err", "message": self.message})
                break

            if result.error_code in NEED_INPUT_CODES:
                self.emit({"type": "assistant_reply",
                           "text": result.error or "还需要你补充一点信息"})
                self.replied = True
                self.status = "done"
                self.message = "等你补充信息"
                self.need_input = True
                break

            ask = self._missing_escalate(step, result)
            if ask:
                self.emit({"type": "assistant_reply", "text": ask})
                self.replied = True
                self.status = "done"
                self.message = "等你补充信息"
                self.need_input = True
                break

            # 失败归因：perm / dep 不重规划（换算法修不好环境）
            if not result.ok:
                dx = _diagnose(result.error or "", f"工具 {step.tool}，步骤 {step.id}")
                if dx and float(dx.get("conf") or 0.0) >= 0.9:
                    label = DIAG_LABELS.get(dx.get("cat", ""), "执行失败")
                    self.emit({"type": "notice", "level": "info",
                               "message": f"第 {step.id} 步失败归类：{label}"})
                    try:
                        from . import metrics

                        metrics.note("diag", cat=dx.get("cat"), conf=dx.get("conf"),
                                     stopped=not dx.get("retry_useful", True),
                                     tool=step.tool)
                    except Exception:  # noqa: BLE001
                        pass
                    if not dx.get("retry_useful", True):
                        self.status = "failed"
                        self.message = (
                            f"第 {step.id} 步失败（{label}）：{result.error}"
                            + (f"｜{dx.get('advice')}" if dx.get("advice") else "")
                        )
                        self.emit({"type": "notice", "level": "err", "message": self.message})
                        break

            if result.needs_replan:
                # 联网步骤失败但已搜到东西：跳过它继续
                if not result.ok and self.registry.is_network(step.tool) and self.ctx.web_notes:
                    self.degraded.append(f"{step.id}:{result.error_code}")
                    self.emit({"type": "notice", "level": "warn",
                               "message": f"第 {step.id} 步联网失败（{result.error_code}），"
                                          "跳过它，用已检索到的资料继续"})
                    self.idx += 1
                    continue

                reason = (result.error if not result.ok else "；".join(result.warnings)) \
                    or "结果不可信"

                # 停滞检测：同一个「工具|错误码」反复出现，说明换的算法根本没换到点子上，
                # 再重规划一次也只会得到同一类失败（`_retry_count` 按 step id 计，
                # 跨重规划会重置，所以它拦不住这条路径）。
                # 只统计**真失败**：ok + 警告（结果不可信）不算"同一个错"，
                # 否则一个总带提示的工具（比如导出被截断）会被误判成停滞。
                if not result.ok:
                    sig = f"{step.tool}|{result.error_code or ''}"
                    hits = self._fail_sig.get(sig, 0) + 1
                    self._fail_sig[sig] = hits
                else:
                    hits = 0
                stuck = hits >= self._FAIL_SIG_MAX

                can_replan = (self.replans < self.cfg.max_replans
                              and not (step.tool in ("render_report", "create_pptx", "edit_pptx")
                         and result.ok)
                              and not stuck)
                if stuck:
                    self.emit({"type": "notice", "level": "warn",
                               "message": f"第 {step.id} 步已经第 {hits} 次因为 "
                                          f"{step.tool}/{result.error_code} 失败了，"
                                          "再换个说法重规划也是同一类错，这次交给你决定"})
                if can_replan:
                    # ── 换手：执行侧自救不了 → 交回规划模型修计划 ──
                    self.replans += 1
                    self.emit({"type": "notice", "level": "warn",
                               "message": f"第 {step.id} 步结果异常：{reason}，"
                                          f"交回规划模型修计划（第 {self.replans} 次）"})
                    think = ThinkPump(self.emit, "replan", "规划模型正在修计划")
                    try:
                        done_steps = [s for s in self.steps if s.status == "done"]
                        # 交回去的是**投影**而不是全部摘要：失败步、产物、表结构都在里面，
                        # 条数与字数有上限（旧版是 10 条 × 800 = 8000 字，且没有失败原因）。
                        new_steps, why = self.planner.replan(
                            self.task, done_steps, step, result, on_delta=think,
                            board=board.planner_text(self._snap(),
                                                     budget=self._PLAN_HANDOFF_CHARS))
                        think.close(True)
                    except RunCancelled:
                        think.close(False)
                        self.status = "cancelled"
                        self.message = "已按你的要求停止本次运行"
                        self.emit({"type": "notice", "level": "warn", "message": self.message})
                        break
                    except Exception as e:  # noqa: BLE001
                        think.close(False)
                        new_steps, why = [], f"重规划本身失败：{type(e).__name__}: {e}"

                    if new_steps:
                        self.emit({"type": "replan", "reason": why,
                                   "failed_step": step.id, "added": len(new_steps)})
                        keep_done = [s for s in self.steps[self.idx + 1:] if s.status == "done"]
                        self.steps = (self.steps[: self.idx + 1] + keep_done + new_steps)
                        self.plan.steps = self.steps
                        self.idx += 1
                        self.emit({"type": "plan", "plan": self.plan.public(),
                                   "source": "replan"})
                        continue

                    self.emit({"type": "notice", "level": "warn",
                               "message": f"重规划未给出新步骤（{why}），继续按原计划推进"})

                if not result.ok:
                    pick = self._ask_step_fail(step, result)
                    if pick == "retry":
                        tries = self._retry_count.get(step.id, 0)
                        if tries < self._MAX_STEP_RETRY:
                            self._retry_count[step.id] = tries + 1
                            step.status = "pending"
                            self.emit({"type": "notice", "level": "info",
                                       "message": f"第 {step.id} 步按你的选择重试"
                                                  f"（第 {tries + 1} 次）"})
                            continue
                        self.emit({"type": "notice", "level": "warn",
                                   "message": f"第 {step.id} 步已经重试过 {self._MAX_STEP_RETRY} 次，"
                                              "还是不行，这次按失败处理"})
                    if pick == "skip":
                        self.skipped.append(f"{step.id}")
                        self.emit({"type": "notice", "level": "warn",
                                   "message": f"第 {step.id} 步失败（{result.error}），"
                                              "已按你的选择跳过，继续执行后面的步骤"})
                        self.idx += 1
                        continue
                    self.status = "failed"
                    self.message = f"第 {step.id} 步执行失败：{result.error}"
                    break

            if step.status == "done":
                self.done_ids.add(step.id)
            self.idx += 1

    # ──────────────────────────────────────────────────── 复核阶段（规划模型）

    def _verify_ok_to_run(self) -> bool:
        """复核要不要跑：开关 + 状态 + **预算**。

        `replans < max_replans` 与"还剩几步预算"都放在这里（2026-11-23）：
        原来这两条在复核模型调用**之后**才判 —— 白烧一次 20~60 秒的规划调用，
        然后什么也不做地收尾。
        """
        max_steps = int(getattr(self.cfg, "max_steps", 0) or 0)
        remaining = max_steps - (self.executed - self._resume_credit)
        return (not self.cfg.mock
                and bool(getattr(self.cfg, "orch_verify", True))
                and self.plan is not None and self.plan.kind == "task"
                and self.status == "done" and not self.need_input
                and not self.session.cancelled.is_set()
                and self.executed > 0
                and self.replans < int(getattr(self.cfg, "max_replans", 0) or 0)
                and remaining > 0)

    def _deliverables_satisfied(self) -> bool:
        """交付物已存在，且工具 summary 明确带出正文/结论时，跳过复核模型。

        为什么需要：docx/html/xlsx 的内容不经过模型上下文，verify 只看得到文件名和
        “0 张表”这类摘要，容易在“里面到底有没有数字”上反复推演。现在工具 summary
        会把结论/正文预览带出来；只要产物和预览都在，就没有必要再花一次规划调用。
        产物缺失、summary 没有数字或没有“结论/正文”标记时仍走正常复核。
        """
        task = str(self.task or "").lower()
        wants = any(k in task for k in (
            "报告", "网页", "html", "word", "docx", "pdf", "excel", "xlsx",
            "文档", "markdown", "md", "txt",
        ))
        # 工具制造/运行任务的交付物是“工具箱里的工具”，不是文件；工具已落盘就算完成。
        if any(getattr(st, "tool", "") in ("tool_make", "tool_run")
               and getattr(st, "status", "") == "done"
               for st in (getattr(self, "steps", None) or [])):
            return True
        arts = [str(a.get("path") or "") for a in (self.session.artifacts or [])]
        if not wants:
            # 媒体/格式/合并这类任务，产物存在即交付；不要再用规划模型猜二进制内容。
            artifact_task = any(k in task for k in (
                "裁剪", "转换", "合并", "抓帧", "解出", "转成", "音频", "视频", "图片",
            ))
            return bool(artifact_task and arts)
        if not arts:
            return False
        if not any(a.lower().endswith((".html", ".htm", ".docx", ".pdf", ".xlsx",
                                       ".xls", ".md", ".markdown", ".txt"))
                   for a in arts):
            return False
        # 合并/格式转换/图片合成：成品文件存在即交付，不再让模型猜二进制内容。
        if any(k in task for k in ("合并", "合成", "转换", "转成")) and arts:
            return True
        # Excel/CSV 任务：产物有行就是完整交付，不需要模型再“猜里面有没有数据”。
        if any(a.lower().endswith((".xlsx", ".xls", ".csv")) for a in arts):
            for res in (self.ctx.step_results or {}).values():
                data = getattr(res, "data", None)
                if isinstance(data, dict):
                    try:
                        if int(data.get("rows") or 0) > 0:
                            return True
                    except (TypeError, ValueError):
                        pass
        for res in (self.ctx.step_results or {}).values():
            if not getattr(res, "ok", False):
                continue
            s = str(getattr(res, "summary", "") or "")
            if len(s) >= 60 and ("结论：" in s or "正文：" in s) and re.search(r"\d", s):
                return True
        return False

    def _verify_phase(self) -> None:
        """执行跑完 → 规划模型复核；有缺口就补几步重跑（至多一轮）。

        这是"planner steps back in"。为什么有轮次上限：复核本身是一次规划模型的
        调用，补步之后理论上可以再复核、再补……无底洞。一轮（补一次、跑一次、
        不再复核）能盖住真实任务里最常见的缺口（报告没出、结论没算），
        代价封顶在"每轮至多多两次规划模型调用"。

        预算类判断（重规划次数、剩余步数）全部前移：`_verify_ok_to_run` 负责
        "要不要开始"，这里负责"补多少步还放得下"（2026-11-23 修）。
        """
        if not self._verify_ok_to_run() or self.verify_rounds >= 1:
            return
        if self._deliverables_satisfied():
            self.emit({"type": "notice", "level": "info",
                       "message": "执行完成；交付物已生成且摘要含数据结论，跳过模型复核。"})
            return
        self.emit({"type": "notice", "level": "info",
                   "message": "执行完成，规划模型正在复核结果…"})
        think = ThinkPump(self.emit, "replan", "规划模型复核执行结果")
        # 与 replan 同一口径：PLAN_TIMEOUT>0 才有硬超时（默认 0 = 不限时，
        # 靠流式回调里的取消检查兜底）；预算跟着 PLAN_MAX_TOKENS 走。
        budget_s = float(getattr(self.cfg, "plan_timeout", 0) or 0)
        max_tokens = int(getattr(self.cfg, "plan_max_tokens", 2400) or 2400)

        verify_user = self._verify_user()      # 只算一次：既发出去也要记账
        before = self._usage_snap(self.planner.llm)

        def _call() -> dict:
            system = self.VERIFY_SYSTEM
            if _looks_like_ppt(self.task):
                system += "\n\n" + PPT_FIELD_HINT
                depth = _ppt_depth_hint(self.task)
                if depth:
                    system += "\n\n" + depth
            return self.planner.llm.chat_json(
                system, verify_user,
                on_delta=self.planner._guard_cancel(think),
                max_tokens=max_tokens, retries=1,
                timeout=budget_s if budget_s > 0 else 0,
            )

        try:
            raw = call_with_timeout(_call, budget_s) if budget_s > 0 else _call()
            if raw is TIMEOUT:
                think.close(False)
                log.warn("orchestrator/verify",
                         f"复核超时：模型想了 {budget_s:.0f} 秒还没给结论")
                return
        except RunCancelled:
            think.close(False)
            self.status = "cancelled"
            self.message = "已按你的要求停止本次运行"
            self.emit({"type": "notice", "level": "warn", "message": self.message})
            return
        except Exception as e:  # noqa: BLE001 —— 复核挂了不能带走跑完的任务
            think.close(False)
            log.warn("orchestrator/verify", f"复核没做成：{type(e).__name__}: {e}")
            return
        think.close(True)
        self._note_handoff("verify", self.planner.llm,
                           chars=len(verify_user), before=before)

        if not isinstance(raw, dict) or raw.get("ok") is not False:
            # ok:true / 看不懂的输出都按"通过"处理 —— 复核是保险丝，不是拦路虎。
            self.emit({"type": "notice", "level": "info",
                       "message": "规划复核通过：结果兑现了任务。"})
            return

        why = str(raw.get("why") or "结果与任务有缺口")[:200]
        # 复核补的步骤走与重规划同一条清洗管线。注意传进去的是**全部现存步骤**
        # 而不只是已完成的：经典重规划会丢弃失败步之后的老计划，id 复用无害；
        # 复核是**追加**，若只保留 done 的 id，模型补一个与"被跳过/失败"步骤
        # 同名的 id（如 s4）就会撞车 —— 前端按 id 画卡片、data_store 按 id 存表，
        # 两个 s4 会互相覆盖（2026-11-22 自查发现）。
        synth = Step(id="x-verify", title="复核", tool="render_report", args={})
        try:
            new_steps = self.planner.prepare_extra_steps(
                raw.get("steps") or [], self.steps, synth)
        except Exception:  # noqa: BLE001
            new_steps = []

        if not new_steps:
            self._verify_note = f"规划复核发现缺口：{why}（没能补出可执行的步骤）"
            self.emit({"type": "notice", "level": "warn",
                       "message": f"规划复核：{why}（没有给出可补的步骤，按现状收尾）"})
            return

        # 预算还够不够：补步是**追加**，撞上 MAX_STEPS 会把已经做完的任务判成 aborted
        # （`_run_steps` 第一轮就 break），所以宁可先不补，也不能补成"达到上限"。
        remaining = (int(getattr(self.cfg, "max_steps", 0) or 0)
                     - (self.executed - self._resume_credit))
        if len(new_steps) > remaining:
            self._verify_note = (f"规划复核发现缺口：{why}"
                                 f"（步数预算只剩 {max(0, remaining)} 步，未补）")
            self.emit({"type": "notice", "level": "warn",
                       "message": f"规划复核发现缺口（{why}），但步数预算只剩 "
                                  f"{max(0, remaining)} 步，补不动了，按现状收尾"})
            return

        # 补步重跑（占一次重规划预算，和执行期修计划共用 MAX_REPLANS 上限）
        self.replans += 1
        self.verify_rounds += 1
        self._verify_note = f"规划模型复核后补了 {len(new_steps)} 步（{why}）"
        # failed_step 留空：复核没有"失败的那一步"，前端按 `verify` 走另一句文案
        self.emit({"type": "replan", "reason": f"复核补步：{why}",
                   "failed_step": "", "added": len(new_steps), "verify": True})
        self.steps = self.steps + new_steps
        self.plan.steps = self.steps
        self.emit({"type": "plan", "plan": self.plan.public(), "source": "replan"})
        self._run_steps()

    def _verify_user(self) -> str:
        """复核提示词的用户段：现场投影 + 工具清单 + 数据环境。

        这里原来是 10 条摘要 × 800 字（最多 8000 字）——**失败步根本没有摘要**
        （`record_step` 只在 ok 时写 brief），表结构也从来没有。现在换成
        `board.planner_text()`：任务/目标/进度、失败原因、产物、表结构、完成步，
        总长按 `_VERIFY_HANDOFF_CHARS` 封顶，超了会明写"哪几条已省略"。

        工具清单与 `planner.replan` 同源（`Planner.tool_spec()`），按 6000 字截断，
        与 `subagent` 里那份 `_SPEC_LIMIT` 同一口径 —— 没有它，补步的工具名只能猜，
        而 `prepare_extra_steps` 对未知工具是静默丢弃的。
        """
        parts = [board.planner_text(self._snap(), budget=self._VERIFY_HANDOFF_CHARS)]
        if self.degraded:
            parts.append(f"【联网失败的步骤】{'、'.join(self.degraded)}（这些资料没拿到）")

        try:
            spec = self.planner.tool_spec()
        except Exception:  # noqa: BLE001 —— 拿不到清单也别让复核整体失败
            spec = ""
        if len(spec) > 6000:
            spec = spec[:6000].rstrip() + "\n…（工具清单过长，已截断）"
        if spec:
            parts.append(f"【工具清单】\n{spec}")
        try:
            parts.append(f"【数据环境】\n{env_text(self.planner.env, self.planner.data_files)}")
        except Exception:  # noqa: BLE001
            pass

        parts.append("请复核并输出 JSON。")
        return "\n\n".join(parts)

    # ──────────────────────────────────────────────────── 收尾（契约第 6 节全清单）

    def _usage_report(self) -> dict:
        """这一轮用了多少 token。规划侧 / 执行侧**分开算**（2026-11-23 修）。

        为什么要分：Orchestrator 的两侧可能配的是不同模型、不同单价（SUB_* 那套）。
        原来把两边 token 一加、套上主模型单价，金额必然不准；台账里也只记了
        `cfg.model` 一个名字，用量面板按模型聚合时完全看不出执行侧花了多少。

        `price_in_sub` / `price_out_sub` 留空（-1）= 沿用主模型单价；
        显式填 0 表示"这一侧不花钱"（校内额度、包月）。
        """
        seen: set[int] = set()

        def _sum(llms) -> tuple[int, int, int, int, int, int, int, int, int]:
            prompt = comp = calls = 0
            cached = cache_write = cache_seen = reasoning = 0
            total_only = breakdown = 0
            for llm in llms:
                if llm is None or id(llm) in seen:
                    continue
                seen.add(id(llm))
                raw = getattr(llm, "usage", None) or {}
                prompt += int(raw.get("prompt", 0) or 0)
                comp += int(raw.get("completion", 0) or 0)
                calls += int(raw.get("calls", 0) or 0)
                cached += int(raw.get("cached", 0) or 0)
                cache_write += int(raw.get("cache_write", 0) or 0)
                cache_seen += int(raw.get("cache_seen", 0) or 0)
                reasoning += int(raw.get("reasoning", 0) or 0)
                total_only += int(raw.get("total_only", 0) or 0)
                breakdown += int(raw.get("breakdown", 0) or 0)
            return (prompt, comp, calls, cached, cache_write, cache_seen,
                    reasoning, total_only, breakdown)

        def _price(name: str, fallback: float) -> float:
            try:
                v = float(getattr(self.cfg, name, -1.0))
            except (TypeError, ValueError):
                return fallback
            return fallback if v < 0 else v

        (p_plan, c_plan, n_plan, k_plan, kw_plan, ks_plan, r_plan,
         t_plan, b_plan) = _sum([
             getattr(self.planner, "llm", None), *getattr(self, "_plan_llms", [])])
        (p_exec, c_exec, n_exec, k_exec, kw_exec, ks_exec, r_exec,
         t_exec, b_exec) = _sum(getattr(self, "_sub_llms", []))
        prompt, comp, calls = p_plan + p_exec, c_plan + c_exec, n_plan + n_exec
        cached, cache_write = k_plan + k_exec, kw_plan + kw_exec
        cache_seen, reasoning = ks_plan + ks_exec, r_plan + r_exec
        total_only, breakdown = t_plan + t_exec, b_plan + b_exec
        total = prompt + comp + total_only
        exec_model = self.exec_cfg.model

        out: dict = {
            "prompt": prompt, "completion": comp, "total": total,
            "calls": calls, "cached": cached, "cache_write": cache_write,
            "cache_seen": cache_seen, "reasoning": reasoning,
            "breakdown": breakdown,
            "plan": {"model": self.planner_cfg.model, "prompt": p_plan,
                     "completion": c_plan, "calls": n_plan,
                     "total": p_plan + c_plan + t_plan,
                     "cached": k_plan, "cache_write": kw_plan,
                     "cache_seen": ks_plan, "reasoning": r_plan,
                     "breakdown": b_plan},
            "exec": {"model": exec_model, "prompt": p_exec,
                     "completion": c_exec, "calls": n_exec,
                     "total": p_exec + c_exec + t_exec,
                     "cached": k_exec, "cache_write": kw_exec,
                     "cache_seen": ks_exec, "reasoning": r_exec,
                     "breakdown": b_exec},
        }
        pin = _price("price_in", 0.0)
        pout = _price("price_out", 0.0)
        pin_sub = _price("price_in_sub", pin)
        pout_sub = _price("price_out_sub", pout)
        if pin or pout or pin_sub or pout_sub:
            cost_plan = (p_plan * pin + c_plan * pout) / 1_000_000
            cost_exec = (p_exec * pin_sub + c_exec * pout_sub) / 1_000_000
            out["cost"] = round(cost_plan + cost_exec, 4)
            out["cost_plan"] = round(cost_plan, 4)
            out["cost_exec"] = round(cost_exec, 4)
        return out

    def _self_checks(self) -> dict:
        """数字自检（sanity）+ 交付验收（accept），合并成一份。

        为什么合并：前端只有一块"自检"卡片，`sanity` 事件是**覆盖**渲染的 ——
        分两次发，后一次会把前一次的结论顶掉。两份的 checks 形状一致
        （`{name,status,detail}`），合起来正好一屏。
        """
        from . import accept as _accept
        from . import sanity as _sanity

        merged: dict = {"ok": True, "checks": [], "text": ""}
        for name, fn in (("sanity", _sanity.check), ("accept", _accept.check)):
            try:
                got = fn(self) or {}
            except Exception as exc:  # noqa: BLE001 —— 检查挂了不能带走任务
                log.exc(f"[{name}]", exc)
                continue
            checks = list(got.get("checks") or [])
            if not checks:
                continue
            merged["checks"] += checks
            merged["ok"] = bool(merged["ok"] and got.get("ok"))
            text = str(got.get("text") or "")
            if text:
                merged["text"] = f"{merged['text']}；{text}" if merged["text"] else text
        return merged

    def _sanity_block(self, sanity: dict) -> str:
        """自检结果压成给收尾模型看的一段（与 executor._sanity_block 同构）。"""
        try:
            from .executor import _sanity_block

            return _sanity_block(sanity)
        except Exception:  # noqa: BLE001
            return ""

    def _finish(self) -> None:
        # 兜底：取消可能落在"修计划 / 复核 / 收尾汇总"的模型调用里，结束时统一改判。
        if self.session.cancelled.is_set() and self.status in ("done", "aborted"):
            self.status = "cancelled"
            self.message = "已按你的要求停止本次运行"

        # 关掉原件保护，把"这一轮改过哪些原有文件"拿到手。
        # 读区与写区不重叠时它是空列表（guard 本来就没开）。
        modified = self.sandbox.end_run()

        if self.par_batches:
            self.emit({"type": "notice", "level": "info",
                       "message": f"{self.par_batches} 批共 {self.par_steps} 步同时执行，"
                                  f"这些批一共用了 {self.par_wall_ms / 1000:.1f} 秒"})

        self._save_plan(self.plan)

        if self.session.cancelled.is_set() and self.status == "done":
            self.status = "cancelled"
            self.message = "已按你的要求停止本次运行"
        artifacts = []
        for a in self.session.artifacts:
            try:
                p = self.sandbox.real(a["path"])
            except Exception:  # noqa: BLE001
                continue
            if p.exists():
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                artifacts.append(
                    {"path": a["path"], "step": a["step"], "name": p.name,
                     "kind": KIND_MAP.get(p.suffix.lower(), "file"), "bytes": size})

        has_report = any(x["kind"] in DELIVERABLE_KINDS for x in artifacts)

        # 数字自检 + 交付验收（报告有没有、空不空、图嵌没嵌），合并成一次事件
        sanity: dict = self._self_checks()
        if sanity.get("checks"):
            self.emit({"type": "sanity", "data": sanity})

        try:
            from . import redact as _redact

            n_red = _redact.hits() - int(getattr(self, "_redact0", 0))
            if n_red > 0:
                self.emit({"type": "notice", "level": "info",
                           "message": f"本次有 {n_red} 处手机号 / 身份证 / 银行卡 / 邮箱 / "
                                      f"敏感词换成代号后才发给模型，回答里已经还原。"})
        except Exception as exc:  # noqa: BLE001
            log.exc("[redact]", exc)

        try:
            if str(getattr(self.conversation, "source", "") or "") == "schedule":
                from . import scheduler as _sched

                _sched.on_run_finished(
                    getattr(self.conversation, "id", ""), self.status, artifacts, sanity)
        except Exception as exc:  # noqa: BLE001
            log.exc("[contract]", exc)

        if (self.status == "done" and self.plan.kind == "task" and not has_report
                and self.executed and not self.need_input):
            if self.ctx.web_notes and not self.cfg.mock:
                # 联网检索过：基于资料作答 —— 这是推理活，留在规划模型（质量优先）。
                self.emit({"type": "notice", "level": "info", "message": "正在整理检索到的资料…"})
                before = self._usage_snap(self.planner.llm)
                try:
                    answer = self.planner.synthesize_web(self.task, self.ctx.web_notes)
                except Exception:
                    answer = ""
                self._note_handoff("web", self.planner.llm,
                                   chars=len(self.task), before=before)
                if answer and answer_insufficient(answer) and self.ctx.web_urls and self.ctx.network_allowed:
                    self.emit({"type": "notice", "level": "info",
                               "message": "摘要不足以回答，正在打开排名靠前的原文核对…"})
                    got = 0
                    for u in self.ctx.web_urls[:3]:
                        r = self.registry.call("fetch_url", {"url": u, "max_chars": 3000}, self.ctx)
                        if r.ok:
                            got += 1
                        if got >= 2:
                            break
                    if got:
                        before = self._usage_snap(self.planner.llm)
                        try:
                            better = self.planner.synthesize_web(self.task, self.ctx.web_notes)
                        except Exception:
                            better = ""
                        self._note_handoff("web", self.planner.llm,
                                           chars=len(self.task), before=before)
                        if better:
                            answer = better
                    else:
                        self.emit({"type": "notice", "level": "warn",
                                   "message": "原文都打不开（反爬或网络限制），下面的回答只基于搜索摘要"})
            else:
                # 没有文件产出的一般任务：把各步结果汇总成结论。
                # ── Orchestrator：收尾汇总是"干活"，交给执行模型（快、省钱）──
                if self.cfg.mock:
                    lines = [b for b in self.step_briefs if b]
                    answer = ("已完成，结果如下：\n" + "\n".join(f"- {l}" for l in lines)) if lines else ""
                elif (getattr(self.cfg, "summary_mode", "model") or "model").lower() == "brief":
                    answer = self.step_summaries[-1].strip() if self.step_summaries else ""
                else:
                    self.emit({"type": "notice", "level": "info",
                               "message": "执行模型正在汇总执行结果…"})
                    llm = self.new_exec_llm()
                    try:
                        answer = self.planner.summarize_run(
                            self.task, self.step_briefs,
                            sanity=self._sanity_block(sanity),
                            llm=llm)
                    except Exception:
                        answer = ""
                    # 汇总走的是执行模型：这是"交接"里最大的一笔，必须记账
                    self._note_handoff(
                        "summary", llm,
                        chars=sum(len(b) for b in self.step_briefs[-10:]))
                    if not answer and self.step_summaries:
                        answer = self.step_summaries[-1].strip()
            # 汇总期间用户点停止：不能把汇总结果当成正常完成发出去。
            if self.session.cancelled.is_set() and self.status == "done":
                self.status = "cancelled"
                self.message = "你点了停止，任务已停下"
                answer = ""
            if answer:
                self.emit({"type": "assistant_reply", "text": answer})
                self.replied = True
                self.message = self.message or "任务完成"

        if self.status == "done" and artifacts and not self.replied:
            lead = evidence.plain(self.step_briefs[-1])[:220] if self.step_briefs else ""
            names = "、".join(a["name"] for a in artifacts[:3])
            more = f" 等 {len(artifacts)} 个文件" if len(artifacts) > 3 else ""
            text = (lead + "\n\n" if lead else "") + f"已生成：{names}{more}，右侧可以直接预览或下载。"
            self.emit({"type": "assistant_reply", "text": text})
            self.replied = True
            self.message = self.message or "任务完成"

        if self.status == "done" and self.degraded:
            self.message = ((self.message or "任务完成")
                            + f"；有 {len(self.degraded)} 个网页没能打开，已用其余资料作答")

        if self.status == "done" and self.skipped:
            self.message = ((self.message or "任务完成")
                            + f"；第 {'、'.join(self.skipped)} 步按你的选择跳过了")

        # 复核做了什么必须说出来：补了几步、缺了哪一块却没补 —— 否则"规划模型复核"
        # 这层对用户完全不可见（2026-11-23）。
        if self.status == "done" and self._verify_note:
            self.message = f"{self.message or '任务完成'}；{self._verify_note}"

        # 读区/写区重叠时动过原件：必须说出来，并且告诉用户去哪还原 ——
        # "改了什么"比"做了什么"更需要留痕（2026-11-23）。
        if self.status == "done" and modified:
            self.message = (f"{self.message or '任务完成'}；"
                            f"改动了 {len(modified)} 个原有文件"
                            "（原件已备份，在左侧「运行记录」里点「还原」可恢复）")

        # 假设账本：技术性歧义不追问，但必须声明"我按什么理解做的"。
        # 用户看到结论时才知道该不该质疑前提（2026-11-23）。
        if self.status == "done" and self.plan.kind == "task":
            says = "；".join(
                str(x).strip() for x in (getattr(self.plan, "assumptions", None) or [])[:3]
                if str(x).strip())
            if says:
                self.message = f"{self.message or '任务完成'}；按这些理解做的：{says}"

        turn_reply = evidence.strip(self.answer_text or self.plan.reply or self.message)

        pending: dict = {}
        if self.plan.kind == "task":
            if self.status == "done":
                resume.clear(self.run_dir)
            else:
                pending = resume.digest(self._save_resume())

        node_id = _remember_turn(self.conversation, self.session.run_id, self.task,
                                 self.plan.kind, self.status, turn_reply,
                                 self.turn_facts, artifacts, pending=pending,
                                 parent=self.home_node)

        usage = self._usage_report()
        conv_tokens = 0
        try:
            if self.conversation is not None:
                conv_tokens = self.conversation.add_tokens(int(usage.get("total") or 0))
                self.conversation.save()
        except Exception:  # noqa: BLE001
            conv_tokens = 0
        try:
            from . import usage as usage_log

            # 台账按"模型对"记一条：两套模型分别记两行会把 runs 计数算重，
            # 而只记主模型又看不出执行侧花了多少（用量面板按 model 聚合）。
            exec_model = str((usage.get("exec") or {}).get("model") or "")
            model_label = (self.planner_cfg.model
                           if exec_model in ("", self.planner_cfg.model)
                           else f"{self.planner_cfg.model} ▸ {exec_model}")
            usage_log.record(self.run_id, model_label, usage, status=self.status,
                             conv_id=getattr(self.conversation, "id", "") or "",
                             source=getattr(self.conversation, "source", "") or "")
        except Exception:  # noqa: BLE001
            pass
        # 交接成本：每轮给执行侧发了多少字、花了多少 prompt token。
        handoff = self._handoff_report()
        finished = {
            "type": "run_finished",
            "run_id": self.run_id,
            "parent": self.home_node,
            "status": self.status,
            "usage": usage,
            "conv_tokens": conv_tokens,
            "context": context_info(self.planner_cfg, self.conversation),
            "kind": self.plan.kind,
            "node_id": node_id,
            "message": self.message or ("任务完成" if self.status == "done" else ""),
            "duration_ms": int((time.time() - self.started) * 1000),
            "artifacts": artifacts,
            "replans": self.replans,
            "steps": self.executed,
            # 新架构自己的两个计数：复核补了几轮、执行侧自救试了几次。
            # 它们不占 steps，但直接影响这一轮花了多少钱（2026-11-23）。
            "verify_rounds": self.verify_rounds,
            "fix_attempts": self._fix_attempts,
            # 两模型之间的"交接账"：按阶段分（fix/batch/spawn/verify/summary/web）
            "handoff": handoff,
            # 读区/写区重叠时，这一轮改过的原有文件（含备份位置）；不重叠时为空
            "modified_originals": modified,
            "resume": pending,
        }
        try:
            from . import manifest as _manifest

            _manifest.write(self.run_dir, _manifest.build(self))
        except Exception as exc:  # noqa: BLE001
            log.exc("[manifest]", exc)

        # 把两边看到的现场落一份：事后能回答"模型当时看到的到底是什么"，
        # 也是"上下文投影有没有漏东西"的第一手证据（2026-11-23）。
        if getattr(self.cfg, "run_debug", False):
            try:
                board.dump(self.run_dir, self._snap())
            except Exception as exc:  # noqa: BLE001
                log.exc("[board]", exc)

        self.write_meta(
            status=finished["status"],
            kind=self.plan.kind,
            message=finished["message"],
            duration_ms=finished["duration_ms"],
            replans=self.replans,
            steps=self.executed,
            verify_rounds=self.verify_rounds,
            fix_attempts=self._fix_attempts,
            handoff=handoff,
            modified_originals=modified,
            artifacts=artifacts,
            usage=usage,
            finished_at=_now(),
        )

        self._finished_emitted = True
        self.emit(finished)
        self.session.finish()
