"""把产物转成能直接看的 HTML（预览用）。

浏览器自己会渲染 HTML / SVG / PDF，但 docx / xlsx / csv 打开就是下载。
这里在服务端做一次**只读**转换：Word 转段落与表格、Excel/CSV 转表格，
生成一页轻量 HTML 给 iframe 用。

两个原则：
1. 只读，绝不改原文件；
2. 有上限（行数/列数/字符数），别让一个 5 万行的表把预览页拖死。

外部来源：docx / xlsx 的解析只有 python-docx（MIT）与 openpyxl（MIT），
转 HTML 的逻辑与 `PAGE` 模板是本文件自写 —— 没有引入 mammoth、docx-preview、
SheetJS 这类开源转换器的代码或产物。
"""
from __future__ import annotations

import csv
import html
import json
import struct
import zipfile
from pathlib import Path

PREVIEW_ROWS = 200        # 表格预览最多几行
PREVIEW_COLS = 30         # 最多几列
PREVIEW_CHARS = 60000     # 文本类最多读多少字符
PREVIEW_BYTES = 8 * 1024 * 1024   # 单个文件最多读这么多字节，避免预览把内存打满
_MAX_OFFICE_BYTES = 32 * 1024 * 1024       # docx/xlsx 压缩包本身上限
_MAX_OFFICE_UNPACKED = 128 * 1024 * 1024   # 解压后总大小上限（防 zip 炸弹）
_MAX_OFFICE_ENTRIES = 20000


def zip_entry_count(path: Path) -> int | None:
    """不打开 zip、只看 EOCD，先拿到条目总数。

    `zipfile.ZipFile(...)` 在构造时就会把整个中央目录读进内存；一个刻意做成
    几万条目的文件，哪怕在 `_office_guard` 里马上判断"条目太多"，也已经分配过了。
    这里直接读文件尾 64KB 的 EOCD，在物化前先挡掉异常包。zip64（计数 0xFFFF）
    一律按"超过上限"处理 —— 预览本来就不需要那么大的包。
    """
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size < 22:
                return 0
            f.seek(max(0, size - 65557))
            tail = f.read()
    except OSError:
        return None
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + 22 > len(tail):
        return None
    count = struct.unpack_from("<H", tail, pos + 10)[0]
    return 0x10000 if count == 0xFFFF else int(count)


def _office_guard(path: Path) -> str:
    """docx/xlsx 是 zip：先看压缩包大小、条目数、解压总量，再交给解析库。"""
    try:
        size = path.stat().st_size
    except OSError:
        return "文件读不到"
    if size > _MAX_OFFICE_BYTES:
        return f"文件有 {size / 1048576:.0f}MB，超过预览上限"
    entries = zip_entry_count(path)
    if entries is not None and entries > _MAX_OFFICE_ENTRIES:
        return "压缩包里的条目太多，已跳过预览"
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if len(infos) > _MAX_OFFICE_ENTRIES:
                return "压缩包里的条目太多，已跳过预览"
            total = 0
            for info in infos:
                total += max(0, int(info.file_size))
                if total > _MAX_OFFICE_UNPACKED:
                    break
    except (OSError, zipfile.BadZipFile):
        return "这不是有效的 Office 文件"
    if total > _MAX_OFFICE_UNPACKED:
        return f"解压后约 {total / 1048576:.0f}MB，超过预览上限"
    return ""


def _read_text_head(path: Path) -> tuple[str, bool]:
    """读文本预览：最多读 PREVIEW_BYTES，返回 (文本, 是否被截断)。

    以前直接 `read_text()` 整份读入；一个几百 MB 的日志点一下预览就能把
    进程内存顶上去。这里只取头部，编码仍按常见顺序尝试。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return "", False
    truncated = size > PREVIEW_BYTES
    try:
        with path.open("rb") as f:
            raw = f.read(PREVIEW_BYTES)
    except OSError:
        return "", False
    for enc in ("utf-8-sig", "gbk", "utf-8", "latin-1"):
        try:
            return raw.decode(enc), truncated
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), truncated


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>
  :root{{--ink:#1F2328;--ink2:#5F5E5A;--ink3:#8A8A85;--line:#E8E8E4;--soft:#F7F7F4;--brand:#185FA5}}
  *{{box-sizing:border-box}}
  body{{margin:0;padding:26px 30px;background:#fff;color:var(--ink);
    font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB",-apple-system,sans-serif;
    font-size:14px;line-height:1.75}}
  .hd{{display:flex;align-items:center;gap:10px;margin-bottom:6px}}
  .kind{{font-size:11px;letter-spacing:.06em;color:var(--brand);background:#EEF4FB;
    border:1px solid #D9E6F7;border-radius:5px;padding:2px 7px}}
  h1{{font-size:19px;font-weight:600;margin:0}}
  .meta{{color:var(--ink3);font-size:12px;margin-bottom:20px}}
  h2{{font-size:14.5px;font-weight:600;margin:22px 0 8px}}
  p{{margin:0 0 10px}}
  ul{{margin:0 0 12px;padding-left:20px}}
  li{{margin:2px 0}}
  table{{border-collapse:collapse;font-size:12.5px;margin:8px 0 18px}}
  /* 不能用 table-layout:fixed：等宽会把「日期」「区域」压成一个字。
     自动布局 + 单元格最大宽度，列宽的由内容决定，长文本给省略号。 */
  th,td{{border:1px solid var(--line);padding:5px 8px;text-align:left;
    white-space:nowrap;max-width:260px;overflow:hidden;text-overflow:ellipsis}}
  th{{background:var(--soft);color:var(--ink2);font-weight:600}}
  tr:nth-child(even) td{{background:#FCFCFA}}
  pre{{background:var(--soft);border:1px solid var(--line);border-radius:8px;
    padding:12px 14px;font-size:12.5px;line-height:1.65;overflow:auto;white-space:pre-wrap;
    word-break:break-word;font-family:Consolas,"Cascadia Mono",monospace}}
  /* 图片预览：居中 + 浅底 + 投影，透明 PNG 也能看清边界；64vh 封顶防止大图撑爆面板 */
  .imgwrap{{margin:4px 0 0;padding:14px;background:var(--soft);border:1px solid var(--line);
    border-radius:8px;display:flex;justify-content:center;align-items:center}}
  .imgwrap img{{max-width:100%;max-height:64vh;display:block;border-radius:4px;
    box-shadow:0 1px 3px rgba(0,0,0,.08)}}
  .tip{{color:var(--ink3);font-size:12px;margin-top:10px}}
</style></head><body>
<div class="hd"><span class="kind">{kind}</span><h1>{title}</h1></div>
<div class="meta">{meta}</div>
{body}
</body></html>"""


def _esc(v) -> str:
    return html.escape(str(v), quote=True)


def _page(kind: str, title: str, meta: str, body: str) -> str:
    return PAGE.format(kind=_esc(kind), title=_esc(title), meta=_esc(meta), body=body)


def _table_html(rows: list[list[str]], note: str = "") -> str:
    if not rows:
        return "<p>（这张表是空的）</p>"
    head, body = rows[0], rows[1:]
    th = "".join(f"<th>{_esc(c)}</th>" for c in head[:PREVIEW_COLS])
    trs = []
    for r in body[:PREVIEW_ROWS]:
        tds = "".join(f"<td title=\"{_esc(c)}\">{_esc(c)}</td>" for c in r[:PREVIEW_COLS])
        trs.append(f"<tr>{tds}</tr>")
    tip = f'<div class="tip">{_esc(note)}</div>' if note else ""
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(trs)}</tbody></table>{tip}"


def _preview_docx(path: Path) -> str:
    from docx import Document

    bad = _office_guard(path)
    if bad:
        return _page("DOCX", path.name, "预览已跳过", f"<p>{_esc(bad)}</p>")
    doc = Document(str(path))
    parts: list[str] = []
    chars = 0
    truncated = False
    for i, p in enumerate(doc.paragraphs):
        if i >= 2000 or chars >= 200_000:
            truncated = True
            break
        text = (p.text or "").strip()
        if not text:
            continue
        chars += len(text)
        style = (p.style.name or "").lower()
        if "heading" in style or "title" in style:
            parts.append(f"<h2>{_esc(text)}</h2>")
        elif "list" in style:
            parts.append(f"<li>{_esc(text)}</li>")
        else:
            parts.append(f"<p>{_esc(text)}</p>")
    # 相邻的 <li> 包进 <ul>
    merged, buf = [], []
    for chunk in parts:
        if chunk.startswith("<li>"):
            buf.append(chunk)
            continue
        if buf:
            merged.append("<ul>" + "".join(buf) + "</ul>")
            buf = []
        merged.append(chunk)
    if buf:
        merged.append("<ul>" + "".join(buf) + "</ul>")

    for ti, t in enumerate(doc.tables):
        if ti >= 50 or chars >= 200_000:
            truncated = True
            break
        rows = []
        for row in t.rows:
            cells = [cell.text.strip() for cell in row.cells]
            chars += sum(len(x) for x in cells)
            rows.append(cells)
            if chars >= 200_000:
                truncated = True
                break
        merged.append(_table_html(rows))

    body = "".join(merged) or "<p>（空文档）</p>"
    if truncated:
        body += "<p class=\"muted\">文档过大，预览只显示前 2000 段 / 50 张表 / 20 万字符。</p>"
    return _page("DOCX", path.name,
                 f"{len(doc.paragraphs)} 段 · {len(doc.tables)} 张表 · 只读预览"
                 + ("（已截断）" if truncated else ""),
                 body)


def _preview_xlsx(path: Path) -> str:
    from openpyxl import load_workbook

    bad = _office_guard(path)
    if bad:
        return _page("XLSX", path.name, "预览已跳过", f"<p>{_esc(bad)}</p>")
    wb = load_workbook(str(path), read_only=True, data_only=True)
    sheets = wb.sheetnames
    ws = wb[sheets[0]]
    rows: list[list[str]] = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i > PREVIEW_ROWS:
            break
        rows.append(["" if v is None else str(v) for v in row])
    total = max(ws.max_row or 0, len(rows))
    wb.close()

    note = f"共 {total} 行 · 预览前 {max(len(rows) - 1, 0)} 行"
    if len(sheets) > 1:
        note += f" · 工作簿共 {len(sheets)} 个 sheet：{'、'.join(sheets[:8])}"
    return _page("XLSX", path.name, f"工作表 {sheets[0]} · {note}", _table_html(rows, note))


def _preview_csv(path: Path, suffix: str) -> str:
    text, truncated = _read_text_head(path)
    delim = "\t" if suffix == ".tsv" else ","
    rows = []
    for i, row in enumerate(csv.reader(text.splitlines(), delimiter=delim)):
        if i > PREVIEW_ROWS:
            break
        rows.append(row)
    note = f"共 {len(text.splitlines())} 行 · 预览前 {max(len(rows) - 1, 0)} 行"
    if truncated:
        note += f" · 只读取了前 {PREVIEW_BYTES // 1024 // 1024} MB"
    return _page("CSV", path.name, note, _table_html(rows, note))


def _preview_text(path: Path, suffix: str) -> str:
    text, truncated = _read_text_head(path)
    if suffix == ".json":
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass
    clipped = text[:PREVIEW_CHARS]
    tail = "" if len(text) <= PREVIEW_CHARS else f"\n\n……（只显示前 {PREVIEW_CHARS} 个字符）"
    if truncated:
        tail += f"\n……（文件较大，只读取了前 {PREVIEW_BYTES // 1024 // 1024} MB）"
    return _page(suffix.lstrip(".").upper(), path.name,
                 f"{len(text.splitlines())} 行 · 只读预览",
                 f"<pre>{_esc(clipped + tail)}</pre>")


_IMAGE_SUFFIX = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".ico": "image/x-icon", ".avif": "image/avif",
}
_MAX_IMAGE_BYTES = 8 * 1024 * 1024


def _preview_image(path: Path) -> str:
    """图片：内联成 data: 塞进一页 HTML。

    为什么不把原文件直接丢给 iframe：那样透明背景会贴在面板左上角，小图也铺不开，
    而且响应头是 octet-stream 时浏览器会直接弹下载、预览区一片空白。
    包一层能居中、给浅底和投影，和表格/文档的观感一致。
    """
    import base64

    size = path.stat().st_size
    if size > _MAX_IMAGE_BYTES:
        return _page("IMAGE", path.name, f"{size / 1048576:.1f} MB",
                     "<p>这张图超过 8 MB —— 为了不把预览页拖死，这里不显示原图。"
                     "点右上角「下载」看完整版。</p>")
    mime = _IMAGE_SUFFIX[path.suffix.lower()]
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    body = (f'<div class="imgwrap"><img alt="{_esc(path.name)}" '
            f'src="data:{mime};base64,{b64}"></div>')
    return _page("IMAGE", path.name, f"{max(1, round(size / 1024))} KB · {mime}", body)


def _preview_unknown(path: Path) -> str:
    """真没法在应用里显示的类型（zip / exe / 未知后缀）给一页说明。

    原来这里返回 None，`/api/preview` 就回 octet-stream，iframe 收到
    Content-Disposition 会直接弹下载 —— 用户看到预览区一片空白，以为坏了。
    宁可明说"这个类型预览不了"，并告诉他去哪下载。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return _page("FILE", path.name, "文件信息读不到",
                     "<p>这个文件可能已经被移动或删除，刷新列表后再试。</p>")
    label = path.suffix.lower().lstrip(".") or "无后缀"
    return _page("FILE", path.name, f"{max(1, round(size / 1024))} KB · {label}",
                 "<p>这个类型在应用里没有预览器。可以直接看的格式有："
                 "HTML、SVG、PDF、图片（PNG/JPG/GIF/WebP/BMP/ICO/AVIF）、"
                 "Word（.docx）、Excel（.xlsx/.xlsm）、CSV/TSV、Markdown、"
                 "文本、JSON/YAML；音视频用专门播放器。</p>"
                 "<p>点右上角「下载」保存到本地再打开。</p>")


def preview_html(path: Path) -> str | None:
    """支持预览的类型返回整页 HTML；浏览器自己渲染的格式返回 None。

    HTML/HTM/SVG 由前端直接走 `/api/file?download=0`，这里若再生成一页说明
    反而会与「支持列表」自相矛盾（用户明明能看，却被告诉"没有预览器"）。
    PDF 同理交给浏览器阅读器。
    """
    suffix = path.suffix.lower()
    try:
        if suffix == ".docx":
            return _preview_docx(path)
        if suffix in (".xlsx", ".xlsm"):
            return _preview_xlsx(path)
        if suffix in (".csv", ".tsv"):
            return _preview_csv(path, suffix)
        if suffix in (".txt", ".md", ".markdown", ".log", ".json", ".jsonl", ".yml", ".yaml"):
            return _preview_text(path, suffix)
    except Exception as e:  # noqa: BLE001
        return _page("PREVIEW", path.name, "预览失败", f"<p>这个文件打不开：{_esc(type(e).__name__)}: {_esc(e)}</p>")
    if suffix in _IMAGE_SUFFIX:
        try:
            return _preview_image(path)
        except Exception as e:  # noqa: BLE001
            return _page("IMAGE", path.name, "预览失败", f"<p>这张图读不出来：{_esc(type(e).__name__)}</p>")
    if suffix in (".pdf", ".html", ".htm", ".svg"):
        return None
    return _preview_unknown(path)
