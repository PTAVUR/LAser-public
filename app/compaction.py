"""会话压缩：把太久、太多的历史换成摘要，**仍在这段会话里**接着聊。

## 为什么需要它

以前喂给模型的记忆固定是最后 4 轮（`memory_text()` 的默认值）。这套在短对话里
没问题，但两件事会撞墙：

1. **隔夜回来**：昨天下午聊了十几轮，今天早上说"接着上次那个改一下"，
   模型只看得到最近 4 轮 —— 更早的目标、约束、参数全丢了，只能重新问。
2. **长任务**：轮次一多，全塞进提示词会顶到窗口上限；不塞又等于失忆。
   两者之间必须有个"压过但没丢"的中间态。

用户要的不是"新开一段会话"（那会把轮次、分支、产物全切开），而是
**同一段会话继续聊，只是旧的部分变成摘要**。

## 三档触发（每次规划前检查一次）

| 条件 | 动作 |
|---|---|
| 某几轮距今超过 `COMPACT_AFTER_HOURS`（默认 6 小时） | 旧段压成概要；纯寒暄则直接丢弃 |
| 估算占用 ≥ `COMPACT_AT`（默认 80%） | 保留最近约 20% 窗口的轮次，前面的压成概要 |
| 已经压过、仍 ≥ `COMPACT_HARD_AT`（默认 90%） | 旧摘要 + 剩下的轮次一起做成**一段总摘要**，只留最后 1 轮原文 |

"压缩多次"不是一个摘要接一个摘要地串（越串越长，等于没压）。每次都是
**旧摘要 + 新一段**重新写成一条，`Conversation.compaction` 里永远只有一条。

## 压缩只动"给模型看的那份"

`turns` 一条不删、`head` 不动、界面照旧显示全部轮次。被压掉的只是
`memory_text()` 里的逐条罗列 —— 用户点开旧轮次仍能看到原文。

## 摘要失败怎么办

模型调不通/超时（25 秒）时走本地抽取式摘要：每条任务的第一句 + 状态 +
工具名 + 产物路径。信息密度低，但**绝不会因为压缩失败让这一轮跑不起来**。
"""
from __future__ import annotations

import time
from datetime import datetime

from .context_window import base_tokens, limit_for, pct_of

MIN_ROUNDS = 3              # 少于三轮不压：省不下多少，反而更容易丢信息
SUMMARY_TIMEOUT = 25        # 摘要是一次阻塞在规划前的小调用，不能等太久
SUMMARY_TOKENS = 900        # 中文 400 字左右，够写清目标/参数/产物/未完成
SUMMARY_MAX_CHARS = 1400    # 本地降级摘要的硬上限
DIGEST_MAX_ROUNDS = 60      # 一次最多把多少轮喂给摘要模型（再多的靠已有摘要覆盖）

_SYSTEM = """你在为同一个助手写"交接摘要"。它马上要接着回答用户的新一句话，
需要靠这段摘要接上之前的上下文，所以只保留**会影响接下来怎么做**的东西：

- 用户的目标，以及中途改过的要求（以最后一次为准）
- 明确说过的约束与偏好（地点、日期、数量、格式、口径）
- 关键参数的真实取值（城市、天数、文件名、列名）
- 已经产出的文件路径
- 没做完 / 失败 / 被跳过的事

不要写：寒暄、重复解释、模型自己的推理过程、工具返回的原始数据、
"用户说""助手表示"这类转述。直接写事实，中文分点，不超过 400 字。
如果给了"已有摘要"，把它的内容合并进来，不要丢掉里面的参数和路径。"""


def _clip(text: str, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _parse_ts(ts: str) -> datetime | None:
    raw = str(ts or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def age_hours(ts: str, now: datetime) -> float:
    """这条轮次距现在几小时。解析不了返回 0（当作"刚刚"，宁可不压）。"""
    when = _parse_ts(ts)
    if when is None:
        return 0.0
    return max(0.0, (now - when).total_seconds() / 3600.0)


def turn_tokens(turn) -> int:
    text = (str(getattr(turn, "task", "") or "") + str(getattr(turn, "reply", "") or "")
            + "".join(str(f) for f in (getattr(turn, "facts", None) or [])))
    return int(len(text) / 1.6) + 20


def tokens_of(text: str) -> int:
    return int(len(str(text or "")) / 1.6)


def plan(path: list, start: int, now: datetime, used: int, limit: int,
         after_hours: float = 6.0, has_compaction: bool = False,
         soft: float = 0.80, hard: float = 0.90) -> dict | None:
    """纯函数：该压到哪一轮。返回 `{kind, cut, keep, ratio}` 或 None。

    `path` 是完整显示路径（含已压缩前缀），`start` = 第一个**还没被摘要覆盖**
    的索引。`cut` 是"压到这里为止（不含）"，所以 `path[cut-1]` 是摘要新的 `upto`。

    判定顺序就是紧急程度：顶到 90% 先做总摘要；到 80% 做窗口压缩；
    都不到才处理"隔了六小时"的旧段。反过来会让真正快满的窗口继续等一轮。
    """
    if not path or limit <= 0:
        return None
    rest = path[start:]
    if not rest:
        return None
    ratio = used / limit

    # 窗口：最近 20% 预算能装下的轮次保留原文，再往前的压掉
    keep_budget = max(1, int(limit * 0.20))
    acc, keep = 0, 0
    for t in reversed(rest):
        acc += turn_tokens(t)
        if keep >= 2 and acc > keep_budget:
            break
        keep += 1
    keep = min(keep, len(rest))
    cut_window = len(rest) - keep

    # 时间：第一条"还在时限内"的轮次位置；它之前的都是旧段。
    # 给一分钟宽容：正好卡在 6 小时边上的轮次，多等一分钟再压没有意义，
    # 反而会因为构建/请求的几百毫秒误差时压时不压。
    fresh_at = len(rest)
    for i, t in enumerate(rest):
        if age_hours(getattr(t, "ts", ""), now) <= after_hours + 0.02:
            fresh_at = i
            break

    if ratio >= hard and has_compaction and len(rest) > 1:
        return {"kind": "total", "cut": start + len(rest) - 1,
                "keep": 1, "ratio": ratio}
    if ratio >= soft and cut_window > 0:
        return {"kind": "window", "cut": start + cut_window,
                "keep": keep, "ratio": ratio}
    if fresh_at > 0:
        # 全都超过时限时也要压，但**至少留两轮原文**（和 window 档一致）：
        # 只留 head 一轮的话，"刚才在聊什么"全靠摘要猜，接着聊会明显跑偏。
        cut_time = min(fresh_at, max(len(rest) - 2, 0))
        if cut_time > 0:
            return {"kind": "time", "cut": start + cut_time,
                    "keep": len(rest) - cut_time, "ratio": ratio}
    return None


def _drop_only(seg: list) -> bool:
    """这段是不是"只剩寒暄" —— 是的话不必花一次模型调用，直接丢掉。

    判据保守：闲聊轮、没有工具调用、没有产物、两句话加起来不到 120 字。
    只要有一条沾上事实，就老老实实压成概要。
    """
    for t in seg:
        if getattr(t, "kind", "task") != "chat":
            return False
        if getattr(t, "facts", None) or getattr(t, "artifacts", None):
            return False
        if len(str(getattr(t, "task", "") or "")) + len(str(getattr(t, "reply", "") or "")) >= 120:
            return False
    return bool(seg)


def _digest(seg: list) -> str:
    """把待压轮次写成给摘要模型看的材料。每条都截断，免得摘要请求本身就超窗口。"""
    lines: list[str] = []
    for t in seg[-DIGEST_MAX_ROUNDS:]:
        task = _clip(getattr(t, "task", ""), 240)
        if not task:
            continue
        line = f"- 用户：{task}"
        stamp = str(getattr(t, "ts", "") or "")[:16]
        if stamp:
            line += f"（{stamp}）"
        reply = _clip(getattr(t, "reply", ""), 260)
        if reply:
            line += f"\n  结果：{reply}"
        facts = list(getattr(t, "facts", None) or [])[:3]
        if facts:
            line += "\n  工具：" + "；".join(_clip(f, 120) for f in facts)
        arts = list(getattr(t, "artifacts", None) or [])[:3]
        if arts:
            line += "\n  产物：" + "、".join(str(a.get("path") or "") for a in arts)
        lines.append(line)
    return "\n".join(lines)


def _fallback(seg: list, old_text: str) -> str:
    """调不通模型时的抽取式摘要：任务首句 + 工具 + 产物，硬截断。"""
    lines: list[str] = []
    if old_text:
        lines.append(str(old_text).strip())
    for t in seg[-16:]:
        task = _clip(getattr(t, "task", ""), 70)
        if not task:
            continue
        line = f"- {task}"
        arts = list(getattr(t, "artifacts", None) or [])[:2]
        if arts:
            line += "；产物 " + "、".join(str(a.get("path") or "") for a in arts)
        facts = list(getattr(t, "facts", None) or [])[:1]
        if facts:
            line += "；" + _clip(facts[0], 90)
        lines.append(line)
    return "\n".join(lines)[:SUMMARY_MAX_CHARS]


def summarize(cfg, old_text: str, seg: list, cancel=None) -> str:
    """调模型写摘要；失败/取消/超时一律退回本地抽取。绝不往上抛。"""
    if _drop_only(seg):
        return str(old_text or "").strip()
    if cancel is not None and cancel.is_set():
        return _fallback(seg, old_text)
    digest = _digest(seg)
    if not digest:
        return str(old_text or "").strip()
    # 先试本地状态压缩（LASER_LOCAL_STATE=1 才开）。它不出网、约 1 秒，
    # 失败/没启动/超时都返回 None，往下走原来的云端路径，不影响这一轮。
    try:
        from .localstate import compress as _local_compress, lines_of as _local_lines

        _t0 = time.time()
        local = _local_compress(_local_lines(seg), str(old_text or ""))
        # 记「本地这条路到底有没有接住」：这是判断该不该默认开它的唯一依据
        from . import metrics as _m
        _m.note("compact", local=bool(local), rounds=len(seg),
                ms=round((time.time() - _t0) * 1000))
        if local:
            return local[:SUMMARY_MAX_CHARS]
    except Exception:  # noqa: BLE001 —— 本地这条绝不能挡住主流程
        pass
    try:
        from .llm import LLM

        # 另起一个实例：`LLM.usage / last_finish_reason` 是实例属性，
        # 借用主实例会把这一轮的用量覆盖掉（标题那边踩过同样的坑）。
        llm = LLM(cfg)
        user = ((f"【已有摘要】\n{old_text.strip()}\n\n" if old_text else "")
                + f"【要合并的对话】\n{digest}")
        raw = llm.chat_with_messages(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": user}],
            max_tokens=SUMMARY_TOKENS, timeout=SUMMARY_TIMEOUT, thinking=False,
            penalty=True, detect_repetition=True,
        )
        text = str(raw or "").strip()
        # 有些模型会把整段包进 ``` 里；不剥掉的话摘要里会混进一堆反引号
        if text.startswith("```"):
            text = text.strip("`")
            text = text.split("\n", 1)[-1] if "\n" in text else text
        text = text.strip()
        return text[:SUMMARY_MAX_CHARS] if text else _fallback(seg, old_text)
    except Exception:  # noqa: BLE001
        return _fallback(seg, old_text)


def run(conv, cfg, emit=None, cancel=None) -> dict:
    """检查一次并执行压缩。返回做了什么（空字典 = 没动）。

    调用点只有一个：执行器在规划之前，**同步**跑完。为什么不同步不行：
    规划要立刻用 `memory_text()` 拼提示词，异步压缩等于这一轮还用旧记忆，
    下一轮才生效 —— 而用户看到的会是"刚说压缩完了，怎么还是答不上来"。

    每轮最多做两次（窗口压缩后仍顶到 90% 再补一次总摘要），避免一个请求里
    反复调模型把等待拖长。
    """
    if conv is None or not getattr(cfg, "compact", True):
        return {}
    try:
        ids = conv.active_ids()
        # 不做 None 过滤：`start` 是在 active_ids 上算出来的，中间删一个元素会让
        # 后面所有下标错位（压到错误的轮次上）。active_ids 本来就只含存在的节点。
        #
        # 用 active 而不是 view_ids：`peek` 时屏幕上是显示了后面的轮次，但那些
        # 属于"跳过去看"，不是这次要接着写的路径。把它们压进摘要，等于用户
        # 回退之后模型还知道被退掉的内容 —— 回退就白做了。
        path = [conv.node(i) for i in ids]
        if any(t is None for t in path):
            return {}
        if len([t for t in path if getattr(t, "task", "")]) < MIN_ROUNDS:
            return {}
        limit, _src = limit_for(cfg)
        now = datetime.now()
        after = max(1.0, float(getattr(cfg, "compact_after_hours", 6.0) or 6.0))
        soft = min(0.99, max(0.5, float(getattr(cfg, "compact_at", 0.80) or 0.80)))
        hard = min(0.99, max(soft, float(getattr(cfg, "compact_hard_at", 0.90) or 0.90)))

        comp = dict(conv.compaction or {})
        # 摘要文本是整段会话唯一的；切到不包含 upto 的支线后不能拿 A 的摘要
        # 去和 B 的轮次合并（会把 A 的目标/路径/约束带进 B）。此时先当作无摘要。
        path_ids = {getattr(t, "id", "") for t in path}
        if comp.get("upto") and comp["upto"] not in path_ids:
            comp = {}
        start = conv.compact_cut()
        done: list[dict] = []

        for _ in range(2):
            used = (base_tokens() + tokens_of(comp.get("text") or "")
                    + sum(turn_tokens(t) for t in path[start:]))
            action = plan(path, start, now, used, limit, after, bool(comp),
                          soft=soft, hard=hard)
            if not action:
                break
            cut = int(action["cut"])
            # summarize 只把最后 DIGEST_MAX_ROUNDS 轮喂给模型；一次推进超过它
            # 会把更早的轮次标记成"已覆盖"却没进摘要。分多次摘要，每次不超过上限。
            cut = min(cut, start + DIGEST_MAX_ROUNDS)
            if cut <= start:
                break
            seg = [t for t in path[start:cut] if getattr(t, "task", "")]
            kind = str(action["kind"])
            if not seg:
                # 中间全是已折叠的空壳：只把 upto 前移，不必花一次模型调用
                text = str(comp.get("text") or "")
            else:
                text = summarize(cfg, str(comp.get("text") or ""), seg, cancel=cancel)
            # 摘要是一次同步模型调用（最长 25 秒），期间用户可能已经点了停止。
            # 这时候别把结果写进会话 —— 用户要的是"停"，不是"顺便把上下文改了"。
            if cancel is not None and cancel.is_set():
                break
            before = pct_of(used, limit)
            comp = {
                "upto": path[cut - 1].id,
                "text": text,
                "kind": kind,
                "rounds": int(comp.get("rounds") or 0) + 1,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "src_tokens": int(comp.get("src_tokens") or 0)
                              + sum(turn_tokens(t) for t in seg),
                "dropped": int(comp.get("dropped") or 0) + (len(seg) if not text else 0),
            }
            conv.compaction = comp
            conv.save()
            start = cut
            after_pct = pct_of(base_tokens() + tokens_of(text)
                               + sum(turn_tokens(t) for t in path[start:]), limit)
            done.append({"kind": kind, "cut": cut, "turns": len(seg),
                         "before": before, "after": after_pct})
            if emit is not None:
                try:
                    tail = ("（这一段只剩寒暄，直接略过了）" if not text
                            else "，要点都留在摘要里")
                    emit({"type": "notice", "level": "info",
                          "message": f"已把前面 {cut} 轮整理成摘要"
                                     f"（上下文 {before:.0f}% → {after_pct:.0f}%）{tail}。"
                                     "还是这段会话，接着聊就行。"})
                except Exception:  # noqa: BLE001
                    pass
        # 最后一道兜底：摘要本身也可能写得比预算长（尤其是模型把细节全抄回来）。
        # 这时不再调模型，直接按窗口预算硬截断 —— 再压一次只会更慢，不会更好。
        if comp.get("text"):
            cap = max(400, int(limit * 0.35 * 1.6))
            if len(str(comp["text"])) > cap:
                comp = dict(comp)
                comp["text"] = str(comp["text"])[:cap].rstrip() + "…"
                conv.compaction = comp
                conv.save()
        return done[-1] if done else {}
    except Exception as e:  # noqa: BLE001
        try:
            from . import log

            log.warn("compaction", f"压缩没做成：{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            pass
        return {}
