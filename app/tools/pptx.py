"""PPTX 生成（python-pptx）。

为什么重做：旧版只认“封面 + `##` 分节 + 项目符号 + 表格”，做出来的每页都
像默认模板。用户要的是“能设计”的 PPT：背景、字体、颜色、图片、图形、表格、
图表、备注、精确位置都要能控制。

现在提供两级用法：

1. **快速模式**（兼容旧参数）：给 `title` / `content` / `tables`，自动做一套
   深色封面 + 浅色正文的版式，`##` 分页、`- ` 项目符号、`# ` 章节页。
2. **设计模式**：给 `spec`（JSON 对象），直接描述每一页的元素。坐标单位默认
   英寸，也接受 `"12%"` 这种百分比；文字支持多段落、多 run、字号/颜色/加粗/
   项目符号/对齐/行距；还支持矩形、圆角、椭圆、线条、图片、表格、图表和
   演讲者备注。`template` 可以套用现成的 .pptx 母版/版式。

外部来源：python-pptx（MIT，https://python-pptx.readthedocs.io/）提供
OOXML 读写；本文件的版式、主题、元素渲染逻辑均为本项目自写，没有复制
任何第三方模板或示例代码。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pandas as pd
from pydantic import BaseModel, Field

from ..output_layout import OutputNameError, output_path, safe_stem
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from .export import _tables_for_doc
from .fs import _body_from_step

EMU_PER_INCH = 914400.0

# 默认主题：深海军蓝 + 亮蓝强调色。不是从某个模板抄的，是按“投影仪上
# 白字不刺眼、正文对比度足够、打印成灰度也能分层”调出来的。
DEFAULT_THEME: dict[str, Any] = {
    "font": "Microsoft YaHei",
    "latin_font": "Arial",
    "mono_font": "Consolas",
    "bg": "#FFFFFF",
    "cover_bg": "#0B1F33",
    "cover_bg2": "#123B5D",
    "section_bg": "#0F2A44",
    "section_bg2": "#1B4B6B",
    "ink": "#1F2937",
    "muted": "#5B6B7C",
    "subtle": "#8A97A6",
    "accent": "#0F6CBD",
    "accent2": "#33B5E5",
    "line": "#DDE3EA",
    "card": "#F4F7FA",
    "success": "#1E8E5A",
    "warn": "#B26A00",
    "danger": "#C0392B",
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


class PptxArgs(BaseModel):
    title: str = Field(default="", description="演示文稿标题；设计模式下可留空")
    subtitle: str = Field(default="", description="封面副标题，可留空")
    content: str = Field(
        default="",
        description=("快速模式正文：`# 章节` 做章节页、`## 小节` 分页、"
                     "`- 要点` 写项目符号、普通段落作为说明；也可以只给 from_step"),
    )
    from_step: str = Field(
        default="",
        description="把某一步的文字结果作为正文，例如 s3；可以和 content 一起用",
    )
    tables: list[str] = Field(
        default_factory=list,
        description="快速模式要插入 PPT 的表格步骤 id 或文件路径，最多 4 张",
    )
    filename: str = Field(default="", description="输出文件名，留空按标题生成")
    template: str = Field(
        default="",
        description=("可选：现有 .pptx/.potx 的路径（如 data/模板.pptx）。"
                     "套用它的母版、主题和版式；不给则用内置主题"),
    )
    theme: dict | None = Field(
        default=None,
        description=("可选主题覆盖，键同内置主题：font/latin_font/ink/muted/"
                     "accent/accent2/bg/cover_bg/cover_bg2/line/card 等"),
    )
    spec: dict | str | None = Field(
        default=None,
        description=("设计模式（可选）：JSON 对象。支持 size、theme、slides；"
                     "每个 slide 支持 layout/title/subtitle/bullets/table/notes/"
                     "background/elements。元素类型：text/shape/image/table/chart。"
                     "坐标单位英寸，可写 '12%'；字体大小单位 pt。"
                     "示例：{\"slides\":[{\"layout\":\"cover\",\"title\":\"季度汇报\","
                     "\"subtitle\":\"2026 Q4\"},{\"title\":\"结论\",\"bullets\":[\"增长 18%\","
                     "\"华东最快\"]}]}"),
    )


# ── 颜色/长度/文本小工具 ────────────────────────────────────────────────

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
    header_color = el.get("header_color") or "#FFFFFF"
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
            cell.text = str(cell_spec.get("text", "" if value is None else value))
            fill = cell_spec.get("fill") or (header_fill if is_head else
                                             (theme.get("card") if r % 2 == 1 else "#FFFFFF"))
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


def _add_chart(slide, el: dict, theme: dict, sw: float, sh: float) -> None:
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    from pptx.util import Inches, Pt

    kind = str(el.get("chart_type") or el.get("type") or "column").lower()
    chart_name = _XL_CHART.get(kind, "COLUMN_CLUSTERED")
    chart_type = getattr(XL_CHART_TYPE, chart_name)
    cats = el.get("categories") or []
    series = el.get("series") or []
    data = CategoryChartData()
    data.categories = [str(c) for c in cats]
    if isinstance(series, dict):
        series = [{"name": k, "values": v} for k, v in series.items()]
    for s in series:
        if isinstance(s, dict):
            data.add_series(str(s.get("name", "系列")),
                            [float(v) if v not in (None, "") else 0 for v in s.get("values", [])])
        else:
            data.add_series("系列", [float(v) for v in s])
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


def _layout_text_height(prs) -> tuple[float, float]:
    return (float(prs.slide_width) / EMU_PER_INCH, float(prs.slide_height) / EMU_PER_INCH)


def _title_size(text: str, default: float = 30) -> float:
    n = len(str(text or ""))
    if n > 34:
        return 22
    if n > 24:
        return 25
    if n > 16:
        return 27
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


def _cover(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches, Pt

    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    bg = spec.get("background") or {
        "gradient": [theme.get("cover_bg"), theme.get("cover_bg2")], "angle": 35,
    }
    _add_background(slide, bg, theme, sw, sh)
    # 右侧装饰圆
    for left, top, size, alpha in (
            (sw - 3.55, -1.5, 4.8, 0.13), (sw - 2.1, 3.6, 2.6, 0.10),
            (sw - 5.1, 4.4, 1.6, 0.08)):
        _add_shape(slide, {"type": "shape", "shape": "ellipse", "left": left,
                           "top": top, "width": size, "height": size,
                           "fill": theme.get("accent2"), "fill_alpha": alpha,
                           "line": None}, theme, sw, sh)
    _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.85, "top": 1.0,
                       "width": 0.55, "height": 0.06, "fill": theme.get("accent2"),
                       "line": None}, theme, sw, sh)
    brand = slide.shapes.add_textbox(Inches(0.85), Inches(0.62), Inches(5.0), Inches(0.35))
    p = brand.text_frame.paragraphs[0]
    p.text = "LASER  ·  PRESENTATION"
    for r in p.runs:
        r.font.size = Pt(9)
        r.font.name = theme.get("latin_font")
        r.font.color.rgb = _rgb(theme.get("accent2"), theme)
    title = str(spec.get("title") or "")
    tsize = _title_size(title, 40)
    tb = slide.shapes.add_textbox(Inches(0.82), Inches(1.55), Inches(sw - 1.8), Inches(2.5))
    tf = tb.text_frame
    tf.word_wrap = True
    _fill_text_frame(tf, [title], theme, {
        "size": tsize, "color": "#FFFFFF", "bold": True, "bullet": False,
        "line_spacing": 1.05,
    })
    sub = str(spec.get("subtitle") or "")
    if sub:
        st = slide.shapes.add_textbox(Inches(0.85), Inches(4.25), Inches(sw - 2.0), Inches(0.9))
        _fill_text_frame(st.text_frame, [sub], theme, {
            "size": 17, "color": theme.get("accent2"), "bullet": False,
        })
    if spec.get("date", True) is not False:
        import datetime as _dt
        dt = str(spec.get("date") or _dt.datetime.now().strftime("%Y-%m-%d"))
        db = slide.shapes.add_textbox(Inches(0.85), Inches(sh - 0.85), Inches(5.0), Inches(0.3))
        p = db.text_frame.paragraphs[0]
        p.text = dt
        for r in p.runs:
            r.font.size = Pt(11)
            r.font.name = theme.get("latin_font")
            r.font.color.rgb = _rgb(theme.get("subtle"), theme)
    # 封面不加页码；如果用户 hard-code 了 page_number 才加
    if spec.get("page_number"):
        _add_footer(slide, theme, sw, sh, index, total, str(spec.get("footer") or ""))


def _section(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    slide = prs.slides.add_slide(_blank(prs))
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, spec.get("background") or {
        "gradient": [theme.get("section_bg"), theme.get("section_bg2")], "angle": 30,
    }, theme, sw, sh)
    no = spec.get("number") or f"{index:02d}"
    nb = slide.shapes.add_textbox(Inches(0.85), Inches(1.25), Inches(2.2), Inches(1.2))
    tf = nb.text_frame
    tf.clear()
    p = tf.paragraphs[0]
    r = p.add_run()
    r.text = str(no)
    _apply_run(r, {"size": 58, "color": theme.get("accent2"), "bold": True,
                   "font": theme.get("latin_font")}, theme, {"size": 58})
    title = str(spec.get("title") or "")
    tb = slide.shapes.add_textbox(Inches(0.85), Inches(2.65), Inches(sw - 1.7), Inches(2.2))
    _fill_text_frame(tb.text_frame, [title], theme, {
        "size": _title_size(title, 34), "color": "#FFFFFF", "bold": True,
        "bullet": False,
    })
    if spec.get("subtitle"):
        sb = slide.shapes.add_textbox(Inches(0.88), Inches(4.65), Inches(sw - 1.8), Inches(0.8))
        _fill_text_frame(sb.text_frame, [str(spec["subtitle"])], theme, {
            "size": 15, "color": theme.get("accent2"), "bullet": False,
        })
    _add_footer(slide, theme, sw, sh, index, total, str(spec.get("footer") or ""))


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
        })
        _add_shape(slide, {"type": "shape", "shape": "rect", "left": 0.75, "top": 1.34,
                           "width": sw - 1.5, "height": 0.012, "fill": theme.get("line"),
                           "line": None}, theme, sw, sh)
    if spec.get("table"):
        _add_table(slide, {"left": 0.75, "top": 1.62, "width": sw - 1.5,
                           "height": sh - 2.45, **spec["table"]}, theme, sw, sh)
    else:
        paras = spec.get("bullets")
        if not isinstance(paras, list):
            paras = [str(spec.get("text") or "")]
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
            "#FFFFFF" if _is_dark(bg, theme) else theme.get("ink"))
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
        text = notes if isinstance(notes, str) else "\n".join(str(x) for x in notes)
        slide.notes_slide.notes_text_frame.text = text
    except Exception:  # noqa: BLE001
        pass


def _template_slide(prs, spec: dict, theme: dict, index: int, total: int) -> None:
    from pptx.util import Inches

    sw, sh = _layout_text_height(prs)
    layout = _pick_layout(prs, spec.get("layout"))
    slide = prs.slides.add_slide(layout)
    slide._laser_ctx = getattr(prs, "_laser_ctx", None)
    _add_background(slide, spec.get("background"), theme, sw, sh)
    ph = _placeholders(slide)
    title_shape = ph.get(0)
    if title_shape is None:
        try:
            title_shape = slide.shapes.title
        except Exception:  # noqa: BLE001
            title_shape = None
    if spec.get("title") and title_shape is not None:
        _set_placeholder_text(title_shape, spec["title"], theme,
                              _title_size(str(spec["title"]), 28), theme.get("ink"), True)
    sub_shape = ph.get(1)
    if spec.get("subtitle") and sub_shape is not None:
        _set_placeholder_text(sub_shape, spec["subtitle"], theme, 16,
                              theme.get("muted"), False)
    elif spec.get("bullets") and sub_shape is not None:
        _set_placeholder_text(sub_shape, spec["bullets"], theme, 18,
                              theme.get("ink"), False)
        for p in sub_shape.text_frame.paragraphs:
            _bullet(p, "•", theme)
    # 没有对应占位符时，用普通文本框兜底，保证“给了内容就看得见”
    if spec.get("bullets") and sub_shape is None:
        tb = slide.shapes.add_textbox(Inches(0.8), Inches(1.7), Inches(sw - 1.6), Inches(sh - 2.4))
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


# ── 快速模式：markdown 正文 → 一套完整版式 ──────────────────────────────

def _split_bullets(items: list[str], max_per: int) -> list[list[str]]:
    groups, cur = [], []
    for item in items:
        if len(cur) >= max_per:
            groups.append(cur)
            cur = []
        cur.append(item)
    if cur:
        groups.append(cur)
    return groups or [[]]


def _quick_blocks(body: str) -> list[tuple[str, object]]:
    """快速模式的正文解析：和 export 的 `_blocks` 兼容，但把 `#` 和 `##`
    分开——`#` 是章节页，`##` 是内容页标题。"""
    out: list[tuple[str, object]] = []
    lines = (body or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if re.match(r"^#\s+", line):
            out.append(("h1", re.sub(r"^#+\s*", "", line).strip()))
        elif re.match(r"^#{2,6}\s+", line):
            out.append(("h2", re.sub(r"^#+\s*", "", line).strip()))
        elif re.match(r"^\s*[-*]\s+", line):
            out.append(("bullet", re.sub(r"^\s*[-*]\s+", "", line).strip()))
        elif line.strip().startswith("|") and line.strip().endswith("|"):
            rows: list[list[str]] = []
            while i < len(lines):
                t = lines[i].strip()
                if not (t.startswith("|") and t.endswith("|") and t.count("|") >= 2):
                    break
                cells = [c.strip() for c in t.strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                out.append(("table", rows))
            continue
        else:
            out.append(("para", line.strip()))
        i += 1
    return out


def _quick_spec(title: str, subtitle: str, body: str,
                frames: list[tuple[str, pd.DataFrame]]) -> dict:
    slides: list[dict] = [{"layout": "cover", "title": title,
                           "subtitle": subtitle}]
    current_title = ""
    bullets: list[str] = []
    tables: list[dict] = []

    def flush() -> None:
        nonlocal bullets, tables
        if not bullets and not tables:
            return
        if bullets:
            for i, group in enumerate(_split_bullets(bullets, 6)):
                slides.append({
                    "layout": "content",
                    "title": current_title + ("（续）" if i else ""),
                    "bullets": group,
                })
        for table in tables:
            slides.append({"layout": "table", "title": table.pop("title", current_title or "数据表"),
                           "table": table})
        bullets, tables = [], []

    for kind, value in _quick_blocks(body):
        text = str(value or "").strip()
        if kind == "h1":
            flush()
            current_title = text or "章节"
            slides.append({"layout": "section", "title": current_title,
                           "subtitle": "SECTION"})
            # 章节页后面的第一条要点仍归这一章；不要清空标题，否则内容页
            # 会出现“没有标题”的空白页。
        elif kind == "h2":
            flush()
            current_title = text or "要点"
        elif kind == "bullet" and text:
            bullets.append(text)
        elif kind == "para" and text:
            bullets.append(text)
        elif kind == "table":
            flush()
            rows = value if isinstance(value, list) else []
            if rows:
                header = [str(x) for x in rows[0]]
                data = [[str(x) for x in r] for r in rows[1:]]
                slides.append({"layout": "table", "title": current_title or "数据表",
                               "table": {"columns": header, "rows": data}})
    flush()
    for sid, df in frames:
        _append_frame_slides(slides, sid, df)
    if len(slides) <= 1:
        slides.append({"layout": "content", "title": "要点", "bullets": ["（正文为空）"]})
    return {"size": "16:9", "slides": slides}


def _append_frame_slides(slides: list[dict], sid: str, df: pd.DataFrame) -> None:
    show = df.head(9).iloc[:, :8]
    columns = [str(c) for c in show.columns]
    rows = [[("" if pd.isna(v) else str(v)) for v in row]
            for row in show.itertuples(index=False, name=None)]
    slides.append({"layout": "table", "title": f"数据表 · {sid}",
                   "table": {"columns": columns, "rows": rows}})


# ── 构建入口 ────────────────────────────────────────────────────────────

def _build(prs, deck: dict, theme: dict, template: bool) -> int:
    slides = deck.get("slides") or []
    total = len(slides)
    for i, spec in enumerate(slides, 1):
        if not isinstance(spec, dict):
            spec = {"text": str(spec)}
        layout = str(spec.get("layout") or ("custom" if spec.get("elements") else "content")).lower()
        if template:
            # 套模板时所有页都走模板版式；title/bullets/table 会自动落到
            # 对应的占位符里，elements 仍可叠加。
            _template_slide(prs, spec, theme, i, total)
            continue
        if layout in ("cover", "title"):
            _cover(prs, spec, theme, i, total)
        elif layout in ("section", "divider"):
            _section(prs, spec, theme, i, total)
        elif layout in ("table", "data"):
            _table_slide(prs, spec, theme, i, total)
        elif layout in ("custom", "blank"):
            _custom(prs, spec, theme, i, total)
        elif template:
            _template_slide(prs, spec, theme, i, total)
        else:
            _content(prs, spec, theme, i, total)
    return total


def _parse_spec(raw: Any) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            raw = json.loads(text)
        except ValueError as e:
            raise ValueError(f"spec 不是合法 JSON：{e}") from e
    if not isinstance(raw, dict):
        raise ValueError("spec 必须是 JSON 对象")
    return raw


def _create_pptx(ctx: ToolContext, title: str = "", subtitle: str = "",
                 content: str = "", from_step: str = "",
                 tables: list[str] | None = None,
                 filename: str = "", template: str = "",
                 theme: dict | None = None, spec: dict | None = None) -> ToolResult:
    deck = _parse_spec(spec)
    body = str(content or "").strip()
    if str(from_step or "").strip():
        extra, err = _body_from_step(ctx, from_step)
        if err:
            return ToolResult(ok=False, error_code="NO_STEP_RESULT", error=err)
        body = (body + "\n\n" + extra).strip() if body else extra

    frames: list[tuple[str, pd.DataFrame]] = []
    warnings: list[str] = []
    notes: list[str] = []
    if not deck:
        frames, warnings, notes = _tables_for_doc(ctx, list(tables or [])[:4])
        if not body and not frames:
            return ToolResult(ok=False, error_code="BAD_ARGS",
                              error="正文和表格都为空，PPT 里没有内容")
        deck = _quick_spec(title, subtitle, body, frames)
    elif tables:
        # 设计模式也允许把步骤表格追加成页
        frames, warnings, notes = _tables_for_doc(ctx, list(tables)[:4])
        for sid, df in frames:
            _append_frame_slides(deck.setdefault("slides", []), sid, df)

    if not str(title or "").strip() and deck.get("slides"):
        first = deck["slides"][0]
        if isinstance(first, dict):
            title = str(first.get("title") or "演示文稿")
    title = " ".join(str(title or "演示文稿").split())
    default_name = safe_stem(title, "演示文稿", 24) + ".pptx"

    theme_merged = _theme({**(deck.get("theme") or {}), **(theme or {})})
    try:
        out = output_path(ctx, filename or default_name, suffix=".pptx", claim=True)
    except (OutputNameError, SandboxError) as e:
        return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                          error=str(e))

    prs = None
    try:
        from pptx import Presentation

        template_path = None
        if str(template or "").strip():
            template_path = ctx.sandbox.resolve(template, must_exist=True)
            if template_path.suffix.lower() not in (".pptx", ".potx", ".pptm"):
                raise ValueError("template 必须是 .pptx / .potx 文件")
            prs = Presentation(str(template_path))
            if not deck.get("keep_template_slides", False):
                _clear_slides(prs)
        else:
            prs = Presentation()
        prs._laser_ctx = ctx
        _size(prs, deck.get("size"), bool(template_path))
        total = _build(prs, deck, theme_merged, bool(template_path))
        if total == 0:
            raise ValueError("slides 为空")
        prs.save(str(out))
    except PermissionError:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        return ToolResult(ok=False, error_code="FILE_LOCKED",
                          error=f"{out.name} 正被 PowerPoint 占用，先关闭再试")
    except Exception as e:  # noqa: BLE001
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        return ToolResult(ok=False, error_code="EXPORT_FAILED",
                          error=f"生成 PPT 失败：{type(e).__name__}: {e}")

    size = out.stat().st_size
    count = len(prs.slides)
    preview = " ".join(body.split())[:180]
    summary = f"生成 {out.name}（{count} 页，{size // 1024 or 1} KB）"
    if preview:
        summary += f"；正文：{preview}"
    return ToolResult(
        ok=True,
        data={"artifact": out.name, "path": ctx.sandbox.rel(out),
              "slides": count, "bytes": size, "tables": len(frames),
              "designed": bool(spec)},
        summary=summary,
        warnings=warnings,
        notes=notes,
        artifacts=[ctx.sandbox.rel(out)],
    )


TOOLS = [
    Tool(
        name="create_pptx",
        description=(
            "生成 PowerPoint（.pptx）。可快速模式（title/content，'##' 分页、'- ' 项目符号），"
            "也可以传 spec 做完整设计：每页可设背景/渐变/图片、精确坐标、文字 run、"
            "表格、图表、形状、备注；template 可套现有母版。做 PPT 用这个，"
            "不要临时 tool_make 造 PPT 工具"),
        category="render",
        args_model=PptxArgs,
        fn=_create_pptx,
        write=True,
    ),
]
