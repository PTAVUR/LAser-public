"""出图工具：直接生成内联 SVG，不依赖 matplotlib，也不联网拉图表库。

为什么不用 matplotlib：
1. 中文字体在 Windows 上极易变成方框，答辩现场翻车成本太高；
2. 浏览器渲染 SVG 用系统字体，中文一定正常；
3. 现场断网也能出图，成品里没有外部依赖。
"""
from __future__ import annotations

import re
import threading
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from ..output_layout import OutputNameError, output_path
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from ._columns import resolve_column

# 并行画图时“扫描编号 + 占名”必须是一个整体，否则多个线程会同时选中
# chart_1，只能靠 claim_path 退化成 chart_1_2；加锁后编号连续。
_CHART_LOCK = threading.Lock()

PALETTE = [
    "#378ADD", "#1D9E75", "#D85A30", "#7F77DD", "#BA7517",
    "#D4537E", "#5DCAA5", "#888780", "#185FA5", "#97C459",
]# 外部来源：无。色板是自选的一套低饱和分类色（没有从任何图表库搬运第三方的调色板），
# 排序是按「相邻两色在打印/投影下也能分开」试出来的，纯色值本身不受版权保护，
# 想换主题只改这一处即可；折线/散点里写死的 #378ADD 是主色，与 PALETTE[0] 保持一致。
# 本文件的 SVG 拼接、坐标映射、`_nice_max` 刻度取整、标签裁剪均为自写，
# 未使用 matplotlib / D3 / Chart.js 的代码。
FONT = "'Microsoft YaHei', 'PingFang SC', 'Hiragino Sans GB', sans-serif"


def _pairs(labels: list, values: list):
    """把标签和数值配成对，长度不一致立刻报错（`strict=True`）。

    为什么不写成裸 `zip`：两个列表都来自同一张表的两列，**理论上**一定等长。
    一旦不等长（取错列、过滤后没同步、聚合结果手改了），裸 `zip` 会静默截断 ——
    画出来的图少几根柱子、图例少几项，谁也不报错，用户只会觉得"数据不对"。
    宁可在这里抛 ValueError：报错会带文件名和行号，修错助手能直接指到这一行。
    """
    return zip(labels, values, strict=True)


def _esc(s) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _fmt(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    a = abs(f)
    if a >= 1e8:
        return f"{f / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{f / 1e4:.2f}万"
    if a >= 100:
        return f"{f:,.0f}"
    if a >= 1:
        return f"{f:.2f}"
    return f"{f:.4f}".rstrip("0").rstrip(".")


def _clip(s: str, n: int = 8) -> str:
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    exp = 10 ** (len(str(int(v))) - 1)
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * exp:
            return m * exp
    return 10 * exp


def _svg_bar(labels, values, title, x_label, y_label) -> str:
    W, H, ml, mr, mt, mb = 720, 400, 68, 32, 64, 78
    pw, ph = W - ml - mr, H - mt - mb
    vmin = min([0.0, *[float(v) for v in values]]) if values else 0.0
    vmax = max([0.0, *[float(v) for v in values]]) if values else 1.0
    if vmax == vmin:
        vmax = vmin + 1.0
    span = vmax - vmin

    def y_of(v: float) -> float:
        return mt + ph - (float(v) - vmin) / span * ph

    zero_y = y_of(0)
    n = max(len(labels), 1)
    slot = pw / n
    bw = min(slot * 0.6, 64)

    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="100%" '
        f'style="font-family:{FONT}">',
        f'<rect width="{W}" height="{H}" fill="#FFFFFF"/>',
        f'<text x="{ml}" y="34" font-size="17" font-weight="500" fill="#1F2328">{_esc(title)}</text>',
    ]
    for i in range(5):
        v = vmin + span * i / 4
        y = y_of(v)
        p.append(
            f'<line x1="{ml}" y1="{y:.1f}" x2="{ml + pw}" y2="{y:.1f}" '
            f'stroke="#E8E8E4" stroke-width="1"/>'
        )
        p.append(
            f'<text x="{ml - 10}" y="{y + 4:.1f}" text-anchor="end" font-size="11" '
            f'fill="#8A8A85">{_fmt(v)}</text>'
        )
    # 零轴单独加深：有负数时，柱子从 0 往上/往下画，基线不能还是画布底部。
    p.append(
        f'<line x1="{ml}" y1="{zero_y:.1f}" x2="{ml + pw}" y2="{zero_y:.1f}" '
        f'stroke="#B4B2A9" stroke-width="1"/>'
    )

    for i, (lab, v) in enumerate(_pairs(labels, values)):
        cx = ml + slot * i + slot / 2
        yv = y_of(v)
        top = min(zero_y, yv)
        h = max(abs(zero_y - yv), 0.5)
        color = PALETTE[i % len(PALETTE)]
        p.append(
            f'<rect x="{cx - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{h:.1f}" '
            f'rx="3" fill="{color}"/>'
        )
        label_y = yv - 7 if float(v) >= 0 else yv + 16
        p.append(
            f'<text x="{cx:.1f}" y="{label_y:.1f}" text-anchor="middle" font-size="11" '
            f'fill="#3C3C38">{_fmt(v)}</text>'
        )
        p.append(
            f'<text x="{cx:.1f}" y="{mt + ph + 22}" text-anchor="middle" font-size="12" '
            f'fill="#5F5E5A">{_esc(_clip(lab))}</text>'
        )

    if x_label:
        p.append(
            f'<text x="{ml + pw / 2}" y="{H - 14}" text-anchor="middle" font-size="12" '
            f'fill="#8A8A85">{_esc(x_label)}</text>'
        )
    if y_label:
        p.append(
            f'<text x="16" y="{mt + ph / 2}" font-size="12" fill="#8A8A85">{_esc(y_label)}</text>'
        )
    p.append("</svg>")
    return "".join(p)


def _svg_line(labels, values, title, x_label, y_label) -> str:
    W, H, ml, mr, mt, mb = 720, 400, 68, 32, 64, 78
    pw, ph = W - ml - mr, H - mt - mb
    vmin = min([0.0, *[float(v) for v in values]]) if values else 0.0
    vmax = max([0.0, *[float(v) for v in values]]) if values else 1.0
    if vmax == vmin:
        vmax = vmin + 1.0
    span = vmax - vmin

    def y_of(v: float) -> float:
        return mt + ph - (float(v) - vmin) / span * ph

    n = max(len(labels), 2)
    step = pw / (n - 1)

    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="100%" '
        f'style="font-family:{FONT}">',
        f'<rect width="{W}" height="{H}" fill="#FFFFFF"/>',
        f'<text x="{ml}" y="34" font-size="17" font-weight="500" fill="#1F2328">{_esc(title)}</text>',
    ]
    for i in range(5):
        v = vmin + span * i / 4
        y = y_of(v)
        p.append(
            f'<line x1="{ml}" y1="{y:.1f}" x2="{ml + pw}" y2="{y:.1f}" '
            f'stroke="#E8E8E4" stroke-width="1"/>'
        )
        p.append(
            f'<text x="{ml - 10}" y="{y + 4:.1f}" text-anchor="end" font-size="11" '
            f'fill="#8A8A85">{_fmt(v)}</text>'
        )
    pts = [(ml + step * i, y_of(v)) for i, v in enumerate(values)]
    d = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    p.append(
        f'<polyline points="{d}" fill="none" stroke="#378ADD" stroke-width="2.5" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
    )
    for i, (x, y) in enumerate(pts):
        p.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#378ADD"/>')
        if len(values) <= 12:
            p.append(
                f'<text x="{x:.1f}" y="{y - 10:.1f}" text-anchor="middle" font-size="11" '
                f'fill="#3C3C38">{_fmt(values[i])}</text>'
            )
            p.append(
                f'<text x="{x:.1f}" y="{mt + ph + 22}" text-anchor="middle" font-size="12" '
                f'fill="#5F5E5A">{_esc(_clip(labels[i]))}</text>'
            )
    if x_label:
        p.append(
            f'<text x="{ml + pw / 2}" y="{H - 14}" text-anchor="middle" font-size="12" '
            f'fill="#8A8A85">{_esc(x_label)}</text>'
        )
    p.append("</svg>")
    return "".join(p)


def _svg_pie(labels, values, title) -> str:
    W, H = 720, 400
    cx, cy, r = 215, 205, 118
    total = sum(v for v in values if v > 0) or 1

    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="100%" '
        f'style="font-family:{FONT}">',
        f'<rect width="{W}" height="{H}" fill="#FFFFFF"/>',
        f'<text x="68" y="34" font-size="17" font-weight="500" fill="#1F2328">{_esc(title)}</text>',
    ]
    import math

    angle = -math.pi / 2
    # 这一段只画扇形，标签留给下面的图例；`_lab` 表明不是漏写
    for i, (_lab, v) in enumerate(_pairs(labels, values)):
        if v <= 0:
            continue
        delta = (v / total) * 2 * math.pi
        a0, a1 = angle, angle + delta
        large = 1 if delta > math.pi else 0
        x0, y0 = cx + r * math.cos(a0), cy + r * math.sin(a0)
        x1, y1 = cx + r * math.cos(a1), cy + r * math.sin(a1)
        color = PALETTE[i % len(PALETTE)]
        if delta >= 2 * math.pi - 1e-6:
            p.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{color}"/>')
        else:
            p.append(
                f'<path d="M{cx},{cy} L{x0:.1f},{y0:.1f} A{r},{r} 0 {large} 1 '
                f'{x1:.1f},{y1:.1f} Z" fill="{color}" stroke="#FFFFFF" stroke-width="1.5"/>'
            )
        angle = a1

    ly = 118
    for i, (lab, v) in enumerate(_pairs(labels, values)):
        color = PALETTE[i % len(PALETTE)]
        pct = v / total * 100
        p.append(f'<rect x="400" y="{ly - 9}" width="11" height="11" rx="2" fill="{color}"/>')
        p.append(
            f'<text x="420" y="{ly}" font-size="12.5" fill="#3C3C38">'
            f"{_esc(_clip(lab, 10))}</text>"
        )
        p.append(
            f'<text x="600" y="{ly}" text-anchor="end" font-size="12" fill="#8A8A85">'
            f"{pct:.1f}%</text>"
        )
        ly += 26
    p.append("</svg>")
    return "".join(p)


class ChartArgs(BaseModel):
    source: str = Field(description="上一步 aggregate 的步骤 id（优先），或数据文件路径")
    chart_type: Literal["bar", "line", "pie"] = Field(default="bar", description="图表类型")
    x: str = Field(description="X 轴 / 类目列名")
    y: str = Field(description="Y 轴 / 数值列名")
    title: str = Field(default="", description="图表标题")
    y_label: str = Field(default="", description="Y 轴单位说明，可留空")


def _make_chart(
    ctx: ToolContext,
    source: str,
    chart_type: str = "bar",
    x: str = "",
    y: str = "",
    title: str = "",
    y_label: str = "",
) -> ToolResult:
    df = ctx.load_frame(source)

    # 模型会写人的列名（如"销售额"），而聚合结果内部叫 value —— 先做一次别名解析
    x = resolve_column(df, x)
    y = resolve_column(df, y)

    if not x or x not in df.columns:
        return ToolResult(
            ok=False,
            error_code="BAD_COLUMN",
            error=f"X 列 {x!r} 不存在；可用列：{list(map(str, df.columns))}",
        )
    if not y or y not in df.columns:
        return ToolResult(
            ok=False,
            error_code="BAD_COLUMN",
            error=f"Y 列 {y!r} 不存在；可用列：{list(map(str, df.columns))}",
        )

    work = df[[x, y]].copy()
    work[y] = pd.to_numeric(work[y], errors="coerce")
    work = work.dropna(subset=[y])
    if len(work) == 0:
        return ToolResult(
            ok=False,
            error_code="EMPTY",
            error=f"按 {x}/{y} 取数后为空，无法出图",
        )

    # 折线图的 X 是时间/数值时，必须先按 X 排序：CSV 里日期乱序时，
    # 连线会来回折，看起来像剧烈波动，实际只是行序问题。
    if chart_type == "line":
        try:
            if pd.api.types.is_numeric_dtype(work[x]):
                work = work.sort_values(x, kind="stable")
            else:
                parsed = pd.to_datetime(work[x], errors="coerce")
                if len(parsed) and bool(parsed.notna().all()):
                    work = (work.assign(_laser_sort=parsed)
                            .sort_values("_laser_sort", kind="stable")
                            .drop(columns="_laser_sort"))
        except (TypeError, ValueError):
            pass

    labels = [str(v) for v in work[x].tolist()]
    values = [float(v) for v in work[y].tolist()]
    title = title or f"{y} 按 {x} 分布"

    if chart_type == "pie":
        if any(v < 0 for v in values):
            return ToolResult(
                ok=False, error_code="BAD_ARGS",
                error="饼图不能表示负数；请改用柱状图/折线图，或先取绝对值并说明口径。",
            )
        svg = _svg_pie(labels, values, title)
    elif chart_type == "line":
        svg = _svg_line(labels, values, title, x, y_label)
    else:
        svg = _svg_bar(labels, values, title, x, y_label)

    # 取"编号最大值 + 1"，而不是"文件个数 + 1"：中途删掉一张图后按个数会撞名。
    #
    # 但"扫目录再写"本身不是原子的（2026-11-23 实测）：并行批里 8 个 make_chart
    # 同时跑，有 5 张算出同一个编号、互相覆盖，最后只剩 3 个文件，而每一步都返回
    # ok=True —— 用户看到的是"报告里少了几张图"，找不到任何报错。
    # 所以改成**先占名再写**：`open(..., "x")` 是 O_CREAT|O_EXCL（原子），
    # 抢到哪个编号用哪个，抢不到就 +1 重试。
    try:
        # 图表统一放 output/images/，和报告 HTML 分开。沿用 chart_1.svg、
        # chart_2.svg 的编号（旧计划和提示词都这么引用）；claim=True 保证
        # 并发同时画图也不会互相覆盖。
        with _CHART_LOCK:
            try:
                images_dir = ctx.sandbox.resolve_write("images")
                used = [int(m.group(1)) for p in images_dir.glob("chart_*.svg")
                        if (m := re.match(r"chart_(\d+)\.svg$", p.name))]
            except Exception:  # noqa: BLE001
                used = []
            no = max(used, default=0) + 1
            target = output_path(ctx, f"chart_{no}.svg", claim=True)
    except (OutputNameError, SandboxError) as e:
        return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                          error=str(e))
    name = target.name
    try:
        from ..atomic import atomic_write_text
        atomic_write_text(target, svg)
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    warnings = []
    notes: list[str] = []          # 只给人看，不触发重规划
    if len(values) > 1 and all(v == values[0] for v in values):
        # 图已经画出来了，重规划再画一次还是平线 —— 提示用户换维度就够了（2026-10-31）
        notes.append("各组数值完全相同，图表会是一条平线，分组维度可能无区分度")

    kind_cn = {"bar": "柱状图", "line": "折线图", "pie": "饼图"}[chart_type]
    return ToolResult(
        ok=True,
        data={"artifact": name, "chart_type": chart_type, "points": len(values)},
        summary=f"生成{kind_cn}：{title}（{len(values)} 个类目）",
        warnings=warnings,
        notes=notes,
        artifacts=[ctx.sandbox.rel(target)],
    )


TOOLS = [
    Tool(
        name="make_chart",
        description="把汇总表画成图表（内联 SVG），生成后可在 render_report 中引用",
        category="render",
        args_model=ChartArgs,
        fn=_make_chart,
        write=True,
    ),
]
