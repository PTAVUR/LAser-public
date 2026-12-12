"""定时任务：到点自动跑一件事。

为什么做在程序里，而不是让用户去用操作系统的计划任务：
定时跑的还是这套会话/工具/权限，扔给外部调度要么重复配一遍 Key 和工作区，
要么只能跑个脚本 —— 用户看不到"它到底做了什么"，也接不上分支树和断点续跑。

**只在程序开着的时候跑**。这是桌面程序的硬限制（没有常驻服务），所以：
- 错过的那次会在**下次启动后补跑**，但只补 3 小时以内的 —— 关机一周回来
  一次性炸出七次"每日汇报"没有任何意义；
- 每次触发**开一段新的会话**，不往旧的里堆。每日任务跑一个月就是 30 轮，
  同一段对话里既难看，喂给模型的上下文也会越来越贵。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from . import log

# 补跑窗口：错过多久之内还值得跑（分钟）。超过这个就当那次没发生。
CATCHUP_MINUTES = 180
# 巡检间隔。定时精度是分钟级，20 秒足够，又不至于空转太频繁。
TICK_SECONDS = 20.0

ACCEPT_LABEL = {
    "none": "只看跑没跑",
    "artifact": "要有成品",
    "sanity": "自检要过",
    "both": "成品 + 自检",
}

_LOCK = threading.Lock()
# 谁家的定时跑完了要回来验收：conv_id → 定时项 id。
# 只在内存里 —— 程序重启后这条线断了，那一轮就当没验收（返回空）。
_OPEN: dict[str, str] = {}
_thread: threading.Thread | None = None
_stop = threading.Event()


def register_open(conv_id: str, item_id: str) -> None:
    """在运行线程启动前登记“这段会话属于哪条定时任务”。"""
    if not conv_id or not item_id:
        return
    with _LOCK:
        _OPEN[str(conv_id)] = str(item_id)


def _path() -> Path:
    from .config import CONFIG

    return Path(CONFIG.workspace) / "schedules.json"


def load() -> list[dict]:
    """读全部定时项。文件不在 / 坏了都返回空列表 —— 不能因为一条烂配置起不来。"""
    p = _path()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for raw in items:
        try:
            item = normalize(raw)
        except Exception:  # noqa: BLE001 —— 一条坏配置不该让整个调度线程停摆
            continue
        if item:
            out.append(item)
    return out


def normalize(raw, *, strict: bool = False) -> dict | None:
    """把一条配置规范化。缺 task / time 的直接丢弃（留着只会每次巡检都报错）。

    `strict=True` 只用于用户保存/更新：`days` 里有非法值必须报错，不能悄悄
    变成空列表（空列表 = 每天跑）。读旧文件时仍用 strict=False 容错。
    """
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("任务配置必须是对象")
        return None
    task = " ".join(str(raw.get("task") or "").split())
    hhmm = str(raw.get("time") or "").strip()
    if not task or not _parse_hhmm(hhmm):
        if strict:
            raise ValueError("任务和时间都不能为空，时间格式是 HH:MM")
        return None
    days = []
    raw_days = raw.get("days", []) if "days" in raw else []
    if raw_days is None:
        raw_days = []
    if isinstance(raw_days, (str, int)):
        raw_days = [raw_days]
    if not isinstance(raw_days, (list, tuple, set)):
        if strict:
            raise ValueError("days 必须是 0-6 的列表（0=周一，6=周日）")
        raw_days = []
    bad_days = []
    for d in raw_days:
        try:
            n = int(d)
        except (TypeError, ValueError):
            bad_days.append(d)
            continue
        if 0 <= n <= 6:
            if n not in days:
                days.append(n)
        else:
            bad_days.append(d)
    if strict and bad_days:
        raise ValueError(f"days 里有非法值：{bad_days!r}；只能是 0-6（0=周一，6=周日）")
    # 读旧文件时 days 全是坏值：不能解释成“每天”（那会静默提高运行频率），
    # 直接停用这条，等用户改好再启用。
    bad_all = bool(raw_days) and not days and not strict
    return {
        "id": str(raw.get("id") or "").strip() or _new_id(),
        "task": task[:500],
        "time": hhmm,
        "days": sorted(days),          # 空 = 每天
        "enabled": bool(raw.get("enabled", True)) and not bad_all,
        "reason": ("days 配置非法（应为 0-6），已自动停用："
                   f"{bad_days!r}") if bad_all else str(raw.get("reason") or ""),
        "last_run": str(raw.get("last_run") or ""),
        "last_status": str(raw.get("last_status") or ""),
        "conv_id": str(raw.get("conv_id") or ""),
        # 这条任务是不是从远程请求创建/修改的。持久化下来，调度线程半夜
        # 触发时就不能再按桌面权限写盘；旧记录没有这个字段，按本机任务处理。
        "remote": bool(raw.get("remote", False)),
        # 验收标准：这条定的是"跑完算不算数"，不是"有没有跑"。
        # none = 只看跑没跑（老行为）；artifact = 必须有成品；
        # sanity = 自检要过；both = 两个都要。
        "accept": (str(raw.get("accept") or "none").strip().lower()
                   if str(raw.get("accept") or "none").strip().lower()
                   in ACCEPT_LABEL else "none"),
        # 上一次的验收结果：ok / bad / 空（没验收或还没跑）
        "verify": str(raw.get("verify") or "")[:8],
        "verify_why": str(raw.get("verify_why") or "")[:80],
    }


def save(items: list[dict]) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"items": items}
    from .atomic import atomic_write_json
    atomic_write_json(p, payload, indent=1)


def _request_remote() -> bool:
    """当前请求是不是远程来源；由 server 中间件写入 contextvar。

    独立函数是为了容错：调度器也会在自测/脚本里直接调用，没有请求上下文时
    按本机处理。
    """
    try:
        from . import state

        return bool(state.REQUEST_REMOTE.get(False))
    except Exception:  # noqa: BLE001
        return False


def upsert(item: dict) -> dict:
    """新增或按 id 覆盖一条。返回落盘后的那一条。

    `remote` 标记只能被“升”不能被远程请求清掉：远程用户改一条本机任务
    时，它也变成远程任务；本机用户改一条远程任务时仍保持远程（安全优先，
    真要转回本机请删掉重建）。
    """
    sid = str((item or {}).get("id") or "").strip()
    with _LOCK:
        items = load()
        old = next((x for x in items if x["id"] == sid), None) if sid else None
        # 部分更新必须先和旧值合并，再 normalize。直接 normalize(item) 会把
        # 没传的 days/enabled/accept 全部填成默认值（空 = 每天、True、none），
        # 用户只改时间就会把周几和验收标准悄悄重置。
        raw = {**old, **{k: v for k, v in (item or {}).items() if v is not None}} if old else dict(item or {})
        clean = normalize(raw, strict=True)
        if clean is None:
            raise ValueError("任务和时间都不能为空，时间格式是 HH:MM")
        remote = bool(clean.get("remote")) or _request_remote()
        if old is not None:
            merged = {**old, **clean,
                      "last_run": old.get("last_run", ""),
                      "last_status": old.get("last_status", ""),
                      "conv_id": old.get("conv_id", ""),
                      "remote": remote or bool(old.get("remote", False))}
            for i, cur in enumerate(items):
                if cur["id"] == old["id"]:
                    items[i] = merged
                    break
            save(items)
            return merged
        clean["remote"] = remote
        items.append(clean)
        save(items)
        return clean


def remove(sid: str) -> int:
    with _LOCK:
        items = load()
        left = [x for x in items if x["id"] != sid]
        if len(left) != len(items):
            save(left)
        return len(items) - len(left)


def _new_id() -> str:
    """时间前缀 + 3 字节随机。

    原来用"毫秒 % 1000"：同一毫秒内两次新建（连点两下"添加"）会得到同一个 id，
    `upsert` 把第二条当成"改第一条"，静默覆盖掉刚建的那条。
    """
    return "s" + time.strftime("%H%M%S") + os.urandom(3).hex()


def _parse_hhmm(text: str) -> tuple[int, int] | None:
    try:
        hh, mm = text.split(":")
        hh, mm = int(hh), int(mm)
    except (ValueError, AttributeError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh, mm


def due(items: list[dict], now: time.struct_time | None = None) -> list[dict]:
    """此刻该跑哪几条。

    判定三件事：
      1. `enabled`；
      2. 今天这个星期几跑（`days` 空 = 每天）；
      3. 今天还没跑过，且"计划时刻"落在 **过去 3 小时内**（补跑窗口）。
         窗口是给"程序没开"留的余地；再久就不补了 —— 补出来的是一堆过期任务。
    """
    now = now or time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    weekday = (now.tm_wday) % 7          # 0 = 周一（tm_wday 本来就是周一为 0）
    yesterday_wd = (weekday - 1) % 7
    minutes_now = now.tm_hour * 60 + now.tm_min
    out = []
    for item in items:
        if not item.get("enabled"):
            continue
        days = item.get("days")
        if str(item.get("last_run") or "") == today:
            continue
        parsed = _parse_hhmm(item.get("time") or "")
        if not parsed:
            continue
        target = parsed[0] * 60 + parsed[1]
        # 今天到点没跑（或程序刚开）；以及跨零点：昨天到点、今天凌晨才开机，
        # 3 小时窗口内也要补跑（以前 lag 为负直接漏掉）。
        lag_today = minutes_now - target
        lag_yday = minutes_now + 1440 - target
        ok_today = (not days or weekday in days) and 0 <= lag_today <= CATCHUP_MINUTES
        ok_yday = (not days or yesterday_wd in days) and 0 <= lag_yday <= CATCHUP_MINUTES
        if ok_today or ok_yday:
            out.append(item)
    return out


def _fire(item: dict) -> None:
    """真正去跑。失败只写日志，不抛 —— 一条失败不能把巡检线程带走。"""
    remote = bool(item.get("remote", False))
    if remote:
        # 远程创建的任务不能在半夜继承桌面写权限。租约是电脑端给的临时窗口，
        # 触发这一刻再验一次；没有就本次跳过，并留下失败记录。
        from .remote_policy import LEASE

        if not LEASE.active():
            log.warn("scheduler/fire",
                     f"定时任务「{item['task'][:30]}」由远程创建，"
                     "写入租约未开启，本次跳过")
            _mark(item, status="failed", conv_id="")
            record_run(item, "failed")
            return
    try:
        from .api.runs import start_task

        started: dict[str, str] = {}

        def _on_start(cid: str) -> None:
            started["cid"] = cid
            register_open(cid, item["id"])

        info = start_task(item["task"], source="schedule", remote=remote,
                          on_start=_on_start)
    except Exception as e:  # noqa: BLE001
        # on_start 可能在 _launch 失败前就登记了：不 pop 的话 _OPEN 每条失败 +1，
        # 以后同一会话还会被误当成这条定时任务的验收对象。
        if started.get("cid"):
            with _LOCK:
                _OPEN.pop(started["cid"], None)
        log.exc("scheduler/fire", e, note=f"定时任务「{item['task'][:30]}」没有起来")
        _mark(item, status="failed", conv_id="")
        record_run(item, "failed")
        return
    conv_id = str(info.get("conversation_id") or "")
    if conv_id:
        register_open(conv_id, item["id"])     # 兜底：回调没执行也能登记
    _mark(item, status="running", conv_id=conv_id)
    record_run(item, "started", conv_id)


def _mark(item: dict, status: str, conv_id: str) -> None:
    """记一次"今天跑过了"。日期用今天，避免同一分钟内反复触发。"""
    with _LOCK:
        items = load()
        for old in items:
            if old["id"] == item["id"]:
                old["last_run"] = time.strftime("%Y-%m-%d")
                old["last_status"] = status
                if conv_id:
                    old["conv_id"] = conv_id
        save(items)


def verify(item: dict, status: str, artifacts, sanity) -> tuple[bool, str]:
    """跑完算不算数。返回 (合格, 为什么不合格)。

    只在**真跑完**（status=done）的基础上判 —— 失败/被停下本来就不算完成，
    这时候再说"没有成品"是废话，直接说"没跑完"。
    """
    kind = str(item.get("accept") or "none")
    if kind == "none":
        return True, ""
    if status != "done":
        return False, "这一轮没跑完"
    if kind in ("artifact", "both") and not (artifacts or []):
        return False, "没有产出任何成品"
    if kind in ("sanity", "both") and not bool((sanity or {}).get("ok", True)):
        return False, "数据自检有存疑项"
    return True, ""


def _mark_verify(item_id: str, ok: bool, why: str = "") -> None:
    with _LOCK:
        items = load()
        for it in items:
            if it["id"] == item_id:
                it["verify"] = "ok" if ok else "bad"
                it["verify_why"] = "" if ok else why
        save(items)


def on_run_finished(conv_id: str, status: str = "done", artifacts=None,
                    sanity=None) -> dict:
    """执行器在一轮跑完时叫这里。不是定时起的会话会被 `_OPEN` 直接挡掉。"""
    with _LOCK:
        item_id = _OPEN.pop(str(conv_id or ""), "")
    if not item_id:
        return {}
    item = next((x for x in load() if x["id"] == item_id), None)
    if not item or str(item.get("accept") or "none") == "none":
        return {}
    ok, why = verify(item, status, artifacts, sanity)
    _mark_verify(item_id, ok, why)
    if not ok:
        # 记一条 rejected：验收没过是"跑完了但不算数"，和"没跑成"是两件事，
        # 混在一起会让人以为是程序崩了。
        record_run(item, "rejected", conv_id)
        try:
            from . import notify

            notify.notify("定时任务没达标", f"{item.get('task', '')[:40]}：{why}", sound=False)
        except Exception:  # noqa: BLE001 —— 通知失败不影响验收结果
            pass
    return {"ok": ok, "why": why}


def tick() -> int:
    """跑一轮巡检，返回这次触发了几条（自测直接调它，不用等线程）。"""
    from . import state

    # 触发前后各回收一次：定时任务不经过 create_run，若只靠用户手动发消息
    # 才会 sweep，长期挂机时已结束的 session 会一直占着内存和并发名额。
    try:
        state._sweep_runs()
    except Exception as e:  # noqa: BLE001 —— 回收失败不能挡住本次巡检
        log.exc("scheduler/sweep", e)
    items = load()
    hits = due(items)
    for item in hits:
        # 先标记再跑：start_task 有可能抛，抛了也得算"今天处理过了"，
        # 否则每 20 秒重试一次，一天能刷出几百条失败。
        _mark(item, status="starting", conv_id="")
        _fire(item)
    try:
        state._sweep_runs()
    except Exception as e:  # noqa: BLE001
        log.exc("scheduler/sweep", e)
    return len(hits)


def start() -> None:
    """起巡检线程（幂等）。服务起来时调一次。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()


def _loop() -> None:
    # 启动后先等一下再第一次巡检：程序刚起来时模型库、注册表还在热，
    # 这时候去起运行容易撞上"配置还没稳住"的窗口。
    if _stop.wait(8.0):
        return
    while not _stop.is_set():
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            log.exc("scheduler/tick", e, note="定时巡检异常，继续下一轮")
        if _stop.wait(TICK_SECONDS):
            return


# ── 执行记录 ────────────────────────────────────────────────────────
# 为什么要有：定时任务在半夜跑，失败只写进 laser.log —— 用户第二天打开
# 程序，看到的是"今天还没跑过"，而实际上它跑了、还挂了。会话列表的失败标记
# 只能说明"这段会话里有失败"，说明不了"定时任务最近一次是什么时候、起没起来"。
#
# 只记"触发"这一件事（起没起来），不记耗时：start_task 是**启动**，
# 真正的成败要等这一轮跑完，而那属于执行器的事。界面上把这条记录和会话
# 的最终状态一起显示，比在这里硬猜一个 status 准。

def history_path() -> Path:
    from .config import CONFIG          # 和 _path() 一样按需导入：模块级导入会绕成环

    return Path(CONFIG.workspace) / "schedule_runs.jsonl"


def record_run(item: dict, status: str, conv_id: str = "") -> None:
    """记一条执行记录。写不进去就算了 —— 统计不该影响定时任务本身。"""
    line = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "id": str(item.get("id") or ""),
        "task": str(item.get("task") or "")[:120],
        "status": status,
        "conv": conv_id,
    }
    try:
        p = history_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        trim_history()
    except OSError:
        return


def trim_history(keep: int = 200) -> None:
    """只留最近 200 条。这个文件是给人看"最近几次怎么样"，不是审计日志。"""
    p = history_path()
    try:
        if p.stat().st_size < keep * 60:
            return
        with p.open("r", encoding="utf-8") as f:
            tail = list(f)[-keep:]
        p.write_text("".join(tail), encoding="utf-8")
    except OSError:
        return


def history(limit: int = 10) -> list[dict]:
    """最近几次触发，最新的在前。坏行跳过，不让一条半截 JSON 把整块清空。"""
    p = history_path()
    out: list[dict] = []
    if not p.is_file():
        return out
    try:
        with p.open("r", encoding="utf-8") as f:
            lines = list(f)[-max(1, min(int(limit), 50)) * 3:]
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    out.reverse()
    return out[:max(1, min(int(limit), 50))]
