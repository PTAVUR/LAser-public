# -*- coding: utf-8 -*-
"""规划模型 ↔ 执行模型之间那块「黑板」。

## 为什么需要它

Orchestrator 把一轮任务拆成两个模型：规划侧（重推理）和执行侧（快、便宜）。
两侧**不共享对话历史**（`subagent` 每次都是新实例、无上下文），只共享"现场"。
以前这份现场是靠"前 6 条步骤摘要各截 300 字"传递的，问题有三个：

1. **不相关**：第 3 步的信息会被塞给第 7 步，白占预算还干扰判断；
2. **不完整**：失败的步骤根本没有摘要（`record_step` 只在 ok 时写 brief），
   执行侧看不见"这一步为什么挂"；
3. **不可控**：条数固定、长度固定，但整段加起来能到 1800 字，
   而真正决定成败的"这张表有哪些列"一个字都没有。

所以这里做两件事，和 Antigravity 的做法同构（工作区即真源 + 不对称投影）：

- **快照（snapshot）**：从 `steps` / `ctx.step_results` / `session.artifacts` 现算，
  不额外维护状态。数据本身永远在内存和磁盘上，这份只是它的**投影**；
- **两套投影**：
  · `planner_text()`：给规划模型看全局（进度 / 失败 / 产物 / 表结构），有字数上限；
  · `step_lines()`：给执行模型看**这一步相关的**（依赖步的结论 + 要用的列 + 用户任务），
    无关步骤一律不进 —— 这是"不对称投影"，也是省 token 的主要来源。

## 约束

- 纯函数，不 import pandas / 不读文件（`frame.columns` 只是取属性），可以在自测里直接跑；
- 任何字段缺失都不抛异常（投影失败不该带走一轮任务）；
- 所有截断都在文本里写明（"…（已截断）"），绝不静默砍掉 —— 静默截断会让模型
  自信地断言"没有这一项"（这是 2026-10-31 已经踩过的坑）。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .planner import _arg_refs
from .schemas import KIND_MAP

# 摘要在快照里先留这么多字（原料），两套投影再各自截：
#   · 规划侧要判断"结论有没有出来"，300 字左右才够看到关键数字；
#   · 执行侧只关心"上游给了我什么"，200 字足够，也给后续列名留出预算。
BRIEF_RAW = 400
BRIEF_PLANNER = 300
BRIEF_WORKER = 200
# 表结构最多列这么多列：宽表（几十列）全量列出会把预算吃光，而前 16 列已经够定位。
MAX_COLS = 16


def _clip(text: Any, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _cols(res: Any) -> list[str]:
    """从一个 ToolResult 里取列名：优先内存里的 DataFrame，其次工具的 data["columns"]。"""
    frame = getattr(res, "frame", None)
    cols = getattr(frame, "columns", None)
    if cols is not None:
        try:
            return [str(c) for c in list(cols)[:MAX_COLS]]
        except Exception:  # noqa: BLE001 —— 取不到就当没有
            return []
    data = getattr(res, "data", None)
    if isinstance(data, dict):
        raw = data.get("columns")
        if isinstance(raw, (list, tuple)):
            return [str(c) for c in list(raw)[:MAX_COLS]]
    return []


def _brief_of(res: Any) -> str:
    """一步的一句话结论：优先 summary，其次第一条 warning，最后退回 notes。"""
    if res is None:
        return ""
    text = getattr(res, "summary", "") or ""
    if not text:
        warns = getattr(res, "warnings", None) or []
        notes = getattr(res, "notes", None) or []
        text = (warns[0] if warns else (notes[0] if notes else "")) or ""
    return _clip(text, BRIEF_RAW)


@dataclass
class Snap:
    """一次投影用的现场快照。字段都是纯数据，可直接落盘。"""

    task: str = ""
    goal: str = ""
    done: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    schemas: dict[str, list[str]] = field(default_factory=dict)
    facts: list[str] = field(default_factory=list)
    # 规划阶段定下的假设：执行侧不该违背它们，复核侧要按它们判"兑现了没有"。
    assumptions: list[str] = field(default_factory=list)
    total: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


def snapshot(*, steps, results=None, artifacts=None, task: str = "",
             goal: str = "", skipped=None, facts=None,
             assumptions=None) -> Snap:
    """把当前状态压成快照。**只读**，不改任何东西。"""
    results = results or {}
    # 先物化：`steps` 万一是生成器，`len(list(...))` 会把它吃空，后面一步都看不到
    steps = list(steps or [])
    snap = Snap(task=_clip(task, 200), goal=_clip(goal, 200), total=len(steps))
    snap.skipped = [str(s) for s in (skipped or [])]
    snap.facts = [str(f) for f in (facts or [])][-6:]
    snap.assumptions = [str(a) for a in (assumptions or [])][:3]

    for st in steps:
        sid = str(getattr(st, "id", "") or "")
        status = str(getattr(st, "status", "") or "")
        res = results.get(sid)
        if status == "done":
            snap.done.append({
                "id": sid,
                "tool": str(getattr(st, "tool", "") or ""),
                "title": _clip(getattr(st, "title", ""), 60),
                "brief": _brief_of(res),
            })
        elif status == "failed":
            snap.failed.append({
                "id": sid,
                "tool": str(getattr(st, "tool", "") or ""),
                "title": _clip(getattr(st, "title", ""), 60),
                "code": str(getattr(res, "error_code", "") or ""),
                "err": _clip(getattr(res, "error", "") or "", BRIEF_RAW),
            })
        cols = _cols(res) if res is not None else []
        if cols:
            snap.schemas[sid] = cols

    for a in artifacts or []:
        if not isinstance(a, dict):      # 投影失败不该带走一轮任务
            continue
        path = str(a.get("path") or "")
        if not path:
            continue
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        snap.artifacts.append({
            "name": name,
            "step": str(a.get("step") or ""),
            "kind": KIND_MAP.get(suffix, "file"),
        })
    return snap


def planner_text(snap: Snap, budget: int = 1500) -> str:
    """给规划模型看的全局投影：进度、失败、产物、表结构。

    优先级从高到低：任务/目标/进度 → 失败与产物 → 表结构 → 完成步（越早越先省）。
    超预算时先丢最早的成功步，再在文末硬截断并**写明**"已截断"。
    """
    head: list[str] = []
    if snap.task:
        head.append(f"【用户任务】{snap.task}")
    if snap.goal:
        head.append(f"【计划目标】{snap.goal}")
    if snap.assumptions:
        # 假设是"当初怎么理解这个任务"的依据，复核和修计划都得看见 ——
        # 否则会把"按假设做的取舍"当成缺口去补。
        head.append("【已声明的假设】" + "；".join(_clip(a, 60) for a in snap.assumptions))
    head.append(f"【进度】共 {snap.total} 步，已完成 {len(snap.done)}，"
                f"失败 {len(snap.failed)}，跳过 {len(snap.skipped)}")

    tail: list[str] = []
    if snap.failed:
        tail.append("【失败的步骤】")
        tail += [f"- {f['id']} {f['tool']}：{f['code']} {f['err']}".strip()
                 for f in snap.failed[-6:]]
    if snap.skipped:
        tail.append(f"【用户主动跳过的步骤】{'、'.join(snap.skipped)}"
                    "（用户已选择跳过：不要重做，除非整份交付物因此缺失）")
    if snap.artifacts:
        tail.append("【已产出的文件】")
        tail += [f"- {a['name']}（{a['kind']}，来自 {a['step'] or '—'}）"
                 for a in snap.artifacts[-8:]]
    if snap.schemas:
        tail.append("【表结构（列名）】")
        tail += [f"- {sid}：{'、'.join(cols)}" for sid, cols in list(snap.schemas.items())[-6:]]
    if snap.facts:
        tail.append("【本轮调过什么】")
        tail += [f"- {_clip(f, 120)}" for f in snap.facts[-4:]]

    done_lines = [f"- {d['id']} {d['tool']}：{_clip(d['brief'], BRIEF_PLANNER) or '（无摘要）'}"
                  for d in snap.done]

    # 从"最早的一条已完成"开始逐条丢，直到放得下；全丢完还不够就硬截断。
    # 省略标记必须**独立于"还剩几条"**：全丢光时也要说一句"省略了 N 步"，
    # 否则模型会以为"这轮一步都没做成"。
    for keep in range(len(done_lines), -1, -1):
        mid: list[str] = []
        if keep:
            mid.append("【已完成】")
            mid += done_lines[-keep:]
        if keep < len(done_lines):
            mid.append(f"（更早的 {len(done_lines) - keep} 步的结论已省略）")
        text = "\n".join(head + mid + tail)
        if len(text) <= budget:
            return text
    text = "\n".join(head + tail)
    return text[: max(0, budget - 6)].rstrip() + "…（已截断）"


def step_lines(snap: Snap, step: Any, budget: int = 700,
               extra: str = "") -> list[str]:
    """给执行模型看的局部投影（返回若干行，直接当 `hints` 用）。

    只放三样东西：
      · 用户任务（一句话）—— 没有它，写报告/总结的步骤只能编；
      · **本步依赖的**步骤结论（`depends_on` + 参数里引用的 id），不相关的一律不进；
      · 本步要用的表的列名 —— 这是"BAD_COLUMN"最常见的成因，提前给比事后猜便宜。
    """
    sid = str(getattr(step, "id", "") or "")
    refs = set(getattr(step, "depends_on", None) or []) | _arg_refs(getattr(step, "args", {}) or {})
    refs.discard(sid)

    lines: list[str] = []
    if snap.task:
        lines.append(f"用户任务：{snap.task}")
    # 计划目标也给它：报告/总结类步骤要按"这一步为什么存在"来写，而不是只看参数。
    if snap.goal and snap.goal not in snap.task:
        lines.append(f"计划目标：{snap.goal}")
    if extra:
        # 故障补丁放在最前面：它是"这一步为什么要重做"的直接答案，
        # 比前置结论更该优先进入上下文（按行拆开，避免把列名和样例切断）。
        lines += [ln for ln in str(extra).splitlines() if ln.strip()]
    picked = [d for d in snap.done if d["id"] in refs]
    if not picked:
        # 没有显式依赖（模型经常漏写 depends_on）：退回最近完成的一步，别给全量
        picked = snap.done[-1:]
    if picked:
        lines.append("前置步骤的结论：")
        lines += [f"- {d['id']} {d['tool']}：{_clip(d['brief'], BRIEF_WORKER) or '（无摘要）'}"
                  for d in picked[-4:]]
    cols = [f"- {r}：{'、'.join(snap.schemas[r])}" for r in sorted(refs) if r in snap.schemas]
    if cols:
        lines.append("可用的列：")
        lines += cols[:4]

    # 每行先各自截断（一行几百字对执行侧已经够用），再按总预算兜底。
    # 超预算时**明确写出省略了几行**，别让模型以为"就这些东西"。
    out: list[str] = []
    total = 0
    for ln in lines:
        t = _clip(ln, 240)
        if total + len(t) > budget:
            rest = len(lines) - len(out)
            out.append(f"…（省略 {rest} 行；需要细节请用 profile_data / read_table 查）")
            break
        out.append(t)
        total += len(t) + 1
    return out


# 这些失败最常见的原因是"表里没有这一列 / 这一列不是数字 / 表是空的"。
# 报错之后才补上下文（而不是一开始就塞），是因为只有报错才能确定该看哪张表。
FAULT_CODES = {"BAD_COLUMN", "NOT_NUMERIC", "EMPTY_DATA", "EMPTY_RESULT"}


def fault_patch(results: dict, step: Any, code: str | None) -> str:
    """失败之后补的一小块现场：**这张表真实的列名 + 前两行**。

    对应 Antigravity 的 "fault-driven context expansion"：Worker 报
    `ImportError`/`Undefined symbol` 时，Orchestrator 只把缺失符号的定义补进去，
    而不是重发整个仓库。在数据场景里，等价物就是"列名不对"时把真实列名给它 ——
    没有这个，模型只能猜列名，猜错再猜错（实测最常见的连续失败）。

    只认 `args` 里显式引用的步骤（`source=s2`），并且最多给 2 行样例：
    目的是让模型**认出**自己错在哪，不是让它把整张表搬进上下文。
    """
    if (code or "") not in FAULT_CODES:
        return ""
    out: list[str] = []
    for sid in sorted(_arg_refs(getattr(step, "args", {}) or {})):
        res = (results or {}).get(sid)
        if res is None:
            continue
        cols = _cols(res)
        if cols:
            out.append(f"【{sid} 的真实列名】{'、'.join(cols)}")
        frame = getattr(res, "frame", None)
        head = getattr(frame, "head", None)
        if callable(head):
            try:
                sample = head(2).iloc[:, :MAX_COLS].to_string(index=False)
                out.append(f"【{sid} 前两行】\n{_clip(sample, 260)}")
            except Exception:  # noqa: BLE001 —— 样例只是加分项，取不到就算了
                pass
        if len(out) >= 4:
            break
    if out:
        out.insert(0, "（上一次失败是因为列名/类型对不上，下面这张表是现成的，照它改）")
    return "\n".join(out)


def dump(run_dir, snap: Snap) -> None:
    """把快照落一份到 run 目录，事后能回答"两个模型当时看到的是什么"。"""
    try:
        Path(run_dir, "board.json").write_text(
            json.dumps(snap.as_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
