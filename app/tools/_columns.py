"""列名解析：把模型写的列名映射到真实列名。

背景：`aggregate` 会把聚合结果统一命名为 `value`（内部约定），并在
`df.attrs["label_map"]` 里记下"人话列名"，比如 `value -> 销售额（合计）`。

但真实模型不知道这个内部约定 —— 它下一步画图时很自然地写 `y="销售额"`，
于是在 `make_chart` 里撞上"Y 列不存在"。这不是模型的错，是接口没对齐。

所以在这里做一次别名解析：拿不到就直接用原名，让下游照常报错。
"""
from __future__ import annotations

import pandas as pd


def resolve_column(df: pd.DataFrame | None, name: str | None) -> str | None:
    if df is None or name is None:
        return name
    want = str(name).strip()
    if not want:
        return name
    if want in df.columns:
        return want

    labels = (df.attrs or {}).get("label_map") or {}
    for real, label in labels.items():
        if real not in df.columns:
            continue
        text = str(label)
        if want == text or text.startswith(want) or want in text:
            return real

    # 聚合结果通常只剩一列数值列，模型写"指标/数值"时也兜一下
    if "value" in df.columns and want in ("value", "数值", "指标", "聚合值"):
        return "value"
    return name


def display_frame(df: pd.DataFrame) -> pd.DataFrame:
    """返回一份"列名已换成人话"的副本，供**落盘导出**用。

    为什么需要它：`aggregate` 把结果列统一叫 `value`（内部约定），中文名记在
    `df.attrs["label_map"]` 里。图表和 HTML 报告读得到 attrs，所以显示正常；
    但 `to_excel` / `add_table` / `pdf.table` 只认 `df.columns` ——
    用户拿到手的表格第一列写着 `value`，完全不知道是什么（2026-10-31 实测）。

    返回副本而不是改原表：原表还要被后续步骤按真实列名引用（`{"y":"value"}`）。
    """
    if df is None:
        return df
    labels = (df.attrs or {}).get("label_map") or {}
    rename = {}
    for real, label in labels.items():
        name = str(label).strip()
        if real in df.columns and name and name not in df.columns:
            rename[real] = name
    if not rename:
        return df
    out = df.rename(columns=rename)
    # 名字已改，label_map 就没用了；留着会让下游再按旧名找
    out.attrs = {k: v for k, v in (df.attrs or {}).items() if k != "label_map"}
    return out
