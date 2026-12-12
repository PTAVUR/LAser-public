"""Per-slide PPTX editing with format preservation and version snapshots."""
from __future__ import annotations

import os
import re
import shutil
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from pptx.enum.shapes import MSO_SHAPE_TYPE


def _walk(shapes):
    for shape in shapes:
        yield shape
        try:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from _walk(shape.shapes)
        except Exception:  # noqa: BLE001
            pass


def _font_size(shape) -> float:
    sizes = []
    try:
        for para in shape.text_frame.paragraphs:
            for run in para.runs:
                if run.font.size is not None:
                    sizes.append(float(run.font.size.pt))
    except Exception:  # noqa: BLE001
        pass
    return max(sizes) if sizes else 0.0


def _title_shape(slide):
    try:
        title = slide.shapes.title
        if title is not None and str(title.text or "").strip():
            return title
    except Exception:  # noqa: BLE001
        pass
    entries = []
    for shape in _walk(slide.shapes):
        if not getattr(shape, "has_text_frame", False):
            continue
        text = str(shape.text or "").strip()
        if not text:
            continue
        first = text.splitlines()[0].strip()
        if not first or len(first) > 60:
            continue
        if re.fullmatch(r"[\d\s/.·—\-]+", first):
            continue
        entries.append((_font_size(shape),
                        int(getattr(shape, "top", 0) or 0),
                        int(getattr(shape, "left", 0) or 0), shape))
    if not entries:
        return None
    # 品牌字/页脚通常 9-10pt，标题至少 18pt；先排除小字，再按位置取最上方。
    strong = [x for x in entries if x[0] >= 18]
    pool = strong or entries
    pool.sort(key=lambda x: (x[1], x[2], -x[0]))
    return pool[0][3]


def _body_shape(slide, title_shape, slide_height: int = 0):
    slide_h = float(slide_height or 0)
    best = None
    best_score = (-1, -1, -1)
    for shape in _walk(slide.shapes):
        if shape is title_shape or not getattr(shape, "has_text_frame", False):
            continue
        text = str(shape.text or "").strip()
        if not text:
            continue
        top = int(getattr(shape, "top", 0) or 0)
        if slide_h and top > slide_h * 0.9:
            continue
        paras = sum(1 for p in shape.text_frame.paragraphs
                    if str(p.text or "").strip())
        area = int(getattr(shape, "width", 0) or 0) * int(
            getattr(shape, "height", 0) or 0)
        score = (paras, area, -top)
        if score > best_score:
            best_score = score
            best = shape
    return best


def _replace_shape_text(shape, lines: list[str], *, bullet: bool = False) -> None:
    tf = shape.text_frame
    first_para = tf.paragraphs[0] if tf.paragraphs else None
    first_run = (first_para.runs[0]
                 if first_para is not None and first_para.runs else None)
    pPr = (deepcopy(first_para._p.pPr)
           if first_para is not None and first_para._p.pPr is not None else None)
    rPr = (deepcopy(first_run._r.rPr)
           if first_run is not None and first_run._r.rPr is not None else None)
    tf.clear()
    for i, line in enumerate(lines or [""]):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        if pPr is not None:
            try:
                p._p.insert(0, deepcopy(pPr))
            except Exception:  # noqa: BLE001
                pass
        text = str(line)
        if bullet and pPr is None:
            text = "• " + text
        run = p.add_run()
        run.text = text
        if rPr is not None:
            try:
                run._r.insert(0, deepcopy(rPr))
            except Exception:  # noqa: BLE001
                pass


def _snapshot(source: Path) -> Path:
    from ..config import CONFIG

    root = Path(CONFIG.workspace) / "ppt_versions" / source.stem
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = root / f"{stamp}_{source.name}"
    n = 1
    while dest.exists():
        dest = root / f"{stamp}_{n}_{source.name}"
        n += 1
    shutil.copy2(source, dest)
    # copy2 会继承源文件 mtime；旧 PPT 的备份会被 retention 立刻当成过期删掉。
    try:
        os.utime(dest, None)
    except OSError:
        pass
    try:
        from ..retention import prune_ppt_versions

        prune_ppt_versions(CONFIG, apply=True)
    except Exception:  # noqa: BLE001 版本清理失败不影响本次编辑
        pass
    return dest


def edit_deck(source: str | Path, output: str | Path,
              edits: list[dict[str, Any]]) -> dict:
    """Apply per-slide text edits, preserving run/paragraph formatting."""
    from pptx import Presentation
    from pptx.util import Inches

    source = Path(source)
    output = Path(output)
    if not source.is_file():
        raise FileNotFoundError(str(source))
    if source.resolve() == output.resolve():
        raise ValueError("输出不能覆盖源文件；请给一个新的文件名")
    if not edits:
        raise ValueError("edits 不能为空")

    # 先校验全部 edit，再生成版本快照：不要让一次无效调用留下无意义的备份。
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("edits 每一项必须是对象")
        try:
            index = int(edit.get("slide") or edit.get("page")
                        or edit.get("index") or 0)
        except (TypeError, ValueError):
            raise ValueError("slide/page 必须是 1 开始的页码")
        if index < 1 or index > len(Presentation(str(source)).slides):
            raise ValueError(f"slide={index} 超出范围（1-{len(Presentation(str(source)).slides)}）")
        if not any(k in edit for k in ("title", "bullets", "text", "notes")):
            raise ValueError(
                "每项 edit 至少要有 title/bullets/text/notes 之一；"
                "content/body/points 不是有效字段")
        if "bullets" in edit and not isinstance(edit.get("bullets"),
                                                (list, str)):
            raise ValueError("bullets 必须是字符串（按行拆分）或字符串列表")
        bullets = edit.get("bullets")
        if bullets == [] or (isinstance(bullets, str) and not bullets.strip()):
            raise ValueError("bullets 为空会生成只有标题的页面；要清空请明确改 title/text")
        if "text" in edit and not str(edit.get("text") or "").strip():
            raise ValueError("text 为空会生成只有标题的页面；不要用空正文覆盖内容页")

    version = _snapshot(source)
    prs = Presentation(str(source))
    changed: list[dict] = []
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        try:
            index = int(edit.get("slide") or edit.get("page")
                        or edit.get("index") or 0)
        except (TypeError, ValueError):
            raise ValueError("slide/page 必须是 1 开始的页码")
        if index < 1 or index > len(prs.slides):
            raise ValueError(f"slide={index} 超出范围（1-{len(prs.slides)}）")
        slide = prs.slides[index - 1]
        title_shape = _title_shape(slide)
        old_title = str(title_shape.text or "").strip() if title_shape else ""
        if "title" in edit:
            new_title = str(edit.get("title") or "")
            if title_shape is None:
                title_shape = slide.shapes.add_textbox(
                    Inches(0.9), Inches(0.6), prs.slide_width - Inches(1.8),
                    Inches(0.8))
            _replace_shape_text(title_shape, [new_title])
            # Keep the small footer label in sync when it duplicated the title.
            if old_title and old_title != new_title:
                for shape in _walk(slide.shapes):
                    if shape is title_shape or not getattr(shape, "has_text_frame", False):
                        continue
                    if (str(shape.text or "").strip() == old_title
                            and int(getattr(shape, "top", 0) or 0)
                            > int(prs.slide_height) * 0.85):
                        _replace_shape_text(shape, [new_title])
            changed.append({"slide": index, "field": "title"})
        lines = None
        if isinstance(edit.get("bullets"), list):
            lines = [str(x) for x in edit["bullets"]]
        elif isinstance(edit.get("bullets"), str):
            lines = [x.strip() for x in edit["bullets"].splitlines()
                     if x.strip()]
        elif "text" in edit:
            lines = str(edit.get("text") or "").splitlines()
        if lines is not None:
            body = _body_shape(slide, title_shape, int(prs.slide_height))
            if body is None:
                body = slide.shapes.add_textbox(
                    Inches(0.9), Inches(1.7),
                    prs.slide_width - Inches(1.8),
                    prs.slide_height - Inches(2.6))
            _replace_shape_text(body, lines, bullet=True)
            changed.append({"slide": index, "field": "body"})
        if "notes" in edit:
            slide.notes_slide.notes_text_frame.text = str(edit.get("notes") or "")
            changed.append({"slide": index, "field": "notes"})
    if not changed:
        # 先建了版本快照再发现全空改动：把快照删掉，别留下一个没意义的版本。
        try:
            Path(version).unlink(missing_ok=True)
        except OSError:
            pass
        raise ValueError(
            "没有产生任何改动：title/bullets/text/notes 至少要有一个有效值；"
            "bullets 不能是空列表或非字符串类型")
    output.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output))
    return {
        "output": str(output),
        "version": str(version),
        "slides": len(prs.slides),
        "changed": changed,
    }
