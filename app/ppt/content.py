"""Turn analysis results into a clean deck story.

This module deliberately does not know how to draw PowerPoint shapes.  It
only decides what belongs on a slide.  The renderer in
`app.tools.pptx_render` handles geometry.
"""
from __future__ import annotations

import json
import re
from typing import Any

import pandas as pd

from .util import fmt_num as _fmt_num, pick_scenario as _pick_scenario
from .schema import (
    canonical_layout,
    clean_lines,
    clean_text,
    human_label,
    is_content_layout,
    is_debug_text,
    normalize_slide,
    parse_item_dict,
    slide_has_body,
    slide_text,
    split_item_text,
)

SEARCH_ONLY_MESSAGE = (
    "from_step 指向的是 web_search 结果。搜索结果只是资料，不是 PPT 正文。"
    "请先用 content 或 spec.slides 写出每页判断句标题和 3-5 条具体事实/数据，"
    "再引用 from_step 核对。可以按：封面、概况、发展历程、核心特色、"
    "关键数据、未来展望 组织。"
)

PPT_TEXT_DUMP_MESSAGE = (
    "from_step 指向的是 PPT 文本提取（含“第 N 页”/原表行），不能直接重排成新 PPT。"
    "要改现有 PPT 请用 edit_pptx 按页改；要重做请先用 content 写每页判断句标题"
    "和 3-5 条具体事实/数据，再生成。"
)


class DeckContentError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _parse_spec(spec: Any) -> dict:
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except json.JSONDecodeError:
            raise DeckContentError("BAD_ARGS", "spec 不是合法 JSON")
    if spec is None:
        return {}
    if isinstance(spec, list):
        # 模型有时直接给页面数组；等价于 {"slides": [...]}。
        spec = {"slides": spec}
    if not isinstance(spec, dict):
        raise DeckContentError("BAD_ARGS", "spec 必须是 JSON 对象")
    deck = dict(spec)
    if not deck.get("slides"):
        pages = deck.get("pages")
        if isinstance(pages, list) and pages:
            deck["slides"] = pages
    return deck


def _step_ids(raw: str) -> list[str]:
    return [x for x in re.split(r"[,，;；\s]+", str(raw or "").strip()) if x]


def _looks_like_ppt_dump(text: str) -> bool:
    """read_text 读旧 PPT 得到的逐页文本：`## 第 N 页` + 表格行/元信息。"""
    text = str(text or "")
    if not re.search(r"(?m)^\s*#{1,3}\s*第\s*\d+\s*页\s*$", text):
        return False
    for line in text.splitlines():
        body = line.strip()
        if not body or re.match(r"^#{1,3}\s+", body):
            continue
        if "|" in body or "｜" in body or is_debug_text(body):
            return True
    return False


def _step_kind(res: Any) -> str:
    data = res.data if res is not None and isinstance(res.data, dict) else {}
    if isinstance(data.get("results"), list) and data.get("engine"):
        return "search"
    if data.get("group_by") and data.get("metric"):
        return "aggregate"
    if data.get("shape") and data.get("columns") and data.get("head") is not None:
        return "read_table"
    if isinstance(data.get("text"), str):
        return "text"
    return "other"


def _result(ctx: Any, sid: str) -> Any:
    res = (getattr(ctx, "step_results", {}) or {}).get(sid)
    if res is None:
        raise DeckContentError(
            "NO_STEP_RESULT",
            f"没有 {sid} 这一步的结果（可能还没执行或已失败）。"
            "要么在它执行完之后再写，要么自己在 content 里写正文",
        )
    return res


def _read_table_scope(res: Any) -> tuple[dict, str]:
    data = res.data if isinstance(res.data, dict) else {}
    frame = getattr(res, "frame", None)
    shape = data.get("shape") or []
    rows = int(shape[0]) if len(shape) > 0 else (len(frame) if frame is not None else 0)
    cols = [str(c) for c in (data.get("columns") or [])]
    bullets: list[str] = []
    categories: list[str] = []
    if isinstance(frame, pd.DataFrame) and not frame.empty:
        for col in frame.columns:
            name = str(col)
            if name in ("日期", "date", "时间", "time"):
                values = frame[col].dropna().astype(str)
                if not values.empty:
                    bullets.append(f"时间范围：{values.min()} 至 {values.max()}")
            if frame[col].dtype == object and frame[col].nunique(dropna=True) <= 20:
                values = [str(x) for x in frame[col].dropna().unique()[:8]]
                if 1 < len(values) <= 20:
                    categories.append(name)
                    bullets.append(f"{name}：{'、'.join(values)}")
    if cols:
        bullets.append("字段：" + "、".join(cols[:8]) + ("…" if len(cols) > 8 else ""))
    title = (f"数据范围：{rows:,} 条记录，覆盖 {len(categories)} 个业务维度"
             if categories else f"数据范围：{rows:,} 条记录，{len(cols)} 个字段")
    slide = {
        "layout": "content",
        "title": title,
        "bullets": bullets[:6],
        "source": "数据说明（原始明细未直接上页）",
    }
    note = "read_table 只提取数据范围，原始明细和读取摘要不上页"
    return slide, note


def _aggregate_slides(res: Any) -> tuple[list[dict], dict | None, str]:
    data = res.data if isinstance(res.data, dict) else {}
    frame = getattr(res, "frame", None)
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        rows = data.get("table")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            frame = pd.DataFrame(rows)
    if not isinstance(frame, pd.DataFrame) or frame.empty or "value" not in frame.columns:
        return [], None, ""
    group_by = data.get("group_by") or []
    group_cols = [str(c) for c in group_by if str(c) in frame.columns][:2]
    if not group_cols:
        return [], None, ""
    metric = str(data.get("metric") or "数值")
    agg = str(data.get("agg") or "sum")
    labels = (getattr(frame, "attrs", {}) or {}).get("label_map") or {}
    metric_label = human_label("value", labels, metric)
    # “销量（合计）最高”读起来像口吃；标题里用去掉括号口径的短名。
    claim_metric = re.sub(r"（[^）]*）\s*$", "", metric_label).strip() or metric_label
    group_label = " / ".join(human_label(c, labels, c) for c in group_cols)
    work = frame[group_cols + ["value"]].copy()
    work["value"] = pd.to_numeric(work["value"], errors="coerce")
    work = work.dropna(subset=["value"]).sort_values("value", ascending=False)
    if work.empty:
        return [], None, ""
    work["_label"] = work[group_cols].astype(str).agg("/".join, axis=1)
    attrs = getattr(frame, "attrs", {}) or {}
    group_count = int(attrs.get("group_count") or len(work))
    is_total = agg in ("sum", "count")
    top = work.iloc[0]
    second = work.iloc[1] if len(work) > 1 else None
    tie = second is not None and float(top["value"]) == float(second["value"])
    top_label = str(top["_label"])
    second_label = str(second["_label"]) if second is not None else ""
    total = None
    share = 0.0
    top3_share = 0.0
    if is_total:
        total_attr = attrs.get("total_value")
        total = float(total_attr if total_attr is not None else work["value"].sum())
        share = (float(top["value"]) / total * 100) if total else 0.0
        top3_attr = attrs.get("top3_share")
        if top3_attr is not None:
            top3_share = float(top3_attr)
        else:
            top3 = float(work.head(3)["value"].sum())
            top3_share = (top3 / total * 100) if total else 0.0

    if is_total:
        total_label = metric_label if "合计" in metric_label else f"{metric_label}合计"
    else:
        total_label = metric_label
    if tie:
        kpi_title = f"{group_label}对比：前 {len(work)} 名差距不大"
        chart_title = f"{group_label}对比"
        if is_total:
            insight_text = (f"前 3 名合计占 {top3_share:.1f}%；"
                            "各组差距不大，建议结合销售额/利润再看。")
        else:
            insight_text = f"各组{claim_metric}差距不大；当前口径为 {agg}，不计算占比。"
    else:
        kpi_title = f"{top_label}的{claim_metric}最高，为 {_fmt_num(top['value'])}"
        chart_title = f"{group_label}对比：{top_label}领先"
        if is_total:
            insight_text = (f"{top_label}贡献 {share:.1f}% 的{claim_metric}"
                            + (f"；{second_label}次之。"
                               if second is not None else "。"))
        else:
            insight_text = (f"{top_label}的{claim_metric}最高，为 "
                            f"{_fmt_num(top['value'])}；当前口径为 {agg}，不计算占比。")
    if is_total:
        kpis = [
            {"label": total_label, "value": _fmt_num(total),
             "desc": f"按{group_label}汇总"},
            {"label": f"最高{group_label}", "value": top_label,
             "desc": f"{_fmt_num(top['value'])}"},
            {"label": "最高占比", "value": f"{share:.1f}%",
             "desc": f"{top_label}贡献"},
            {"label": f"{group_label}数量", "value": str(group_count),
             "desc": f"共 {group_count} 组，图表展示前 {min(len(work), 8)} 组"},
        ]
    else:
        kpis = [
            {"label": f"最高{group_label}", "value": top_label,
             "desc": f"{claim_metric}最高"},
            {"label": f"最高{claim_metric}", "value": _fmt_num(top["value"]),
             "desc": f"口径：{agg}"},
            {"label": f"{group_label}数量", "value": str(group_count),
             "desc": f"共 {group_count} 组，不做占比"},
        ]
    kpi = {
        "layout": "kpi",
        "title": kpi_title,
        "kpis": kpis,
        "insight": insight_text,
        "source": f"按{group_label}汇总{metric_label}",
    }

    chart_values = [float(v) for v in work.head(8)["value"].tolist()]
    chart_cats = [str(v) for v in work.head(8)["_label"].tolist()]
    chart = {
        "layout": "chart",
        "title": chart_title,
        "chart": {
            "type": "column",
            "categories": chart_cats,
            "series": [{"name": metric_label, "values": chart_values}],
            "data_labels": True,
        },
        "insight": insight_text,
        "source": f"按{group_label}汇总{metric_label}",
    }

    findings = {
        "group_label": group_label,
        "metric_label": claim_metric,
        "top": top_label,
        "top_value": float(top["value"]),
        "second": second_label,
        "share": share,
        "total": total,
        "top3_share": top3_share,
        "agg": agg,
    }
    note = f"{group_label} × {metric_label}：KPI + 图表，未输出原始明细"
    return [kpi, chart], findings, note


def _looks_like_code_task(task: str) -> bool:
    low = str(task or "").lower()
    return any(k in low for k in ("代码", "编程", "技术分享", "技术方案", "api", "函数",
                                  "接口文档", "sdk", "教程", "开发", "工程实践", "code"))


def _code_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return bool(re.match(
        r"(def |class |import |from .+ import |return |if |for |while |try:|except |"
        r"async def |await |function |const |let |var |console\.|#include|"
        r"SELECT |INSERT |UPDATE |DELETE |curl |pip |npm |git |docker |"
        r"</?[a-zA-Z][^>]*>|\\{|\\}|\$ )", s))


def _markdown_slides(text: str, *, max_bullets: int = 8,
                     prefer_cards: bool = False,
                     allow_code: bool = False) -> list[dict]:
    slides: list[dict] = []
    section = ""
    current: dict | None = None
    bullets: list[str] = []
    table_rows: list[list[str]] = []

    def flush() -> None:
        nonlocal current, bullets, table_rows
        if current is None:
            return
        base = dict(current)
        title = str(base.get("title") or "")
        if bullets:
            # 以前 bullets[:max_bullets] 会把多出来的正文直接丢掉：用户要求
            # “写详细一点”，结果还是 5 条。这里按 max_bullets 续页，细节不丢。
            chunks = [bullets[i:i + max_bullets]
                      for i in range(0, len(bullets), max_bullets)]
            # 4 条/页时 5 条会拆成 4+1，最后一页只剩一条，很难看；尾页少于
            # 3 条就并回上一页（宁可略多一点，也不要孤零零一行）。
            if len(chunks) > 1 and len(chunks[-1]) < 3:
                chunks[-2].extend(chunks[-1])
                chunks.pop()
            for idx, chunk in enumerate(chunks):
                page = dict(base)
                page.pop("items", None)
                page.pop("bullets", None)
                if idx:
                    page["title"] = f"{title}（续" + ("" if idx == 1 else str(idx)) + "）"
                if (2 <= len(chunk) <= 4 and not table_rows
                        and (prefer_cards or (len(slides) + idx) % 2 == 1)):
                    page["layout"] = "cards"
                    page["items"] = chunk
                else:
                    page["layout"] = "content"
                    page["bullets"] = chunk
                slides.append(page)
        if table_rows:
            if len(table_rows) > 9:  # header + 8 data rows
                raise DeckContentError(
                    "BAD_CONTENT",
                    "正文里的表格超过 8 行。请先聚合，或只保留前 8 行；"
                    "PPT 不是原始明细的容器。",
                )
            page = dict(base)
            page.pop("items", None)
            page.pop("bullets", None)
            page["layout"] = "table"
            page["table"] = {
                "columns": table_rows[0],
                "rows": table_rows[1:],
            }
            slides.append(page)
        current, bullets, table_rows = None, [], []

    code_mode = False
    code_lang = ""
    code_lines: list[str] = []
    code_title = ""
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            if code_mode:
                code_lines.append("")
            continue
        fence = re.match(r"^\s*```\s*([a-zA-Z0-9_+-]*)\s*$", line)
        if fence:
            if not code_mode:
                if allow_code:
                    code_title = str((current or {}).get("title") or section or "代码示例")
                    flush()
                code_mode = True
                code_lang = fence.group(1) or ""
                code_lines = []
            else:
                code_mode = False
                body = "\n".join(code_lines).strip("\n")
                if allow_code and body:
                    slides.append({
                        "layout": "code",
                        "title": f"{code_title} · 代码示例" if code_title else "代码示例",
                        "code": body[:4000], "language": code_lang,
                        "section": section or code_title,
                    })
                    current = {"layout": "content", "title": f"{code_title}（补充）",
                               "section": section or code_title}
            continue
        if code_mode:
            code_lines.append(line)
            continue
        heading = re.match(r"^(#{1,3})\s+(.+)$", line.strip())
        if heading:
            flush()
            title = clean_text(heading.group(2))
            # PPT 文本提取里的“## 第 3 页”只是页码标记，不是页面标题。
            if re.fullmatch(r"第\s*[0-9一二三四五六七八九十百]+\s*页", title):
                continue
            if is_debug_text(title) or title in ("要点", "数据表", "搜索结果"):
                section = title if heading.group(1) == "#" else section
                continue
            if heading.group(1) == "#" and not section:
                section = title
                page_title = title
                if page_title in ("要点", "数据表", "结论", "总结", "正文", "明细"):
                    page_title = "核心发现"
                current = {"layout": "content", "title": page_title,
                           "section": title}
                continue
            current = {"layout": "content", "title": title,
                       "section": section or title}
            continue
        if current is None:
            current = {"layout": "content", "title": "核心发现",
                       "section": section or "核心发现"}
        if line.strip().startswith("|") and line.strip().endswith("|"):
            cells = [clean_text(c) for c in line.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                continue
            table_rows.append(cells)
            continue
        if not allow_code and _code_line(line):
            # 非技术主题里的代码/命令不是演示内容；宁可丢掉，也不能糊进正文。
            continue
        if re.match(r"^\s*[-*]\s+", line):
            value = clean_text(re.sub(r"^\s*[-*]\s+", "", line))
            if value and not is_debug_text(value):
                bullets.append(value)
            continue
        value = clean_text(line)
        if value and not is_debug_text(value):
            bullets.append(value)
    flush()

    # A markdown body with only "# Section" headings would otherwise lose
    # everything. 不伪造“（正文为空，请补充具体事实）”占位句：那会一路
    # 生成看起来完整的空壳页，还会让 QA 以为有正文。没有正文就明确报错。
    if not slides and section:
        raise DeckContentError(
            "NEED_SYNTHESIS",
            f"「{section}」只有章节标题，没有可上页的正文或数据。"
            "请补 content（判断句标题 + 3-5 条事实），或先 aggregate。",
        )
    return slides


def _conclusion(findings: list[dict], title: str) -> dict:
    if findings:
        main = findings[0]
        if float(main.get("share") or 0) > 0:
            statement = (f"{main['top']}是{main['metric_label']}最高的{main['group_label']}，"
                         f"贡献 {main['share']:.1f}%。")
        else:
            statement = (f"{main['top']}是{main['metric_label']}最高的{main['group_label']}，"
                         f"口径为 {main.get('agg') or '汇总'}。")
        actions = [
            f"把资源向高贡献的{main['group_label']}倾斜",
            f"对低贡献{main['group_label']}做结构优化",
            "用图表跟踪变化，每页只讲一个结论",
        ]
    else:
        statement = "先写结论，再放证据；PPT 不是执行日志的容器。"
        actions = ["补充聚合结果", "每页一个判断句标题", "图表只保留关键对比"]
    return {
        "layout": "conclusion",
        "title": "结论与建议",
        "statement": statement,
        "actions": actions,
        "source": "基于本报告中的聚合结果",
    }


_YEAR_RE = re.compile(
    r"([12]\d{3}\s*年?|(?:19|20)\d{2}\s*年?|第[一二三四五六七八九十百]+阶段|第\s*\d+\s*阶段)")
_LAYOUT_WORDS = {
    "timeline": ("历史", "沿革", "发展", "历程", "时间线", "演变", "阶段"),
    "process": ("流程", "步骤", "实施", "路径", "做法", "操作", "工序",
                "顺序", "路线", "游览", "首先", "然后", "接着",
                "第一步", "下一步"),
    "architecture": ("架构", "分层", "模块", "体系", "结构", "关系",
                     "格局", "布局", "分区", "组成", "构成"),
    "comparison": ("对比", "比较", "优劣", "区别", "差异", "前后", "现状"),
}


def _bullet_pair(line: Any) -> tuple[str, str]:
    """`标题：说明` 或 dict-repr 都统一成 (标题, 说明)。"""
    return split_item_text(line)


def _item_dict(value: Any) -> dict:
    """把字符串/ dict 统一成可渲染条目，保留 time/label 等扩展字段。"""
    if isinstance(value, dict):
        item = dict(value)
        head, desc = split_item_text(item)
        if head:
            item["title"] = head
        if desc:
            item["desc"] = desc
        return item
    parsed = parse_item_dict(value)
    if parsed is not None:
        if parsed.get("_invalid_repr"):
            return {}
        item = dict(parsed)
        head, desc = split_item_text(item)
        if head:
            item["title"] = head
        if desc:
            item["desc"] = desc
        return item
    head, desc = split_item_text(value)
    if not head and not desc:
        return {}
    return {"title": head, "desc": desc}


def _item_text(value: Any) -> str:
    item = _item_dict(value)
    if not item:
        return ""
    return " ".join(str(item.get(k) or "").strip()
                    for k in ("time", "title", "desc", "label", "value")
                    if str(item.get(k) or "").strip())


def _number_of(line: Any) -> tuple[str, str]:
    """`游客量：1200 万` → (1200 万, 游客量)。没有数字返回空。"""
    text = _item_text(line) or clean_text(line)
    m = re.search(r"[-+]?\d[\d,.]*\s*(?:%|％|万|亿|千|元|人|次|年|公里|米|项|个)?", text)
    if not m:
        return "", ""
    value = m.group(0).strip()
    label = (text[:m.start()] + text[m.end():]).strip(" ：:，,。.;；")
    return value, label


def _infer_page_layout(page: dict) -> dict:
    """按页面语义选版式，而不是所有页都套 content/cards。

    关系型内容（时间、流程、层级、对比、指标）本就有各自的结构；继续塞成
    一张项目符号列表，读者看不出它们之间的关系，也是“排版乱”的主因。

    注意：items 可能是 dict，也可能是被模型序列化成字符串的 dict-repr。
    这里必须先归一成 (title, desc)，绝不能 str(dict) 后再按冒号拆——那会把
    `{'title'` 当成标题。
    """
    layout = canonical_layout(page.get("layout"))
    if layout not in ("content", "cards", "text", ""):
        return page
    raw_bullets = page.get("bullets") if isinstance(page.get("bullets"), list) else []
    raw_items = page.get("items") if isinstance(page.get("items"), list) else []
    source = raw_items or raw_bullets
    items = [x for x in (_item_dict(v) for v in source) if x]
    if not items:
        return page
    # bullets 和 items 分别归一，不互相重建；两者并存时以 items 作为
    # 关系版式的结构化输入，避免 content 合并把 cards 原条目覆盖掉。
    if raw_bullets:
        page["bullets"] = [
            f"{clean_text(x.get('title'))}：{clean_text(x.get('desc'))}"
            if clean_text(x.get("desc")) else clean_text(x.get("title"))
            for x in [y for y in (_item_dict(v) for v in raw_bullets) if y]
        ]
    if raw_items:
        page["items"] = items
    lines = [_item_text(x) for x in items]
    title = clean_text(page.get("title"))
    section = clean_text(page.get("section"))
    blob = (title + " " + section).strip()
    item_blob = " ".join(lines)

    if (any(k in blob for k in ("引言", "引用", "观点", "一句话"))
            and 1 <= len(items) <= 2):
        first = items[0]
        statement = clean_text(first.get("desc") or first.get("title"))
        page.update({"layout": "quote", "statement": statement,
                     "actions": items[1:]})
        page.pop("bullets", None)
        page.pop("items", None)
        return page

    if any(k in blob for k in ("矩阵", "四象限", "优先级", "分类矩阵")) and len(items) == 4:
        page.update({"layout": "matrix", "items": items})
        page.pop("bullets", None)
        return page

    if len(items) < 2:
        return page

    timeline = [_YEAR_RE.search(_item_text(x)) for x in items]
    if sum(1 for m in timeline if m) >= 2 and any(
            k in blob for k in _LAYOUT_WORDS["timeline"]):
        timeline_items = []
        for item, m in zip(items, timeline):
            head = clean_text(item.get("title"))
            desc = clean_text(item.get("desc"))
            time = clean_text(item.get("time"))
            if not time and m:
                time = m.group(1).strip()
            head_m = _YEAR_RE.search(head) if head else None
            if head_m:
                head = (head[:head_m.start()] + head[head_m.end():]).strip(
                    " ：:，,。.;；—–")
            if not head and desc:
                head, desc = _bullet_pair(desc)
            timeline_items.append({"time": time, "title": head, "desc": desc})
        page.update({"layout": "timeline", "items": timeline_items})
        page.pop("bullets", None)
        return page

    process_signal = any(k in blob for k in _LAYOUT_WORDS["process"]) or any(
        k in item_blob for k in ("顺序", "路线", "流程", "步骤", "首先",
                                 "然后", "接着", "第一步", "下一步"))
    # 只按 title/section 判断层级，避免“低成本接入大模型能力”这类描述里的
    # “能力”把应用价值页误判成架构页。
    architecture_signal = any(k in blob for k in _LAYOUT_WORDS["architecture"])
    if process_signal and not architecture_signal:
        page.update({"layout": "process", "items": items[:5]})
        page.pop("bullets", None)
        return page
    if architecture_signal:
        for i, item in enumerate(items[:5], 1):
            if not str(item.get("desc") or "").strip():
                item["label"] = f"0{i}"
        page.update({"layout": "architecture", "layers": items[:5]})
        page.pop("bullets", None)
        page.pop("items", None)
        return page

    if any(k in blob for k in _LAYOUT_WORDS["comparison"]) and len(items) >= 4:
        left_keys = ("现状", "过去", "优点", "优势", "机会", "保留")
        right_keys = ("目标", "未来", "缺点", "劣势", "风险", "改进")
        left: list[dict] = []
        right: list[dict] = []
        for item in items:
            head = clean_text(item.get("title"))
            if any(k in head for k in left_keys):
                left.append(item)
            elif any(k in head for k in right_keys):
                right.append(item)
        if len(left) >= 2 and len(right) >= 2:
            page.update({"layout": "comparison", "columns": [
                {"title": "现状 / 优势", "items": left},
                {"title": "目标 / 改进", "items": right},
            ]})
            page.pop("bullets", None)
            page.pop("items", None)
            return page

    nums = [_number_of(x) for x in items]
    if (len(items) >= 2 and sum(1 for v, _ in nums if v) >= 2
            and any(k in blob for k in ("数据", "指标", "规模", "成果", "增长", "比例"))):
        kpis = []
        for item, (value, label) in zip(items, nums):
            if not value:
                continue
            kpis.append({"label": label or title[:16], "value": value,
                         "desc": _item_text(item) if label else ""})
        if len(kpis) >= 2:
            page.update({"layout": "kpi", "kpis": kpis[:4]})
            page.pop("bullets", None)
            page.pop("items", None)
            return page

    return page


def _page_body_lines(page: dict) -> list[str]:
    """把任意正文槽位压成可回退的要点，用于关系版式缺字段时的降级。"""
    for key in ("bullets", "paragraphs", "text", "statement"):
        value = page.get(key)
        if isinstance(value, str) and value.strip():
            return [clean_text(x) for x in value.splitlines() if clean_text(x)]
        if isinstance(value, list) and value:
            return [x for x in (clean_text(v.get("title") if isinstance(v, dict) else v)
                                for v in value) if x]
    if isinstance(page.get("items"), list):
        return [text for text in (_item_text(x) for x in page["items"]) if text]
    if isinstance(page.get("kpis"), list):
        return [text for text in (
            "：".join(x for x in (clean_text(k.get("label")),
                                  clean_text(k.get("value")),
                                  clean_text(k.get("desc"))) if x)
            for k in page["kpis"] if isinstance(k, dict)) if text]
    if isinstance(page.get("columns"), list):
        out = []
        for col in page["columns"]:
            if not isinstance(col, dict):
                continue
            head = clean_text(col.get("title"))
            for item in col.get("items") or []:
                text = _item_text(item)
                if text:
                    out.append(f"{head}：{text}" if head else text)
        return out
    return []


def _repair_page_shape(page: dict) -> dict | None:
    """关系版式缺字段时降级，不再让 BAD_CONTENT 反复失败。

    LLM 经常写 `layout=timeline` 却只给 bullets，或 `layout=kpi` 把
    “大幅降低”当 value。这里先尝试重建关系版式，失败就退回 content/cards。
    """
    if not isinstance(page, dict):
        return page
    layout = canonical_layout(page.get("layout") or page.get("type"))
    lines = _page_body_lines(page)

    def fallback() -> dict | None:
        if not lines:
            return None
        candidate = dict(page)
        candidate["layout"] = "content"
        candidate["bullets"] = lines
        for key in ("items", "layers", "columns", "kpis", "milestones",
                    "left", "right", "statement", "paragraphs"):
            candidate.pop(key, None)
        fixed = _infer_page_layout(candidate)
        if canonical_layout(fixed.get("layout")) == "content" and 2 <= len(lines) <= 4:
            fixed["layout"] = "cards"
            fixed["items"] = [dict(zip(("title", "desc"), _bullet_pair(x)))
                              for x in lines[:4]]
            fixed.pop("bullets", None)
        return fixed

    if layout == "timeline" and not page.get("items") and not page.get("milestones"):
        return fallback() or page
    if layout == "cards" and len(page.get("items") or []) > 4:
        page = dict(page)
        page["layout"] = "content"
        page["bullets"] = [text for text in (_item_text(x)
                                             for x in page["items"]) if text]
        page.pop("items", None)
        return page
    if layout in ("comparison", "compare", "versus", "before_after") and not (
            page.get("columns") or (page.get("left") and page.get("right"))):
        return fallback() or page
    if layout == "kpi":
        kpis = page.get("kpis") or page.get("metrics") or page.get("items") or []
        values = []
        for x in kpis:
            if isinstance(x, dict):
                values.append(str(x.get("value") or ""))
            else:
                values.append(str(x or ""))
        if not any(any(ch.isdigit() for ch in v) for v in values):
            if kpis:
                items = []
                for x in kpis:
                    if isinstance(x, dict):
                        label = clean_text(x.get("label") or x.get("title") or "指标")
                        desc = " ".join(part for part in (
                            clean_text(x.get("value")), clean_text(x.get("desc")))
                            if part)
                        items.append({"title": label, "desc": desc})
                    elif clean_text(x):
                        items.append({"title": clean_text(x), "desc": ""})
                page = dict(page)
                page.update({"layout": "cards", "items": items})
                page.pop("kpis", None)
                page.pop("metrics", None)
                if items:
                    return page
            return fallback() or page
    if layout in ("process", "steps", "workflow") and not page.get("items"):
        return fallback() or page
    if layout in ("architecture", "layers", "stack") and not (
            page.get("layers") or page.get("items")):
        return fallback() or page
    if layout in ("matrix", "grid", "capability_matrix") and not page.get("items"):
        return fallback() or page
    return page


def _repair_layout_pages(pages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for page in pages:
        fixed = _repair_page_shape(page)
        if fixed is None:
            continue
        if is_content_layout(fixed) and not slide_has_body(fixed):
            continue
        out.append(fixed)
    return out


def _split_long_pages(pages: list[dict], max_bullets: int = 6) -> list[dict]:
    """显式 slides 里一页塞了 8-12 条时，拆成续页，而不是让渲染器压小字号。"""
    out: list[dict] = []
    for page in pages:
        bullets = page.get("bullets") if isinstance(page, dict) else None
        if (isinstance(bullets, list) and len(bullets) > max_bullets
                and is_content_layout(page)):
            title = str(page.get("title") or "")
            for idx in range(0, len(bullets), max_bullets):
                part = dict(page)
                part["bullets"] = bullets[idx:idx + max_bullets]
                if idx:
                    part["title"] = f"{title}（续" + ("" if idx <= max_bullets else str(idx // max_bullets)) + "）"
                out.append(part)
        else:
            out.append(page)
    return out


def _infer_layouts(pages: list[dict]) -> list[dict]:
    out = []
    for page in pages:
        if isinstance(page, dict):
            out.append(_infer_page_layout(page))
        else:
            out.append(page)
    return out


def _ensure_structure(slides: list[dict], title: str, subtitle: str,
                      findings: list[dict],
                      layout_prefs: dict | None = None) -> list[dict]:
    pages = [s for s in slides if isinstance(s, dict)]
    if not pages or pages[0].get("layout") not in (
            "cover", "title", "hero", "opening"):
        pages.insert(0, {"layout": "cover", "title": title or "演示文稿",
                         "subtitle": subtitle})
    content = [s for s in pages if is_content_layout(s)]
    # 真章节分隔页：内容多时用实际章节名做视觉节奏，而不是所有页同一个背景。
    has_section = any(str(s.get("layout") or "").lower()
                      in ("section", "divider") for s in pages)
    sections: list[str] = []
    for s in content:
        sec = str(s.get("section") or "").strip()
        if sec and sec not in sections:
            sections.append(sec)
    if not has_section and len(content) >= 6 and 3 <= len(sections) <= 6:
        seen: set[str] = set()
        inserts: list[tuple[int, dict]] = []
        for idx, s in enumerate(pages):
            sec = str(s.get("section") or "").strip()
            if not sec or sec in seen:
                continue
            seen.add(sec)
            if len(seen) > 1:
                inserts.append((idx, {
                    "layout": "section", "title": sec,
                    "subtitle": "本章要点",
                }))
        for off, (idx, page) in enumerate(inserts):
            pages.insert(idx + off, page)
    if len(content) >= 3 and not any(
            s.get("layout") in ("agenda", "catalog", "toc", "contents")
            for s in pages):
        pages.insert(1, {
            "layout": "agenda", "title": "目录",
            "items": [{"title": str(s.get("title") or "")[:28],
                       "desc": str(s.get("section") or "")[:32]}
                      for s in content[:6]],
        })
    has_section = any(str(s.get("layout") or "").lower()
                      in ("section", "divider") for s in pages)
    has_data = any(str(s.get("layout") or "").lower()
                   in ("kpi", "chart", "chart_insight", "table", "data")
                   for s in content)
    if ((layout_prefs or {}).get("section_pages") and not has_section
            and not sections and len(content) >= 5 and has_data):
        first_idx = next((i for i, s in enumerate(pages)
                          if is_content_layout(s)), None)
        if first_idx is not None:
            pages.insert(first_idx, {
                "layout": "section", "title": "数据概览",
                "subtitle": "先看结果，再看结构",
            })
            content_idxs = [i for i, s in enumerate(pages)
                            if is_content_layout(s)]
            if len(content_idxs) >= 4:
                mid = content_idxs[(len(content_idxs) + 1) // 2]
                pages.insert(mid, {
                    "layout": "section", "title": "结构分析",
                    "subtitle": "把差异拆开看",
                })
    real_content = [
        s for s in pages
        if is_content_layout(s) and str(s.get("layout") or "").lower()
        not in ("conclusion", "summary", "closing", "statement")
    ]
    # 没有真正正文时不要自动补“结论”，否则封面/章节会被伪装成完整 deck。
    # 没有 findings 时也不写内部提示词式的套话，让内容缺结论变成可见 warning。
    if real_content and findings and not any(
            s.get("layout") in ("conclusion", "summary", "closing",
                                "statement") for s in pages):
        pages.append(_conclusion(findings, title))
    # Deduplicate exact duplicate titles from repeated aggregate steps.
    seen: set[str] = set()
    deduped: list[dict] = []
    for page in pages:
        # 同名不同正文不能当成重复页丢掉；只去真正的完全重复。
        key = (f"{page.get('layout')}|{page.get('title')}|"
               f"{slide_text(page)[:200]}")
        if key in seen:
            continue
        seen.add(key)
        deduped.append(page)
    return deduped


def _build_from_sources(ctx: Any, *, title: str, subtitle: str,
                        content: str, from_step: str,
                        tables: list[str] | None,
                        notes: list[str],
                        layout_prefs: dict | None = None) -> dict:
    layout_prefs = layout_prefs or {}
    max_bullets = max(3, min(6, int(layout_prefs.get("max_bullets") or 6)))
    preferred = set(layout_prefs.get("preferred_layouts") or [])
    prefer_cards = "cards" in preferred
    requested: list[str] = []
    for sid in _step_ids(from_step) + list(tables or []):
        if sid and sid not in requested:
            requested.append(sid)
    if not requested and not str(content or "").strip():
        raise DeckContentError(
            "BAD_ARGS",
            "没有内容：请给 content，或用 from_step/tables 引用聚合步骤；"
            "read_table 的读取摘要和原始明细不会直接上页。",
        )

    kinds: dict[str, str] = {}
    scopes: list[dict] = []
    aggregates: list[dict] = []
    findings: list[dict] = []
    text_blocks: list[str] = []
    for sid in requested:
        res = _result(ctx, sid)
        kind = _step_kind(res)
        kinds[sid] = kind
        if kind == "search":
            continue
        if kind == "read_table":
            scope, note = _read_table_scope(res)
            scopes.append(scope)
            notes.append(f"{sid}: {note}")
            continue
        if kind == "aggregate":
            pages, finding, note = _aggregate_slides(res)
            aggregates.extend(pages)
            if finding:
                findings.append(finding)
            if note:
                notes.append(f"{sid}: {note}")
            continue
        data = res.data if isinstance(res.data, dict) else {}
        text = data.get("text")
        if isinstance(text, str) and text.strip():
            text_blocks.append(text)

    allow_code = _looks_like_code_task(getattr(ctx, "task", "") if ctx else "")
    content_slides = (
        _markdown_slides(content, max_bullets=max_bullets,
                         prefer_cards=prefer_cards, allow_code=allow_code)
        if str(content or "").strip() else []
    )
    if not content_slides and text_blocks:
        content_slides = _markdown_slides(
            "\n\n".join(text_blocks), max_bullets=max_bullets,
            prefer_cards=prefer_cards, allow_code=allow_code)

    # read_text 读 PPT 得到的是逐页文本（“## 第 N 页”+ 页面上的原表行）。
    # 带管道符表格行或“597 行 × 7 列”这类元信息的，是旧稿的逐页转储；
    # 直接重排只会得到空壳页。要改旧稿请用 edit_pptx。
    # 注意：即使同时有 aggregates，也不能把 dump 里的原表行当正文 —— 那只是
    # 把旧稿又抄了一遍，不是分析结论。
    ppt_dump = any(_looks_like_ppt_dump(t) for t in text_blocks)
    if ppt_dump and not str(content or "").strip():
        raise DeckContentError("NEED_SYNTHESIS", PPT_TEXT_DUMP_MESSAGE)

    # 只有 read_table 的数据范围页，没有聚合/正文：做出来只是“597 行 × 7 列”
    # 加一句结论，不是用户要的分析 PPT。先把数据 aggregate 成 KPI/图表。
    if scopes and not aggregates and not content_slides and not text_blocks:
        raise DeckContentError(
            "NEED_SYNTHESIS",
            "tables/from_step 只有 read_table 的数据范围，没有可上页的分析结果。"
            "请先 aggregate（分组、指标），再用 create_pptx(tables=[聚合步骤]) "
            "生成 KPI/图表页；或直接用 content 写每页判断句标题和 3-5 条要点。",
        )

    if not scopes and not aggregates and not content_slides:
        if any(k == "search" for k in kinds.values()):
            raise DeckContentError("NEED_SYNTHESIS", SEARCH_ONLY_MESSAGE)
        raise DeckContentError(
            "EMPTY_SOURCE",
            "from_step 提取到的内容只有标题或元信息，没有可上页的正文。"
            "请用 content 写正文，或先聚合/读取有正文的资料。",
        )

    pages: list[dict] = []
    pages.extend(scopes[:1])
    pages.extend(aggregates)
    pages.extend(content_slides)
    if not pages:
        raise DeckContentError("EMPTY_SOURCE", "没有可上页的内容")
    return {
        "scenario": _pick_scenario(title + "\n" + str(content or "")),
        "slides": pages,
        "_findings": findings,
        "_layout_prefs": layout_prefs,
    }


def _normalize_explicit(ctx: Any, raw: dict, notes: list[str]) -> dict:
    slides = raw.get("slides") or []
    normalized: list[dict] = []
    for index, item in enumerate(slides):
        if not isinstance(item, dict):
            item = {"text": str(item)}
        page = normalize_slide(item, index=index)
        step = str(page.get("from_step") or page.get("content_from") or "").strip()
        if step and not slide_has_body(page):
            sids = _step_ids(step)
            search_sids = [s for s in sids if _step_kind(_result(ctx, s)) == "search"]
            if search_sids:
                raise DeckContentError("NEED_SYNTHESIS", SEARCH_ONLY_MESSAGE)
            read_sids = [s for s in sids if _step_kind(_result(ctx, s)) == "read_table"]
            if read_sids:
                notes.append(f"第 {index + 1} 页 from_step 指向 read_table，已跳过原始明细")
                continue
            aggregate_sids = [s for s in sids
                              if _step_kind(_result(ctx, s)) == "aggregate"]
            if aggregate_sids:
                raise DeckContentError(
                    "NEED_SYNTHESIS",
                    f"第 {index + 1} 页 from_step 指向 aggregate，不能把“按…汇总”"
                    "的执行摘要当正文。请用 tables=[聚合步骤] 生成 KPI/图表页，"
                    "或直接用 content 写正文。",
                )
            # For text steps, use a compact human summary, not raw body.
            lines: list[str] = []
            for sid in sids:
                res = _result(ctx, sid)
                data = res.data if isinstance(res.data, dict) else {}
                if isinstance(data.get("text"), str):
                    if _looks_like_ppt_dump(data["text"]):
                        raise DeckContentError("NEED_SYNTHESIS",
                                               PPT_TEXT_DUMP_MESSAGE)
                    lines.extend(clean_lines(data["text"].splitlines(), limit=12))
            if lines:
                page["bullets"] = clean_lines(lines, limit=12)
        title = str(page.get("title") or "")
        body = slide_text(page)
        if "搜索结果" in title or "检索结果" in title or "阅读更多" in body:
            raise DeckContentError(
                "SEARCH_DUMP",
                "PPT 里有页面直接用了搜索词条。搜索结果只能当资料，不能当正文；"
                "请用 content 或 spec.slides 重写每页标题和 3-5 条具体要点。",
            )
        normalized.append(page)

    # 这里不再提前判 EMPTY_SOURCE：显式 slides 可能只有骨架标题，content 里
    # 还有具体正文；等 build_deck 合并 content 后再统一检查。
    return {
        "scenario": raw.get("scenario") or "",
        "slides": normalized,
        "design_system": raw.get("design_system") or raw.get("design"),
        "theme": raw.get("theme"),
        "size": raw.get("size"),
        "_findings": [],
    }


def build_deck(ctx: Any, *, title: str = "", subtitle: str = "",
               content: str = "", from_step: str = "",
               tables: list[str] | None = None, spec: Any = None,
               audience: str = "", objective: str = "",
               story: list[str] | None = None,
               layout_prefs: dict | None = None) -> tuple[dict, list[str]]:
    raw = _parse_spec(spec)
    notes: list[str] = []
    if raw.get("slides"):
        deck = _normalize_explicit(ctx, raw, notes)
        # 模型经常同时给 content 和 slides；以前只认 slides，把 content 里的
        # 具体事实整段丢掉，结果页数不少但内容很空。这里把 content 展开成补充页，
        # 只追加标题不重复的页，保证正文不被静默丢弃。
        if str(content or "").strip():
            max_bullets = max(3, min(6, int((layout_prefs or {}).get("max_bullets") or 6)))
            prefer_cards = "cards" in set((layout_prefs or {}).get("preferred_layouts") or [])
            extras = _markdown_slides(content, max_bullets=max_bullets,
                                      prefer_cards=prefer_cards,
                                      allow_code=_looks_like_code_task(
                                          getattr(ctx, "task", "") if ctx else ""))
            by_title = {str(s.get("title") or "").strip(): s
                        for s in deck["slides"] if is_content_layout(s)}
            appended = []
            merged = 0
            for page in extras:
                page_title = str(page.get("title") or "").strip()
                target = by_title.get(page_title)
                if target is not None and is_content_layout(target):
                    # 同名页不丢：把 content 的具体要点并进显式页的正文。
                    for key in ("bullets", "items"):
                        vals = list(target.get(key) or [])
                        for value in list(page.get(key) or []):
                            if value not in vals:
                                vals.append(value)
                        if vals:
                            target[key] = vals
                    if (str(target.get("layout") or "") == "cards"
                            and len(target.get("items") or []) > 4):
                        target["layout"] = "content"
                        target["bullets"] = [
                            f"{clean_text(x.get('title'))}：{clean_text(x.get('desc'))}"
                            if clean_text(x.get("desc")) else clean_text(x.get("title"))
                            for x in target["items"]
                        ]
                        target.pop("items", None)
                    merged += 1
                else:
                    appended.append(page)
            if appended:
                # 补充页放在结论/收尾之前，不能排到最后破坏叙事顺序。
                insert_at = len(deck["slides"])
                for i, s in enumerate(deck["slides"]):
                    if str(s.get("layout") or "").lower() in (
                            "conclusion", "summary", "closing", "statement"):
                        insert_at = i
                        break
                deck["slides"][insert_at:insert_at] = appended
            if appended or merged:
                notes.append(
                    f"显式 slides 之外补充了 content 正文页（共 {len(appended)} 页）"
                    + (f"，并入 {merged} 页同名正文" if merged else ""))
        notes.append("使用显式 slides 内容")
    else:
        deck = _build_from_sources(
            ctx, title=title, subtitle=subtitle, content=content,
            from_step=from_step, tables=tables, notes=notes,
            layout_prefs=layout_prefs,
        )
    deck["title"] = title or raw.get("title") or "演示文稿"
    deck["subtitle"] = subtitle or raw.get("subtitle") or ""
    deck["audience"] = audience or raw.get("audience") or ""
    deck["objective"] = objective or raw.get("objective") or ""
    deck["story"] = story or raw.get("story") or []
    deck["design_system"] = (deck.get("design_system")
                             or raw.get("design_system")
                             or raw.get("design"))
    deck["theme"] = {**(raw.get("theme") or {}), **(deck.get("theme") or {})}
    content_pages = [s for s in (deck.get("slides") or []) if is_content_layout(s)]
    if content_pages and not any(slide_has_body(s) for s in content_pages):
        raise DeckContentError(
            "EMPTY_SOURCE",
            "所有内容页都只有标题、没有正文。请用 content 补正文，"
            "或改读有正文的资料。",
        )
    deck["slides"] = _infer_layouts(_split_long_pages(deck.get("slides") or []))
    deck["slides"] = _repair_layout_pages(deck["slides"])
    deck["slides"] = _ensure_structure(
        deck.get("slides") or [], deck["title"], deck["subtitle"],
        deck.get("_findings") or [], layout_prefs=layout_prefs,
    )
    # 封面/目录/结论不算“真正正文”。只有封面+结论的 deck 看起来完整，
    # 实际没有任何分析页 —— 这类必须报 EMPTY_SOURCE，让模型补内容。
    real_content = [
        s for s in deck["slides"]
        if is_content_layout(s)
        and canonical_layout(s.get("layout")) not in (
            "conclusion", "summary", "closing", "statement")
    ]
    if not real_content:
        raise DeckContentError(
            "EMPTY_SOURCE",
            "只有封面/目录/结论，没有真正的内容页。请用 content 写正文，"
            "或用 from_step/tables 引用聚合结果。",
        )
    deck["_layout_prefs"] = layout_prefs or {}
    # 主题判断不能只看标题：显式 slides 时，“天坛”常常只写在正文要点里。
    deck["_summary_text"] = " ".join(
        f"{s.get('title') or ''} {slide_text(s)[:120]}".strip()
        for s in deck["slides"]
    ) + "\n" + str(content or "")[:1200]
    deck["_notes"] = notes

    from .qa import audit_deck

    errors, warnings = audit_deck(deck)
    if errors:
        raise DeckContentError("BAD_CONTENT", "；".join(errors[:4]))
    deck["_qa_warnings"] = warnings
    return deck, notes
