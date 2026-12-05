"""嵌入式文档引擎：LibreOfficeKit（DeepSeek Harness 同款）。

为什么不再依赖用户另装 LibreOffice：
- DeepSeek Harness 把 `@deepseek-ai/libreoffice-kit` 放在自己的 resources 里，
  自带一个静态链接 LibreOffice 内核的 `libreoffice-kit.exe`，再加一份精简的
  `program/` 配置；整个运行时约 180 MB，不需要系统安装 Office/LibreOffice。
- 本模块直接调用同款 helper 的 `convert` 操作把 docx/xlsx/pptx 转成 PDF，
  再用 pypdfium2 逐页栅格化。没有外部 `soffice` 依赖，换机器也不用装。

目录约定（和 DSH 的 `app.asar.unpacked` 等价）：
    ext/libreoffice-kit/
      bin/libreoffice-kit.exe
      program/program/…
      licenses/…
      sources/…

也支持环境变量 `LIBREOFFICE_KIT_EXE` / `LIBREOFFICE_KIT_HOME` 指到别处；
只有嵌入版完全找不到时才回退到系统安装的 LibreOffice。

外部来源：
- libreoffice-kit（DeepSeek，MPL-2.0）：https://github.com/deepseek-ai/dsh-libreoffice-kit
- LibreOffice（MPL-2.0）：https://www.libreoffice.org
- pypdfium2（Apache-2.0 / PDFium BSD-3-Clause）：PDF 逐页栅格化
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

DOC_SUFFIXES = {
    ".doc", ".docx", ".docm", ".dot", ".dotx", ".odt", ".rtf", ".txt",
    ".xls", ".xlsx", ".xlsm", ".xlsb", ".ods", ".csv",
    ".ppt", ".pptx", ".pptm", ".pot", ".potx", ".odp",
}
PDF_FILTER = {
    ".doc": "writer_pdf_Export", ".docx": "writer_pdf_Export",
    ".docm": "writer_pdf_Export", ".dot": "writer_pdf_Export",
    ".dotx": "writer_pdf_Export", ".odt": "writer_pdf_Export",
    ".rtf": "writer_pdf_Export", ".txt": "writer_pdf_Export",
    ".xls": "calc_pdf_Export", ".xlsx": "calc_pdf_Export",
    ".xlsm": "calc_pdf_Export", ".xlsb": "calc_pdf_Export",
    ".ods": "calc_pdf_Export", ".csv": "calc_pdf_Export",
    ".ppt": "impress_pdf_Export", ".pptx": "impress_pdf_Export",
    ".pptm": "impress_pdf_Export", ".pot": "impress_pdf_Export",
    ".potx": "impress_pdf_Export", ".odp": "impress_pdf_Export",
}
OFFICE_PREVIEW_SUFFIXES = {
    ".doc", ".docx", ".docm", ".odt", ".rtf",
    ".xls", ".xlsx", ".xlsm", ".xlsb", ".ods",
    ".ppt", ".pptx", ".pptm", ".odp",
}
RENDER_VERSION = "lok-kit-pdf-v3"
PAGE_WIDTH = 1600
CONVERT_TIMEOUT = 180.0
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_IMAGE_RESOLUTION = 300

_KIT_CACHE: tuple[str, str] | None = None
_SOFFICE_CACHE: str | None = None
_VERSION_CACHE: str = ""
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class LibreOfficeError(RuntimeError):
    def __init__(self, message: str, hint: str = "", code: str = "LO_FAILED"):
        super().__init__(message)
        self.hint = hint
        self.code = code


def _base_dir() -> Path:
    try:
        from .config import BASE_DIR

        return Path(BASE_DIR)
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parent.parent


# ── 嵌入版 libreoffice-kit ─────────────────────────────────────────────

def _kit_candidates() -> list[tuple[Path, Path]]:
    """返回 (helper exe, kit 根目录) 候选。"""
    out: list[tuple[Path, Path]] = []

    def add(raw: str | os.PathLike | None) -> None:
        if not raw:
            return
        p = Path(str(raw)).expanduser()
        if p.is_file() and p.name.lower() == "libreoffice-kit.exe":
            root = p.parent.parent
            if (root / "program" / "program").is_dir():
                out.append((p, root))
            return
        if not p.is_dir():
            return
        for root in (p, p / "libreoffice-kit"):
            exe = root / "bin" / "libreoffice-kit.exe"
            if exe.is_file() and (root / "program" / "program").is_dir():
                out.append((exe, root))
                return

    add(os.getenv("LIBREOFFICE_KIT_EXE"))
    add(os.getenv("LIBREOFFICE_KIT_HOME"))
    base = _base_dir()
    for root in (base / "ext" / "libreoffice-kit",
                 base / "libreoffice-kit",
                 base / "tools" / "libreoffice-kit",
                 base / "resources" / "libreoffice-kit"):
        add(root)
    seen: set[str] = set()
    ret: list[tuple[Path, Path]] = []
    for exe, root in out:
        key = str(exe).lower()
        if key not in seen:
            seen.add(key)
            ret.append((exe, root))
    return ret


def find_kit() -> tuple[Path, Path] | None:
    global _KIT_CACHE
    if _KIT_CACHE is not None:
        exe, root = Path(_KIT_CACHE[0]), Path(_KIT_CACHE[1])
        if exe.is_file() and (root / "program" / "program").is_dir():
            return exe, root
    for exe, root in _kit_candidates():
        _KIT_CACHE = (str(exe), str(root))
        return exe, root
    return None


def _kit_version(root: Path) -> str:
    parts: list[str] = []
    try:
        meta = json.loads((root / "prebuilds.json").read_text(encoding="utf-8"))
        if meta.get("version"):
            parts.append(f"libreoffice-kit {meta['version']}")
        core = meta.get("core") or {}
        if isinstance(core, dict) and core.get("version"):
            parts.append(f"LibreOffice {core['version']}")
    except (OSError, ValueError, TypeError):
        pass
    try:
        core = json.loads((root / "sources" / "core.json").read_text(encoding="utf-8"))
        if core.get("version") and not any("LibreOffice" in p for p in parts):
            parts.append(f"LibreOffice {core['version']}")
    except (OSError, ValueError, TypeError):
        pass
    return " / ".join(parts)


def _kit_convert(src: Path, dest: Path, timeout: float = CONVERT_TIMEOUT) -> None:
    info = find_kit()
    if info is None:
        raise LibreOfficeError("没有找到嵌入版 libreoffice-kit", code="NO_KIT",
                               hint="把 libreoffice-kit 放到 ext/libreoffice-kit，"
                                    "或设置 LIBREOFFICE_KIT_EXE")
    exe, root = info
    work = _cache_root() / "_work" / f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    outdir = work / "out"
    scratch = work / "scratch"
    profile = work / "profile"
    for d in (outdir, scratch, profile):
        d.mkdir(parents=True, exist_ok=True)
    raw = outdir / "converted.pdf"
    cmd = [
        str(exe),
        "--operation", "convert",
        "--program-directory", str((root / "program" / "program").resolve()),
        "--input-path", str(src.resolve()),
        "--output-path", str(raw),
        "--scratch-directory", str(scratch.resolve()),
        "--profile-directory", str(profile.resolve()),
        "--format", "pdf",
        "--max-output-bytes", str(MAX_OUTPUT_BYTES),
        "--max-image-resolution", str(MAX_IMAGE_RESOLUTION),
    ]
    try:
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False,
                cwd=str(work), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as e:
            raise LibreOfficeError(
                f"嵌入式文档引擎转换超时（{int(timeout)} 秒）", code="LO_TIMEOUT",
                hint="文件可能太大或损坏；先换个文件试试") from e
        payload = {}
        for line in reversed((proc.stdout or "").splitlines()):
            text = line.strip()
            if not text.startswith("{"):
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if isinstance(obj, dict):
                payload = obj
                break
        if not payload.get("ok"):
            code = str(payload.get("code") or "LO_CONVERT_FAILED")
            detail = str(payload.get("error") or "").strip()
            if not detail:
                tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
                detail = " / ".join(tail[-4:]) if tail else f"退出码 {proc.returncode}"
            raise LibreOfficeError(f"嵌入式文档引擎转换失败：{detail}", code=code)
        if not raw.is_file() or raw.stat().st_size < 5:
            raise LibreOfficeError("嵌入式文档引擎没有生成 PDF", code="LO_CONVERT_FAILED")
        with raw.open("rb") as fh:
            if fh.read(5) != b"%PDF-":
                raise LibreOfficeError("嵌入式文档引擎输出不是 PDF", code="LO_CONVERT_FAILED")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(raw, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── 系统 LibreOffice 回退（可选）────────────────────────────────────────

def _soffice_candidates() -> list[Path]:
    out: list[Path] = []

    def add(raw: str | os.PathLike | None) -> None:
        if not raw:
            return
        p = Path(str(raw)).expanduser()
        if p.is_dir():
            for sub in ("program/soffice.com", "program/soffice.exe",
                        "program/soffice", "soffice.com", "soffice.exe", "soffice"):
                q = p / sub
                if q.is_file():
                    out.append(q)
                    break
        elif p.is_file():
            out.append(p)

    add(os.getenv("LIBREOFFICE_EXE"))
    add(os.getenv("SOFFICE_EXE"))
    add(os.getenv("LIBREOFFICE_HOME"))
    base = _base_dir()
    for root in (base / "ext" / "libreoffice", base / "libreoffice",
                 base / "tools" / "libreoffice"):
        add(root)
    found = shutil.which("soffice") or shutil.which("soffice.exe")
    if found:
        out.append(Path(found))
    if os.name == "nt":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = os.getenv(env)
            if not root:
                continue
            add(Path(root) / "LibreOffice")
            add(Path(root) / "Programs" / "LibreOffice")
        for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{letter}:\\")
            try:
                if not drive.is_dir():
                    continue
            except OSError:
                continue
            add(drive / "LibreOffice")
            try:
                for child in drive.iterdir():
                    if child.is_dir():
                        add(child / "LibreOffice")
            except OSError:
                pass
    seen: set[str] = set()
    ret: list[Path] = []
    for p in out:
        key = str(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            ret.append(p)
    return ret


def find_soffice() -> Path | None:
    global _SOFFICE_CACHE
    if _SOFFICE_CACHE:
        p = Path(_SOFFICE_CACHE)
        if p.is_file():
            return p
    for p in _soffice_candidates():
        _SOFFICE_CACHE = str(p)
        return p
    return None


def _soffice_convert(src: Path, dest: Path, timeout: float = CONVERT_TIMEOUT) -> None:
    exe = find_soffice()
    if exe is None:
        raise LibreOfficeError("没有找到文档引擎", code="NO_LIBREOFFICE",
                               hint="把 libreoffice-kit 放到 ext/libreoffice-kit，"
                                    "或安装 LibreOffice")
    work = _cache_root() / "_soffice" / f"{os.getpid()}-{uuid.uuid4().hex[:10]}"
    outdir = work / "out"
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        profile = work / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        filt = PDF_FILTER.get(src.suffix.lower(), "writer_pdf_Export")
        cmd = [
            str(exe), "--headless", "--norestore", "--nolockcheck",
            "--nodefault", "--nofirststartwizard", "--nologo",
            f"-env:UserInstallation={profile.resolve().as_uri()}",
            "--convert-to", f"pdf:{filt}", "--outdir", str(outdir), str(src.resolve()),
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False,
                cwd=str(outdir), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as e:
            raise LibreOfficeError(
                f"LibreOffice 转换超时（{int(timeout)} 秒）", code="LO_TIMEOUT") from e
        made = sorted(outdir.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not made:
            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
            detail = " / ".join(tail[-4:]) if tail else f"退出码 {proc.returncode}"
            raise LibreOfficeError(f"LibreOffice 没有生成 PDF：{detail}",
                                   code="LO_CONVERT_FAILED")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(made[0], dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── 状态 / 版本 ─────────────────────────────────────────────────────────

def version() -> str:
    global _VERSION_CACHE
    if _VERSION_CACHE:
        return _VERSION_CACHE
    info = find_kit()
    if info is not None:
        _VERSION_CACHE = _kit_version(info[1]) or "libreoffice-kit"
        return _VERSION_CACHE
    exe = find_soffice()
    if exe is None:
        return ""
    try:
        p = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                           timeout=15, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        line = (p.stdout or p.stderr or "").strip().splitlines()
        _VERSION_CACHE = line[0].strip() if line else ""
    except Exception:  # noqa: BLE001
        _VERSION_CACHE = ""
    return _VERSION_CACHE


def available() -> bool:
    return find_kit() is not None or find_soffice() is not None


def status() -> dict:
    info = find_kit()
    if info is not None:
        exe, root = info
        return {"available": True, "engine": "embedded", "exe": str(exe),
                "program": str(root / "program" / "program"),
                "version": version(), "hint": ""}
    exe = find_soffice()
    if exe is not None:
        return {"available": True, "engine": "system", "exe": str(exe),
                "program": "", "version": version(), "hint": ""}
    return {"available": False, "engine": "", "exe": "", "program": "",
            "version": "", "hint": "没有找到嵌入版 libreoffice-kit；"
            "请把 ext/libreoffice-kit 放在程序目录，或设置 LIBREOFFICE_KIT_EXE。"}


# ── 缓存 / 转换 / 预览 ─────────────────────────────────────────────────

def _cache_root() -> Path:
    try:
        from .config import CONFIG

        root = Path(getattr(CONFIG, "workspace", _base_dir())) / "preview_cache" / "libreoffice"
    except Exception:  # noqa: BLE001
        import tempfile

        root = Path(tempfile.gettempdir()) / "laser-lo-cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _prune(folder: Path, keep: Path | None = None, max_items: int = 80) -> None:
    """缓存只留最近 80 份 / 7 天，避免预览一次就永久占盘。"""
    try:
        items = [p for p in folder.iterdir() if p.is_dir()]
        items.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        now = time.time()
        for i, p in enumerate(items):
            if keep is not None and p.resolve() == keep.resolve():
                continue
            try:
                stale = now - p.stat().st_mtime > 7 * 86400
            except OSError:
                stale = False
            if i >= max_items or stale:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def _file_key(path: Path, extra: str = "") -> str:
    try:
        st = path.stat()
        raw = f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{RENDER_VERSION}|{extra}"
    except OSError:
        raw = f"{path.resolve()}|missing|{RENDER_VERSION}|{extra}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def to_pdf(src: Path, timeout: float = CONVERT_TIMEOUT) -> Path:
    """把 Office 文档转成 PDF（带缓存）。PDF 原样返回。"""
    src = Path(src).resolve()
    if src.suffix.lower() == ".pdf":
        return src
    if src.suffix.lower() not in DOC_SUFFIXES:
        raise LibreOfficeError(f"不支持用文档引擎预览的类型：{src.suffix}",
                               code="UNSUPPORTED")
    info = find_kit()
    engine = "kit" if info is not None else ("soffice" if find_soffice() else "")
    if not engine:
        raise LibreOfficeError("没有可用的文档引擎", code="NO_LIBREOFFICE",
                               hint="把 ext/libreoffice-kit 放到程序目录")
    key = _file_key(src, f"{engine}:{version()}")
    folder = _cache_root() / "pdf" / key
    final = folder / (src.stem + ".pdf")
    if final.is_file() and final.stat().st_size > 0:
        return final
    with _lock("pdf:" + key):
        if final.is_file() and final.stat().st_size > 0:
            return final
        tmp = folder / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}.pdf"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        try:
            if engine == "kit":
                _kit_convert(src, tmp, timeout)
            else:
                _soffice_convert(src, tmp, timeout)
            if final.exists():
                final.unlink(missing_ok=True)
            os.replace(tmp, final)
            _prune(folder.parent, folder)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return final


def _manifest(folder: Path, key: str) -> list[Path] | None:
    try:
        meta = json.loads((folder / "pages.json").read_text(encoding="utf-8"))
        if meta.get("key") != key or meta.get("version") != RENDER_VERSION:
            return None
        files = [folder / str(n) for n in meta.get("files") or []]
        if files and all(p.is_file() and p.stat().st_size > 0 for p in files):
            return files
    except (OSError, ValueError, TypeError):
        pass
    return None


def _render_pdf(pdf: Path, folder: Path, width: int) -> list[Path]:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    try:
        names: list[str] = []
        total = len(doc)
        if total <= 0:
            raise LibreOfficeError("PDF 里没有页面", code="LO_EMPTY")
        for i in range(total):
            page = doc[i]
            pw = float(page.get_width() or 1)
            scale = max(0.4, float(width) / pw)
            bitmap = page.render(scale=scale)
            image = bitmap.to_pil().convert("RGB")
            name = f"page-{i + 1:03d}.jpg"
            # JPEG 88：PPT 文字边缘仍然清楚，但 40 页的预览不会变成几十 MB。
            image.save(folder / name, "JPEG", quality=88, optimize=True)
            names.append(name)
            page.close()
        return [folder / n for n in names]
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass


def render_office_pages(src: Path, width: int = PAGE_WIDTH,
                        timeout: float = CONVERT_TIMEOUT) -> tuple[str, list[Path]] | None:
    """Office/PDF → 逐页 JPG。成功返回 (cache_key, 图片列表)，失败返回 None。"""
    src = Path(src).resolve()
    if not src.is_file():
        return None
    suffix = src.suffix.lower()
    if suffix not in DOC_SUFFIXES and suffix != ".pdf":
        return None
    try:
        pdf = to_pdf(src, timeout) if suffix != ".pdf" else src
    except LibreOfficeError:
        return None
    key = _file_key(pdf, f"w{width}")
    folder = _cache_root() / "pages" / key
    good = _manifest(folder, key)
    if good:
        return key, good
    with _lock("pages:" + key):
        good = _manifest(folder, key)
        if good:
            return key, good
        tmp = folder.parent / f".{key}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            files = _render_pdf(pdf, tmp, width)
            (tmp / "pages.json").write_text(json.dumps({
                "key": key, "version": RENDER_VERSION, "width": width,
                "files": [p.name for p in files], "source": src.name,
            }, ensure_ascii=False), encoding="utf-8")
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            os.replace(tmp, folder)
            _prune(folder.parent, folder)
        except Exception:  # noqa: BLE001
            shutil.rmtree(tmp, ignore_errors=True)
            return None
    return key, _manifest(folder, key) or []


def page_count(src: Path) -> int:
    res = render_office_pages(src, width=400)
    return len(res[1]) if res else 0
