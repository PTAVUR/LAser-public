"""产物的分类目录与命名规则。

用户要的是「按用途分类」而不是「按每次运行建一个时间目录」：

    output/
      docs/word/       Word
      docs/pptx/       PowerPoint
      docs/pdf/        PDF
      docs/html/       网页报告
      docs/text/       md / txt / json
      data/excel/      xlsx
      data/csv/        csv
      code/            脚本、源码
      images/          图片
      media/audio/     音频
      media/video/     视频
      other/           其它

AI 可以在 `filename` 里写子目录（如 `docs/pptx/季度汇报/主稿.pptx`），
但每个路径段都要过命名规则：不能绝对路径、不能 `..`、不能用 Windows
非法字符、不能是 CON/PRN 等保留名、不能以点或空格结尾，深度/长度有上限。

分类只是默认值：模型显式写 `docs/pptx/...`、`data/excel/...` 时按它给的
子目录走；写 `docs/季度汇报/...`、`data/销售/...` 这种自定义子目录时，
自动补上正确的类型层（pptx / excel），既保住分类，又允许模型自己建目录。
"""
from __future__ import annotations

import re
from pathlib import Path

from .sandbox import SandboxError, claim_path

TOP_CATEGORIES = {"docs", "data", "code", "images", "media", "other"}
DOC_SUBS = {"word", "pptx", "pdf", "html", "text"}
DATA_SUBS = {"excel", "csv"}
MEDIA_SUBS = {"audio", "video"}
_SUBS_BY_TOP = {"docs": DOC_SUBS, "data": DATA_SUBS, "media": MEDIA_SUBS}

CATEGORY_BY_SUFFIX = {
    ".docx": "docs/word", ".doc": "docs/word",
    ".pptx": "docs/pptx", ".ppt": "docs/pptx", ".potx": "docs/pptx",
    ".pdf": "docs/pdf",
    ".html": "docs/html", ".htm": "docs/html", ".svg": "images",
    ".md": "docs/text", ".markdown": "docs/text", ".txt": "docs/text",
    ".json": "docs/text", ".jsonl": "docs/text",
    ".yml": "docs/text", ".yaml": "docs/text", ".log": "docs/text",
    ".xlsx": "data/excel", ".xlsm": "data/excel", ".xls": "data/excel",
    ".csv": "data/csv", ".tsv": "data/csv",
    ".png": "images", ".jpg": "images", ".jpeg": "images",
    ".gif": "images", ".webp": "images", ".bmp": "images",
    ".ico": "images", ".avif": "images",
    ".mp3": "media/audio", ".wav": "media/audio", ".m4a": "media/audio",
    ".aac": "media/audio", ".flac": "media/audio", ".ogg": "media/audio",
    ".mp4": "media/video", ".m4v": "media/video", ".webm": "media/video",
    ".mov": "media/video", ".mkv": "media/video", ".avi": "media/video",
}
_CODE_SUFFIX = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".h", ".cpp",
    ".cc", ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".bat", ".ps1",
    ".sql", ".vue", ".svelte", ".css", ".scss", ".jsonc", ".ipynb",
}
_INVALID_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class OutputNameError(ValueError):
    pass


def safe_stem(text: str, fallback: str = "结果", limit: int = 60) -> str:
    """把标题变成合法文件名主干（不改变用户显式给的文件名）。"""
    clean = str(text or "").replace("/", "_").replace("\\", "_")
    clean = _INVALID_CHARS.sub("_", clean).strip(" .")
    clean = re.sub(r"\s+", " ", clean).strip(" .")
    return clean[:limit].strip(" .") or fallback


def category_for(suffix: str) -> str:
    suffix = suffix.lower()
    if suffix in _CODE_SUFFIX:
        return "code"
    return CATEGORY_BY_SUFFIX.get(suffix, "other")


def _safe_segments(name: str, *, max_parts: int = 6, max_seg: int = 60,
                   max_total: int = 180) -> list[str]:
    raw = str(name or "").strip().replace("\\", "/")
    if not raw:
        raise OutputNameError("文件名不能为空")
    if raw.startswith("/") or raw.startswith("~") or re.match(r"^[A-Za-z]:", raw):
        raise OutputNameError("只能用 output/ 下的相对路径，不能写绝对路径")
    parts = [p.strip() for p in raw.split("/") if p.strip() not in ("", ".")]
    if not parts:
        raise OutputNameError("文件名不能为空")
    if ".." in parts:
        raise OutputNameError("路径不能包含 ..")
    if len(parts) > max_parts:
        raise OutputNameError(f"目录层级太深（最多 {max_parts} 层）")
    for part in parts:
        if _INVALID_CHARS.search(part):
            raise OutputNameError(f"文件名含非法字符：{part}")
        if part[-1] in " .":
            raise OutputNameError(f"文件名不能以点或空格结尾：{part}")
        if len(part) > max_seg:
            raise OutputNameError(f"单个文件名/目录名不能超过 {max_seg} 字：{part[:20]}…")
        stem = part.split(".", 1)[0].lower()
        if stem in _RESERVED:
            raise OutputNameError(f"这是 Windows 保留名，不能用作文件名：{part}")
    if len("/".join(parts)) > max_total:
        raise OutputNameError(f"整个相对路径太长（最多 {max_total} 字符）")
    return parts


def _with_category(parts: list[str], cat: str) -> list[str]:
    """把用户给的相对路径对齐到 `<大类>/<子类>/…`。"""
    cat_parts = cat.split("/")
    top = cat_parts[0]
    if not parts:
        return cat_parts
    if parts[0] not in TOP_CATEGORIES or parts[0] != top:
        # 用户没写大类，或写错了（images/报告.pptx）→ 整段补正确分类。
        return cat_parts + parts
    if len(cat_parts) == 1:
        return parts
    sub = cat_parts[1]
    if len(parts) >= 2 and parts[1] == sub:
        return parts
    if len(parts) >= 2 and parts[1] in _SUBS_BY_TOP.get(top, set()):
        # 显式写错子类（docs/pdf/汇报.pptx）以文件类型为准。
        return [top, sub] + parts[2:]
    # docs/季度汇报/主稿.pptx、data/销售/明细.xlsx：保留自建目录，只补类型层。
    return [top, sub] + parts[1:]


def normalized_rel(name: str, suffix: str = "") -> str:
    """补分类目录和扩展名，返回 output 下的相对路径。"""
    parts = _safe_segments(name)
    suffix = str(suffix or "").lower()
    if suffix and not parts[-1].lower().endswith(suffix):
        parts[-1] += suffix
    cat = category_for(Path(parts[-1]).suffix)
    return "/".join(_with_category(parts, cat))


def _record(ctx, target: Path) -> None:
    """记下这一步新写的文件，失败清理时只删自己刚写出来的。

    以前还会往写区根追加 `.index.jsonl`；但没有任何地方读它，claim 出来的
    空文件 size 还固定记成 0，越积越误导。产物清单现在由 `session.artifacts`
    和 `manifest.json` 提供，索引没有消费者，直接停写。
    """
    written = getattr(ctx, "written", None)
    if written is None:
        return
    try:
        if target not in written:
            written.append(target)
    except Exception:  # noqa: BLE001
        pass


def output_path(ctx, name: str, suffix: str = "", claim: bool = False) -> Path:
    """按分类落到写区；显式 output2/ 仍写到对应写区。

    `claim=True` 时先占名（同名自动 `_2`），返回的是空文件，调用方直接写。
    绝对路径仍按沙箱规则放行（用户明确指到某个写区时不要硬塞分类目录）。
    """
    if not getattr(ctx, "allow_write", True):
        raise SandboxError(
            "远程任务没有写入租约，不能生成或修改文件。"
            "请到电脑「设置 → 远程」开启 30 分钟临时写入后再试。",
            code="REMOTE_WRITE_DENIED",
        )
    raw = str(name or "").strip().replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        target = ctx.sandbox.resolve_write(raw)
        # 绝对路径也必须守同一套命名规则：长度、层级、保留名、非法字符、
        # 以点/空格结尾。它只是“放在用户指定的写区位置”，不是免检通道。
        root = next((r for r in getattr(ctx.sandbox, "write_roots", [])
                     if target == r or r in target.parents), None)
        if root is None:
            raise SandboxError("绝对路径不在任何写区目录内", code="SANDBOX_VIOLATION")
        try:
            rel = target.relative_to(root).as_posix()
        except ValueError as e:
            raise OutputNameError("绝对路径无法映射到写区相对路径") from e
        _safe_segments(rel, max_parts=32, max_seg=200, max_total=320)
        if suffix and target.suffix.lower() != suffix.lower():
            target = target.with_suffix(suffix)
        target.parent.mkdir(parents=True, exist_ok=True)
        if claim:
            target = claim_path(target.parent, target.name)
            _record(ctx, target)
            return target
        existed = target.exists()
        if not existed:
            _record(ctx, target)
        return target

    parts = [p for p in raw.split("/") if p.strip() not in ("", ".")]
    # 显式写读区/内部目录（data/、data2/、runs/、program*/）不能被“分类”
    # 洗成 output/data/... 而绕过只读边界。交给沙箱原样解析，让它拒绝。
    if parts and re.fullmatch(r"(data|runs|program)\d*", parts[0], re.IGNORECASE):
        target = ctx.sandbox.resolve_write(raw)
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        if not existed:
            _record(ctx, target)
        return target

    mount = ""
    if parts and re.fullmatch(r"output\d*", parts[0], re.IGNORECASE):
        mount = parts.pop(0)
    if mount:
        known = {str(m.get("name") or "") for m in ctx.sandbox.mounts()}
        if mount.lower() not in {n.lower() for n in known}:
            raise OutputNameError(
                f"没有 {mount}/ 这个写区；可用的写区是 {sorted(known)}")
    rel = normalized_rel("/".join(parts), suffix)
    # 必须显式加 output 挂载点：分类名里有 `data`，而 `data/` 同时是只读
    # 挂载点。不写 output/ 的话 `data/excel/x.xlsx` 会被解析成读区的
    # data 目录并拒绝写入。`docs/` 等分类加不加前缀结果一样。
    full = f"{mount}/{rel}" if mount else f"output/{rel}"
    target = ctx.sandbox.resolve_write(full)
    existed = target.exists()
    if claim:
        target = claim_path(target.parent, target.name)
        _record(ctx, target)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    if not existed:
        _record(ctx, target)
    return target
