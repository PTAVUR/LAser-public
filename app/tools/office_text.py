"""Office 文本清洗：PPTX 提取和重排共用同一套“装饰行”规则。

PPT 的页眉、页脚、页码、章节编号不是正文。旧实现把所有文本框原样拼进
Markdown，模型再把 `LASER · PRESENTATION`、`SECTION 01`、`03/13` 当成
章节标题重排，结果就是满页重复。把判断集中在这里，提取和重排就不会
各自漏一套。
"""
from __future__ import annotations

import re

# `_body_from_step` 拼出来的 Markdown 节标题，不是 PPT 正文。
SECTION_HEADERS = {"结果", "正文", "备注", "明细", "检索到的原文"}

_NOISE_EXACT = {
    "contents", "content", "agenda", "目录",
    "section", "sections", "section 01",
    "conclusion", "q&a", "q & a",
    "谢谢观看", "谢谢", "感谢观看", "谢谢！",
}

_NOISE_PATTERNS = (
    # LASER · PRESENTATION / LAser · DESIGNED / LAser · DESIGNED PRESENTATION
    re.compile(r"^laser\s*[·x×]\s*(?:designed(?:\s*presentation)?|presentation)$", re.I),
    # 02 / 13、12/12
    re.compile(r"^\d{1,3}\s*/\s*\d{1,3}$"),
    # 06 SECTIONS
    re.compile(r"^\d{1,2}\s*sections?$", re.I),
    # SECTION / SECTION 01
    re.compile(r"^section(\s*\d{1,2})?$", re.I),
    # 卡片序号 01–12（两位、带前导零）；13 以上可能是数据，不要当页码删掉
    re.compile(r"^(?:0[1-9]|1[0-2])$"),
    # 2026-12-07 / 2026年12月7日
    re.compile(r"^20\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?$"),
    re.compile(r"^第\s*\d+\s*页$"),
    re.compile(r"^page\s*\d+(\s*/\s*\d+)?$", re.I),
)

_NOISE_PREFIXES = (
    "读了 ", "读取 ", "已读取 ", "bing 搜到 ", "搜索到 ",
)


def clean_line(text: object) -> str:
    """去掉 Markdown 标记和多余空白，保留正文本身。"""
    value = str(text or "").replace("\u00a0", " ").strip()
    value = re.sub(r"\s+", " ", value)
    # 只去 Markdown 标记，不删除负号（-5.2% 是业务数据）。
    value = re.sub(r"^(?:#{1,6}\s*|>\s*|\*\s+|[-*]\s+)", "", value).strip()
    return value


def is_section_header(text: object) -> bool:
    return clean_line(text) in SECTION_HEADERS


def is_agenda_title(text: object) -> bool:
    # 只认整行就是「目录」：`目录结构设计`、`目录服务迁移` 是正文标题，
    # 用 `"目录" in value` 会把整页内容误判成目录页丢掉。
    value = clean_line(text)
    return value.lower() in {"contents", "content", "agenda", "目录", "目录页"}


def is_end_title(text: object) -> bool:
    value = clean_line(text).lower()
    return value in {"conclusion", "q&a", "q & a", "谢谢观看", "谢谢",
                     "感谢观看", "结束语"}


def is_noise_line(text: object) -> bool:
    """true 表示这行是页眉/页脚/页码/章节号，不该进正文。"""
    value = clean_line(text)
    if not value:
        return True
    if value.lower() in _NOISE_EXACT:
        return True
    if any(pattern.match(value) for pattern in _NOISE_PATTERNS):
        return True
    if value.startswith(_NOISE_PREFIXES):
        return True
    return False
