"""每轮花了多少 token —— 一行一条 JSONL，够回答"这段会话 / 这周用了多少"。

## 为什么要单开一个文件

界面上原来只有"这一轮"那行用量（`run_finished.usage`），跑完就没了：
用户想知道"这周花了多少"、"哪段对话最贵"，只能一轮轮点开翻。
行情、额度这种东西又常常是包月的 —— 看不见用量，就不知道什么时候该收手。

不塞进会话文件：① 会话文件会被 `_trim` 清正文，用量不该跟着丢；
② 跨会话统计要扫全部会话，几十个文件加起来就慢了。
一行一条、只追加，读的时候按天/按模型聚合一次就够。

## 记什么

时间、run_id、会话 id、模型、prompt/completion/total、可选金额、状态、来源。
金额只在 `.env` 填了 `PRICE_IN` / `PRICE_OUT` 时才有 —— 大多数网关是包月或校内额度，
硬把 token 换算成钱反而误导（和 `_usage_report` 里那段注释是同一个理由）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path

from .config import CONFIG

_LOCK = threading.Lock()
# 只留最近这么多行：一天几十轮的话，一年也就几万行；
# 留 5000 行足够算"近 7 天"，再老的统计意义不大。
MAX_LINES = 5000
# 攒够这么多次写入才检查一次要不要裁剪：每次记录都 stat 一遍文件太浪费，
# 而这个文件一天最多长几十行。
_TRIM_EVERY = 200
_writes = 0


def path() -> Path:
    """用量文件位置；自测用 LASER_USAGE_PATH 隔离，别把 mock 运行算进用户账。"""
    override = (os.getenv("LASER_USAGE_PATH") or "").strip()
    return Path(override) if override else Path(CONFIG.workspace) / "usage.jsonl"


def record(run_id: str, model: str, usage: dict | None, *,
           status: str = "", conv_id: str = "", source: str = "") -> None:
    """记一条。没有 token 数据（离线模式 / 网关不返回）就不记 —— 记一堆 0 只会让统计失真。"""
    u = usage or {}
    # 字段转换全部放进 try：网关偶尔会在 usage 里塞字符串，
    # 一个 `"0.01"` 不值得把一轮跑完的任务搞挂（下面那句注释就是这么承诺的）。
    try:
        total = int(u.get("total", 0) or 0)
        prompt = int(u.get("prompt", 0) or 0)
        completion = int(u.get("completion", 0) or 0)
        calls = int(u.get("calls", 0) or 0)
        cost = float(u["cost"]) if "cost" in u else None
    except (TypeError, ValueError):
        return
    if total <= 0:
        return
    line = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "run_id": run_id,
        "conv": conv_id,
        "model": model or "",
        "prompt": prompt,
        "completion": completion,
        "total": total,
        "calls": calls,
        "status": status,
        "source": source,
    }
    if cost is not None:
        line["cost"] = cost
    p = path()
    global _writes
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            # 计数必须在锁里：两个线程同时自增会丢一次，`% 200` 于是长期命不中，
            # 文件就一直长下去（MAX_LINES 形同虚设）。
            _writes += 1
            due = _writes % _TRIM_EVERY == 0
    except OSError:
        return          # 记不下就不记，绝不能因为统计把一轮任务搞挂
    if due:
        trim()


def trim(keep: int = MAX_LINES) -> None:
    """文件太长时只留最后 `keep` 行。

    为什么真去裁而不是"读的时候只取尾部"：不裁的话文件只增不减，
    一年就是几万行，每次打开用量面板都要把整份读进内存再丢 99%。
    裁剪失败一律吞掉 —— 统计文件坏了可以重建，不能让一轮任务跟着挂。
    """
    p = path()
    try:
        with _LOCK:
            # 平均每行怎么也有 40 字节；文件比这小就肯定没满 keep 行 ——
            # 用一个和 keep 同量级的门槛，别让小 keep 的调用永远走不到裁剪。
            # stat 也放进锁里：两个线程同时过门槛的话，会把整份文件白重写两遍。
            if p.stat().st_size < keep * 40:
                return
            # 多读一行：用来判断"是不是真的超了"。没超就不写盘 ——
            # 否则每 200 次记录都要把整份文件重写一遍，纯属白费。
            with p.open("r", encoding="utf-8") as f:
                tail = deque(f, maxlen=keep + 1)
            if len(tail) <= keep:
                return
            tail.popleft()
            from .atomic import atomic_write_text
            atomic_write_text(p, "".join(tail))
    except OSError:
        return


def _days_ago(day: str, days: int) -> bool:
    """day 是 YYYY-MM-DD。用字符串比较，不引入时区麻烦。"""
    cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    return day >= cut


def summary(days: int = 7, conv_id: str = "") -> dict:
    """近 N 天（或指定会话）的合计 + 按天 / 按模型。

    返回的 `days` 列表一定是**连续**的 N 天（没有记录的那天补 0）——
    前端画柱状图时不必自己补空档，否则一根柱子的宽度会随数据变化。
    """
    days = max(1, min(int(days or 7), 90))
    rows: list[dict] = []
    p = path()
    if p.is_file():
        try:
            # 用 deque 流式读尾部：`readlines()` 会把整份文件读进内存，
            # 文件长到几十万行时，打开一次面板就要几百兆。
            with p.open("r", encoding="utf-8") as f:
                tail = deque(f, maxlen=MAX_LINES)
            for line in tail:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue          # 半截行（写到一半断电）跳过就行
        except OSError:
            rows = []

    if conv_id:
        rows = [r for r in rows if str(r.get("conv") or "") == conv_id]
    rows = [r for r in rows if _days_ago(str(r.get("ts") or "")[:10], days)]

    total = {"prompt": 0, "completion": 0, "total": 0, "calls": 0, "runs": len(rows)}
    cost = 0.0
    has_cost = False
    by_day: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    for r in rows:
        for k in ("prompt", "completion", "total", "calls"):
            total[k] += int(r.get(k, 0) or 0)
        if "cost" in r:
            has_cost = True
            cost += float(r.get("cost") or 0)
        day = str(r.get("ts") or "")[:10]
        d = by_day.setdefault(day, {"day": day, "total": 0, "runs": 0})
        d["total"] += int(r.get("total", 0) or 0)
        d["runs"] += 1
        model = str(r.get("model") or "未知")
        m = by_model.setdefault(model, {"model": model, "total": 0, "runs": 0})
        m["total"] += int(r.get("total", 0) or 0)
        m["runs"] += 1

    # 补空档：连续 N 天，前端不用自己填
    series = []
    for i in range(days - 1, -1, -1):
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
        series.append(by_day.get(day, {"day": day, "total": 0, "runs": 0}))

    if has_cost:
        total["cost"] = round(cost, 4)
    return {
        "days": days,
        "total": total,
        "series": series,
        "models": sorted(by_model.values(), key=lambda x: -x["total"]),
    }
