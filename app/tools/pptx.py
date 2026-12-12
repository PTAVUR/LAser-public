"""`create_pptx` tool: content-first deck authoring.

The old monolith is kept as `pptx_render.py` for low-level geometry.  This
module owns the *content contract*: no read_table summaries, no raw data
dumps, no step ids or internal column names in the finished deck.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..design_systems import get_design_system, list_design_systems

_AUTO_DESIGN_RULES = (
    (("天坛", "故宫", "历史", "传统文化", "文化遗产", "文化主题", "公园",
      "景点", "旅游", "博物馆", "古建", "人文"),
     "editorial",
     ("warm-editorial", "editorial", "publication", "storytelling",
      "elegant", "vintage", "premium", "refined")),
    (("科技", "产品", "发布", "软件", "ai", "智能", "未来", "互联网",
      "模型", "大模型", "deepseek", "算法", "智能体"),
     "dark-tech",
     ("agentic", "linear-app", "vercel", "futuristic", "modern", "neon",
      "claude", "openai", "stripe")),
    (("学术", "论文", "研究", "答辩", "课题", "实验"),
     "academic-paper",
     ("paper", "publication", "editorial", "notion", "professional",
      "elegant", "clean")),
    (("教学", "课程", "课件", "培训", "课堂"),
     "teaching-soft",
     ("notion", "duolingo", "friendly", "clean", "kami", "elegant",
      "spacious")),
    (("销售", "财务", "经营", "业绩", "数据", "报表", "复盘"),
     "business-clean",
     ("dashboard", "professional", "corporate", "enterprise",
      "trading-terminal", "clean", "stripe")),
    (("品牌", "视觉", "海报", "创意", "平面", "vi", "ui", "ux", "logo",
      "设计风格"),
     "editorial",
     ("figma", "bold", "brutalism", "colorful", "artistic", "expressive",
      "vibrant", "creative")),
)

_DEFAULT_OD = ("minimal", "clean", "simple", "modern", "notion", "elegant",
               "flat", "mono")
_OD_CACHE: tuple[str, dict[str, str]] | None = None


def _hash_pick(seed: str, items) -> str:
    import hashlib

    items = [str(x) for x in items if str(x)]
    if not items:
        return ""
    digest = hashlib.sha256(str(seed or "").encode("utf-8", "replace")).digest()
    return items[int.from_bytes(digest[:4], "big") % len(items)]


_STYLE_HINTS = {
    "academic-paper": ("学术", "论文", "答辩", "纸感", "academic"),
    "swiss-grid": ("瑞士", "网格", "极简", "swiss"),
    "dark-tech": ("深色", "暗色", "科技风", "dark"),
    "editorial": ("杂志", "编辑风", "editorial"),
    "business-clean": ("商务", "简洁商务", "business"),
    "teaching-soft": ("教学", "课件风", "teaching"),
}


def _style_requested(task: str, raw: str) -> bool:
    """用户有没有明确点名这套内置风格（而不是模型自己填的默认值）。"""
    low = str(task or "").lower()
    key = str(raw or "").strip().lower()
    hints = _STYLE_HINTS.get(key, ())
    return bool((key and key in low) or any(h in low for h in hints))


def _od_index() -> dict[str, str]:
    """OpenDesign 安装目录里的自带设计系统：id → DESIGN.md URI。"""
    global _OD_CACHE
    from ..config import CONFIG
    from ..opendesign import _builtin_design_resources

    home = str(getattr(CONFIG, "opendesign_home", "") or "")
    if _OD_CACHE is not None and _OD_CACHE[0] == home:
        return _OD_CACHE[1]
    index: dict[str, str] = {}
    try:
        for item in _builtin_design_resources():
            uri = str(item.get("uri") or "")
            parts = uri.split("/")
            if len(parts) >= 4 and parts[3] and uri.endswith("DESIGN.md"):
                index.setdefault(parts[3], uri)
    except Exception:  # noqa: BLE001
        index = {}
    _OD_CACHE = (home, index)
    return index


def _pick_od(seed: str, candidates) -> str:
    """在同类候选里按内容指纹轮换；没有安装目录时返回首选 id 供上层判断。"""
    available = _od_index()
    usable = [c for c in candidates if c in available]
    return _hash_pick(seed, usable or list(candidates))


def _auto_design(text: str) -> tuple[str, str]:
    """没指定/写错设计系统时，按主题选一套本地兜底 + OpenDesign 自带系统。

    返回的第二个值是**候选里的一个**；是否真的可读由 `_prepare_design`
    再判断（OpenDesign 没连接时不能把 URI 塞给下游）。
    """
    low = str(text or "").lower()
    for words, local, od in _AUTO_DESIGN_RULES:
        hit = next((w for w in words if w in low), "")
        if hit:
            # 用命中的主题词做种子，而不是整段正文：同一主题无论内容长短
            # 都应落到同一套设计系统（短内容曾选到 premium、完整内容选到
            # warm-editorial，视觉风格会莫名漂移）。
            return local, _pick_od(f"{local}|{hit}", od)
    return "minimal", _pick_od(str(text or "")[:200], _DEFAULT_OD)


def _opendesign_uri(name: str) -> str:
    """只有安装目录里真有这份 DESIGN.md 才返回 URI，避免自动选到不存在的资源。"""
    name = str(name or "").strip()
    if not name:
        return ""
    return _od_index().get(name, "")


def _prepare_design(raw_design: str, text: str, opendesign_uri: str,
                    notes: list[str]) -> tuple[str, str]:
    """把空值/default 换成真实可用的主题；显式写错的 id 仍然报错。

    PPT/设计类内容默认走 OpenDesign：安装目录里有同类设计系统就取它，
    DESIGN.md 由下游读取；只有没连接、或资源读不出来时才退回内置主题。
    """
    raw = str(raw_design or "").strip()
    explicit = bool(str(opendesign_uri or "").strip())
    auto_aliases = {"", "auto", "default", "none", "classic", "无", "自动"}
    valid = False
    if raw:
        try:
            valid = get_design_system(raw) is not None
        except ValueError:
            valid = False
    if valid:
        # 用户显式点了内置系统：尊重选择，不强行换成 OpenDesign。
        return raw, opendesign_uri
    od_uri = _opendesign_uri(raw) if raw and raw.lower() not in auto_aliases else ""
    if od_uri:
        local, _od = _auto_design(text)
        notes.append(f"{raw} 是 OpenDesign 设计系统，已用本地 {local} 兜底并读取 DESIGN.md")
        return local, (opendesign_uri or od_uri)
    if raw.lower() not in auto_aliases:
        # 显式写了不存在的 id：保持原有契约，让调用方看到 BAD_ARGS，
        # 不要静默换成另一套风格。
        return raw, opendesign_uri
    local, od = _auto_design(text)
    if explicit:
        notes.append(f"已使用指定的 OpenDesign 设计系统，本地 {local} 作排版兜底")
        return local, opendesign_uri
    auto_uri = _opendesign_uri(od)
    if auto_uri:
        notes.append(f"默认使用 OpenDesign 设计系统 {od}（本地 {local} 仅作排版兜底）")
        return local, auto_uri
    notes.append(f"OpenDesign 未连接或不可读，使用内置设计系统 {local}")
    return local, ""


from ..output_layout import OutputNameError, output_path, safe_stem
from ..ppt.content import DeckContentError, build_deck
from ..ppt.schema import canonical_layout, clean_text
from ..ppt.edit import edit_deck
from ..ppt.qa import layout_score, visual_audit
from ..ppt.reference import analyze_reference
from ..ppt.style import opendesign_profile, resolve_style
from ..ppt.util import pick_scenario as _pick_scenario
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from .pptx_render import (  # noqa: F401 — re-exported for compatibility/tests
    SCENARIOS,
    _build,
    _clear_slides,
    _design_checks,
    _normalize_pptx_markdown,
    _size,
    _theme,
    pick_cover_variant,
)


class PptxArgs(BaseModel):
    title: str = Field(default="", description="演示文稿标题")
    subtitle: str = Field(default="", description="封面副标题，可留空")
    audience: str = Field(default="", description="给谁看，例如“管理层/客户/学生”")
    objective: str = Field(default="", description="这份 PPT 要让对方做什么判断")
    story: list[str] = Field(
        default_factory=list,
        description="可选：3-6 条故事线/结论，按顺序；每页再展开成判断句标题",
    )
    content: str = Field(
        default="",
        description=(
            "正文：每页一个判断句标题 + 3-5 条具体事实/数据/案例。"
            "`#` 章节、`##` 小节、`-` 要点；不要把执行日志、"
            "read_table 摘要、原始明细或搜索结果直接粘进来。"
        ),
    )
    from_step: str | list[str] = Field(
        default="",
        description=(
            "引用已完成的步骤，例如 s2 或 s2,s3（也接受字符串数组）。"
            "聚合步骤会转成 KPI/图表；read_table/read_text 的摘要和原始明细"
            "不会直接上页；web_search 只作资料，不能直接当正文。"
        ),
    )
    tables: list[str] | str = Field(
        default_factory=list,
        description="引用聚合步骤；可给数组或单个步骤 id。原始明细不会直接上页",
    )
    slides: list[dict] | None = Field(
        default=None,
        description=(
            "可选：等价于 spec.slides，方便模型直接给页面数组；"
            "每页 layout/title/bullets/items/kpis/chart/table"
        ),
    )
    filename: str = Field(default="", description="输出文件名，留空按标题生成")
    template: str = Field(
        default="",
        description="可选：现有 .pptx/.potx 模板，套用母版和版式",
    )
    reference_deck: str = Field(
        default="",
        description=(
            "可选：参考 .pptx 路径，提取字体/主色/画布比例，"
            "以及页面角色、密度、每页要点数、章节页和版式偏好"
        ),
    )
    opendesign_uri: str = Field(
        default="",
        description=(
            "可选：指定 OpenDesign DESIGN.md URI（例如 "
            "od://design-systems/agentic/DESIGN.md）；留空时若已连接 "
            "OpenDesign，会按内容自动选一套，读不到才回退内置主题"
        ),
    )
    design_system: str = Field(
        default="",
        description=(
            "可选：固定用内置设计系统（academic-paper / swiss-grid / "
            "dark-tech / editorial / business-clean / teaching-soft）；"
            "留空默认优先 OpenDesign，未连接时按主题自动选内置系统"
        ),
    )
    theme: dict | None = Field(default=None, description="可选主题覆盖")
    render_mode: str = Field(
        default="auto",
        description=(
            "渲染方式：auto=默认原生可编辑 PPTX；只有任务明确要求“图片版/"
            "截图版/高保真”才用 HTML 图片版；editable=强制原生可编辑；"
            "image=强制高保真图片版"
        ),
    )
    spec: dict | str | list | None = Field(
        default=None,
        description=(
            "设计模式 DeckSpec：slides 每页 layout/title/bullets/items/"
            "kpis/chart/table；也兼容旧 pages/type。cover/hero 可加 "
            "variant=swiss/minimal/editorial。每页 title 写判断句，"
            "正文写具体事实、数据或案例。"
        ),
    )


class _ImageDone(Exception):
    """图片版已在 native 分支之前保存完成，跳过原生渲染。"""


def _wants_detail(task: str) -> bool:
    low = str(task or "").lower()
    return any(k in low for k in ("详细", "详尽", "深入", "丰富", "具体", "展开",
                                  "多一点", "细致", "完整"))


def _source_text(ctx: ToolContext, content: str, from_step: str,
                 tables: list[str] | None) -> str:
    """扩写 Agent 能看到的素材：正文 + 引用步骤的摘要/表格/文本。"""
    parts = [str(content or "").strip()]
    ids: list[str] = []
    for raw in str(from_step or "").replace("，", ",").split(","):
        if raw.strip():
            ids.append(raw.strip())
    ids.extend(str(t) for t in (tables or []) if str(t).strip())
    seen: set[str] = set()
    for sid in ids:
        if sid in seen:
            continue
        seen.add(sid)
        res = (getattr(ctx, "step_results", {}) or {}).get(sid)
        if res is None:
            continue
        if getattr(res, "summary", ""):
            parts.append(f"### {sid}\n{res.summary}")
        data = getattr(res, "data", None)
        if isinstance(data, dict):
            for key in ("text", "table", "rows", "columns"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val[:3000])
                elif isinstance(val, (list, tuple)) and val:
                    parts.append(f"### {sid} {key}\n" + "\n".join(
                        str(x) for x in val[:40])[:3000])
    return "\n\n".join(x for x in parts if x)[:9000]


def _merge_expanded_spec(original: dict, expanded: dict) -> dict:
    """保留显式原稿，只把扩写页补进来/并进同名页。"""
    base = [dict(x) for x in (original.get("slides") or []) if isinstance(x, dict)]
    extra = [dict(x) for x in (expanded.get("slides") or []) if isinstance(x, dict)]
    if not base:
        return expanded
    non_content = {"cover", "title", "hero", "opening", "agenda", "catalog",
                   "toc", "contents", "section", "divider", "conclusion",
                   "summary", "closing", "statement"}
    content = {str(s.get("title") or "").strip(): s for s in base
               if str(s.get("layout") or "content").lower() not in non_content}
    seen = {str(s.get("title") or "").strip() for s in base}
    additions: list[dict] = []
    has_cover = any(str(s.get("layout") or "").lower()
                    in ("cover", "title", "hero", "opening") for s in base)
    for page in extra:
        title = str(page.get("title") or "").strip()
        layout = str(page.get("layout") or "content").lower()
        if layout in ("cover", "title", "hero", "opening"):
            if not has_cover:
                base.insert(0, page)
                has_cover = True
            continue
        target = content.get(title)
        if target is not None:
            for key in ("bullets", "items"):
                vals = list(target.get(key) or [])
                for value in list(page.get(key) or []):
                    if value not in vals:
                        vals.append(value)
                if vals:
                    target[key] = vals
            if (str(target.get("layout") or "") == "cards"
                    and (page.get("bullets") or len(target.get("items") or []) > 4)):
                text = [
                    f"{clean_text(x.get('title'))}：{clean_text(x.get('desc'))}"
                    if isinstance(x, dict) and clean_text(x.get("desc"))
                    else str(x) for x in (target.get("items") or [])
                ]
                text.extend(str(x) for x in (page.get("bullets") or []))
                target["bullets"] = [x for x in text if x]
                target["layout"] = "content"
                target.pop("items", None)
            continue
        if layout in ("agenda", "catalog", "toc", "contents", "conclusion",
                      "summary", "closing", "statement") and title in seen:
            continue
        if title and title in seen:
            continue
        additions.append(page)
        seen.add(title)
    if additions:
        insert_at = len(base)
        for i, page in enumerate(base):
            if str(page.get("layout") or "").lower() in (
                    "conclusion", "summary", "closing", "statement"):
                insert_at = i
                break
        base[insert_at:insert_at] = additions
    return {**original, "slides": base}


def _spec_is_thin(spec: Any) -> bool:
    """显式 slides 只有封面/目录/结论或正文页太少时，仍值得二次扩写。"""
    if not isinstance(spec, dict):
        return False
    slides = [s for s in (spec.get("slides") or []) if isinstance(s, dict)]
    if not slides:
        return False
    non_body = {"cover", "title", "hero", "opening", "agenda", "catalog",
                "toc", "contents", "section", "divider", "conclusion",
                "summary", "closing"}
    body = [s for s in slides
            if str(s.get("layout") or s.get("type") or "content").lower()
            not in non_body]
    return len(slides) < 8 or len(body) < 6


def _expand_with_model(ctx: ToolContext, *, title: str, task: str,
                       source: str) -> tuple[dict | None, list[str]]:
    """两次调用：先出关系大纲，再逐页补事实/数据。失败返回 None，走原内容。"""
    llm = getattr(ctx, "llm", None)
    if llm is None or not source.strip():
        return None, []
    notes: list[str] = []
    detail = _wants_detail(task)
    n_hint = "12-16" if detail else "8-12"
    outline_system = (
        "你是资深演示文稿策划。先只做“关系大纲”，不要写正文。"
        '输出 JSON：{"outline":[{"title":"判断句标题","role":"cover|section|'
        'content|timeline|process|architecture|comparison|kpi|matrix|quote",'
        '"relation":"这一页与上一页的关系（承接/对比/展开/转折）",'
        '"points":["这一页要放什么，不写具体正文"]}]}。'
        f"页数 {n_hint} 页，按问题—证据—结论—行动组织；每个要点必须能落到事实、"
        "数字、案例或步骤，禁止空话。"
    )
    outline_user = f"主题：{title}\n任务：{task}\n素材：\n{source}"
    try:
        data = llm.chat_json(outline_system, outline_user, max_tokens=1800,
                             timeout=45)
        outline = data.get("outline") if isinstance(data, dict) else None
        if not isinstance(outline, list) or not outline:
            return None, notes
        notes.append(f"已生成关系大纲（{len(outline)} 页）")
    except Exception as e:  # noqa: BLE001
        notes.append(f"关系大纲生成失败：{type(e).__name__}")
        return None, notes

    fill_system = (
        "你是演示文稿作者。根据大纲和素材写每页正文，输出 JSON："
        '{"slides":[{"layout":"cover|agenda|section|content|cards|kpi|chart|'
        'comparison|timeline|process|architecture|matrix|quote|table|code",'
        '"title":"判断句标题","bullets":["3-5 条具体事实/数据/案例"],'
        '"insight":"一句话结论（可选）","items":[...可选],"code":"仅技术代码页"}]}。'
        "硬规则：只能使用素材中的事实和数字，缺数据写 [待补] 不得编造；"
        "timeline 必须给 items:[{time,title,desc}]；comparison 必须给 "
        "columns:[{title,items:[{title,desc}]}]；kpi 的 value 必须是数字；"
        "缺字段/缺数字就改用 content 或 cards，不要留空的关系版式；"
        "正文不要出现代码块、summary、quality、error_code、warnings、notes、"
        "步骤 id 或工具名；技术代码只放在 layout=code 的独立页；"
        "历史用 timeline，步骤用 process，层级用 architecture，对比用 comparison，"
        "指标用 kpi，四象限用 matrix，其余 3-4 条用 cards、5 条以上用 content。"
    )
    fill_user = ("大纲：\n" + json.dumps(outline, ensure_ascii=False)[:4000]
                 + "\n\n素材：\n" + source)
    try:
        data2 = llm.chat_json(fill_system, fill_user, max_tokens=3600,
                              timeout=75)
        slides = data2.get("slides") if isinstance(data2, dict) else None
        if not isinstance(slides, list) or not slides:
            return None, notes
        notes.append(f"内容二次扩写完成（{len(slides)} 页）")
        return {"slides": slides}, notes
    except Exception as e:  # noqa: BLE001
        notes.append(f"内容扩写失败：{type(e).__name__}")
        return None, notes


def _use_image(ctx: ToolContext, deck: dict, template: str,
               mode: str) -> bool:
    mode = str(mode or "auto").strip().lower()
    if mode in ("editable", "native", "pptx", "可编辑"):
        return False
    if mode in ("image", "html", "高保真", "图片"):
        return True
    if str(template or "").strip():
        return False          # 模板模式要保留模板占位符/母版
    if bool(getattr(getattr(ctx, "cfg", None), "mock", False)):
        return False
    if not str(getattr(ctx, "task", "") or "").strip():
        return False          # 程序化/测试调用保持原生，便于逐字编辑
    low = str(getattr(ctx, "task", "") or "").lower()
    # 先处理否定句，再按明确导出意图判断，避免“不要图片版，要可编辑”被
    # 图片关键词先命中。
    if any(k in low for k in ("不要图片版", "不用图片版", "别用图片版",
                              "不要高保真", "不用高保真", "别用高保真")):
        return False
    if any(k in low for k in ("不要可编辑", "不用可编辑", "别做成可编辑",
                              "不可编辑")):
        return True
    if any(k in low for k in ("可编辑", "能编辑", "editable", "逐字改")):
        return False
    if any(k in low for k in ("图片版", "高保真", "html 版", "html版",
                              "截图版")):
        return True
    return False


def _build_image_pptx(deck: dict, theme: dict, out: Path, tmp: Path,
                      notes: list[str]) -> int:
    """HTML 逐页截图 → 全幅图片 PPTX。视觉稳定，文字不会溢进边框。"""
    from pptx import Presentation
    from pptx.util import Inches

    from ..ppt.html_deck import render_deck_images

    slides = list(deck.get("slides") or [])
    size = deck.get("size") if isinstance(deck.get("size"), dict) else {}
    width_in = float(size.get("width") or 13.333)
    height_in = float(size.get("height") or 7.5)
    with tempfile.TemporaryDirectory(prefix="laser-html-deck-") as td:
        images = render_deck_images(deck, theme, Path(td))
        prs = Presentation()
        prs.slide_width = Inches(width_in)
        prs.slide_height = Inches(height_in)
        blank = prs.slide_layouts[6]
        for idx, (spec, png) in enumerate(zip(slides, images), 1):
            slide = prs.slides.add_slide(blank)
            slide.shapes.add_picture(str(png), 0, 0,
                                     width=prs.slide_width,
                                     height=prs.slide_height)
            page = spec if isinstance(spec, dict) else {}
            note = str(page.get("title") or "")
            extra = page.get("insight") or page.get("statement") or ""
            bullets = page.get("bullets") or []
            body = "\n".join(str(x) for x in bullets[:6]) if isinstance(bullets, list) else ""
            note = "\n".join(x for x in (note, str(extra), body) if x)
            if note:
                slide.notes_slide.notes_text_frame.text = note[:2000]
        prs.save(str(tmp))
    notes.append("已用 HTML 高保真图片版渲染（需要逐字编辑可指定 render_mode=editable）")
    return len(slides)


def _create_pptx(ctx: ToolContext, title: str = "", subtitle: str = "",
                 content: str = "", from_step: str | list[str] = "",
                 tables: list[str] | str | None = None,
                 filename: str = "", template: str = "",
                 theme: dict | None = None, design_system: str = "",
                 spec: dict | str | list | None = None,
                 slides: list[dict] | None = None, render_mode: str = "auto",
                 audience: str = "", objective: str = "",
                 story: list[str] | None = None,
                 reference_deck: str = "",
                 opendesign_uri: str = "") -> ToolResult:
    if isinstance(from_step, (list, tuple)):
        from_step = ",".join(str(x) for x in from_step if str(x).strip())
    mode_norm = str(render_mode or "auto").strip().lower()
    if mode_norm not in ("auto", "editable", "native", "pptx", "image",
                         "html", "高保真", "图片", "可编辑"):
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error="render_mode 只能是 auto/editable/image；"
                  "图片版用 render_mode=image，普通可编辑用 auto/editable。")
    if (str(template or "").strip()
            and mode_norm in ("image", "html", "高保真", "图片")):
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error="template 与图片版不能同时使用：模板需要保留母版/占位符；"
                  "请改用 render_mode=editable 或不传 template。")
    if isinstance(tables, str):
        tables = [tables] if tables.strip() else []
    # 互斥判断必须在归一化之前：`slides` 会被转成 spec，转完再比就永远“两个都给了”。
    had_spec = bool(spec)
    if slides and had_spec:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error="slides 和 spec 只能给一个：spec 已经包含 slides，两个同时给会丢失其中一个。",
        )
    if slides:
        spec = {"slides": slides}
    elif isinstance(spec, list):
        spec = {"slides": spec}
    pre_notes: list[str] = []
    layout_prefs: dict = {}
    ref_path = str(reference_deck or "").strip()
    ref_data: tuple[dict, dict] | None = None
    if ref_path:
        try:
            ref_path = str(ctx.sandbox.resolve(ref_path, must_exist=True))
            ref_raw = analyze_reference(ref_path)
            ref_data = (
                ref_raw.get("tokens") or {},
                {**(ref_raw.get("meta") or {}),
                 "layout": ref_raw.get("layout") or {},
                 "role_counts": ref_raw.get("role_counts") or {}},
            )
            layout_prefs.update(ref_raw.get("layout") or {})
            pre_notes.append("已分析参考稿页面角色、密度和版式")
        except (SandboxError, OSError) as e:
            return ToolResult(ok=False, error_code="BAD_ARGS",
                              error=f"参考稿读不到：{e}")
        except Exception as e:  # noqa: BLE001
            pre_notes.append(f"参考稿分析失败：{type(e).__name__}: {e}")
    # 自动模式先把 OpenDesign 设计系统定下来（只读安装目录自带资源，不发网络请求），
    # 这样它的密度/要点数/章节页规则能参与排版；显式给 design_system/uri 时保持原流程。
    # 不能只在 content 非空时才选：显式 slides 的标题同样是主题线索，否则
    # OpenDesign 只能等 deck 建完才被套用，密度/版式规则实际没参与内容构建。
    design_hint = "\n".join(
        x for x in (
            title, subtitle, str(content or "")[:800],
            str(getattr(ctx, "task", "") or ""),
            " ".join(
                str(s.get("title") or "") + " " + str(s.get("section") or "")
                for s in (spec.get("slides") or [])[:16]
                if isinstance(s, dict)
            ) if isinstance(spec, dict) else "",
        ) if str(x or "").strip())
    requested_design = str(design_system or "").strip().lower()
    design_is_auto = requested_design in ("", "auto", "default", "none",
                                         "classic", "无", "自动")
    pre_auto: tuple[str, str] = ("", "")
    spec_design = ""
    if isinstance(spec, dict) and not slides:
        spec_design = str(spec.get("design_system") or spec.get("design") or "")
    if (design_is_auto and not opendesign_uri
            and not (spec_design.strip() and spec_design.strip().lower()
                     not in ("auto", "default", "none"))):
        pre_auto = _prepare_design("", design_hint, "", pre_notes)
        if pre_auto[1]:
            opendesign_uri = pre_auto[1]

    od_data: tuple[dict, dict] | None = None
    if opendesign_uri:
        try:
            od_tokens, od_meta = opendesign_profile(opendesign_uri)
            od_data = (od_tokens, od_meta)
            layout_prefs.update(od_meta.get("layout") or {})
            pre_notes.append("已读取 OpenDesign 布局/密度规则")
        except Exception as e:  # noqa: BLE001
            pre_notes.append(f"OpenDesign 读取失败：{type(e).__name__}: {e}")

    try:
        # 内容二次扩写：模型一次写完常常只有 5-6 页、每页 3 条。先出关系大纲，
        # 再按素材补事实/数据，生成结构化 slides 后再进入渲染。
        # 显式 slides 也不能只看页数：5 页正文 + 薄素材仍然是“空壳完整”，
        # 只要素材够厚就补成 8-12 页，并保留原主题/封面。
        llm = getattr(ctx, "llm", None)
        task_text = str(getattr(ctx, "task", "") or "")
        if (llm is not None
                and not bool(getattr(getattr(ctx, "cfg", None), "mock", False))
                and task_text.strip()):
            source = _source_text(ctx, content, str(from_step or ""), tables)
            thin_spec = bool(spec) and _spec_is_thin(spec)
            want = ((not had_spec and not slides)
                    or (thin_spec and len(source) >= 400))
            if want and (_wants_detail(task_text) or thin_spec
                         or len(str(content or "")) < 1200
                         or str(from_step or "").strip()):
                expanded, exp_notes = _expand_with_model(
                    ctx, title=title or "演示文稿",
                    task=task_text, source=source)
                pre_notes.extend(exp_notes)
                if expanded:
                    if thin_spec and isinstance(spec, dict):
                        spec = _merge_expanded_spec(spec, expanded)
                        pre_notes.append("显式 slides 偏薄，已补页并保留原封面/显式页")
                    else:
                        spec = expanded
                        if thin_spec:
                            pre_notes.append("显式 slides 偏薄，已用二次扩写补事实/数据")
                    content = ""
        deck, build_notes = build_deck(
            ctx, title=title, subtitle=subtitle, content=content,
            from_step=from_step, tables=tables, spec=spec,
            audience=audience, objective=objective, story=story,
            layout_prefs=layout_prefs,
        )
    except DeckContentError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)
    notes = pre_notes + build_notes

    if not str(title or "").strip():
        title = str(deck.get("title") or "演示文稿")
    title = " ".join(str(title).split())
    default_name = safe_stem(title, "演示文稿", 24) + ".pptx"

    raw_design = "" if design_is_auto else design_system
    if not str(raw_design or "").strip():
        raw_design = deck.get("design_system") or ""
        if isinstance(raw_design, dict):
            raw_design = raw_design.get("system") or raw_design.get("id") or ""
    if design_is_auto and pre_auto[0]:
        raw_design = pre_auto[0]
    # 模型/自动模式常常为了“保险”把 design_system 填成内置 id；只有这种
    # 非用户显式指定的值才允许丢掉。用户明确传 design_system 时永远尊重。
    if (design_is_auto and str(raw_design or "").strip() and _od_index()
            and str(ctx.task or "").strip()
            and not _style_requested(str(ctx.task or ""), str(raw_design))):
        try:
            if get_design_system(str(raw_design)) is not None:
                notes.append(f"忽略模型自填的内置设计系统 {raw_design}，改走 OpenDesign 自动匹配")
                raw_design = ""
        except ValueError:
            pass
    raw_design, opendesign_uri = _prepare_design(
        str(raw_design or ""),
        title + "\n" + str(deck.get("_summary_text") or ""),
        str(opendesign_uri or ""),
        notes,
    )
    try:
        style_tokens, style_meta, style_notes = resolve_style(
            str(raw_design or ""), theme,
            reference_deck=ref_path,
            opendesign_uri=opendesign_uri,
            reference_data=ref_data,
            opendesign_data=od_data,
            seed=title + "\n" + str(deck.get("_summary_text") or ""),
        )
    except ValueError as e:
        return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))
    notes.extend(style_notes)

    scenario = str(deck.get("scenario") or "").strip().lower()
    if scenario in ("", "auto"):
        scenario = _pick_scenario(title + "\n" + str(deck.get("_summary_text") or ""))
    base_theme = SCENARIOS.get(scenario, {})
    theme_merged = _theme({**base_theme, **style_tokens,
                           **(deck.get("theme") or {})})
    theme_merged["cover_variant"] = pick_cover_variant(
        seed=title + "\n" + str(deck.get("_summary_text") or ""),
        requested=str(theme_merged.get("cover_variant")
                      or (deck.get("theme") or {}).get("cover_variant") or ""),
        style=str(theme_merged.get("cover_style") or ""),
    )
    if style_tokens.get("size") and not deck.get("size"):
        deck["size"] = style_tokens["size"]

    try:
        out = output_path(ctx, filename or default_name, suffix=".pptx", claim=True)
    except (OutputNameError, SandboxError) as e:
        return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                          error=str(e))

    prs = None
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    image_mode = _use_image(ctx, deck, template, render_mode)
    total = 0
    if image_mode:
        try:
            total = _build_image_pptx(deck, theme_merged, out, tmp, notes)
            os.replace(tmp, out)
        except Exception as e:  # noqa: BLE001
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if str(render_mode or "").strip().lower() in (
                    "image", "html", "高保真", "图片"):
                return ToolResult(ok=False, error_code="EXPORT_FAILED",
                                  error=f"高保真图片版渲染失败：{type(e).__name__}: {e}")
            notes.append(f"图片版渲染失败，已回退原生 PPTX：{type(e).__name__}")
            image_mode = False
    try:
        if image_mode:
            raise _ImageDone()
        from pptx import Presentation

        from ..ppt.layout_audit import audit_presentation, repair_pages

        template_path = None
        if str(template or "").strip():
            template_path = ctx.sandbox.resolve(template, must_exist=True)
            if template_path.suffix.lower() not in (".pptx", ".potx", ".pptm"):
                raise ValueError("template 必须是 .pptx / .potx 文件")

        def _make_prs():
            if template_path:
                prs = Presentation(str(template_path))
                if not deck.get("keep_template_slides", False):
                    _clear_slides(prs)
            else:
                prs = Presentation()
            prs._laser_ctx = ctx
            _size(prs, deck.get("size"), bool(template_path))
            built_total = _build(prs, deck, theme_merged, bool(template_path))
            if built_total == 0:
                raise ValueError("slides 为空")
            return prs

        prs = _make_prs()
        # 保存前做一次几何体检：文字装不下/出界时先自动降级或拆页，再把
        # 问题页信息写进 notes。真正的像素检查仍交给 visual_audit。
        issues = audit_presentation(prs).get("issues") or []
        if issues:
            deck, repair_notes = repair_pages(deck, issues)
            if repair_notes:
                notes.extend(repair_notes)
                prs = _make_prs()
                issues2 = audit_presentation(prs).get("issues") or []
                if issues2:
                    notes.append(
                        f"修复后仍有 {len(issues2)} 处溢出；已保留内容，建议人工微调")
        prs.save(str(tmp))
        os.replace(tmp, out)
    except _ImageDone:
        pass
    except PermissionError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        return ToolResult(ok=False, error_code="FILE_LOCKED",
                          error=f"{out.name} 正被 PowerPoint 占用，先关闭再试")
    except Exception as e:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(e, ValueError):
            return ToolResult(ok=False, error_code="BAD_CONTENT",
                              error=f"PPT 内容不合法：{e}")
        return ToolResult(ok=False, error_code="EXPORT_FAILED",
                          error=f"生成 PPT 失败：{type(e).__name__}: {e}")

    size = out.stat().st_size
    if size <= 0:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        return ToolResult(ok=False, error_code="EXPORT_FAILED",
                          error="生成的 PPT 是 0 字节，已清理，未登记为成品")
    count = total if image_mode else len(prs.slides)
    if image_mode:
        quality = {"score": None, "checks": ["图片版未做几何体检"], "pages": count}
    else:
        quality = _design_checks(prs, deck, theme_merged)
    quality["diversity"] = layout_score(deck)
    # 设计/QA 是“给人看的建议”，不是“结果不可信”。放进 warnings 会触发
    # 执行器重规划，反复生成 _2/_3，却没有真正修掉版式问题。
    advisories = list(deck.get("_qa_warnings") or [])
    advisories.extend(quality.get("checks") or [])
    if quality.get("checks"):
        notes.append("设计检查：" + "；".join(quality["checks"][:3]))

    visual = visual_audit(out, count)
    if not visual.get("ok"):
        notes.append("预览检查：" + str(visual.get("error") or "无法渲染"))
    elif visual.get("issues"):
        advisories.extend(visual["issues"])
        notes.extend("预览检查：" + str(x) for x in visual["issues"][:3])

    score = quality.get("score")
    quality_text = (f"内容/设计检查 {score} 分" if score is not None
                    else "图片版（不可逐字编辑，未做几何体检）")
    summary = (f"生成 {out.name}（{count} 页，{size // 1024 or 1} KB，"
               f"{quality_text}）")
    preview = str(deck.get("_summary_text") or "").strip()
    if preview:
        summary += f"；页面：{preview[:120]}"
    return ToolResult(
        ok=True,
        data={
            "artifact": out.name,
            "path": ctx.sandbox.rel(out),
            "slides": count,
            "bytes": size,
            "tables": sum(1 for s in deck.get("slides") or []
                          if canonical_layout(s.get("layout")) in ("table", "data")),
            "designed": bool(spec) or bool(raw_design),
            "scenario": scenario,
            "design_system": style_meta or {"id": raw_design or "auto"},
            "design_source": ("opendesign"
                              if (opendesign_uri and style_meta.get("opendesign"))
                              else "internal"),
            "cover_variant": ("" if template_path
                              else theme_merged.get("cover_variant", "")),
            "render_mode": "image" if image_mode else "editable",
            "opendesign_uri": opendesign_uri,
            "quality": quality,
            "qa": {"errors": [], "warnings": advisories[:12]},
        },
        summary=summary,
        # 成功落盘的 deck 不因设计建议触发 replan；真错误在 build_deck 前已抛出。
        warnings=[],
        notes=notes,
        artifacts=[ctx.sandbox.rel(out)],
    )


class EditPptxArgs(BaseModel):
    path: str = Field(description="要编辑的 .pptx 路径")
    edits: list[dict] = Field(
        default_factory=list,
        description=(
            "逐页编辑：每项 {slide: 1-based 页码（也接受 page/index）, "
            "title?: str, bullets?: [str], text?: str, notes?: str}；"
            "只改给出的字段"
        ),
    )
    output: str = Field(
        default="",
        description=(
            "输出文件名；留空生成 原名_edited.pptx。"
            "与 path 相同表示原地覆盖（会先留版本备份）"
        ),
    )


def _edit_pptx(ctx: ToolContext, path: str = "",
               edits: list[dict] | None = None,
               output: str = "") -> ToolResult:
    if not str(path or "").strip():
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="path 不能为空")
    if not edits:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="edits 不能为空：至少给一页要改的 title/bullets/text")
    try:
        source = ctx.sandbox.resolve(path, must_exist=True)
    except (SandboxError, OSError) as e:
        return ToolResult(ok=False, error_code="NOT_FOUND", error=str(e))
    if source.suffix.lower() != ".pptx":
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="edit_pptx 只支持 .pptx；.pptm 请先另存为 .pptx，避免丢宏")
    default_name = source.stem + "_edited.pptx"
    requested_name = output or default_name
    try:
        requested = output_path(ctx, requested_name, suffix=".pptx",
                                claim=False)
    except (OutputNameError, SandboxError) as e:
        return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                          error=str(e))
    in_place = requested.resolve() == source.resolve()

    def _cleanup(path: Path) -> None:
        # 失败路径上无条件删：非 0 字节的半截 pptx 同样是坏产物。
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass

    if in_place:
        out = requested
        tmp = out.with_name(
            f".{out.stem}.edit-{os.getpid()}-{time.time_ns()}.pptx")
        try:
            info = edit_deck(source, tmp, edits)
            os.replace(tmp, out)          # 同目录原子替换，失败不碰原文件
        except FileNotFoundError as e:
            _cleanup(tmp)
            return ToolResult(ok=False, error_code="NOT_FOUND", error=str(e))
        except ValueError as e:
            _cleanup(tmp)
            return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))
        except PermissionError:
            _cleanup(tmp)
            return ToolResult(ok=False, error_code="FILE_LOCKED",
                              error=f"{out.name} 正被 PowerPoint 占用，先关闭再试")
        except Exception as e:  # noqa: BLE001
            _cleanup(tmp)
            return ToolResult(ok=False, error_code="EXPORT_FAILED",
                              error=f"编辑 PPT 失败：{type(e).__name__}: {e}")
        info["output"] = str(out)
        info["in_place"] = True
    else:
        try:
            out = output_path(ctx, requested_name, suffix=".pptx", claim=True)
        except (OutputNameError, SandboxError) as e:
            return ToolResult(ok=False, error_code=getattr(e, "code", "BAD_ARGS"),
                              error=str(e))
        tmp_out = out.with_name(f".{out.name}.{os.getpid()}.tmp")
        try:
            info = edit_deck(source, tmp_out, edits)
            os.replace(tmp_out, out)
        except FileNotFoundError as e:
            _cleanup(tmp_out)
            _cleanup(out)
            return ToolResult(ok=False, error_code="NOT_FOUND", error=str(e))
        except ValueError as e:
            _cleanup(tmp_out)
            _cleanup(out)
            return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))
        except PermissionError:
            _cleanup(tmp_out)
            _cleanup(out)
            return ToolResult(ok=False, error_code="FILE_LOCKED",
                              error=f"{out.name} 正被 PowerPoint 占用，先关闭再试")
        except Exception as e:  # noqa: BLE001
            _cleanup(tmp_out)
            _cleanup(out)
            return ToolResult(ok=False, error_code="EXPORT_FAILED",
                              error=f"编辑 PPT 失败：{type(e).__name__}: {e}")

    visual = visual_audit(out, int(info.get("slides") or 0))
    notes: list[str] = []
    if not visual.get("ok"):
        notes.append("预览检查：" + str(visual.get("error") or "无法渲染"))
    elif visual.get("issues"):
        notes.extend("预览检查：" + str(x) for x in visual["issues"][:3])
    summary = (f"已编辑 {out.name}（{info.get('slides')} 页，"
               f"改动 {len(info.get('changed') or [])} 处）；"
               f"版本备份：{Path(info.get('version') or '').name}")
    return ToolResult(
        ok=True,
        data={
            "artifact": out.name,
            "path": ctx.sandbox.rel(out),
            "slides": info.get("slides"),
            "version": info.get("version"),
            "changed": info.get("changed"),
            "qa": visual,
        },
        summary=summary,
        notes=notes,
        artifacts=[ctx.sandbox.rel(out)],
    )


class _DesignListArgs(BaseModel):
    pass


def _list_design_systems_tool(ctx: ToolContext) -> ToolResult:
    items = list_design_systems()
    return ToolResult(
        ok=True,
        data={"design_systems": items, "count": len(items)},
        summary=f"{len(items)} 套设计系统：" + "、".join(
            str(x.get("id") or "") for x in items),
    )


TOOLS = [
    Tool(
        name="create_pptx",
        description=(
            "生成 PowerPoint（.pptx）。内容优先：先用 content 或 spec.slides "
            "写每页判断句标题 + 3-5 条具体事实/数据；read_table 的读取摘要、"
            "原始明细、s2/value 等执行元数据不会上页。可选 reference_deck "
            "提取参考稿字体/主色/版式偏好，opendesign_uri 读取 DESIGN.md "
            "主题和布局规则；cover/hero 可加 variant=swiss/minimal/editorial。"
        ),
        category="write",
        args_model=PptxArgs,
        fn=_create_pptx,
        write=True,
    ),
    Tool(
        name="edit_pptx",
        description=(
            "逐页编辑现有 PPTX：按 1-based 页码（slide/page）改 "
            "title/bullets/text/notes，保留原 run/paragraph 格式；每次编辑自动在 "
            "workspace/ppt_versions 留版本备份。默认输出 原名_edited.pptx；"
            "output 写成和 path 相同则先备份再原地覆盖。"
        ),
        category="write",
        args_model=EditPptxArgs,
        fn=_edit_pptx,
        write=True,
    ),
    Tool(
        name="list_design_systems",
        description="列出 create_pptx 可用的视觉设计系统（id、名称、配色、字体）",
        category="read",
        args_model=_DesignListArgs,
        fn=_list_design_systems_tool,
    ),
]
