"""把 deck 渲染成 1280×720 的 HTML 页面，再用 Edge headless 截图。

为什么要有这一层：纯 python-pptx 的原生版式很难同时做到"排版跟内容走"和
"视觉稳定"；OpenDesign 的做法是 HTML/CSS 排好每一页再截图成 PPT。这里复刻
这条链路：内容仍由 `content.py` 决定，HTML 只负责把版式画得足够好。
"""
from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

W, H = 1280, 720
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


def find_edge() -> str:
    env = str(os.environ.get("LASER_EDGE_PATH") or "").strip()
    if env and Path(env).is_file():
        return env
    for p in _EDGE_PATHS:
        if Path(p).is_file():
            return p
    which = shutil.which("msedge")
    return which or ""


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _is_num(value: Any) -> bool:
    try:
        float(str(value).replace(",", "").replace("%", ""))
        return True
    except (TypeError, ValueError):
        return False


def _bullets(lines: list[str], size: int = 28) -> str:
    return "".join(f"<li>{_e(x)}</li>" for x in lines)


def _font_size(lines: list[str], base: int = 28) -> int:
    longest = max((len(str(x)) for x in lines), default=0)
    total = sum(len(str(x)) for x in lines)
    if longest > 55 or total > 260:
        return base - 6
    if longest > 40 or total > 180:
        return base - 3
    return base


_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")


def _safe_color(value: Any, default: str) -> str:
    text = str(value or "").strip()
    return text if _COLOR_RE.fullmatch(text) else default


def _safe_font(value: Any, default: str) -> str:
    text = re.sub(r"[\"'\\;{}<>]", "", str(value or "")).strip()
    return text[:60] or default


def _palette(theme: dict) -> dict:
    return {
        "bg": _safe_color(theme.get("bg"), "#FFFFFF"),
        "ink": _safe_color(theme.get("ink"), "#1F2937"),
        "muted": _safe_color(theme.get("muted"), "#6B7280"),
        "subtle": _safe_color(theme.get("subtle") or theme.get("muted"), "#888888"),
        "accent": _safe_color(theme.get("accent"), "#2563EB"),
        "accent2": _safe_color(theme.get("accent2") or theme.get("accent"), "#111111"),
        "surface": _safe_color(theme.get("surface"), "#FFFFFF"),
        "line": _safe_color(theme.get("line"), "#E5E7EB"),
        "cover_bg": _safe_color(theme.get("cover_bg") or theme.get("accent"), "#111827"),
        "cover_ink": _safe_color(theme.get("cover_ink"), "#FFFFFF"),
        "cover_muted": _safe_color(theme.get("cover_muted") or theme.get("muted"), "#CBD5E1"),
        "accent_on": _safe_color(theme.get("accent_on"), "#FFFFFF"),
        "font": _safe_font(theme.get("font"), "Microsoft YaHei"),
        "display": _safe_font(theme.get("display_font") or theme.get("font"), "SimSun"),
        "latin": _safe_font(theme.get("latin_font"), "Georgia"),
    }


def _css(p: dict) -> str:
    return f"""
    * {{ box-sizing: border-box; }}
    html, body {{ margin:0; padding:0; width:{W}px; height:{H}px; overflow:hidden; }}
    body {{ background:{p['bg']}; color:{p['ink']}; font-family:"{p['font']}", "Microsoft YaHei", sans-serif; }}
    .slide {{ position:relative; width:{W}px; height:{H}px; padding:64px 72px; overflow:hidden; }}
    .kicker {{ font:600 15px/1.2 "Inter","{p['latin']}",sans-serif; letter-spacing:.16em;
               text-transform:uppercase; color:{p['accent']}; }}
    h1 {{ font-family:"{p['display']}","{p['font']}",serif; font-size:64px; line-height:1.12; margin:0; }}
    h2 {{ font-family:"{p['display']}","{p['font']}",serif; font-size:44px; line-height:1.18; margin:0; }}
    .sub {{ color:{p['muted']}; font-size:22px; line-height:1.55; margin-top:18px; }}
    .rule {{ width:96px; height:6px; background:{p['accent']}; margin:26px 0; }}
    ul {{ margin:28px 0 0; padding:0; list-style:none; }}
    li {{ position:relative; padding-left:30px; margin:0 0 18px; font-size:28px; line-height:1.5; }}
    li:before {{ content:""; position:absolute; left:0; top:14px; width:12px; height:12px;
                 background:{p['accent']}; border-radius:50%; }}
    .footer {{ position:absolute; left:72px; right:72px; bottom:28px; display:flex;
               justify-content:space-between; color:{p['subtle']}; font-size:12px; letter-spacing:.08em; }}
    .num {{ font:700 13px/1 "Inter",sans-serif; color:{p['accent']}; }}
    .bar {{ position:absolute; left:0; bottom:0; height:5px; background:{p['accent']}; }}
    """


def _chrome(idx: int, total: int, title: str, p: dict, dark: bool = False) -> str:
    color = p["cover_muted"] if dark else p["muted"]
    return (f'<div class="footer" style="color:{color}"><span>{_e(title)}</span>'
            f'<span>{idx:02d} / {total:02d}</span></div>'
            f'<div class="bar" style="width:{idx / max(total, 1) * 100:.1f}%"></div>')


def _slide_html(spec: dict, theme: dict, idx: int, total: int, title: str) -> str:
    p = _palette(theme)
    css = _css(p)
    layout = str(spec.get("layout") or "content").lower()
    st = str(spec.get("title") or "")
    body = ""
    accent_bg = p["cover_bg"]

    if layout in ("cover", "title", "hero", "opening"):
        sub = str(spec.get("subtitle") or "")
        variant = str(theme.get("cover_variant") or "editorial").lower()
        today = ("" if spec.get("date", True) is False
                 else str(spec.get("date") or time.strftime("%Y-%m-%d")))
        if variant == "split":
            body = (f'<div class="slide" style="padding:0;background:{p["bg"]}">'
                    f'<div style="position:absolute;left:0;top:0;width:58%;height:100%;'
                    f'background:{p["cover_bg"]};padding:86px 76px;color:{p["cover_ink"]}">'
                    f'<div class="kicker" style="color:{p["accent"]}">LASER · PRESENTATION</div>'
                    f'<h1 style="font-size:66px;margin-top:24px">{_e(st)}</h1>'
                    f'<div class="rule" style="background:{p["accent"]}"></div>'
                    f'<div class="sub" style="color:{p["cover_muted"]};font-size:22px">{_e(sub)}</div>'
                    f'<div style="position:absolute;left:76px;bottom:52px;font-size:13px;'
                    f'color:{p["cover_muted"]}">{today}</div></div>'
                    f'<div style="position:absolute;left:58%;right:0;top:0;height:100%;'
                    f'background:{p["surface"]};padding:92px 64px">'
                    f'<div style="font:700 120px/1 "{p["display"]}";color:{p["accent"]}">01</div>'
                    f'<div style="margin-top:56px;font:700 13px "Inter";letter-spacing:.16em;'
                    f'color:{p["muted"]}">PRESENTATION</div>'
                    f'<div style="margin-top:8px;font-size:12px;color:{p["subtle"]}">LAser · DESIGNED</div>'
                    f'</div></div>')
        elif variant == "poster":
            body = (f'<div class="slide" style="background:{p["bg"]};text-align:center;'
                    f'display:flex;flex-direction:column;justify-content:center">'
                    f'<div class="kicker">{time.strftime("%Y")} · PRESENTATION</div>'
                    f'<h1 style="font-size:88px;margin:26px 0 0">{_e(st)}</h1>'
                    f'<div class="rule" style="margin:30px auto;background:{p["accent"]}"></div>'
                    f'<div class="sub" style="font-size:24px">{_e(sub)}</div>'
                    f'<div style="position:absolute;left:72px;right:72px;bottom:34px;'
                    f'display:flex;justify-content:space-between;font-size:12px;'
                    f'color:{p["subtle"]}"><span>{today}</span><span>LAser · DESIGNED</span></div>'
                    f'</div>')
        elif variant == "band":
            body = (f'<div class="slide" style="padding:0;background:{p["bg"]}">'
                    f'<div style="height:66%;background:{p["cover_bg"]};padding:86px 76px;'
                    f'color:{p["cover_ink"]}"><div class="kicker" style="color:{p["accent"]}">'
                    f'LASER · PRESENTATION</div>'
                    f'<h1 style="font-size:68px;margin-top:24px">{_e(st)}</h1></div>'
                    f'<div style="padding:26px 76px;display:flex;align-items:flex-start;gap:34px">'
                    f'<div style="font:700 76px/1 "{p["display"]}";color:{p["accent"]}">01</div>'
                    f'<div style="font-size:22px;color:{p["ink"]};margin-top:14px">{_e(sub)}</div></div>'
                    f'<div style="position:absolute;left:76px;right:76px;bottom:30px;'
                    f'display:flex;justify-content:space-between;font-size:12px;'
                    f'color:{p["subtle"]}"><span>LAser · DESIGNED</span><span>{today}</span></div>'
                    f'</div>')
        elif variant == "grid":
            body = (f'<div class="slide" style="background:{p["bg"]};'
                    f'background-image:linear-gradient({p["line"]} 1px,transparent 1px),'
                    f'linear-gradient(90deg,{p["line"]} 1px,transparent 1px);'
                    f'background-size:180px 180px;padding:90px 92px;color:{p["ink"]}">'
                    f'<div class="kicker" style="color:{p["accent"]}">LASER · PRESENTATION</div>'
                    f'<h1 style="font-size:66px;margin-top:26px;max-width:900px">{_e(st)}</h1>'
                    f'<div class="rule" style="background:{p["accent"]}"></div>'
                    f'<div style="font-size:24px;color:{p["muted"]}">{_e(sub)}</div>'
                    f'<div style="position:absolute;right:92px;bottom:70px;font-size:14px;'
                    f'color:{p["muted"]}">{today}</div></div>')
        else:
            body = (f'<div class="slide" style="background:linear-gradient(135deg,{accent_bg} 0%,'
                    f'{p["accent2"]} 130%);color:{p["cover_ink"]};padding:90px 92px">'
                    f'<div class="kicker" style="color:{p["accent"]}">LASER · PRESENTATION</div>'
                    f'<h1 style="font-size:78px;margin-top:26px">{_e(st)}</h1>'
                    f'<div class="rule" style="background:{p["accent"]}"></div>'
                    f'<div class="sub" style="color:{p["cover_muted"]};font-size:26px">{_e(sub)}</div>'
                    f'<div style="position:absolute;right:92px;bottom:70px;font-size:14px;'
                    f'letter-spacing:.12em;color:{p["cover_muted"]}">'
                    f'{today}</div></div>')
        return "<!doctype html><html><head><meta charset='utf-8'><style>" + css + \
               "</style></head><body>" + body + "</body></html>"

    if layout in ("section", "divider"):
        sub = str(spec.get("subtitle") or "")
        number = str(spec.get("number") or f"{idx:02d}")
        body = (f'<div class="slide" style="background:{accent_bg};color:{p["cover_ink"]};'
                f'display:flex;flex-direction:column;justify-content:center;padding:90px">'
                f'<div style="font:700 150px/1 "Inter",sans-serif;color:{p["accent"]};opacity:.9">{_e(number)}</div>'
                f'<h1 style="margin-top:22px;color:{p["cover_ink"]}">{_e(st)}</h1>'
                f'<div class="sub" style="color:{p["cover_muted"]};margin-top:14px">{_e(sub)}</div></div>')
        return "<!doctype html><html><head><meta charset='utf-8'><style>" + css + \
               "</style></head><body>" + body + "</body></html>"

    if layout in ("agenda", "catalog", "toc", "contents"):
        items = spec.get("items") or []
        rows = "".join(
            f'<div style="display:flex;gap:24px;align-items:baseline;padding:18px 0;'
            f'border-bottom:1px solid {p["line"]}">'
            f'<span style="font:700 16px "Inter";color:{p["accent"]}">{i:02d}</span>'
            f'<span style="font-size:26px">{_e((x.get("title") if isinstance(x, dict) else x) or "")}</span></div>'
            for i, x in enumerate(items[:6], 1))
        body = (f'<div class="slide"><div class="kicker">CONTENTS</div>'
                f'<h2 style="margin-top:16px">{_e(st or "目录")}</h2><div style="margin-top:36px">{rows}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("kpi", "kpi_dashboard", "metrics", "numbers"):
        kpis = spec.get("kpis") or spec.get("items") or []
        cards = "".join(
            f'<div style="flex:1;border-top:6px solid {p["accent"]};padding:24px 0">'
            f'<div style="font-size:15px;color:{p["muted"]};letter-spacing:.08em">'
            f'{_e((x.get("label") if isinstance(x, dict) else "") or "")}</div>'
            f'<div style="font:700 64px/1.1 "{p["display"]}";color:{p["accent"]};margin-top:14px">'
            f'{_e((x.get("value") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="font-size:16px;color:{p["muted"]};margin-top:10px">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for x in kpis[:4])
        body = (f'<div class="slide"><div class="kicker">KEY NUMBERS</div>'
                f'<h2 style="margin-top:16px">{_e(st)}</h2><div style="display:flex;gap:40px;margin-top:70px">{cards}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("chart", "chart_insight", "trend", "data_chart"):
        chart = spec.get("chart") or {}
        cats = list(chart.get("categories") or [])
        series = list(chart.get("series") or [])
        values = []
        if series:
            first = series[0]
            values = list(first.get("values") or []) if isinstance(first, dict) else list(first)
        top = max([abs(float(v)) for v in values if _is_num(v)] or [1])
        rows = "".join(
            f'<div style="display:flex;align-items:center;gap:16px;margin:12px 0">'
            f'<span style="width:150px;font-size:15px;color:{p["muted"]}">{_e(c)}</span>'
            f'<div style="height:18px;width:{max(4, int(abs(float(values[i] or 0))/top*100))}%;'
            f'background:{p["accent"]};border-radius:4px"></div>'
            f'<span style="font-size:15px;font-weight:700">{_e(values[i] if i < len(values) else "")}</span>'
            f'</div>'
            for i, c in enumerate(cats[:8]) if i < len(values))
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="margin-top:34px">{rows or "<p>图表暂无数据</p>"}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("case", "case_study"):
        items = spec.get("items") or spec.get("metrics") or spec.get("bullets") or []
        cards = "".join(
            f'<div style="flex:1;background:{p["surface"]};border:1px solid {p["line"]};'
            f'border-top:6px solid {p["accent"]};padding:22px">'
            f'<div style="font-size:20px;font-weight:700">'
            f'{_e((x.get("title") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="font-size:15px;color:{p["muted"]};margin-top:10px;line-height:1.5">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for x in items[:4])
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="display:flex;gap:16px;margin-top:40px">{cards}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("comparison", "compare", "versus", "before_after"):
        cols = spec.get("columns") or []
        if not cols and (spec.get("left") or spec.get("right")):
            cols = [
                {"title": "现状 / 优势",
                 "items": [{"title": x} for x in str(spec.get("left") or "").splitlines() if x]},
                {"title": "目标 / 改进",
                 "items": [{"title": x} for x in str(spec.get("right") or "").splitlines() if x]},
            ]
        cards = "".join(
            f'<div style="flex:1;background:{p["surface"]};border:1px solid {p["line"]};'
            f'border-top:8px solid {p["accent"] if i == 0 else p["accent2"]};padding:30px">'
            f'<h3 style="font-size:26px;margin:0 0 18px;font-family:"{p["display"]}">'
            f'{_e((c.get("title") if isinstance(c, dict) else "") or "")}</h3>'
            f'<ul style="margin:0">' + "".join(
                f'<li style="font-size:22px;margin-bottom:12px">{_e((x.get("title") if isinstance(x, dict) else x) or "")}</li>'
                for x in ((c.get("items") if isinstance(c, dict) else []) or [])[:5]) + "</ul></div>"
            for i, c in enumerate(cols[:2]))
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="display:flex;gap:32px;margin-top:36px">{cards}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("timeline", "roadmap", "milestones"):
        items = spec.get("items") or spec.get("milestones") or []
        cards = "".join(
            f'<div style="flex:1;position:relative;padding:26px 18px 0;border-top:4px solid {p["accent"]}">'
            f'<div style="position:absolute;top:-12px;left:18px;width:20px;height:20px;'
            f'border-radius:50%;background:{p["accent"]};border:4px solid {p["bg"]}"></div>'
            f'<div style="font:700 18px "Inter";color:{p["accent"]}">'
            f'{_e((x.get("time") if isinstance(x, dict) else "") or "")}</div>'
            f'<div style="font-size:20px;font-weight:700;margin-top:8px">'
            f'{_e((x.get("title") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="font-size:15px;color:{p["muted"]};margin-top:8px;line-height:1.45">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for x in items[:5])
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="display:flex;gap:18px;margin-top:100px">{cards}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("process", "steps", "workflow"):
        items = spec.get("items") or []
        cards = "".join(
            f'<div style="flex:1;position:relative;background:{p["surface"]};'
            f'border:1px solid {p["line"]};padding:22px">'
            f'<div style="font:700 13px "Inter";color:{p["accent"]}">STEP {i:02d}</div>'
            f'<div style="font-size:19px;font-weight:700;margin-top:8px">'
            f'{_e((x.get("title") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="font-size:14px;color:{p["muted"]};margin-top:8px;line-height:1.45">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for i, x in enumerate(items[:5], 1))
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="display:flex;gap:16px;margin-top:70px;align-items:stretch">{cards}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("architecture", "layers", "stack"):
        layers = spec.get("layers") or spec.get("items") or []
        rows = "".join(
            f'<div style="display:flex;align-items:center;gap:20px;margin-bottom:14px">'
            f'<div style="width:170px;text-align:right;font-size:14px;color:{p["accent"]};font-weight:700">'
            f'{_e((x.get("label") if isinstance(x, dict) else "") or (x.get("title") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="flex:1;background:{p["surface"] if i % 2 else p["accent"]};'
            f'color:{p["ink"] if i % 2 else p["accent_on"] if "accent_on" in p else "#fff"};'
            f'border:1px solid {p["line"]};padding:16px 18px;font-size:17px">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for i, x in enumerate(layers[:5]))
        body = (f'<div class="slide"><h2>{_e(st)}</h2><div style="margin-top:36px">{rows}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("matrix", "grid", "capability_matrix"):
        items = spec.get("items") or []
        cells = "".join(
            f'<div style="flex:1;background:{p["surface"]};border:1px solid {p["line"]};padding:24px">'
            f'<div style="font-size:22px;font-weight:700;color:{p["accent"]}">'
            f'{_e((x.get("title") if isinstance(x, dict) else x) or "")}</div>'
            f'<div style="font-size:15px;color:{p["muted"]};margin-top:10px;line-height:1.45">'
            f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
            for x in items[:4])
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:36px">{cells}</div>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("table", "data"):
        table = spec.get("table") or {}
        cols = table.get("columns") or []
        rows = table.get("rows") or []
        head = "".join(f"<th>{_e(c)}</th>" for c in cols)
        body_rows = "".join("<tr>" + "".join(f"<td>{_e(c)}</td>" for c in r) + "</tr>" for r in rows[:8])
        body = (f'<div class="slide"><h2>{_e(st)}</h2><table style="width:100%;margin-top:30px;'
                f'border-collapse:collapse;font-size:18px"><thead><tr style="background:{p["accent"]};'
                f'color:#fff">{head}</tr></thead><tbody>{body_rows}</tbody></table>'
                f'{_chrome(idx, total, title, p)}</div>')

    elif layout in ("code", "terminal", "snippet"):
        code = str(spec.get("code") or "")
        lines = "\n".join(_e(x) for x in code.splitlines()[:16])
        body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                f'<div style="margin-top:26px;background:#0f172a;border-radius:14px;padding:22px 26px;'
                f'color:#e2e8f0;font:15px/1.55 "Consolas","JetBrains Mono",monospace;white-space:pre">'
                f'{lines}</div>{_chrome(idx, total, title, p)}</div>')
        return "<!doctype html><html><head><meta charset='utf-8'><style>" + css + \
               "</style></head><body>" + body + "</body></html>"

    elif layout in ("conclusion", "summary", "closing", "action", "statement", "quote"):
        statement = str(spec.get("statement") or spec.get("summary") or "")
        actions = spec.get("actions") or spec.get("bullets") or []
        acts = "".join(f'<li style="font-size:22px">{_e(x)}</li>' for x in actions[:4])
        body = (f'<div class="slide" style="display:flex;flex-direction:column;justify-content:center">'
                f'<div class="kicker">TAKEAWAY</div>'
                f'<h1 style="font-size:46px;margin-top:20px">{_e(st)}</h1>'
                f'<div style="font:400 26px/1.5 "{p["display"]}",serif;color:{p["ink"]};'
                f'margin-top:22px;max-width:1000px">{_e(statement)}</div>'
                f'<ul style="margin-top:26px">{acts}</ul>'
                f'{_chrome(idx, total, title, p)}</div>')

    else:  # content / cards / text
        lines = (spec.get("bullets") or spec.get("items") or spec.get("paragraphs")
                 or spec.get("text") or [])
        if isinstance(lines, str):
            lines = [x for x in lines.splitlines() if x.strip()]
        if spec.get("items"):
            cards = "".join(
                f'<div style="flex:1;background:{p["surface"]};border:1px solid {p["line"]};'
                f'border-top:6px solid {p["accent"]};padding:22px">'
                f'<div style="font-size:20px;font-weight:700">'
                f'{_e((x.get("title") if isinstance(x, dict) else x) or "")}</div>'
                f'<div style="font-size:15px;color:{p["muted"]};margin-top:10px;line-height:1.5">'
                f'{_e((x.get("desc") if isinstance(x, dict) else "") or "")}</div></div>'
                for x in lines[:4])
            body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                    f'<div style="display:flex;flex-wrap:wrap;gap:16px;margin-top:40px">{cards}</div>'
                    f'{_chrome(idx, total, title, p)}</div>')
        else:
            text_lines = [str(x) for x in lines[:8]]
            fs = _font_size(text_lines)
            two = len(text_lines) > 6
            lis = _bullets(text_lines, fs)
            body = (f'<div class="slide"><h2>{_e(st)}</h2>'
                    f'<div style="columns:{2 if two else 1};column-gap:56px;margin-top:30px">'
                    f'<ul style="margin:0;font-size:{fs}px">{lis}</ul></div>'
                    f'{_chrome(idx, total, title, p)}</div>')

    return ("<!doctype html><html><head><meta charset='utf-8'><style>" + css +
            "</style></head><body>" + body + "</body></html>")


def render_deck_images(deck: dict, theme: dict,
                       out_dir: Path,
                       edge: str | None = None) -> list[Path]:
    """把每一页渲染成 PNG，返回按页顺序的图片路径。"""
    edge = edge or find_edge()
    if not edge:
        raise RuntimeError("找不到 Microsoft Edge，无法启用高保真图片版")
    slides = list(deck.get("slides") or [])
    if not slides:
        raise RuntimeError("deck 没有页面")
    out_dir.mkdir(parents=True, exist_ok=True)
    images: list[Path] = []
    title = str(deck.get("title") or "")
    for i, spec in enumerate(slides, 1):
        if not isinstance(spec, dict):
            spec = {"layout": "content", "title": str(spec)}
        page = out_dir / f"slide_{i:03d}.html"
        png = out_dir / f"slide_{i:03d}.png"
        profile = out_dir / f".edge-profile-{i:03d}"
        profile.mkdir(parents=True, exist_ok=True)
        page.write_text(_slide_html(spec, theme, i, len(slides), title), encoding="utf-8")
        if png.exists():
            try:
                png.unlink()
            except OSError:
                pass

        def _shot() -> bool:
            cmd = [edge, "--headless=new", "--disable-gpu", "--no-sandbox",
                   "--no-first-run", "--disable-extensions",
                   "--disable-background-networking",
                   "--hide-scrollbars",
                   "--run-all-compositor-stages-before-draw",
                   "--virtual-time-budget=1500",
                   f"--user-data-dir={profile}",
                   f"--window-size={W},{H}",
                   f"--screenshot={png}", page.as_uri()]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True,
                                        encoding="utf-8", errors="replace")
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                return False
            except OSError:
                return False
            # Edge 在 Windows 上会先退出主进程、再由子进程异步写 PNG，
            # 所以不能 subprocess 返回就立刻判失败，要等文件真正落盘。
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if png.is_file() and png.stat().st_size > 2000:
                    return True
                time.sleep(0.2)
            return False

        if not _shot():
            # 偶尔第一次实例化/杀软扫描会吞掉截图，重试一次。
            time.sleep(0.5)
            if not _shot():
                raise RuntimeError(
                    f"第 {i} 页截图失败（Edge headless 没输出图片）：{page.name}")
        images.append(png)
    return images
