"""成品工具：把图表、表格和模型写的文字拼成一份可交付的 HTML 报告。

排版是确定性的（模板固定），模型只负责写 summary / conclusion 这类自然语言。
这个分工很重要：模型不擅长排版，一旦让它直接吐 HTML，成品质量会随机的。

外部来源：下方 `TEMPLATE` 与全部样式为本项目原创，未使用任何 CSS 框架或
开源报告模板；图表由 `chart.py` 手写 SVG 生成，不依赖图表库。
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

import pandas as pd
from pydantic import BaseModel, Field

from ..atomic import atomic_write_text
from ..output_layout import OutputNameError, output_path
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from .chart import _esc, _fmt


class ReportArgs(BaseModel):
    title: str = Field(description="报告标题")
    summary: str = Field(default="", description="开头的导语，2-4 句话概括结论")
    charts: list[str] = Field(default_factory=list,
                              description="要嵌入的图表：可写图片文件名（chart_1.svg），"
                                          "也可以直接写画图那一步的 id（如 s3）")
    tables: list[str] = Field(default_factory=list, description="要附上的明细表所在步骤 id")
    table_title: str = Field(default="汇总明细", description="明细表的小标题")
    conclusion: str = Field(
        default="",
        description=("结论与建议，可分行。规划阶段还不知道具体数字时，"
                     "这里只写口径/结构；具体数字交给 conclusion_from，"
                     "不要把猜的数字写死。"),
    )
    conclusion_from: list[str] = Field(
        default_factory=list,
        description=("结论引用的步骤 id（如 [\"s2\",\"s3\"]）。"
                     "工具会把这些步骤的真实结果（摘要/表格）拼成【数据结论】。"
                     "规划时不知道数字就填这里，不要在 conclusion 里编数字。"),
    )
    filename: str = Field(default="report.html", description="输出文件名")


TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    --ink:#1F2328; --ink2:#5F5E5A; --ink3:#8A8A85;
    --line:#E8E8E4; --bg:#FFFFFF; --soft:#F7F7F4; --accent:#185FA5;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
    font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB",-apple-system,sans-serif;
    line-height:1.7; }}
  .wrap {{ max-width:900px; margin:0 auto; padding:56px 32px 72px; }}
  .kicker {{ font-size:12px; letter-spacing:.18em; color:var(--accent); margin-bottom:14px; }}
  h1 {{ font-size:30px; line-height:1.35; font-weight:500; margin:0 0 12px; letter-spacing:-.01em; }}
  .meta {{ font-size:12.5px; color:var(--ink3); border-bottom:1px solid var(--line);
    padding-bottom:22px; margin-bottom:30px; }}
  .lead {{ font-size:15px; color:var(--ink2); background:var(--soft);
    border-left:3px solid var(--accent); border-radius:0 8px 8px 0;
    padding:18px 22px; margin:0 0 34px; white-space:pre-wrap; }}
  .kpis {{ display:flex; gap:14px; flex-wrap:wrap; margin:0 0 34px; }}
  .kpi {{ flex:1 1 150px; border:1px solid var(--line); border-radius:10px; padding:16px 18px; }}
  .kpi .k {{ font-size:12px; color:var(--ink3); margin-bottom:6px; }}
  .kpi .v {{ font-size:23px; font-weight:500; letter-spacing:-.02em; }}
  h2 {{ font-size:15px; font-weight:500; margin:38px 0 14px; color:var(--ink); }}
  .card {{ border:1px solid var(--line); border-radius:12px; padding:20px 20px 14px;
    margin-bottom:20px; background:#fff; }}
  .card svg {{ display:block; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th {{ text-align:left; font-weight:500; color:var(--ink2); background:var(--soft);
    padding:9px 12px; border-bottom:1px solid var(--line); white-space:nowrap; }}
  td {{ padding:9px 12px; border-bottom:1px solid var(--line); }}
  tr:last-child td {{ border-bottom:none; }}
  td.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  .concl {{ border:1px solid var(--line); border-radius:12px; padding:22px 24px;
    margin-top:34px; white-space:pre-wrap; font-size:14px; color:var(--ink2); }}
  .concl h2 {{ margin-top:0; }}
  footer {{ margin-top:46px; padding-top:18px; border-top:1px solid var(--line);
    font-size:12px; color:var(--ink3); }}
</style></head><body><div class="wrap">
  <div class="kicker">{kicker}</div>
  <h1>{title}</h1>
  <div class="meta">{meta}</div>
  {lead}
  {kpis}
  {charts}
  {table}
  {conclusion}
  <footer>本报告由 LAser 自动生成 · 运行编号 {run_id} · 所有数字由工具计算，文字由大模型撰写</footer>
</div></body></html>"""


def _table_html(df: pd.DataFrame, title: str) -> str:
    labels = dict(df.attrs.get("label_map", {}))
    df = df.head(30)
    num_cols = {c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])}
    head = "".join(f"<th>{_esc(labels.get(str(c), c))}</th>" for c in df.columns)
    rows = []
    for _, r in df.iterrows():
        tds = []
        for c in df.columns:
            v = r[c]
            cls = ' class="num"' if c in num_cols else ""
            tds.append(f"<td{cls}>{_esc(_fmt(v) if c in num_cols else v)}</td>")
        rows.append("<tr>" + "".join(tds) + "</tr>")
    note = "（最多展示前 30 行）" if len(df) >= 30 else ""
    return (
        f'<h2>{_esc(title)}{note}</h2><div class="card" style="padding:6px 0;overflow:auto">'
        f'<table><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def _kpis_html(frames: list[pd.DataFrame]) -> str:
    if not frames:
        return ""
    df = frames[0]
    attrs = getattr(df, "attrs", {}) or {}
    group_count = int(attrs.get("group_count") or len(df))
    cards = [("类目数", f"{group_count}")]
    if "value" in df.columns:
        s = pd.to_numeric(df["value"], errors="coerce")
        total = attrs.get("total_value")
        mean = attrs.get("mean_value")
        agg = str(attrs.get("agg") or "sum")
        total_label = {"mean": "均值", "max": "最大", "min": "最小"}.get(agg, "合计")
        cards.append((total_label, _fmt(total if total is not None else s.sum())))
        cards.append(("最高", _fmt(s.max())))
        if group_count > 1:
            cards.append(("平均", _fmt(mean if mean is not None else s.mean())))
    if len(cards) < 2:
        cards.append(("字段数", f"{len(df.columns)}"))
    inner = "".join(
        f'<div class="kpi"><div class="k">{_esc(k)}</div><div class="v">{_esc(v)}</div></div>'
        for k, v in cards
    )
    return f'<div class="kpis">{inner}</div>'


def _conclusion_from_steps(ctx: ToolContext, sids: list[str]) -> tuple[list[str], list[str]]:
    """把 `conclusion_from` 里的步骤结果压成几条带真实数字的结论。

    为什么要有这个参数：规划时模型还没执行 aggregate，写不出“最高区域是华东、
    金额 8,811,934.56”这种结论；硬写只能编。以前模型只能在
    “conclusion 留空 / 改用 export_document / 写死数字”之间猜，实测会陷入复读。
    现在给它一条正路：把步骤 id 填进来，由工具用真实结果补结论。

    只读取 `ctx.step_results`（循环在每步结束后写入），不重新算数据。
    找不到结果或结果失败的步骤单独返回，由调用方决定报错还是警告。
    """
    lines: list[str] = []
    missing: list[str] = []
    seen: set[str] = set()
    for raw in sids or []:
        sid = str(raw or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        res = ctx.step_results.get(sid)
        if res is None or not getattr(res, "ok", False):
            missing.append(sid)
            continue
        text = str(getattr(res, "summary", "") or "").strip()
        if not text:
            frame = getattr(res, "frame", None)
            if frame is not None and len(frame):
                try:
                    text = frame.head(3).to_string(index=False)
                except Exception:  # noqa: BLE001
                    text = ""
        if not text:
            missing.append(sid)
            continue
        if len(text) > 500:
            text = text[:499].rstrip() + "…"
        lines.append(f"- {sid}：{text}")
    return lines, missing


def _resolve_chart(ctx: ToolContext, name: str) -> Path | None:
    """找出模型引用的那张图。

    图表现在落在 `output/images/`（不再按 run 建目录），所以查找顺序是：
    显式虚拟路径 → 旧版本轮目录 → 新的分类目录 → 步骤产物里的同名文件。
    路径都由沙箱解析，绝对路径/UNC/`..` 不会被放行。
    """
    raw = str(name or "").strip().replace("\\", "/")
    if not raw:
        return None
    base = Path(raw).name
    candidates: list[Path] = []

    def add(path: Path | None) -> None:
        if path is not None and path not in candidates:
            candidates.append(path)

    # 1) 显式给了 output/…、绝对路径或步骤 id
    try:
        add(ctx.sandbox.resolve(raw, must_exist=True))
    except Exception:  # noqa: BLE001
        pass
    # 2) 旧版按 run 建目录时留下的路径（只用文件名，绝不拼原始 ../ 或绝对路径）
    for cand in (ctx.artifacts_dir / base,
                 ctx.artifacts_dir / f"{base}.svg"):
        add(cand)
    # 3) 新的分类目录
    for sub in ("images", "docs/html", "other"):
        try:
            root = ctx.sandbox.resolve_write(sub)
        except Exception:  # noqa: BLE001
            continue
        for cand in (root / base, root / f"{base}.svg"):
            add(cand)
    # 4) 本步骤产物清单里同名的图片（模型只给 `s3` 或裸文件名时）
    for paths in (ctx.step_artifacts or {}).values():
        for rel in paths or []:
            if Path(str(rel).replace("\\", "/")).name == base:
                try:
                    add(ctx.sandbox.resolve(str(rel), must_exist=True))
                except Exception:  # noqa: BLE001
                    continue
    for p in candidates:
        try:
            if p.is_file() and p.suffix.lower() in (
                    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp"):
                return p.resolve()
        except OSError:
            continue
    return None


def _charts_from_step(ctx: ToolContext, ref: str) -> list[Path]:
    """模型把 `charts` 写成**步骤 id**（`s3`）时，从该步骤的产物里挑图。

    为什么不硬把参数改成"只认步骤 id"：`charts` 也接受纯文件名更灵活
    （用户可能想嵌一张不是本步骤产出的图）。两种写法都认，代价只是多查一张表。

    只挑 svg/png —— 一步可能同时产出 csv，把 csv 当图嵌进 HTML 会变成乱码。
    """
    out: list[Path] = []
    for rel in ctx.step_artifacts.get(ref.strip(), []):
        p = _resolve_chart(ctx, rel)
        if p is not None and p.suffix.lower() in (".svg", ".png", ".jpg", ".jpeg"):
            out.append(p)
    return out


def _chart_block(path: Path) -> str:
    """把一张图变成可嵌进报告的 HTML。

    SVG 直接内联（保留矢量和文字）；PNG/JPEG 这类二进制图走 data URI ——
    以前这里一律 `read_text(encoding="utf-8")`，遇到 PNG 会抛
    UnicodeDecodeError，整份报告被判成程序内部错误。
    """
    suffix = path.suffix.lower()
    if suffix == ".svg":
        # 内联 SVG 会进入报告页面；模型/外部文件可能塞 script/onload/外链。
        # 用**白名单**重建一棵树，而不是删掉几个已知坏标签：未知标签/属性、
        # 事件、href/style、外部 url() 一律丢弃；DOCTYPE/ENTITY 直接拒绝。
        import re
        import xml.etree.ElementTree as ET

        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                raise ValueError("SVG 超过 2MB，拒绝内联；请先压缩或改用 PNG")
        except OSError as e:
            raise ValueError(f"SVG 读不到：{e}") from e
        raw = path.read_text(encoding="utf-8-sig")
        if re.search(r"(?i)<!DOCTYPE|<!ENTITY", raw):
            raise ValueError("SVG 含 DTD/ENTITY，拒绝内联")
        allowed_tags = {
            "svg", "g", "path", "rect", "circle", "ellipse", "line",
            "polyline", "polygon", "text", "tspan", "textPath", "title",
            "desc", "defs", "marker", "linearGradient", "radialGradient",
            "stop", "pattern", "clipPath", "mask", "use", "symbol", "a",
        }
        allowed_attrs = {
            "d", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx",
            "ry", "width", "height", "points", "viewBox", "preserveAspectRatio",
            "fill", "stroke", "stroke-width", "stroke-dasharray",
            "stroke-linecap", "stroke-linejoin", "opacity", "fill-opacity",
            "stroke-opacity", "font-size", "font-family", "font-weight",
            "font-style", "text-anchor", "dominant-baseline", "letter-spacing",
            "transform", "offset", "stop-color", "stop-opacity", "id",
            "marker-start", "marker-mid", "marker-end", "markerWidth",
            "markerHeight", "refX", "refY", "orient", "clip-path", "mask",
        }

        def _local(name: str) -> str:
            return str(name or "").split("}")[-1]

        def _value_ok(value: str) -> bool:
            low = str(value or "").lower()
            if "javascript:" in low or "data:" in low or "expression(" in low:
                return False
            for ref in re.findall(r"url\(\s*([^)]*)\)", low):
                if not ref.strip().strip("'\"").startswith("#"):
                    return False
            return True

        def _rebuild(node):
            tag = _local(node.tag)
            if tag not in allowed_tags:
                return None
            attrs = {}
            for key, value in (node.attrib or {}).items():
                name = _local(key)
                if name.lower().startswith("on") or name.lower() in (
                        "href", "style", "class"):
                    continue
                if name not in allowed_attrs or not _value_ok(value):
                    continue
                attrs[name] = value
            new = ET.Element(tag, attrs)
            new.text = node.text
            new.tail = node.tail
            for child in list(node):
                got = _rebuild(child)
                if got is not None:
                    new.append(got)
            return new

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            raise ValueError(f"SVG 不是合法 XML：{e}") from e
        if _local(root.tag) != "svg":
            raise ValueError("不是 SVG 图形")
        rebuilt = _rebuild(root)
        if rebuilt is None:
            raise ValueError("SVG 根节点不合法")
        rebuilt.set("xmlns", "http://www.w3.org/2000/svg")
        svg = ET.tostring(rebuilt, encoding="unicode")
        return f'<div class="card">{svg}</div>'
    import base64

    mime = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp",
    }.get(suffix)
    if not mime:
        raise ValueError(f"不支持的图表格式：{suffix}")
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("图表位图超过 8MB，拒绝内联；请压缩后再放报告")
    except OSError as e:
        raise ValueError(f"图表读不到：{e}") from e
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return (f'<div class="card"><img alt="{_esc(path.name)}" '
            f'src="data:{mime};base64,{b64}" style="max-width:100%;height:auto">'
            f'</div>')


def _render_report(
    ctx: ToolContext,
    title: str,
    summary: str = "",
    charts: list[str] | None = None,
    tables: list[str] | None = None,
    table_title: str = "汇总明细",
    conclusion: str = "",
    conclusion_from: list[str] | None = None,
    filename: str = "report.html",
) -> ToolResult:
    charts = charts or []
    tables = tables or []
    conclusion_from = conclusion_from or []
    warnings: list[str] = []

    chart_html = []
    missing_charts = []
    for name in charts:
        p = _resolve_chart(ctx, name)
        if p is not None:
            try:
                chart_html.append(_chart_block(p))
            except Exception:  # noqa: BLE001 —— 单张图坏了只跳过它，不把报告带下水
                missing_charts.append(name)
            continue
        found = _charts_from_step(ctx, name)
        if found:
            for q in found:
                try:
                    chart_html.append(_chart_block(q))
                except Exception:  # noqa: BLE001
                    missing_charts.append(name)
            continue
        missing_charts.append(name)

    frames, table_html = [], ""
    missing_tables = []
    for sid in tables:
        df = ctx.data_store.get(sid)
        if df is None:
            missing_tables.append(sid)
            continue
        frames.append(df)
        table_html += _table_html(df, table_title)

    # 规划时不知道数字的结论：从结论引用的步骤里补真实摘要。
    # 这是给模型的“正路”，避免它在 conclusion 留空 / 改用导出工具 / 写死数字
    # 之间反复猜（2026-12-04 A 组复读实测）。
    if conclusion_from:
        lines, missing = _conclusion_from_steps(ctx, conclusion_from)
        if missing:
            warnings.append(f"conclusion_from 里这些步骤没有可用结果：{missing}")
        if lines:
            derived = "【数据结论】\n" + "\n".join(lines)
            conclusion = (conclusion.strip() + "\n\n" + derived).strip() \
                if conclusion.strip() else derived
        elif not conclusion.strip():
            return ToolResult(
                ok=False, error_code="BAD_ARGS",
                error=f"conclusion_from 里的步骤没有可用结果：{missing}；"
                      "请填写已完成的 aggregate/contrast 步骤 id，或改用 conclusion 写口径。",
            )

    if not chart_html and not table_html and not (summary or conclusion):
        return ToolResult(
            ok=False,
            error_code="EMPTY_REPORT",
            error="报告没有任何内容：charts、tables、summary、conclusion 全为空",
        )

    # filename 允许带子目录（output_path 会按段校验并归到 output/docs/html/）；
    # 以前先过 safe_name 会把 "docs/html/报告.html" 拼成 "docshtml报告.html"。
    name = filename.strip() or "report.html"
    if not name.lower().endswith(".html"):
        name += ".html"

    html = TEMPLATE.format(
        kicker="数据分析报告",
        title=_esc(title),
        meta=f"生成时间 {_dt.datetime.now():%Y-%m-%d %H:%M} · 共 {len(chart_html)} 张图表 · "
        f"{len(frames)} 张明细表"
        + (f' · 原始任务「{_esc(ctx.task)}」' if ctx.task else ""),
        lead=f'<div class="lead">{_esc(summary)}</div>' if summary else "",
        kpis=_kpis_html(frames),
        charts="".join(chart_html),
        table=table_html,
        conclusion=f'<div class="concl"><h2>结论与建议</h2>{_esc(conclusion)}</div>'
        if conclusion
        else "",
        run_id=ctx.run_id,
    )

    # 占名再写：同一轮里已经有 report.html 时改存 report_2.html，
    # 而不是把上一份报告无声覆盖掉（2026-11-23，与 make_chart 同一个问题）。
    try:
        out = output_path(ctx, name, suffix=".html", claim=True)
    except (OutputNameError, SandboxError) as e:
        return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                          error=str(e))
    name = out.name
    try:
        atomic_write_text(out, html)
        if out.stat().st_size <= 0:
            raise OSError("写入后是 0 字节")
    except OSError as e:
        try: out.unlink(missing_ok=True)
        except OSError: pass
        return ToolResult(
            ok=False, error_code="FILE_LOCKED" if isinstance(e, PermissionError)
            else "EXPORT_FAILED",
            error=f"写不进报告 {out.name}：{e}",
        )

    if missing_charts:
        warnings.append(f"找不到图表 {missing_charts}，已在报告中跳过")
    if missing_tables:
        warnings.append(f"找不到数据表 {missing_tables}，已在报告中跳过")
    # 把结论原文塞进 summary：下游 planner/verify 只看得到 summary/board，
    # 看不到 HTML 里面；不暴露它就会反复猜“报告到底有没有写数字”。
    concl_preview = " ".join(str(conclusion or "").split())[:220]
    summary = f"生成报告 {name}（{len(chart_html)} 图 / {len(frames)} 表）"
    if concl_preview:
        summary += f"；结论：{concl_preview}"
    return ToolResult(
        ok=True,
        data={"artifact": name, "charts": len(chart_html), "tables": len(frames),
              "conclusion_from": len(conclusion_from),
              "conclusion_chars": len(str(conclusion or "")),
              "bytes": len(html.encode("utf-8"))},
        summary=summary,
        warnings=warnings,
        artifacts=[ctx.sandbox.rel(out)],
    )


TOOLS = [
    Tool(
        name="render_report",
        description=("把图表、明细表和文字组装成一份可下载的 HTML 报告（最终成品）。"
                     "规划时不知道数字就在 conclusion_from 填聚合/对比步骤 id，"
                     "工具会补真实数据结论；不要在 conclusion 里编数字。"),
        category="render",
        args_model=ReportArgs,
        fn=_render_report,
        write=True,
    ),
]
