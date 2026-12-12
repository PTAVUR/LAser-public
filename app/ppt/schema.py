"""Deck content schema helpers.

The renderer is allowed to be pretty; the content layer must be boring and
strict.  These helpers keep execution metadata (`s2`, `value`, "读取了 597
行") out of the finished deck.
"""
from __future__ import annotations

import ast
import json
import re
from typing import Any

# Lines that are execution/debug metadata, not presentation content.
DEBUG_PATTERNS = (
    # 步骤 id 只在明确上下文里算元数据；普通英文 "S2 launch" 不是。
    re.compile(r"^\s*s\d+\s*[：:|=]", re.I),
    re.compile(r"(?:步骤|step|from_step|content_from)\s*[：:=]?\s*s\d+", re.I),
    # "value" 只在字段赋值/键值上下文算元数据；Value proposition 不是。
    re.compile(r"^\s*value\s*[：:=]|['\"]value['\"]\s*:", re.I),
    re.compile(r"^\s*读取\s+"),
    re.compile(r"^\s*读取了\s+"),
    re.compile(r"\d*\s*行\s*[×x]\s*\d*\s*列"),
    re.compile(r"以上为步骤"),
    re.compile(r"搜索结果|检索结果"),
    re.compile(r"https?://"),
    re.compile(r"(?<![A-Za-z])data/[^\s，。；,;]+", re.I),
    re.compile(r"数据附录\s*[·:：]\s*s\d+", re.I),
    # 工具/验收元数据：内容/设计检查 92 分、error_code、warnings、notes、
    # artifacts、summary 等只属于执行报告，不能上 PPT 正文。
    re.compile(r"内容\s*/\s*设计检查|设计检查\s*[：:]"),
    re.compile(r"quality\s*[：:=]|检查\s*\d+\s*分"),
    re.compile(r"(?i)(error_code|warnings?\b|notes?\b|artifacts?\b|"
               r"summary\b|run_id|conversation_id|step_id|tool_call_id)\s*[：:=]"),
    re.compile(r"^\s*生成\s+\S+\.pptx\s*（"),
)

GENERIC_TITLES = {
    "要点", "数据表", "背景介绍", "目录", "总结", "结论", "正文", "明细",
}

BODY_KEYS = (
    "bullets", "items", "paragraphs", "text", "statement", "subtitle",
    "kpis", "chart", "table", "metrics", "layers", "left", "right",
    "columns", "context", "actions", "insight", "elements", "bars",
    "matrix", "milestones", "code",
)
# 副标题/提示语不是正文：content 页只写一句 subtitle 或 insight 时仍是空壳页。
# 这些字段只在封面/章节/结论这类“以一句话为主”的版式里算内容。
AUX_BODY_KEYS = {"subtitle", "insight", "context"}
AUX_BODY_LAYOUTS = {
    "cover", "title", "hero", "opening", "agenda", "catalog", "toc",
    "contents", "section", "divider", "conclusion", "summary", "closing",
    "statement", "quote",
}

NON_CONTENT_LAYOUTS = {
    "cover", "title", "hero", "opening", "agenda", "catalog", "toc",
    "contents", "section", "divider",
}
# 标题改写/“核心发现：”这类包装只该发生在真正正文页；封面、目录、章节、
# 结论都必须保留原题（包括 hero/opening，不能只靠一份硬编码元组）。
NON_TITLE_REWRITE_LAYOUTS = NON_CONTENT_LAYOUTS | {
    "conclusion", "summary", "closing", "statement",
}
# 渲染器支持一些常见别名；QA/内容层要按同一套 canonical 名检查，否则
# layout=trend/data 的空图表会绕过 qa.py 的 categories/series 校验。
LAYOUT_ALIASES = {
    "trend": "chart", "data_chart": "chart", "chart_insight": "chart",
    "compare": "comparison", "versus": "comparison",
    "before_after": "comparison",
    "kpi_dashboard": "kpi", "metrics": "kpi", "numbers": "kpi",
    "data": "table",
}


def canonical_layout(layout: Any) -> str:
    key = str(layout or "content").strip().lower()
    return LAYOUT_ALIASES.get(key, key)


def clean_text(text: Any) -> str:
    value = str(text or "").replace("\u00a0", " ").strip()
    value = re.sub(r"\s+", " ", value)
    # 只去 Markdown 标记，不要吃掉负号：-5.2% / -3 是业务数据。
    value = re.sub(r"^(?:#{1,6}\s*|>\s*|\*\s+|[-*]\s+)", "", value).strip()
    return value


def parse_item_dict(value: Any) -> dict | None:
    """把 `{'title': 'A', 'desc': 'B'}` 这类字符串还原成 dict。

    模型有时把 items 里的对象又序列化成字符串，内容层一旦直接 str() 再按
    冒号拆，就会把 `{'title'` 当成标题。这里只接受“整段就是对象”的字符串，
    不做模糊包含，避免把正常正文里的花括号误吃掉。
    """
    if isinstance(value, dict):
        return value
    raw = clean_text(value)
    if len(raw) < 4 or raw[0] not in "{[" or raw[-1] not in "}]":
        return None
    for loader in (json.loads, ast.literal_eval):
        try:
            data = loader(raw)
        except (ValueError, SyntaxError, TypeError, MemoryError):
            continue
        if isinstance(data, dict):
            return data
        if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
            return data[0]
    # 截断/半截对象：只提取明确的 title/desc 字段，宁可空也不要花括号上页。
    title = re.search(r"(?:'title'|\"title\")\s*:\s*(?:'([^']*)'|\"([^\"]*)\")", raw)
    desc = re.search(r"(?:'desc'|\"desc\"|'description'|\"description\")"
                     r"\s*:\s*(?:'([^']*)'|\"([^\"]*)\")", raw)
    if title or desc:
        return {
            "title": clean_text((title.group(1) or title.group(2)) if title else ""),
            "desc": clean_text((desc.group(1) or desc.group(2)) if desc else ""),
        }
    return {"_invalid_repr": raw}


def split_item_text(value: Any) -> tuple[str, str]:
    """统一返回 (标题, 说明)；dict-repr 不再进入冒号拆分逻辑。"""
    parsed = parse_item_dict(value)
    if parsed is not None:
        if parsed.get("_invalid_repr"):
            return "", ""
        head = clean_text(parsed.get("title") or parsed.get("label")
                          or parsed.get("name") or parsed.get("text")
                          or parsed.get("value") or "")
        desc = clean_text(parsed.get("desc") or parsed.get("description")
                          or parsed.get("detail") or parsed.get("text") or "")
        return head, desc
    text = clean_text(value)
    if not text:
        return "", ""
    if text[:1] in "{[":
        # 看起来是对象但解析失败：宁可丢掉，也不要按冒号拆出 `{'title'`。
        return "", ""
    # 普通文本仍支持 `标题：说明`，但只在不是对象字面量时做。
    for sep in ("：", ":", "|", "｜"):
        if sep in text:
            head, tail = text.split(sep, 1)
            head, tail = head.strip(), tail.strip()
            if head and tail:
                return head, tail
    return text, ""


_STRUCTURED_REPR = re.compile(
    r"^\s*\{\s*['\"](?:title|desc|description|label|value)['\"]\s*:"
    r"|\{\s*['\"](?:title|desc|description)['\"]\s*:")


def is_structured_repr(text: Any) -> bool:
    """正文里残留的 Python/JSON 对象字面量。独立于执行元数据判断。"""
    return bool(_STRUCTURED_REPR.search(str(text or "")))


def is_debug_text(text: Any) -> bool:
    value = clean_text(text)
    if not value:
        return False
    return any(pattern.search(value) for pattern in DEBUG_PATTERNS)


def human_label(name: Any, label_map: dict | None = None,
                metric: str = "") -> str:
    raw = str(name or "").strip()
    if label_map and raw in label_map:
        return str(label_map[raw])
    if raw.lower() == "value":
        return str(metric or "数值")
    return raw or "数值"


def clean_lines(lines: Any, *, limit: int = 8,
                title: str = "") -> list[str]:
    out: list[str] = []
    title_key = clean_text(title)
    for raw in lines or []:
        # dict 不能直接 str()：会得到 "{'title': 'Alpha', 'desc': ...}" 这种
        # 字符串，既不能上页也不像人话。按 title/label/desc/text 的顺序取。
        # 字符串形式的花括号对象也要还原，否则下游按冒号拆会把 {'title' 当标题。
        parsed = parse_item_dict(raw)
        if parsed is not None:
            if parsed.get("_invalid_repr"):
                continue
            value = clean_text(parsed.get("title") or parsed.get("label")
                               or parsed.get("name") or parsed.get("text")
                               or parsed.get("desc") or parsed.get("description")
                               or parsed.get("detail") or parsed.get("value"))
        elif isinstance(raw, (list, tuple)):
            continue
        else:
            value = clean_text(raw)
        if not value or is_debug_text(value):
            continue
        if title_key and value == title_key:
            continue
        if len(value) > 90:
            value = value[:90]
        if value not in out:
            out.append(value)
        if len(out) >= limit:
            break
    return out


def is_content_layout(slide: dict) -> bool:
    layout = str(slide.get("layout") or slide.get("type") or "content").lower()
    return layout not in NON_CONTENT_LAYOUTS


def slide_has_body(slide: dict) -> bool:
    layout = canonical_layout(slide.get("layout") or slide.get("type"))
    aux_ok = layout in AUX_BODY_LAYOUTS
    code_ok = layout in ("code", "terminal", "snippet")
    for key in BODY_KEYS:
        if key in AUX_BODY_KEYS and not aux_ok:
            continue
        value = slide.get(key)
        if isinstance(value, str):
            if value.strip() and (code_ok or not is_debug_text(value)):
                return True
        elif value not in (None, "", [], {}):
            return True
    return False


def slide_text(slide: dict) -> str:
    parts: list[str] = []
    for key in BODY_KEYS:
        value = slide.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    parts.extend(str(item.get(k) or "")
                                 for k in ("title", "desc", "description",
                                           "detail", "label", "value"))
                else:
                    head, desc = split_item_text(item)
                    parts.append(f"{head} {desc}".strip())
        elif isinstance(value, dict):
            parts.append(str(value))
    return " ".join(parts)


def raw_slide_text(slide: dict) -> str:
    """未清洗的正文，用于 QA 抓 dict-repr 等已经不该上页的残留。"""
    parts = [str(slide.get("title") or "")]
    for key in BODY_KEYS:
        value = slide.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    parts.extend(str(item.get(k) or "")
                                 for k in ("title", "desc", "description",
                                           "detail", "label", "value"))
                elif item not in (None, ""):
                    parts.append(str(item))
        elif isinstance(value, dict):
            parts.append(str(value))
    return " ".join(x for x in parts if x)


def normalize_slide(slide: dict, *, index: int = 0) -> dict:
    page = dict(slide)
    layout = str(page.get("layout") or page.get("type") or "content").lower()
    page["layout"] = layout
    raw_title = page.get("title")
    if isinstance(raw_title, dict):
        title = clean_text(raw_title.get("title") or raw_title.get("label")
                           or raw_title.get("name") or raw_title.get("text"))
    else:
        parsed_title = parse_item_dict(raw_title)
        if parsed_title is not None and not parsed_title.get("_invalid_repr"):
            title = clean_text(parsed_title.get("title") or parsed_title.get("label")
                               or parsed_title.get("name") or parsed_title.get("text")
                               or parsed_title.get("desc")
                               or parsed_title.get("description"))
        else:
            title = clean_text(raw_title)
    if (is_debug_text(title)
            or (title in GENERIC_TITLES
                and layout not in NON_TITLE_REWRITE_LAYOUTS)):
        body = clean_lines(page.get("bullets") or page.get("items")
                           or page.get("paragraphs") or page.get("text"))
        if body:
            title = f"核心发现：{body[0][:26]}"
        elif layout in ("content", "cards", "matrix", "timeline",
                        "comparison", "process", "case"):
            title = f"第 {index + 1} 页"
    page["title"] = title

    for key in ("bullets", "items", "paragraphs"):
        value = page.get(key)
        if isinstance(value, list):
            cleaned = []
            for item in value:
                if isinstance(item, dict):
                    item = dict(item)
                    # 模型/渲染器常见的别名：label/name/value/time/text。
                    # 这里只归一必需字段，原始键保留给具体版式使用。
                    raw_title = (item.get("title") or item.get("label")
                                 or item.get("name") or item.get("text")
                                 or item.get("value") or "")
                    raw_desc = (item.get("desc") or item.get("description")
                                or item.get("detail") or item.get("text")
                                or item.get("value") or "")
                    title_value = clean_text(raw_title)
                    desc_value = clean_text(raw_desc)
                    if not title_value and desc_value:
                        # 只有 description 的条目不能整条丢掉：把说明当标题。
                        title_value = desc_value[:60]
                        desc_value = ""
                    if title_value:
                        item["title"] = title_value
                    if desc_value:
                        item["desc"] = desc_value
                    if title_value and not is_debug_text(title_value):
                        cleaned.append(item)
                else:
                    text = clean_text(item)
                    if text and not is_debug_text(text):
                        cleaned.append(text)
            page[key] = cleaned
    if isinstance(page.get("text"), str):
        lines = clean_lines(page["text"].splitlines(), limit=20, title=title)
        page["text"] = "\n".join(lines)

    table = page.get("table")
    if isinstance(table, dict):
        rows = table.get("rows")
        if isinstance(rows, list) and len(rows) > 8:
            table = dict(table)
            table["rows"] = rows[:8]
            table["_truncated"] = len(rows) - 8
            page["table"] = table
    return page
