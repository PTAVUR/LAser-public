"""计算类工具：数据画像、分组聚合。

这两个工具存在的意义是把「上万行表」压成「模型看得懂的几十行摘要」，
否则把整表塞进提示词，token 爆掉且模型必然算错。
"""
from __future__ import annotations

from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field, model_validator

from ..registry import Tool, ToolContext
from ..schemas import ToolResult
from ._columns import resolve_column


def _num(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 4)


class ProfileArgs(BaseModel):
    source: str = Field(description="上一步 read_table 的步骤 id，或数据文件路径")


def _fmt_num(v) -> str:
    """数字进摘要的统一写法：整数不带小数点，小数留两位，千分位。

    画像里 `10.0~40.0` 会被用户当成浮点列，实际是整数列；聚合结果 `4021`
    写成 `4,021` 更好读。两处共用一个函数，免得改一处漏一处。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{int(f):,}" if f.is_integer() else f"{f:,.2f}"


def _profile(ctx: ToolContext, source: str) -> ToolResult:
    df = ctx.load_frame(source)
    total = len(df)
    cols = []
    numeric_cols, text_cols = [], []

    for c in df.columns:
        s = df[c]
        info = {
            "name": str(c),
            "dtype": str(s.dtype),
            "missing": int(s.isna().sum()),
            "unique": int(s.nunique(dropna=True)),
        }
        if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s):
            info["min"] = _num(s.min())
            info["max"] = _num(s.max())
            info["mean"] = _num(s.mean())
            numeric_cols.append(str(c))
        else:
            info["top"] = [str(x) for x in s.dropna().astype(str).value_counts().head(3).index]
            text_cols.append(str(c))
        cols.append(info)

    warnings: list[str] = []
    notes: list[str] = []          # 只给人看，不触发重规划
    if total == 0:
        warnings.append("数据为 0 行，任何统计都不可信")
    else:
        heavy = [c["name"] for c in cols if c["missing"] / total > 0.5]
        if heavy:
            # 缺失率高只说明数据脏，画像结论照样成立；重规划换不出干净数据（2026-10-31）
            notes.append("缺失率超过 50% 的列：" + "、".join(heavy))
    if not numeric_cols:
        warnings.append("没有数值列，无法做求和/均值类统计，只能做计数")
    if not text_cols:
        warnings.append("没有可用于分组的文本列")

    # 摘要要能直接回答"数据质量怎么样"（2026-10-31 实测）：
    # 原来只写"120 行，1 个数值列，2 个文本列"，用户问质量却一个缺失率都没有，
    # 最终回答只能坦白"未包含缺失值、类型或取值范围等检查结论"——
    # 数字都在 data.columns 里，但**收尾汇总只读得到 summary**。
    missing_total = sum(c["missing"] for c in cols)
    cell_total = (total * len(cols)) or 1
    worst = [c for c in sorted(cols, key=lambda c: c["missing"], reverse=True)[:2] if c["missing"]]
    dup = int(df.duplicated().sum())

    parts = [f"画像完成：{total} 行 × {len(df.columns)} 列"]
    if missing_total:
        parts.append(f"缺失 {missing_total} 格（{missing_total / cell_total:.0%}）")
        parts.append("最严重 " + "、".join(f"{c['name']} {c['missing'] / max(total, 1):.0%}"
                                          for c in worst))
    else:
        parts.append("无缺失")
    if dup:
        parts.append(f"{dup} 行重复")
    else:
        parts.append("无重复")
    if numeric_cols:
        first = next((c for c in cols if c["name"] == numeric_cols[0]), {})
        rng = (f" {_fmt_num(first.get('min'))}~{_fmt_num(first.get('max'))}"
               if first.get("min") is not None else "")
        parts.append(f"数值列 {len(numeric_cols)} 个（{numeric_cols[0]}{rng}）")
    else:
        parts.append("没有数值列")
    parts.append(f"文本列 {len(text_cols)} 个")

    return ToolResult(
        ok=True,
        data={
            "rows": total,
            "cols": len(df.columns),
            "numeric_columns": numeric_cols,
            "text_columns": text_cols,
            "missing_cells": missing_total,
            "duplicate_rows": dup,
            "columns": cols,
        },
        summary="；".join(parts),
        warnings=warnings,
        notes=notes,
        frame=df,
    )


class AggregateArgs(BaseModel):
    source: str = Field(description="上一步 read_table 的步骤 id，或数据文件路径")
    group_by: list[str] = Field(min_length=1, max_length=2,
                                description="分组列名，1-2 个；不要把所有列都塞进来")
    metric: str = Field(description="要统计的数值列名；不能同时出现在 group_by 里")
    agg: Literal["sum", "mean", "count", "max", "min"] = Field(
        default="sum", description="聚合方式"
    )
    top: int = Field(default=10, description="取前多少组，1-50")

    @model_validator(mode="after")
    def _check_columns(self):
        # 模型偶尔会把 metric 也放进 group_by，或在核对重复行时把全部列都当分组列。
        # pandas 在 reset_index/rename 时会直接抛 “cannot insert X, already exists”，
        # 变成 TOOL_ERROR（不可重规划）。这里提前转成 BAD_ARGS，让执行器能改。
        if self.metric.strip() in [c.strip() for c in self.group_by]:
            raise ValueError("metric 不能同时出现在 group_by 里；"
                             "要核对重复行请直接用 profile_data 的 duplicate_rows")
        return self


def _aggregate(
    ctx: ToolContext,
    source: str,
    group_by: list[str],
    metric: str,
    agg: str = "sum",
    top: int = 10,
) -> ToolResult:
    df = ctx.load_frame(source)
    top = max(1, min(int(top), 50))

    # 0 行要说"没数据"，不能说"这列不是数值"——后者会把模型引到改聚合方式上去，
    # 而真正的问题是上游读到的是空表。
    if len(df) == 0:
        return ToolResult(
            ok=False,
            error_code="EMPTY_DATA",
            error=f"源数据是 0 行（只有表头没有内容），没有可聚合的数据：{source}",
        )

    # 上游若是聚合结果，指标列内部叫 value，先按人话列名回溯
    metric = resolve_column(df, metric)
    # 分组列也可能是"人话列名"（模型看到的是「品类（合计）」这种表头）
    group_by = [resolve_column(df, c) for c in group_by]

    missing = [c for c in list(group_by) + [metric] if c not in df.columns]
    if missing:
        return ToolResult(
            ok=False,
            error_code="BAD_COLUMN",
            error=f"这些列不存在：{missing}；实际列名：{list(map(str, df.columns))}",
        )

    work = df.copy()
    if agg != "count":
        if not pd.api.types.is_numeric_dtype(work[metric]):
            coerced = pd.to_numeric(work[metric], errors="coerce")
            if coerced.notna().sum() == 0:
                return ToolResult(
                    ok=False,
                    error_code="NOT_NUMERIC",
                    error=f"列 {metric} 不是数值列且无法转换（如含中文单位），请改用 count",
                )
            work[metric] = coerced

    # 先保留完整分组再截断：合计/占比/前 3 名占比必须按**全量**算，
    # 不能拿 top N 的结果求 sum —— 30 个品类只取前 10 时，合计会少 2/3，
    # 报告里的“总量/占比”看起来头头是道，实际全错。
    full = (
        work.groupby(group_by, dropna=False)[metric]
        .agg(agg)
        .reset_index()
        .rename(columns={metric: "value"})
        .sort_values("value", ascending=False)
        .reset_index(drop=True)
    )
    full["value"] = pd.to_numeric(full["value"], errors="coerce").round(4)
    group_count = len(full)
    total_value = None
    top3_share = None
    mean_value = None
    try:
        if agg in ("sum", "count"):
            total_value = float(full["value"].sum())
            if total_value:
                top3_share = float(full["value"].head(3).sum()) / total_value * 100
        if group_count:
            mean_value = float(full["value"].mean())
        if agg == "mean":
            total_value = mean_value
        elif agg == "max":
            total_value = float(full["value"].max())
        elif agg == "min":
            total_value = float(full["value"].min())
    except (TypeError, ValueError):
        pass
    grouped = full.head(top).reset_index(drop=True)
    # 给下游一个中文列名（value 是内部统一列名，直接印在报告里不好看）
    agg_cn = {"sum": "合计", "mean": "均值", "count": "计数", "max": "最大", "min": "最小"}[agg]
    grouped.attrs["label_map"] = {"value": f"{metric}（{agg_cn}）"}
    grouped.attrs["agg"] = agg
    grouped.attrs["group_count"] = group_count
    if total_value is not None:
        grouped.attrs["total_value"] = total_value
    if top3_share is not None:
        grouped.attrs["top3_share"] = top3_share
    if mean_value is not None:
        grouped.attrs["mean_value"] = mean_value

    warnings: list[str] = []
    if group_count == 0:
        warnings.append("聚合结果为空：分组列可能全为空值")
    elif group_count == 1 and top > 1:
        # 只在"想要多组却只得一组"时才算异常。用户点名 top=1（"最高的那个"）时，
        # 1 组就是正确答案 —— 这里曾经误报，把模型引进无谓的重规划，白等九十秒。
        warnings.append("只聚出 1 组，分组维度可能选得不对（该列取值过于单一）")
    if len(df) and full["value"].isna().all():
        warnings.append(f"列 {metric} 全部无法转成数值")

    preview = grouped.astype(str).to_dict(orient="records")

    # 摘要里必须带数字（2026-10-31 实测）：原来只写"得到 5 组，最高为 配件"，
    # 用户问"各品类销量总和"却只拿得到一句"最高是配件"，答案里还坦白"记录没给具体数值"。
    # 数字明明在 data 里，但**最终收尾只读得到 summary** —— 所以摘要就得说人话。
    def _key(row) -> str:
        return "/".join(str(row[g]) for g in group_by)

    head = "、".join(f"{_key(r)} {_fmt_num(r['value'])}" for _, r in grouped.head(5).iterrows())
    more = f" 等 {group_count} 组" if group_count > 5 else ""
    data = {
        "group_by": group_by,
        "metric": metric,
        "agg": agg,
        "rows": len(grouped),
        "group_count": group_count,
        "table": preview,
        "columns": ["value"] if not group_by else [*group_by, "value"],
    }
    if total_value is not None:
        data["total_value"] = total_value
    if top3_share is not None:
        data["top3_share"] = top3_share
    if mean_value is not None:
        data["mean_value"] = mean_value
    return ToolResult(
        ok=True,
        data=data,
        summary=(f"按 {'/'.join(group_by)} 对 {metric} 求 {agg}，得到 {group_count} 组："
                 f"{head}{more}" if group_count else
                 f"按 {'/'.join(group_by)} 对 {metric} 求 {agg}，没有结果"),
        warnings=warnings,
        frame=grouped,
    )


class ContrastArgs(BaseModel):
    source: str = Field(description="上一步 read_table 的步骤 id，或数据文件路径")
    group_by: str = Field(description="比较排名用的分组列（只支持一个）")
    metric: str = Field(description="用来比较的数值列")
    top: int = Field(default=5, description="每个口径列前几名，3-10")


def _contrast(
    ctx: ToolContext,
    source: str,
    group_by: str,
    metric: str,
    top: int = 5,
) -> ToolResult:
    """口径对照：同一份数据，用三种口径各排一次名，看结论会不会翻。

    为什么要有这个工具：模型（和用户）最容易犯的错不是算错，而是**只算一种口径
    就下排名结论**。销售额按"合计"排，大客户一定赢；按"中位数"排，可能完全是
    另一批人 —— 前者说明"谁体量大"，后者说明"谁单笔典型"。这不是精度问题，
    是结论会反过来的问题。

    三种口径的分工：
      - 合计（sum）：体量。受行数和个别大值影响最大。
      - 均值（mean）：平均水平。仍会被极端值拉高。
      - 中位数（median）：典型值。对极端值不敏感，用来发现"被少数几行撑起来"的假第一。

    返回里 `flip=True` 不是错误，**不放进 warnings**（那会触发重规划，而重规划
    解决不了口径问题）。它是一条结论，交给模型写进回答里。
    """
    df = ctx.load_frame(source)
    if len(df) == 0:
        return ToolResult(
            ok=False, error_code="EMPTY_DATA",
            error=f"源数据是 0 行（只有表头没有内容），没法做口径对照：{source}",
        )

    metric = resolve_column(df, metric)
    group_by = resolve_column(df, group_by)
    missing = [c for c in (group_by, metric) if c not in df.columns]
    if missing:
        return ToolResult(
            ok=False, error_code="BAD_COLUMN",
            error=f"这些列不存在：{missing}；实际列名：{list(map(str, df.columns))}",
        )

    work = pd.DataFrame({
        str(group_by): df[group_by],
        "_v": pd.to_numeric(df[metric], errors="coerce"),
    })
    work = work.dropna(subset=["_v", str(group_by)])
    if len(work) == 0:
        return ToolResult(
            ok=False, error_code="NOT_NUMERIC",
            error=f"列 {metric} 没有可用的数值（全是空值或无法转换），没法比较",
        )

    top = max(3, min(int(top), 10))
    stats = work.groupby(str(group_by), dropna=True)["_v"].agg(
        sum="sum", mean="mean", median="median", count="count")
    if len(stats) < 2:
        return ToolResult(
            ok=True, data={"group_by": group_by, "metric": metric, "flip": False,
                           "methods": [], "rows": int(len(work))},
            summary=f"{group_by} 只有一个取值（{stats.index[0] if len(stats) else '空'}），"
                    f"没有可比较的排名。",
            notes=["要做排名至少需要两个分组值"],
        )

    labels = {"sum": "合计", "mean": "均值", "median": "中位数"}
    methods: list[dict] = []
    tops: dict[str, str] = {}
    for key in ("sum", "mean", "median"):
        ranked = stats.sort_values(key, ascending=False)
        tops[key] = str(ranked.index[0])
        rows = []
        for name, row in ranked.head(top).iterrows():
            rows.append({"group": str(name), "value": float(row[key]),
                         "n": int(row["count"])})
        methods.append({"key": key, "label": labels[key], "top1": tops[key],
                        "rows": rows})

    flip = len(set(tops.values())) > 1
    detail = "，".join(
        f"{labels[m['key']]}第一是 {m['rows'][0]['group']}（{_fmt_num(m['rows'][0]['value'])}）"
        for m in methods
    )
    if flip:
        summary = (f"按 {group_by} 比较 {metric}，三个口径对不上：{detail} —— "
                   f"结论会随口径变，不能只说「{tops['sum']} 最好」。")
    else:
        summary = (f"按 {group_by} 比较 {metric}，三个口径的第一名一致（{tops['sum']}）：{detail}。"
                   f"这个排名比较稳。")

    notes: list[str] = []
    if flip and tops["sum"] != tops["median"]:
        # 别急着下"被大单拉高"的结论：先看行数和均值。
        # 合计第一也可能是**靠行数堆出来的**（比如散户多），那和"少数大客户"
        # 是完全不同的故事，模型照着错解释写进回答就糟了。
        win_sum, win_med = tops["sum"], tops["median"]
        n_sum = int(stats.loc[win_sum, "count"])
        n_med = int(stats.loc[win_med, "count"])
        if n_sum < n_med:
            notes.append(
                f"「{win_sum}」合计第一但只占 {n_sum} 行（{win_med} 有 {n_med} 行）—— "
                f"是被少数大额行拉起来的，不能当成「普遍卖得好」")
        else:
            notes.append(
                f"「{win_sum}」合计第一靠的是行数（{n_sum} 行 vs {n_med} 行），"
                f"单笔并不高 —— 要区分「总量大」和「每单大」")
    if flip and tops["mean"] != tops["median"]:
        notes.append("均值与中位数第一名不同：分布有长尾，均值不代表典型情况")
    # 头部集中度：第一名占总量的多少。一句话就能判断"是不是靠一两个大单"。
    total = float(stats["sum"].sum())
    if total:
        share = float(stats.loc[tops["sum"], "sum"]) / total
        if share >= 0.5:
            notes.append(f"第一名占总量的 {share * 100:.0f}%，集中度很高")

    return ToolResult(
        ok=True,
        data={
            "group_by": group_by,
            "metric": metric,
            "rows": int(len(work)),
            "flip": flip,
            "methods": methods,
            "top1": tops,
        },
        summary=summary,
        notes=notes,
        frame=None,
    )


TOOLS = [
    Tool(
        name="profile_data",
        description=("数据画像：行列数、每列类型、缺失率、重复行数、取值范围，"
                     "判断数据能不能用。数据质量/重复检查先用它，不要用 aggregate 全列分组硬查。"),
        category="compute",
        args_model=ProfileArgs,
        fn=_profile,
    ),
    Tool(
        name="aggregate",
        description="参数化分组聚合（不写 SQL/Python），输出一张汇总表",
        category="compute",
        args_model=AggregateArgs,
        fn=_aggregate,
    ),
    Tool(
        name="contrast",
        description=("口径对照：同一份数据按合计/均值/中位数各排一次名，回答"
                     "「谁最好/最高/增长最快」之前用它检查结论会不会翻转"),
        category="compute",
        args_model=ContrastArgs,
        fn=_contrast,
    ),
]
