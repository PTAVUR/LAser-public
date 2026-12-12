"""Low-level python-pptx renderer used by ``app.ppt``.

This module only owns geometry and drawing: slide frames, text runs, shapes,
charts, tables, images, notes, template masters and deterministic design
checks. Deck content, layout selection and quality scoring live in
``app.ppt``; the public ``create_pptx`` / ``edit_pptx`` tools live in
``app.tools.pptx``.

外部来源：python-pptx（MIT，https://python-pptx.readthedocs.io/）提供
OOXML 读写；本文件的版式、主题、元素渲染逻辑均为本项目自写，没有复制
任何第三方模板或示例代码。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any


from .office_text import (clean_line, is_agenda_title, is_end_title,
                          is_noise_line, is_section_header)
from ..ppt.schema import slide_has_body as _schema_has_body
from ..ppt.schema import split_item_text as _split_item_text
from ..ppt.schema import clean_text as _clean_schema_text
from ..ppt.schema import is_structured_repr as _is_structured_repr

EMU_PER_INCH = 914400.0

# 默认主题：深海军蓝 + 亮蓝强调色。不是从某个模板抄的，是按“投影仪上
# 白字不刺眼、正文对比度足够、打印成灰度也能分层”调出来的。
DEFAULT_THEME: dict[str, Any] = {
    "font": "Microsoft YaHei",
    "latin_font": "Arial",
    "mono_font": "Consolas",
    "bg": "#FFFFFF",
    "surface": "#FFFFFF",
    "surface_alt": "#F4F7FA",
    "cover_bg": "#0B1F33",
    "cover_bg2": "#123B5D",
    "section_bg": "#0F2A44",
    "section_bg2": "#1B4B6B",
    "ink": "#1F2937",
    "muted": "#5B6B7C",
    "subtle": "#8A97A6",
    "accent": "#0F6CBD",
    "accent2": "#33B5E5",
    "accent_on": "#FFFFFF",
    "accent_muted": "#EAF2FF",
    "cover_ink": "#FFFFFF",
    "cover_muted": "#DCE8F5",
    "section_ink": "#FFFFFF",
    "section_muted": "#DCE8F5",
    "line": "#DDE3EA",
    "card": "#F4F7FA",
    "success": "#1E8E5A",
    "warn": "#B26A00",
    "danger": "#C0392B",
    "display_font": "Microsoft YaHei",
    "card_shape": "rect",
    "card_shadow": False,
    "card_rule": False,
    "catalog_dark": True,
    "section_number_size": 150,
    "title_size": 30,
    "cover_style": "gradient",
    "section_style": "number",
    "cards_style": "flat",
    "chart_style": "muted",
    "ending_style": "dark",
    "density": "comfortable",
}

# 场景主题：先选场景，再允许 deck.theme 逐项覆盖。
# 参考 PPTAgent 的“参考演示 → 页面角色 / 内容 schema”思路，按 LAser 自己的
# 版式模型实现：工作汇报、经营分析、学术、产品、教学、极简各有稳定的
# 主色/强调色/封面底色，避免所有 PPT 都长成同一套默认模板。
SCENARIOS: dict[str, dict[str, Any]] = {
    "work_report": {
        "accent": "#2457A7", "accent2": "#D9772E",
        "cover_bg": "#102A43", "cover_bg2": "#1A4166",
        "section_bg": "#163A5F", "section_bg2": "#24557F",
        "card": "#F3F6FA", "line": "#DCE5EF", "catalog_dark": True,
    },
    "sales": {
        "accent": "#123A5F", "accent2": "#E07B39",
        "cover_bg": "#0B1F33", "cover_bg2": "#123B5D",
        "section_bg": "#103A5A", "section_bg2": "#1B557C",
        "card": "#F4F7FA", "line": "#D5DEE8", "catalog_dark": True,
    },
    "academic": {
        "font": "Microsoft YaHei", "latin_font": "Arial",
        "accent": "#1E4FA8", "accent2": "#F2B705",
        "cover_bg": "#0E3F8C", "cover_bg2": "#1E4FA8",
        "section_bg": "#0E3F8C", "section_bg2": "#1E4FA8",
        "card": "#F3F6FB", "line": "#D6DCE5", "catalog_dark": True,
    },
    "product": {
        "accent": "#0F766E", "accent2": "#F4A261",
        "cover_bg": "#0D1B2A", "cover_bg2": "#14293B",
        "section_bg": "#14293B", "section_bg2": "#1C3448",
        "card": "#F5F7F9", "line": "#D9E2EA", "catalog_dark": True,
    },
    "teaching": {
        "accent": "#2F5D50", "accent2": "#D97A4A",
        "cover_bg": "#173F35", "cover_bg2": "#245A4A",
        "section_bg": "#1E4B3F", "section_bg2": "#2E6555",
        "card": "#F3F8F5", "line": "#D8E4DC", "catalog_dark": False,
    },
    "minimal": {
        "accent": "#111827", "accent2": "#6B7280",
        "cover_bg": "#111827", "cover_bg2": "#1F2937",
        "section_bg": "#1F2937", "section_bg2": "#374151",
        "card": "#F7F7F7", "line": "#E5E7EB", "catalog_dark": False,
    },
    "culture": {
        "accent": "#8C3B2E", "accent2": "#2F6B5E",
        "cover_bg": "#2B1D16", "cover_bg2": "#4A2E22",
        "section_bg": "#3A241B", "section_bg2": "#5A3828",
        "card": "#F7F1E7", "line": "#E3D5C3", "catalog_dark": True,
    },
}

_ALIGN = {"left": 1, "center": 2, "right": 3, "justify": 4}
_XL_CHART = {
    "bar": "BAR_CLUSTERED",
    "column": "COLUMN_CLUSTERED",
    "line": "LINE_MARKERS",
    "pie": "PIE",
    "doughnut": "DOUGHNUT",
    "area": "AREA",
    "stacked_bar": "BAR_STACKED",
    "stacked_column": "COLUMN_STACKED",
}
_SHAPE = {
    "rect": "RECTANGLE", "rectangle": "RECTANGLE",
    "round": "ROUNDED_RECTANGLE", "rounded": "ROUNDED_RECTANGLE",
    "roundRect": "ROUNDED_RECTANGLE",
    "ellipse": "OVAL", "oval": "OVAL", "circle": "OVAL",
    "triangle": "ISOSCELES_TRIANGLE",
    "diamond": "DIAMOND",
    "line": "LINE",
    "chevron": "CHEVRON",
    "star": "STAR_5_POINT",
    "arrow": "RIGHT_ARROW",
    "pentagon": "PENTAGON",
    "hexagon": "HEXAGON",
}


def _theme(raw: dict | None) -> dict[str, Any]:
    t = dict(DEFAULT_THEME)
    if raw:
        for key, value in raw.items():
            if value not in (None, ""):
                t[str(key)] = value
    return t


def _hex(value: Any, default: str | None = None) -> str | None:
    """把 '#RGB' / 'RGB' / [r,g,b] / 主题色名 统一成 '#RRGGBB'。"""
    if value is None or value == "":
        return default
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        return "#{:02X}{:02X}{:02X}".format(*(max(0, min(255, int(v))) for v in value[:3]))
    text = str(value).strip()
    theme_name = text.lower().replace("-", "_")
    if theme_name in {"white", "black", "transparent"}:
        return {"white": "#FFFFFF", "black": "#000000", "transparent": None}[theme_name]
    if not text.startswith("#"):
        # 允许 accent/ink 这类主题 token
        if re.fullmatch(r"[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}", text):
            text = "#" + text
        else:
            return default
    text = text[1:]
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) == 8:
        text = text[:6]
    if not re.fullmatch(r"[0-9a-fA-F]{6}", text):
        return default
    return "#" + text.upper()


def _color(value: Any, theme: dict, default: Any = None) -> str | None:
    if isinstance(value, str):
        key = value.strip().lower().replace("-", "_")
        if key in theme and isinstance(theme[key], str):
            return _hex(theme[key], _hex(default) if default else None)
    return _hex(value, _hex(default, None) if default is not None else None)


def _rgb(value: Any, theme: dict, default: Any = None):
    from pptx.dml.color import RGBColor

    h = _color(value, theme, default)
    if not h:
        return None
    return RGBColor.from_string(h[1:])


def _num(value: Any, total: float, default: float = 0.0) -> float:
    """长度：数字=英寸；'12%'=相对画布；'12pt'=磅转英寸。"""
    if value is None or value == "":
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    try:
        if text.endswith("%"):
            return float(text[:-1]) / 100.0 * total
        if text.endswith("pt"):
            return float(text[:-2]) / 72.0
        if text.endswith("in"):
            return float(text[:-2])
        if text.endswith("cm"):
            return float(text[:-2]) / 2.54
        return float(text)
    except ValueError:
        return float(default)


def _font_size(value: Any, default: float) -> float:
    if value is None or value == "":
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    try:
        return float(text[:-2] if text.endswith("pt") else text)
    except ValueError:
        return float(default)


def _set_east_asian(run, font_name: str) -> None:
    try:
        from pptx.oxml.ns import qn

        rpr = run._r.get_or_add_rPr()
        ea = rpr.find(qn("a:ea"))
        if ea is None:
            ea = rpr.makeelement(qn("a:ea"), {})
            rpr.append(ea)
        ea.set("typeface", font_name)
    except Exception:  # noqa: BLE001
        pass


def _set_alpha(color_format, alpha: float) -> None:
    """给 solidFill 的 srgbClr 加透明度（0..1，1=不透明）。"""
    if alpha >= 0.999:
        return
    try:
        from pptx.oxml.ns import qn

        srgb = color_format._xFill.find(qn("a:srgbClr"))
        if srgb is None:
            return
        for old in srgb.findall(qn("a:alpha")):
            srgb.remove(old)
        node = srgb.makeelement(qn("a:alpha"), {"val": str(int(max(0.0, alpha) * 100000))})
        srgb.append(node)
    except Exception:  # noqa: BLE001
        pass


def _fill(shape, value: Any, theme: dict, alpha: float | None = None) -> None:
    if value is None:
        shape.fill.background()
        return
    try:
        fill = shape.fill
        fill.solid()
        color = _rgb(value, theme)
        if color is not None:
            fill.fore_color.rgb = color
            if alpha is not None:
                _set_alpha(fill.fore_color, alpha)
    except Exception:  # noqa: BLE001
        try:
            shape.fill.background()
        except Exception:  # noqa: BLE001
            pass


def _fill_gradient(shape, colors: list, theme: dict, angle: float = 45.0) -> None:
    try:
        fill = shape.fill
        fill.gradient()
        stops = fill.gradient_stops
        vals = [_rgb(c, theme) for c in colors if _rgb(c, theme)]
        if not vals:
            return
        for i in range(len(stops)):
            stops[i].color.rgb = vals[min(i, len(vals) - 1)]
        if len(stops) > len(vals) > 1:
            # python-pptx 默认两个 stop；更多颜色时把中间 stop 均匀铺开
            for i in range(len(vals)):
                stops[i].position = i / (len(vals) - 1)
        fill.gradient_angle = float(angle)
    except Exception:  # noqa: BLE001
        _fill(shape, colors[0] if colors else None, theme)


def _line(shape, value: Any, theme: dict, alpha: float | None = None) -> None:
    try:
        if value in (None, "", False):
            shape.line.fill.background()
            return
        from pptx.util import Pt

        spec = value if isinstance(value, dict) else {"color": value}
        color = _rgb(spec.get("color", theme.get("line")), theme)
        if color is None:
            shape.line.fill.background()
            return
        shape.line.color.rgb = color
        shape.line.width = Pt(_font_size(spec.get("width", 1), 1))
        if alpha is not None:
            _set_alpha(shape.line.color, alpha)
        dash = str(spec.get("dash", "")).lower()
        if dash:
            from pptx.enum.dml import MSO_LINE_DASH_STYLE

            mapping = {
                "dash": MSO_LINE_DASH_STYLE.DASH,
                "dot": MSO_LINE_DASH_STYLE.ROUND_DOT,
                "dashdot": MSO_LINE_DASH_STYLE.DASH_DOT,
            }
            if dash in mapping:
                shape.line.dash_style = mapping[dash]
    except Exception:  # noqa: BLE001
        pass


def _shadow(shape, spec: Any, theme: dict) -> None:
    """加一个温和的外阴影；spec=True 用默认值。"""
    if not spec:
        try:
            shape.shadow.inherit = False
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        from pptx.oxml.ns import qn

        cfg = spec if isinstance(spec, dict) else {}
        color = _color(cfg.get("color", "#000000"), theme, "#000000")
        alpha = float(cfg.get("alpha", 0.22))
        blur = int(float(cfg.get("blur", 8)) * 12700)
        dist = int(float(cfg.get("distance", 3)) * 12700)
        direction = int(float(cfg.get("direction", 45)) * 60000)
        sp_pr = shape._element.spPr
        for old in sp_pr.findall(qn("a:effectLst")):
            sp_pr.remove(old)
        effect = sp_pr.makeelement(qn("a:effectLst"), {})
        outer = effect.makeelement(qn("a:outerShdw"), {
            "blurRad": str(blur), "dist": str(dist), "dir": str(direction),
            "algn": "tl", "rotWithShape": "0",
        })
        clr = outer.makeelement(qn("a:srgbClr"), {"val": (color or "#000000")[1:]})
        alpha_node = clr.makeelement(qn("a:alpha"), {"val": str(int(alpha * 100000))})
        clr.append(alpha_node)
        outer.append(clr)
        effect.append(outer)
        sp_pr.append(effect)
    except Exception:  # noqa: BLE001
        pass


def _bullet(paragraph, char: str | None, theme: dict, indent_in: float = 0.26) -> None:
    """设置/去掉项目符号。python-pptx 没有高层 API，只能改 pPr。"""
    try:
        from pptx.oxml.ns import qn

        p_pr = paragraph._p.get_or_add_pPr()
        for tag in ("a:buNone", "a:buChar", "a:buAutoNum", "a:buFont", "a:buClr",
                    "a:buSzPct", "a:buSzPts"):
            for old in p_pr.findall(qn(tag)):
                p_pr.remove(old)
        mar_l = int(indent_in * EMU_PER_INCH)
        p_pr.set("marL", str(mar_l))
        p_pr.set("indent", str(-mar_l))
        if not char:
            p_pr.append(p_pr.makeelement(qn("a:buNone"), {}))
            return
        clr = p_pr.makeelement(qn("a:buClr"), {})
        srgb = clr.makeelement(qn("a:srgbClr"), {"val": (_color(theme.get("accent"), theme) or "#0F6CBD")[1:]})
        clr.append(srgb)
        p_pr.append(clr)
        p_pr.append(p_pr.makeelement(qn("a:buFont"), {"typeface": "Arial"}))
        p_pr.append(p_pr.makeelement(qn("a:buChar"), {"char": str(char)}))
    except Exception:  # noqa: BLE001
        pass


def _apply_run(run, spec: dict, theme: dict, defaults: dict) -> None:
    from pptx.util import Pt

    spec = spec or {}
    font = run.font
    name = str(spec.get("font") or defaults.get("font") or theme.get("font") or "Microsoft YaHei")
    font.name = name
    _set_east_asian(run, name)
    font.size = Pt(_font_size(spec.get("size"), defaults.get("size", 18)))
    font.bold = bool(spec.get("bold", defaults.get("bold", False)))
    font.italic = bool(spec.get("italic", defaults.get("italic", False)))
    underline = spec.get("underline", defaults.get("underline", False))
    font.underline = bool(underline)
    color = _rgb(spec.get("color"), theme, defaults.get("color") or theme.get("ink"))
    if color is not None:
        font.color.rgb = color
    try:
        spacing = spec.get("spacing", defaults.get("spacing"))
        if spacing is not None:
            run.font._rPr.set("spc", str(int(float(spacing) * 100)))
    except Exception:  # noqa: BLE001
        pass


def _paragraph_spec(p: Any, theme: dict, defaults: dict) -> dict:
    if not isinstance(p, dict):
        out = dict(defaults)
        out["text"] = str(p)
        out["bullet"] = defaults.get("bullet", False)
        return out
    out = dict(defaults)
    out.update(p)
    return out


def _fill_text_frame(tf, paragraphs: list, theme: dict, defaults: dict) -> None:
    tf.word_wrap = True
    tf.clear()
    first = True
    for raw in paragraphs or []:
        spec = _paragraph_spec(raw, theme, defaults)
        text = str(spec.get("text") or "")
        if not text.strip() and not spec.get("runs"):
            # 显式空行也要保留，用来在段之间留白
            p = tf.paragraphs[0] if first else tf.add_paragraph()
            first = False
            p.text = ""
            continue
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        align = str(spec.get("align", "left")).lower()
        if align in _ALIGN:
            p.alignment = _ALIGN[align]
        try:
            if spec.get("space_before") is not None:
                p.space_before = __import__("pptx.util", fromlist=["Pt"]).Pt(
                    _font_size(spec["space_before"], 0))
            if spec.get("space_after") is not None:
                p.space_after = __import__("pptx.util", fromlist=["Pt"]).Pt(
                    _font_size(spec["space_after"], 0))
            if spec.get("line_spacing") is not None:
                p.line_spacing = float(spec["line_spacing"])
        except Exception:  # noqa: BLE001
            pass
        level = int(spec.get("level", 0) or 0)
        p.level = max(0, min(level, 5))
        bullet = spec.get("bullet", defaults.get("bullet", False))
        if bullet:
            char = bullet if isinstance(bullet, str) and bullet not in ("true", "1") else defaults.get("bullet_char", "•")
            _bullet(p, char, theme, indent_in=0.26 + 0.28 * p.level)
        else:
            _bullet(p, None, theme)
        runs = spec.get("runs")
        if isinstance(runs, list) and runs:
            for rs in runs:
                if not isinstance(rs, dict):
                    rs = {"text": str(rs)}
                r = p.add_run()
                r.text = str(rs.get("text", ""))
                _apply_run(r, rs, theme, spec)
        else:
            r = p.add_run()
            r.text = text
            _apply_run(r, spec, theme, spec)


def _text_elements(spec: dict, defaults: dict) -> tuple[list[dict], str]:
    """把 title/bullets/paragraphs 统一成段落列表。"""
    if isinstance(spec.get("paragraphs"), list):
        return spec["paragraphs"], "paragraphs"
    if isinstance(spec.get("bullets"), list):
        return spec["bullets"], "bullets"
    if isinstance(spec.get("text"), str):
        return spec["text"].split("\n"), "text"
    return [], ""


# ── 背景/图形/图片/表格/图表 ─────────────────────────────────────────────

def _add_background(slide, bg: Any, theme: dict, sw: float, sh: float) -> None:
    if not bg:
        return
    if isinstance(bg, dict) and bg.get("image"):
        try:
            _add_picture(slide, {"path": bg["image"], "left": 0, "top": 0,
                                 "width": sw, "height": sh, "crop": "cover"},
                         theme, sw, sh, background=True)
            if bg.get("overlay"):
                _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0, "top": 0,
                                   "width": sw, "height": sh, "fill": bg["overlay"],
                                   "line": None, "fill_alpha": float(bg.get("overlay_alpha", 0.45))},
                           theme, sw, sh)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        fill = slide.background.fill
        if isinstance(bg, dict) and (bg.get("gradient") or bg.get("colors")):
            colors = bg.get("gradient") or bg.get("colors") or []
            fill.gradient()
            stops = fill.gradient_stops
            vals = [_rgb(c, theme) for c in colors if _rgb(c, theme)]
            for i in range(len(stops)):
                if vals:
                    stops[i].color.rgb = vals[min(i, len(vals) - 1)]
            fill.gradient_angle = float(bg.get("angle", 45))
            return
        color = bg.get("color") if isinstance(bg, dict) else bg
        fill.solid()
        rgb = _rgb(color, theme, theme.get("bg", "#FFFFFF"))
        if rgb is not None:
            fill.fore_color.rgb = rgb
    except Exception:  # noqa: BLE001
        pass


def _add_picture(slide, el: dict, theme: dict, sw: float, sh: float,
                 background: bool = False) -> None:
    from pptx.util import Inches

    raw = str(el.get("path") or el.get("source") or "").strip()
    if not raw:
        raise ValueError("图片元素缺少 path")
    path = _resolve_asset(slide, raw)
    if path is None:
        raise ValueError(f"找不到图片：{raw}")
    left = _num(el.get("left", 0), sw)
    top = _num(el.get("top", 0), sh)
    width = _num(el.get("width", sw), sw)
    height = _num(el.get("height", sh), sh)
    pic = slide.shapes.add_picture(str(path), Inches(left), Inches(top),
                                   Inches(width), Inches(height))
    mode = str(el.get("crop", "cover")).lower()
    try:
        iw, ih = pic.image.width, pic.image.height
        if iw and ih:
            target = width / height if height else 1.0
            source = iw / ih
            if mode == "cover":
                if source > target:
                    crop = (1 - target / source) / 2
                    pic.crop_left = crop
                    pic.crop_right = crop
                elif source < target:
                    crop = (1 - source / target) / 2
                    pic.crop_top = crop
                    pic.crop_bottom = crop
            elif mode == "contain":
                # 等比缩到框内并居中；先按目标框占位再改尺寸
                scale = min(width / (iw / 96.0), height / (ih / 96.0)) if iw and ih else 1.0
                nw, nh = (iw / 96.0) * scale, (ih / 96.0) * scale
                pic.width = Inches(nw)
                pic.height = Inches(nh)
                pic.left = Inches(left + (width - nw) / 2)
                pic.top = Inches(top + (height - nh) / 2)
    except Exception:  # noqa: BLE001
        pass
    if el.get("line"):
        _line(pic, el["line"], theme)
    if el.get("shadow"):
        _shadow(pic, el["shadow"], theme)
    if background:
        _send_to_back(slide, pic)


def _send_to_back(slide, shape) -> None:
    try:
        tree = slide.shapes._spTree
        tree.remove(shape._element)
        tree.insert(2, shape._element)
    except Exception:  # noqa: BLE001
        pass


def _add_shape(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches

    key = str(el.get("shape") or el.get("kind") or "rect")
    shape_type = getattr(MSO_SHAPE, _SHAPE.get(key, "RECTANGLE"))
    left = _num(el.get("left", 0), sw)
    top = _num(el.get("top", 0), sh)
    width = _num(el.get("width", 1), sw)
    height = _num(el.get("height", 1), sh)
    shape = slide.shapes.add_shape(shape_type, Inches(left), Inches(top),
                                   Inches(width), Inches(height))
    fill_spec = el.get("fill", el.get("color", theme.get("accent")))
    if isinstance(fill_spec, dict) and fill_spec.get("gradient"):
        _fill_gradient(shape, fill_spec["gradient"], theme, float(fill_spec.get("angle", 45)))
    else:
        _fill(shape, fill_spec, theme, el.get("fill_alpha"))
    if el.get("line") is not None:
        _line(shape, el.get("line"), theme, el.get("line_alpha"))
    else:
        _line(shape, None, theme)
    if el.get("rotation"):
        shape.rotation = float(el["rotation"])
    if el.get("shadow"):
        _shadow(shape, el["shadow"], theme)
    if el.get("text") or el.get("paragraphs") or el.get("bullets"):
        paras, _ = _text_elements(el, {})
        _fill_text_frame(shape.text_frame, paras, theme, {
            "size": el.get("size", 16), "color": el.get("color", theme.get("ink")),
            "bold": el.get("bold", False), "align": el.get("align", "center"),
            "bullet": el.get("bullet", False),
        })
        try:
            shape.text_frame.margin_left = Inches(0.08)
            shape.text_frame.margin_right = Inches(0.08)
        except Exception:  # noqa: BLE001
            pass


def _add_table(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    from pptx.util import Inches

    data = el.get("data")
    columns = list(el.get("columns") or [])
    rows = el.get("rows") or []
    if isinstance(data, list) and data and not rows:
        if columns:
            rows = data
        else:
            columns, rows = list(data[0]), list(data[1:])
    if not columns:
        columns = [f"列{i + 1}" for i in range(max((len(r) for r in rows), default=1))]
    if rows and isinstance(rows[0], dict):
        columns = list(rows[0].keys())
        rows = [[r.get(c, "") for c in columns] for r in rows]
    rows = [[("" if v is None else str(v)) for v in r] for r in rows]
    n_rows, n_cols = len(rows) + (1 if el.get("header", True) else 0), max(1, len(columns))
    left = _num(el.get("left", 0.7), sw)
    top = _num(el.get("top", 1.6), sh)
    width = _num(el.get("width", sw - left - 0.7), sw)
    height = _num(el.get("height", max(1.0, 0.38 * n_rows)), sh)
    shape = slide.shapes.add_table(n_rows, n_cols, Inches(left), Inches(top),
                                   Inches(width), Inches(height))
    table = shape.table
    try:
        table.first_row = False
        table.horz_banding = False
    except Exception:  # noqa: BLE001
        pass
    header = bool(el.get("header", True))
    header_fill = el.get("header_fill") or theme.get("accent")
    header_color = el.get("header_color") or theme.get("accent_on", "#FFFFFF")
    body_color = el.get("body_color") or theme.get("ink")
    font_size = _font_size(el.get("font_size"), 11.5)
    # 列宽：按每列最长文本给一个粗略比例，避免“日期”“区域”被压成一个字。
    lengths = []
    for c in range(n_cols):
        lens = [len(str(columns[c]))] if c < len(columns) else []
        lens += [len(r[c]) if c < len(r) else 0 for r in rows]
        lengths.append(max(1, min(20, max(lens, default=1))))
    total_len = sum(lengths)
    col_widths = el.get("col_widths")
    if not isinstance(col_widths, list) or len(col_widths) != n_cols:
        col_widths = [max(0.7, width * (n / total_len)) for n in lengths]
    for i, w in enumerate(col_widths):
        try:
            table.columns[i].width = Inches(_num(w, width))
        except Exception:  # noqa: BLE001
            pass
    row_heights = el.get("row_heights")
    default_row = max(0.26, min(0.46, height / max(1, n_rows)))
    for r in range(n_rows):
        try:
            table.rows[r].height = Inches(
                _num(row_heights[r], height) if isinstance(row_heights, list)
                and r < len(row_heights) else default_row)
        except Exception:  # noqa: BLE001
            pass
    for r in range(n_rows):
        is_head = header and r == 0
        values = columns if is_head else (rows[r - (1 if header else 0)]
                                          if r - (1 if header else 0) < len(rows) else [])
        for c in range(n_cols):
            cell = table.cell(r, c)
            value = values[c] if c < len(values) else ""
            cell_spec = value if isinstance(value, dict) else {}
            cell.text = str(cell_spec.get("text", "") if isinstance(value, dict)
                            else ("" if value is None else value))
            fill = cell_spec.get("fill") or (
                header_fill if is_head else
                (theme.get("surface_alt", theme.get("card"))
                 if r % 2 == 1 else theme.get("surface", "#FFFFFF")))
            _fill(cell, fill, theme)
            _set_cell_border(cell, theme.get("line") or "#DDE3EA")
            try:
                cell.vertical_anchor = 3  # middle
                cell.margin_left = Inches(0.06)
                cell.margin_right = Inches(0.06)
                cell.margin_top = Inches(0.02)
                cell.margin_bottom = Inches(0.02)
            except Exception:  # noqa: BLE001
                pass
            for p in cell.text_frame.paragraphs:
                p.alignment = _ALIGN.get(str(cell_spec.get("align",
                                                            el.get("align", "left"))).lower(), 1)
                for run in p.runs:
                    _apply_run(run, {
                        "size": cell_spec.get("size", font_size),
                        "bold": cell_spec.get("bold", is_head),
                        "color": cell_spec.get("color", header_color if is_head else body_color),
                        "font": el.get("font"),
                    }, theme, {})
    if el.get("line"):
        _line(shape, el["line"], theme)


def _set_cell_border(cell, color: str) -> None:
    try:
        from pptx.oxml.ns import qn

        tc_pr = cell._tc.get_or_add_tcPr()
        for tag in ("a:lnL", "a:lnR", "a:lnT", "a:lnB"):
            for old in tc_pr.findall(qn(tag)):
                tc_pr.remove(old)
        # DrawingML 要求 lnL/lnR/lnT/lnB 排在填充之前；倒序 insert(0) 后
        # 恰好是正确顺序，PowerPoint 打开时不会提示“修复”。
        for tag in ("a:lnB", "a:lnT", "a:lnR", "a:lnL"):
            ln = tc_pr.makeelement(qn(tag), {"w": "6350", "cap": "flat",
                                             "cmpd": "sng", "algn": "ctr"})
            solid = ln.makeelement(qn("a:solidFill"), {})
            clr = solid.makeelement(qn("a:srgbClr"), {"val": (color or "#DDE3EA")[1:]})
            solid.append(clr)
            ln.append(solid)
            tc_pr.insert(0, ln)
    except Exception:  # noqa: BLE001
        pass


def _chart_number(value) -> float:
    """图表数值：接受 21%、1,000、1.2 万/亿等常见写法。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    original = str(value).strip()
    text = original.replace(",", "").replace(" ", "")
    mult = 1.0
    for suffix, factor in (("亿", 1e8), ("万", 1e4)):
        if text.endswith(suffix):
            text = text[:-len(suffix)]
            mult = factor
            break
    if text.endswith(("%", "％")):
        text = text[:-1]
    try:
        return float(text) * mult
    except ValueError as e:
        raise ValueError(f"图表数值无法解析：{original!r}") from e


def _add_chart(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.util import Inches, Pt

    kind = str(el.get("chart_type") or el.get("type") or "column").lower()
    chart_name = _XL_CHART.get(kind, "COLUMN_CLUSTERED")
    chart_type = getattr(XL_CHART_TYPE, chart_name)
    cats = [str(c) for c in (el.get("categories") or [])]
    series = el.get("series") or []
    if isinstance(series, dict):
        series = [{"name": k, "values": v} for k, v in series.items()]
    series_list = []
    values_list = []
    for s in series:
        if isinstance(s, dict):
            series_list.append(str(s.get("name", "系列")))
            values_list.append([_chart_number(v) for v in s.get("values", [])])
        else:
            series_list.append("系列")
            values_list.append([_chart_number(v) for v in s])
    # 折线图按 X 排序：CSV 行序乱时，连线会来回折，看起来像剧烈波动。
    if kind in ("line", "line_chart", "xy_line") and len(cats) > 1:
        def _key(i: int):
            text = cats[i].replace(",", "").strip()
            try:
                return (0, float(text))
            except ValueError:
                return (1, text)
        order = sorted(range(len(cats)), key=_key)
        cats = [cats[i] for i in order]
        values_list = [[vals[i] for i in order if i < len(vals)]
                       for vals in values_list]
    # 饼图/环形图不能表示负数：硬画会把负值截成 0，误导读者。
    if kind in ("pie", "doughnut", "pie_chart", "doughnut_chart"):
        if any(v < 0 for vals in values_list for v in vals):
            raise ValueError("饼图不能表示负数；请改用柱状图/折线图，或先取绝对值并说明口径")
    data = CategoryChartData()
    data.categories = cats
    for name, vals in zip(series_list, values_list):
        data.add_series(name, vals)
    left = _num(el.get("left", 0.8), sw)
    top = _num(el.get("top", 1.6), sh)
    width = _num(el.get("width", sw - 1.6), sw)
    height = _num(el.get("height", sh - 2.2), sh)
    gf = slide.shapes.add_chart(chart_type, Inches(left), Inches(top),
                                Inches(width), Inches(height), data)
    chart = gf.chart
    if el.get("title"):
        chart.has_title = True
        chart.chart_title.text_frame.text = str(el["title"])
    else:
        chart.has_title = False
    chart.has_legend = bool(el.get("legend", len(series) > 1))
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    try:
        chart.font.name = theme.get("font")
        chart.font.size = Pt(_font_size(el.get("font_size"), 10))
        chart.font.color.rgb = _rgb(theme.get("muted"), theme)
    except Exception:  # noqa: BLE001
        pass
    if el.get("data_labels"):
        try:
            chart.plots[0].has_data_labels = True
            dl = chart.plots[0].data_labels
            dl.font.size = Pt(_font_size(el.get("label_size"), 9))
            dl.number_format = str(el.get("number_format", "General"))
            dl.number_format_is_linked = False
        except Exception:  # noqa: BLE001
            pass
    try:
        colors = el.get("colors") or [theme.get("accent"), theme.get("accent2"),
                                      "#7F77DD", "#BA7517", "#D4537E"]
        for i, s in enumerate(chart.series):
            c = _rgb(colors[i % len(colors)], theme)
            if c is not None:
                s.format.fill.solid()
                s.format.fill.fore_color.rgb = c
    except Exception:  # noqa: BLE001
        pass
    if kind in {"pie", "doughnut"}:
        try:
            chart.plots[0].vary_by_categories = True
        except Exception:  # noqa: BLE001
            pass
    try:
        plot = chart.plots[0]
        if kind in {"bar", "column", "stacked_bar", "stacked_column"}:
            plot.gap_width = 55
            try:
                plot.overlap = 0
            except Exception:  # noqa: BLE001
                pass
        if kind in {"line", "area"}:
            for series in chart.series:
                try:
                    series.format.line.width = Pt(2.25)
                except Exception:  # noqa: BLE001
                    pass
        value_axis = chart.value_axis
        value_axis.has_major_gridlines = True
        value_axis.major_gridlines.format.line.color.rgb = _rgb(theme.get("line"), theme)
        value_axis.major_gridlines.format.line.width = Pt(0.6)
        value_axis.tick_labels.font.size = Pt(9)
        value_axis.tick_labels.font.color.rgb = _rgb(theme.get("muted"), theme)
        category_axis = chart.category_axis
        category_axis.tick_labels.font.size = Pt(9)
        category_axis.format.line.color.rgb = _rgb(theme.get("line"), theme)
        if chart.has_legend:
            chart.legend.font.size = Pt(9)
            chart.legend.font.color.rgb = _rgb(theme.get("muted"), theme)
    except Exception:  # noqa: BLE001
        pass


def _resolve_asset(slide, raw: str) -> Path | None:
    """图片/模板路径：只通过当前 ctx 的沙箱解析。"""
    ctx = getattr(slide, "_laser_ctx", None)
    if ctx is None:
        return None
    try:
        return ctx.sandbox.resolve(raw, must_exist=True)
    except Exception:  # noqa: BLE001
        return None


def _add_element(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    if not isinstance(el, dict):
        return
    kind = str(el.get("type") or "text").lower()
    if kind in ("text", "textbox", "paragraph"):
        _add_text_box(slide, el, theme, sw, sh)
    elif kind in ("shape", "rect", "rectangle", "ellipse", "line", "arrow"):
        _add_shape(slide, el, theme, sw, sh)
    elif kind in ("image", "picture", "img"):
        _add_picture(slide, el, theme, sw, sh)
    elif kind in ("table", "grid"):
        _add_table(slide, el, theme, sw, sh)
    elif kind in ("chart", "graph"):
        _add_chart(slide, el, theme, sw, sh)


def _add_text_box(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    from pptx.enum.text import MSO_ANCHOR
    from pptx.util import Inches

    left = _num(el.get("left", 0.8), sw)
    top = _num(el.get("top", 1.6), sh)
    width = _num(el.get("width", sw - left - 0.8), sw)
    height = _num(el.get("height", 1.0), sh)
    box = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    box._laser_ctx = getattr(slide, "_laser_ctx", None)
    tf = box.text_frame
    try:
        tf.margin_left = Inches(_num(el.get("margin_left", 0.02), sw))
        tf.margin_right = Inches(_num(el.get("margin_right", 0.02), sw))
        tf.margin_top = Inches(_num(el.get("margin_top", 0.02), sh))
        tf.margin_bottom = Inches(_num(el.get("margin_bottom", 0.02), sh))
        anchor = str(el.get("valign", "top")).lower()
        tf.vertical_anchor = {"top": MSO_ANCHOR.TOP, "middle": MSO_ANCHOR.MIDDLE,
                              "bottom": MSO_ANCHOR.BOTTOM}.get(anchor, MSO_ANCHOR.TOP)
    except Exception:  # noqa: BLE001
        pass
    paras, _ = _text_elements(el, {})
    _fill_text_frame(tf, paras, theme, {
        "size": el.get("size", 18),
        "color": el.get("color", theme.get("ink")),
        "bold": el.get("bold", False),
        "italic": el.get("italic", False),
        "align": el.get("align", "left"),
        "bullet": el.get("bullet", False),
        "bullet_char": el.get("bullet_char", "•"),
        "font": el.get("font"),
        "line_spacing": el.get("line_spacing"),
    })
    if el.get("fill"):
        _fill(box, el["fill"], theme, el.get("fill_alpha"))
    if el.get("line"):
        _line(box, el["line"], theme, el.get("line_alpha"))
    else:
        _line(box, None, theme)
    if el.get("rotation"):
        box.rotation = float(el["rotation"])


# ── 版式 ────────────────────────────────────────────────────────────────

def _clear_slides(prs) -> None:
    """清掉模板自带的示例页，只保留母版/版式。"""
    try:
        from pptx.oxml.ns import qn

        sld_id_lst = prs.slides._sldIdLst
        for sld_id in list(sld_id_lst):
            r_id = sld_id.get(qn("r:id"))
            if r_id:
                prs.part.drop_rel(r_id)
            sld_id_lst.remove(sld_id)
    except Exception:  # noqa: BLE001
        pass


def _blank(prs):
    layouts = prs.slide_layouts
    for name in ("Blank", "空白"):
        for layout in layouts:
            if (layout.name or "").strip().lower() == name.lower():
                return layout
    return layouts[min(6, len(layouts) - 1)]


def _pick_layout(prs, raw: Any):
    layouts = prs.slide_layouts
    if raw is None or raw == "":
        return _blank(prs)
    if isinstance(raw, int) or (isinstance(raw, str) and raw.strip().isdigit()):
        idx = int(raw)
        return layouts[max(0, min(idx, len(layouts) - 1))]
    key = str(raw).strip().lower()
    if key in ("blank", "custom", "空白"):
        return _blank(prs)
    # 常见别名 → 默认模板里的版式序号（Title Slide / Title and Content /
    # Section Header / Title Only）。套用户模板时按名字找，找不到再回退。
    alias = {"cover": 0, "title": 0, "content": 1, "bullets": 1,
             "table": 5, "section": 2, "divider": 2}
    if key in alias:
        return layouts[min(alias[key], len(layouts) - 1)]
    for layout in layouts:
        if (layout.name or "").strip().lower() == key:
            return layout
    return _blank(prs)


def _set_placeholder_text(shape, text: Any, theme: dict, size: float,
                          color: Any, bold: bool = False) -> None:
    if shape is None:
        return
    try:
        tf = shape.text_frame
        paras = text if isinstance(text, list) else [text]
        _fill_text_frame(tf, paras, theme, {
            "size": size, "color": color, "bold": bold, "align": "left",
            "bullet": False,
        })
    except Exception:  # noqa: BLE001
        pass


def _placeholders(slide):
    try:
        return {int(p.placeholder_format.idx): p for p in slide.placeholders}
    except Exception:  # noqa: BLE001
        return {}


def _placeholder_by_type(slide, types):
    """按 placeholder 类型找（Title/Center Title/Body/Subtitle…）。

    固定 idx 在自带模板里通常成立，但用户模板常把标题放在 Center Title、
    正文放在 OBJECT；找不到时返回 None，由调用方用文本框兜底。
    """
    try:
        for p in slide.placeholders:
            if p.placeholder_format.type in types:
                return p
    except Exception:  # noqa: BLE001
        pass
    return None


def _layout_text_height(prs) -> tuple[float, float]:
    return (float(prs.slide_width) / EMU_PER_INCH, float(prs.slide_height) / EMU_PER_INCH)


def _title_size(text: str, default: float = 30) -> float:
    n = len(str(text or ""))
    if n > 40:
        return 20
    if n > 32:
        return 23
    if n > 24:
        return 26
    if n > 17:
        return 28
    return default


def _add_footer(slide, theme: dict, sw: float, sh: float, index: int,
                total: int, label: str = "") -> None:
    from pptx.util import Inches, Pt

    try:
        line = slide.shapes.add_shape(1, Inches(0.75), Inches(sh - 0.48),
                                      Inches(sw - 1.5), Inches(0.01))
        _fill(line, theme.get("line"), theme)
        _line(line, None, theme)
        if label:
            tb = slide.shapes.add_textbox(Inches(0.75), Inches(sh - 0.42),
                                          Inches(sw - 2.2), Inches(0.25))
            p = tb.text_frame.paragraphs[0]
            p.text = label
            for r in p.runs:
                r.font.size = Pt(9)
                r.font.name = theme.get("font")
                r.font.color.rgb = _rgb(theme.get("subtle"), theme)
        num = slide.shapes.add_textbox(Inches(sw - 1.35), Inches(sh - 0.43),
                                       Inches(0.8), Inches(0.25))
        p = num.text_frame.paragraphs[0]
        p.alignment = 3
        p.text = f"{index:02d} / {total:02d}"
        for r in p.runs:
            r.font.size = Pt(9)
            r.font.name = theme.get("latin_font")
            r.font.color.rgb = _rgb(theme.get("subtle"), theme)
    except Exception:  # noqa: BLE001
        pass


_COVER_VARIANTS = ("editorial", "split", "poster", "band")
_COVER_LAST: str | None = None


def line_color(theme: dict) -> str:
    return str(theme.get("line") or "#DDE3EA")


def _lum_color(color: str) -> float:
    try:
        value = str(color or "").lstrip("#")
        r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
        return (r * 299 + g * 587 + b * 114) / 1000
    except Exception:  # noqa: BLE001
        return 0.0


def _mix_hex(base: str, accent: str, amount: float) -> str:
    """把强调色少量混进底色：数据页有可见分区，又不会变成深色页。"""
    try:
        b = str(base or "").lstrip("#")
        a = str(accent or "").lstrip("#")
        br, bg_, bb = (int(b[i:i + 2], 16) for i in (0, 2, 4))
        ar, ag, ab = (int(a[i:i + 2], 16) for i in (0, 2, 4))
        amount = max(0.0, min(1.0, float(amount)))
        return "#" + "".join(
            f"{int(x * (1 - amount) + y * amount):02X}"
            for x, y in ((br, ar), (bg_, ag), (bb, ab))
        )
    except Exception:  # noqa: BLE001
        return base


def _lighten(color: str, amount: float) -> str:
    return _mix_hex(color, "#FFFFFF", amount)


def _cover_date(spec: dict) -> str:
    if spec.get("date", True) is False:
        return ""
    import datetime as _dt

    return str(spec.get("date") or _dt.datetime.now().strftime("%Y-%m-%d"))


def pick_cover_variant(seed: str = "", requested: str = "",
                       style: str = "") -> str:
    """选封面构图：同一套设计系统内轮换，不永远是一张右侧圆点封面。

    - 用户/模板显式给 `cover_variant` 时尊重；
    - swiss → 网格；其余每次构建轮换（同一进程内保证相邻两次不同）。
    测试可传固定 `requested` 或环境变量，避免快照抖动。
    """
    global _COVER_LAST

    import hashlib
    import os
    import time

    req = str(requested or "").strip().lower()
    if req in _COVER_VARIANTS or req == "grid":
        return req
    style = str(style or "").strip().lower()
    if style == "swiss":
        return "grid"
    if style == "minimal":
        return "poster"
    env = str(os.environ.get("LASER_COVER_VARIANT") or "").strip().lower()
    if env in _COVER_VARIANTS or env == "grid":
        return env
    digest = hashlib.sha256(
        f"{seed}|{time.time_ns()}".encode("utf-8", "replace")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(_COVER_VARIANTS)
    variant = _COVER_VARIANTS[idx]
    # 随机仍可能连续抽到同一张；显式跳过上一次，保证“每次重测会变”。
    if variant == _COVER_LAST and len(_COVER_VARIANTS) > 1:
        variant = _COVER_VARIANTS[(idx + 1) % len(_COVER_VARIANTS)]
    _COVER_LAST = variant
    return variant


def _cover(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)

    cover_style = str(spec.get("variant") or theme.get("cover_style")
                      or "gradient").lower()
    variant = str(spec.get("cover_variant") or theme.get("cover_variant")
                  or "").lower()
    spec_style = str(spec.get("variant") or "").strip().lower()
    if spec_style == "swiss":
        variant = "grid"
    elif spec_style == "minimal":
        variant = "poster"
    elif spec_style == "editorial":
        variant = "editorial"
    if variant not in _COVER_VARIANTS and variant != "grid":
        variant = ("grid" if cover_style == "swiss"
                   else "poster" if cover_style == "minimal"
                   else "editorial")
    light = variant in ("poster", "grid", "split", "band")
    ink = theme.get("ink", "#1F2937") if light else theme.get("cover_ink", "#FFFFFF")
    accent = theme.get("accent", "#2563EB")
    accent2 = theme.get("accent2", accent)
    dark_accent = accent2 if _lum_color(accent2) > 110 else (
        accent if _lum_color(accent) > 110 else _lighten(accent2 or accent, 0.58))
    muted = theme.get("muted", "#6B7280") if light else theme.get("subtle", "#CBD5E1")
    title = str(spec.get("title") or "")
    sub = str(spec.get("subtitle") or "")
    brand = "LASER  ·  PRESENTATION"

    if variant == "editorial":
        _add_background(slide, {"gradient": [theme.get("cover_bg"),
                                             theme.get("cover_bg2")],
                                "angle": 35}, theme, sw, sh)
        # 右侧细线 + 超大留白，不再叠三个装饰圆。
        _add_shape(slide, {"type": "shape", "shape": "rect",
                           "left": sw - 0.72, "top": 1.05, "width": 0.028,
                           "height": sh - 2.1, "fill": dark_accent,
                           "fill_alpha": 0.6, "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": 1.0, "width": 0.62, "height": 0.06,
                           "fill": dark_accent, "line": None}, theme, sw, sh)
        _text(slide, brand, 0.85, 0.62, 6.0, 0.32, theme,
              size=9, color=dark_accent, bold=True, font=theme.get("latin_font"))
        _text(slide, title, 0.82, 1.45, sw - 2.3, 2.7, theme,
              size=_title_size(title, 52), color=ink, bold=True,
              font=theme.get("display_font"), line_spacing=1.05)
        if sub:
            _text(slide, sub, 0.85, 4.25, sw - 2.4, 0.8, theme,
                  size=17, color=dark_accent, line_spacing=1.3)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": sh - 1.18, "width": sw - 1.7, "height": 0.008,
                           "fill": ink, "fill_alpha": 0.2, "line": None},
                   theme, sw, sh)
        _date = _cover_date(spec)
        if _date:
            _text(slide, _date, 0.85, sh - 0.92, 4.0, 0.3, theme,
                  size=11, color=muted, font=theme.get("latin_font"))
        _text(slide, "LAser · DESIGNED PRESENTATION", sw - 4.35, sh - 0.92,
              3.5, 0.3, theme, size=9, color=muted, align="right")

    elif variant == "split":
        _add_background(slide, {"color": theme.get("bg")}, theme, sw, sh)
        panel_w = sw * 0.58
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0,
                           "top": 0, "width": panel_w, "height": sh,
                           "fill": theme.get("cover_bg", "#122033"),
                           "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": panel_w,
                           "top": 0, "width": 0.08, "height": sh,
                           "fill": accent, "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": panel_w + 0.08,
                           "top": 0, "width": sw - panel_w - 0.08, "height": sh,
                           "fill": theme.get("surface_alt", theme.get("surface")),
                           "line": None}, theme, sw, sh)
        _text(slide, brand, 0.85, 0.62, 6.0, 0.32, theme,
              size=9, color=dark_accent, bold=True, font=theme.get("latin_font"))
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": 1.0, "width": 0.62, "height": 0.06,
                           "fill": dark_accent, "line": None}, theme, sw, sh)
        _text(slide, title, 0.82, 1.45, panel_w - 1.2, 2.8, theme,
              size=_title_size(title, 46), color=theme.get("cover_ink", "#FFFFFF"),
              bold=True, font=theme.get("display_font"), line_spacing=1.06)
        if sub:
            _text(slide, sub, 0.85, 4.35, panel_w - 1.3, 0.9, theme,
                  size=16, color=theme.get("cover_muted", "#DCE8F5"),
                  line_spacing=1.35)
        _date = _cover_date(spec)
        if _date:
            _text(slide, _date, 0.85, sh - 0.9, 4.0, 0.3, theme,
                  size=11, color=theme.get("cover_muted", "#DCE8F5"),
                  font=theme.get("latin_font"))
        panel_bg = str(theme.get("surface_alt") or theme.get("surface") or "#FFFFFF")
        panel_ink = ("#F2F0EA" if _lum_color(panel_bg) < 120
                     else theme.get("muted") or "#5B6B7C")
        _text(slide, "01", panel_w + 0.55, 1.15, 2.4, 1.4, theme,
              size=83, color=dark_accent, bold=True, font=theme.get("display_font"))
        _text(slide, "PRESENTATION", panel_w + 0.6, sh - 1.45, 3.2, 0.3,
              theme, size=10, color=panel_ink, bold=True,
              font=theme.get("latin_font"))
        _text(slide, "LAser · DESIGNED", panel_w + 0.6, sh - 1.12, 3.2, 0.3,
              theme, size=9, color=panel_ink)

    elif variant == "poster":
        _add_background(slide, {"color": theme.get("bg")}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": 0.86, "width": sw - 1.7, "height": 0.014,
                           "fill": accent, "line": None}, theme, sw, sh)
        _text(slide, brand, 0.85, 0.58, sw - 1.7, 0.3, theme,
              size=9, color=theme.get("accent_text") or accent, bold=True, align="center",
              font=theme.get("latin_font"))
        _text(slide, title, 0.9, 1.62, sw - 1.8, 2.65, theme,
              size=_title_size(title, 55), color=ink, bold=True,
              align="center", font=theme.get("display_font"), line_spacing=1.04)
        _add_shape(slide, {"type": "shape", "shape": "rect",
                           "left": sw / 2 - 0.45, "top": 4.28, "width": 0.9,
                           "height": 0.06, "fill": accent, "line": None},
                   theme, sw, sh)
        if sub:
            _text(slide, sub, 1.4, 4.48, sw - 2.8, 0.8, theme,
                  size=18, color=muted, align="center", line_spacing=1.3)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": sh - 0.95, "width": sw - 1.7, "height": 0.008,
                           "fill": line_color(theme), "line": None}, theme, sw, sh)
        _date = _cover_date(spec)
        if _date:
            _text(slide, _date, 0.85, sh - 0.7, 4.0, 0.3, theme,
                  size=11, color=muted, font=theme.get("latin_font"))
        _text(slide, "LAser · DESIGNED PRESENTATION", sw - 4.35, sh - 0.7,
              3.5, 0.3, theme, size=9, color=muted, align="right")

    elif variant == "band":
        _add_background(slide, {"color": theme.get("bg")}, theme, sw, sh)
        band_h = sh * 0.66
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0,
                           "top": 0, "width": sw, "height": band_h,
                           "fill": theme.get("cover_bg", "#122033"),
                           "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": 1.0, "width": 0.62, "height": 0.06,
                           "fill": dark_accent, "line": None}, theme, sw, sh)
        _text(slide, brand, 0.85, 0.62, 6.0, 0.32, theme,
              size=9, color=dark_accent, bold=True, font=theme.get("latin_font"))
        _text(slide, title, 0.82, 1.45, sw - 1.9, 2.55, theme,
              size=_title_size(title, 48), color=theme.get("cover_ink", "#FFFFFF"),
              bold=True, font=theme.get("display_font"), line_spacing=1.05)
        _text(slide, "01", 0.85, band_h + 0.18, 2.2, 0.95, theme,
              size=58, color=theme.get("accent_text") or accent, bold=True, font=theme.get("display_font"))
        if sub:
            _text(slide, sub, 2.55, band_h + 0.34, sw - 4.0, 0.7, theme,
                  size=17, color=ink, line_spacing=1.25)
        _date = _cover_date(spec)
        if _date:
            _text(slide, _date, sw - 4.55, sh - 0.62, 3.5, 0.3, theme,
                  size=11, color=muted, align="right",
                  font=theme.get("latin_font"))
        _text(slide, "LAser · DESIGNED", 0.85, sh - 0.62, 3.0, 0.3,
              theme, size=9, color=muted)

    else:  # grid
        _add_background(slide, {"color": theme.get("bg")}, theme, sw, sh)
        for x in (0.8, sw * 0.25, sw * 0.5, sw * 0.75, sw - 0.8):
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": 0.8, "width": 0.006, "height": sh - 1.6,
                               "fill": line_color(theme), "fill_alpha": 0.35,
                               "line": None}, theme, sw, sh)
        for y in (0.8, sh * 0.62, sh - 0.8):
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": sw - 1.6, "height": 0.006,
                               "fill": line_color(theme), "fill_alpha": 0.35,
                               "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect",
                           "left": sw - 3.1, "top": 1.05, "width": 2.1,
                           "height": 2.1, "fill": accent, "fill_alpha": 0.1,
                           "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85,
                           "top": 1.0, "width": 0.9, "height": 0.1,
                           "fill": accent, "line": None}, theme, sw, sh)
        _text(slide, brand, 0.85, 0.62, 6.0, 0.32, theme,
              size=9, color=theme.get("accent_text") or accent, bold=True, font=theme.get("latin_font"))
        _text(slide, title, 0.82, 1.45, sw - 2.3, 2.7, theme,
              size=_title_size(title, 52), color=ink, bold=True,
              font=theme.get("display_font"), line_spacing=1.05)
        if sub:
            _text(slide, sub, 0.85, 4.25, sw - 2.4, 0.8, theme,
                  size=17, color=muted, line_spacing=1.3)
        _date = _cover_date(spec)
        if _date:
            _text(slide, _date, 0.85, sh - 0.9, 4.0, 0.3, theme,
                  size=11, color=muted, font=theme.get("latin_font"))
        _text(slide, "LAser · DESIGNED PRESENTATION", sw - 4.35, sh - 0.9,
              3.5, 0.3, theme, size=9, color=muted, align="right")

    # 封面不加页码；如果用户 hard-code 了 page_number 才加
    if spec.get("page_number"):
        _add_footer(slide, theme, sw, sh, index, total, str(spec.get("footer") or ""))


def _section(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    style = str(theme.get("section_style") or "number").lower()
    band = style == "band"
    if band:
        _add_background(slide, spec.get("background") or theme.get("bg"),
                        theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0,
                           "top": 0, "width": 4.35, "height": sh,
                           "fill": theme.get("accent"), "line": None},
                   theme, sw, sh)
    else:
        _add_background(slide, spec.get("background") or {
            "gradient": [theme.get("section_bg"), theme.get("section_bg2")],
            "angle": 30,
        }, theme, sw, sh)
        # 右侧淡色圆，给大字页面一点纵深；不抢正文。
        for left, top, size, alpha in (
                (sw - 3.7, -1.4, 4.6, 0.10), (sw - 2.15, 4.9, 2.2, 0.08)):
            _add_shape(slide, {"type": "shape", "shape": "ellipse", "left": left,
                               "top": top, "width": size, "height": size,
                               "fill": theme.get("accent2"), "fill_alpha": alpha,
                               "line": None}, theme, sw, sh)
    no = str(spec.get("number") or f"{index:02d}")
    title = str(spec.get("title") or "").strip()
    title = re.sub(r"^\s*0\d{1,2}\s*[、.．\-]?\s*", "", title).strip() or title
    title = re.sub(r"^\s*\d{1,2}\s*[、.．\-]\s*", "", title).strip() or title
    kicker = str(spec.get("kicker") or f"SECTION {no}").strip()
    subtitle = str(spec.get("subtitle") or "").strip()
    items = _norm_items(spec.get("items") or spec.get("bullets"))[:3]
    if band:
        _text(slide, no, 0.52, 1.05, 3.3, 2.4, theme,
              size=float(theme.get("section_number_size", 150)) * 0.8,
              color=theme.get("accent_on", "#FFFFFF"), bold=True,
              line_spacing=0.9, font=theme.get("latin_font"))
        _text(slide, kicker, 4.9, 1.25, 4.8, 0.28, theme, size=9,
              color=theme.get("accent_text") or theme.get("accent"), bold=True)
        _text(slide, title, 4.9, 1.55, sw - 5.4, 1.55, theme,
              size=_title_size(title, theme.get("title_size", 36)),
              color=theme.get("ink"), bold=True, line_spacing=1.08,
              font=theme.get("display_font"))
        if subtitle:
            _text(slide, subtitle, 4.92, 3.28, sw - 5.4, 0.7, theme,
                  size=15, color=theme.get("muted"), line_spacing=1.35)
        if items:
            y = 4.05
            for n, item in enumerate(items, 1):
                _text(slide, f"{n:02d}", 4.92, y, 0.45, 0.24, theme,
                      size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
                line = item["title"]
                if item.get("desc"):
                    line += "：" + item["desc"]
                _text(slide, line, 5.5, y - 0.03, sw - 6.0, 0.5, theme,
                      size=12, color=theme.get("ink"), line_spacing=1.25)
                y += 0.62
        _rule(slide, 4.9, sh - 0.78, sw - 5.5, theme, sw, sh,
              color=theme.get("line"), height=0.012)
    else:
        _text(slide, no, 0.62, 1.02, 4.0, 2.7, theme,
              size=float(theme.get("section_number_size", 150)),
              color=theme.get("accent2"), bold=True, line_spacing=0.9,
              font=theme.get("latin_font"))
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 4.95,
                           "top": 1.55, "width": 0.02, "height": 3.35,
                           "fill": theme.get("accent2"), "fill_alpha": 0.55,
                           "line": None}, theme, sw, sh)
        _text(slide, kicker, 5.25, 1.3, 4.8, 0.28, theme, size=9,
              color=theme.get("accent2"), bold=True)
        if title:
            _text(slide, title, 5.22, 1.62, sw - 5.85, 1.65, theme,
                  size=_title_size(title, theme.get("title_size", 38)),
                  color=theme.get("section_ink", "#FFFFFF"), bold=True,
                  line_spacing=1.08, font=theme.get("display_font"))
        if subtitle:
            _text(slide, subtitle, 5.25, 3.35, sw - 5.85, 0.66, theme,
                  size=15, color=theme.get("section_muted", "#DCE8F5"),
                  line_spacing=1.35)
        if items:
            y = 4.08
            for n, item in enumerate(items, 1):
                _text(slide, f"{n:02d}", 5.25, y, 0.45, 0.24, theme,
                      size=9, color=theme.get("accent2"), bold=True)
                line = item["title"]
                if item.get("desc"):
                    line += "：" + item["desc"]
                _text(slide, line, 5.82, y - 0.03, sw - 6.4, 0.5, theme,
                      size=12, color=theme.get("section_ink", "#FFFFFF"),
                      line_spacing=1.25)
                y += 0.62
        _rule(slide, 0.62, sh - 0.78, sw - 1.24, theme, sw, sh,
              color=theme.get("section_ink", "#FFFFFF"), alpha=0.18)
    _add_footer(slide, theme, sw, sh, index, total,
                "" if band else str(spec.get("footer") or "SECTION"))


def _content(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, spec.get("background") or theme.get("bg"), theme, sw, sh)
    title = str(spec.get("title") or "")
    if title:
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.75, "top": 0.62,
                           "width": 0.07, "height": 0.55, "fill": theme.get("accent"),
                           "line": None}, theme, sw, sh)
        tb = slide.shapes.add_textbox(Inches(1.0), Inches(0.5), Inches(sw - 1.9), Inches(0.8))
        _fill_text_frame(tb.text_frame, [title], theme, {
            "size": _title_size(title, 30), "color": theme.get("ink"),
            "bold": True, "bullet": False,
            "font": theme.get("display_font"),
        })
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.75, "top": 1.34,
                           "width": sw - 1.5, "height": 0.012, "fill": theme.get("line"),
                           "line": None}, theme, sw, sh)
    if spec.get("table"):
        _add_table(slide, {"left": 0.75, "top": 1.62, "width": sw - 1.5,
                           "height": sh - 2.45, **spec["table"]}, theme, sw, sh)
    else:
        paras = spec.get("bullets")
        if not isinstance(paras, list) or not paras:
            # schema/QA 把 items 算正文；内容页渲染必须跟同一口径，否则
            # layout=content + items 会通过检查却只剩一个标题。
            items = spec.get("items")
            if isinstance(items, list) and items:
                paras = []
                for item in items:
                    if isinstance(item, dict):
                        head = str(item.get("title") or item.get("label")
                                   or item.get("name") or "").strip()
                        desc = str(item.get("desc") or item.get("text")
                                   or item.get("value") or "").strip()
                        if head and desc:
                            paras.append(f"{head}：{desc}")
                        elif head or desc:
                            paras.append(head or desc)
                    else:
                        text = str(item).strip()
                        if text:
                            paras.append(text)
        if not isinstance(paras, list) or not paras:
            paras = [str(x) for x in (spec.get("subtitle"), spec.get("insight"),
                                       spec.get("text")) if str(x or "").strip()]
        # 超过 7 条就分两栏，避免字号被压到看不清。
        if len(paras) > 7:
            half = (len(paras) + 1) // 2
            cols = [paras[:half], paras[half:]]
        else:
            cols = [paras]
        gap = 0.25
        col_w = (sw - 1.5 - gap * (len(cols) - 1)) / len(cols)
        size = 20 if len(paras) <= 5 else 17
        longest = max((len(str(p.get("text") if isinstance(p, dict) else p))
                       for p in paras), default=0)
        if longest > 90:
            size -= 3
        elif longest > 55:
            size -= 1.5
        for ci, group in enumerate(cols):
            left = 0.82 + ci * (col_w + gap)
            tb = slide.shapes.add_textbox(Inches(left), Inches(1.62),
                                          Inches(col_w), Inches(sh - 2.35))
            tb.text_frame.word_wrap = True
            _fill_text_frame(tb.text_frame, group, theme, {
                "size": size, "color": theme.get("ink"), "bullet": True,
                "bullet_char": "•", "line_spacing": 1.28,
                "space_after": 8,
            })
    _add_footer(slide, theme, sw, sh, index, total,
                str(spec.get("footer") or (title[:28] if title else "")))


def _table_slide(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, spec.get("background") or theme.get("bg"), theme, sw, sh)
    title = str(spec.get("title") or "数据表")
    tb = slide.shapes.add_textbox(Inches(0.75), Inches(0.5), Inches(sw - 1.5), Inches(0.7))
    _fill_text_frame(tb.text_frame, [title], theme, {
        "size": _title_size(title, 28), "color": theme.get("ink"),
        "bold": True, "bullet": False,
        "font": theme.get("display_font"),
    })
    _add_table(slide, {"left": 0.75, "top": 1.35, "width": sw - 1.5,
                       "height": sh - 2.1, **(spec.get("table") or {})}, theme, sw, sh)
    _add_footer(slide, theme, sw, sh, index, total, title[:28])


def _is_dark(bg: Any, theme: dict) -> bool:
    """粗略判断背景是否偏深，决定自定义页标题用白字还是墨色。"""
    colors: list[Any] = []
    if isinstance(bg, dict):
        colors = list(bg.get("gradient") or bg.get("colors") or [])
        if bg.get("color"):
            colors.append(bg["color"])
        if bg.get("image") and not colors:
            return True
    elif bg:
        colors = [bg]
    lum = []
    for c in colors:
        h = _color(c, theme)
        if not h:
            continue
        r, g, b = int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)
        lum.append((0.299 * r + 0.587 * g + 0.114 * b) / 255)
    return bool(lum) and sum(lum) / len(lum) < 0.52


def _custom(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    bg = spec.get("background") or theme.get("bg")
    _add_background(slide, bg, theme, sw, sh)
    if spec.get("title"):
        title_color = spec.get("title_color") or (
            theme.get("section_ink", "#FFFFFF") if _is_dark(bg, theme)
            else theme.get("ink"))
        tb = slide.shapes.add_textbox(Inches(0.75), Inches(0.45), Inches(sw - 1.5), Inches(0.8))
        _fill_text_frame(tb.text_frame, [str(spec["title"])], theme, {
            "size": _title_size(str(spec["title"]), 28), "color": title_color,
            "bold": True, "bullet": False,
        })
    for el in spec.get("elements") or []:
        _add_element(slide, el, theme, sw, sh)
    notes = spec.get("notes")
    if notes:
        _set_notes(slide, notes)
    if spec.get("page_number", True):
        _add_footer(slide, theme, sw, sh, index, total, str(spec.get("footer") or ""))


def _set_notes(slide, notes: Any) -> None:
    try:
        raw = notes if isinstance(notes, str) else "\n".join(str(x) for x in notes)
        lines = []
        for line in str(raw or "").splitlines():
            text = _clean_schema_text(line)
            if not text:
                continue
            if _is_structured_repr(text):
                continue
            if re.search(r"(?i)(error_code|warnings?\s*:|notes?\s*:|summary\s*:|"
                         r"quality\s*:|artifacts?\s*:|step[_ ]?id|run_id)", text):
                continue
            lines.append(text)
        if lines:
            slide.notes_slide.notes_text_frame.text = "\n".join(lines)[:3000]
    except Exception:  # noqa: BLE001
        pass


def _template_slide(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.enum.shapes import PP_PLACEHOLDER
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    layout = _pick_layout(prs, spec.get("layout"))
    slide = prs.slides.add_slide(layout)
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, spec.get("background"), theme, sw, sh)
    ph = _placeholders(slide)
    # 标题/正文按 placeholder **类型**找，不再假设 idx 0/1：用户模板可能把
    # 标题放在 Center Title，正文在 OBJECT/SUBTITLE，甚至整个版式没有标题占位符。
    title_shape = _placeholder_by_type(
        slide, (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE)) or ph.get(0)
    if title_shape is None:
        try:
            title_shape = slide.shapes.title
        except Exception:  # noqa: BLE001
            title_shape = None
    if spec.get("title"):
        if title_shape is not None:
            _set_placeholder_text(title_shape, spec["title"], theme,
                                  _title_size(str(spec["title"]), 28),
                                  theme.get("ink"), True)
        else:
            # Blank/自定义模板没有标题占位符时，至少把标题画出来。
            _text(slide, str(spec["title"]), 0.75, 0.42, sw - 1.5, 0.85,
                  theme, size=_title_size(str(spec["title"]), 28),
                  color=theme.get("ink"), bold=True)
    sub_shape = _placeholder_by_type(
        slide, (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT,
                PP_PLACEHOLDER.SUBTITLE)) or ph.get(1)
    if spec.get("subtitle"):
        if sub_shape is not None:
            _set_placeholder_text(sub_shape, spec["subtitle"], theme, 16,
                                  theme.get("muted"), False)
        else:
            _text(slide, str(spec["subtitle"]), 0.8, 1.3, sw - 1.6, 0.45,
                  theme, size=16, color=theme.get("muted"))
    if spec.get("bullets"):
        if sub_shape is not None:
            _set_placeholder_text(sub_shape, spec["bullets"], theme, 18,
                                  theme.get("ink"), False)
            for p in sub_shape.text_frame.paragraphs:
                _bullet(p, "•", theme)
        else:
            # 没有正文占位符：用普通文本框兜底，保证“给了内容就看得见”。
            top = 1.9 if spec.get("subtitle") else 1.7
            tb = slide.shapes.add_textbox(Inches(0.8), Inches(top),
                                          Inches(sw - 1.6), Inches(sh - top - 0.7))
            _fill_text_frame(tb.text_frame, spec["bullets"], theme, {
                "size": 18, "color": theme.get("ink"), "bullet": True,
            })
    if spec.get("table"):
        _add_table(slide, spec["table"], theme, sw, sh)
    for el in spec.get("elements") or []:
        _add_element(slide, el, theme, sw, sh)
    if spec.get("notes"):
        _set_notes(slide, spec["notes"])
    if spec.get("page_number"):
        _add_footer(slide, theme, sw, sh, index, total, str(spec.get("footer") or ""))


def _size(prs, raw: Any, template: bool) -> None:
    from pptx.util import Inches

    if raw is None:
        if not template:
            prs.slide_width = Inches(13.333)
            prs.slide_height = Inches(7.5)
        return
    if isinstance(raw, str) and ":" in raw:
        a, b = raw.split(":", 1)
        w = float(a)
        h = float(b)
        ratio = w / h if h else 16 / 9
        if abs(ratio - 16 / 9) < 0.02:
            prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
        elif abs(ratio - 4 / 3) < 0.02:
            prs.slide_width, prs.slide_height = Inches(10), Inches(7.5)
        else:
            prs.slide_width, prs.slide_height = Inches(13.333), Inches(13.333 / ratio)
        return
    if isinstance(raw, dict):
        prs.slide_width = Inches(_num(raw.get("width", 13.333), 1))
        prs.slide_height = Inches(_num(raw.get("height", 7.5), 1))
        return
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        prs.slide_width = Inches(_num(raw[0], 1))
        prs.slide_height = Inches(_num(raw[1], 1))
        return
    if isinstance(raw, (int, float)):
        prs.slide_width = Inches(float(raw))
        prs.slide_height = Inches(float(raw) * 9 / 16)


_TINTED_BG_LAYOUTS = {
    "kpi", "chart", "chart_insight", "trend", "data_chart",
    "comparison", "compare", "versus", "before_after",
    "timeline", "roadmap", "milestones", "table", "data",
}
_SIDE_RAIL_LAYOUTS = {
    "kpi", "chart", "chart_insight", "trend", "data_chart",
    "comparison", "compare", "versus", "before_after",
    "timeline", "roadmap", "milestones",
}


def _new_slide(prs, spec: dict, theme: dict):
    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    layout = str(spec.get("layout") or spec.get("type") or "content").lower()
    bg = spec.get("background")
    if bg is None:
        # 数据/关系页用“底色 + 4% 强调色”做很浅的分区，避免整份全是同一张
        # 白纸；只有浅色主题才混色，深色主题继续用原底色，保证文字对比度。
        base = str(theme.get("bg") or "#FFFFFF")
        if (layout in _TINTED_BG_LAYOUTS and _lum_color(base) > 170
                and theme.get("accent")):
            bg = {"color": _mix_hex(base, theme.get("accent"), 0.045)}
        else:
            bg = base
    _add_background(slide, bg, theme, sw, sh)
    if layout in _SIDE_RAIL_LAYOUTS:
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0,
                           "top": 0, "width": 0.16, "height": sh,
                           "fill": theme.get("accent"), "fill_alpha": 0.13,
                           "line": None}, theme, sw, sh)
    return slide, sw, sh


def _text(slide, paragraphs, left: float, top: float, width: float, height: float,
          theme: dict, *, size: float = 16, color=None, bold: bool = False,
          align: str = "left", bullet: bool = False, line_spacing: float = 1.2,
          space_after: float = 4, font: str | None = None):
    from pptx.util import Inches

    if isinstance(paragraphs, str):
        paragraphs = [paragraphs]
    box = slide.shapes.add_textbox(Inches(left), Inches(top),
                                   Inches(width), Inches(height))
    box.text_frame.word_wrap = True
    _fill_text_frame(box.text_frame, paragraphs, theme, {
        "size": size, "color": color or theme.get("ink"), "bold": bold,
        "align": align, "bullet": bullet, "line_spacing": line_spacing,
        "space_after": space_after, "font": font or theme.get("font"),
    })
    return box


def _slide_header(slide, spec: dict, theme: dict, sw: float, sh: float,
                  default_size: float = 28) -> str:
    default_size = float(theme.get("title_size") or default_size)
    title = str(spec.get("title") or "").strip()
    kicker = str(spec.get("kicker") or spec.get("eyebrow") or "").strip()
    section = str(spec.get("section") or "").strip()
    if not kicker and section and section != title:
        kicker = section
    if kicker:
        _text(slide, kicker, 0.78, 0.28, sw - 1.6, 0.3, theme,
              size=10, color=theme.get("accent_text") or theme.get("accent"), bold=True)
    if title:
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.75, "top": 0.62,
                           "width": 0.07, "height": 0.55, "fill": theme.get("accent"),
                           "line": None}, theme, sw, sh)
        _text(slide, title, 0.98, 0.46, sw - 1.75, 0.85, theme,
              size=_title_size(title, default_size), bold=True,
              font=theme.get("display_font"))
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.75, "top": 1.35,
                           "width": sw - 1.5, "height": 0.012,
                           "fill": theme.get("line"), "line": None}, theme, sw, sh)
    return title


def _slide_footer(slide, spec: dict, theme: dict, sw: float, sh: float,
                  index: int, total: int, title: str) -> None:
    source = str(spec.get("source") or spec.get("note") or "").strip()
    if source:
        _text(slide, source, 0.75, sh - 0.78, sw - 2.1, 0.22, theme,
              size=8, color=theme.get("subtle"))
    _add_footer(slide, theme, sw, sh, index, total,
                str(spec.get("footer") or (title[:28] if title else "")))


def _panel(slide, left: float, top: float, width: float, height: float,
           theme: dict, sw: float, sh: float, *, fill=None, line=None):
    _add_shape(slide, {"type": "shape", "shape": "round", "left": left, "top": top,
                       "width": width, "height": height,
                       "fill": fill if fill is not None else theme.get("card"),
                       "line": line if line is not None else theme.get("line"),
                       "shadow": True}, theme, sw, sh)


def _norm_items(raw) -> list[dict]:
    out: list[dict] = []
    for item in raw or []:
        if isinstance(item, dict):
            d = dict(item)
            d["title"] = str(d.get("title") or d.get("label") or d.get("name")
                             or d.get("text") or "").strip()
            d["desc"] = str(d.get("desc") or d.get("detail") or d.get("description")
                            or "").strip()
            out.append(d)
            continue
        text = str(item or "").strip()
        if not text:
            continue
        title, desc = _split_item_text(text)
        if not title and not desc:
            continue
        out.append({"title": title, "desc": desc})
    return out


def _value_size(value: Any, base: float = 42) -> float:
    """KPI / 大数字按字符数收字号，避免中文长值撑破卡片。"""
    n = len(str(value or ""))
    if n > 10:
        return base * 0.55
    if n > 7:
        return base * 0.70
    if n > 5:
        return base * 0.85
    return base


def _percent(value: Any, default: float = 0.62) -> float:
    """把 108% / 0.92 / 92 统一成 0~1，用于进度条。"""
    text = str(value or "").strip()
    match = re.search(r"(-?\d+(?:\.\d+)?)\s*%", text)
    if match:
        number = float(match.group(1)) / 100.0
    else:
        try:
            number = float(text)
        except (TypeError, ValueError):
            return default
        if number > 1:
            number /= 100.0
    return max(0.0, min(1.0, number))


def _rule(slide, left: float, top: float, width: float, theme: dict,
          sw: float, sh: float, *, color=None, height: float = 0.012,
          alpha: float | None = None) -> None:
    _add_shape(slide, {"type": "shape", "shape": "rect", "left": left,
                       "top": top, "width": width, "height": height,
                       "fill": color if color is not None else theme.get("line"),
                       "fill_alpha": alpha, "line": None}, theme, sw, sh)


def _agenda(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """目录页做成“左标题 + 右编号列表”的编辑式版式。

    参考稿里的目录页都靠大编号、细线和留白建立层级，而不是一排圆点。
    这里用 LAser 自己的渐变、字号和间距重新实现。
    """
    dark = bool(theme.get("catalog_dark", True)) and \
        str(spec.get("style") or "").lower() != "light"
    bg = spec.get("background") or (
        {"gradient": [theme.get("cover_bg"), theme.get("cover_bg2")], "angle": 30}
        if dark else theme.get("bg"))
    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, bg, theme, sw, sh)
    ink = theme.get("section_ink", "#FFFFFF") if dark else theme.get("ink")
    muted = theme.get("section_muted", "#B9C7D8") if dark else theme.get("muted")
    accent = theme.get("accent2") if dark else theme.get("accent")
    if dark:
        _add_shape(slide, {"type": "shape", "shape": "ellipse",
                           "left": -1.4, "top": 4.7, "width": 4.2, "height": 4.2,
                           "fill": theme.get("accent2"), "fill_alpha": 0.07,
                           "line": None}, theme, sw, sh)
    title = str(spec.get("title") or "目录").strip()
    title_size = 36 if len(title) <= 7 else 30
    _text(slide, "CONTENTS", 0.8, 0.92, 3.0, 0.26, theme, size=9,
          color=theme.get("accent_text") or accent, bold=True)
    _text(slide, title, 0.8, 1.18, 3.55, 1.35, theme,
          size=_title_size(title, title_size), color=ink, bold=True,
          line_spacing=1.05, font=theme.get("display_font"))
    subtitle = str(spec.get("subtitle") or "").strip()
    if subtitle:
        _text(slide, subtitle, 0.8, 2.55, 3.25, 0.9, theme,
              size=12, color=muted, line_spacing=1.4)
    _add_shape(slide, {"type": "shape", "shape": "rect", "left": 4.35,
                       "top": 1.15, "width": 0.012, "height": 5.35,
                       "fill": theme.get("section_ink", "#FFFFFF") if dark
                       else theme.get("line"),
                       "fill_alpha": 0.18 if dark else None,
                       "line": None}, theme, sw, sh)
    items = _norm_items(spec.get("items") or spec.get("bullets"))[:6]
    if items:
        x = 4.72
        right = sw - 0.8
        width = right - x
        row_h = (sh - 2.1) / max(len(items), 1)
        y = 1.12
        title_size = 22 if len(items) <= 3 else 17
        number_size = 32 if len(items) <= 3 else 27
        for n, item in enumerate(items):
            content_y = y + max(0.0, (row_h - (0.95 if title_size >= 22 else 0.8)) / 2)
            _text(slide, f"{n + 1:02d}", x, content_y + 0.02, 0.85, 0.48, theme,
                  size=number_size, color=theme.get("accent_text") or accent, bold=True)
            _text(slide, item["title"], x + 0.92, content_y, width - 1.3, 0.46,
                  theme, size=title_size, color=ink, bold=True)
            if item.get("desc"):
                _text(slide, item["desc"], x + 0.92,
                      content_y + (0.5 if title_size >= 22 else 0.39),
                      width - 1.3, 0.3, theme, size=11, color=muted)
            page_range = item.get("pages") or item.get("range") or item.get("page")
            if page_range not in (None, ""):
                _text(slide, str(page_range), right - 0.95, content_y + 0.03,
                      0.95, 0.24, theme, size=9, color=muted, align="right")
            _rule(slide, x, y + row_h - 0.12, width, theme, sw, sh,
                  color=theme.get("section_ink", "#FFFFFF") if dark
                  else theme.get("line"),
                  alpha=0.16 if dark else None)
            y += row_h
        _text(slide, f"{len(items):02d} SECTIONS", 0.8, sh - 1.05,
              3.0, 0.24, theme, size=9, color=muted)
    _add_footer(slide, theme, sw, sh, index, total, "CONTENTS")


def _code(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """代码/终端页：深色面板 + 等宽字体，代码不再混进正文要点。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    _slide_header(slide, spec, theme, sw, sh)
    code = str(spec.get("code") or "").strip()
    lines = code.splitlines()[:18] or [""]
    panel = {"type": "shape", "shape": "rect", "left": 0.8, "top": 1.62,
             "width": sw - 1.6, "height": sh - 2.55,
             "fill": theme.get("cover_bg") or "#111827", "line": None,
             "shadow": True}
    _add_shape(slide, panel, theme, sw, sh)
    for i, color in enumerate(("#FF6B6B", "#FFD166", "#4ADE80")):
        _add_shape(slide, {"type": "shape", "shape": "ellipse",
                           "left": 1.05 + i * 0.22, "top": 1.82,
                           "width": 0.13, "height": 0.13,
                           "fill": color, "line": None}, theme, sw, sh)
    label = str(spec.get("language") or "code")
    _text(slide, label, sw - 2.1, 1.78, 1.2, 0.26, theme, size=9,
          color="#9CA3AF", align="right", font=theme.get("mono_font"))
    longest = max((len(x) for x in lines), default=0)
    size = 15 if longest <= 48 else 12 if longest <= 64 else 9.5
    if len(lines) > 12:
        size = min(size, 11)
    _text(slide, lines, 1.05, 2.2, sw - 2.1, sh - 3.2, theme,
          size=size, color=theme.get("cover_ink") or "#F8FAFC",
          font=theme.get("mono_font") or "Consolas",
          line_spacing=1.05, space_after=2)


def _cards(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    items = _norm_items(spec.get("items") or spec.get("bullets"))[:4]
    if items:
        n = len(items)
        # 3 条时用三列，避免出现“最后一张只占半行”的孤儿卡。
        cols = 3 if n == 3 else (2 if n > 1 else 1)
        rows = (n + cols - 1) // cols
        gap = 0.28
        card_w = (sw - 1.6 - gap * (cols - 1)) / cols
        top, bottom = 1.65, sh - 0.95
        card_h = (bottom - top - gap * (rows - 1)) / max(rows, 1)
        y0 = top
        if n == 3:
            card_h = min(2.95, card_h)
            y0 = top + (bottom - top - card_h) / 2
        for i, item in enumerate(items):
            col, row = i % cols, i // cols
            x = 0.8 + col * (card_w + gap)
            y = y0 + row * (card_h + gap)
            highlight = bool(item.get("highlight") or item.get("accent"))
            card_style = str(theme.get("cards_style") or "ring").lower()
            fill = theme.get("accent") if highlight else (
                theme.get("surface_alt", theme.get("surface", "#FFFFFF"))
                if card_style == "flat" else theme.get("surface", "#FFFFFF"))
            ink = theme.get("accent_on", "#FFFFFF") if highlight else theme.get("ink")
            muted = (theme.get("accent_body") or theme.get("accent_on") or theme.get("muted")
                     if highlight else theme.get("muted"))
            shape = "round" if theme.get("card_shape") == "round" else "rect"
            show_line = not highlight and card_style != "flat"
            _add_shape(slide, {"type": "shape", "shape": shape, "left": x,
                               "top": y, "width": card_w, "height": card_h,
                               "fill": fill,
                               "line": theme.get("line") if show_line else None,
                               "shadow": theme.get("card_shadow", False)},
                       theme, sw, sh)
            if highlight or card_style in ("ring", "accent"):
                _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                                   "top": y, "width": card_w, "height": 0.07,
                                   "fill": theme.get("accent2") if highlight
                                   else theme.get("accent"), "line": None},
                           theme, sw, sh)
            _text(slide, f"{i + 1:02d}", x + 0.24, y + 0.2, 0.6, 0.28, theme,
                  size=10, color=theme.get("accent_on", "#FFFFFF") if highlight
                  else theme.get("accent"), bold=True)
            value = item.get("value")
            has_value = value not in (None, "")
            if has_value:
                _text(slide, str(value), x + 0.24, y + 0.55, card_w - 0.48, 0.7,
                      theme, size=_value_size(value, 34), bold=True,
                      color=theme.get("accent_on", "#FFFFFF") if highlight
                      else theme.get("accent"),
                      font=theme.get("display_font"))
            title_y = y + (1.2 if has_value else 0.62)
            _text(slide, item["title"], x + 0.24, title_y, card_w - 0.48, 0.55,
                  theme, size=16, bold=True, color=ink, line_spacing=1.2)
            if item.get("desc"):
                _text(slide, item["desc"], x + 0.24, title_y + 0.55,
                      card_w - 0.48, max(0.4, card_h - (title_y - y) - 0.75),
                      theme, size=11, color=muted, line_spacing=1.4)
            _text(slide, f"{i + 1:02d}", x + card_w - 1.1,
                  y + card_h - 0.62, 0.92, 0.5, theme, size=26,
                  color=muted if highlight
                  else theme.get("line"), bold=True, align="right")
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _matrix(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """2×2 能力矩阵：四条内容不再排成一张张同样的卡。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    items = _norm_items(spec.get("items") or spec.get("matrix"))[:4]
    if items:
        n = len(items)
        gap = 0.28
        top, bottom = 1.65, sh - 0.98
        available = bottom - top
        if n == 3:
            card_w = (sw - 1.6 - gap) / 2
            card_h = (available - gap) / 2
            positions = [(0.8, top), (0.8 + card_w + gap, top),
                         (0.8, top + card_h + gap)]
            widths = [card_w, card_w, sw - 1.6]
        elif n == 4:
            card_w = (sw - 1.6 - gap) / 2
            card_h = (available - gap) / 2
            positions = [(0.8, top), (0.8 + card_w + gap, top),
                         (0.8, top + card_h + gap),
                         (0.8 + card_w + gap, top + card_h + gap)]
            widths = [card_w] * 4
        elif n == 2:
            card_w = (sw - 1.6 - gap) / 2
            card_h = available
            positions = [(0.8, top), (0.8 + card_w + gap, top)]
            widths = [card_w, card_w]
        else:
            card_w = sw - 1.6
            card_h = available
            positions = [(0.8, top)]
            widths = [card_w]
        for i, item in enumerate(items):
            x, y = positions[i]
            w = widths[i]
            highlight = bool(item.get("highlight") or item.get("accent"))
            fill = theme.get("accent") if highlight else theme.get("surface", "#FFFFFF")
            ink = theme.get("accent_on", "#FFFFFF") if highlight else theme.get("ink")
            muted = (theme.get("accent_body") or theme.get("accent_on") or theme.get("muted")
                     if highlight else theme.get("muted"))
            shape = "round" if theme.get("card_shape") == "round" else "rect"
            _add_shape(slide, {"type": "shape", "shape": shape, "left": x,
                               "top": y, "width": w, "height": card_h,
                               "fill": fill,
                               "line": None if highlight else theme.get("line"),
                               "shadow": theme.get("card_shadow", False)},
                       theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": y, "width": w, "height": 0.06,
                               "fill": theme.get("accent2") if highlight
                               else theme.get("accent"), "line": None}, theme, sw, sh)
            if w > 8:
                _text(slide, f"{i + 1:02d}", x + 0.3, y + 0.28, 0.9, 0.7,
                      theme, size=30,
                      color=theme.get("accent_on", "#FFFFFF") if highlight
                      else theme.get("accent"), bold=True)
                _text(slide, item["title"], x + 1.25, y + 0.3, w - 1.5, 0.4,
                      theme, size=18, color=ink, bold=True)
                if item.get("desc"):
                    _text(slide, item["desc"], x + 1.25, y + 0.8, w - 1.5,
                          card_h - 0.95, theme, size=11, color=muted,
                          line_spacing=1.35)
            else:
                _text(slide, f"{i + 1:02d}", x + 0.24, y + 0.2, 0.6, 0.6,
                      theme, size=22,
                      color=theme.get("accent_on", "#FFFFFF") if highlight
                      else theme.get("accent"), bold=True)
                _text(slide, item["title"], x + 0.24, y + 0.78, w - 0.48, 0.45,
                      theme, size=16, color=ink, bold=True, line_spacing=1.2)
                if item.get("desc"):
                    _text(slide, item["desc"], x + 0.24, y + 1.28, w - 0.48,
                          card_h - 1.45, theme, size=11, color=muted,
                          line_spacing=1.35)
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _process(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """横向流程：一条线把 3~5 个步骤串起来，每步一张窄卡。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    items = _norm_items(spec.get("items") or spec.get("steps"))[:5]
    if items:
        n = len(items)
        insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
        line_y = 2.18
        _rule(slide, 0.8, line_y, sw - 1.6, theme, sw, sh,
              color=theme.get("line"), height=0.018)
        step = (sw - 1.6) / n
        top = 2.45
        bottom = sh - (1.36 if insight else 0.98)
        card_h = min(2.85, bottom - top)
        card_w = step - 0.2
        for i, item in enumerate(items):
            cx = 0.8 + step * (i + 0.5)
            x = cx - card_w / 2
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": top, "width": card_w, "height": card_h,
                               "fill": theme.get("surface", "#FFFFFF"),
                               "line": theme.get("line")}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": top, "width": card_w, "height": 0.06,
                               "fill": theme.get("accent2"), "line": None},
                       theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "ellipse",
                               "left": cx - 0.26, "top": line_y - 0.26,
                               "width": 0.52, "height": 0.52,
                               "fill": theme.get("accent"), "line": None},
                       theme, sw, sh)
            _text(slide, str(i + 1), cx - 0.26, line_y - 0.13, 0.52, 0.24,
                  theme, size=10, color=theme.get("accent_on", "#FFFFFF"),
                  bold=True, align="center")
            _text(slide, f"{i + 1:02d}", x + card_w - 1.05,
                  top + card_h - 0.62, 0.9, 0.48, theme, size=24,
                  color=theme.get("line"), bold=True, align="right")
            _text(slide, item["title"], x + 0.16, top + 0.68, card_w - 0.32,
                  0.42, theme, size=13.5, bold=True, line_spacing=1.2)
            if item.get("desc"):
                _text(slide, item["desc"], x + 0.16, top + 1.16,
                      card_w - 0.32, card_h - 1.28, theme, size=9.8,
                      color=theme.get("muted"), line_spacing=1.4)
        if insight:
            y = sh - 1.38
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": sw - 1.6, "height": 0.66,
                               "fill": theme.get("accent"), "fill_alpha": 0.07,
                               "line": None}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": 0.06, "height": 0.66,
                               "fill": theme.get("accent2"), "line": None},
                       theme, sw, sh)
            _text(slide, "结论 / 所以呢", 1.02, y + 0.08, 1.6, 0.22, theme,
                  size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
            _text(slide, insight, 1.02, y + 0.28, sw - 2.1, 0.3, theme,
                  size=12.5, color=theme.get("ink"))
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _architecture(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """分层架构：左侧层名，右侧横向结构条。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    raw = spec.get("layers") or spec.get("items") or []
    layers = []
    for item in raw[:5]:
        if isinstance(item, dict):
            layers.append(dict(item))
        else:
            layers.append({"title": str(item or "")})
    if layers:
        n = len(layers)
        insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
        top = 1.65
        bottom = sh - (1.36 if insight else 0.98)
        gap = 0.12
        height = (bottom - top - gap * (n - 1)) / n
        label_w = 1.65
        bar_x = 2.55
        bar_w = sw - 3.35
        for i, layer in enumerate(layers):
            y = top + i * (height + gap)
            _text(slide, str(layer.get("label") or layer.get("title") or ""),
                  0.8, y + max(0.0, height / 2 - 0.16), label_w, 0.34,
                  theme, size=10.5, color=theme.get("accent_text") or theme.get("accent"), bold=True,
                  align="right")
            first = i == 0
            fill = theme.get("accent") if first else (
                theme.get("surface", "#FFFFFF") if i % 2 else theme.get("surface_alt", theme.get("card")))
            ink = theme.get("accent_on", "#FFFFFF") if first else theme.get("ink")
            muted = (theme.get("accent_body") or theme.get("accent_on") or theme.get("muted")
                     if first else theme.get("muted"))
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": bar_x,
                               "top": y, "width": bar_w, "height": height,
                               "fill": fill,
                               "line": None if first else theme.get("line")},
                       theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": bar_x,
                               "top": y, "width": 0.06, "height": height,
                               "fill": theme.get("accent2") if first
                               else theme.get("accent"), "line": None},
                       theme, sw, sh)
            _text(slide, str(layer.get("title") or ""), bar_x + 0.22, y + 0.13,
                  bar_w - 0.44, 0.3, theme, size=13.5, color=ink, bold=True)
            desc = str(layer.get("desc") or "").strip()
            if not desc and isinstance(layer.get("items"), list):
                desc = " · ".join(str(x.get("title") if isinstance(x, dict) else x)
                                 for x in layer["items"] if x)
            if desc:
                _text(slide, desc, bar_x + 0.22, y + 0.46,
                      bar_w - 0.44, height - 0.52, theme, size=9.8,
                      color=muted, line_spacing=1.35)
        if insight:
            y = sh - 1.38
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": sw - 1.6, "height": 0.66,
                               "fill": theme.get("accent"), "fill_alpha": 0.07,
                               "line": None}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": 0.06, "height": 0.66,
                               "fill": theme.get("accent2"), "line": None},
                       theme, sw, sh)
            _text(slide, "结论 / 所以呢", 1.02, y + 0.08, 1.6, 0.22, theme,
                  size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
            _text(slide, insight, 1.02, y + 0.28, sw - 2.1, 0.3, theme,
                  size=12.5, color=theme.get("ink"))
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _case(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """案例页：现状 → 结果的前后对比数字。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    context = str(spec.get("context") or spec.get("subtitle") or "").strip()
    if context:
        _text(slide, context, 0.8, 1.5, sw - 1.6, 0.42, theme,
              size=11.5, color=theme.get("muted"), line_spacing=1.3)
    raw = spec.get("metrics") or spec.get("items") or []
    rows = []
    for item in raw[:3]:
        if isinstance(item, dict):
            rows.append({
                "label": str(item.get("label") or item.get("name")
                             or item.get("title") or ""),
                "before": item.get("before") if item.get("before") is not None
                else item.get("from"),
                "after": item.get("after") if item.get("after") is not None
                else item.get("to"),
            })
    insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
    if rows:
        top = 2.12
        bottom = sh - (1.45 if insight else 1.05)
        row_h = min(1.35, (bottom - top) / max(len(rows), 1))
        _text(slide, str(spec.get("label_before") or "现状"), 3.25, top - 0.35,
              2.5, 0.25, theme, size=9, color=theme.get("muted"), bold=True)
        _text(slide, str(spec.get("label_after") or "结果"), 6.65, top - 0.35,
              3.0, 0.25, theme, size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
        for i, row in enumerate(rows):
            y = top + i * row_h
            if i:
                _rule(slide, 0.8, y - 0.08, sw - 1.6, theme, sw, sh,
                      color=theme.get("line"), height=0.008)
            _text(slide, row["label"], 0.8, y + 0.28, 2.2, 0.4, theme,
                  size=12, color=theme.get("ink"), bold=True)
            _text(slide, str(row["before"] or "—"), 3.2, y + 0.08, 2.5, 0.8,
                  theme, size=_value_size(row["before"], 34),
                  color=theme.get("muted"), bold=True,
                  font=theme.get("display_font"))
            _text(slide, "→", 5.75, y + 0.2, 0.65, 0.45, theme,
                  size=22, color=theme.get("accent2"), bold=True, align="center")
            _text(slide, str(row["after"] or "—"), 6.55, y + 0.02, 3.2, 0.85,
                  theme, size=_value_size(row["after"], 40),
                  color=theme.get("accent_text") or theme.get("accent"), bold=True,
                  font=theme.get("display_font"))
        if insight:
            y = sh - 1.38
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": sw - 1.6, "height": 0.66,
                               "fill": theme.get("accent"), "fill_alpha": 0.07,
                               "line": None}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                               "top": y, "width": 0.06, "height": 0.66,
                               "fill": theme.get("accent2"), "line": None},
                       theme, sw, sh)
            _text(slide, "结论 / 所以呢", 1.02, y + 0.08, 1.6, 0.22, theme,
                  size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
            _text(slide, insight, 1.02, y + 0.28, sw - 2.1, 0.3, theme,
                  size=12.5, color=theme.get("ink"))
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _kpi(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """KPI 页做成横向数字带 + 可选进度条，不再是一排等宽圆角卡。"""
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    items = _norm_items(spec.get("kpis") or spec.get("metrics")
                        or spec.get("items"))[:4]
    top, band_h = 1.62, 1.9
    if items:
        n = len(items)
        band_w = sw - 1.6
        col_w = band_w / n
        for i, item in enumerate(items):
            x = 0.8 + i * col_w
            if i:
                _add_shape(slide, {"type": "shape", "shape": "rect",
                                   "left": x, "top": top + 0.12,
                                   "width": 0.012, "height": band_h - 0.24,
                                   "fill": theme.get("line"), "line": None},
                           theme, sw, sh)
            label = item.get("label") or item.get("title") or "指标"
            _text(slide, label, x + 0.18, top + 0.1, col_w - 0.34, 0.25,
                  theme, size=9, color=theme.get("muted"), bold=True)
            value = item.get("value")
            if value in (None, ""):
                value = item.get("title") or "—"
            _text(slide, str(value), x + 0.18, top + 0.42, col_w - 0.34, 0.8,
                  theme, size=_value_size(value, 40), bold=True,
                  color=theme.get("accent_text") or theme.get("accent"), font=theme.get("display_font"))
            delta = str(item.get("delta") or "").strip()
            if delta:
                color = (theme.get("danger") if delta.startswith(("-", "↓"))
                         else theme.get("success"))
                _text(slide, delta, x + 0.18, top + 1.25, col_w - 0.34, 0.26,
                      theme, size=11, color=color, bold=True)
            note = item.get("desc") or item.get("note") or ""
            if note:
                _text(slide, note, x + 0.18, top + 1.52, col_w - 0.34, 0.3,
                      theme, size=9, color=theme.get("muted"))
    bars = spec.get("bars") or spec.get("details") or []
    if isinstance(bars, list) and bars:
        y = 3.82
        for bar in bars[:4]:
            if not isinstance(bar, dict):
                bar = {"label": str(bar)}
            label = str(bar.get("label") or bar.get("title") or "").strip()
            value = bar.get("value") or bar.get("percent") or bar.get("ratio") or ""
            _text(slide, label, 0.8, y, 2.5, 0.26, theme, size=10.5,
                  color=theme.get("ink"), bold=True)
            _text(slide, str(value), sw - 2.0, y, 1.2, 0.26, theme, size=10.5,
                  color=theme.get("muted"), align="right")
            _rule(slide, 3.45, y + 0.32, sw - 5.45, theme, sw, sh,
                  color=theme.get("line"), height=0.09)
            if any(ch.isdigit() for ch in str(value)):
                ratio = _percent(value)
                _rule(slide, 3.45, y + 0.32, (sw - 5.45) * ratio, theme, sw, sh,
                      color=theme.get("accent2"), height=0.09)
            y += 0.52
    insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
    if insight:
        y = sh - 1.38
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8, "top": y,
                           "width": sw - 1.6, "height": 0.66,
                           "fill": theme.get("accent"), "fill_alpha": 0.07,
                           "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8, "top": y,
                           "width": 0.06, "height": 0.66,
                           "fill": theme.get("accent2"), "line": None}, theme, sw, sh)
        _text(slide, "结论 / 所以呢", 1.02, y + 0.08, 1.6, 0.22, theme,
              size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
        _text(slide, insight, 1.02, y + 0.28, sw - 2.1, 0.3, theme,
              size=12.5, color=theme.get("ink"))
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _chart_slide(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    chart = spec.get("chart")
    kpis = _norm_items(spec.get("kpis") or spec.get("metrics"))[:4]
    top = 1.6
    if kpis:
        col_w = (sw - 1.6) / len(kpis)
        for i, item in enumerate(kpis):
            x = 0.8 + i * col_w
            if i:
                _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                                   "top": 1.5, "width": 0.01, "height": 0.72,
                                   "fill": theme.get("line"), "line": None},
                           theme, sw, sh)
            label = item.get("label") or item.get("title") or "指标"
            value = item.get("value") or "—"
            _text(slide, label, x + 0.12, 1.48, col_w - 0.24, 0.22,
                  theme, size=8.5, color=theme.get("muted"), bold=True)
            _text(slide, str(value), x + 0.12, 1.68, col_w - 0.24, 0.42,
                  theme, size=_value_size(value, 22), color=theme.get("accent_text") or theme.get("accent"),
                  bold=True)
        top = 2.45
    insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
    has_insight = bool(insight)
    left = 0.8
    width = (sw - 4.95) if has_insight else (sw - 1.6)
    height = sh - top - 0.92
    if isinstance(chart, dict) and chart.get("categories") and chart.get("series"):
        el = dict(chart)
        el.setdefault("left", left)
        el.setdefault("top", top)
        el.setdefault("width", width)
        el.setdefault("height", height)
        _add_chart(slide, el, theme, sw, sh)
    # 空图表在 audit_deck 已拒绝；这里不再往成品写开发占位句。
    if has_insight:
        x = sw - 4.0
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": x, "top": top,
                           "width": 3.2, "height": height,
                           "fill": theme.get("accent"), "fill_alpha": 0.06,
                           "line": None}, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": x, "top": top,
                           "width": 0.06, "height": height,
                           "fill": theme.get("accent2"), "line": None}, theme, sw, sh)
        _text(slide, "结论 / 所以呢", x + 0.22, top + 0.2, 2.7, 0.26, theme,
              size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
        _text(slide, insight, x + 0.22, top + 0.58, 2.7, height - 0.85, theme,
              size=13, line_spacing=1.45)
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _comparison(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    cols = spec.get("columns")
    if not isinstance(cols, list) or len(cols) < 2:
        metrics = spec.get("metrics")
        if isinstance(metrics, list) and metrics and (spec.get("left") or spec.get("right")):
            left_items, right_items = [], []
            for m in metrics:
                if not isinstance(m, dict):
                    continue
                name = str(m.get("name") or m.get("label") or m.get("title") or "").strip()
                lv = m.get("left")
                rv = m.get("right")
                if name and lv not in (None, ""):
                    left_items.append(f"{name}：{lv}")
                if name and rv not in (None, ""):
                    right_items.append(f"{name}：{rv}")
            cols = [
                {"title": str(spec.get("left") or "方案 A"), "items": left_items},
                {"title": str(spec.get("right") or "方案 B"), "items": right_items},
            ]
        else:
            cols = [spec.get("left"), spec.get("right")]
    cards = []
    for col in cols[:2]:
        if isinstance(col, dict):
            cards.append({"title": str(col.get("title") or ""),
                          "items": _norm_items(col.get("items") or col.get("bullets"))})
        else:
            cards.append({"title": str(col or ""), "items": _norm_items(col)})
    if all(cards):
        gap = 0.5
        col_w = (sw - 1.6 - gap) / 2
        header_y, header_h = 1.62, 0.6
        insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
        body_top = 2.32
        body_bottom = sh - (1.52 if insight else 0.98)
        body_h = body_bottom - body_top
        for n, card in enumerate(cards):
            x = 0.8 + n * (col_w + gap)
            head_fill = theme.get("surface_alt", theme.get("card")) if n == 0 \
                else theme.get("accent")
            head_ink = theme.get("ink") if n == 0 else theme.get("accent_on", "#FFFFFF")
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": header_y, "width": col_w, "height": header_h,
                               "fill": head_fill, "line": None}, theme, sw, sh)
            _text(slide, card["title"] or ("A" if n == 0 else "B"),
                  x + 0.22, header_y + 0.12, col_w - 0.44, 0.34,
                  theme, size=14, color=head_ink, bold=True)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": body_top, "width": col_w, "height": body_h,
                               "fill": theme.get("surface", "#FFFFFF"),
                               "line": theme.get("line")}, theme, sw, sh)
            rows = card["items"][:6]
            if rows:
                row_h = min(0.72, body_h / max(len(rows), 1))
                start_y = body_top + max(0.18, (body_h - row_h * len(rows)) / 2)
                for j, item in enumerate(rows):
                    y = start_y + j * row_h
                    _text(slide, item["title"], x + 0.22, y, col_w - 0.44, 0.28,
                          theme, size=12, color=theme.get("ink"), bold=True)
                    if item.get("desc"):
                        _text(slide, item["desc"], x + 0.22, y + 0.27,
                              col_w - 0.44, 0.28, theme, size=10,
                              color=theme.get("muted"))
                    if j < len(rows) - 1:
                        _rule(slide, x + 0.22, y + row_h - 0.08,
                              col_w - 0.44, theme, sw, sh,
                              color=theme.get("line"), height=0.008)
            else:
                _text(slide, "—", x + 0.22, body_top + 0.2, col_w - 0.44, 0.3,
                      theme, size=13, color=theme.get("muted"))
        cx, cy = sw / 2, header_y + header_h + 0.38
        _add_shape(slide, {"type": "shape", "shape": "ellipse", "left": cx - 0.28,
                           "top": cy, "width": 0.56, "height": 0.56,
                           "fill": theme.get("accent2"), "line": None}, theme, sw, sh)
        _text(slide, "→", cx - 0.28, cy + 0.1, 0.56, 0.3, theme,
              size=15, color=theme.get("accent_on", "#FFFFFF"),
              bold=True, align="center")
        if insight:
            y = sh - 1.38
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8, "top": y,
                               "width": sw - 1.6, "height": 0.66,
                               "fill": theme.get("accent"), "fill_alpha": 0.07,
                               "line": None}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8, "top": y,
                               "width": 0.06, "height": 0.66,
                               "fill": theme.get("accent2"), "line": None}, theme, sw, sh)
            _text(slide, "结论 / 所以呢", 1.02, y + 0.08, 1.6, 0.22, theme,
                  size=9, color=theme.get("accent_text") or theme.get("accent"), bold=True)
            _text(slide, insight, 1.02, y + 0.28, sw - 2.1, 0.3, theme,
                  size=12.5, color=theme.get("ink"))
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _timeline(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    slide, sw, sh = _new_slide(prs, spec, theme)
    title = _slide_header(slide, spec, theme, sw, sh)
    items = _norm_items(spec.get("items") or spec.get("milestones"))[:5]
    for item in items:
        if item.get("time") or item.get("date") or item.get("label"):
            continue
        # 字符串写法“1955年建校”自动拆成日期 + 标题，避免时间轴只剩 01/02/03。
        match = re.match(
            r"^\s*((?:19|20)\d{2}\s*年?|\d{1,2}\s*月)\s*[·\-—:：]?\s*(.+)$",
            item["title"])
        if match:
            item["time"] = match.group(1).strip()
            item["title"] = match.group(2).strip()
    if items:
        n = len(items)
        insight = str(spec.get("insight") or spec.get("takeaway") or "").strip()
        if insight:
            _text(slide, insight, 0.8, 1.52, sw - 1.6, 0.45, theme,
                  size=12, color=theme.get("muted"), line_spacing=1.3)
        line_y = 3.02
        gap = 0.24
        # 按卡片宽度均分整行，不能按节点间距算宽度再夹到左右边界：
        # 5 段时首尾卡片会被夹回来，和相邻卡片叠在一起。
        card_w = min(3.2, (sw - 1.6 - gap * (n - 1)) / max(n, 1))
        group_w = n * card_w + (n - 1) * gap
        start_x = (sw - group_w) / 2
        if n > 1:
            _rule(slide, start_x + card_w / 2, line_y, group_w - card_w,
                  theme, sw, sh, color=theme.get("line"), height=0.022)
        for i, item in enumerate(items):
            x = start_x + i * (card_w + gap)
            cx = x + card_w / 2
            date = str(item.get("time") or item.get("date") or item.get("label")
                       or f"阶段 {i + 1}")
            _text(slide, date, x, 2.35, card_w, 0.3, theme,
                  size=11.5, color=theme.get("accent_text") or theme.get("accent"), bold=True, align="center")
            _add_shape(slide, {"type": "shape", "shape": "ellipse",
                               "left": cx - 0.2, "top": line_y - 0.19,
                               "width": 0.4, "height": 0.4,
                               "fill": theme.get("accent"), "line": None}, theme, sw, sh)
            _text(slide, str(i + 1), cx - 0.2, line_y - 0.1, 0.4, 0.22, theme,
                  size=9, color=theme.get("accent_on", "#FFFFFF"),
                  bold=True, align="center")
            top = 3.32
            card_h = min(2.55, sh - top - 0.98)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": top, "width": card_w, "height": card_h,
                               "fill": theme.get("surface", "#FFFFFF"),
                               "line": theme.get("line")}, theme, sw, sh)
            _add_shape(slide, {"type": "shape", "shape": "rect", "left": x,
                               "top": top, "width": card_w, "height": 0.06,
                               "fill": theme.get("accent2"), "line": None}, theme, sw, sh)
            _text(slide, f"{i + 1:02d}", x + card_w - 1.05,
                  top + card_h - 0.62, 0.9, 0.48, theme, size=24,
                  color=theme.get("line"), bold=True, align="right")
            title_size = 13 if card_w >= 2.6 else 12
            _text(slide, item["title"], x + 0.18, top + 0.5, card_w - 0.36,
                  card_h - 0.6, theme, size=title_size, bold=True,
                  line_spacing=1.25)
            if item.get("desc"):
                _text(slide, item["desc"], x + 0.18, top + 1.02,
                      card_w - 0.36, card_h - 1.12, theme, size=9.5,
                      color=theme.get("muted"), line_spacing=1.4)
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _conclusion(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    """结论/收尾页：深色整页 + 一句主张 + 最多三条行动。"""
    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    dark = str(spec.get("style") or theme.get("ending_style") or "dark").lower() != "light"
    if dark:
        _add_background(slide, spec.get("background") or {
            "gradient": [theme.get("section_bg"), theme.get("section_bg2")],
            "angle": 30,
        }, theme, sw, sh)
        _add_shape(slide, {"type": "shape", "shape": "ellipse",
                           "left": sw - 4.2, "top": -1.6, "width": 5.4, "height": 5.4,
                           "fill": theme.get("accent2"), "fill_alpha": 0.08,
                           "line": None}, theme, sw, sh)
    else:
        _add_background(slide, spec.get("background") or theme.get("bg"),
                        theme, sw, sh)
    ink = theme.get("section_ink", "#FFFFFF") if dark else theme.get("ink")
    muted = theme.get("section_muted", "#C9D6E5") if dark else theme.get("muted")
    accent = theme.get("accent2") if dark else theme.get("accent")
    title = str(spec.get("title") or "").strip()
    label = str(spec.get("kicker") or "CONCLUSION").strip()
    if title and title not in ("结论", "结语", "总结", "Conclusion"):
        label = f"{label} / {title}"
    _text(slide, label, 0.8, 0.9, 8.0, 0.28, theme, size=9,
          color=theme.get("accent_text") or accent, bold=True)
    statement = str(spec.get("statement") or spec.get("insight")
                    or spec.get("text") or title or "").strip()
    actions = _norm_items(spec.get("actions") or spec.get("items")
                          or spec.get("bullets"))[:3]
    if statement:
        size = 34 if len(statement) <= 28 else (28 if len(statement) <= 46 else 23)
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.8,
                           "top": 1.55, "width": 0.08, "height": 1.25,
                           "fill": accent, "line": None}, theme, sw, sh)
        _text(slide, statement, 1.08, 1.48, sw - 2.0,
              1.75 if actions else 2.6, theme, size=size, color=ink,
              bold=True, line_spacing=1.22, font=theme.get("display_font"))
    subtitle = str(spec.get("subtitle") or "").strip()
    if subtitle:
        _text(slide, subtitle, 1.1, 3.5, sw - 2.2, 0.6, theme,
              size=13, color=muted, line_spacing=1.35)
    if actions:
        gap = 0.4
        col_w = (sw - 1.6 - gap * (len(actions) - 1)) / len(actions)
        top = sh - 2.55
        _rule(slide, 0.8, top, sw - 1.6, theme, sw, sh,
              color=theme.get("section_ink", "#FFFFFF") if dark
              else theme.get("line"),
              alpha=0.22 if dark else None)
        for n, item in enumerate(actions):
            x = 0.8 + n * (col_w + gap)
            _text(slide, f"{n + 1:02d}", x, top + 0.2, 0.6, 0.26, theme,
                  size=10, color=theme.get("accent_text") or accent, bold=True)
            _text(slide, item["title"], x, top + 0.52, col_w, 0.4, theme,
                  size=14, color=ink, bold=True)
            if item.get("desc"):
                _text(slide, item["desc"], x, top + 0.94, col_w, 0.75,
                      theme, size=10, color=muted, line_spacing=1.35)
    _slide_footer(slide, spec, theme, sw, sh, index, total, title)


def _build(prs, deck: dict, theme: dict, template: bool) -> int:
    slides = deck.get("slides") or []
    total = len(slides)
    section_no = 0
    for i, spec in enumerate(slides, 1):
        if not isinstance(spec, dict):
            spec = {"text": str(spec)}
        else:
            spec = dict(spec)
        spec.setdefault("_page_index", i)
        spec.setdefault("_page_total", total)
        layout = str(spec.get("layout") or spec.get("type")
                     or ("custom" if spec.get("elements") else "content")).lower()
        if template and layout not in (
                "kpi", "kpi_dashboard", "metrics", "numbers",
                "chart", "chart_insight", "trend", "data_chart",
                "comparison", "compare", "versus", "before_after",
                "timeline", "roadmap", "milestones",
                "matrix", "grid", "capability_matrix",
                "process", "steps", "workflow",
                "architecture", "layers", "stack",
                "cards", "card_grid", "bullets_cards",
                "case", "quote", "conclusion", "summary", "closing",
                "statement", "table", "code", "terminal", "snippet"):
            # 套模板时简单页走模板占位符；chart/kpi/cards 等复杂页模板
            # 占位符画不出来，直接走正常渲染，避免内容被静默丢掉。
            _template_slide(prs, spec, theme, i, total)
            continue
        if layout in ("cover", "title", "hero", "opening"):
            _cover(prs, spec, theme, i, total)
        elif layout in ("agenda", "catalog", "toc", "contents"):
            _agenda(prs, spec, theme, i, total)
        elif layout in ("section", "divider"):
            section_no += 1
            page = dict(spec)
            page.setdefault("number", f"{section_no:02d}")
            _section(prs, page, theme, i, total)
        elif layout in ("kpi", "kpi_dashboard", "metrics", "numbers"):
            _kpi(prs, spec, theme, i, total)
        elif layout in ("chart", "chart_insight", "trend", "data_chart"):
            _chart_slide(prs, spec, theme, i, total)
        elif layout in ("comparison", "compare", "versus", "before_after"):
            _comparison(prs, spec, theme, i, total)
        elif layout in ("timeline", "roadmap", "milestones"):
            _timeline(prs, spec, theme, i, total)
        elif layout in ("matrix", "grid", "capability_matrix"):
            _matrix(prs, spec, theme, i, total)
        elif layout in ("process", "steps", "workflow"):
            _process(prs, spec, theme, i, total)
        elif layout in ("architecture", "layers", "stack"):
            _architecture(prs, spec, theme, i, total)
        elif layout in ("code", "terminal", "snippet"):
            _code(prs, spec, theme, i, total)
        elif layout in ("case", "case_study"):
            _case(prs, spec, theme, i, total)
        elif layout in ("cards", "card_grid", "bullets_cards"):
            _cards(prs, spec, theme, i, total)
        elif layout in ("conclusion", "summary", "closing", "action",
                        "statement", "quote"):
            _conclusion(prs, spec, theme, i, total)
        elif layout in ("table", "data"):
            _table_slide(prs, spec, theme, i, total)
        elif layout in ("custom", "blank"):
            _custom(prs, spec, theme, i, total)
        else:
            _content(prs, spec, theme, i, total)
    return total


_BODY_LAYOUTS = {
    "content", "text", "bullets", "rich",
    "cards", "card_grid", "matrix", "process", "comparison", "timeline", "case",
}


def _slide_has_body(slide: dict) -> bool:
    """共用内容层的 body 判断，避免“渲染器认为有正文、QA 认为没有”。

    `app.ppt.schema.BODY_KEYS` 已包含 subtitle/items，这里不再维护第二份
    字段表；后续加正文槽位只改 schema。
    """
    return _schema_has_body(slide)


def _text_units(text: Any) -> float:
    """估算文字宽度（以字号 em 为单位）：中文/全角 ≈1，西文 ≈0.56。

    以前统一按 0.56 估，中文 PPT 的溢出会漏报一半：60 个汉字的文本框
    估算只有 33 个西文字符宽，明明已经压到边界还判“放得下”。
    """
    import unicodedata

    total = 0.0
    for ch in str(text or ""):
        wide = unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x2E80
        total += 1.0 if wide else 0.56
    return total


def _design_checks(prs, deck: dict, theme: dict) -> dict:
    """确定性的版式体检：越界、文字溢出、bullet 过多、版式单一。

    这是给模型/用户看的质量提示，不直接让任务失败：PPT 已经生成，
    能打开比因为一条估算告警重跑整轮更重要。
    """
    sw, sh = _layout_text_height(prs)
    checks: list[str] = []
    penalty = 0

    def warn(msg: str, cost: int = 6) -> None:
        nonlocal penalty
        checks.append(msg)
        penalty += cost

    bullets_total = 0
    visual_pages = 0
    deck_slides = [s for s in (deck.get("slides") or []) if isinstance(s, dict)]
    layouts = [str((s or {}).get("layout") or (s or {}).get("type")
                   or "content").lower() for s in deck_slides]
    visual_layouts = {"agenda", "catalog", "section", "divider", "kpi", "chart",
                      "chart_insight", "comparison", "timeline", "matrix",
                      "process", "architecture", "case", "cards", "table",
                      "conclusion", "statement", "custom", "blank"}
    for n, slide in enumerate(prs.slides, 1):
        layout = layouts[n - 1] if n - 1 < len(layouts) else "content"
        page_spec = deck_slides[n - 1] if n - 1 < len(deck_slides) else {}
        if layout in _BODY_LAYOUTS and not _slide_has_body(page_spec):
            warn(f"第 {n} 页只有标题，没有正文", 8)
        page_visual = layout in visual_layouts
        page_text = 0
        for shape in slide.shapes:
            try:
                left = float(shape.left) / EMU_PER_INCH
                top = float(shape.top) / EMU_PER_INCH
                width = float(shape.width) / EMU_PER_INCH
                height = float(shape.height) / EMU_PER_INCH
            except Exception:  # noqa: BLE001
                continue
            has_text = bool(getattr(shape, "has_text_frame", False))
            text = str(getattr(shape, "text", "") or "").strip() if has_text else ""
            # 封面/章节页的装饰形状允许故意出血；只对带文字的元素报越界。
            if text and (left < -0.05 or top < -0.05
                         or left + width > sw + 0.05 or top + height > sh + 0.05):
                warn(f"第 {n} 页有文字元素越出画布安全区")
            if getattr(shape, "has_chart", False) or getattr(shape, "has_table", False) \
                    or "PICTURE" in str(getattr(shape, "shape_type", "")):
                page_visual = True
            if getattr(shape, "has_table", False):
                try:
                    for cell in shape.table.iter_cells():
                        if len(str(cell.text or "").strip()) > 40:
                            warn(f"第 {n} 页表格有单元格超过 40 字，投影时会被截断或挤行", 3)
                            break
                except Exception:  # noqa: BLE001
                    pass
            if not has_text or not text:
                continue
            page_text += len(text)
            paras = [p for p in shape.text_frame.paragraphs if str(p.text or "").strip()]
            if len(paras) > 7:
                bullets_total += len(paras)
                warn(f"第 {n} 页有一段 {len(paras)} 行的长列表，建议拆页或改成卡片")
            long_lines = [p for p in paras if _text_units(p.text) > 60]
            if long_lines:
                warn(f"第 {n} 页有 {len(long_lines)} 条要点超过约 60 字，建议缩短或拆页", 3)
            if len(text) > 40 and width > 0.5 and height > 0.2:
                try:
                    size = max((float(r.font.size.pt) for p in paras for r in p.runs
                                if r.font.size is not None), default=16.0)
                except Exception:  # noqa: BLE001
                    size = 16.0
                size = max(float(size), 8.0)
                # 一行能放几个 em：宽度(in) × 72 / 字号(pt)。中文按 1em，
                # 西文按 0.56em，和 `_text_units` 同一套口径。
                units_per_line = max(4.0, width * 72 / size)
                lines = 0
                for p in paras:
                    units = _text_units(p.text)
                    lines += max(1, int(units // units_per_line)
                                 + (1 if units % units_per_line else 0))
                need = lines * size * 1.32 / 72
                if need > height * 1.15:
                    warn(f"第 {n} 页文字可能溢出文本框（估算 {need:.1f}in > {height:.1f}in）")
        if page_visual:
            visual_pages += 1
        elif page_text > 120:
            warn(f"第 {n} 页文字较多但没有图表/表格/图片，建议补视觉主体", 4)

    if len(layouts) >= 6:
        for i in range(2, len(layouts)):
            if layouts[i] == layouts[i - 1] == layouts[i - 2]:
                warn("连续 3 页使用同一版式，建议换一种页面结构", 5)
                break
        if len(set(layouts)) <= 2:
            warn("整份 PPT 的版式变化太少，建议增加 KPI / 图表 / 对比 / 时间线", 8)
        card_pages = sum(1 for layout in layouts
                         if layout in ("cards", "card_grid", "bullets_cards"))
        if len(layouts) >= 8 and card_pages >= 4:
            warn("卡片页偏多，建议用章节页、图表、矩阵或流程页替换一部分", 4)
        if len(layouts) >= 8 and not any(
                layout in ("section", "divider") for layout in layouts):
            warn("整份 PPT 缺少章节过渡页，长 deck 建议加 section 页", 3)

    score = max(0, min(100, 100 - penalty))
    return {"score": score, "checks": checks[:20],
            "visual_pages": visual_pages, "bullets": bullets_total}


def _normalize_pptx_markdown(text: str) -> str:
    """把 read_text 提取的幻灯片文字整理成可重排的 Markdown。

    输出统一用 `## 标题` + `- 正文`，不再把章节号/页码/页眉当标题。
    同一标题的多页（章节页 + 内容页）合并，避免生成重复页面。
    """
    raw = str(text or "")
    page_re = re.compile(r"^#+\s*第\s*(\d+)\s*页\s*$", re.M)
    if not page_re.search(raw):
        return "\n".join(
            line for line in raw.splitlines()
            if not is_section_header(line)
        ).strip()

    pages: list[list[str]] = []
    current: list[str] | None = None
    for line in raw.splitlines():
        if page_re.match(line.strip()):
            current = []
            pages.append(current)
            continue
        if current is not None:
            current.append(line)

    page_map: dict[str, list[str]] = {}
    order: list[str] = []
    for lines in pages:
        raw_values = [clean_line(x) for x in lines]
        # 目录页本身没有正文，重排时会自动生成 agenda，直接跳过。
        if any(v.lower() in ("contents", "content", "agenda")
               or v == "目录" for v in raw_values):
            continue
        cleaned: list[str] = []
        for value in raw_values:
            # 页内不按 `结果/正文/备注` 过滤：PPT 的页标题本来就可能叫“结果”。
            # 这些 Markdown 节标题只出现在 from_step 的拼装文本里，页标记之前
            # 的前导段已经被上面的 pages 解析忽略了。
            if not value or is_noise_line(value):
                continue
            if value not in cleaned:
                cleaned.append(value)
        if not cleaned:
            continue
        title = cleaned[0]
        body = [x for x in cleaned[1:] if x != title]
        if is_agenda_title(title):
            continue
        if is_end_title(title) and not body:
            continue
        if title not in page_map:
            page_map[title] = []
            order.append(title)
        for item in body:
            if item not in page_map[title]:
                page_map[title].append(item)

    out: list[str] = []
    for title in order:
        out.append(f"## {title}")
        out.extend(f"- {item}" for item in page_map[title])
    return "\n".join(out).strip()

