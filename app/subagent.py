"""从 AI：把「一个步骤」当成独立任务来跑。

为什么需要它（2026-10-31 用户要求的多智能体）：

主 AI 规划出的步骤里，有些彼此完全不相干 —— "分别查三个城市的天气"
"分别统计三张不同的表"。串行跑是纯浪费；而直接开线程调工具，只是"并发调工具"：
参数写错就整步失败，主 AI 还得停下来重规划，并行省下的时间又还回去了。

所以每个并行步骤交给一个**从 AI**：

  1. 先按主计划给的 `tool + args` 执行 —— 主 AI 的判断是主证据，不该被推翻；
  2. 结果错了（列名不对、文件找不到、类型不对…），把**它看到的错误 + 可用工具清单
     + 这一步的目标 + 前面已完成的事实**交给模型，让它重新决定「换哪个工具、参数怎么改」，
     再试一次（次数由 `SUB_RETRIES` 控制，默认 1）；
  3. 不论成败都返回结构化结果 + 一句"它做了什么"，主 AI 收尾时能看到。

**额度**：正常路径（一次就对）不额外花任何请求，只有出错才问一次模型。
**凭据**：从 AI 可以用另一把 Key / 另一个模型（`SUB_API_KEY` 等），留空就继承主 AI。
"""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .config import Config
from .llm import LLM, TIMEOUT, LLMError, call_with_timeout
from .registry import ToolContext, ToolRegistry
from .schemas import Step, ToolResult

# 这些错误码说明"改改参数/换个工具还有救"，值得让从 AI 想一想。
# 其余（USER_REJECTED / NET_DENIED / NET_BLOCKED / SANDBOX_VIOLATION）想了也没用：
# 用户不同意、地址被策略挡下，重试只会再被拒一次，白花时间。
_FIXABLE = frozenset({
    "BAD_ARGS", "BAD_COLUMN", "NOT_NUMERIC", "NOT_FOUND",
    "UNSUPPORTED", "EMPTY_DATA", "EMPTY_RESULT", "UNKNOWN_TOOL",
})

# 工具清单太长会挤掉真正有用的信息（错误本身）。给个上限，超了就截断。
_SPEC_LIMIT = 6000

SUB_SYSTEM = """你是 LAser 的**从 AI**。主 AI 把整个任务拆成了若干步骤，其中一个分给你，
但主 AI 给的做法失败了。请你判断该怎么改。

只输出一个 JSON 对象，不要任何解释：
{"tool":"工具名","args":{...},"why":"一句话说明为什么这样改"}

想不出更好的做法时输出：
{"give_up":true,"why":"为什么这条路走不通"}

改的时候守住这几条：
- 只能用【可用工具】里列出的工具，参数必须符合它的 schema（不确定的参数宁可省略）；
- data/ 是只读区、output/ 是可写区；要写文件一律写 output/ 下的**新**文件名；
- 需要前面步骤的数据时用 `"source":"s1"` 这种写法，不要自己编造数据；
- 列名不存在就先用 profile_data / read_table 看清有哪些列，别硬猜列名；
- 把同一个调用原样再发一次不算修正，不要这么做。"""


@dataclass
class SubResult:
    """一个从 AI 干完一步的结果。"""

    result: ToolResult
    tool: str                    # 实际用的工具（可能被从 AI 改过）
    args: dict[str, Any]
    agent: str                   # 从 AI 的编号，如 sub-2
    attempts: int
    fixed: bool                  # 是否被从 AI 纠正过
    duration_ms: int
    note: str = ""               # 给人看的一句话（"改了做法：xxx"）

    @property
    def ok(self) -> bool:
        return bool(self.result.ok)


def sub_config(cfg: Config) -> Config:
    """从 AI 用的配置：凭据换掉，其余（沙箱、上限、超时）与主 AI 完全一致。

    `fallback_api_key` 必须清空：`key()` 的逻辑是"自己的优先，没填退到备用"，
    不清的话 SUB_API_KEY 没填时会走主 AI 的备用 Key，看起来正常、实则是另一把。
    """
    key, base, model = cfg.sub_credentials()
    extra = {}
    # SUB_MODEL 换成另一条模型时，窗口不能沿用主模型的：deepseek 128K →
    # gemini 1M 会让圆环和压缩阈值全算错。只有明确另配了模型才重算；
    # 留空 = 继承主模型，继续用主配置已经解析好的窗口。
    if (getattr(cfg, "sub_model", "") or "").strip():
        from .context_window import resolve_limit

        extra["context_window"] = resolve_limit(
            0, model, getattr(cfg, "context_window", 0))[0]
    return replace(cfg, api_key=key, fallback_api_key="", base_url=base,
                   model=model, **extra)


def _refresh_write(ctx: ToolContext) -> bool:
    """子任务/批量开始前重新确认写入租约。

    运行开始时 `ctx.allow_write` 只是快照；远程用户可能在跑的过程中才点
    「开启 30 分钟临时写入」。子任务在后台跑，不能一直拿着过期值 ——
    开跑前再问一次租约；本地运行本来就是 True，不产生额外开销。
    """
    try:
        from .remote_policy import LEASE

        if getattr(ctx, "remote", False):
            # 远程运行必须双向同步：租约过期后要立刻收回写权限。
            ctx.allow_write = LEASE.active()
        elif not getattr(ctx, "allow_write", True) and LEASE.active():
            ctx.allow_write = True
    except Exception:  # noqa: BLE001 —— 远程模块不可用就保持原值
        pass
    return bool(getattr(ctx, "allow_write", False))


def _brief(step: Step, tool: str, args: dict[str, Any], hints: list[str] | None) -> str:
    parts = [
        f"【这一步要做什么】{step.title or tool}",
        f"【主 AI 原本的做法】{step.tool}  参数 {json.dumps(step.args, ensure_ascii=False)}",
    ]
    if (tool, args) != (step.tool, step.args):
        parts.append(f"【上一次改成了】{tool}  参数 {json.dumps(args, ensure_ascii=False)}")
    if hints:
        parts.append("【前面几步已经完成】\n" + "\n".join(f"- {h}" for h in hints[:8]))
    return "\n".join(parts)


def _ask(
    llm: LLM,
    step: Step,
    tool: str,
    args: dict[str, Any],
    result: ToolResult,
    registry: ToolRegistry,
    hints: list[str] | None,
    only: set[str] | None = None,
) -> dict[str, Any] | None:
    """问模型"这一步该怎么改"。返回 {"tool","args","why"} 或 None（放弃/问不通）。

    `only`：候选工具集。**给它就只在里面挑** —— 调用方（比如 Orchestrator 的串行
    自救）可能有自己的一套闸门（联网要授权、交互工具要确认、spawn 要开关），
    把不该出现的工具从清单里去掉，比等模型挑完再拒绝省一次调用。
    不传 = 全量（与原来的行为完全一致）。
    """
    # 注意区分 None 与空集：None = 不限定（老行为）；空集 = 一个候选都没有，
    # 直接放弃 —— 原来的 `if only` 会把空集当成"没传"，反而放全量清单进去。
    names = set(registry.names()) if only is None else set(only)
    if not names:
        return None
    # 不传 `only` 时保持原来的调用形态（`spec_text()`）：测试替身和外部实现的
    # 签名可能只认无参调用，没必要为了一个可选参数把它们全改一遍。
    try:
        spec = registry.spec_text(only=names) if only else registry.spec_text()
    except TypeError:
        # 老测试替身只实现无参 spec_text；候选集仍在后面的 tool_name 校验里。
        spec = registry.spec_text()
    if len(spec) > _SPEC_LIMIT:
        spec = spec[:_SPEC_LIMIT] + "\n…（工具清单过长，已截断）"
    user = "\n\n".join([
        _brief(step, tool, args, hints),
        f"【失败原因】{result.error_code or 'ERROR'}  {result.error or result.summary or '（没有更多信息）'}",
        f"【可用工具】\n{spec}",
        "请给出修正后的调用。",
    ])
    try:
        # retries=1：从 AI 是并行跑的一环，卡住比失败更糟 —— 宁可这一次交回失败，
        # 让主 AI 的重规划接手。
        # 自救不能等满 LLM_TIMEOUT（默认 900 秒）；给一个短上限，失败就交回
        # 主流程重规划，避免一个失败步拖住整批并行。
        raw = llm.chat_json(SUB_SYSTEM, user, retries=1, timeout=45)
    except LLMError:
        return None
    except Exception:  # noqa: BLE001 —— 从 AI 出任何问题都不该把主流程带崩
        return None
    if not isinstance(raw, dict) or raw.get("give_up"):
        return None
    tool_name = str(raw.get("tool") or "").strip()
    call_args = raw.get("args")
    if not tool_name or tool_name not in names or not isinstance(call_args, dict):
        return None
    return {"tool": tool_name, "args": call_args, "why": str(raw.get("why") or "")[:160]}


def run_step(
    llm: LLM,
    step: Step,
    ctx: ToolContext,
    registry: ToolRegistry,
    cfg: Config,
    agent_id: str,
    hints: list[str] | None = None,
    cancel: Callable[[], bool] | None = None,
    only: set[str] | None = None,
) -> SubResult:
    """让一个从 AI 把 `step` 跑完（必要时自我纠错）。不抛异常。"""
    started = time.time()
    tool, args = step.tool, dict(step.args or {})
    attempts = 0
    fixed = False
    note = ""
    _refresh_write(ctx)
    # 默认只允许"非 spawn / 非联网 / 非要确认"的工具；批内自救不能绕过
    # 主循环的授权和确认槽位。
    allowed = fixable_tools(registry) if only is None else set(only)

    result = registry.call(tool, args, ctx)
    attempts += 1

    budget = max(0, int(getattr(cfg, "sub_retries", 0) or 0))
    while (not result.ok) and attempts <= budget:
        if cancel is not None and cancel():
            break
        if (result.error_code or "") not in _FIXABLE:
            break
        if getattr(cfg, "mock", False):
            break                      # 离线模式不该发真请求
        choice = _ask(llm, step, tool, args, result, registry, hints, only=allowed)
        if not choice:
            break
        new_tool, new_args = choice["tool"], choice["args"]
        if new_tool == tool and new_args == args:
            break                      # 原样重试不算修正
        tool, args = new_tool, new_args
        fixed = True
        result = registry.call(tool, args, ctx)
        attempts += 1
        why = choice.get("why") or ""
        note = f"改了做法：改用 {tool}" + (f"（{why}）" if why else "")

    if fixed and not result.ok:
        note += "；仍然没成功"

    return SubResult(
        result=result,
        tool=tool,
        args=args,
        agent=agent_id,
        attempts=attempts,
        fixed=fixed,
        duration_ms=int((time.time() - started) * 1000),
        note=note,
    )


# ─────────────────────────────────────────────────────────────
# 子智能体：把"一整件事"交出去
#
# 和上面的 `run_step` 不是一回事，别混：
#   run_step      主 AI 已经把 tool + args 想好了，从 AI 只执行 + 纠错（**不调模型**）
#   run_sub_task  主 AI 只给"要什么"，子 AI 自己规划、自己调工具、自己总结（**调模型**）
#
# 只有后者能让**模型调用**并行起来 —— 这是唯一能真正压掉时间的地方：
# 实测 3 个模型调用并行 29.5s → 6.1s（0.21x），而单纯并行工具只有 -22%。
# ─────────────────────────────────────────────────────────────

# 子智能体优先用这几个。**清单越长模型越犹豫** —— 实测给 12 个工具时，
# 模型会把几千个 token 全花在"该用哪个工具"上（单次 213 秒、输出 0 字）。
_SUB_PREFERRED = (
    "list_dir", "read_table", "aggregate", "profile_data",
    "make_chart", "render_report",
)


def fixable_tools(registry: ToolRegistry) -> set[str]:
    """自救允许换上的工具：排除 spawn/联网/要确认，避免绕过主循环的授权。"""
    return {n for n in registry.names()
            if n != "spawn_task"
            and not registry.is_network(n)
            and not registry.is_interactive(n)}


def sub_tools(registry: ToolRegistry) -> list[str]:
    """子智能体能用哪些工具。

    三条硬排除，每条都是踩过的：
      · `spawn_task` —— 不许再派活，否则一路递归下去没有底；
      · 联网 —— 要用户逐个点确认，子智能体在后台等不到，会一直挂到超时；
      · 要确认的（覆盖写、造工具）—— 同上，确认槽位只有一个。

    在此之上只留常用的一批（见 `_SUB_PREFERRED`）：清单太长会让模型把预算
    全烧在挑工具上。常用的一批都不在（比如技能全关）才退回全量。
    """
    avail = [n for n in registry.names()
             if n != "spawn_task"
             and not registry.is_network(n)
             and not registry.is_interactive(n)]
    picked = [n for n in _SUB_PREFERRED if n in avail]
    return picked or avail


# 超时熔断：实现搬到了 `app.llm`，这里保留旧名字（用例和调用点都按旧名找）。
# 规划、子任务、总结都靠它兜住"模型一直想下去"的情况。
_call_with_timeout = call_with_timeout
_TIMEOUT = TIMEOUT
_CANCELLED = object()


def _call_with_cancel(fn, timeout: float, cancel: Callable[[], bool] | None):
    """可被取消信号打断的模型调用。

    `call_with_timeout` 只认超时；子任务在后台线程里等模型时，用户点「停止」
    要等到这次模型返回才生效（最长 SUB_TIMEOUT=75 秒）。这里保留同样的
    daemon-thread 语义，但每 0.2 秒看一眼取消信号：取消就立刻返回 `_CANCELLED`，
    不必等模型自己结束（底层线程会自行收尾）。不传 cancel 时行为与旧版一致。
    """
    if cancel is None:
        return _call_with_timeout(fn, timeout)
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001 —— 原样抛回，由调用方分类
            box["e"] = e

    th = threading.Thread(target=run, daemon=True, name="sub-llm")
    th.start()
    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else 0.0
    while th.is_alive():
        if cancel():
            return _CANCELLED
        if deadline and time.monotonic() >= deadline:
            return _TIMEOUT
        th.join(0.2)
    if "e" in box:
        raise box["e"]
    return box.get("v")



SUB_AGENT_SYSTEM = """你是 LAser 的子智能体，只负责主 AI 交给你的一件小事。

直接调用工具去做。看到结果后：
- 已经能回答 → 用一两句话给出结论，**不要再调用工具**；
- 还差一步 → 再调一个工具（前一步的数据可以用 `source` 参数引用，消息里会告诉你 id）；
- 目标里要报告/Word/Excel/PDF 时，最后必须真的调用 render_report / export_document /
  export_table 生成文件，不能只给一句结论。

最多 5 轮，够用就停。不要做无关的检查，也不要顺手多查几个维度 —— 主 AI 会拼装成品。"""

_SUB_MAX_ROUNDS = 3
_SUB_MAX_ROUNDS_DELIVERABLE = 5


def _needs_deliverable(text: str) -> bool:
    t = str(text or "").lower()
    return any(k in t for k in (
        "报告", "网页", "html", "word", "docx", "pdf", "excel", "xlsx",
        "表格文件", "文档", "交付物", "ppt", "pptx", "演示", "幻灯片",
    ))


_DELIVERABLE_TOOLS = (
    "render_report", "export_document", "export_table", "create_pptx",
    "edit_pptx", "write_file",
)


def _partial_warnings(done: list[dict]) -> list[str]:
    """子任务里"部分工具调用失败"要明说，不能把一半的结果包装成完整成功。"""
    bad = [d for d in done if not d.get("ok")]
    if not bad:
        return []
    names = "、".join(str(d.get("tool") or "?") for d in bad[:3])
    more = f" 等 {len(bad)} 个" if len(bad) > 3 else ""
    return [f"子任务有 {len(bad)} 个工具调用失败（{names}{more}），结论可能不完整"]


def _has_final(artifacts: list[str]) -> bool:
    finals = (".html", ".htm", ".docx", ".pdf", ".xlsx", ".xls", ".csv",
              ".pptx", ".md", ".txt")
    return any(str(a).lower().endswith(finals) for a in artifacts)


def run_sub_task(goal: str, hint: str, ctx: ToolContext, registry: ToolRegistry,
                 llm: LLM, cfg: Config, agent: str = "sub-1") -> ToolResult:
    """让一个子智能体独立完成 `goal`。

    **走 function calling，不让模型手写 JSON 计划** —— 这是被实测逼出来的：
    让推理模型"输出一个 steps 数组"时，它要先想清楚结构和内容，延迟 10~62 秒还会截断；
    改成让它在 `tools` 里挑函数、填参数，实测 **7.6~8.7 秒且几乎不抖动**（2026-10-31）。

    循环是标准的 agent loop：调工具 → 把结果回喂 → 它决定继续还是收尾。
    """
    goal = (goal or "").strip()
    if not goal:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="spawn_task 缺少 goal（要独立完成的那件事）")
    need_deliverable = _needs_deliverable(goal + "\n" + hint)
    names = sub_tools(registry)
    if need_deliverable:
        # 子智能体的默认清单偏“分析”，目标要成品时必须把交付工具补进来，
        # 否则它分析完只能回一段文字，主 AI 还得重做。
        for name in _DELIVERABLE_TOOLS:
            # 会弹确认框的工具不能进后台子任务：RunSession 只有一个确认槽位，
            # 子任务在并行批里抢到它会挡住主流程最长 120 秒。
            if name not in registry.names() or registry.is_interactive(name):
                continue
            if name not in names:
                names.append(name)
    if not names:
        return ToolResult(ok=False, error_code="NO_TOOLS", error="手上没有可用的工具")

    spec_tools = registry.openai_tools(only=set(names))
    # SUB_TIMEOUT 是**整个子任务**的总预算，不是每一轮各等一次。
    # 以前每轮都传同一个 budget，最坏 3 轮 × 75 秒 = 225 秒，和配置说明不符。
    budget = max(0.0, float(getattr(cfg, "sub_timeout", 75.0) or 0))
    deadline = (time.monotonic() + budget) if budget > 0 else 0.0
    _refresh_write(ctx)
    messages: list[dict] = [
        {"role": "system", "content": SUB_AGENT_SYSTEM},
        {"role": "user", "content": goal + (f"\n（提示：{hint}）" if hint else "")},
    ]

    done: list[dict] = []
    briefs: list[str] = []
    artifacts: list[str] = []
    ok_any = False
    seq = 0
    max_rounds = (_SUB_MAX_ROUNDS_DELIVERABLE
                  if _needs_deliverable(goal + "\n" + hint) else _SUB_MAX_ROUNDS)

    for _round in range(1, max_rounds + 1):
        if ctx.cancelled():
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="你点了停止，子任务已中断")
        _refresh_write(ctx)
        remaining = (deadline - time.monotonic()) if deadline else 0.0
        if deadline and remaining <= 0:
            return ToolResult(
                ok=False, error_code="SUB_TIMEOUT",
                error=f"子任务总用时超过 {budget:.0f} 秒，已放弃（超时熔断）。"
                      "这件事改由主 AI 用普通步骤自己做即可，不要再拆")
        wait_s = remaining if deadline else budget
        try:
            msg = _call_with_cancel(
                lambda wait_s=wait_s: llm.chat_tools(messages, spec_tools, timeout=wait_s),
                wait_s, ctx.cancelled)
        except Exception as e:  # noqa: BLE001 —— 子任务失败不该带走整个运行
            return ToolResult(ok=False, error_code="SUB_FAILED",
                              error=f"子智能体调用失败：{type(e).__name__}: {e}")
        if msg is _CANCELLED:
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="你点了停止，子任务已中断")
        if msg is _TIMEOUT:
            return ToolResult(
                ok=False, error_code="SUB_TIMEOUT",
                error=f"子任务总用时超过 {budget:.0f} 秒还没给出方案，已放弃（超时熔断）。"
                      "这件事改由主 AI 用普通步骤自己做即可，不要再拆")

        calls = list(getattr(msg, "tool_calls", None) or [])
        if not calls:
            text = (msg.content or "").strip()
            if text:
                artifact_list = list(dict.fromkeys(artifacts))[:8]
                if need_deliverable and not _has_final(artifact_list):
                    return ToolResult(
                        ok=False, error_code="SUB_NO_DELIVERABLE",
                        error=(f"子任务「{goal[:40]}」要求交付文件，但只回了文字、"
                               "没有生成 html/docx/xlsx/pdf/pptx。"),
                    )
                return ToolResult(ok=True, summary=text[:500],
                                  data={"agent": agent, "steps": done},
                                  warnings=_partial_warnings(done),
                                  artifacts=artifact_list)
            break                      # 既没调工具也没说话：当成做完了

        # 协议要求：带 tool_calls 的 assistant 消息必须先回填
        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name,
                              "arguments": c.function.arguments}}
                for c in calls
            ],
        })

        for c in calls:
            name = c.function.name
            try:
                call_args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                call_args = {}
            if not isinstance(call_args, dict):
                call_args = {}
            if name not in names:
                messages.append({"role": "tool", "tool_call_id": c.id,
                                 "content": f"没有 `{name}` 这个工具，请从可用的里面选"})
                continue
            seq += 1
            rid = f"{agent}.{seq}"
            r = registry.call(name, call_args, ctx)
            # 子步骤也要进底账：后续子步骤/导出工具用 source="sub-1.2" 时
            # `ctx.step_artifact` / `load_frame` 才找得到。
            try:
                ctx.step_results[rid] = r
                if r.ok and r.artifacts:
                    ctx.step_artifacts[rid] = list(r.artifacts)
            except Exception:  # noqa: BLE001 —— 测试替身可能没有这两张表
                pass
            if r.frame is not None:
                ctx.data_store[rid] = r.frame
            detail = ""
            if r.ok and r.data is not None:
                try:
                    detail = json.dumps(r.data, ensure_ascii=False, default=str)[:500]
                except Exception:  # noqa: BLE001
                    detail = ""
            done.append({"step": rid, "tool": name, "ok": r.ok,
                         "summary": (r.summary or r.error or "")[:200], "detail": detail})
            if r.ok:
                ok_any = True
                if r.summary:
                    briefs.append(f"{name}：{r.summary[:160]}")
                artifacts.extend(r.artifacts)

            # 回喂：让它看到真实结果，并知道怎么在自己的下一步引用这份数据
            back = (r.summary or r.error or "")[:600]
            if r.notes:
                # 未知/被忽略的参数也要回喂：以前只进 trace，模型会反复写错。
                back += "\n提示：" + "；".join(str(x) for x in r.notes[:4])[:300]
            if detail:
                back += f"\n返回数据：{detail}"
            if r.ok and r.frame is not None:
                back += f'\n（这份数据可以用 source="{rid}" 引用）'
            messages.append({"role": "tool", "tool_call_id": c.id, "content": back})

    if ok_any:
        # 轮数用完了但还没收尾：用已有摘要拼一句话交回去，不再多花一次调用。
        # 目标要交付物却只产出了图/表时，明确失败，让主循环走 replan/复核，
        # 而不是把“只做了一半”当成成功。
        artifact_list = list(dict.fromkeys(artifacts))[:8]
        if need_deliverable and not _has_final(artifact_list):
            return ToolResult(
                ok=False, error_code="SUB_NO_DELIVERABLE",
                error=(f"子任务「{goal[:40]}」要求交付文件，但只生成了中间产物，"
                       "没有 html/docx/xlsx/pdf/pptx 成品。"),
            )
        return ToolResult(ok=True, summary="；".join(briefs)[:500],
                          data={"agent": agent, "steps": done},
                          warnings=_partial_warnings(done),
                          artifacts=artifact_list)
    why = "；".join(f"{d['tool']}: {d['summary'][:60]}" for d in done[:3]) or "没有可执行步骤"
    return ToolResult(ok=False, error_code="SUB_ALL_FAILED",
                      error=f"子任务「{goal[:40]}」没做成：{why}")
