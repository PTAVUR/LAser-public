"""Reference-deck analysis: page roles, density, and layout preferences.

PPTAgent's useful idea is not "copy the template"; it is "learn what kinds of
pages this deck uses, how much text each page carries, and which layout
families repeat".  We extract that profile and let the content builder use it.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

from .schema import clean_text


def _luminance(hex_color: str) -> int:
    try:
        value = hex_color.lstrip("#")
        r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
        return int((r * 299 + g * 587 + b * 114) / 1000)
    except Exception:  # noqa: BLE001
        return 255


def _shape_fill(shape) -> str:
    try:
        fill = getattr(shape, "fill", None)
        if fill is not None and fill.type is not None:
            rgb = fill.fore_color.rgb
            if rgb is not None:
                return f"#{str(rgb).upper()}"
    except Exception:  # noqa: BLE001
        pass
    return ""


def _font_size(shape) -> float:
    sizes = []
    try:
        for para in shape.text_frame.paragraphs:
            for run in para.runs:
                if run.font.size is not None:
                    sizes.append(float(run.font.size.pt))
    except Exception:  # noqa: BLE001
        pass
    return max(sizes) if sizes else 0.0


def _infer_title(slide) -> str:
    """Pick the topmost short, non-numeric text as the page title."""
    entries: list[tuple[int, int, float, str]] = []
    for shape in slide.shapes:
        if not getattr(shape, "has_text_frame", False):
            continue
        text = clean_text(shape.text)
        if not text:
            continue
        first = clean_text(text.splitlines()[0])
        low = first.lower()
        if not first or len(first) > 60:
            continue
        if any(x in low for x in ("laser", "presentation", "designed",
                                  "section")):
            continue
        if re.fullmatch(r"[\d\s/.·—\-]+", first):
            continue
        entries.append((int(getattr(shape, "top", 0) or 0),
                        int(getattr(shape, "left", 0) or 0),
                        _font_size(shape), first))
    if not entries:
        return ""
    entries.sort(key=lambda x: (x[0], -x[2], x[1]))
    return entries[0][3]


def _slide_role(index: int, total: int, title: str, chars: int,
                bullets: int, shape_count: int, text_shapes: int,
                charts: int, tables: int, pictures: int,
                max_font: float, numbers: int, numeric_shapes: int) -> str:
    low = title.lower()
    if charts:
        return "chart"
    if tables:
        return "table"
    if index == 1 and total > 1 and chars < 220:
        return "cover"
    if any(x in low for x in ("目录", "contents", "agenda", "toc")):
        return "agenda"
    if any(x in low for x in ("section", "章节", "part")) or (
            index > 1 and max_font >= 70 and chars < 110
            and charts == 0 and tables == 0):
        return "section"
    if index == total and any(x in low for x in (
            "结论", "总结", "结语", "谢谢", "conclusion", "q&a", "thank")):
        return "conclusion"
    if numeric_shapes >= 2 and max_font >= 28 and chars < 220:
        return "kpi"
    if text_shapes >= 4 and shape_count >= 4 and chars < 420:
        return "cards"
    if shape_count >= 8 and numbers >= 3 and chars < 320:
        return "timeline"
    if any(x in low for x in ("对比", "vs", "versus", "before", "after")):
        return "comparison"
    return "content"


def analyze_reference(path: str | Path) -> dict:
    """Return tokens + page roles + density/layout preferences."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(path))
    width = int(getattr(prs, "slide_width", 0) or 0)
    height = int(getattr(prs, "slide_height", 0) or 0)
    size = "16:9" if width and height and width / height > 1.5 else "4:3"
    fonts: Counter[str] = Counter()
    colors: Counter[str] = Counter()
    pages: list[dict] = []
    roles: Counter[str] = Counter()
    total = len(prs.slides)

    for index, slide in enumerate(prs.slides, 1):
        title = ""
        try:
            if slide.shapes.title is not None:
                title = clean_text(slide.shapes.title.text)
        except Exception:  # noqa: BLE001
            title = ""
        if not title:
            title = _infer_title(slide)
        chars = 0
        bullets = 0
        shape_count = 0
        text_shapes = 0
        charts = 0
        tables = 0
        pictures = 0
        max_font = 0.0
        numbers = 0
        numeric_shapes = 0
        for shape in slide.shapes:
            shape_count += 1
            try:
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    pictures += 1
            except Exception:  # noqa: BLE001
                pass
            if getattr(shape, "has_chart", False):
                charts += 1
            if getattr(shape, "has_table", False):
                tables += 1
            if getattr(shape, "has_text_frame", False):
                text = str(shape.text or "").strip()
                if text:
                    text_shapes += 1
                    chars += len(text)
                    bullets += sum(1 for p in shape.text_frame.paragraphs
                                   if str(p.text or "").strip())
                    max_font = max(max_font, _font_size(shape))
                    if any(ch.isdigit() for ch in text):
                        numbers += 1
                    if (re.fullmatch(r"[\d\s,.%+万亿年月日/·—\-]+", text)
                            and _font_size(shape) >= 18):
                        numeric_shapes += 1
                    if not title and index == 1:
                        title = clean_text(text.splitlines()[0])
                    for para in shape.text_frame.paragraphs:
                        for run in para.runs:
                            if run.font.name:
                                fonts[str(run.font.name)] += 1
            fill = _shape_fill(shape)
            if fill:
                colors[fill] += 1
        role = _slide_role(index, total, title, chars, bullets, shape_count,
                           text_shapes, charts, tables, pictures, max_font,
                           numbers, numeric_shapes)
        roles[role] += 1
        pages.append({
            "index": index, "role": role, "title": title,
            "chars": chars, "bullets": bullets, "shapes": shape_count,
            "text_shapes": text_shapes, "charts": charts, "tables": tables,
            "pictures": pictures, "max_font": max_font,
            "numeric_shapes": numeric_shapes,
        })

    content_pages = [p for p in pages if p["role"] in (
        "content", "cards", "kpi", "chart", "table", "timeline",
        "comparison")]
    avg_chars = (sum(p["chars"] for p in content_pages) / len(content_pages)
                 if content_pages else 0)
    density = ("airy" if avg_chars < 90 else
               "dense" if avg_chars > 190 else "balanced")
    bullet_counts = [p["bullets"] for p in content_pages if p["bullets"]]
    max_bullets = 5
    if bullet_counts:
        bullet_counts.sort()
        max_bullets = max(3, min(6, bullet_counts[len(bullet_counts) // 2]))
    preferred = [role for role, _ in roles.most_common()
                 if role not in ("cover", "agenda", "conclusion")]
    first = pages[0] if pages else {}
    cover_style = "gradient"
    if first:
        if first.get("pictures", 0) > 0:
            cover_style = "editorial"
        elif first.get("max_font", 0) >= 40 and first.get("chars", 0) < 120:
            cover_style = "minimal"

    palette = [c for c, _ in colors.most_common(12)]
    accents = [c for c in palette if _luminance(c) < 140]
    lights = [c for c in palette if _luminance(c) >= 200]
    tokens: dict[str, Any] = {"size": size}
    if fonts:
        tokens["font"] = fonts.most_common(1)[0][0]
        tokens["display_font"] = tokens["font"]
    if accents:
        tokens["accent"] = accents[0]
        if len(accents) > 1:
            tokens["accent2"] = accents[1]
    if lights:
        tokens["bg"] = lights[0]
    layout = {
        "max_bullets": max_bullets,
        "density": density,
        "section_pages": roles.get("section", 0) > 0,
        "preferred_layouts": preferred[:6],
        "cover_style": cover_style,
        "avg_chars": round(avg_chars, 1),
    }
    return {
        "tokens": tokens,
        "layout": layout,
        "pages": pages,
        "role_counts": dict(roles),
        "meta": {
            "source": str(path),
            "slide_size": size,
            "fonts": fonts.most_common(3),
            "colors": palette[:6],
            "pages": len(pages),
        },
    }
