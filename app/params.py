"""把一次运行的"分析参数"抽出来，做成可以改完再算的一句任务。

为什么不直接重放旧计划：数据一变，旧计划里的列名、文件名、分组维度都可能失效，
重放只会得到一堆报错。这里走的是"把你上次实际用的参数摊开给你看"——
分组维度、指标、聚合方式、取前几、数据源、出什么格式 —— 你改哪一项都行，
改完重新规划。参数是从**真的跑过的那份计划**里抽的，不是猜的。
"""
from __future__ import annotations

from pathlib import Path

AGG_LABEL = {"sum": "合计", "mean": "均值", "median": "中位数",
             "count": "计数", "max": "最大", "min": "最小"}
# 产物类型 → 这句话怎么说（重算时得把它带上，否则出来的东西变成了"只有结论"）
KIND_ASK = {
    ".html": "出一份网页报告",
    ".docx": "导出一份 Word 文档",
    ".pptx": "生成一份 PowerPoint 演示文稿",
    ".pdf": "导出一份 PDF",
    ".xlsx": "导出一份 Excel",
    ".csv": "导出一份 CSV",
    ".md": "写成一份 Markdown",
}


def extract(manifest: dict) -> dict:
    """返回 {fields, draft, has}。

    fields 给界面显示；draft 是拼好的一句任务，直接放进输入框让用户改。
    """
    steps = manifest.get("steps") or []
    groups: list[str] = []
    metrics: list[str] = []
    aggs: list[str] = []
    tops: list[int] = []

    for s in steps:
        args = s.get("args") or {}
        if s.get("tool") not in ("aggregate", "contrast"):
            continue
        g = args.get("group_by")
        # 模型给的 args 是自由 JSON：`group_by` 可能是 int/None/dict，
        # 直接迭代会 TypeError，把 /api/run/{id}/params 打成 500。
        if isinstance(g, (list, tuple, set)):
            names = list(g)
        elif isinstance(g, str):
            names = [g]
        elif g is None:
            names = []
        else:
            names = [str(g)]
        for name in names:
            name = str(name).strip()
            if name and name not in groups:
                groups.append(name)
        m = str(args.get("metric") or "").strip()
        if m and m not in metrics:
            metrics.append(m)
        a = str(args.get("agg") or "").strip()
        if a and a not in aggs:
            aggs.append(a)
        try:
            t = int(args.get("top") or 0)
        except (TypeError, ValueError):
            t = 0
        if t > 0 and t not in tops:
            tops.append(t)

    inputs = [x.get("path", "") for x in (manifest.get("inputs") or []) if x.get("path")]
    kinds = []
    for a in (manifest.get("artifacts") or []):
        suf = Path(str(a.get("path") or "")).suffix.lower()
        if suf in KIND_ASK and KIND_ASK[suf] not in kinds:
            kinds.append(KIND_ASK[suf])

    fields: list[dict] = []
    if inputs:
        fields.append({"key": "source", "label": "数据", "value": "、".join(inputs)})
    if groups:
        fields.append({"key": "group_by", "label": "分组", "value": "、".join(groups)})
    if metrics:
        fields.append({"key": "metric", "label": "指标", "value": "、".join(metrics)})
    if aggs:
        fields.append({"key": "agg", "label": "算法",
                       "value": "、".join(AGG_LABEL.get(x, x) for x in aggs)})
    if tops:
        fields.append({"key": "top", "label": "取前", "value": f"{max(tops)} 名"})

    # 一句能直接发出去的任务。刻意写得像人话而不是参数表 ——
    # 用户要改的是"品类→区域"这种词，不是去改 JSON。
    bits: list[str] = []
    if groups:
        bits.append(f"按 {'、'.join(groups)} 分组")
    if metrics:
        bits.append(f"统计 {', '.join(metrics)}" + (
            f"（{'、'.join(AGG_LABEL.get(x, x) for x in aggs)}）" if aggs else ""))
    if tops:
        bits.append(f"取前 {max(tops)} 名")
    if inputs:
        bits.append(f"数据是 {'、'.join(inputs)}")
    if kinds:
        bits.append(kinds[0])
    draft = "，".join(bits)
    if draft:
        draft += "。顺便说清这个结论稳不稳（换个口径会不会变）。"

    return {"has": bool(draft), "fields": fields, "draft": draft}
