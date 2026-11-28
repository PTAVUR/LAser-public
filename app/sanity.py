"""结论自检：出报告之前，用 pandas 把"数对不对"再算一遍。

为什么不让模型自己检查：模型检查自己的算术，和让学生自己批改卷子是同一件事 ——
它只会重复刚才那套推理，错的地方照样错。这里的检查全是**确定性**的：
分组合计能不能加回源表总计、两次不同维度的汇总是不是同一个总数、分组列的空值
有没有被悄悄丢掉。这些错了，答案再漂亮也是错的。

三条原则：
1. **只在能确定的时候下结论**。聚合用了 `top=N` 截断时，合计本来就对不上源表 ——
   那不是错，是只取了前 N 组。这种情况直接跳过对账，只报"只统计了前 N 组"。
2. **存疑不等于失败**。检查结果走独立的 sanity 事件，不塞进 warnings ——
   warnings 会触发重规划，而"数据里有 12 行品类为空"重规划也变不出来。
3. 自检自己出问题（拿不到 frame、列名对不上）时**闭嘴**，绝不因此让一轮任务变 error。
"""
from __future__ import annotations

from typing import Any

# 相对误差容忍：浮点求和、四舍五入都会带来极小偏差，0.5% 足够区分"真错"和"精度"
TOL = 0.005


def _fmt(v: float) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return f"{int(round(f)):,}"
    return f"{f:,.2f}"


def _num(series) -> Any:
    import pandas as pd

    return pd.to_numeric(series, errors="coerce")


def _close(a: float, b: float) -> bool:
    base = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / base <= TOL


def check(executor) -> dict:
    """跑一遍自检。返回 {ok, checks:[{name,status,detail}], text}。

    status: ok / warn（要用户注意）/ info（只是说明，不是问题）
    """
    checks: list[dict] = []
    data = getattr(getattr(executor, "ctx", None), "data_store", {}) or {}
    results = getattr(getattr(executor, "ctx", None), "step_results", {}) or {}
    steps = getattr(executor, "steps", []) or []

    # 同源汇总的合计：用来做"换个维度汇总，总数应该一样"的交叉核对
    totals_by_source: dict[str, list[tuple[str, float]]] = {}

    for st in steps:
        res = results.get(st.id)
        if res is None or not getattr(res, "ok", False):
            continue
        tool = getattr(st, "tool", "")
        payload = getattr(res, "data", None)
        if not isinstance(payload, dict):
            continue

        if tool == "contrast":
            if payload.get("flip"):
                top1 = payload.get("top1") or {}
                checks.append({
                    "name": "口径对照",
                    "status": "info",
                    "detail": "换口径后第一名会变（合计 %s / 中位数 %s），答案里要写清口径"
                              % (top1.get("sum", "?"), top1.get("median", "?")),
                })
            continue

        if tool != "aggregate":
            continue
        frame = getattr(res, "frame", None)
        src_id = str(getattr(st, "args", {}).get("source") or "")
        src = data.get(src_id)
        if frame is None or src is None or not hasattr(src, "columns"):
            continue
        metric = str(payload.get("metric") or "")
        group_by = payload.get("group_by") or []
        if not metric or not group_by or metric not in src.columns:
            continue
        if "value" not in getattr(frame, "columns", []):
            continue

        try:
            total_src = float(_num(src[metric]).sum())
            total_out = float(_num(frame["value"]).sum())
            n_src = int(src.groupby(list(group_by), dropna=False).ngroups)
        except Exception:  # noqa: BLE001 —— 自检不能因为脏数据把一轮搞挂
            continue

        # 用了 top 截断：合计本来就对不上，跳过对账，只说清"只统计了前几组"
        if len(frame) < n_src:
            checks.append({
                "name": "汇总范围",
                "status": "info",
                "detail": f"这一步只统计了前 {len(frame)} 组（源数据共 {n_src} 组），"
                          f"合计不等于全表",
            })
            continue

        agg = str(payload.get("agg") or "sum")
        if agg == "count":
            n_all = int(_num(src[metric]).notna().sum())
            if abs(total_out - n_all) <= max(1.0, n_all * TOL):
                checks.append({"name": "计数对账", "status": "ok",
                               "detail": f"分组计数合计 {_fmt(total_out)} = 源表 {_fmt(n_all)} 行"})
            else:
                checks.append({"name": "计数对账", "status": "warn",
                               "detail": f"分组计数合计 {_fmt(total_out)}，源表是 {_fmt(n_all)} 行 —— "
                                         f"有行被漏掉或重复计数了"})
            continue

        if agg != "sum":
            continue

        if _close(total_out, total_src):
            checks.append({"name": "合计对账", "status": "ok",
                           "detail": f"「{metric}」分组合计 {_fmt(total_out)} 与源表一致"})
        else:
            diff = (total_out - total_src) / max(abs(total_src), 1e-9) * 100
            checks.append({"name": "合计对账", "status": "warn",
                           "detail": f"「{metric}」分组合计 {_fmt(total_out)}，源表 {_fmt(total_src)}"
                                     f"（{diff:+.1f}%）—— 可能有行被过滤、重复计入，或指标列有非数值"})
        totals_by_source.setdefault(src_id, []).append((st.id, total_out))

        # 分组列为空的行：groupby 会把它们归到一个空组里，描述时容易漏掉
        for col in group_by:
            try:
                n_null = int(src[col].isna().sum())
            except Exception:  # noqa: BLE001
                continue
            if n_null:
                checks.append({"name": "空分组", "status": "info",
                               "detail": f"源数据有 {n_null} 行「{col}」为空，"
                                         f"它们单独成一组，别当成已排除"})

    # 换个维度汇总，总数必须一样；不一样说明其中一次漏了行
    for items in totals_by_source.values():
        if len(items) < 2:
            continue
        base_id, base = items[0]
        for sid, val in items[1:]:
            if _close(base, val):
                checks.append({"name": "交叉核对", "status": "ok",
                               "detail": f"{base_id} 与 {sid} 的总计一致（{_fmt(base)}）"})
            else:
                checks.append({"name": "交叉核对", "status": "warn",
                               "detail": f"{base_id} 的总计 {_fmt(base)} 与 {sid} 的 {_fmt(val)} 不一致 —— "
                                         f"同一张表换个维度汇总，总数应当相同"})

    ok = not any(c["status"] == "warn" for c in checks)
    n_ok = sum(1 for c in checks if c["status"] == "ok")
    n_warn = sum(1 for c in checks if c["status"] == "warn")
    if not checks:
        text = ""
    elif ok:
        text = f"自检通过（{n_ok} 项）" if n_ok else ""
    else:
        text = f"自检 {n_warn} 项存疑" + (f"，{n_ok} 项通过" if n_ok else "")
    return {"ok": ok, "checks": checks, "text": text}
