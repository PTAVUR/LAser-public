"""PPTX 预览入口（兼容旧调用）：现在统一交给内置 LibreOfficeKit。

历史：这里曾经用 PowerPoint COM 逐页导出 PNG，依赖本机 Office 和桌面会话。
现在 `render_pptx_slides()` 只是 `app.libreoffice.render_office_pages()` 的
薄封装：PPTX 由嵌入的 libreoffice-kit 转 PDF，再由 PDFium 逐页栅格化。
"""
from __future__ import annotations

from pathlib import Path

from .libreoffice import PAGE_WIDTH, render_office_pages


def render_pptx_slides(path: Path, width: int = PAGE_WIDTH,
                       timeout: float = 180.0) -> tuple[str, list[Path]] | None:
    return render_office_pages(path, width=width, timeout=timeout)
