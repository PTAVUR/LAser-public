"""文件类工具：发现数据、读表、读文本、搜文件、写文件。

这一组就是"AI 读本地数据"的手：`list_dir` 找文件 → `read_table` 看表、
`read_text` 看文本/JSON、`search_files` 在不确定放哪时按名字或内容捞 →
`profile_data`/`aggregate` 算 → 产物落到写区。

路径一律是**虚拟路径**（`data/…` 读区、`output/…` 写区），真实目录可以是
用户指定的任意文件夹；模型不需要知道 D 盘还是 F 盘。
"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from ..output_layout import OutputNameError, output_path
from ..registry import Tool, ToolContext, read_csv_smart
from ..sandbox import SandboxError
from ..schemas import ToolResult
from .office_text import clean_line, is_agenda_title, is_end_title, is_noise_line

TEXT_SUFFIX = {
    ".txt", ".md", ".markdown", ".json", ".jsonl", ".csv", ".tsv", ".log",
    ".yml", ".yaml", ".ini", ".toml", ".xml", ".html", ".htm", ".py", ".js",
}
MAX_TEXT_BYTES = 4 * 1024 * 1024     # 单文件读取上限，防止一个日志把内存吃满
# Office 是压缩容器，正文只占一小部分；按文本的 4MB 上限会把正常 PPTX/DOCX
# 直接拒掉。单独放宽，同时交给 preview._office_guard 做 zip 炸弹/条目数检查。
MAX_OFFICE_BYTES = 32 * 1024 * 1024
MAX_TABLE_BYTES = 256 * 1024 * 1024  # 表格整份读入上限；再大请先抽样/拆分


def _encodings(has_bom: bool = False) -> tuple[str, ...]:
    # Windows 上 CSV/TXT 的编码是必踩的坑：UTF-8 带 BOM、GBK 各占一半。
    # **没有 BOM 就不能先用 utf-8-sig**：它虽然能解 ASCII/UTF-8，但返回的编码名
    # 会让 edit_file 写回时凭空加一个 BOM。
    return ("utf-8-sig", "gbk", "utf-8", "latin-1") if has_bom \
        else ("utf-8", "gbk", "latin-1")


def _read_text_file(path: Path) -> tuple[str, str]:
    """返回（文本, 实际编码）。按常见编码依次试，最后用 latin-1 兜底不抛异常。"""
    with path.open("rb") as f:
        raw = f.read(MAX_TEXT_BYTES)
    has_bom = raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"))
    for enc in _encodings(has_bom):
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")) and enc in ("utf-8-sig", "utf-8"):
            # utf-8-sig 只认 EF BB BF；UTF-16 的 BOM 交给 utf-16。
            enc = "utf-16"
        try:
            return raw.decode(enc), enc
        except (UnicodeDecodeError, ValueError):
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(替换)"


def _detect_text_encoding(path: Path) -> str:
    """覆盖已有文本时沿用它原来的编码（GBK 文件被写成 UTF-8 会乱码）。

    先看 BOM，再按 utf-8 → gbk 顺序试：ASCII-only 的文件必须按 utf-8 处理，
    否则会被判成 utf-8-sig 并在覆盖时多写一个 BOM。
    """
    try:
        with path.open("rb") as f:
            raw = f.read(4096)
    except OSError:
        return "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        raw.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    for enc in ("gb18030", "utf-16-le"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"


def _pptx_iter_shapes(shapes):
    """递归展开组合形状；组合里的文本框也要读到。"""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in shapes:
        try:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from _pptx_iter_shapes(shape.shapes)
                continue
        except Exception:  # noqa: BLE001
            pass
        yield shape


def _pptx_shape_lines(shape) -> list[str]:
    """读一个形状里的正文；页脚/页码/日期占位符直接跳过。"""
    from pptx.enum.shapes import PP_PLACEHOLDER

    lines: list[str] = []
    try:
        ph = shape.placeholder_format.type
        if ph in (PP_PLACEHOLDER.SLIDE_NUMBER, PP_PLACEHOLDER.FOOTER,
                  PP_PLACEHOLDER.DATE, PP_PLACEHOLDER.HEADER):
            return lines
    except Exception:  # noqa: BLE001  普通文本框没有 placeholder_format
        pass
    if getattr(shape, "has_text_frame", False):
        for p in shape.text_frame.paragraphs:
            text = clean_line(p.text)
            if text and not is_noise_line(text):
                lines.append(text)
    if getattr(shape, "has_table", False):
        try:
            for row in shape.table.rows:
                cells = [clean_line(c.text) for c in row.cells]
                cells = [c for c in cells if c and not is_noise_line(c)]
                if cells:
                    lines.append(" | ".join(cells))
        except Exception:  # noqa: BLE001
            pass
    return lines


def _pptx_shape_size(shape) -> float:
    sizes: list[float] = []
    try:
        for p in shape.text_frame.paragraphs:
            for r in p.runs:
                if r.font.size is not None:
                    sizes.append(float(r.font.size.pt))
    except Exception:  # noqa: BLE001
        pass
    return max(sizes) if sizes else 0.0


def _extract_pptx_text(path: Path) -> str:
    """提取幻灯片正文，跳过封面/目录/章节页/页眉页脚/页码。

    旧实现把所有文本框原样倒出来，模型重排时会把 `LASER · PRESENTATION`、
    `SECTION 01`、`03/13` 当成章节标题，生成的 deck 全是重复标签。这里按
    “标题 + 正文”整理；没有正文的页只保留标题，交给上层判断是否够用。
    """
    from pptx import Presentation
    from pptx.enum.shapes import PP_PLACEHOLDER

    prs = Presentation(str(path))
    slide_h = int(prs.slide_height or 0)
    footer_top = slide_h - int(0.45 * 914400) if slide_h else 0
    footer_h = int(0.4 * 914400)
    slides: list[dict] = []
    for index, slide in enumerate(prs.slides, 1):
        title_shape = None
        try:
            title_shape = slide.shapes.title
        except Exception:  # noqa: BLE001
            title_shape = None
        if title_shape is not None and not _pptx_shape_lines(title_shape):
            title_shape = None
        if title_shape is None:
            for shape in _pptx_iter_shapes(slide.shapes):
                try:
                    ph = shape.placeholder_format.type
                except Exception:  # noqa: BLE001
                    continue
                if ph in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                    title_shape = shape
                    break

        entries: list[dict] = []
        has_section = False
        has_branding = False
        has_agenda = False
        has_conclusion = False
        for shape in _pptx_iter_shapes(slide.shapes):
            raw = ""
            if getattr(shape, "has_text_frame", False):
                raw = "\n".join(str(p.text or "")
                                for p in shape.text_frame.paragraphs)
            elif getattr(shape, "has_table", False):
                try:
                    raw = "\n".join(
                        " | ".join(str(c.text or "") for c in row.cells)
                        for row in shape.table.rows
                    )
                except Exception:  # noqa: BLE001
                    raw = ""
            low = raw.lower()
            if "section" in low:
                has_section = True
            if "laser" in low and "presentation" in low:
                has_branding = True
            if "contents" in low or ("目录" in raw and len(raw.strip()) <= 20):
                has_agenda = True
            if "conclusion" in low:
                has_conclusion = True
            lines = _pptx_shape_lines(shape)
            if lines:
                top = int(getattr(shape, "top", 0) or 0)
                height = int(getattr(shape, "height", 0) or 0)
                # 页脚（底部 0.45 英寸内、高度不超过 0.4 英寸）不是正文。
                if footer_top and top >= footer_top and height <= footer_h:
                    continue
                entries.append({
                    "shape": shape,
                    "lines": lines,
                    "top": top,
                    "size": _pptx_shape_size(shape),
                })

        title = ""
        if title_shape is not None:
            for entry in entries:
                if entry["shape"] is title_shape:
                    title = entry["lines"][0]
                    entry["lines"] = entry["lines"][1:]
                    break
        if not title and entries:
            candidates = [e for e in entries if e["lines"]]
            if candidates:
                # 没有标题占位符时，标题通常在页面顶部且字号明显大于正文。
                # 不能只看最大字号：KPI 数字（40pt）会比标题（28pt）更大。
                best = min(candidates, key=lambda e: (
                    0 if e["size"] >= 16 else 1, e["top"], -e["size"]))
                title = best["lines"][0]
                best["lines"] = best["lines"][1:]

        body: list[str] = []
        for entry in entries:
            body.extend(entry["lines"])
        if has_conclusion:
            # 结论页常见结构：小标签 CONCLUSION + 一段总结 + 页脚“总结”。
            # 把总结句留给正文，标题统一成“总结”，别让整段话变成标题。
            statement = max((x for x in body + [title] if len(x) >= 12),
                            key=len, default="")
            if statement:
                title = "总结"
                body = [statement] + [x for x in body
                                      if x != statement and x != "总结"]
        title_key = clean_line(title)
        cleaned_body: list[str] = []
        seen_body: set[str] = set()
        for line in body:
            key = clean_line(line)
            if not key or key == title_key or key in seen_body:
                continue
            seen_body.add(key)
            cleaned_body.append(line)

        slides.append({
            "index": index,
            "title": clean_line(title),
            "body": cleaned_body,
            "has_section": has_section,
            "has_branding": has_branding,
            "has_agenda": has_agenda,
        })

    total = len(slides)
    if total > 1:
        # 每页都重复的短行（页脚、栏目名）不是正文，统一去掉。
        counts: dict[str, int] = {}
        for slide in slides:
            for line in {clean_line(x) for x in slide["body"]}:
                if line:
                    counts[line] = counts.get(line, 0) + 1
        threshold = max(3, int(total * 0.6 + 0.5))
        for slide in slides:
            slide["body"] = [
                line for line in slide["body"]
                if counts.get(clean_line(line), 0) < threshold
            ]

    deck_title = slides[0]["title"] if slides else ""
    out: list[str] = []
    for slide in slides:
        title = slide["title"]
        body = slide["body"]
        if not title and not body:
            continue
        if slide["has_agenda"] or is_agenda_title(title):
            continue
        if slide["has_section"] and not body:
            continue
        if is_end_title(title) and not body:
            continue
        if slide["index"] == 1 and total > 1 and (
                not body or slide["has_branding"]):
            continue
        if slide["has_branding"] and len(body) <= 1:
            continue
        if title == deck_title and slide["index"] > 1 and len(body) <= 1:
            continue
        if not title and body:
            title = body.pop(0)
        out.append(f"## 第 {slide['index']} 页")
        if title:
            out.append(f"## {title}")
        out.extend(f"- {line}" for line in body)

    if not out and slides:
        first = slides[0]
        if first["title"]:
            out = [f"## 第 {first['index']} 页", f"## {first['title']}"]
    return "\n".join(out)


def _extract_office_text(path: Path) -> tuple[str, str]:
    """从 .pptx/.docx 提取可读文字；不要把这些二进制当 latin-1 文本读。"""
    suffix = path.suffix.lower()
    lines: list[str] = []
    if suffix in (".pptx", ".pptm", ".potx"):
        return _extract_pptx_text(path), "pptx"
    if suffix in (".docx", ".docm"):
        from docx import Document

        doc = Document(str(path))
        for p in doc.paragraphs:
            text = str(p.text or "").strip()
            if text:
                lines.append(text)
        for table in doc.tables:
            for row in table.rows:
                cells = [str(c.text or "").strip() for c in row.cells]
                if any(cells):
                    lines.append(" | ".join(cells))
        return "\n".join(lines), "docx"
    raise ValueError(f"{suffix} 不是文本文件；请用对应的读取工具")


def _entries(directory: Path, limit: int = 40) -> list[dict]:
    out = []
    try:
        items = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError:
        return out
    for p in items[:limit]:
        name = p.name
        if name.startswith("."):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append(
            {
                "name": name,
                "type": "dir" if p.is_dir() else "file",
                "size": None if p.is_dir() else st.st_size,
                "mtime": st.st_mtime,
            }
        )
    return out


class ListDirArgs(BaseModel):
    path: str = Field(
        default=".",
        description="虚拟路径：'data' 看读区、'output' 看写区、'data/子目录' 看子目录；留空给两个区的概览",
    )


def _list_dir(ctx: ToolContext, path: str = ".") -> ToolResult:
    sb = ctx.sandbox
    raw = (path or ".").strip()

    # 概览：模型第一句常是"这有什么数据"，直接给每个区各自的文件数
    if raw in (".", "./", "/"):
        full_mounts = sb.mounts()
        mounts = [{k: v for k, v in m.items() if k != "path"} for m in full_mounts]
        lines: list[str] = []
        detail: dict[str, dict] = {}
        warnings: list[str] = []
        for m in full_mounts:
            root = Path(m["path"])
            entries = [e for e in _entries(root)
                       if not sb.sensitive_reason(root / e["name"])]
            files = [e["name"] for e in entries if e["type"] == "file"]
            dirs = [e["name"] for e in entries if e["type"] == "dir"]
            detail[m["name"]] = {"entries": entries, "files": len(files), "dirs": len(dirs)}
            head = f"{m['name']}/（{m['mode']}，{len(files)} 个文件"
            if dirs:
                head += f"、{len(dirs)} 个目录"
            head += "）"
            if files or dirs:
                names = files[:6] or [f"{d}/" for d in dirs[:6]]
                head += "：" + ", ".join(names) + ("…" if len(files) + len(dirs) > 6 else "")
            lines.append(head)
            if m["mode"] == "只读" and not (files or dirs):
                warnings.append(f"{m['name']}/ 里还没有文件")

        return ToolResult(
            ok=True,
            data={"mounts": mounts, "path": ".", "detail": detail},
            summary="；".join(lines),
            warnings=warnings,
        )

    d = sb.listable_dir(raw)
    if not d.exists():
        return ToolResult(ok=False, error_code="NOT_FOUND", error=f"目录不存在：{path}")
    if not d.is_dir():
        return ToolResult(ok=False, error_code="NOT_A_DIR", error=f"不是目录：{path}")

    entries = [e for e in _entries(d)
               if not sb.sensitive_reason(d / e["name"])]
    files = [e["name"] for e in entries if e["type"] == "file"]
    return ToolResult(
        ok=True,
        data={"path": sb.rel(d), "entries": entries},
        summary=f"{sb.rel(d)} 下有 {len(entries)} 项：" + ", ".join(files[:8]),
        warnings=[] if entries else ["目录为空"],
    )


class ReadTableArgs(BaseModel):
    path: str = Field(description="表格文件路径，如 data/sales.csv、data/报表.xlsx")
    nrows: int = Field(default=5, description="返回多少行样本，1-20")
    sheet: str = Field(default="", description="Excel 的 sheet 名，留空读第一个并在结果里列出所有 sheet")


def _read_table(ctx: ToolContext, path: str, nrows: int = 5, sheet: str = "") -> ToolResult:
    import pandas as pd

    nrows = max(1, min(int(nrows), 20))
    target = ctx.sandbox.resolve(path, must_exist=True)
    suffix = target.suffix.lower()
    sheets: list[str] = []

    try:
        size = target.stat().st_size
    except OSError:
        return ToolResult(ok=False, error_code="READ_FAILED", error=f"读不到文件：{path}")
    if size > MAX_TABLE_BYTES:
        return ToolResult(
            ok=False, error_code="TOO_BIG",
            error=f"{target.name} 有 {size / 1048576:.0f}MB，超过 256MB 上限；"
                  "先抽样或拆分成小文件再分析")
    if suffix in (".xlsx", ".xlsm") and size > 64 * 1024 * 1024:
        return ToolResult(
            ok=False, error_code="TOO_BIG",
            error=f"{target.name} 有 {size / 1048576:.0f}MB；Excel 预览读取上限 64MB，"
                  "先另存为 csv 或抽样")
    if suffix in (".xlsx", ".xlsm"):
        from ..preview import _office_guard
        bad = _office_guard(target)
        if bad:
            return ToolResult(ok=False, error_code="TOO_BIG", error=f"{target.name}：{bad}")

    if suffix in (".csv", ".txt"):
        frame = read_csv_smart(target)
    elif suffix == ".tsv":
        frame = pd.read_csv(target, sep="\t", encoding="utf-8-sig")
    elif suffix in (".xlsx", ".xls", ".xlsm"):
        try:
            with pd.ExcelFile(target) as book:
                sheets = [str(s) for s in book.sheet_names]
                use = sheet if sheet in sheets else (sheets[0] if sheets else 0)
                frame = book.parse(use)
        except Exception as e:  # noqa: BLE001
            if suffix == ".xls" and "xlrd" in str(e).lower():
                return ToolResult(
                    ok=False, error_code="MISSING_DEP",
                    error="读取旧版 .xls 需要 xlrd 依赖：pip install xlrd；"
                          "或者把文件另存为 .xlsx 再读",
                )
            return ToolResult(
                ok=False, error_code="READ_FAILED",
                error=f"Excel 读不出来（{type(e).__name__}: {e}），文件可能损坏或被加密",
            )
    else:
        return ToolResult(
            ok=False, error_code="UNSUPPORTED",
            error=f"不支持的文件类型 {suffix}，表格请用 csv / tsv / xlsx；文本可用 read_text",
        )

    head = frame.head(nrows).astype(str).to_dict(orient="records")
    w: list[str] = []
    if len(frame) == 0:
        w.append("文件读到 0 行数据，后续统计将无意义")
    if len(frame.columns) == 0:
        w.append("没有解析出任何列，可能分隔符不匹配")

    data = {
        "path": ctx.sandbox.rel(target),
        "shape": [int(frame.shape[0]), int(frame.shape[1])],
        "columns": [str(c) for c in frame.columns],
        "dtypes": {str(c): str(t) for c, t in frame.dtypes.items()},
        "head": head,
    }
    if sheets:
        data["sheets"] = sheets
        data["sheet"] = sheet if sheet in sheets else sheets[0]
        if len(sheets) > 1:
            w.append(f"这个工作簿有 {len(sheets)} 个 sheet：{'、'.join(sheets[:8])}，"
                     "需要别的表请用 sheet 参数指定")

    return ToolResult(
        ok=True, data=data,
        summary=f"读取 {ctx.sandbox.rel(target)}"
                f"{('（' + data.get('sheet', '') + '）') if sheets else ''}："
                f"{frame.shape[0]} 行 × {frame.shape[1]} 列",
        warnings=w,
        frame=frame,
    )


class ReadTextArgs(BaseModel):
    path: str = Field(description="文本类文件路径，如 data/说明.md、data/config.json、data/app.log")
    max_chars: int = Field(default=4000, ge=200, le=20000, description="最多返回多少字符")
    grep: str = Field(default="", description="只返回包含该关键词的行（不分大小写）；留空读开头")
    offset: int = Field(default=0, ge=0, description="从第几行开始（0 起）")


def _read_text(ctx: ToolContext, path: str, max_chars: int = 4000,
               grep: str = "", offset: int = 0) -> ToolResult:
    target = ctx.sandbox.resolve(path, must_exist=True)
    if not target.is_file():
        return ToolResult(ok=False, error_code="NOT_A_FILE", error=f"不是文件：{path}")
    suffix = target.suffix.lower()
    office = (".pptx", ".pptm", ".potx", ".docx", ".docm")
    size = target.stat().st_size
    limit = MAX_OFFICE_BYTES if suffix in office else MAX_TEXT_BYTES
    if size > limit:
        return ToolResult(
            ok=False, error_code="TOO_LARGE",
            error=f"文件 {size // 1024 // 1024}MB，超过 {limit // 1024 // 1024}MB 上限；"
                  "表格请用 read_table，或者先用 search_files 定位到需要的片段",
        )
    if suffix and suffix not in TEXT_SUFFIX and suffix not in office:
        return ToolResult(
            ok=False, error_code="UNSUPPORTED",
            error=f"read_text 只读文本/Office；{target.name} 是 {suffix}，"
                  "表格请用 read_table，二进制请用对应工具或先转换。",
        )
    try:
        if suffix in office:
            # Office 是 zip：先挡压缩包炸弹/条目数，再交给解析库。
            from ..preview import _office_guard

            guard = _office_guard(target)
            if guard:
                code = "TOO_LARGE" if "超过" in guard else "UNSUPPORTED"
                return ToolResult(
                    ok=False, error_code=code,
                    error=f"read_text 没读 {target.name}：{guard.replace('预览上限', '读取上限')}",
                )
            text, enc = _extract_office_text(target)
        else:
            text, enc = _read_text_file(target)
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            ok=False, error_code="READ_FAILED",
            error=f"读取 {target.name} 失败：{type(e).__name__}: {e}",
        )
    # 后缀伪装/二进制文件：不要把 PK... 或含 NUL 的内容当正文。
    if text.startswith("PK") or "\x00" in text[:200]:
        return ToolResult(
            ok=False, error_code="UNSUPPORTED",
            error=f"{target.name} 看起来是二进制文件，不能当文本正文。",
        )
    lines = text.splitlines()
    rel = ctx.sandbox.rel(target)

    if grep:
        needle = grep.lower()
        hits = [
            {"line": i + 1, "text": ln.strip()[:300]}
            for i, ln in enumerate(lines)
            if needle in ln.lower()
        ]
        warnings = [] if hits else [f"没有找到包含「{grep}」的行"]
        return ToolResult(
            ok=True,
            data={"path": rel, "encoding": enc, "keyword": grep,
                  "matches": hits[:40], "total_matches": len(hits)},
            summary=f"{rel} 里包含「{grep}」的行有 {len(hits)} 条"
                    + (f"，例如第 {hits[0]['line']} 行" if hits else ""),
            warnings=warnings,
        )

    start = max(0, int(offset))
    if start >= len(lines):
        return ToolResult(
            ok=True,
            data={"path": rel, "encoding": enc, "total_lines": len(lines),
                  "offset": start, "returned_lines": 0, "truncated": False,
                  "text": ""},
            summary=f"offset={start} 已超过 {rel} 的总行数（{len(lines)} 行），没有更多内容",
        )
    body, used = [], 0
    for ln in lines[start:]:
        if used + len(ln) + 1 > max_chars:
            break
        body.append(ln)
        used += len(ln) + 1
    truncated = start + len(body) < len(lines)
    return ToolResult(
        ok=True,
        data={
            "path": rel, "encoding": enc, "total_lines": len(lines),
            "offset": start, "returned_lines": len(body),
            "truncated": truncated, "text": "\n".join(body),
        },
        summary=f"读了 {rel} 的第 {start + 1}-{start + len(body)} 行"
                f"（共 {len(lines)} 行，编码 {enc}）"
                + ("，后面还有内容，可用 offset 继续读" if truncated else ""),
    )


class SearchFilesArgs(BaseModel):
    pattern: str = Field(default="*", description="文件名通配，如 *.csv、*销售*、*.json")
    keyword: str = Field(default="", description="可选：在文件内容里搜这个词（只搜文本类文件）")
    path: str = Field(default="data", description="在哪个目录下搜，默认整个读区")
    limit: int = Field(default=20, ge=1, le=50, description="最多返回多少个文件")


def _search_files(ctx: ToolContext, pattern: str = "*", keyword: str = "",
                  path: str = "data", limit: int = 20) -> ToolResult:
    sb = ctx.sandbox
    root = sb.resolve(path or "data", must_exist=True)
    if root.is_file():
        root = root.parent

    limit = max(1, min(int(limit), 50))
    needle = (keyword or "").strip().lower()
    hits: list[dict] = []
    scanned = 0
    read_bytes = 0
    read_budget = 64 * 1024 * 1024

    for dirpath, dirnames, filenames in os.walk(root):
        if ctx.cancelled():
            break
        # 系统目录与隐藏目录不进去；深度也没必要太深；junction 也不跟。
        is_junction = getattr(os.path, "isjunction", lambda _p: False)
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d != "__pycache__"
            and not os.path.islink(os.path.join(dirpath, d))
            and not is_junction(os.path.join(dirpath, d))
            and not sb.sensitive_reason(Path(dirpath) / d)
        ]
        if len(Path(dirpath).relative_to(root).parts) >= 4:
            dirnames[:] = []
        for name in filenames:
            if ctx.cancelled():
                break
            if not fnmatch.fnmatch(name.lower(), pattern.lower()):
                continue
            p = Path(dirpath) / name
            # 每个文件都过一遍沙箱（会解析软链接/junction、排除 runs/）：
            # os.walk 自己不会替我们做这个检查。
            try:
                p = sb.resolve(str(p), must_exist=True)
            except SandboxError:
                continue
            if not p.is_file():
                continue
            scanned += 1
            if scanned > 3000:          # 大目录保护：扫到一定量就收手
                break
            item = {"path": sb.rel(p), "size": p.stat().st_size}
            if needle and p.suffix.lower() in TEXT_SUFFIX and p.stat().st_size <= MAX_TEXT_BYTES:
                if read_bytes + item["size"] > read_budget:
                    break
                read_bytes += item["size"]
                text, _ = _read_text_file(p)
                rows = [
                    {"line": i + 1, "text": ln.strip()[:200]}
                    for i, ln in enumerate(text.splitlines()) if needle in ln.lower()
                ]
                if not rows:
                    continue
                item["matches"] = rows[:5]
                item["total_matches"] = len(rows)
            hits.append(item)
            if len(hits) >= limit:
                break
        if len(hits) >= limit or scanned > 3000:
            break

    summary = f"在 {sb.rel(root)} 下按「{pattern}」找到 {len(hits)} 个文件"
    if needle:
        summary += f"（内容含「{keyword}」）"
    return ToolResult(
        ok=True,
        data={"root": sb.rel(root), "pattern": pattern, "keyword": keyword,
              "files": hits, "scanned": scanned},
        summary=summary,
        warnings=[] if hits else ["没找到匹配的文件，换个 pattern 或目录再试"],
    )


class WriteFileArgs(BaseModel):
    path: str = Field(
        description="输出路径，相对路径会自动落到 output/ 目录（只允许写 output/）"
    )
    content: str = Field(default="", description="文件内容（自己写；不知道内容就用 from_step）")
    from_step: str = Field(
        default="",
        description="用某一步的结果生成正文（填那一步的 id，如 s2）：会把该步结论、"
                    "汇总表和备注整理成 Markdown。**你事先不知道数字时用这个**，别自己编",
    )
    overwrite: bool = Field(default=False, description="是否允许覆盖已存在的文件")


def _body_from_step(ctx: ToolContext, step_id: str) -> tuple[str, str]:
    """把某一步（或几步）的结果整理成 Markdown 正文。返回（正文，错误说明）。

    为什么需要：用户常说"把汇总结果写成一段说明存成 md"。模型在**规划时**还没算过，
    根本不知道数字 —— 让它自己写 content 只能瞎编，或者卡在那里反复推演
    （实测卡了 294 秒、两千多条思考，进程只能强杀）。
    让它引用步骤 id、正文由执行结果生成，才是这件事的正确形态。

    **支持多步**（`s1`、`s1,s2`）：检索类任务常把"住宿标准"和"补贴标准"拆成两步查，
    出文档时两条证据都得进正文。只认一个 id 时，模型会在这里死循环 ——
    实测在"from_step 只能填一个，那另一个检索结果怎么办"上推演了 8.7 万字仍未决断，
    最后整单超时。各步的同名小节合并成一节，读起来是一篇而不是两篇拼接。
    """
    sids = [x for x in re.split(r"[,，;；\s]+", (step_id or "").strip()) if x]
    if not sids:
        return "", "from_step 为空：要填步骤 id，多步用 `s1,s2`"

    got: list = []
    for sid in sids:
        res = (getattr(ctx, "step_results", {}) or {}).get(sid)
        if res is None:
            return "", (f"没有 {sid} 这一步的结果（可能还没执行或已失败）。"
                        "要么在它执行完之后再写，要么自己在 content 里写正文")
        got.append(res)

    summary_md: list[str] = []
    text_md: list[str] = []
    rows_md: list[str] = []
    ev_parts: list[str] = []
    ev_offset = 0
    note_md: list[str] = []

    for idx, res in enumerate(got):
        # 内部列名（value）必须换成人话再落盘：表头写 value 等于没告诉用户是什么
        labels = (getattr(res.frame, "attrs", {}) or {}).get("label_map") or {}
        data = res.data if isinstance(res.data, dict) else {}
        text_data = data.get("text")
        results = data.get("results")
        evidence = data.get("evidence")
        table = data.get("table")

        # summary 只是“读了多少行/搜到几条”的元信息，不能当正文。
        # 以前把它塞进正文，PPT 里就会出现一页“读了 xxx 的第 1-39 行”。
        if isinstance(text_data, str) and text_data.strip():
            if len(got) > 1:
                text_md.append(f"### {sids[idx]}")
            text_md.append(text_data.strip())
        elif isinstance(results, list) and results:
            # web_search 真正能用的内容是 results[].title/snippet，不是摘要。
            if len(got) > 1:
                text_md.append(f"### {sids[idx]}")
            search_md: list[str] = []
            for item in results[:10]:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                snippet = str(item.get("snippet") or "").strip()
                url = str(item.get("url") or "").strip()
                line = f"- **{title}**" if title else "-"
                if snippet:
                    line += f"：{snippet}" if title else f" {snippet}"
                if url:
                    line += f"（{url}）"
                search_md.append(line)
            if search_md:
                text_md.append("## 搜索结果\n\n" + "\n".join(search_md))
        elif isinstance(evidence, str) and evidence.strip():
            # 依据在 evidence 里；摘要“检出 N 段”只是元信息。
            pass
        elif res.summary:
            summary_md.append(res.summary if len(got) == 1
                              else f"- {res.summary}")
        if isinstance(table, list) and table and isinstance(table[0], dict):
            keys = list(table[0].keys())
            if len(got) > 1:
                rows_md.append(f"### {sids[idx]}")
            rows_md.append("| " + " | ".join(str(labels.get(k, k)) for k in keys) + " |")
            rows_md.append("| " + " | ".join("---" for _ in keys) + " |")
            for row in table[:50]:
                rows_md.append("| " + " | ".join(str(row.get(k, "")) for k in keys) + " |")
        elif res.frame is not None:
            try:
                frame = res.frame.head(50)
                heads = [str(labels.get(c, c)) for c in frame.columns]
                if len(got) > 1:
                    rows_md.append(f"### {sids[idx]}")
                rows_md.append("| " + " | ".join(heads) + " |")
                rows_md.append("| " + " | ".join("---" for _ in heads) + " |")
                for _, row in frame.iterrows():
                    rows_md.append("| " + " | ".join(str(v) for v in row.tolist()) + " |")
            except Exception:  # noqa: BLE001
                pass

        # 检索类结果（kb_search）：依据全在 data.evidence 里，没有 table / frame。
        # 不认它的话，"把检索到的规定整理成文档"就只能拿到一句"检出 N 段"。
        # evidence 的每段以「资料N｜文档 › 标题（第 k 块）」开头，转成 ### 小节。
        # 多步合并时编号要接着上一步往下排，否则两份证据都叫「资料1」，读者没法引用。
        if data.get("truncated"):
            note_md.append("- 源文本还有后续内容，当前只取到前一段；"
                           "需要完整内容时用 offset 继续读")
        ev = data.get("evidence")
        if isinstance(ev, str) and ev.strip():
            offset = ev_offset

            def _renum(m: re.Match, base: int = offset) -> str:
                return f"### 资料{int(m.group(1)) + base} · {m.group(2)}"

            ev_parts.append(re.sub(
                r"^资料(\d+)｜(.+?)（第 \d+ 块[^）]*）$", _renum, ev.strip(), flags=re.M,
            ))
            ev_offset += len(res.data.get("hits") or [])
        note_md.extend(f"- {n}" for n in res.notes)

    blocks: list[str] = []
    if summary_md:
        blocks.append("## 结果\n\n" + "\n".join(summary_md))
    if text_md:
        blocks.append("## 正文\n\n" + "\n\n".join(text_md))
    if rows_md:
        blocks.append("## 明细\n\n" + "\n".join(rows_md))
    if ev_parts:
        blocks.append("## 检索到的原文\n\n" + "\n\n".join(ev_parts))
    if note_md:
        blocks.append("## 备注\n\n" + "\n".join(note_md))

    # 段与段之间空一行：md 里 `## 标题` 紧贴上一行不成节（实测渲染成一坨）
    return ("\n\n".join(blocks).strip(), "")


def _write_file(
    ctx: ToolContext, path: str, content: str = "", from_step: str = "",
    overwrite: bool = False
) -> ToolResult:
    if not getattr(ctx, "allow_write", True):
        return ToolResult(
            ok=False, error_code="REMOTE_WRITE_DENIED",
            error="远程任务没有写入租约，不能写文件。请到电脑「设置 → 远程」开启 30 分钟临时写入。",
        )
    # 用某一步的结果生成正文：模型不必、也不该自己编数字
    if (from_step or "").strip():
        body, err = _body_from_step(ctx, from_step)
        if err:
            return ToolResult(ok=False, error_code="NO_STEP_RESULT", error=err)
        content = (content.strip() + "\n\n" + body).strip() if content.strip() else body
    if not (content or "").strip():
        return ToolResult(
            ok=False, error_code="EMPTY_CONTENT",
            error="文件内容是空的：要么在 content 里写正文，要么用 from_step 指定某一步的结果",
        )
    # 相对路径按扩展名落到 output/docs/text、output/code 等分类目录；
    # 显式 output2/ 仍写第二个写区。绝对路径/.. 由规则拒绝。
    try:
        target = output_path(ctx, path)
    except OutputNameError as e:
        return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    rel = ctx.sandbox.rel(target)

    # 内容一模一样就别问、也别重写（2026-10-31 实测）：
    # 用户重跑同一条任务时，覆盖确认会被拒绝 → 触发一次 30~40 秒的重规划，
    # 模型于是改写成 summary_v2.md —— 用户要的文件名没变，却多出一个副本。
    # 内容相同等于"没有数据会被破坏"，这道确认没有意义。
    # **必须放在确认之前**：放后面等于白写，确认早把那一步拦掉了。
    encoding = "utf-8"
    if target.exists():
        encoding = _detect_text_encoding(target)
    if target.exists() and not overwrite:
        try:
            if target.stat().st_size <= MAX_TEXT_BYTES and \
                    target.read_text(encoding=encoding) == content:
                return ToolResult(
                    ok=True,
                    data={"path": rel, "bytes": len(content.encode("utf-8")),
                          "unchanged": True},
                    summary=f"{rel} 内容与上次完全相同，未重复写入",
                    artifacts=[rel],
                )
        except (OSError, UnicodeDecodeError):
            pass          # 读不出来（编码不同/被占用）就照常走确认流程

    if target.exists():
        # 覆盖会丢数据，必须让人点头。`overwrite=true` 只是模型声明“我知道
        # 要覆盖”，不能替代用户授权（模型可以自己填这个参数）。
        approved = ctx.confirm(
            {
                "kind": "overwrite",
                "path": rel,
                "size": target.stat().st_size,
            }
        )
        if not approved:
            return ToolResult(
                ok=False,
                error_code="USER_REJECTED",
                error=f"用户拒绝覆盖 {rel}，请换一个文件名",
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        from ..atomic import atomic_write_text
        atomic_write_text(target, content, encoding=encoding)
    except OSError as e:
        return ToolResult(
            ok=False,
            error_code="FILE_LOCKED" if isinstance(e, PermissionError) else "WRITE_FAILED",
            error=f"写不进 {rel}：{e}（如果文件正被占用，先关闭再试）")
    preview = " ".join(str(content or "").split())[:200]
    summary = f"已写入 {rel}（{len(content.encode('utf-8'))} 字节）"
    if preview:
        summary += f"；正文：{preview}"
    return ToolResult(
        ok=True,
        data={"path": rel, "bytes": len(content.encode("utf-8")),
              "from_step": from_step, "content_chars": len(content)},
        summary=summary,
        artifacts=[rel],
    )


TOOLS = [
    Tool(
        name="list_dir",
        description="列出读区/写区里的文件，用来发现可用的数据文件（不填路径给两个区的概览）",
        category="read",
        args_model=ListDirArgs,
        fn=_list_dir,
    ),
    Tool(
        name="read_table",
        description="读取 csv/tsv/xlsx 表格，返回形状、列名、类型和前几行样本；Excel 可指定 sheet",
        category="read",
        args_model=ReadTableArgs,
        fn=_read_table,
    ),
    Tool(
        name="read_text",
        description="读取文本类文件（txt/md/json/jsonl/log/csv 等）：读开头、按行偏移继续读，或只搜关键词所在行",
        category="read",
        args_model=ReadTextArgs,
        fn=_read_text,
    ),
    Tool(
        name="search_files",
        description="在读区里按文件名通配符找文件，可选在文件内容里搜关键词（找不到数据放哪时用）",
        category="read",
        args_model=SearchFilesArgs,
        fn=_search_files,
    ),
    Tool(
        name="write_file",
        description="把文本写成 output/ 目录下的文件（只允许写 output/，覆盖已有文件需用户确认）",
        category="render",
        args_model=WriteFileArgs,
        fn=_write_file,
        # 覆盖已有文件要弹确认，所以不能和其它步骤并行（确认只有一个槽位）
        interactive=True,
        write=True,
    ),
]
