"""PPT 版式体检：在保存前估算文字是否溢出/出界，并给出可自动修复的页。

这不是像素级渲染检查（那一步仍由 LibreOffice 预览做），而是用 python-pptx
的形状几何 + 字体估算提前发现"字装不下、框出界"这类最常见的问题，避免把
问题页交给用户才看见。
"""
from __future__ import annotations

import math
import re
from typing import Any

EMU_PER_IN = 914400
EMU_PER_PT = 12700
_CJK = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")


def _is_cjk(ch: str) -> bool:
    return bool(_CJK.match(ch))


def _char_em(ch: str) -> float:
    return 1.0 if _is_cjk(ch) else 0.55


def _font_size(shape) -> float:
    sizes: list[float] = []
    try:
        for para in shape.text_frame.paragraphs:
            if para.font.size:
                sizes.append(float(para.font.size.pt))
            for run in para.runs:
                if run.font.size:
                    sizes.append(float(run.font.size.pt))
    except Exception:  # noqa: BLE001
        pass
    return max(sizes) if sizes else 18.0


def _text_height_in(shape) -> float:
    width_pt = max(1.0, float(shape.width) / EMU_PER_PT)
    size = _font_size(shape)
    total = 0.0
    try:
        paragraphs = shape.text_frame.paragraphs
    except Exception:  # noqa: BLE001
        return 0.0
    for para in paragraphs:
        text = "".join(str(getattr(run, "text", "")) for run in para.runs)
        if not text:
            text = str(getattr(para, "text", "") or "")
        if not text:
            lines = 1
        else:
            width = sum(_char_em(ch) for ch in text) * size
            lines = max(1, math.ceil(width / width_pt))
        try:
            spacing = float(para.line_spacing) if para.line_spacing else 1.22
        except (TypeError, ValueError):
            spacing = 1.22
        if spacing < 0.8 or spacing > 4:
            spacing = 1.22
        total += lines * size * spacing / 72.0
    return total


def _shape_in_bounds(shape, sw_in: float, sh_in: float) -> bool:
    left = float(shape.left) / EMU_PER_IN
    top = float(shape.top) / EMU_PER_IN
    width = float(shape.width) / EMU_PER_IN
    height = float(shape.height) / EMU_PER_IN
    return not (left < -0.02 or top < -0.02
                or left + width > sw_in + 0.02
                or top + height > sh_in + 0.02)


def audit_presentation(prs, *, tolerance: float = 0.12) -> dict[str, Any]:
    """返回 {"issues": [{page, shape, kind, detail}], "pages": n}。"""
    sw_in = float(prs.slide_width) / EMU_PER_IN
    sh_in = float(prs.slide_height) / EMU_PER_IN
    issues: list[dict[str, Any]] = []
    for i, slide in enumerate(prs.slides, 1):
        for shape in slide.shapes:
            visual = (getattr(shape, "has_table", False)
                      or getattr(shape, "has_chart", False)
                      or int(getattr(shape, "shape_type", 0) or 0) == 13)
            if not getattr(shape, "has_text_frame", False) and not visual:
                continue
            if not _shape_in_bounds(shape, sw_in, sh_in):
                issues.append({"page": i, "shape": shape.name,
                               "kind": "offslide",
                               "detail": f"{shape.name} 超出画布"})
                continue
            if not getattr(shape, "has_text_frame", False):
                continue
            text = str(getattr(shape, "text", "") or "").strip()
            if not text:
                continue
            height = float(shape.height) / EMU_PER_IN
            est = _text_height_in(shape)
            if est > height + tolerance:
                issues.append({"page": i, "shape": shape.name,
                               "kind": "overflow",
                               "detail": f"{shape.name} 文字高约 {est:.2f}in，"
                                         f"框高 {height:.2f}in"})
    return {"issues": issues, "pages": len(prs.slides)}


def _item_text(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(str(value.get(k) or "").strip()
                        for k in ("time", "title", "desc", "label", "value")
                        if str(value.get(k) or "").strip())
    return str(value or "").strip()


def _fallback_lines(page: dict) -> list[str]:
    for key in ("bullets", "paragraphs", "text", "statement"):
        value = page.get(key)
        if isinstance(value, str) and value.strip():
            return [x.strip() for x in value.splitlines() if x.strip()]
        if isinstance(value, list) and value:
            return [x for x in (_item_text(v) for v in value) if x]
    for key in ("items", "layers", "metrics", "milestones", "steps", "kpis"):
        value = page.get(key)
        if isinstance(value, list) and value:
            return [x for x in (_item_text(v) for v in value) if x]
    cols = page.get("columns")
    if isinstance(cols, list):
        out = []
        for col in cols:
            if isinstance(col, dict):
                head = str(col.get("title") or "").strip()
                for item in col.get("items") or []:
                    text = _item_text(item)
                    if text:
                        out.append(f"{head}：{text}" if head else text)
        return out
    return []


def repair_pages(deck: dict, issues: list[dict]) -> tuple[dict, list[str]]:
    """按体检结果降级版式/拆页。返回 (新 deck, 修复说明)。"""
    pages = list(deck.get("slides") or [])
    bad = {int(x.get("page") or 0) for x in issues
           if x.get("kind") in ("overflow", "offslide")}
    notes: list[str] = []
    out: list[dict] = []
    for idx, page in enumerate(pages, 1):
        if idx not in bad or not isinstance(page, dict):
            out.append(page)
            continue
        layout = str(page.get("layout") or "").lower()
        if layout in ("cover", "title", "hero", "opening", "agenda",
                      "catalog", "toc", "contents", "section", "divider",
                      "conclusion", "summary", "closing", "statement"):
            out.append(page)
            notes.append(f"第 {idx} 页 {layout} 有溢出，但保留原版式")
            continue
        bullets = list(page.get("bullets") or [])
        items = list(page.get("items") or [])
        if layout in ("content", "cards") and (len(bullets) > 4 or len(items) > 4):
            if len(bullets) > 4:
                half = (len(bullets) + 1) // 2
                a, b = dict(page), dict(page)
                a["bullets"], a["layout"] = bullets[:half], "content"
                b["bullets"], b["layout"] = bullets[half:], "content"
                a.pop("items", None)
                b.pop("items", None)
            else:
                half = (len(items) + 1) // 2
                a, b = dict(page), dict(page)
                a["items"], a["layout"] = items[:half], "cards"
                b["items"], b["layout"] = items[half:], "cards"
                a.pop("bullets", None)
                b.pop("bullets", None)
            b["title"] = f"{page.get('title') or ''}（续）"
            out.extend([a, b])
            notes.append(f"第 {idx} 页条目过多，已拆成两页")
            continue
        if layout == "code":
            page = dict(page)
            page["code"] = "\n".join(str(page.get("code") or "").splitlines()[:12])
            page["layout"] = "code"
            out.append(page)
            notes.append(f"第 {idx} 页代码过多，已截到 12 行")
            continue
        if layout in ("table", "data", "chart", "chart_insight", "trend", "data_chart"):
            # 表格/图表没有安全的“要点页”等价物，保留原版式，只记录。
            out.append(page)
            notes.append(f"第 {idx} 页 {layout} 有溢出，但保留原版式以免丢数据")
            continue
        fallback = dict(page)
        fallback["layout"] = "content"
        fb: list[str] = []
        if layout == "comparison":
            cols = page.get("columns") or []
            if cols:
                fb = _fallback_lines({"columns": cols})
            elif page.get("left") or page.get("right"):
                fb = [str(page.get("left") or ""), str(page.get("right") or "")]
            else:
                fb = _fallback_lines(page)
        elif layout == "quote":
            fb = [str(page.get("statement") or "")]
            fb.extend(_item_text(x) for x in (page.get("actions") or []))
        else:
            fb = _fallback_lines(page)
        fb = [x for x in fb if x][:6]
        if not fb:
            out.append(page)
            notes.append(f"第 {idx} 页 {layout} 有溢出，但没有可降级的正文")
            continue
        fallback["bullets"] = fb
        for key in ("items", "layers", "columns", "kpis", "metrics",
                    "milestones", "left", "right", "statement", "paragraphs"):
            fallback.pop(key, None)
        out.append(fallback)
        notes.append(f"第 {idx} 页 {layout} 装不下，已降级为要点页")
    deck = dict(deck)
    deck["slides"] = out
    return deck, notes
