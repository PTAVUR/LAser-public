"""执行器（**参考实现**）：规划 → 执行 → 校验 → 重规划。

生产入口是 `app.executor_loop.run_agent`（API/CLI 都走它）；本文件保留为
旧版单机器人执行器的参考实现，同时仍提供 `_remember_turn`、`_sanity_block`
等公共小工具。改主循环请改 `executor_loop.py`，不要在这里修完就以为生效。
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from . import attempts, evidence, log, resume
from .atomic import atomic_write_json
from .config import Config, apply_network
from .context_window import info as context_info
from .llm import LLM
from .planner import (PlanAbort, PlanFailed, Planner, PlanProgress, PlanRedirected,
                     RunCancelled, _arg_refs, answer_insufficient)
from .progress import ProgressLedger
from .registry import ToolContext, ToolRegistry
from .runtime import RunSession
from .sandbox import Sandbox
from .schemas import Plan, Step, ToolResult
from .subagent import (SubResult, run_step as run_sub_step, run_sub_task,
                       sub_config)


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def memory_for_prompt(conv, cfg) -> str:
    """这一轮给规划器的会话记忆（模块级：测试桩只要给 conv/cfg 就能算）。

    预算跟着**当前模型的实际窗口**走：128K 的模型能多吃几十轮，8K 的模型
    得早点收手。轮次少的时候自然用得少，预算只是上限 —— 不是每轮都装满。
    真正快装满时由 `_compact_context()` 把前面压成摘要，这里不必自己压。
    """
    if conv is None:
        return ""
    try:
        from .context_window import base_tokens, limit_for

        limit, _src = limit_for(cfg)
        budget = max(400, int(limit * 0.85) - base_tokens())
    except Exception:  # noqa: BLE001
        budget = 0
    return conv.memory_text(budget=budget)


THINK_FLUSH = 0.08

# 产物后缀 → kind 的唯一正本已挪到 `app/schemas.py`（2026-11-22 起两份合一，
# api/data 那边的 _OUT_KIND 与这里各抄一份、已漂移）。从这里 import 转发，
# orchestrator 等 `from .executor import KIND_MAP` 的老引用不用改。
from .schemas import KIND_MAP  # noqa: E402  （放这儿是因为上面那行 THINK_FLUSH 的位置）


def _sanity_block(sanity: dict) -> str:
    """把自检结果拼成给模型看的一段。

    只留 warn / info：ok 项是噪音 —— 模型看到"3 项通过"反而会在回答里复述一遍，
    用户要的是"有没有问题"，不是"体检报告全文"。
    """
    rows = [c for c in ((sanity or {}).get("checks") or [])
            if c.get("status") != "ok"]
    if not rows:
        return ""
    return "\n".join(
        f"- [{c.get('status')}] {c.get('name')}：{c.get('detail')}" for c in rows)


def _fact_line(tool: str, args: dict, summary: str) -> str:
    """把一次工具调用压成一行记忆：工具(关键参数) → 结果摘要。

    只留短参数：`path=data/sales.csv` 有用，`content=<两千字正文>` 是噪音。
    下一轮要"只改一处"时，靠的就是这些参数名和值 —— 没有它们，模型只能重问。
    """
    parts: list[str] = []
    for k, v in (args or {}).items():
        if isinstance(v, (list, tuple)):
            v = "|".join(str(x)[:20] for x in list(v)[:4])
        elif isinstance(v, dict):
            continue
        text = str(v).strip()
        if not text or text in ("None", "False") or len(text) > 60:
            continue
        parts.append(f"{k}={text[:40]}")
    head = f"{tool}({', '.join(parts[:6])})" if parts else f"{tool}()"
    tail = " ".join(str(summary or "").split())[:110]
    return f"{head} → {tail}" if tail else head


def _remember_turn(conversation, run_id: str, task: str, kind: str, status: str,
                   reply: str, facts: list[str], artifacts: list[dict],
                   pending: dict | None = None, parent: str | None = None) -> str:
    """把这一轮写进会话，返回节点 id（失败给空串）。写失败也不能影响运行结果。

    返回 id 是为了让前端把这轮和自己那条回复对上：回复下面那两个图标
    （分支 / 回退）要拿它当"这是树的哪个节点"。

    `parent` = 这一轮**出发时**停在哪。跑的过程中用户可能从分支树切到别的
    支线去看了，那时的 head 已经不是出发点了；不钉住就会把结果算到别人的支线上。
    """
    if conversation is None:
        return ""
    try:
        from .conversation import Turn

        return conversation.add(Turn(
            run_id=run_id, task=task, kind=kind, status=status, reply=reply or "",
            facts=list(facts),
            artifacts=[{"path": a.get("path", ""), "name": a.get("name", ""),
                        "kind": a.get("kind", "")} for a in (artifacts or [])],
            # 没做完就留一份进度指针：下一句「继续」靠它接着跑（见 app/resume.py）
            resume=dict(pending or {}),
        ), parent=parent)
    except Exception:  # noqa: BLE001
        return ""     # 记忆写失败不该影响这次运行的结论


# 这些算"交付物"：有它们就不用再让模型写一段收尾总结了
DELIVERABLE_KINDS = {"html", "pdf", "docx", "pptx", "xlsx"}
# 这些错误说明"缺一句用户输入"，重规划帮不上忙，直接把问题抛回给用户
# 失败归因的类别名。类别本身是闭集（args/file/perm/net/dep/timeout/output），
# 这里只负责翻成人话，不让模型自由发挥措辞。
DIAG_LABELS = {
    "args": "参数不对", "file": "文件或内容对不上", "perm": "权限不足",
    "net": "网络或服务异常", "dep": "缺依赖或环境没起来",
    "timeout": "执行超时", "output": "结果不符合要求",
}


def _diagnose(error_text: str, context: str = "") -> dict | None:
    """调本地服务给失败归类。没启用/没起来/挂不上适配器都返回 None。"""
    try:
        from .localstate import diagnose
    except Exception:  # noqa: BLE001
        return None
    try:
        return diagnose(error_text, context)
    except Exception:  # noqa: BLE001 —— 归因是辅助信息，任何错都不该影响主流程
        return None


NEED_INPUT_CODES = {"NEED_DEPARTURE"}
# 这些错误是**程序自己的 bug**：数据没错、参数没错，重规划也修不好它。
# 遇到就直接停、并把位置（文件:行号）报到界面，让用户能一键交给修错助手。
INTERNAL_ERROR_CODES = {"TOOL_ERROR"}
# 这些错误是**确定性/环境性**的：换算法也绕不过去，重规划只会白烧一轮模型。
# 遇直接停、把原因交给用户（该授权就授权、该关文件就关文件），不重规划。
NO_RETRY_CODES = {
    "USER_REJECTED", "MISSING_DEP", "FILE_LOCKED",
    "REMOTE_WRITE_DENIED", "NET_BLOCKED", "LOCAL_ONLY",
}


class ThreadLLM:
    """`ctx.llm` 的线程隔离代理：每个线程拿到自己的 LLM 实例。

    工具（如 create_pptx）会拿 `ctx.llm` 做二次扩写。并行批里几个线程共用一个
    `LLM` 实例会互相覆盖 `last_finish_reason`（`chat_json` 靠它判断是否被
    max_tokens 截断），而且规划模型和执行模型也可能被混用。这里只存一个工厂，
    第一次访问时给当前线程建一个实例，线程之间互不影响；用法仍是 `ctx.llm.chat_json(...)`。
    """

    def __init__(self, factory) -> None:
        self._factory = factory
        self._local = threading.local()

    def _get(self):
        llm = getattr(self._local, "llm", None)
        if llm is None:
            llm = self._factory()
            self._local.llm = llm
        return llm

    def __getattr__(self, name: str):
        return getattr(self._get(), name)

# 起标题的提示词。只给它这一句话，不给上下文 —— 标题说的是"这件事是什么"，
# 不是"接着上一轮又做了什么"。
# 越短越好：这段提示词是"思考预算"的另一个开关 —— 说明越长，
# 模型越容易把它当成一道需要分析的题，先想上一千多个 token。
# 放在模块级（2026-11-23）：Orchestrator 也要用，两份文案各自维护必然漂。
TITLE_SYSTEM = (
    "把用户这句话缩成一个标题，用来认出这段对话。"
    "只输出标题：8–16 个汉字，不要引号、不要标点、不要解释。"
    "去掉「帮我」「关于」这类空话，说清做什么、对什么。"
)

# 联网授权的三个选项。执行器只认 value，文案由前端渲染，两边不共享措辞。
NET_CHOICES = [
    {"value": "once", "label": "仅本次允许", "cls": "primary2"},
    {"value": "always", "label": "以后都允许", "cls": "primary2"},
    {"value": "deny", "label": "拒绝", "cls": ""},
]


def pick_parallel_batch(steps: list[Step], start: int, done: set[str],
                        cfg: Config, registry: ToolRegistry,
                        net_ok: bool = False) -> list[int]:
    """从 `start` 起挑一批能**同时**执行的步骤，返回下标列表（至少含 start）。

    多智能体的调度就靠这一个判断（2026-10-31）。取"保守优先"：
    拿不准就串行 —— 误判成串行只是慢一点，误判成并行会拿到还没算出来的数据。

    一条步骤能进批，要同时满足：
      · 模型给它标了 `parallel`（缺省 False，所以模型不主动标就绝不会并行）；
      · 它依赖的步骤都已经完成（`done`）；
      · 批里已经选中的步骤**不依赖它**（互相依赖的不能同批，否则顺序没了）；
      · 不是联网工具 —— 联网要先问用户，几个从 AI 同时弹确认框既乱又容易点错；
      · 不是"会等用户确认"的工具（覆盖写文件、造工具落盘）—— 确认只有一个槽位，
        两个线程同时等会互相覆盖，后到的那个会拿到前一个的答复；
      · 联网工具：**本次运行还没授权过**时不进批（让单步路径去问一次）；
        如果已经授权、且用户打开了 `PARALLEL_NET`，才允许它们并行；
      · 批还没到 `PARALLEL_MAX`。

    遇到第一条不能并行的就停（`break` 而不是 `continue`）：这样批永远是"从 start
    开始的一段连续步骤"，主循环推进 `idx` 时不会漏掉中间那些串行步骤。
    """
    # 两个开关都关才彻底不并行 —— 别用 `if not cfg.parallel` 早退：
    # 那会让"只想用子智能体并行、不想让普通工具并行"的人没法配置。
    if not (getattr(cfg, "parallel", False) or getattr(cfg, "parallel_delegate", True)):
        return [start]
    limit = max(1, int(getattr(cfg, "parallel_max", 1) or 1))
    if limit < 2:
        return [start]

    # 两个开关分开看：
    #   `parallel`          管普通工具步骤（默认关，收益只有 22% 且只占整任务 0.5%）
    #   `parallel_delegate` 管子智能体（默认开，省的是**模型时间**，收益一个数量级）
    allow_tool = bool(getattr(cfg, "parallel", False))
    allow_delegate = bool(getattr(cfg, "parallel_delegate", True))

    out: list[int] = []
    for j in range(start, len(steps)):
        s = steps[j]
        if s.status != "pending":
            break
        if s.retry_solo:
            # 上一轮同一批里失败过：这一轮必须单步重跑，让单步路径去重规划。
            # 对 spawn_task 尤其重要 —— 它不看 parallel，只能靠这个标记拦住。
            break
        if s.tool == "spawn_task":
            if not allow_delegate:
                break
            # spawn_task **不要求** `parallel` 标记：主 AI 拆出多个 spawn_task 这件事
            # 本身就是"这几件可以同时做"的信号，比一个 bool 更明确，也更难标错。
        elif not allow_tool or not s.parallel:
            break
        if registry.is_network(s.tool) and not net_ok:
            break
        if registry.is_interactive(s.tool):
            break
        if any(d not in done for d in s.depends_on):
            break
        if any(s.id in steps[k].depends_on for k in out):
            break
        out.append(j)
        if len(out) >= limit:
            break
    return out or [start]


def _ensure_network(session: RunSession, cfg: Config, registry: ToolRegistry,
                    step: Step, emit) -> bool:
    """联网前的授权门。

    这是「访问网站必须经用户同意」的唯一入口：工具自己也会查 network_allowed，
    但那是兜底；真正的询问发生在这里，且一次运行只问一次（避免每搜一条就弹窗）。
    """
    if not registry.is_network(step.tool):
        return True
    if cfg.net_consent == "never":
        emit({"type": "notice", "level": "warn",
              "message": "联网已被关闭（.env 里 NET_CONSENT=never），这一步不会执行"})
        return False
    if cfg.net_consent == "always" or session.net_ok:
        session.net_ok = True
        return True

    args = step.args or {}
    # 联网工具的目标参数不统一：搜索是 query，抓单页是 url，批量抓取是 urls。
    # urls 是列表时取前 3 条拼成一句（够用户认出"要访问什么"），整体截 300 字。
    raw_target = args.get("query") or args.get("url") or args.get("urls") or ""
    if isinstance(raw_target, (list, tuple)):
        target = "；".join(str(x) for x in list(raw_target)[:3])
    else:
        target = str(raw_target)
    target = " ".join(target.split())[:300]
    # trace 里也留一条：否则事后复盘会看到"卡在某一步"，不知道当时在等人点授权
    emit({"type": "notice", "level": "info",
          "message": f"正在征求你的联网许可：{target[:120]}"})
    choice = session.ask_choice(
        {"kind": "network", "tool": step.tool, "target": target},
        NET_CHOICES,
    )

    if choice == "always":
        try:
            apply_network(consent="always")
            note = "已记住：以后联网不再询问（可在设置里改回每次询问）"
        except Exception:  # noqa: BLE001 —— 写配置失败不该让整轮任务中断
            note = "已允许本次联网（配置写入失败，下次启动会再问一次）"
        session.net_ok = True
        emit({"type": "notice", "level": "info", "message": note})
        return True
    if choice in ("once", "yes"):
        session.net_ok = True
        emit({"type": "notice", "level": "info", "message": "已允许本次运行联网"})
        return True
    return False


class ThinkPump:
    """把流式增量攒成小批再发出去。

    模型一个 token 一次回包，直接转发会有几百个 SSE 事件，前端反而卡。
    这里按 80ms 合批：既保留"正在打字"的观感，又不会把通道打满。
    """

    def __init__(self, emit, phase: str, label: str):
        self.emit = emit
        self.phase = phase
        self.label = label
        # **按 kind 分开攒**：推理模型会在同一次响应里交替吐 reason 和 content，
        # 合进一个 buffer 的话，80ms 窗口一跨，推理文字就会被当成正文发出去
        # （`close()` 更要命：最后一段推理会直接变成"回答"）。
        self.buf: dict[str, list[str]] = {}
        self.last = 0.0
        self.started = time.time()
        emit({"type": "thinking_start", "phase": phase, "label": label})

    def __call__(self, kind: str, text: str) -> None:
        self.buf.setdefault(kind or "content", []).append(text)
        now = time.time()
        if now - self.last >= THINK_FLUSH:
            self.last = now
            self.flush()

    def flush(self, kind: str = "") -> None:
        """把攒下的增量发出去。`kind` 非空时只发那一种。"""
        for k in ([kind] if kind else list(self.buf)):
            chunk = "".join(self.buf.get(k) or [])
            if not chunk:
                continue
            self.buf[k] = []
            self.emit({"type": "thinking_delta", "phase": self.phase,
                       "kind": k, "text": chunk})

    def close(self, ok: bool = True) -> None:
        self.flush()
        self.emit({"type": "thinking_end", "phase": self.phase,
                   "ms": int((time.time() - self.started) * 1000), "ok": ok})

    def reset(self) -> None:
        """复读重试：结束旧段并开新段，避免重复文字继续追加到同一面板。"""
        self.flush()
        self.emit({"type": "thinking_end", "phase": self.phase,
                   "ms": int((time.time() - self.started) * 1000), "ok": False})
        self.buf = {}
        self.last = 0.0
        self.started = time.time()
        self.emit({"type": "thinking_start", "phase": self.phase,
                   "label": "上一次回答复读已截断，重新生成"})


class WaitHint:
    """规划拖太久时，在思考流里插一句话。

    为什么插在思考流里、而不是弹个 toast：用户此刻正盯着一行行往外蹦的思考文字，
    这时候说"你可以先干点别的"，他就知道**不是卡死**。弹在别处的提示会被当成系统噪音。
    插进去之后思考照常继续，所以观感是：思考 → 一句话 → 继续思考。

    只发一次；规划一结束就取消（普通任务 2~3 秒，根本不会触发）。

    文案分两套：默认那句会顺手指向右上角的音乐入口（那是真功能，不是硬广）；
    用户在设置里关掉「推荐听音乐」后换成 TEXT_PLAIN，只说明还在处理，不提音乐。
    """

    TEXT_MUSIC = (
        "这一步要花点时间 —— 查路线、翻资料、读大表都有可能。"
        "右上角那个淡淡的音符图标，可以点开边听歌边等；我这边不会停，出结果就接着说。"
    )
    TEXT_PLAIN = (
        "这一步要花点时间 —— 查路线、翻资料、读大表都有可能。"
        "我这边不会停，出结果就接着说。"
    )
    # 第一句之后还很久没结果时补两句 —— 写教案这类长输出实测要 5 分钟以上，
    # 只提示一次的话，用户在第 3 分钟会以为卡死了，直接关窗口（那就真白等一场）。
    # 后面这两句不说"听歌"，只说进度，避免把"推荐音乐"变成反复推销。
    LATER = (
        (90.0, "还在写 —— 这次要生成的内容比较长，一次写完比拆成几段更连贯。"
               "中途关窗口就白等了。"),
        (240.0, "快好了：主体已经写完，正在收尾整理。"),
    )

    def __init__(self, emit, delay: float, text: str = "", music: bool = True) -> None:
        self.emit = emit
        self.delay = float(delay or 0)
        self.music = bool(music)
        self.text = text or (self.TEXT_MUSIC if self.music else self.TEXT_PLAIN)
        self._done = threading.Event()
        self._timer: threading.Timer | None = None
        self._stages: list[tuple[float, str]] = []

    def start(self) -> None:
        if self.delay <= 0:
            return
        # 后面的追加提示只在真的等了那么久时才发；阈值按 delay 起算，
        # 自测里 delay=0.05 也只会收到第一条。
        self._stages = [(t, s) for t, s in self.LATER]
        self._timer = threading.Timer(self.delay, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        if self._done.is_set():
            return
        self.emit({"type": "wait_hint", "text": self.text,
                   "after_s": self.delay, "music": self.music})
        # 串下一个阶段：每发一条就安排下一条，全发完就停
        if self._stages:
            nxt, msg = self._stages.pop(0)
            self._timer = threading.Timer(nxt, lambda: self._fire_more(msg))
            self._timer.daemon = True
            self._timer.start()

    def _fire_more(self, text: str) -> None:
        if self._done.is_set():
            return
        self.emit({"type": "wait_hint", "text": text, "after_s": 0, "music": False})
        if self._stages:
            nxt, msg = self._stages.pop(0)
            self._timer = threading.Timer(nxt, lambda: self._fire_more(msg))
            self._timer.daemon = True
            self._timer.start()

    def cancel(self) -> None:
        self._done.set()
        if self._timer is not None:
            self._timer.cancel()


class _Run:
    """一次运行的完整生命周期：规划 → 执行 → 收尾。

    为什么是个类而不是一个大函数：状态有近 30 项（每步摘要、并行计数、
    产物表、会话事实…），塞在一个函数里时 ruff 的圈复杂度是 74，
    改一个分支要在六百行里找上下文。拆成方法后每条分支只属于一个阶段，
    `_finish` 只关心"怎么讲结果"，`_run_steps` 只关心"怎么跑"。
    """

    def __init__(self, session: RunSession, task: str,
                 cfg: Config, registry: ToolRegistry,
                 sandbox: Sandbox,
                 context: list[dict] | None = None,
                 conversation=None, home_node: str = "") -> None:
        self.session = session
        self.task = task
        self.cfg = cfg
        self.registry = registry
        self.sandbox = sandbox
        self.context = context
        self.conversation = conversation
        # 这一轮**从哪个节点出发**。分支树在跑的时候也能用，用户随时可能切走；
        # 结果必须回到出发点下面，而不是跟着当时的 head 跑（见 add(parent=...)）。
        # 没传就取当前 head —— 命令行 / 自测这些没有并发的场景都走这条。
        self.home_node = home_node or (
            getattr(conversation, "head", "") if conversation is not None else "")

        self.run_id = self.session.run_id
        self.run_dir = self.cfg.runs_dir / self.run_id
        self.out_dir = self.cfg.write_dir / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # task 已在 meta.json 里；不再单独写 task.txt（旧记录仍可读）。
        # 读区与写区重叠时打开"原件保护"：运行前就存在的文件，改写前先备份到
        # runs/<run_id>/backup/。不重叠时这是一次空操作。
        self.sandbox.begin_run(self.run_dir / "backup", time.time_ns(),
                               getattr(self.cfg, "source_write", "backup"))
        self.trace_path = self.run_dir / "trace.jsonl"
        self.answer_text = ""              # 本轮最终回给用户的话（也要进会话记忆）
        # 规划结果。先置 None：`execute()` 的兜底收尾要靠它判断"规划阶段就挂了"。
        self.plan: Plan | None = None
        # 结束时那个 run_finished 只发一次：收尾成功后又出错的话，
        # 兜底逻辑不该再补一个"失败"覆盖掉已经发出去的"完成"。
        self._finished_emitted = False
        # 脱敏计数起点：跑完用差值告诉用户"这一轮换掉了多少处"
        try:
            from . import redact as _redact
            self._redact0 = _redact.hits()
        except Exception:  # noqa: BLE001
            self._redact0 = 0

        self._emit_lock = threading.Lock()
        # `agent_seq` 会被主线程（并行批预分配）和多个从 AI（spawn_task）
        # 同时修改；不加锁会发出两个 task-3，data_store 里的 task-3.1 互相覆盖。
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
            # 长耗时工具（路线规划要连几十次 12306）用它感知"停止"
            cancelled=self.session.cancelled.is_set,
            # 远程运行 + 没有写入租约：write_file 等直接落盘工具在工具层拒绝。
            allow_write=getattr(self.session, "remote_write_allowed", True),
            remote=getattr(self.session, "remote_run", False),
            progress=ProgressLedger(),
        )
        self.planner = Planner(self.cfg, self.registry, self.ctx)
        self.ctx.llm = getattr(self.planner, "llm", None)

        # 从 AI 用的模型：凭据换成 SUB_* 那套（没填就继承主 AI），其余与主 AI 一致。
        # 只在开了并行时才建 —— 关掉的行为了解成"这功能不存在"，不该残留任何状态。
        # **每次调用都新建一个 LLM 实例**，不能共用：
        # `LLM.last_finish_reason` 是实例属性，`chat_json` 靠它判断"这次是不是被 max_tokens
        # 截断了、要不要放大预算重试"。几个子任务并行时共用一个实例会互相覆盖这个标记 ——
        # 甲没被截断、乙被截断，甲解析失败后读到乙的 "length"，就会白白放大预算重跑
        # （2026-10-31 实测：3 个并发子任务本该 26 秒，却跑了 560 秒还没完）。
        # 实例本身很轻（只有 cfg 和一个字段），底层 HTTP 客户端仍由 `_shared_client` 复用。
        self.sub_ready = bool(getattr(self.cfg, "parallel", False)
                         or getattr(self.cfg, "parallel_delegate", True))

        # 断点续跑：上一轮没做完、这句又是「继续」时，_try_resume 会填这几个
        self._resume_data: dict | None = None    # 旧快照（续跑时用）
        self._resume_start = 0                   # 从第几步开始跑
        self._resume_done: list[str] = []        # 上一轮已完成的步骤 id
        self._resume_credit = 0                  # 续跑时已完成的步数：不该吃掉本轮 MAX_STEPS 预算

        self.done_ids: set[str] = set()          # 已经成功完成的步骤 id，调度器靠它判"依赖好了没"
        self.agent_seq = 0                       # 从 AI 的编号（sub-1、sub-2…），只在一次运行内唯一
        # 本轮所有"旁路" LLM 实例（子智能体/标题/收尾），收尾时把它们的用量一起算进来
        self._sub_llms: list[LLM] = []


        self.ctx.spawn = self._spawn           # 工具层通过这个洞把活递回来

        self.emit(
            {
                "type": "run_started",
                "task": self.task,
                "mock": self.cfg.mock,
                "model": "内置规则规划器" if self.cfg.mock else self.cfg.model,
                "tools": self.registry.names(),
                "parallel": bool(getattr(self.cfg, "parallel", False)),
                "sub_model": self.cfg.sub_credentials()[2] if getattr(self.cfg, "parallel", False) else "",
            }
        )

        # 读区/写区重叠（只有手改 .env 才会出现）：先说清这一轮怎么对待原件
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


    def _init_state(self) -> None:
        """把这一轮的计数器、摘要表、产物表清零；闲聊在这里直接收尾。

        单独一个方法而不是塞进 __init__：它要用到 `plan.kind`，
        而 plan 是 execute() 里第一步的产物。
        """

        if self.plan is None:
            return

        self.steps: list[Step] = [] if self.plan.kind == "chat" else self.plan.steps
        self.idx = 0
        self.executed = 0
        self.replans = 0
        self.status = "done"
        self.message = ""
        self.degraded: list[str] = []      # 联网步骤失败的记录，最终在提示里说明
        # 用户主动跳过、或者放弃重规划的那几步。和 degraded 分开：
        # 那个专门用来解释"网页没打开"，两类混在一起会说成一句不搭界的话。
        self.skipped: list[str] = []
        # 每一步重试过几次（用户点「重试这步」时 +1）。按步骤记，
        # 换个步骤重新计数 —— 不能因为 A 重试过两次就不让 B 重试。
        self._retry_count: dict[str, int] = {}
        # 每步的人话摘要：任务没产出文件时，用它汇总收尾。
        # 上限 1200 字而不是 200：`tool_list` 这类工具一次返回 700 多字的清单，
        # 砍到 200 时模型只看见前两项，会自信地说"其余的没有列出"（2026-10-31 真实任务）。
        # 静默截断比截断本身更糟 —— 要么给够，要么在文本里明确写"已截断"。
        # brief 收尾模式用的原文摘要（不带"步骤标题："前缀）。
        # 直接拿 step_briefs 会出现"按品类汇总销量总和：按 品类 对 销量 求 sum…"这种重复。
        self.step_summaries: list[str] = []
        self.step_briefs: list[str] = []
        self.need_input = False            # 是否因为缺用户输入而提前收尾（那时不该再写总结）
        # 「这一步缺了哪个必填参数」出现过的次数。同一个字段第二次还缺，
        # 才认定是用户没说 —— 第一次先给模型补的机会（它可能只是漏写，
        # 也可能该先 list_dir 探一下文件在哪）。
        self._missing_seen: dict[str, int] = {}
        self.replied = False               # 是否已经给过用户一句话（避免重复/漏掉回复）
        self.turn_facts: list[str] = []    # 本轮每步的工具与参数，写进会话记忆供下一轮"只改一处"
        # 并行统计。**只记事实，不估算"省了多少"**：并发时每步的 duration_ms 把
        # "等别的线程"的时间也算进去了，用它减去墙钟会系统性高估收益
        # （2026-10-31 实测：3 步各 517ms、墙钟 581ms，按减法看像省了 970ms，
        # 而串行其实只需 708ms，真实收益只有 127ms）。
        self.par_wall_ms = 0               # 所有并行批的墙钟之和
        self.par_batches = 0               # 并行跑了几批
        self.par_steps = 0                 # 一共几步是并行跑的

        # 接着上一轮跑：从没做的那一步开始，已完成的算进"跑过几轮"，
        # 摘要与事实也接上 —— 否则续跑的收尾总结只写最后一步，像没头没尾。
        if self._resume_data:
            self.idx = self._resume_start
            self.done_ids |= set(self._resume_done)
            self.executed = len(self._resume_done)
            self._resume_credit = len(self._resume_done)
            self.step_briefs = [str(x) for x in (self._resume_data.get("briefs") or [])]
            self.step_summaries = [str(x) for x in (self._resume_data.get("summaries") or [])]
            self.turn_facts = [str(x) for x in (self._resume_data.get("facts") or [])]

        if self.plan.kind == "chat":
            # 闲聊：直接把话回给用户，不进工具循环
            self.message = "对话结束"
            self.emit({"type": "assistant_reply", "text": self.plan.reply or "我在，你说。"})
            self.replied = True


    def emit(self, event: dict) -> None:
        if event.get("type") == "assistant_reply":
            # 统一在这里捕获：回复有三个出口（联网汇总 / 执行汇总 / 成品播报），
            # 逐个赋值迟早漏一个，而漏掉的那轮记忆里就只剩"任务完成"
            self.answer_text = str(event.get("text") or "")
        event["ts_iso"] = _now()
        # token 级 thinking_delta 只给实时 SSE，不落盘：它是 trace 最大的噪音。
        if (event.get("type") == "thinking_delta"
                and not getattr(self.cfg, "run_debug", False)):
            self.session.emit(event)
            return
        # 并行跑的时候几个从 AI 会同时调到这里：不加锁的话两个线程各自 open("a")
        # 写一行，虽然大概率不撕行，但顺序完全不可预测 —— 事后复盘会看到
        # "先结束再开始"。加锁只为一个稳定的时间线。
        with self._emit_lock:
            with self.trace_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        self.session.emit(event)

    def _save_plan(self, plan) -> None:
        """默认不写 plan.json；RUN_DEBUG=1 时才留完整计划。"""
        if getattr(self.cfg, "run_debug", False):
            atomic_write_json(self.run_dir / "plan.json", plan.public(), indent=2)

    def write_meta(self, **fields) -> None:
        """把这一次对话的元数据落盘。

        关键点：**运行一开始就写一条 status=running**。
        否则用户在等模型的那几十秒里，历史栏是空的 —— 看起来像没记上，
        而且一旦进程被强杀，这条对话就彻底消失了（trace 在，但没有 meta，列表读不到）。
        """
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
            # 会话 id：历史栏点开旧记录时靠它接上当时的上下文
            "conversation_id": getattr(self.conversation, "id", "") if self.conversation else "",
            "remote": bool(getattr(self.session, "remote_run", False)),
        }
        payload.update(fields)
        try:
            atomic_write_json(self.run_dir / "meta.json", payload, indent=1)
        except OSError:
            pass

    def new_sub_llm(self) -> LLM:
        """给子任务/标题/收尾单独造一个 LLM 实例，并登记下来汇总用量。

        必须新建实例（`last_finish_reason` 是实例属性，并发共用会互相覆盖），
        但用量要能加总 —— 否则并行子任务烧掉的 token 在界面和 usage.jsonl 里都是 0。
        """
        llm = LLM(sub_config(self.cfg))
        with self._agent_lock:
            self._sub_llms.append(llm)
        return llm

    def _spawn(self, goal: str, hint: str = "") -> ToolResult:
        """`spawn_task` 工具的落地：把一整件事交给一个子智能体独立做完。

        放在这里而不是工具层：调模型、拼提示词是执行器的事；工具只管把参数递进来。
        子智能体用的是 `sub_llm`（SUB_* 那套凭据），和主 AI 可以是两把不同的 Key。
        """
        if not self.sub_ready:
            return ToolResult(ok=False, error_code="NO_SPAWN",
                              error="并行开关都关着，没有可用的模型来跑子智能体")
        with self._agent_lock:
            self.agent_seq += 1
            agent_no = self.agent_seq
        return run_sub_task(goal, hint, self.ctx, self.registry, self.new_sub_llm(), self.cfg,
                            agent=f"task-{agent_no}")

    # ── 规划看门狗 ──────────────────────────────────────────────────────────
    # 规划不再有总时长上限（PLAN_TIMEOUT=0），改为"到点看它到底有没有方向"：
    # 有方向就接着做，没有就把选择权交回用户。这一段就是那套判断与提问。
    #
    # 用户能选的三条路。value 回传给后端，label 只给前端显示 —— 和联网授权
    # 同一套约定：两边不共享措辞，改文案不用同步。
    _PLAN_CHOICES = [
        {"value": "wait", "label": "继续等"},
        {"value": "quick", "label": "先给个粗计划"},
        {"value": "stop", "label": "停下来，我换个说法"},
    ]
    # 某一步失败时的两条路。"跳过"放第一个并高亮：绝大多数情况用户要的是
    # 剩下的结果，不是一句"任务失败"。
    _FAIL_CHOICES = [
        {"value": "retry", "label": "重试这步", "cls": "primary2"},
        {"value": "skip", "label": "跳过这步，继续"},
        {"value": "stop", "label": "停下来"},
    ]
    # 同一步最多再试几次。临时性失败（网络抖一下、模型抽风）重试一次就好；
    # 连着两次都不行，再试就是白等 —— 那不是偶发，是这一步本身做不了。
    _MAX_STEP_RETRY = 2
    # 「先给个粗计划」发给模型的原话。和上面那句标签分开：标签是给人看的，
    # 这句是指令，要具体到"几步、第一步是什么"。
    _QUICK_GUIDE = (
        "先给一个最小可行的计划：最多 3 步，第一步就要是能直接执行的工具调用，"
        "细节留到后面边做边补；不要再权衡方案、不要再补充背景。"
    )
    # 用户最多能改道几次。给 3 次：再多就不是"模型没方向"，而是任务本身没说清。
    _PLAN_REDIRECT_MAX = 3

    def _plan_tap(self, think, progress: PlanProgress):
        """流式增量 → 既进"思考"展示，也进进度快照（看门狗靠它判断方向）。"""
        def tap(kind: str, text: str) -> None:
            if kind == "reset":
                think.reset()
                return
            progress.feed(kind, text)
            think(kind, text)
        return tap

    def _compact_context(self) -> None:
        """规划前把太久/太多的历史压成摘要 —— 仍在原会话里，不新开会话。

        为什么放在规划前面同步做：规划要立刻用 `memory_text()` 拼提示词，
        异步压缩等于这一轮还用着旧记忆，用户会觉得"刚说压完了怎么还是答不上"。
        最坏多等一次摘要调用（25 秒超时），失败也会退回本地摘要，不会挡住任务。
        """
        conv = self.conversation
        if conv is None or self.cfg.mock:
            return
        try:
            from .compaction import run as compact_run

            got = compact_run(conv, self.cfg, emit=self.emit,
                              cancel=self.session.cancelled)
            if got:
                log.info("executor/compact",
                         f"压缩到第 {got['cut']} 轮（{got['kind']}）："
                         f"{got['before']:.0f}% → {got['after']:.0f}%")
        except Exception as e:  # noqa: BLE001
            log.warn("executor/compact", f"压缩没做成（不影响这一轮）：{type(e).__name__}: {e}")

    def _plan_with_checks(self, think) -> Plan:
        """跑一次规划，中途按 `PLAN_CHECK_S` 检查"它到底有没有方向"。

        为什么要单开一个线程：同步调用一旦发出去，本线程只能干等；而"到点检查、
        问用户、改道重来"这些判断必须能在等待期间发生。规划本身仍是一次调用，
        线程只负责等它 —— 等的时候顺手看着。

        出口三种：拿到计划 / 抛异常（失败或取消）/ 带着用户的说明重来一次。
        """
        guide = ""
        for attempt in range(self._PLAN_REDIRECT_MAX):
            progress = PlanProgress()
            abort = PlanAbort()
            box: dict[str, object] = {}

            # 默认参数把这一轮的值固定住：闭包直接引外层变量的话，重来一次时
            # 上一轮的线程会读到新值（Python 闭包按引用捕获），错误会非常难查。
            def work(box=box, progress=progress, abort=abort, guide=guide) -> None:
                try:
                    box["plan"] = self.planner.make_plan(
                        self.task,
                        on_delta=self._plan_tap(think, progress),
                        context=self.context,
                        memory=memory_for_prompt(self.conversation, self.cfg),
                        guide=guide, abort=abort,
                    )
                except BaseException as e:  # noqa: BLE001 —— 原样交给等待方分类
                    box["err"] = e

            th = threading.Thread(target=work, daemon=True, name="plan-call")
            th.start()
            verdict, payload = self._watch_plan(th, box, progress, abort)
            if verdict == "ok":
                return box["plan"]                      # type: ignore[return-value]
            if verdict == "fail":
                raise payload                           # type: ignore[misc]
            guide = str(payload)
            # 改道前先等旧线程收尾：它还在用同一个 `self.planner.llm`，两个请求
            # 并行会互相覆盖 `last_finish_reason` / `usage`（见 __init__ 那段注释），
            # 而且两个线程会同时往同一个 think pump 里写，前端看到交错的思考流。
            th.join(5.0)
            if th.is_alive():
                log.warn("executor/plan-redirect",
                         "上一轮规划线程 5 秒内没退出，仍按新说明重排")
            if attempt + 1 < self._PLAN_REDIRECT_MAX:
                self.emit({"type": "notice", "level": "info",
                           "message": "好，按你说的重新排一遍步骤。"})
        raise PlanFailed(
            "按你的说明重排了几次，还是没定下来。"
            "先把范围缩小一点（比如只做第一章），再试一次。")

    def _watch_plan(self, th, box, progress: PlanProgress, abort: PlanAbort):
        """等规划结果，同时按点巡检。返回 (verdict, payload)。

        verdict: "ok"（payload 忽略）/ "fail"（payload 是异常）/ "redirect"（payload 是说明）
        """
        check_s = float(getattr(self.cfg, "plan_check_s", 240.0) or 0)
        next_check = time.time() + check_s if check_s > 0 else 0.0
        while th.is_alive():
            if self.session.cancelled.is_set():
                # 叫醒还在跑的那次调用：它下一个 token 就会抛出去，不再白烧额度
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
        """到点了：有方向 → 放它继续；没方向 → 问用户。返回 None = 继续等。"""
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
            return None                      # 输入框空着就点提交 = 继续等
        if choice == "quick":
            abort.set(self._QUICK_GUIDE)
            return "redirect", self._QUICK_GUIDE
        return None                          # wait / 超时未答

    def _ask_plan_stall(self, waited: float, progress: PlanProgress, th) -> str:
        """问用户"这一步还等不等"。返回 wait / quick / stop / custom:<文本>。

        为什么另开线程问：问的同时模型还在写，很可能问题还没答，计划就出来了。
        那样必须**立刻把弹窗收掉**，否则用户会对着一个"已经过去的问题"点按钮。
        """
        request = {
            "kind": "plan_stall",
            "tool": "",
            "target": "",
            "title": "还在拆解步骤",
            "waited": int(waited),
            "chars": progress.content_len(),
            "snippet": progress.snippet(140),
            "allow_custom": True,
            "placeholder": "也可以直接写你的想法，比如「先只做第一章」",
        }
        box: dict[str, object] = {}
        # 线程刚 start() 时 is_alive() 可能还是 False（它自己还没跑起来），
        # 直接进下面的 while 会一次都不循环、把"收弹窗"漏掉。等它真的开跑再判。
        started = threading.Event()

        def ask() -> None:
            started.set()
            try:
                box["v"] = self.session.ask_choice(request, list(self._PLAN_CHOICES))
            except Exception as e:  # noqa: BLE001 —— 问不出去就按"继续等"处理
                box["e"] = e

        at = threading.Thread(target=ask, daemon=True, name="plan-ask")
        at.start()
        started.wait(2.0)
        while at.is_alive():
            if not th.is_alive():
                self.session.answer("wait")   # 计划已经出来了，收起弹窗
                return "wait"
            if self.session.cancelled.is_set():
                self.session.answer("deny")
                return "stop"
            time.sleep(0.2)
        return str(box.get("v") or "wait")

    def _ask_step_fail(self, step, result) -> str:
        """第 N 步失败了：问"重试 / 跳过它继续 / 停下"。返回 retry / skip / stop。

        为什么要问：重规划也给不出新步骤时，原来的做法是直接 break —— 前面几步
        跑出来的成品跟着一起作废。用户经常是"我就要那份报告，少一张图没关系"，
        这个分支把选择权交回去，而不是替他决定。

        超时（120 秒）按"停下"处理：默认不能让一个坏步骤带着整轮继续往下跑，
        否则产出的东西看着完整、其实缺了一环，比明确失败更难发现。
        """
        request = {
            "kind": "step_fail",
            "tool": step.tool,
            "target": step.title or step.tool,
            "step_id": step.id,
            "error": str(result.error or "")[:300],
            "code": str(result.error_code or ""),
            "done": self.idx,
            "total": len(self.steps),
        }
        try:
            return self.session.ask_choice(request, list(self._FAIL_CHOICES))
        except Exception:  # noqa: BLE001 —— 问不出去就按"停下"，不猜用户的意思
            return "stop"

    # 起标题的提示词见模块级 `TITLE_SYSTEM`（Orchestrator 共用同一份文案）。
    _TITLE_SYSTEM = TITLE_SYSTEM

    def _kick_title(self) -> None:
        """第一轮开始时，让模型给这段对话起个名字。

        为什么值得单独花一次请求：左侧列表原来直接用第一句任务截断 28 字，
        而第一句经常是「帮我看看这个」「这个数据怎么分析」—— 截出来还是一句废话。
        归纳成「华东区销量分析」才认得出这是哪件事。一段会话只做一次。

        为什么**同步**放在规划之前，而不是开个线程并行：
        实测这个网关只容一个并发请求，第二个会一直挂着（默认超时 900 秒）——
        标题线程和规划线程同时发，标题永远回不来，还白占一条连接。
        串行的代价只是第一轮多几秒；`timeout=12` 兜住最坏情况。

        为什么另起一个 LLM 实例：`LLM` 的 `last_finish_reason` / `usage` 是实例属性，
        交叉调用会互相覆盖（见子智能体那段注释）。
        """
        conv = self.conversation
        if conv is None or self.cfg.mock:
            return
        if conv.custom_title or conv.auto_title:
            return                      # 已经有名字了，别每轮都重新起
        try:
            if len([t for t in conv.active() if (t.task or "").strip()]) > 1:
                return                  # 只给第一轮起名
        except Exception:  # noqa: BLE001
            return
        task = (self.task or "").strip()
        if len(task) < 4:
            return
        try:
            from .llm import LLM

            llm = LLM(self.cfg)
            with self._agent_lock:          # 只为了把用量汇总进这一轮
                self._sub_llms.append(llm)
            # 4000 而不是 48：实测这个模型会先"想"一段再开口，
            # 48 / 200 / 1200 都在思考阶段就被截断（finish=length、正文为空），
            # 标题于是永远不出现。max_tokens 只是上限，不决定实际花费 ——
            # 真正烧掉的还是它想的那一千多个 token，给足才能说完。
            raw = llm.chat_with_messages(
                [{"role": "system", "content": self._TITLE_SYSTEM},
                 {"role": "user", "content": task[:600]}],
                # 关掉推理链：这条任务只是"把一句话缩成标题"，
                # 不关的话模型会先想一两千 token（实测 24 秒还返回空）。
                # timeout 8 秒兜底：这段是阻塞在规划前面的，不能让第一轮等太久。
                max_tokens=600, timeout=8, thinking=False,
            )
            title = " ".join(str(raw or "").split()).split("。")[0]
            if title and conv.set_auto_title(title):
                log.info("executor/title", f"标题定为：{conv.auto_title}")
                # 事件带着会话 id：界面可能已经切到别的对话，别把标题安错人
                self.emit({"type": "title", "conversation_id": conv.id,
                           "title": conv.title})
            else:
                # 原文可能是 None（模型只吐了思考、正文为空），不能直接切片
                log.warn("executor/title", f"标题没写进去（原文 {str(raw or "")[:40]!r}）")
        except Exception as e:  # noqa: BLE001
            # 起名失败只是列表里少一句话，绝不能影响这一轮任务 ——
            # 但要留一行日志，否则"标题怎么没变"只能靠猜。
            log.warn("executor/title", f"起标题失败：{type(e).__name__}: {e}")

    def _plan_phase(self) -> Plan | None:
        """规划阶段：把任务拆成步骤；返回 None = 已经写过失败通知，整轮到此为止。

        为什么单独拎出来：这里有三条出口（成功 / 模型判定做不了 / 意外异常），
        每条都要落 meta、记会话节点、发回复、发结束事件。和后面的调度、收尾
        挤在一个六百行的函数里时，"哪条路漏了 finished_at"根本看不出来。
        """
        self._kick_title()          # 标题和规划并行跑，几秒后就能出现在左侧列表里
        think = ThinkPump(self.emit, "plan", "正在理解任务、检查数据并拆解步骤")
        # 两个开关在这里合流：总开关关掉 → delay=0（等同于不起定时器）；
        # 只关「推荐听音乐」→ 仍然插话，但换一套不提音乐的文案。
        hint = WaitHint(self.emit, self.cfg.wait_hint_s if self.cfg.wait_hint else 0,
                        music=self.cfg.wait_hint_music)
        hint.start()
        # 旧上下文先压一压：隔了六小时的那段、或者已经占掉八成窗口的那段，
        # 换成摘要再规划。放在 hint 之后是为了让用户先看到"在处理"再等。
        self._compact_context()
        # 规划平均 45 秒、上限 240 秒，中间一个字都不说，用户只能看着转圈。
        # 60 秒还没动静就先说一句"还在想"——**不是失败**，只是别让人以为死了。
        slow_after = float(getattr(self.cfg, "plan_hint_s", 60.0) or 0)

        t_plan_start = time.time()
        # 看门狗要用同一个起点算"等了多久"，别再各算各的
        self._plan_t0 = t_plan_start

        def _still_thinking() -> None:
            waited = time.time() - t_plan_start
            # 说清"不会卡死"这件事：不限时以后，用户最怕的是永远转圈。
            # 这里明确告诉他，到点会来问他，而不是让他一直猜。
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
            # 规划不再设总时长上限，改为「到点检查方向、拿不定主意就问用户」。
            # 见 _plan_with_checks：它负责在等待期间巡检、必要时带着用户的话重来。
            self.plan = self._plan_with_checks(think)
            think.close(True)
            self.emit({"type": "plan", "plan": self.plan.public(), "source": self.planner.last_source})
        except RunCancelled:
            # 用户在规划途中点了停止：这是"按你的要求停"，不是失败。
            think.close(False)
            msg = "已按你的要求停止本次运行"
            self.emit({"type": "assistant_reply", "text": msg})
            self.write_meta(status="cancelled", kind="task", message=msg,
                       duration_ms=int((time.time() - self.started) * 1000), finished_at=_now())
            # 停止也要在会话里留一轮：否则刷新后用户那句话会凭空消失。
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                    "cancelled", msg, [], [], parent=self.home_node)
            self.emit({"type": "run_finished", "status": "cancelled", "message": msg,
                  "node_id": node_id,
                  "duration_ms": int((time.time() - self.started) * 1000), "artifacts": [],
                  "replans": 0, "steps": 0})
            return None
        except PlanFailed as e:
            think.close(False)
            # 失败就是失败：不给预置方案、不写任何产物，把原因和下一步说清楚就收工
            msg = f"这一轮没能开始，没有产出任何结果。\n{e}"
            self.write_meta(status="error", kind="task", message=msg,
                       duration_ms=int((time.time() - self.started) * 1000), finished_at=_now())
            # 失败也记节点：不然界面上这条回复没有"分支 / 回退"可点，
            # 而且刷新后它就直接消失（会话里根本没有它）。
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                    "error", msg, [], [], parent=self.home_node)
            self.emit({"type": "assistant_reply", "text": msg})
            self.emit({"type": "run_finished", "status": "error", "message": msg, "node_id": node_id,
                  "duration_ms": int((time.time() - self.started) * 1000), "artifacts": []})
            return None
        except Exception as e:
            think.close(False)
            msg = f"规划失败：{type(e).__name__}: {e}"
            self.write_meta(status="error", kind="task", message=msg,
                       duration_ms=int((time.time() - self.started) * 1000), finished_at=_now())
            node_id = _remember_turn(self.conversation, self.session.run_id, self.task, "task",
                                    "error", msg, [], [], parent=self.home_node)
            self.emit({"type": "assistant_reply", "text": msg})
            self.emit({"type": "run_finished", "status": "error",
                  "message": msg, "node_id": node_id,
                  "duration_ms": int((time.time() - self.started) * 1000), "artifacts": []})
            return None
        finally:
            # 规划一结束就别再插话了；异常路径也要走到这里
            hint.cancel()
            if slow is not None:
                slow.cancel()

        # 计划一出来就知道这轮是聊天还是干活，立刻更新记录上的类型
        self.write_meta(kind=self.plan.kind)

        self._save_plan(self.plan)
        return self.plan

    # ── 断点续跑（2026-11-01）─────────────────────────────────────────────
    def _save_resume(self, status: str | None = None) -> dict:
        """把"做到哪儿了"写进 `runs/<id>/resume.json`，**每完成一步都写**。

        为什么这么勤：用户可能随时点停止，进程也可能被杀。只在收尾时写，
        那些"没走到收尾"的中断就什么都不剩，下一句「继续」还是从头来。
        这份文件很小（几 KB），一次磁盘写入比重新规划便宜几个数量级。
        """
        if self.plan is None or self.plan.kind != "task" or not self.steps:
            return {}
        done = [st.id for st in self.steps if st.status == "done"]
        # 只给"后面还没执行的步骤真的引用到"的已完成步骤存 DataFrame：
        # 不然每步都写一份大表，resume.json 会长到几十 MB。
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
            # 结论/事实各留最近几条：续跑后的收尾总结要有话说，又不能无限长
            "briefs": self.step_briefs[-8:],
            "summaries": self.step_summaries[-8:],
            "facts": self.turn_facts[-6:],
            # 已完成步骤的结果：`from_step` / `render_report` 续跑时还引用它们
            "results": resume.pack_results(
                {sid: r.trace_dict() for sid, r in self.ctx.step_results.items()}, done),
            # `trace_dict` 不带 frame，单独存一份被引用的 DataFrame
            "frames": resume.pack_frames(self.ctx.step_results, frame_ids),
            "artifacts": [a.get("path", "") for a in self.session.artifacts][-12:],
        }
        resume.save(self.run_dir, payload)
        return payload

    def _crashed_run(self) -> str:
        """上一次**没能正常收尾**的运行 id（进程被杀、断电）。

        正常中断（点停止 / 某步失败）都会走到 `_finish`，会话里留下指针；
        被强杀的那种走不到，只能从 `runs/` 里找：meta 的 status 还停在 running
        （它开跑时就写了），而 resume.json 已经记了几步 —— 两个条件一起才认，
        免得把"刚开跑、一步没做"的那种也算进来。
        """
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
        """上一轮被打断、这句又刚好是「继续」→ 直接接着旧计划跑。

        返回 Plan = 接着跑；返回 None = 老老实实重新规划。
        判断上宁可放弃续跑也不能接错：计划文件没了、上一轮其实已经完成、
        或一步都还没做完，一律重新规划（那几件事重新做也没什么可惜的）。
        """
        conv = self.conversation
        if conv is None:
            return None
        if not resume.is_continue(self.task):
            return None
        turn = conv.head_turn()
        info = dict(getattr(turn, "resume", {}) or {}) if turn else {}
        run_id = str(info.get("run_id") or "")
        if not run_id:
            # 会话里没留指针 —— 多半是进程被杀/断电，那一轮根本没走到收尾。
            # 运行记录里还躺着它（meta 在开跑时就写了），从那儿捞回来。
            run_id = self._crashed_run()
        if not run_id:
            return None

        data = resume.load(self.cfg.runs_dir / run_id)
        if not data or str(data.get("status") or "") == "done":
            return None
        try:
            plan = Plan.model_validate(data.get("plan") or {})
        except Exception:  # noqa: BLE001 —— 计划文件坏了就当没有，重新规划
            return None
        if plan.kind != "task" or not plan.steps:
            return None

        done = [sid for sid in (data.get("done") or [])
                if any(st.id == sid for st in plan.steps)]
        if not done:
            return None

        # 已完成的步骤标成 done：界面直接显示"已跑完"，执行器也会跳过它们
        for st in plan.steps:
            st.status = "done" if st.id in done else "pending"
        # 结果装回上下文 —— 后面的步骤还在按 id 引用它们（write_file 的 from_step、
        # render_report 的 charts）。少了这一块，续跑的第一步就会报"没有 s2 这一步的结果"。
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

        # 数据帧也要回来：`make_chart` / `export_table` 续跑时按步骤 id
        # 取的是 `ctx.data_store`，只恢复 step_results 是不够的。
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
        # 已完成的步骤补一条 step_end：界面上它们才会带着当时的结论显示成"做完了"，
        # 而不是一排没有内容的灰条（那些 step_end 是上一轮发的，这一轮收不到）。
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

    def record_step(self, st: Step, res: ToolResult, tool: str, args: dict) -> None:
        """把一步的结果登记到四个地方：摘要、原文、事实、产物。

        串行和并行两条路径**必须**记一样的东西 —— 之前两边各抄一份，
        加 `step_artifacts` / `step_summaries` 时就得改两处，漏一处就是"并行时报告里没图"
        这种只在特定路径复现的怪 bug。抽出来之后只有这一份。
        """
        if res.ok and (res.summary or res.warnings):
            text = (res.summary or "；".join(res.warnings))[:1200]
            # 检索类工具（kb_search）的实际依据在 `data.evidence` 里，summary 只是一句
            # "检出几段"。只把 summary 交给收尾模型，它必然照常识编 —— 实测问住宿标准，
            # 文档写的是 600/480/380，它答成"其他城市 400"，因为压根没看见原文。
            # 这里把证据并进同一条 brief（不再多插一条，避免破坏"取最后一条"的调用方），
            # 前端步骤卡显示的仍是 summary，界面不受影响。
            ev = ""
            if isinstance(res.data, dict):
                ev = str(res.data.get("evidence") or "")
            if ev:
                text = f"{text[:500]}\n{ev[:2400]}"
            # 前面带 [s2]：收尾提示词要靠它把"这个数字来自哪一步"标出来，
            # 用户在答案里点那个小胶囊就能跳回这一步。不带编号的话模型只能编。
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
        # 每步都落一份断点：用户随时可能按停止，程序也可能被杀
        self._save_resume()

    def _drop_new_written(self, before: int, protected: set[str]) -> list[str]:
        """删掉这一步新写、又没有成功步骤认领的产物。

        分类目录有多层，旧版“只扫产物目录第一层”的 `attempts` 看不到
        `output/docs/pptx/x.pptx`；这里直接按 `ToolContext.written` 记账，
        更准，也不会误删用户原有文件（`output_path` 只记新建文件）。
        """
        dropped: list[str] = []
        for p in list(self.ctx.written[before:]):
            try:
                rel = self.ctx.sandbox.rel(p)
                if p.name in protected or rel in protected:
                    continue
                if p.is_file():
                    p.unlink()
                    dropped.append(rel)
                    self.ctx.written.remove(p)
            except (OSError, ValueError):
                continue
        return dropped

    def run_batch(self, idxs: list[int]) -> int | None:
        """并行跑一批步骤。返回 None = 全部成功；否则返回第一个失败步的下标。

        事件刻意分成「批前统一发 step_start / 批后统一发 step_end」：
        让每个线程自己 emit 的话，几个线程会把 start/end 交错刷出来，界面上的
        步骤卡来回跳；而且 `RunSession.emit` 里 `seq += 1` 不是原子的 —— 并发进
        会丢事件（runtime.emit 里加锁解决序号，这里再保证顺序不乱）。

        顺带量一下"并行到底省了多少"：批的实际墙钟 vs 各步耗时之和。
        演示时这句话比讲原理有用得多（"3 步本来要 12 秒，同时做完只用 4 秒"）。
        """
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

        out: dict[int, SubResult | None] = {}
        batch_t0 = time.time()
        files_before = attempts.snapshot(self.out_dir)
        written_before = len(self.ctx.written)

        def one(j: int, agent: str) -> tuple[int, SubResult | None]:
            st = self.steps[j]
            if getattr(self.session, "remote_run", False):
                from .remote_policy import LEASE
                self.ctx.allow_write = LEASE.active()
            try:
                return j, run_sub_step(
                    self.new_sub_llm(), st, self.ctx, self.registry, self.cfg, agent,
                    hints=[b[:300] for b in self.step_briefs[-6:]],
                    cancel=self.session.cancelled.is_set,
                )
            except Exception as e:      # noqa: BLE001 —— 一个从 AI 崩了不能带走整轮
                log.exc("[subagent]", e, note=f"步骤 {st.id}（{st.tool}）")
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
                      "duration_ms": 0, "summary": "从 AI 内部出错",
                      "result": ToolResult(ok=False, error_code="SUBAGENT_ERROR",
                                           error="从 AI 内部出错").trace_dict(),
                      "parallel": True})
                if first_bad is None:
                    first_bad = j
                continue

            res = r.result
            if res.frame is not None:
                self.ctx.data_store[st.id] = res.frame
            st.status = "done" if res.ok else "failed"
            self.executed += 1
            # 与串行自救一致：实际换过的工具/参数写回 Step，供 plan/manifest/
            # board 和后续重规划使用。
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

        # 批里有失败：清掉"这批新出现、又不属于任何成功步骤"的文件
        if first_bad is not None:
            touched = attempts.touched(files_before, attempts.snapshot(self.out_dir))
            dropped = attempts.discard(
                self.out_dir, [n for n in touched if n not in claimed])
            dropped += self._drop_new_written(written_before, claimed)
            if dropped:
                attempts.purge(self.session.artifacts, self.ctx.step_artifacts, dropped)
                self.emit({"type": "notice", "level": "info",
                           "message": f"这一批里有步骤没做成，已清掉没被认领的 "
                                      f"{len(dropped)} 个半成品："
                                      f"{'、'.join(dropped[:3])}"
                                      + ("…" if len(dropped) > 3 else "")})

        # 只记这批的真实墙钟。不拿 sum(duration) 去减 —— 见上面 par_wall_ms 的注释。
        self.par_batches += 1
        self.par_steps += len(idxs)
        self.par_wall_ms += int((time.time() - batch_t0) * 1000)
        return first_bad

    def _missing_escalate(self, step, result) -> str | None:
        """缺必填参数时：该问用户就返回问句，不该问就返回 None（交给重规划）。

        判据是确定性的 —— 同一个「工具+字段」**第二次**还缺才算真缺。
        第一次先让模型补，因为它可能只是漏写，也可能该先 list_dir 探一下：
        「这些合同转成 pdf」严格说没给路径，但目录里就那批文件，探一下就有。
        """
        if result.error_code != "MISSING_ARGS" or not result.notes:
            return None
        key = f"{step.tool}:{','.join(result.notes)}"
        self._missing_seen[key] = self._missing_seen.get(key, 0) + 1
        escalate = self._missing_seen[key] >= 2
        # 这条记录是「澄清判定该不该更主动」的唯一真实依据：
        # 同一个字段老是要补第二次，说明模型在第一次就该追问。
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
        """把「缺哪几个参数」翻成一句人话。描述取自工具的参数模型，不让模型编。"""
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

    def _run_steps(self) -> None:
        """执行阶段：逐步（或成批）调工具，直到跑完 / 失败 / 被停止。

        这是整轮里唯一会改 `status` 和 `message` 的地方 —— 规划阶段只管"能不能开始"，
        收尾阶段只负责"怎么讲结果"。分开之后，"哪条分支把 status 留在了 done"
        只要看这一个函数就够了。
        """

        while self.idx < len(self.steps):
            # 跳过已经完成的步骤：并行批里一步失败时，同批里**已经成功**的
            # 兄弟步骤还留在 idx 之后；不跳过会把它们原样再执行一遍。
            while self.idx < len(self.steps) and self.steps[self.idx].status == "done":
                self.idx += 1
            if self.idx >= len(self.steps):
                break
            if self.session.cancelled.is_set():
                self.status = "cancelled"
                self.message = "已按你的要求停止本次运行"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break
            # 续跑时已完成的步骤不算本轮预算，否则一个 15 步的计划续跑会
            # 刚开跑就撞上 MAX_STEPS 上限。
            if self.executed - self._resume_credit >= self.cfg.max_steps:
                self.status = "aborted"
                self.message = f"已执行 {self.executed} 步，达到上限 MAX_STEPS={self.cfg.max_steps}，强制停止"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break

            # 墙钟 / 金额闸门（0 = 不限）；和 orchestrator 保持同一套语义。
            over = self._over_budget()
            if over:
                self.status = "aborted"
                self.message = over
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break

            # ── 多智能体：能同时跑的步骤交给多个从 AI 并行做（2026-10-31）──
            # 只在"这一批 ≥2 步、且每一步都标了 parallel、依赖都已就绪"时才走这条路。
            # 批里有任何一步失败，就把失败的步骤**交回单步路径重跑** —— 重规划、
            # 缺输入、联网降级那些分支全都不用在这里复制一份，行为与串行时完全一致。
            # 联网步骤要同时满足两条才能同批：本次运行已经授权过（`ctx.network_allowed`，
            # 由第一个联网步骤的单步执行换来），且用户打开了 PARALLEL_NET。
            # 默认不开：几个请求同时打到 12306 有风控风险，演示时被封不合算。
            net_ok = bool(self.ctx.network_allowed and getattr(self.cfg, "parallel_net", False))
            batch = pick_parallel_batch(self.steps, self.idx, self.done_ids, self.cfg, self.registry, net_ok)
            if len(batch) > 1:
                self.emit({"type": "parallel_start", "steps": [self.steps[j].id for j in batch],
                      "count": len(batch)})
                bad = self.run_batch(batch)
                if bad is None:
                    self.idx = batch[-1] + 1
                    continue
                for j in batch:
                    if self.steps[j].status == "failed":
                        self.steps[j].status = "pending"
                        # 重跑时**强制单步**（2026-10-31）：这个 parallel 标记已经用掉了，
                        # 再按并行跑一次只会重复同样的失败、白烧步数与额度。
                        # 单步路径会走原来的重规划，那才是能救它的路径。
                        # 清 parallel 只对普通工具有效，`spawn_task` 不看它 ——
                        # 所以还要打 `retry_solo`，两者一起才能保证"失败一次就不再成批"。
                        self.steps[j].parallel = False
                        self.steps[j].retry_solo = True
                self.idx = bad
                continue

            step: Step = self.steps[self.idx]
            step.status = "running"
            self.emit(
                {
                    "type": "step_start",
                    "step_id": step.id,
                    "title": step.title,
                    "tool": step.tool,
                    "args": step.args,
                    "index": self.idx,
                    "total": len(self.steps),
                }
            )
            # 联网工具：先拿授权，拿不到就不执行这一步
            if self.registry.is_network(step.tool):
                if not _ensure_network(self.session, self.cfg, self.registry, step, self.emit):
                    denied = ToolResult(
                        ok=False, error_code="USER_REJECTED",
                        error="用户未允许联网，这一步没有执行",
                    )
                    step.status = "failed"
                    self.emit({"type": "step_end", "step_id": step.id, "status": "failed",
                          "duration_ms": 0, "summary": "已取消：未获得联网授权",
                          "result": denied.trace_dict()})
                    self.status = "aborted"
                    self.message = "你拒绝了联网访问，任务已停下。想继续的话告诉我一声，我重新跑。"
                    break
                self.ctx.network_allowed = True

            # 远程租约可能在这轮跑到一半时过期：每一步都重新看一次，
            # 不能沿用运行开始时的快照（否则开一次 30 分钟能写一整晚）。
            if getattr(self.session, "remote_run", False):
                from .remote_policy import LEASE

                self.ctx.allow_write = LEASE.active()
            t0 = time.time()
            files_before = attempts.snapshot(self.out_dir)
            written_before = len(self.ctx.written)
            result = self.registry.call(step.tool, step.args, self.ctx)
            cost = int((time.time() - t0) * 1000)
            self.executed += 1

            # 失败尝试写出的半成品：清掉，别让它们躺在产物目录里冒充"已完成"
            # （不在 session.artifacts 里，界面看不见，但真占着地方、也会误导验收）。
            if not result.ok:
                touched = attempts.touched(files_before, attempts.snapshot(self.out_dir))
                dropped = attempts.discard(self.out_dir, touched)
                protected = attempts.basenames(
                    [a.get("path", "") for a in self.session.artifacts]
                    + list(result.artifacts or []))
                dropped += self._drop_new_written(written_before, protected)
                if dropped:
                    # 文件删了，产物清单也得跟着清：失败步可能先上报过它
                    result.artifacts = attempts.without(result.artifacts, dropped)
                    attempts.purge(self.session.artifacts, self.ctx.step_artifacts, dropped)
                    self.emit({"type": "notice", "level": "info",
                               "message": f"第 {step.id} 步没做成，已清掉它写出的 "
                                          f"{len(dropped)} 个半成品："
                                          f"{'、'.join(dropped[:3])}"
                                          + ("…" if len(dropped) > 3 else "")})

            if result.frame is not None:
                self.ctx.data_store[step.id] = result.frame
            step.status = "done" if result.ok else "failed"

            self.emit(
                {
                    "type": "step_end",
                    "step_id": step.id,
                    "status": step.status,
                    "duration_ms": cost,
                    "summary": result.summary,
                    "result": result.trace_dict(),
                }
            )
            self.record_step(step, result, step.tool, step.args)

            # 停止请求也要在这里拦一次：否则"覆盖确认被拒绝 → 触发重规划"会再发一次
            # 模型请求，用户点了停止却又多等一分钟，观感上就是"根本没停"。
            if self.session.cancelled.is_set():
                self.status = "cancelled"
                self.message = "已按你的要求停止本次运行"
                self.emit({"type": "notice", "level": "warn", "message": self.message})
                break

            if result.error_code in INTERNAL_ERROR_CODES:
                # 程序自己的 bug（zip 长度不一致、取列越界…）：**不重规划**。
                # 重规划是让模型换个算法，它换不掉代码里的错 —— 只会白烧 30~60 秒，
                # 然后把同一个异常再撞一次。直接停，把"改哪个文件"告诉用户，
                # 界面那边收到 err 级通知会自动弹出「需要帮助 / 不用」的修错入口。
                self.status = "failed"
                self.message = (
                    f"第 {step.id} 步执行失败：{result.error}"
                )
                self.emit({"type": "notice", "level": "err", "message": self.message})
                break

            if result.error_code in NEED_INPUT_CODES:
                # 缺的是"用户的一句话"（比如旅行计划没给出发地），重规划帮不上忙。
                # 直接把问题作为回答抛回去，别让模型再猜一轮参数。
                self.emit({"type": "assistant_reply",
                      "text": result.error or "还需要你补充一点信息"})
                self.replied = True
                self.status = "done"
                self.message = "等你补充信息"
                self.need_input = True
                break

            # 缺必填参数：第一次交给模型补，同一个字段第二次还缺才问用户。
            #
            # 为什么不用模型判「用户说了没有」：实测那条路分不开 —— 说过的样本
            # p 最小 0.037，没说的最大 0.269，单一阈值必然误问（而误问用户
            # 恰恰是最伤信任的一种错）。改成确定性判据：补过一次还补不上，
            # 就是真缺。这样「模型漏填」和「用户没说」由事实而不是模型来区分。
            ask = self._missing_escalate(step, result)
            if ask:
                self.emit({"type": "assistant_reply", "text": ask})
                self.replied = True
                self.status = "done"
                self.message = "等你补充信息"
                self.need_input = True
                break

            # 失败归因。只做一件事：**perm / dep 不重规划**。
            # 这两类是环境问题（没权限、没装命令），让模型换个算法永远修不好，
            # 重规划只会白烧一次 30~60 秒的调用，然后把同一个异常再撞一遍。
            # 阈值 0.9 是防误伤的：归因错一次就白白中断用户的任务，宁可不判。
            if not result.ok:
                dx = _diagnose(result.error or "", f"工具 {step.tool}，步骤 {step.id}")
                if dx and float(dx.get("conf") or 0.0) >= 0.9:
                    label = DIAG_LABELS.get(dx.get("cat", ""), "执行失败")
                    self.emit({"type": "notice", "level": "info",
                               "message": f"第 {step.id} 步失败归类：{label}"})
                    try:
                        from . import metrics
                        metrics.note("diag", cat=dx.get("cat"),
                                     conf=dx.get("conf"),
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
                        self.emit({"type": "notice", "level": "err",
                                   "message": self.message})
                        break

            if result.needs_replan:
                # 联网步骤失败且已经搜到东西：不必再花一次模型调用去重规划。
                # 后面「整理资料」那步会自动去抓别的来源；省下的 60-80 秒比多一次重规划更值。
                if not result.ok and self.registry.is_network(step.tool) and self.ctx.web_notes:
                    self.degraded.append(f"{step.id}:{result.error_code}")
                    self.emit({"type": "notice", "level": "warn",
                          "message": f"第 {step.id} 步联网失败（{result.error_code}），"
                                     "跳过它，用已检索到的资料继续"})
                    self.idx += 1
                    continue

                reason = (
                    result.error if not result.ok else "；".join(result.warnings)
                ) or "结果不可信"

                # 报告已经产出但有小瑕疵，不值得再重规划，直接收尾
                can_replan = (
                    self.replans < self.cfg.max_replans
                    and not (step.tool in ("render_report", "create_pptx", "edit_pptx")
                         and result.ok)
                )
                if can_replan:
                    self.replans += 1
                    self.emit({"type": "notice", "level": "warn",
                          "message": f"第 {step.id} 步结果异常：{reason}，触发重规划（第 {self.replans} 次）"})
                    think = ThinkPump(self.emit, "replan", f"第 {step.id} 步结果异常，正在重新规划")
                    try:
                        # 把**所有**已完成步骤带进去：并行批里成功的兄弟步骤
                        # 可能排在失败步后面，只传前缀会让重规划误以为它们没做。
                        done_steps = [s for s in self.steps if s.status == "done"]
                        keep_ctx = [*self.steps[: self.idx + 1],
                                    *[s for s in self.steps[self.idx + 1:]
                                      if s.status == "done"]]
                        new_steps, why = self.planner.replan(
                            self.task, done_steps, step, result,
                            on_delta=think, existing=keep_ctx)
                        think.close(True)
                    except RunCancelled:
                        think.close(False)
                        self.status = "cancelled"
                        self.message = "已按你的要求停止本次运行"
                        self.emit({"type": "notice", "level": "warn",
                                   "message": self.message})
                        break
                    except Exception as e:
                        think.close(False)
                        new_steps, why = [], f"重规划本身失败：{type(e).__name__}: {e}"

                    if new_steps:
                        self.emit({"type": "replan", "reason": why,
                              "failed_step": step.id, "added": len(new_steps)})
                        # 同批里已经成功的兄弟步骤必须留在计划里：它们的
                        # 结果和产物都已经落盘，从计划里删掉会让界面少几步，
                        # 续跑快照也会漏掉它们。
                        keep_done = [s for s in self.steps[self.idx + 1:]
                                     if s.status == "done"]
                        self.steps = (self.steps[: self.idx + 1] + keep_done
                                      + new_steps)
                        self.plan.steps = self.steps
                        self.idx += 1
                        self.emit({"type": "plan", "plan": self.plan.public(), "source": "replan"})
                        continue

                    self.emit({"type": "notice", "level": "warn",
                          "message": f"重规划未给出新步骤（{why}），继续按原计划推进"})

                if not result.ok:
                    # 重规划也救不回来（或者本来就没得重规划）：别直接 break。
                    # 前面几步的成果都是好的，"我就要那份报告，少一张图没关系"是常态 ——
                    # 把选择交回用户，是这个分支存在的唯一理由。
                    pick = self._ask_step_fail(step, result)
                    if pick == "retry":
                        tries = self._retry_count.get(step.id, 0)
                        if tries < self._MAX_STEP_RETRY:
                            self._retry_count[step.id] = tries + 1
                            step.status = "pending"
                            # idx 不动 = 同一步再跑一遍；前端会看到一次新的 step_start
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

            # 记进调度器的"已完成"集合：后面标了 parallel 的步骤靠它判断依赖满足没
            if step.status == "done":
                self.done_ids.add(step.id)
            self.idx += 1

    def _usage_report(self) -> dict:
        """这一轮用了多少 token（拿不到就是 0，界面据此决定显不显示）。

        `PRICE_IN` / `PRICE_OUT` 填了才附一个金额 —— 大多数网关是包月或校内额度，
        硬把 token 换算成钱反而误导。宁可只报"用掉多少"，也不编一个价。
        """
        # 主 AI + 所有旁路实例（并行子任务/标题/收尾各自一个 LLM）。
        # 只算主 AI 的话，3 个并行子任务烧掉的 token 在界面和台账里都是 0。
        llms = [getattr(self.planner, "llm", None), *getattr(self, "_sub_llms", [])]
        seen: set[int] = set()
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
        total = prompt + comp + total_only
        out = {"prompt": prompt, "completion": comp, "total": total,
               "calls": calls, "cached": cached, "cache_write": cache_write,
               "cache_seen": cache_seen, "reasoning": reasoning,
               "breakdown": breakdown}
        pin = float(getattr(self.cfg, "price_in", 0.0) or 0.0)
        pout = float(getattr(self.cfg, "price_out", 0.0) or 0.0)
        if pin or pout:
            out["cost"] = round((prompt * pin + comp * pout) / 1_000_000, 4)
        return out

    def _over_budget(self) -> str:
        """墙钟 / 金额闸门；0 = 不限。返回停止原因，没超就空串。"""
        wall = float(getattr(self.cfg, "max_wall_s", 0) or 0)
        if wall > 0:
            spent = time.time() - self.started
            if spent >= wall:
                return (f"这一轮已经跑了 {spent:.0f} 秒，达到上限 "
                        f"MAX_WALL_S={wall:.0f} 秒，已停在当前进度；说「继续」可以接着做。")
        cap = float(getattr(self.cfg, "max_cost", 0) or 0)
        if cap > 0:
            try:
                cost = float((self._usage_report() or {}).get("cost") or 0.0)
            except Exception:  # noqa: BLE001
                cost = 0.0
            if cost >= cap:
                return (f"这一轮已经花掉约 ¥{cost:.2f}，达到上限 "
                        f"MAX_COST={cap:.2f}，已停在当前进度；说「继续」可以接着做。")
        return ""

    def _finish(self) -> None:
        # 只有这三个要跨阶段带出去：收尾会改判状态、补一句 message、标"已回复"。
        # 其余（a/b/r/text/node_id）都是这个函数自己的临时变量，别污染外层。
        # 兜底：取消可能落在"重规划 / 收尾汇总"这类模型调用里（同步请求无法中断），
        # 那几处只能等它返回。结束时统一改判，别让界面把它显示成"任务完成"。
        if self.session.cancelled.is_set() and self.status in ("done", "aborted"):
            self.status = "cancelled"
            self.message = "已按你的要求停止本次运行"

        # 关掉原件保护（读区/写区重叠时才开），拿到这一轮改过的原有文件
        modified = self.sandbox.end_run()

        # 只说事实："几批、几步、用了多久"。不吹"省了多少秒" —— 并发场景下这个数字
        # 算不准（见 par_wall_ms 的注释），报出来反而经不起追问。
        if self.par_batches:
            self.emit({"type": "notice", "level": "info",
                  "message": f"{self.par_batches} 批共 {self.par_steps} 步同时执行，"
                             f"这些批一共用了 {self.par_wall_ms / 1000:.1f} 秒"})

        # 落盘最终计划，便于事后复盘
        self._save_plan(self.plan)

        artifacts = []
        for a in self.session.artifacts:
            # 虚拟路径（output/<run_id>/x.html）→ 真实路径，再用它量大小
            try:
                p = self.sandbox.real(a["path"])
            except Exception:  # noqa: BLE001
                continue
            if p.exists():
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0        # 刚好被别的进程清掉/独占：量不到就不量，别让整轮变 error
                artifacts.append(
                    {"path": a["path"], "step": a["step"], "name": p.name,
                     "kind": KIND_MAP.get(p.suffix.lower(), "file"),
                     "bytes": size}
                )

        # 【已删除】"没有 html 成品就判失败"——那是报表生成器的逻辑。
        # agent 的交付物由任务决定：可能是一份报告，也可能就是一段结论。
        # 现在交付物还多了 Word/PDF/Excel，所以"有没有成品"按这几种算。
        has_report = any(x["kind"] in DELIVERABLE_KINDS for x in artifacts)

        # 结论自检：sanity（数字/结构）+ accept（交付验收）合并成一份；
        # 前端只有一张“自检”卡片，分两次发会互相覆盖。
        from . import accept as _accept
        from . import sanity as _sanity
        sanity: dict = {"ok": True, "checks": [], "text": ""}
        for _name, _fn in (("sanity", lambda: _sanity.check(self)),
                           ("accept", lambda: _accept.check(self))):
            try:
                got = _fn() or {}
            except Exception as exc:  # noqa: BLE001 — 检查挂了不能把一轮任务带下水
                log.exc(f"[{_name}]", exc)
                continue
            checks = list(got.get("checks") or [])
            if not checks:
                continue
            sanity["checks"] += checks
            sanity["ok"] = bool(sanity["ok"] and got.get("ok"))
            text = str(got.get("text") or "")
            if text:
                sanity["text"] = (f"{sanity['text']}；{text}" if sanity["text"] else text)
        if sanity.get("checks"):
            self.emit({"type": "sanity", "data": sanity})

        # 脱敏这层用户看不见，不说一声就等于没做
        try:
            from . import redact as _redact

            n_red = _redact.hits() - int(getattr(self, "_redact0", 0))
            if n_red > 0:
                self.emit({"type": "notice", "level": "info",
                           "message": f"本次有 {n_red} 处手机号 / 身份证 / 银行卡 / 邮箱 / "
                                      f"敏感词换成代号后才发给模型，回答里已经还原。"})
        except Exception as exc:  # noqa: BLE001
            log.exc("[redact]", exc)

        # 任务契约：定时起的会话，跑完按它自己的验收标准判一次"算不算数"。
        # 只有执行器同时知道 artifacts 和自检结果，所以判在这里，不放在调度线程里猜。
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
                # 联网检索过东西：把资料汇总成一段能直接读的回答。
                # Plan 是执行前定好的，模型写报告时还没看到搜索结果，让它凭空写就是鼓励编造；
                # 所以检索完成后单独做一次"基于资料作答"。
                self.emit({"type": "notice", "level": "info", "message": "正在整理检索到的资料…"})
                try:
                    answer = self.planner.synthesize_web(self.task, self.ctx.web_notes)
                except Exception:
                    answer = ""

                # 只看摘要时，模型往往只能诚实地说"资料不足"。这时候不该把"查不到"丢给用户，
                # 而是自己打开排名靠前的原文再答一次 —— 规划阶段是看不到搜索结果的，
                # 这个补抓动作只能放在这里，不能指望模型提前规划出来。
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
                        try:
                            better = self.planner.synthesize_web(self.task, self.ctx.web_notes)
                        except Exception:
                            better = ""
                        if better:
                            answer = better
                    else:
                        self.emit({"type": "notice", "level": "warn",
                              "message": "原文都打不开（反爬或网络限制），下面的回答只基于搜索摘要"})
            else:
                # 没有文件产出的一般任务：把各步结果汇总成一段结论，而不是只说"任务完成"
                if self.cfg.mock:
                    lines = [b for b in self.step_briefs if b]
                    answer = ("已完成，结果如下：\n" + "\n".join(f"- {l}" for l in lines)) if lines else ""
                elif (getattr(self.cfg, "summary_mode", "model") or "model").lower() == "brief":
                    # 用户选择"别为收尾再叫一次模型"：直接把最后一步的结论交出去。
                    # 语气不如模型写的顺，但省 6~17 秒 —— 纯查询类任务这样更划算。
                    answer = self.step_summaries[-1].strip() if self.step_summaries else ""
                else:
                    self.emit({"type": "notice", "level": "info", "message": "正在汇总执行结果…"})
                    try:
                        answer = self.planner.summarize_run(
                            self.task, self.step_briefs,
                            sanity=_sanity_block(sanity))
                    except Exception:
                        answer = ""
                    if not answer and self.step_summaries:
                        # 模型给不出收尾（超时，或预算被思考吃光）时，至少把最后一步的结论
                        # 交出去 —— 让用户看完一屏步骤条却一个字都没有，比说得糙更糟。
                        answer = self.step_summaries[-1].strip()
            if self.session.cancelled.is_set() and self.status == "done":
                # 收尾模型调用期间用户点了停止：现在回来了，改判为已停止，
                # 不把"任务完成"和收尾回答发给界面。
                self.status = "cancelled"
                self.message = "已按你的要求停止本次运行"
                answer = ""
            if answer:
                self.emit({"type": "assistant_reply", "text": answer})
                self.replied = True
                self.message = self.message or "任务完成"

        # 有成品但一句话都没说：用户看到的只有步骤条和一个文件，不知道做完了没。
        # 这里补一句"做了什么 + 关键结果"（用最后一步的摘要，不再多花一次模型调用）。
        if self.status == "done" and artifacts and not self.replied:
            # 只有一句导语的位置，别把 1200 字的工具清单整段贴到对话里。
            # 执行记录现在以 `[s5]` 开头（给模型引用用），这里要摘掉，否则用户看到
            # 一句莫名其妙的"[s5] 生成了报告"。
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

        # 跳过的那几步必须说出来：否则界面上一片"任务完成"，用户以为全都做完了
        if self.status == "done" and self.skipped:
            self.message = ((self.message or "任务完成")
                            + f"；第 {'、'.join(self.skipped)} 步按你的选择跳过了")

        # 假设账本（2026-11-23）：规划提示词对两条架构都要求写 assumptions，
        # 收尾也必须都声明出来 —— 否则 classic 用户永远看不到"按什么理解做的"。
        if self.status == "done" and getattr(self.plan, "kind", "") == "task":
            says = "；".join(
                str(x).strip() for x in (getattr(self.plan, "assumptions", None) or [])[:3]
                if str(x).strip())
            if says:
                self.message = f"{self.message or '任务完成'}；按这些理解做的：{says}"

        # 读区/写区重叠时动过原件：说清改了几个、怎么还原
        if self.status == "done" and modified:
            self.message = (f"{self.message or '任务完成'}；"
                            f"改动了 {len(modified)} 个原有文件"
                            "（原件已备份，在左侧「运行记录」里点「还原」可恢复）")

        # 证据标记只对"刚跑完的这一屏"有意义：存进会话时清掉。
        # 旧会话再打开时步骤卡已经没了，留着 [[ev:s2]] 只会显示成乱码。
        turn_reply = evidence.strip(self.answer_text or self.plan.reply or self.message)

        # 断点：跑完就把快照删掉（下次「继续」不该再回到这轮）；没跑完就留一份，
        # 并在会话那一轮里存一份轻量指针 —— 下一句「继续」靠它接着做。
        pending: dict = {}
        if self.plan.kind == "task":
            if self.status == "done":
                resume.clear(self.run_dir)
            else:
                pending = resume.digest(self._save_resume())

        node_id = _remember_turn(self.conversation, self.session.run_id, self.task, self.plan.kind, self.status,
                                 turn_reply, self.turn_facts, artifacts, pending=pending,
                                 parent=self.home_node)

        usage = self._usage_report()
        # 累加到会话本身：左侧列表要显示"这段一共用了多少"，
        # 每次画列表都去扫一遍 usage.jsonl 太贵，也存在会话这一格里最省。
        conv_tokens = 0
        try:
            if self.conversation is not None:
                conv_tokens = self.conversation.add_tokens(int(usage.get("total") or 0))
                self.conversation.save()
        except Exception:  # noqa: BLE001
            conv_tokens = 0
        # 记进用量台账：界面上只有"这一轮"，而"这段会话 / 这周用了多少"要靠它。
        # 写失败一律吞掉 —— 统计不该把一轮跑完的任务搞挂。
        try:
            from . import usage as usage_log

            usage_log.record(self.run_id, self.cfg.model, usage, status=self.status,
                             conv_id=getattr(self.conversation, "id", "") or "",
                             source=getattr(self.conversation, "source", "") or "")
        except Exception:  # noqa: BLE001
            pass
        finished = {
            "type": "run_finished",
            "run_id": self.run_id,
            # 这一轮挂在哪一节下面。界面上的「编辑这句重发」要靠它回到父节点
            # 重新开一支，否则只能从当前 head 长出去，等于接在答案后面。
            "parent": self.home_node,
            "status": self.status,
            "usage": usage,
            "conv_tokens": conv_tokens,
            # 底部那个圆环要用：这一轮跑完后，这段对话占窗口多少。
            # 和 GET /api/conversation 走同一个函数，否则两处算出来的百分比不一样：
            # 这里以前只数对话、不加工具定义，跑完圆环会突然从 11% 掉回 0.2%。
            "context": context_info(self.cfg, self.conversation),
            "kind": self.plan.kind,
            "node_id": node_id,
            "message": self.message or ("任务完成" if self.status == "done" else ""),
            "duration_ms": int((time.time() - self.started) * 1000),
            "artifacts": artifacts,
            "replans": self.replans,
            "steps": self.executed,
            # 读区/写区重叠时改过的原有文件（含备份位置）
            "modified_originals": modified,
            # 没做完时带上断点摘要：界面用它在提示里说"说「继续」就能接着做"
            "resume": pending,
        }
        # 底账：输入文件指纹 + 每步状态 + 产物哈希。
        # 放在 write_meta 之前，这样状态已经是最终值；写失败只记日志 ——
        # 底账是附加价值，不能因为它把一轮跑完的任务判成 error。
        try:
            from . import manifest as _manifest

            _manifest.write(self.run_dir, _manifest.build(self))
        except Exception as exc:  # noqa: BLE001
            log.exc("[manifest]", exc)

        # 收尾：把状态从 running 改成最终状态（这一条记录是从运行一开始就在的）
        self.write_meta(
            status=finished["status"],
            kind=self.plan.kind,
            message=finished["message"],
            duration_ms=finished["duration_ms"],
            replans=self.replans,
            steps=self.executed,
            modified_originals=modified,
            artifacts=artifacts,
            usage=usage,
            finished_at=_now(),
        )

        self._finished_emitted = True
        self.emit(finished)
        self.session.finish()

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
