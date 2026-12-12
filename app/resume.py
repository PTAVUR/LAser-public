"""上一轮被打断 → 下一轮接着做。

## 要解决的问题

用户点了「停止」，或者某一步失败了，然后过一会儿说「继续」。原来的行为是：
会话里只留下"任务 + 结果 cancelled"，下一句被当成**一轮全新的任务**，
规划器从第一步重来 —— 已经算出来的数、已经生成的文件全白做，用户还得再等一遍。
用户 2026-11-01 的原话：「保证 AI 在用户说继续任务时不会忘记做了一半的任务而从头干起」。

## 三块，彼此独立

1. **快照**（`save` / `load`）：执行器每完成一步就往 `runs/<run_id>/resume.json`
   写一份"做到哪儿了" —— 计划全文（带每步状态）、已完成步骤 id、它们的结论与数据、
   已产出的文件。失败/中断时再写一次最终状态。
2. **指针**（`digest`）：会话那一轮里只存一份**很轻**的摘要（`Turn.resume`），
   够让规划器看懂"上一轮没做完、还差哪几步"。整份计划不进会话文件，否则越滚越大。
3. **判断**（`is_continue` / `memory_block`）：这句是不是"继续"。
   是 → 执行器照旧计划接着跑；不是（"继续，但改成 5 天"）→ 照常规划，
   但记忆里写着上一轮做到哪儿，模型不会把它当成一件新事从头来。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

VERSION = 1

# 一次中断最多记几步的结果：够 write_file(from_step) / render_report 引用，
# 又不会把文件撑大（实测普通聚合结果每步 2~8 KB）。
MAX_RESULT_CHARS = 24000
# 单条结果超限时，**先截断文本再考虑丢数据**：text/results 这类字段是后续
# write_file/render_report 真正要用的正文，整段删掉等于让续跑凭空少一段内容。
MAX_TEXT_CHARS = 4000
MAX_LIST_ITEMS = 20
MAX_ATTR_DEPTH = 4
# 多条结果合计超过这个体积时，只有"后续步骤还引用得到"的结果保留 data。
MAX_TOTAL_RESULT_CHARS = 200_000
# DataFrame 快照：只给"后面还没执行的步骤引用到"的已完成步骤存。
# 行数和总字符数都封顶，避免把一份几十万行的表写进 resume.json。
MAX_FRAME_ROWS = 2000
MAX_FRAME_CHARS = 1_500_000
# 会话摘要里列几步的名字：再多就只是噪音，规划器知道"还剩几步"就够了。
DIGEST_STEPS = 4

# "继续"的各种说法。**必须是整句**：多一个字就是新指令（"继续，改成 5 天"），
# 那种情况要走正常规划 —— 记忆里已经写了进度，模型不会从零开始。
_CONTINUE = re.compile(
    r"^(?:请|帮我|那就)?\s*"
    r"(?:继续|接着|接着来|接着做|接着干|接着往下|继续做|继续吧|继续干|继续任务|往下|往下做|往下走|"
    r"continue|go\s*on|keep\s*going|resume|carry\s*on)"
    r"\s*(?:吧|啊|呀|哈|呗|任务|下去|做)?\s*[。.!！,，~～]*$",
    re.I,
)


def is_continue(text: str) -> bool:
    """这句是不是纯粹的「继续」（不含新的要求）。"""
    return bool(_CONTINUE.match((text or "").strip()))


def path_for(run_dir: Path | str) -> Path:
    return Path(run_dir) / "resume.json"


def save(run_dir: Path | str, payload: dict) -> None:
    """写快照。**原子替换**：写到一半崩掉不能留下半截 JSON（下次读会炸）。"""
    path = path_for(run_dir)
    data = dict(payload or {})
    data["v"] = VERSION
    data["ts"] = data.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        from .atomic import atomic_write_json
        atomic_write_json(path, data, indent=1)
    except OSError:
        # 快照写不进去只是“下次没法自动续跑”，不该影响这一轮本身。
        pass


def load(run_dir: Path | str) -> dict | None:
    path = path_for(run_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("plan"), dict):
        return None
    return data


def clear(run_dir: Path | str) -> None:
    try:
        path_for(run_dir).unlink(missing_ok=True)
    except OSError:
        pass


def _clip_json(value, depth: int = 0):
    """把超大 JSON 值压到可落盘的体积，返回 `(值, 是否截断)`。

    - 字符串按 `MAX_TEXT_CHARS` 截断（text / results 的正文靠它保住）；
    - 列表只留前 `MAX_LIST_ITEMS` 项，逐项继续压；
    - dict 逐键压，最多递归 `MAX_ATTR_DEPTH` 层；
    - DataFrame 这类进程内对象不进快照（走 `pack_frames` 的 frame 通道）。
    """
    if isinstance(value, str):
        if len(value) <= MAX_TEXT_CHARS:
            return value, False
        return value[:MAX_TEXT_CHARS] + "\n…（已截断）", True
    if isinstance(value, (list, tuple)):
        truncated = len(value) > MAX_LIST_ITEMS
        items = []
        for item in list(value)[:MAX_LIST_ITEMS]:
            got, cut = _clip_json(item, depth + 1)
            items.append(got)
            truncated = truncated or cut
        return items, truncated
    if isinstance(value, dict):
        if depth >= MAX_ATTR_DEPTH:
            return {str(k): str(v)[:200] for k, v in list(value.items())[:MAX_LIST_ITEMS]}, True
        out = {}
        truncated = False
        for key, val in value.items():
            got, cut = _clip_json(val, depth + 1)
            out[str(key)] = got
            truncated = truncated or cut
        return out, truncated
    if value is None or isinstance(value, (int, float, bool)):
        return value, False
    if hasattr(value, "to_json") or hasattr(value, "columns"):
        # DataFrame / Series：不塞进 JSON data，由 pack_frames 负责。
        return None, True
    return value, False


def _blob_size(blob: dict) -> int:
    try:
        return len(json.dumps(blob, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return MAX_RESULT_CHARS + 1


def pack_results(results: dict, done: list[str], needed: set[str] | None = None) -> dict:
    """把已完成步骤的 `ToolResult.trace_dict()` 收进快照（带体积上限）。

    `from_step` / `render_report` 要读前面步骤的结果，续跑时这些结果得在内存里重建；
    只存"结论"不存数据，续跑后那一步就会报"没有 x 这一步的结果"。

    **不再整段删 data**：以前只要超过上限就 `pop("data")`，一份 2 万字的正文
    （write_file 的 text、render_report 的 results）直接被删，续跑后成品少一段。
    现在先截断文本并标 `data_truncated`，只有截断后仍然过大才丢 data。
    DataFrame 本来就不在 trace_dict 里（`frame` 显式排除），由 `pack_frames` 单独存。
    """
    out: dict[str, dict] = {}
    sizes: dict[str, int] = {}
    for sid in done:
        res = results.get(sid)
        if not isinstance(res, dict):
            continue
        blob = dict(res)
        if blob.get("data") is not None:
            clipped, cut = _clip_json(blob.get("data"))
            blob["data"] = clipped
            if cut:
                blob["data_truncated"] = True
        size = _blob_size(blob)
        if size > MAX_RESULT_CHARS:
            # 摘要/错误文本也压一压：它们通常才是撑爆快照的元凶。
            for key in ("summary", "error"):
                text = blob.get(key)
                if isinstance(text, str) and len(text) > 3000:
                    blob[key] = text[:3000] + "…（已截断）"
                    blob["data_truncated"] = True
            size = _blob_size(blob)
        if size > MAX_RESULT_CHARS:
            blob.pop("data", None)
            blob["data_truncated"] = True
            size = _blob_size(blob)
        out[sid] = blob
        sizes[sid] = size

    # 整体过大时，只保留"后续还没执行的步骤真的引用到"的 data，
    # 其余结果留摘要即可 —— 续跑不需要它们，没必要把 resume.json 撑到几十 MB。
    if needed is not None and sum(sizes.values()) > MAX_TOTAL_RESULT_CHARS:
        for sid in sorted(out, key=lambda x: sizes.get(x, 0), reverse=True):
            if sum(sizes.values()) <= MAX_TOTAL_RESULT_CHARS:
                break
            if sid in needed or out[sid].get("data") is None:
                continue
            old = sizes[sid]
            out[sid].pop("data", None)
            out[sid]["data_truncated"] = True
            sizes[sid] = _blob_size(out[sid])
            if old <= sizes[sid]:
                break
    return out


def pack_frames(results: dict, ids: list[str]) -> dict:
    """把若干步骤的 DataFrame 压成可 JSON 序列化的快照。

    为什么不能只存 `trace_dict()`：`frame` 被显式排除（它是进程内对象，
    不进 trace），而续跑后 `make_chart(source="s3")` / `export_table(source="s3")`
    还要按步骤 id 取数据。只恢复 `step_results` 是不够的。

    只存调用方点名的 id（通常是"后面还没执行的步骤引用到"的那几个），
    行数与总字符数都封顶；序列化失败就跳过，不能让快照写不出去。
    """
    out: dict[str, dict] = {}
    total = 0
    for sid in ids:
        res = results.get(sid)
        frame = getattr(res, "frame", None)
        if frame is None or not hasattr(frame, "to_json"):
            continue
        try:
            # 不存截断帧：续跑时拿前 2000 行去做分组/求和，会得到"看起来正常
            # 但错误"的结果，比缺数据更危险。超限就跳过，让下游明确报缺数据。
            if len(frame) > MAX_FRAME_ROWS:
                continue
            blob = frame.to_json(orient="split", force_ascii=False, date_format="iso")
        except Exception:  # noqa: BLE001 —— 某种 dtype 序列化不了就跳过
            continue
        if not blob or total + len(blob) > MAX_FRAME_CHARS:
            continue
        labels = getattr(frame, "attrs", {}).get("label_map") or {}
        # 全量口径也必须在断点里：只恢复截断帧 + label_map 会让续跑后的
        # total_value/top3_share 按 top N 重算，重新出现“总量偏小”。
        attrs = {
            k: v for k, v in (getattr(frame, "attrs", {}) or {}).items()
            if k != "label_map" and isinstance(v, (str, int, float, bool))
        }
        out[sid] = {"json": blob, "labels": dict(labels), "attrs": attrs}
        total += len(blob)
    return out


def unpack_frame(raw) -> object | None:
    """把 `pack_frames` 的快照还原成 DataFrame（失败返回 None）。"""
    if not isinstance(raw, dict):
        return None
    blob = raw.get("json")
    if not isinstance(blob, str) or not blob:
        return None
    try:
        import io

        import pandas as pd

        frame = pd.read_json(io.StringIO(blob), orient="split")
        labels = raw.get("labels")
        if isinstance(labels, dict) and labels:
            frame.attrs["label_map"] = dict(labels)
        attrs = raw.get("attrs")
        if isinstance(attrs, dict):
            for k, v in attrs.items():
                if isinstance(v, (str, int, float, bool)):
                    frame.attrs[str(k)] = v
        return frame
    except Exception:  # noqa: BLE001 —— 旧快照/坏数据就当没有
        return None


def digest(payload: dict) -> dict:
    """给会话那一轮存的轻量摘要（不含计划全文）。"""
    plan = payload.get("plan") or {}
    steps = plan.get("steps") or []
    raw_done = payload.get("done") or []
    # 正常是 id 列表；万一有人把"完成了几步"的数字塞进这个字段，别在这里炸
    done = set(raw_done) if isinstance(raw_done, (list, tuple, set)) else set()
    left = [s for s in steps if str(s.get("id")) not in done]
    return {
        "run_id": str(payload.get("run_id") or ""),
        "task": str(payload.get("task") or "")[:120],
        "total": len(steps),
        "done": len(done),
        "status": str(payload.get("status") or ""),
        "note": " ".join(str(payload.get("message") or "").split())[:120],
        "remaining_n": len(left),
        "remaining": [
            {"id": str(s.get("id") or ""), "title": str(s.get("title") or "")[:40]}
            for s in left[:DIGEST_STEPS]
        ],
        "ts": str(payload.get("ts") or ""),
    }


def memory_block(info: dict) -> str:
    """拼进规划提示词的一段话。没有未完成的事就返回空串。

    写这段的口气是"给接手的人看交接单"：**先说别重做**，再说还剩什么。
    模型很容易把"继续"当成新任务重新规划，所以"不要重跑已完成的步骤"必须出现。
    """
    info = info or {}
    total = int(info.get("total") or 0)
    done = int(info.get("done") or 0)
    if not info.get("run_id") or done <= 0 or done >= total:
        return ""
    left = info.get("remaining") or []
    names = "、".join(
        f"{s.get('id')} {s.get('title')}".strip() for s in left if s.get("title") or s.get("id")
    )
    more = int(info.get("remaining_n") or 0) - len(left)
    if more > 0:
        names += f" 等 {len(left) + more} 步"
    note = (info.get("note") or "").strip()
    lines = [
        "【上一轮没做完 —— 用户说「继续」时接着做，别从头再来】",
        f"上一轮的任务是「{info.get('task', '')}」，做到第 {done}/{total} 步时停了"
        + (f"（原因：{note}）" if note else "") + "。",
        f"还没做的步骤：{names or '（剩下 ' + str(total - done) + ' 步）'}。",
        "接着做的时候：**不要重跑已经完成的步骤**，也不要换一套做法；"
        "前面算出来的数字、生成的文件都还在，直接用（上面「用过的工具」里有）。",
        "如果用户这句话里带了新要求（改条件、换范围），就在剩下的步骤上改，"
        "同样不要回头重做。",
    ]
    return "\n".join(lines) + "\n\n"
