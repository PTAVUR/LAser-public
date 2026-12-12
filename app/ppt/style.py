"""Style resolution: local presets + reference deck + OpenDesign DESIGN.md."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

from ..design_systems import (_mix_white, _readable_on, _rgb,
                              design_system_tokens, design_variant)
from .reference import analyze_reference

_HEX = re.compile(r"#[0-9a-fA-F]{6}\b")
_FONT = re.compile(r"font-family\s*:\s*['\"]?([^;'\"\n]+)", re.I)
_CN_FONT = re.compile(r"(?:字体|font)\s*[：:]\s*([^\n;；]+)", re.I)


def _lum(color: str) -> float:
    r, g, b = _rgb(color)
    return (r * 299 + g * 587 + b * 114) / 1000


def _shade(color: str, keep: float) -> str:
    """按比例压暗（keep=0.3 → 取原色 30% 亮度），用于从强调色派生封面底色。"""
    r, g, b = _rgb(color)
    keep = max(0.0, min(1.0, keep))
    return f"#{int(r * keep):02X}{int(g * keep):02X}{int(b * keep):02X}"


def _is_light(hex_color: str) -> bool:
    try:
        value = hex_color.lstrip("#")
        r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
        return (r * 299 + g * 587 + b * 114) / 1000 > 170
    except Exception:  # noqa: BLE001
        return False


def reference_profile(path: str | Path) -> tuple[dict, dict]:
    """Return theme tokens + layout preferences from a reference deck."""
    data = analyze_reference(path)
    meta = dict(data.get("meta") or {})
    meta["layout"] = data.get("layout") or {}
    meta["role_counts"] = data.get("role_counts") or {}
    return data.get("tokens") or {}, meta


def _opendesign_layout(text: str) -> dict:
    low = text.lower()
    if any(k in low for k in ("dense", "compact", "信息密集", "紧凑", "高密度")):
        density = "dense"
        max_bullets = 6
    elif any(k in low for k in ("airy", "minimal", "留白", "极简", "spacious")):
        density = "airy"
        max_bullets = 4
    else:
        density = "balanced"
        max_bullets = 5
    section_pages = any(k in low for k in ("section", "章节", "divider"))
    cover_style = "gradient"
    if any(k in low for k in ("editorial", "magazine", "杂志", "编辑")):
        cover_style = "editorial"
    elif any(k in low for k in ("swiss", "瑞士", "international")):
        cover_style = "swiss"
    elif any(k in low for k in ("minimal", "极简", "留白")):
        cover_style = "minimal"
    elif any(k in low for k in ("dark", "深色", "深底")):
        cover_style = "solid"
    return {
        "density": density,
        "max_bullets": max_bullets,
        "section_pages": section_pages,
        "cover_style": cover_style,
    }


def _css_tokens(css: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, value in re.findall(r"--([a-zA-Z0-9_-]+)\s*:\s*([^;}\n]+)", css):
        out[name.strip().lower()] = value.strip()
    return out


def _read_css_tokens(uri: str) -> dict[str, str]:
    """DESIGN.md 旁边通常有 tokens.css（半径/字号/间距/字体都在这里）。"""
    parts = str(uri or "").split("/")
    if len(parts) < 5 or not parts[-1].lower().endswith("design.md"):
        return {}
    css_uri = "/".join(parts[:-1] + ["tokens.css"])
    css = ""
    try:
        from ..opendesign import read_resource

        css = str((read_resource(css_uri, max_chars=20000) or {}).get("text") or "")
    except Exception:  # noqa: BLE001
        css = ""
    if len(css) < 80:
        try:
            from ..config import CONFIG

            home = str(getattr(CONFIG, "opendesign_home", "") or "")
            if home:
                p = (Path(home) / "resources" / "open-design" / "design-systems"
                     / parts[-2] / "tokens.css")
                if p.is_file():
                    css = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:  # noqa: BLE001
            pass
    return _css_tokens(css)


def _css_px(raw: str) -> float:
    m = re.search(r"([0-9.]+)\s*px", str(raw or ""))
    try:
        return float(m.group(1)) if m else 0.0
    except ValueError:
        return 0.0


def _font_family(raw: str) -> str:
    first = str(raw or "").split(",")[0].strip().strip("'\"")
    return first


def _cjk_safe(display: str) -> tuple[str, str]:
    """OpenDesign 的字体多是拉丁字族；中文正文要落到系统里可用的字族。"""
    low = str(display or "").lower()
    serif = any(k in low for k in ("serif", "georgia", "times", "song", "宋"))
    return ("SimSun" if serif else "Microsoft YaHei"), (display or "")


def opendesign_profile(uri: str, max_chars: int = 20000) -> tuple[dict, dict]:
    """Read an OpenDesign DESIGN.md resource and extract theme + layout rules."""
    from ..opendesign import read_resource

    data = read_resource(uri, max_chars=max_chars)
    text = str(data.get("text") or "")
    colors = Counter(m.group(0).upper() for m in _HEX.finditer(text))
    role_colors: dict[str, str] = {}
    for line in text.splitlines():
        low = line.lower()
        hexes = _HEX.findall(line)
        if not hexes:
            continue
        value = hexes[0].upper()
        # 先判文本角色：`primary text: #101010` 不能被 `primary` 抢成 accent。
        if ("primary text" in low or "foreground" in low or "ink" in low
                or low.strip().startswith(("- text", "text:", "正文"))):
            role_colors.setdefault("ink", value)
        elif "background" in low or "surface" in low:
            role_colors.setdefault("bg", value)
        elif "accent" in low or "primary" in low or "brand" in low:
            role_colors.setdefault("accent", value)
    fonts: list[str] = []
    for pattern in (_FONT, _CN_FONT):
        for match in pattern.finditer(text):
            value = match.group(1).strip().strip("'\"")
            if value and value not in fonts:
                fonts.append(value)
    palette = [c for c, _ in colors.most_common(12)]
    accents = [c for c in palette if not _is_light(c)]
    lights = [c for c in palette if _is_light(c)]
    tokens: dict[str, Any] = {}
    accent = role_colors.get("accent") or (accents[0] if accents else "")
    accent2 = next((c for c in accents if c != accent), "")
    if accent:
        tokens["accent"] = accent
        if accent2:
            tokens["accent2"] = accent2
    bg = role_colors.get("bg") or (lights[0] if lights else "")
    if bg:
        tokens["bg"] = bg
    if role_colors.get("ink"):
        tokens["ink"] = role_colors["ink"]
    if fonts:
        cjk, latin = _cjk_safe(fonts[0])
        tokens["font"] = cjk
        tokens["display_font"] = cjk
        tokens["latin_font"] = latin or fonts[0]
    css = _read_css_tokens(uri)
    if css:
        # DESIGN.md 给“审美原则”，tokens.css 给可执行的字号/半径/间距。
        # 只读 DESIGN.md 时 OpenDesign 实际只影响颜色，版式/字体都没有变化。
        for key, css_key in (("accent", "accent"), ("bg", "bg"), ("ink", "fg"),
                             ("muted", "fg-2"), ("surface", "surface"),
                             ("line", "border"), ("success", "success"),
                             ("warn", "warn"), ("danger", "danger")):
            value = css.get(css_key)
            if value and value.startswith("#"):
                tokens[key] = value.upper()
        disp = _font_family(css.get("font-display", ""))
        body = _font_family(css.get("font-body", ""))
        cjk, latin = _cjk_safe(disp or body)
        tokens["font"] = cjk
        tokens["display_font"] = cjk
        if disp or body:
            tokens["latin_font"] = latin or body
        mono = _font_family(css.get("font-mono", ""))
        if mono:
            tokens["mono_font"] = mono
        radius = _css_px(css.get("radius-md", ""))
        if radius:
            tokens["card_shape"] = "round" if radius >= 12 else "rect"
        title_px = _css_px(css.get("text-2xl", ""))
        if title_px:
            tokens["title_size"] = max(28, min(38, int(round(title_px * 0.75))))
        section_px = _css_px(css.get("section-y-desktop", ""))
        if section_px:
            tokens["density"] = ("airy" if section_px >= 96
                                 else "compact" if section_px <= 64
                                 else "balanced")
    layout = _opendesign_layout(text)
    tokens.setdefault("density", layout["density"])
    tokens.setdefault("cover_style", layout["cover_style"])
    meta = {"uri": uri, "colors": palette[:6], "fonts": fonts[:3],
            "chars": data.get("chars"), "layout": layout,
            "css": {k: css.get(k) for k in (
                "font-display", "font-body", "radius-md", "text-2xl",
                "section-y-desktop", "accent", "bg", "fg") if css.get(k)}}
    return tokens, meta


def resolve_style(design_system: str, theme: dict | None = None,
                  reference_deck: str = "",
                  opendesign_uri: str = "",
                  reference_data: tuple[dict, dict] | None = None,
                  opendesign_data: tuple[dict, dict] | None = None,
                  seed: str = ""
                  ) -> tuple[dict, dict, list[str]]:
    tokens, meta = design_system_tokens(design_system)
    notes: list[str] = []
    merged = dict(tokens)
    meta = dict(meta or {})
    # 内置系统按内容指纹轮换配色/版式变体；参考稿与 OpenDesign 的 token
    # 会在后面覆盖它，所以显式给了风格时不会被变体改掉。
    variant, variant_idx = design_variant(design_system, seed)
    if variant:
        merged.update(variant)
        meta["variant"] = variant_idx
    layout: dict[str, Any] = {}
    if reference_deck or reference_data:
        try:
            ref_tokens, ref_meta = (
                reference_data if reference_data is not None
                else reference_profile(reference_deck)
            )
            merged.update(ref_tokens)
            meta["reference_deck"] = ref_meta
            layout.update(ref_meta.get("layout") or {})
            notes.append("已分析参考 PPT 的页面角色、密度和主色")
        except Exception as e:  # noqa: BLE001
            notes.append(f"参考 PPT 风格读取失败：{type(e).__name__}: {e}")
    if opendesign_uri or opendesign_data:
        try:
            od_tokens, od_meta = (
                opendesign_data if opendesign_data is not None
                else opendesign_profile(opendesign_uri)
            )
            merged.update(od_tokens)
            od_accent = str(od_tokens.get("accent") or "")
            if od_accent:
                # OpenDesign 的 DESIGN.md 有时强调色是纯黑/灰（editorial 一类）：
                # 版式照它的，但强调色保留本地暖色，否则整份变成黑白稿。
                r, g, b = _rgb(od_accent)
                if max(r, g, b) - min(r, g, b) < 40 and variant.get("accent"):
                    merged["accent"] = variant["accent"]
                    if "accent2" not in od_tokens and variant.get("accent2"):
                        merged["accent2"] = variant["accent2"]
                    od_accent = merged["accent"]
                # 只给了强调色时，浅色底/前景按最终强调色重算。
                if "accent_muted" not in od_tokens:
                    merged["accent_muted"] = _mix_white(od_accent, 0.12)
                if "accent_on" not in od_tokens:
                    merged["accent_on"] = _readable_on(od_accent)
            # 深底必须配浅字：DESIGN.md 只给了背景没给文字色时，本地深色正文
            # 会直接看不见（实测深色设计系统出现过）。
            bg = str(merged.get("bg") or "")
            ink = str(merged.get("ink") or "")
            if bg and ink:
                if _lum(bg) < 110 and _lum(ink) < 110:
                    merged["ink"] = "#F2F0EA"
                    merged["muted"] = "#B9C2CC"
                elif _lum(bg) > 200 and _lum(ink) > 200:
                    merged["ink"] = "#1F1B16"
                    merged["muted"] = "#5B544C"
            if od_tokens or od_meta.get("layout"):
                meta["opendesign"] = od_meta
            else:
                notes.append("OpenDesign 资源没有可用 token，已回退内置主题")
            # DESIGN.md 通常只给页面底色和强调色，没给封面：浅底设计系统若继续用
            # 本地深棕封面，整份会像两套风格拼起来。这里从强调色派生深色封面。
            if (od_accent and _lum(bg or "#FFFFFF") > 170
                    and "cover_bg" not in od_tokens):
                merged["cover_bg"] = _shade(od_accent, 0.30)
                merged["cover_bg2"] = _shade(od_accent, 0.46)
                merged["cover_ink"] = "#FFFFFF"
                merged["cover_muted"] = "#DAD3E6"
                if "section_bg" not in od_tokens:
                    merged["section_bg"] = _shade(od_accent, 0.34)
                    merged["section_bg2"] = _shade(od_accent, 0.48)
                    merged["section_ink"] = "#FFFFFF"
                    merged["section_muted"] = "#E2DCEC"
            layout.update(od_meta.get("layout") or {})
            notes.append("已从 OpenDesign DESIGN.md 提取主题/布局规则")
        except Exception as e:  # noqa: BLE001
            notes.append(f"OpenDesign 风格读取失败：{type(e).__name__}: {e}")
    if theme:
        merged.update(theme)
    # 统一对比度守卫：不是只修 bg/ink，surface/card/line/subtle/accent 也要跟。
    bg = str(merged.get("bg") or "")
    ink = str(merged.get("ink") or "")
    bg_lum = _lum(bg) if bg else 255
    ink_lum = _lum(ink) if ink else 0
    accent = str(merged.get("accent") or "#2563EB")
    if bg and ink:
        if bg_lum < 110 and ink_lum < 120:
            merged["ink"] = "#F2F0EA"
            ink_lum = _lum(merged["ink"])
        elif bg_lum > 200 and ink_lum > 180:
            merged["ink"] = "#1F1B16"
            ink_lum = _lum(merged["ink"])
    if bg_lum < 110:
        for key, amount in (("surface", 0.10), ("surface_alt", 0.14),
                            ("card", 0.10)):
            color = str(merged.get(key) or "")
            if not color or _lum(color) < 80:
                merged[key] = _mix_white(ink or "#F2F0EA", amount)
        for key, amount in (("line", 0.28), ("muted", 0.48),
                            ("subtle", 0.58), ("footer", 0.55)):
            color = str(merged.get(key) or "")
            if not color or _lum(color) < 90:
                merged[key] = _mix_white(ink or "#F2F0EA", amount)
    accent_lum = _lum(accent)
    if bg_lum > 200 and accent_lum > 165:
        merged["accent_text"] = _shade(accent, 0.55)
    elif bg_lum < 110 and accent_lum < 115:
        merged["accent_text"] = _mix_white(accent, 0.55)
    else:
        merged["accent_text"] = accent
    merged["accent_body"] = _readable_on(accent)
    if layout:
        merged["density"] = layout.get("density", "balanced")
        merged["cover_style"] = layout.get("cover_style", "gradient")
        meta["layout"] = layout
    return merged, meta, notes
