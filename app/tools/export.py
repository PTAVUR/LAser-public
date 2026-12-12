"""成品导出：Excel / CSV / Word / PDF。

和 `render_report` 的分工得说清楚，否则模型会拿一个工具硬套所有需求：

- `render_report` → **网页**报告，点开就能看（演示、汇报）
- `export_table`  → 数据文件，进 Excel 继续算
- `export_document` → **交付文档**，进 Word 改、打印成 PDF 发给别人

排版全部在这边定：模型只给标题和正文，字体字号、表头样式、分页都由代码保证。
让模型直接吐 docx/PDF 的排版指令，成品质量会随机的 —— 这是 render_report 就定下的规矩。

## 外部来源与许可

- **库**：pandas（BSD-3）、openpyxl（MIT）、python-docx（MIT）、fpdf2（**LGPL-3.0**，
  见 `requirements.txt` 顶部的分发注意）。排版代码全在本文件，没有套用任何
  「pandas 转 docx」之类的开源模板。
- **字体**：只**读取**系统已装的 `C:/Windows/Fonts/*.ttf`（黑体/等线/楷体/仿宋）并嵌入
  生成的 PDF，字体文件不随程序打包、不再分发。Windows 自带字体的商用授权范围以
  微软的许可为准；对外发布 PDF 前请自行确认。
- docx 里指定的「微软雅黑」只是字体名，由打开文档的机器自行解析，同样不携带字体文件。
"""
from __future__ import annotations

import datetime as _dt
import os
import re
from pathlib import Path
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, Field

from ..output_layout import OutputNameError, output_path, safe_stem
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from ._columns import display_frame

MAX_TABLE_ROWS = 5000        # xlsx 落盘上限，再多就提示换 csv
EMBED_ROWS = 30              # 文档里嵌表的行数上限（docx/pdf 都别塞成几十页）
EMBED_COLS = 10
FONT_CANDIDATES = (
    r"C:\Windows\Fonts\simhei.ttf",    # 黑体，最常见的 TTF 中文字体
    r"C:\Windows\Fonts\Deng.ttf",      # 等线
    r"C:\Windows\Fonts\simkai.ttf",    # 楷体
    r"C:\Windows\Fonts\simfang.ttf",   # 仿宋
)


def _stamp() -> str:
    return f"{_dt.datetime.now():%Y-%m-%d %H:%M}"


def _out_path(ctx: ToolContext, filename: str, default: str, suffix: str) -> Path:
    """决定导出文件落在哪个分类目录。

    默认按产物类型分：docs/word、docs/pptx、docs/pdf、data/excel、data/csv…
    `filename` 里可以带子目录（如 `docs/pptx/季度汇报/主稿.pptx`），但仍必须
    遵守 output_layout 的命名规则，不能绝对路径/`..`/Windows 保留名。
    `output2/...` 这种显式挂载点会落到第二个写区，同时保留分类子目录。
    """
    name = (filename or "").strip() or default
    try:
        return output_path(ctx, name, suffix=suffix, claim=True)
    except OutputNameError as e:
        raise SandboxError(str(e), code="BAD_ARGS") from e
    except SandboxError:
        raise


def _load_frame(ctx: ToolContext, source: str) -> pd.DataFrame:
    return ctx.load_frame(source)


def _clean_cell(v: Any) -> Any:
    """DataFrame 里常见的 NaN / Timestamp 直接写进文件会变难看，先归一化。"""
    if v is None:
        return ""
    if isinstance(v, float) and pd.isna(v):
        return ""
    if isinstance(v, (pd.Timestamp, _dt.datetime)):
        return v.strftime("%Y-%m-%d %H:%M")
    return v


# ─────────────────────────────────────────────────────────────
# 表格：xlsx / csv
# ─────────────────────────────────────────────────────────────
class ExportTableArgs(BaseModel):
    source: str = Field(description="上游步骤 id（如 s2）或数据文件路径（如 data/sales.csv）")
    filename: str = Field(default="数据表.xlsx", description="输出文件名")
    format: Literal["xlsx", "csv"] = Field(default="xlsx", description="xlsx 适合交给人看，csv 适合再导入")
    sheet_name: str = Field(default="数据", description="Excel 的工作表名")
    max_rows: int = Field(default=MAX_TABLE_ROWS, ge=1, le=100000, description="最多写多少行")


def _export_table(
    ctx: ToolContext,
    source: str,
    filename: str = "数据表.xlsx",
    format: str = "xlsx",
    sheet_name: str = "数据",
    max_rows: int = MAX_TABLE_ROWS,
) -> ToolResult:
    try:
        df = _load_frame(ctx, source)
    except SandboxError as e:
        # 路径不存在 / 越界：保留它自己的错误码，别一律折成参数错误
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    except FileNotFoundError:
        return ToolResult(ok=False, error_code="NOT_FOUND", error=f"取不到数据：{source}")
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"取不到数据 {source}：{type(e).__name__}: {e}")

    if df is None or len(df) == 0:
        return ToolResult(ok=False, error_code="EMPTY_DATA", error="这份数据是空的，导出去没意义")

    truncated = len(df) > max_rows
    part = df.head(int(max_rows)).map(_clean_cell) if hasattr(df, "map") else df.head(int(max_rows)).applymap(_clean_cell)

    # CSV/Excel 公式注入：以 = + - @ 开头的单元格在 Excel 里会被当公式执行。
    # 统一加一个单引号前缀，让它是纯文本；列头同样处理。
    def _no_formula(v):
        if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + v
        return v
    safe = part.map(_no_formula) if hasattr(part, "map") else part.applymap(_no_formula)
    safe.columns = [_no_formula(c) for c in safe.columns]

    if format == "csv":
        try:
            out = _out_path(ctx, filename, "数据表.csv", ".csv")
        except SandboxError as e:
            return ToolResult(ok=False, error_code=e.code, error=str(e))
        tmp = out.with_name(f".{out.stem}.{os.getpid()}.tmp{out.suffix}")
        try:
            safe.to_csv(tmp, index=False, encoding="utf-8-sig")   # BOM：Excel 双击不乱码
            if tmp.stat().st_size <= 0:
                raise OSError("写入后是 0 字节")
            os.replace(tmp, out)
        except Exception as e:  # noqa: BLE001
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            try: out.unlink(missing_ok=True)
            except OSError: pass
            return ToolResult(
                ok=False,
                error_code="FILE_LOCKED" if isinstance(e, PermissionError) else "EXPORT_FAILED",
                error=f"写不进 {out.name}：{e}（如果文件正被 Excel 打开，先关掉再试）")
    else:
        try:
            out = _out_path(ctx, filename, "数据表.xlsx", ".xlsx")
        except SandboxError as e:
            return ToolResult(ok=False, error_code=e.code, error=str(e))
        # 写盘用"人话列名"：内部列名是 value，直接落盘用户看不懂（2026-10-31）
        shown = display_frame(safe)
        tmp = out.with_name(f".{out.stem}.{os.getpid()}.tmp{out.suffix}")
        try:
            with pd.ExcelWriter(tmp, engine="openpyxl") as writer:
                shown.to_excel(writer, index=False, sheet_name=(sheet_name or "数据")[:31])
                ws = writer.sheets[(sheet_name or "数据")[:31]]
                _style_sheet(ws, shown)
            if tmp.stat().st_size <= 0:
                raise OSError("写入后是 0 字节")
            os.replace(tmp, out)
        except Exception as e:  # noqa: BLE001
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            try: out.unlink(missing_ok=True)
            except OSError: pass
            return ToolResult(
                ok=False,
                error_code="FILE_LOCKED" if isinstance(e, PermissionError) else "EXPORT_FAILED",
                error=f"写不进 {out.name}：{e}（如果文件正被 Excel 打开，先关掉再试）")

    size = out.stat().st_size
    warnings = []
    if truncated:
        warnings.append(f"只导出了前 {max_rows} 行（共 {len(df)} 行）；要全量请改成 csv 或调大 max_rows")
    return ToolResult(
        ok=True,
        data={"artifact": out.name, "rows": int(len(part)), "cols": int(part.shape[1]),
              "bytes": size, "total_rows": int(len(df))},
        summary=f"导出 {out.name}：{len(part)} 行 × {part.shape[1]} 列（{size // 1024 or 1} KB）",
        warnings=warnings,
        artifacts=[ctx.sandbox.rel(out)],
    )


def _style_sheet(ws, part: pd.DataFrame) -> None:
    """表头加粗+底色、冻结首行、开筛选、按内容估列宽 —— 打开就是能用的表。"""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_fill = PatternFill("solid", fgColor="EEF4FB")
    for col, name in enumerate(part.columns, 1):
        cell = ws.cell(row=1, column=col)
        cell.font = Font(bold=True, color="185FA5")
        cell.fill = head_fill
        cell.alignment = Alignment(vertical="center")
        # 列宽：中文按 2 个字宽估，上限 42 免得一列占满屏
        width = max([len(str(name))] + [len(str(v)) for v in part.iloc[:, col - 1].head(80)])
        ws.column_dimensions[get_column_letter(col)].width = min(max(8, width * 1.6), 42)
    ws.freeze_panes = "A2"
    if len(part.columns) > 1:
        ws.auto_filter.ref = ws.dimensions
    ws.row_dimensions[1].height = 22


# ─────────────────────────────────────────────────────────────
# 文档：docx / pdf
# ─────────────────────────────────────────────────────────────
class ExportDocArgs(BaseModel):
    format: Literal["docx", "pdf"] = Field(default="docx", description="docx 可编辑，pdf 适合直接发")
    title: str = Field(description="文档标题")
    content: str = Field(
        default="",
        description="正文。多行文本：'## 小标题' 作章节标题，'- ' 开头是列表，空行分段",
    )
    from_step: str = Field(
        default="",
        description=("把某一步的结果整理成正文（如检索、聚合步骤的 id）。"
                     "多步用逗号连接（\"s1,s2\"），各步的同名小节会合并成一节。"
                     "内容来自那一步的真实结果，比自己写 content 可靠 —— "
                     "规划时你还没看到结果，写出来的数字只能是猜的"),
    )
    tables: list[str] = Field(
        default_factory=list,
        description="要嵌进文档的表格所在步骤 id（最多 3 个，如 [\"s3\"]）",
    )
    filename: str = Field(default="", description="输出文件名，留空按标题生成")


def _is_table_row(line: str) -> bool:
    t = line.strip()
    return t.startswith("|") and t.endswith("|") and t.count("|") >= 2


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _blocks(content: str) -> list[tuple[str, object]]:
    """把多行文本拆成（类型, 内容）：h1 / h2 / bullet / table / para。

    `###` 当二级标题、连续的 `|…|` 行当表格 —— 这两种结构在 `from_step` 拼出来的
    正文里必然出现（证据小节 + 原文里的表格）。不认它们，Word 里就会原样印出
    「### 资料1」和一排竖线，等于把 markdown 当纯文本排版了。
    """
    out: list[tuple[str, object]] = []
    lines = (content or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            i += 1
            continue
        if re.match(r"^#{1,2}\s+", line):
            out.append(("h1", re.sub(r"^#+\s*", "", line).strip()))
        elif re.match(r"^#{3,6}\s+", line):
            out.append(("h2", re.sub(r"^#+\s*", "", line).strip()))
        elif re.match(r"^\s*[-*]\s+", line):
            out.append(("bullet", re.sub(r"^\s*[-*]\s+", "", line).strip()))
        elif _is_table_row(line):
            rows: list[list[str]] = []
            while i < len(lines) and _is_table_row(lines[i].rstrip()):
                cells = _cells(lines[i].rstrip())
                # 丢掉 `|---|---|` 分隔行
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


def _rich(paragraph, text: str) -> None:
    """把 `**粗体**` 拆成独立 run，其余原样写。

    模型写正文习惯带 markdown 星号，直接印出来就是满屏 `**`。只认粗体这一种，
    够用又不会误伤文本里的乘号、指针符号（`*` 在技术文档里太常见）。
    """
    pos = 0
    for m in re.finditer(r"\*\*(.+?)\*\*", text or ""):
        if m.start() > pos:
            paragraph.add_run(text[pos:m.start()])
        run = paragraph.add_run(m.group(1))
        run.bold = True
        pos = m.end()
    if pos < len(text or ""):
        paragraph.add_run(text[pos:])


def _plain(text: str) -> str:
    """PDF 那条路径用：pdf 的 multi_cell 不吃富文本，把星号去掉再写。"""
    return re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")


def _tables_for_doc(ctx: ToolContext, sources: list[str]
                    ) -> tuple[list[tuple[str, pd.DataFrame]], list[str], list[str]]:
    frames, warnings = [], []
    notes: list[str] = []          # 只给人看，不触发重规划
    for sid in (sources or [])[:3]:
        try:
            df = _load_frame(ctx, sid)
        except Exception as e:  # noqa: BLE001
            warnings.append(f"表格 {sid} 没取到，已跳过（{type(e).__name__}）")
            continue
        if df is None or len(df) == 0:
            # 数据本身是空的，重规划也变不出行来（2026-10-31）
            notes.append(f"表格 {sid} 是空的，已跳过")
            continue
        if len(df) > EMBED_ROWS:
            # 文档已经生成，重规划还是只嵌这么多（2026-10-31）
            notes.append(f"表格 {sid} 有 {len(df)} 行，文档里只嵌了前 {EMBED_ROWS} 行")
        frames.append((sid, df.head(EMBED_ROWS).iloc[:, :EMBED_COLS]))
    return frames, warnings, notes


def _docx(ctx: ToolContext, args: ExportDocArgs, frames) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    title = doc.add_paragraph()
    run = title.add_run(args.title.strip() or "报告")
    run.font.size = Pt(20)
    run.font.bold = True
    run.font.color.rgb = RGBColor(0x1F, 0x23, 0x28)

    meta = doc.add_paragraph()
    meta_run = meta.add_run(f"LAser · 生成于 {_stamp()}")
    meta_run.font.size = Pt(9)
    meta_run.font.color.rgb = RGBColor(0x8A, 0x8A, 0x85)
    meta.alignment = WD_ALIGN_PARAGRAPH.LEFT

    for kind, body in _blocks(args.content):
        if kind == "h1":
            doc.add_heading(str(body), level=1)
        elif kind == "h2":
            doc.add_heading(str(body), level=2)
        elif kind == "table":
            rows = body if isinstance(body, list) else []
            if not rows:
                continue
            ncol = max(len(r) for r in rows)
            tbl = doc.add_table(rows=0, cols=ncol)
            tbl.style = "Table Grid"
            for ri, r in enumerate(rows):
                cells = tbl.add_row().cells
                for ci in range(ncol):
                    cells[ci].text = r[ci] if ci < len(r) else ""
                    if ri == 0:          # 首行当表头加粗
                        for para in cells[ci].paragraphs:
                            for run in para.runs:
                                run.font.bold = True
            # 表格下面空一行，否则下一段会紧贴表格边框
            doc.add_paragraph()
        elif kind == "bullet":
            _rich(doc.add_paragraph(style="List Bullet"), str(body))
        else:
            _rich(doc.add_paragraph(), str(body))

    for sid, frame in frames:
        cap = doc.add_paragraph()
        cap_run = cap.add_run(f"明细表（{sid}）")
        cap_run.font.bold = True
        frame = display_frame(frame)        # 表头写人话，别把内部列名 value 印给用户
        cols = [str(c) for c in frame.columns]
        table = doc.add_table(rows=1, cols=len(cols))
        table.style = "Table Grid"
        for i, c in enumerate(cols):
            cell = table.rows[0].cells[i]
            cell.text = c
            for para in cell.paragraphs:
                for r in para.runs:
                    r.font.bold = True
        for _, row in frame.iterrows():
            cells = table.add_row().cells
            for i, c in enumerate(cols):
                cells[i].text = str(_clean_cell(row[c]))

    return doc


def _pick_font() -> str:
    for f in FONT_CANDIDATES:
        if Path(f).exists():
            return f
    return ""


def _pdf(ctx: ToolContext, args: ExportDocArgs, frames):
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    font = _pick_font()
    if not font:
        raise FileNotFoundError(
            "系统里没找到可用的中文 TTF 字体（看了 simhei/Deng/simkai/simfang），PDF 会全是方块"
        )

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(16, 16, 16)
    pdf.set_auto_page_break(auto=True, margin=16)
    pdf.add_font("Hei", "", font)
    pdf.set_font("Hei", size=10.5)
    pdf.add_page()

    # 标题
    pdf.set_font("Hei", size=19)
    pdf.multi_cell(0, 9, args.title.strip() or "报告", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("Hei", size=9)
    pdf.set_text_color(138, 138, 133)
    pdf.cell(0, 6, f"LAser · 生成于 {_stamp()}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_text_color(31, 35, 40)
    pdf.ln(3)

    for kind, body in _blocks(args.content):
        if kind == "h1":
            pdf.ln(2)
            pdf.set_font("Hei", size=13)
            pdf.multi_cell(0, 8, _plain(str(body)), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Hei", size=10.5)
            pdf.ln(1)
        elif kind == "h2":
            pdf.ln(1.5)
            pdf.set_font("Hei", size=11.5)
            pdf.multi_cell(0, 7, _plain(str(body)), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Hei", size=10.5)
            pdf.ln(0.5)
        elif kind == "table":
            rows = body if isinstance(body, list) else []
            if not rows:
                continue
            ncol = max(len(r) for r in rows)
            grid = [[(r[c] if c < len(r) else "") for c in range(ncol)] for r in rows]
            try:
                with pdf.table(first_row_as_headings=True, line_height=5.4,
                               text_align="LEFT", padding=1.2) as table:
                    for row in grid:
                        table.row([_plain(x)[:40] for x in row])
            except Exception as e:  # noqa: BLE001 —— 表格画不出来别把整份文档带崩
                pdf.multi_cell(0, 6, f"（表格渲染失败：{type(e).__name__}）",
                               new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Hei", size=10.5)
            pdf.ln(1)
        elif kind == "bullet":
            pdf.set_font("Hei", size=10.5)
            pdf.multi_cell(0, 6.5, f"· {_plain(str(body))}",
                           new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        else:
            pdf.set_font("Hei", size=10.5)
            pdf.multi_cell(0, 6.5, _plain(str(body)), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)

    for sid, frame in frames:
        pdf.ln(2)
        pdf.set_font("Hei", size=11)
        pdf.cell(0, 7, f"明细表（{sid}）", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font("Hei", size=8.5)
        frame = display_frame(frame)        # 同上：PDF 里也别出现内部列名
        rows = [[str(c) for c in frame.columns]] + [
            [str(_clean_cell(v))[:40] for v in row] for _, row in frame.iterrows()
        ]
        try:
            with pdf.table(
                first_row_as_headings=True,
                line_height=5.4,
                text_align="LEFT",
                padding=1.2,
                headings_style=None,
            ) as table:
                for row in rows:
                    table.row(row)
        except Exception as e:  # noqa: BLE001
            pdf.multi_cell(0, 6, f"（表格 {sid} 渲染失败：{type(e).__name__}）")
        pdf.set_font("Hei", size=10.5)

    # 页脚页码
    pdf.set_font("Hei", size=8.5)
    pdf.set_text_color(150, 150, 145)
    pdf.set_y(-12)
    pdf.cell(0, 6, f"第 {pdf.page_no()} 页 · LAser 生成", align="C")
    return pdf


def _pdf_via_libreoffice(ctx: ToolContext, args: ExportDocArgs,
                         frames, out: Path) -> bool:
    """用 LibreOffice 把同一份 docx 转成 PDF；失败返回 False 让调用方回退。"""
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="laser-doc-"))
    try:
        doc = _docx(ctx, args, frames)
        src = tmp / "document.docx"
        doc.save(str(src))
        from ..libreoffice import to_pdf

        pdf = to_pdf(src)
        if not pdf.is_file() or pdf.stat().st_size < 1000:
            return False
        shutil.copyfile(pdf, out)
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _export_document(
    ctx: ToolContext,
    format: str = "docx",
    title: str = "",
    content: str = "",
    from_step: str = "",
    tables: list[str] | None = None,
    filename: str = "",
) -> ToolResult:
    args = ExportDocArgs(format=format, title=title, content=content,
                         from_step=from_step, tables=tables or [], filename=filename)
    if not args.title.strip():
        return ToolResult(ok=False, error_code="BAD_ARGS", error="标题不能为空")

    # 用某一步的真实结果补正文：检索/聚合类步骤在规划时还没有结果，
    # 让模型把数字写进 content 必然是编的，所以给它一条"引用步骤"的路。
    if (args.from_step or "").strip():
        from .fs import _body_from_step

        body, err = _body_from_step(ctx, args.from_step)
        if err:
            return ToolResult(ok=False, error_code="NO_STEP_RESULT", error=err)
        args.content = (args.content.strip() + "\n\n" + body).strip() if args.content.strip() else body

    if not args.content.strip() and not args.tables:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="正文和表格都为空，文档里没有内容")

    frames, warnings, notes = _tables_for_doc(ctx, args.tables)
    default_name = safe_stem(args.title, "报告", 24) + (
        ".pdf" if args.format == "pdf" else ".docx")
    try:
        out = _out_path(ctx, args.filename, default_name,
                        ".pdf" if args.format == "pdf" else ".docx")
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))

    renderer = "python-docx" if args.format != "pdf" else "fpdf2"
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    try:
        if args.format == "pdf":
            # 文档任务统一优先 LibreOffice：先做一份真实 docx，再让
            # LibreOffice 转 PDF，排版/分页/表格与在 Word 里打开一致。
            # 没装 LibreOffice 时才退回 fpdf2。
            if _pdf_via_libreoffice(ctx, args, frames, tmp):
                renderer = "libreoffice-kit"
            else:
                pdf = _pdf(ctx, args, frames)
                pdf.output(str(tmp))
        else:
            doc = _docx(ctx, args, frames)
            doc.save(str(tmp))
        # 同目录临时文件 + 原子替换：中途失败/断电不会留下半截 docx/pdf。
        os.replace(tmp, out)
    except FileNotFoundError as e:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        try: out.unlink(missing_ok=True)
        except OSError: pass
        return ToolResult(ok=False, error_code="FONT_MISSING", error=str(e))
    except PermissionError:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        try: out.unlink(missing_ok=True)
        except OSError: pass
        return ToolResult(ok=False, error_code="FILE_LOCKED",
                          error=f"{out.name} 打不开写入权限——大概是同名文件正在 Word/PDF 阅读器里开着")
    except Exception as e:  # noqa: BLE001
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        try: out.unlink(missing_ok=True)
        except OSError: pass
        return ToolResult(ok=False, error_code="EXPORT_FAILED",
                          error=f"生成失败：{type(e).__name__}: {e}")

    size = out.stat().st_size
    if size <= 0:
        try: out.unlink(missing_ok=True)
        except OSError: pass
        return ToolResult(ok=False, error_code="EXPORT_FAILED",
                          error="生成的文件是 0 字节，已清理，未登记为成品")
    # 与 render_report 同一纪律：summary 要带正文/来源，否则 verify 看不到 docx 里
    # 到底有没有数字，只会在“导出过 / 没导出”之间反复推演。
    body_preview = " ".join(str(args.content or "").split())[:220]
    summary = (f"导出 {out.name}（{args.format.upper()}，{size // 1024 or 1} KB，"
               f"{len(frames)} 张显式表）")
    if args.from_step.strip():
        summary += f"；正文来自步骤 {args.from_step}"
    if body_preview:
        summary += f"；正文：{body_preview}"
    return ToolResult(
        ok=True,
        data={"artifact": out.name, "format": args.format, "bytes": size,
              "tables": len(frames), "from_step": args.from_step,
              "renderer": renderer,
              "content_chars": len(str(args.content or ""))},
        summary=summary,
        warnings=warnings,
        notes=notes,
        artifacts=[ctx.sandbox.rel(out)],
    )


TOOLS = [
    Tool(
        name="export_table",
        description="把数据导出成 Excel（xlsx）或 CSV 文件，可下载、可继续在表格软件里编辑",
        category="render",
        args_model=ExportTableArgs,
        fn=_export_table,
        write=True,
    ),
    Tool(
        name="export_document",
        description="把文字内容（可带明细表）导出成 Word（docx）或 PDF 文档",
        category="render",
        args_model=ExportDocArgs,
        fn=_export_document,
        write=True,
    ),
]
