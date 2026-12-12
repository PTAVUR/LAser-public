"""`/api/schedules`：定时任务的增删改查。

任务本身只是"到点说什么话"，跑起来走的还是 `/api/run` 那条路（见
`scheduler._fire` → `runs.start_task`），所以工具、权限、产物、分支树全都一致。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import scheduler, state
from ..remote_policy import LEASE

router = APIRouter()


@router.get("/api/schedules")
def list_schedules():
    return {"items": scheduler.load()}


@router.get("/api/schedules/history")
def schedule_history(limit: int = 10):
    """最近几次触发。

    顺带把会话的**最终状态**接上：记录里只有"起没起来"，而用户想知道的是
    "跑成了没有"。那个答案在会话里（`last_status` / `failed`），
    这里 join 一下，界面上就不用为每一行再发一次请求。
    """
    items = scheduler.history(limit)
    known: dict[str, dict] = {}
    for it in items:
        cid = str(it.get("conv") or "")
        if not cid or cid in known:
            continue
        conv = state.CONVS.get(cid)
        if conv is not None:
            s = conv.summary()
            known[cid] = {"last_status": s.get("last_status") or "",
                          "failed": int(s.get("failed") or 0),
                          "turns": int(s.get("turns") or 0),
                          "title": s.get("title") or ""}
    for it in items:
        it["conv_state"] = known.get(str(it.get("conv") or ""), {})
    return {"items": items}


@router.post("/api/schedules")
def upsert_schedule(payload: dict):
    """新增或按 id 覆盖。`time` 是 "HH:MM"，`days` 空数组 = 每天。"""
    body = payload or {}
    sid = str(body.get("id") or "").strip()
    if sid and not any(x.get("id") == sid for x in scheduler.load()):
        # 页面回传整条 item（例如关开关）时，id 可能已经被另一个窗口删掉；
        # 不能拿这个 id 新建一条把已删任务“复活”。
        raise HTTPException(404, "没有这条定时任务")
    try:
        item = scheduler.upsert(body)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"item": item, "items": scheduler.load()}


@router.delete("/api/schedules/{sid}")
def remove_schedule(sid: str):
    n = scheduler.remove(sid)
    if not n:
        raise HTTPException(404, "没有这条定时任务")
    return {"removed": n, "items": scheduler.load()}


@router.post("/api/schedules/{sid}/run")
def run_schedule_now(sid: str):
    """立刻跑一次（不等时间）。调过时间想先看看效果时用得上。"""
    from .runs import start_task

    item = next((x for x in scheduler.load() if x["id"] == sid), None)
    if item is None:
        raise HTTPException(404, "没有这条定时任务")
    remote = bool(item.get("remote"))
    if remote and not LEASE.active():
        raise HTTPException(
            403, "这是远程创建的定时任务；手动触发它也需要电脑开启 30 分钟临时写入。")
    try:
        info = start_task(item["task"], source="schedule-now", remote=remote)
    except HTTPException:
        scheduler.record_run(item, "failed")
        raise
    except RuntimeError as e:
        scheduler.record_run(item, "failed")
        raise HTTPException(409, str(e)) from e
    scheduler.register_open(str(info.get("conversation_id") or ""), item["id"])
    # "立刻跑一次"也该出现在执行记录里 —— 否则用户点了、跑了，
    # 记录里却只有到点触发的那几次，对不上。
    scheduler.record_run(item, "started", str(info.get("conversation_id") or ""))
    return info
