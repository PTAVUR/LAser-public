"""LAser 的设计系统注册表。

为什么单独一层：
- `scenario` 只回答“这是什么内容”（学术 / 经营 / 产品 / 教学）；
- `design_system` 回答“长什么样”（字体、底色、卡片形状、章节页风格）；
- `theme` 仍允许单点覆盖颜色/字体。

当前内置 6 套，命名是 LAser 自己的，不复制任何品牌模板。风格原则参考了
OpenDesign 的 DESIGN.md/tokens.css 分层方式（Apache-2.0），但没有把它的
品牌设计系统、组件 HTML 或 deck 模板直接搬进来。
"""
from __future__ import annotations

from typing import Any

# 每套系统的 tokens 直接映射到 app/tools/pptx.py 的主题键；profile 控制
# 页面级变体，避免“只换颜色、所有页还是同一个骨架”。
DESIGN_SYSTEMS: dict[str, dict[str, Any]] = {
    "academic-paper": {
        "name": "学术纸感",
        "summary": "暖白纸面、衬线标题、墨蓝强调，适合论文、答辩、学校介绍",
        "category": "学术 / 研究",
        "tokens": {
            "bg": "#F5F4ED", "surface": "#FAF9F5", "surface_alt": "#E8E6DC",
            "card": "#FAF9F5", "ink": "#141413", "muted": "#504E49",
            "subtle": "#6B6A64", "line": "#E8E6DC",
            "accent": "#1B365D", "accent2": "#B08D57", "accent_on": "#FAF9F5",
            "accent_muted": "#E7E0D2", "cover_ink": "#FAF9F5",
            "cover_muted": "#D8E2F0", "section_ink": "#FAF9F5",
            "section_muted": "#D8E2F0",
            "cover_bg": "#1B365D", "cover_bg2": "#142A48",
            "section_bg": "#1B365D", "section_bg2": "#142A48",
            "success": "#4A6B3A", "warn": "#8A6B1F", "danger": "#8A3A30",
            "font": "SimSun", "display_font": "SimSun",
            "latin_font": "Georgia", "mono_font": "Consolas",
            "card_shape": "rect", "card_shadow": False, "card_rule": True,
            "catalog_dark": True, "section_number_size": 150,
            "title_size": 32, "cover_style": "solid", "section_style": "number",
            "cards_style": "ring", "chart_style": "muted",
            "ending_style": "dark", "density": "comfortable",
        },
    },
    "swiss-grid": {
        "name": "瑞士网格",
        "summary": "白底黑字、红色强调、硬边网格，适合极简、设计感、观点型汇报",
        "category": "极简 / 设计",
        "tokens": {
            "bg": "#F4F4F2", "surface": "#FFFFFF", "surface_alt": "#E8E8E4",
            "card": "#FFFFFF", "ink": "#111111", "muted": "#555555",
            "subtle": "#777777", "line": "#D0D0CC",
            "accent": "#D7261E", "accent2": "#111111", "accent_on": "#FFFFFF",
            "accent_muted": "#FFE3E0", "cover_ink": "#FFFFFF",
            "cover_muted": "#D9D9D6", "section_ink": "#FFFFFF",
            "section_muted": "#FFE3E0",
            "cover_bg": "#111111", "cover_bg2": "#2A2A2A",
            "section_bg": "#D7261E", "section_bg2": "#A61B15",
            "success": "#1E6B45", "warn": "#9A5B00", "danger": "#B3261E",
            "font": "Microsoft YaHei", "display_font": "Microsoft YaHei",
            "latin_font": "Arial", "mono_font": "Consolas",
            "card_shape": "rect", "card_shadow": False, "card_rule": False,
            "catalog_dark": False, "section_number_size": 150,
            "title_size": 32, "cover_style": "solid", "section_style": "band",
            "cards_style": "flat", "chart_style": "contrast",
            "ending_style": "dark", "density": "compact",
        },
    },
    "dark-tech": {
        "name": "深色科技",
        "summary": "深海军蓝、青绿/暖橙、等宽标签，适合产品发布、技术方案、数据平台",
        "category": "产品 / 技术",
        "tokens": {
            "bg": "#0D1B2A", "surface": "#14293B", "surface_alt": "#1C3448",
            "card": "#14293B", "ink": "#E8EDF2", "muted": "#A8B8C8",
            "subtle": "#6F8396", "line": "#2C4356",
            "accent": "#2EC4B6", "accent2": "#F4A261", "accent_on": "#0D1B2A",
            "accent_muted": "#C9FFF9", "cover_ink": "#E8EDF2",
            "cover_muted": "#A8B8C8", "section_ink": "#E8EDF2",
            "section_muted": "#A8B8C8",
            "cover_bg": "#0D1B2A", "cover_bg2": "#14293B",
            "section_bg": "#14293B", "section_bg2": "#1C3448",
            "success": "#2EC4B6", "warn": "#F4A261", "danger": "#E76F51",
            "font": "Microsoft YaHei", "display_font": "Microsoft YaHei",
            "latin_font": "Arial", "mono_font": "Consolas",
            "card_shape": "rect", "card_shadow": False, "card_rule": True,
            "catalog_dark": True, "section_number_size": 150,
            "title_size": 32, "cover_style": "gradient", "section_style": "number",
            "cards_style": "accent", "chart_style": "contrast",
            "ending_style": "dark", "density": "comfortable",
        },
    },
    "editorial": {
        "name": "杂志编辑",
        "summary": "暖白底、衬线大标题、砖红与深青，适合品牌、市场、人物与故事型内容",
        "category": "品牌 / 市场",
        "tokens": {
            "bg": "#FBF7F0", "surface": "#FFFFFF", "surface_alt": "#F1E8DA",
            "card": "#FFFFFF", "ink": "#1F1B16", "muted": "#6B5E52",
            "subtle": "#8A7C6D", "line": "#E3D8C8",
            "accent": "#B5482A", "accent2": "#1F4E5F", "accent_on": "#FFFFFF",
            "accent_muted": "#F3D9CF", "cover_ink": "#FBF7F0",
            "cover_muted": "#D9C9BC", "section_ink": "#FFFFFF",
            "section_muted": "#F3E0D5",
            "cover_bg": "#1F1B16", "cover_bg2": "#3A2E27",
            "section_bg": "#B5482A", "section_bg2": "#8C3520",
            "success": "#3F6B4F", "warn": "#9A6A1F", "danger": "#A33A2A",
            "font": "Microsoft YaHei", "display_font": "SimSun",
            "latin_font": "Georgia", "mono_font": "Consolas",
            "card_shape": "rect", "card_shadow": False, "card_rule": False,
            "catalog_dark": False, "section_number_size": 150,
            "title_size": 34, "cover_style": "editorial", "section_style": "band",
            "cards_style": "flat", "chart_style": "muted",
            "ending_style": "dark", "density": "comfortable",
        },
    },
    "business-clean": {
        "name": "商务简洁",
        "summary": "白底商务蓝、轻卡片、数据密度高，适合经营分析、工作汇报、方案",
        "category": "商务 / 汇报",
        "tokens": {
            "bg": "#FFFFFF", "surface": "#F7F9FC", "surface_alt": "#EEF3F8",
            "card": "#F7F9FC", "ink": "#1F2A37", "muted": "#5B6B7C",
            "subtle": "#8A97A6", "line": "#D5DEE8",
            "accent": "#123A5F", "accent2": "#E07B39", "accent_on": "#FFFFFF",
            "accent_muted": "#EAF2FF", "cover_ink": "#FFFFFF",
            "cover_muted": "#D6E3F0", "section_ink": "#FFFFFF",
            "section_muted": "#D6E3F0",
            "cover_bg": "#0B1F33", "cover_bg2": "#123B5D",
            "section_bg": "#103A5A", "section_bg2": "#1B557C",
            "success": "#1E8E5A", "warn": "#B26A00", "danger": "#C0392B",
            "font": "Microsoft YaHei", "display_font": "Microsoft YaHei",
            "latin_font": "Arial", "mono_font": "Consolas",
            "card_shape": "round", "card_shadow": True, "card_rule": False,
            "catalog_dark": True, "section_number_size": 150,
            "title_size": 31, "cover_style": "gradient", "section_style": "number",
            "cards_style": "ring", "chart_style": "muted",
            "ending_style": "dark", "density": "compact",
        },
    },
    "teaching-soft": {
        "name": "教学清爽",
        "summary": "暖白底、青绿与暖橘、轻圆角，适合课程、培训、知识分享",
        "category": "教学 / 培训",
        "tokens": {
            "bg": "#F7F9F6", "surface": "#FFFFFF", "surface_alt": "#EEF5F0",
            "card": "#FFFFFF", "ink": "#1F332C", "muted": "#5A6F66",
            "subtle": "#7E9189", "line": "#D8E4DC",
            "accent": "#2F5D50", "accent2": "#D97A4A", "accent_on": "#FFFFFF",
            "accent_muted": "#E8F5EE", "cover_ink": "#FFFFFF",
            "cover_muted": "#DCEBE4", "section_ink": "#FFFFFF",
            "section_muted": "#DCEBE4",
            "cover_bg": "#173F35", "cover_bg2": "#245A4A",
            "section_bg": "#1E4B3F", "section_bg2": "#2E6555",
            "success": "#2F7D57", "warn": "#B26A00", "danger": "#B33A2B",
            "font": "Microsoft YaHei", "display_font": "Microsoft YaHei",
            "latin_font": "Arial", "mono_font": "Consolas",
            "card_shape": "round", "card_shadow": True, "card_rule": False,
            "catalog_dark": False, "section_number_size": 150,
            "title_size": 30, "cover_style": "gradient", "section_style": "number",
            "cards_style": "ring", "chart_style": "muted",
            "ending_style": "dark", "density": "comfortable",
        },
    },
}

# 同一套内置设计系统的多个配色/版式变体：同一类主题反复生成时不至于每份都长一样。
# overlay 只改安全的 token（强调色及其配套底色、卡片/封面风格），不动字体与密度基线。
DESIGN_VARIANTS: dict[str, list[dict[str, Any]]] = {
    "academic-paper": [
        {"accent": "#1B365D", "accent2": "#B08D57"},
        {"accent": "#7A2E2E", "accent2": "#2F5B4F",
         "accent_muted": "#F0E2DE", "cover_bg": "#3A1B1B", "section_bg": "#7A2E2E"},
        {"accent": "#2F4A3A", "accent2": "#C08A3E", "cover_style": "editorial",
         "accent_muted": "#E3EDE5", "cover_bg": "#1E2E24", "section_bg": "#2F4A3A"},
        {"accent": "#4A3B6B", "accent2": "#B08D57", "cards_style": "accent",
         "accent_muted": "#ECE7F5", "cover_bg": "#241B36", "section_bg": "#4A3B6B"},
        {"accent": "#5B3A29", "accent2": "#1B365D", "cover_style": "solid",
         "cover_bg": "#2E1D14", "section_bg": "#5B3A29"},
        {"accent": "#1F5B5B", "accent2": "#B08D57", "cover_style": "editorial",
         "cover_bg": "#103333", "section_bg": "#1F5B5B"},
    ],
    "swiss-grid": [
        {"accent": "#D7261E", "accent2": "#111111"},
        {"accent": "#1450A3", "accent2": "#111111", "accent_muted": "#DDE8F7",
         "section_bg": "#1450A3", "section_bg2": "#0E3A78"},
        {"accent": "#1F1F1F", "accent2": "#D7261E", "cover_style": "minimal",
         "section_style": "number", "cards_style": "flat"},
        {"accent": "#0F6B4F", "accent2": "#111111", "accent_muted": "#DDF0E8",
         "section_bg": "#0F6B4F", "section_bg2": "#0A4C38"},
        {"accent": "#E0A100", "accent2": "#111111", "section_bg": "#B58200",
         "section_bg2": "#8F6600"},
        {"accent": "#6E2C8A", "accent2": "#111111", "section_bg": "#6E2C8A",
         "section_bg2": "#531F68"},
    ],
    "dark-tech": [
        {"accent": "#2EC4B6", "accent2": "#F4A261"},
        {"accent": "#7C5CFF", "accent2": "#2EC4B6", "accent_muted": "#E7E2FF",
         "cover_bg": "#120E2A", "section_bg": "#1B1440"},
        {"accent": "#FF6B6B", "accent2": "#FFD166", "accent_muted": "#FFE3E3",
         "cover_bg": "#22101A", "section_bg": "#331522", "cover_style": "solid"},
        {"accent": "#3FA7FF", "accent2": "#F4A261", "cover_style": "swiss",
         "accent_muted": "#DDEEFF", "cards_style": "flat"},
        {"accent": "#00D1B2", "accent2": "#FF8A5B", "cover_style": "gradient",
         "cards_style": "accent"},
        {"accent": "#FFB020", "accent2": "#2EC4B6", "cover_style": "solid",
         "section_style": "band"},
    ],
    "editorial": [
        {"accent": "#B5482A", "accent2": "#1F4E5F"},
        {"accent": "#2F5B4F", "accent2": "#C0512F", "accent_muted": "#E4EFE9",
         "cover_bg": "#16241F", "section_bg": "#2F5B4F", "section_bg2": "#233F36"},
        {"accent": "#7A3E65", "accent2": "#B08D57", "accent_muted": "#F1E4EC",
         "cover_bg": "#2A1624", "section_bg": "#7A3E65", "section_style": "number"},
        {"accent": "#1F4E5F", "accent2": "#C08A3E", "cover_style": "solid",
         "accent_muted": "#E0EBF0", "cards_style": "accent"},
        {"accent": "#8A3B2E", "accent2": "#2F5B4F", "cover_style": "editorial"},
        {"accent": "#0F5B6B", "accent2": "#D97A4A", "cover_style": "gradient",
         "cover_bg": "#0A3A44", "section_bg": "#0F5B6B"},
    ],
    "business-clean": [
        {"accent": "#123A5F", "accent2": "#E07B39"},
        {"accent": "#0F5B6B", "accent2": "#D9A441", "accent_muted": "#DFF1F4",
         "cover_bg": "#08303A", "section_bg": "#0F5B6B", "section_bg2": "#0A4351"},
        {"accent": "#7A2E3A", "accent2": "#3E6B8F", "accent_muted": "#F3E2E5",
         "cover_bg": "#33121A", "section_bg": "#7A2E3A", "cards_style": "ring"},
        {"accent": "#2F4A3A", "accent2": "#D9A441", "accent_muted": "#E2EDE4",
         "cover_bg": "#1B2C22", "section_bg": "#2F4A3A", "cover_style": "editorial"},
        {"accent": "#1B4D8F", "accent2": "#0F8A5F", "cover_bg": "#0E2C55",
         "section_bg": "#1B4D8F"},
        {"accent": "#5A3A6B", "accent2": "#D9A441", "cover_bg": "#2E1B36",
         "section_bg": "#5A3A6B", "cards_style": "accent"},
    ],
    "teaching-soft": [
        {"accent": "#2F5D50", "accent2": "#D97A4A"},
        {"accent": "#2E5B8A", "accent2": "#E0A24A", "accent_muted": "#E3EEF9",
         "cover_bg": "#173350", "section_bg": "#2E5B8A", "section_bg2": "#24476B"},
        {"accent": "#8A5A2E", "accent2": "#3F7D6A", "accent_muted": "#F7EBDD",
         "cover_bg": "#3A2717", "section_bg": "#8A5A2E", "cover_style": "editorial"},
        {"accent": "#6B4A8A", "accent2": "#D97A4A", "accent_muted": "#EFE7F6",
         "cover_bg": "#2B1D3A", "section_bg": "#6B4A8A", "cards_style": "accent"},
        {"accent": "#3A6B35", "accent2": "#D97A4A", "cover_bg": "#20391D",
         "section_bg": "#3A6B35"},
        {"accent": "#B24A6B", "accent2": "#2E5B8A", "cover_bg": "#4A1B2A",
         "section_bg": "#B24A6B", "cover_style": "gradient"},
    ],
}

_LAYOUT_SAFE = {
    "cover_style": {"solid", "gradient", "editorial", "swiss", "minimal"},
    "section_style": {"number", "band"},
    "cards_style": {"flat", "ring", "accent"},
}


def _rgb(color: str) -> tuple[int, int, int]:
    value = str(color or "").lstrip("#")
    try:
        return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
    except (ValueError, IndexError):
        return (0, 0, 0)


def _mix_white(color: str, ratio: float = 0.12) -> str:
    r, g, b = _rgb(color)
    ratio = max(0.0, min(1.0, ratio))
    r = int(round(255 * (1 - ratio) + r * ratio))
    g = int(round(255 * (1 - ratio) + g * ratio))
    b = int(round(255 * (1 - ratio) + b * ratio))
    return f"#{r:02X}{g:02X}{b:02X}"


def _readable_on(color: str) -> str:
    r, g, b = _rgb(color)
    lum = (r * 299 + g * 587 + b * 114) / 1000
    # 白字对比度约 (255+5)/(lum+5)，黑字约 (lum+5)/5；取更清楚的一边。
    return "#111111" if (lum + 5) / 5 >= (260) / (lum + 5) else "#FFFFFF"


def _shade(color: str, keep: float) -> str:
    r, g, b = _rgb(color)
    keep = max(0.0, min(1.0, keep))
    return "#" + "".join(f"{min(255, max(0, int(v * keep))):02X}"
                         for v in (r, g, b))


def design_variant(raw: Any, seed: str = "") -> tuple[dict[str, Any], int]:
    """按内容指纹取一套配色/版式变体，返回 (overlay, 序号)。空 seed 用基线。"""
    import zlib

    item = get_design_system(raw)
    if item is None:
        return {}, 0
    variants = DESIGN_VARIANTS.get(item["id"]) or []
    if not variants or not str(seed or "").strip():
        return {}, 0
    idx = zlib.crc32(str(seed).encode("utf-8", "replace")) % len(variants)
    overlay = dict(variants[idx])
    for key, allowed in _LAYOUT_SAFE.items():
        if key in overlay and overlay[key] not in allowed:
            overlay.pop(key)
    # 换了强调色，配套的浅色底/前景也要跟着算，避免“新强调色配旧浅底/白字”。
    if overlay.get("accent"):
        overlay.setdefault("accent_muted", _mix_white(overlay["accent"], 0.12))
        overlay.setdefault("accent_on", _readable_on(overlay["accent"]))
    # 只改主色没改配套深色时，按主色派生，避免 #7A2E3A 的章节页配 #1B557C 的渐变。
    if overlay.get("section_bg") and "section_bg2" not in overlay:
        overlay["section_bg2"] = _shade(overlay["section_bg"], 0.78)
    if overlay.get("cover_bg") and "cover_bg2" not in overlay:
        overlay["cover_bg2"] = _shade(overlay["cover_bg"], 1.35)
    return overlay, idx


def get_design_system(raw: Any) -> dict[str, Any] | None:
    """按 id 取设计系统；空值返回 None（保持 old behavior）。"""
    key = str(raw or "").strip().lower().replace("_", "-")
    if not key or key in ("auto", "default", "none", "classic"):
        return None
    key = {
        "academic": "academic-paper",
        "swiss": "swiss-grid",
        "dark": "dark-tech",
        "tech": "dark-tech",
        "magazine": "editorial",
        "business": "business-clean",
        "sales": "business-clean",
        "teaching": "teaching-soft",
        "soft": "teaching-soft",
        "minimal": "swiss-grid",
    }.get(key, key)
    item = DESIGN_SYSTEMS.get(key)
    if not item:
        raise ValueError(
            "未知 design_system：%s；可选：%s"
            % (key, " / ".join(DESIGN_SYSTEMS))
        )
    return {"id": key, **item}


def list_design_systems() -> list[dict[str, Any]]:
    """给工具/界面用的公开清单。"""
    out = []
    for key, item in DESIGN_SYSTEMS.items():
        out.append({
            "id": key,
            "name": item["name"],
            "summary": item["summary"],
            "category": item["category"],
            "colors": {
                "bg": item["tokens"]["bg"],
                "ink": item["tokens"]["ink"],
                "accent": item["tokens"]["accent"],
                "accent2": item["tokens"]["accent2"],
            },
            "fonts": {
                "display": item["tokens"]["display_font"],
                "body": item["tokens"]["font"],
            },
            "style": {
                "cover": item["tokens"]["cover_style"],
                "section": item["tokens"]["section_style"],
                "cards": item["tokens"]["cards_style"],
            },
        })
    return out


def design_system_tokens(raw: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """返回 (tokens, meta)。未知 id 抛 ValueError，由工具层转成 BAD_ARGS。"""
    item = get_design_system(raw)
    if item is None:
        return {}, None
    return dict(item["tokens"]), {
        "id": item["id"],
        "name": item["name"],
        "summary": item["summary"],
    }
