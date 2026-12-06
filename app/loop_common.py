"""两套手写主循环共享的辅助函数与常量。

这里只放模块级工具（流式思考、等待提示、并行选择、网络授权、会话记忆等）；
真正的 `run_agent` / `_Run` / `Orchestrator` 分别在
`app/executor_loop.py` 与 `app/orchestrator_loop.py`。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

from .config import Config, apply_network
from .registry import ToolRegistry
from .runtime import RunSession
from .schemas import KIND_MAP, Step  # noqa: F401  KIND_MAP 由主循环再导出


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
# api/data 那边的 _OUT_KIND 与这里各抄一份、已漂移）。主循环统一从本模块
# import KIND_MAP，不再各自抄一份。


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
    target = str(args.get("query") or args.get("url") or "").strip()
    # trace 里也留一条：否则事后复盘会看到"卡在某一步"，不知道当时在等人点授权
    emit({"type": "notice", "level": "info",
          "message": f"正在征求你的联网许可：{target[:120]}"})
    choice = session.ask_choice(
        {"kind": "network", "tool": step.tool, "target": target[:300]},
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
