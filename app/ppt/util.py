"""Small content-layer utilities (no renderer imports)."""
from __future__ import annotations

from typing import Any


def fmt_num(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number) >= 1000:
        return f"{number:,.0f}"
    if number == int(number):
        return str(int(number))
    return f"{number:,.2f}".rstrip("0").rstrip(".")


def pick_scenario(text: str) -> str:
    value = str(text or "").lower()
    rules = (
        ("culture", ("天坛", "故宫", "历史", "传统文化", "文化遗产", "文化主题",
                     "公园", "景点", "旅游", "博物馆", "古建", "人文",
                     "city", "travel", "history")),
        ("sales", ("销售", "营收", "经营", "业绩", "财务", "利润", "sales", "revenue")),
        ("academic", ("答辩", "论文", "学术", "研究", "开题", "文献", "academic", "thesis")),
        ("teaching", ("教学", "课程", "课件", "授课", "lesson", "teaching")),
        ("product", ("产品", "发布", "方案", "提案", "product", "proposal", "launch")),
        ("work_report", ("汇报", "总结", "周报", "月报", "季报", "述职", "复盘", "report")),
    )
    for name, words in rules:
        if any(word in value for word in words):
            return name
    return "minimal"
