"""Deterministic content and render checks for PPT decks."""
from __future__ import annotations

from pathlib import Path

from .schema import (
    GENERIC_TITLES,
    canonical_layout,
    is_content_layout,
    is_debug_text,
    is_structured_repr,
    raw_slide_text,
    slide_has_body,
    slide_text,
)


def audit_deck(deck: dict) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    slides = [s for s in (deck.get("slides") or []) if isinstance(s, dict)]
    if len(slides) < 2:
        errors.append("deck 至少需要封面 + 一页内容")
    content = [s for s in slides if is_content_layout(s)]
    if not content:
        errors.append("没有内容页：只有封面/目录/章节页")
    for i, slide in enumerate(slides, 1):
        title = str(slide.get("title") or "").strip()
        body = slide_text(slide)
        raw_body = raw_slide_text(slide)
        layout = canonical_layout(str(slide.get("layout") or slide.get("type") or ""))
        if title and is_debug_text(title):
            errors.append(f"第 {i} 页标题含执行元数据：{title[:30]}")
        if (layout not in ("code", "terminal", "snippet")
                and body and is_debug_text(body)):
            errors.append(f"第 {i} 页正文含执行元数据：{body[:40]}")
        if layout not in ("code", "terminal", "snippet") and is_structured_repr(raw_body):
            errors.append(
                f"第 {i} 页正文残留对象字面量（如 {{'title': ...}}），"
                "请先还原成标题/说明再上页")
        if is_content_layout(slide) and not slide_has_body(slide):
            errors.append(f"第 {i} 页只有标题、没有正文")
        generic_ok = (layout in ("table", "chart", "kpi", "comparison",
                                 "timeline", "matrix", "cards", "card_grid",
                                 "process", "architecture", "case")
                      and slide_has_body(slide))
        if (title in GENERIC_TITLES and is_content_layout(slide)
                and layout not in ("conclusion", "summary", "closing",
                                   "statement")
                and not generic_ok):
            errors.append(f"第 {i} 页标题太泛：{title}")
        table = slide.get("table")
        if isinstance(table, dict):
            rows = table.get("rows") or []
            if not rows:
                errors.append(f"第 {i} 页表格没有数据行")
            if len(rows) > 8:
                errors.append(f"第 {i} 页表格 {len(rows)} 行，超过 8 行；请先聚合")
            if table.get("_truncated"):
                warnings.append(
                    f"第 {i} 页表格已截断，只显示前 8 行"
                    f"（另有 {table['_truncated']} 行未显示）")
        if layout == "kpi":
            items = (slide.get("kpis") or slide.get("metrics")
                     or slide.get("items") or [])
            valid = any(
                (isinstance(x, dict) and str(x.get("value") or "").strip())
                or (isinstance(x, str) and x.strip())
                for x in items)
            if not valid:
                errors.append(f"第 {i} 页 KPI 没有有效数值")
            numbers = [
                str(x.get("value") or "")
                for x in items if isinstance(x, dict)
                if any(ch.isdigit() for ch in str(x.get("value") or ""))
            ]
            if valid and not numbers:
                warnings.append(
                    f"第 {i} 页 KPI 的值不是数字，建议改 cards 或补真实数据")
        if layout in ("chart", "chart_insight"):
            chart = slide.get("chart")
            if not isinstance(chart, dict):
                errors.append(f"第 {i} 页图表缺少 chart 对象")
            else:
                cats = chart.get("categories") or []
                series = chart.get("series") or []
                has_values = any(
                    (isinstance(s, dict) and s.get("values"))
                    or (isinstance(s, (list, tuple)) and len(s) > 0)
                    for s in series)
                if not cats or not has_values:
                    errors.append(f"第 {i} 页图表缺少 categories 或 series 数据")
                kind = str(chart.get("type") or "column").lower()
                if kind in ("pie", "doughnut", "pie_chart", "doughnut_chart"):
                    negatives = []
                    for s in series:
                        vals = (s.get("values") or []) if isinstance(s, dict) else s
                        for v in vals:
                            try:
                                if float(str(v).replace(",", "").replace("%", "")) < 0:
                                    negatives.append(v)
                            except (TypeError, ValueError):
                                continue
                    if negatives:
                        errors.append(f"第 {i} 页饼图不能表示负数：{negatives[:3]}")
        if layout == "comparison":
            cols = slide.get("columns") or []
            left = str(slide.get("left") or "").strip()
            right = str(slide.get("right") or "").strip()
            good_cols = []
            for col in cols:
                if not isinstance(col, dict):
                    continue
                items = col.get("items") or []
                if any((str(x.get("title") or "").strip()
                        or str(x.get("desc") or "").strip())
                       if isinstance(x, dict) else str(x or "").strip()
                       for x in items):
                    good_cols.append(col)
            if not good_cols and not (left and right):
                errors.append(f"第 {i} 页对比缺少有效 columns/left/right")
        if layout == "timeline":
            items = slide.get("items") or slide.get("milestones") or []
            valid = any(
                (any(str(x.get(k) or "").strip() for k in
                     ("time", "title", "desc")) if isinstance(x, dict)
                 else str(x or "").strip())
                for x in items)
            if not valid:
                errors.append(f"第 {i} 页时间线没有有效条目")
        if (any(ch.isdigit() for ch in body)
                and not str(slide.get("source") or "").strip()
                and layout not in ("cover", "title", "agenda", "catalog",
                                   "toc", "contents", "section", "divider")):
            warnings.append(f"第 {i} 页有数字但没有来源说明")

    layouts = [canonical_layout(s.get("layout") or s.get("type") or "content")
               for s in slides]
    for i in range(2, len(layouts)):
        if layouts[i] == layouts[i - 1] == layouts[i - 2]:
            warnings.append("连续 3 页使用同一版式，建议换一种页面结构")
            break
    if len(layouts) >= 6 and len(set(layouts)) <= 2:
        warnings.append("整份 PPT 的版式变化太少")
    if not any(str(s.get("layout") or s.get("type") or "").lower()
               in ("conclusion", "summary", "closing", "statement")
               for s in slides):
        warnings.append("缺少结论/行动页")
    return errors, warnings


def layout_score(deck: dict) -> dict:
    """A small, deterministic diversity score for the deck's page rhythm."""
    slides = [s for s in (deck.get("slides") or []) if isinstance(s, dict)]
    layouts = [canonical_layout(s.get("layout") or s.get("type") or "content")
               for s in slides]
    content = [s for s in slides if is_content_layout(s)]
    content_layouts = [canonical_layout(s.get("layout") or s.get("type") or "content")
                       for s in content]
    unique = len(set(content_layouts))
    sections = sum(1 for x in layouts if x in ("section", "divider"))
    max_run = 1
    run = 1
    for i in range(1, len(content_layouts)):
        run = run + 1 if content_layouts[i] == content_layouts[i - 1] else 1
        max_run = max(max_run, run)
    cards = sum(1 for x in content_layouts if x in ("cards", "card_grid"))
    cards_ratio = cards / len(content_layouts) if content_layouts else 0
    score = 60 + unique * 5 + min(sections, 3) * 5
    score -= max(0, max_run - 2) * 8
    score -= 10 if cards_ratio > 0.5 else 0
    score = max(0, min(100, score))
    return {
        "score": score,
        "unique_layouts": unique,
        "sections": sections,
        "max_run": max_run,
        "cards_ratio": round(cards_ratio, 2),
    }


def _image_is_blank(path: Path) -> bool:
    try:
        from PIL import Image, ImageStat

        with Image.open(path) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean = float(stat.mean[0]) if stat.mean else 255.0
            std = float(stat.stddev[0]) if stat.stddev else 0.0
            # A blank page is near-white with almost no ink. A solid dark
            # cover is intentional and must not be flagged.
            return mean > 245 and std < 8
    except Exception:  # noqa: BLE001
        return False


def visual_audit(path: Path, expected_pages: int = 0) -> dict:
    """Render the final PPTX and report basic visual sanity.

    Phase 1 does not require a multimodal model; it uses the bundled
    LibreOfficeKit renderer to prove the deck opens and every page rasterizes.
    """
    try:
        from ..libreoffice import render_office_pages

        result = render_office_pages(Path(path), width=1200)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "pages": 0}
    if not result:
        return {"ok": False, "error": "无法渲染预览（LibreOfficeKit 不可用或文件损坏）",
                "pages": 0}
    _, files = result
    pages = len(files)
    issues: list[str] = []
    blank: list[int] = []
    for i, image_path in enumerate(files, 1):
        if _image_is_blank(image_path):
            blank.append(i)
    if expected_pages and pages != expected_pages:
        issues.append(f"渲染页数 {pages} 与 deck 页数 {expected_pages} 不一致")
    if blank:
        issues.append("疑似空白页：" + "、".join(str(x) for x in blank[:8]))
    return {"ok": True, "pages": pages, "issues": issues,
            "blank_pages": blank}
