"""数据文件与系统通知：把"数据怎么进来""结果在哪"这两头补齐。

为什么单独一个模块：这几条接口服务的是**界面上的便利动作**（拖拽上传、
侧栏列数据、打开所在文件夹、跑完提醒），不属于设置、也不属于跑任务。
放在一起，以后要改"允许传什么格式""通知怎么响"只翻这一处。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request

from .. import notify as sysnotify
from .. import state
from ..config import BASE_DIR, CONFIG, RESOURCE_DIR
from ..remote_policy import LEASE
from ..sandbox import SandboxError

router = APIRouter()

# 数据面板优先展开的表/文本类型（只影响"列名探测"，不影响上传）。
# 上传不再按后缀白名单拦截：视频、音频、压缩包、安装包、任意扩展名都收。
DATA_SUFFIX = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".txt", ".md"}
# 上传上限 2 GB。视频/音频很容易超过旧的 80 MB；写入走临时文件 + 流式落盘，
# 不再把整个文件读进内存（2 GB 全塞进 bytearray 会把进程直接顶爆）。
MAX_BYTES = 2 * 1024 * 1024 * 1024
# 文件名只留安全字符：中文、字母、数字、点、下划线、连字符、空格
_SAFE = re.compile(r"[^\w\u4e00-\u9fa5.\- ]+")
# Windows 设备保留名：`CON.txt` / `NUL.csv` 仍会被系统当成设备，
# 既建不出来也会让后面的 replace 失败。名字里带扩展名也要拒绝。
_WIN_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]|CONIN\$|CONOUT\$)$")
# 超过这个大小就不数行数了：为了列表里一个数字去读 200MB 的文件不值得
_COUNT_LIMIT = 20 * 1024 * 1024
# 扫目录时最多记这么多条候选（只 stat，不解析），再多就不再往下走：
# 读区被指向整个数据盘时，靠这个上限保住"打开侧栏不卡"。
_SCAN_MAX = 3000
# 上传并发上限：同时写 4 个 2GB 文件已经够把普通机械盘打满，再多只会互相拖慢。
_MAX_CONCURRENT_UPLOADS = 4
# 每次写入前至少留这么多空间给系统/日志，别把盘写到 0 字节。
_UPLOAD_RESERVE = 32 * 1024 * 1024
_UPLOAD_CHUNK = 8 * 1024 * 1024
_PART_MAX_AGE = 24 * 3600
_PART_SWEEP_EVERY = 3600
_UPLOAD_LOCK = threading.Lock()
_UPLOADS_ACTIVE = 0
_ACTIVE_PARTS: set[str] = set()
_PART_SWEPT: dict[str, float] = {}
# xlsx 解析前先看 zip 条目数：几万个条目的压缩包不值得为了侧栏一个数字去打开。
_MAX_OFFICE_ENTRIES = 20000
# 行列数缓存：key = (路径, mtime, 大小)。侧栏刷新很频繁，重复数同一个文件没有意义。
_SHAPE_CACHE: dict[tuple[str, int, int], tuple[int | None, int | None]] = {}


def _read_root() -> Path:
    """上传落到第一个读区 —— 和"把文件放进 data 目录"是同一个位置。"""
    if not CONFIG.read_dirs:
        raise HTTPException(500, "还没有配置读区目录")
    return CONFIG.read_dirs[0]


def _is_reparse(path: Path) -> bool:
    from ..links import is_link

    return is_link(path)


def _clean_name(raw: str) -> str:
    """只取文件名本身（去掉 `../` 之类的路径），并限制成安全的字符集。

    这里**不按后缀拦截**：上传支持任意文件类型（视频/音频/压缩包等）。
    后缀只用于数据面板决定要不要展开列名，不用于判断能不能收。
    """
    name = Path(unquote(raw or "")).name.strip()
    name = _SAFE.sub("_", name).rstrip(" .")
    if not name or name in (".", ".."):
        raise HTTPException(400, "文件名不合法")
    if _WIN_RESERVED.match(name.split(".", 1)[0].strip().upper()):
        raise HTTPException(400, "这个文件名是 Windows 保留设备名，换一个")
    return name


def _claim_name(folder: Path, name: str) -> Path:
    """原子占一个不存在的名字，返回已创建的空占位文件。

    以前是「先 exists() 再 os.replace()」：两个上传同时判断"名字空着"，后者
    就会静默覆盖前者。这里用 O_CREAT|O_EXCL 原子占名，失败才试 `-2`、`-3`；
    上传完成后把临时文件 replace 到这个占位文件上（仍不会碰别人的文件）。
    """
    def _make(path: Path) -> bool:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        except PermissionError:
            # Windows 对“同名目录”返回 PermissionError 而不是 FileExistsError；
            # 目录也算被占用，继续试 -2。真正没权限时（路径不存在）仍要报错。
            if os.path.lexists(str(path)):
                return False
            raise
        except OSError:
            raise
        os.close(fd)
        return True

    target = folder / name
    if _make(target):
        return target
    stem, suffix = target.stem, target.suffix
    for i in range(2, 1000):
        cand = folder / f"{stem}-{i}{suffix}"
        if _make(cand):
            return cand
    raise HTTPException(409, "同名文件太多了，先清理一下再传")


def _begin_upload() -> None:
    """占一个上传槽；超了直接 429，不让十几个 2GB 请求一起抢磁盘。"""
    global _UPLOADS_ACTIVE
    with _UPLOAD_LOCK:
        if _UPLOADS_ACTIVE >= _MAX_CONCURRENT_UPLOADS:
            raise HTTPException(
                429, f"同时上传的文件太多了（最多 {_MAX_CONCURRENT_UPLOADS} 个），请等一个传完再试")
        _UPLOADS_ACTIVE += 1


def _end_upload(tmp: Path | None = None) -> None:
    global _UPLOADS_ACTIVE
    with _UPLOAD_LOCK:
        if _UPLOADS_ACTIVE > 0:
            _UPLOADS_ACTIVE -= 1
        if tmp is not None:
            _ACTIVE_PARTS.discard(str(tmp))


def _disk_free(folder: Path) -> int | None:
    try:
        return int(shutil.disk_usage(folder).free)
    except OSError:
        return None


def _check_space(folder: Path, incoming: int = 0, label: str = "上传") -> None:
    free = _disk_free(folder)
    if free is None:
        return
    if free < incoming + _UPLOAD_RESERVE:
        need = (incoming + _UPLOAD_RESERVE) / (1024 ** 3)
        left = free / (1024 ** 3)
        raise HTTPException(
            507, f"磁盘剩余空间不足：{label}需要至少 {need:.1f} GB，当前只剩 {left:.1f} GB")


def _cleanup_upload_parts(folder: Path) -> None:
    """清掉进程异常退出留下的 `.upload-*.part`（只清超过 24 小时且没人用的）。"""
    now = time.time()
    key = str(folder)
    with _UPLOAD_LOCK:
        if now - _PART_SWEPT.get(key, 0.0) < _PART_SWEEP_EVERY:
            return
        _PART_SWEPT[key] = now
    try:
        candidates = list(folder.glob(".upload-*.part"))
    except OSError:
        return
    for p in candidates:
        try:
            if now - p.stat().st_mtime < _PART_MAX_AGE:
                continue
        except OSError:
            continue
        with _UPLOAD_LOCK:
            if str(p) in _ACTIVE_PARTS:
                continue
        try:
            p.unlink()
        except OSError:
            pass


def _shape(path: Path) -> tuple[int | None, int | None]:
    """尽量便宜地拿到 (行数, 列数)。拿不到就返回 (None, None)，绝不为了这个卡住界面。

    结果按 (路径, mtime, 大小) 缓存：侧栏每次刷新都会问一遍同样的文件，
    不缓存的话每次都要把 CSV 逐行数一遍。
    """
    try:
        st = path.stat()
    except OSError:
        return None, None
    key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    cached = _SHAPE_CACHE.get(key)
    if cached is not None:
        return cached
    size = st.st_size
    if size > _COUNT_LIMIT:
        result = (None, None)
    else:
        result = _count_shape(path)
    if len(_SHAPE_CACHE) > 1000:
        _SHAPE_CACHE.clear()
    _SHAPE_CACHE[key] = result
    return result


def _count_shape(path: Path) -> tuple[int | None, int | None]:
    suffix = path.suffix.lower()
    try:
        if suffix in (".csv", ".tsv"):
            sep = "\t" if suffix == ".tsv" else ","
            rows, cols = 0, None
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    if cols is None:
                        cols = len(line.rstrip("\n").split(sep))
                    rows += 1
            # 表头不算数据行
            return (max(rows - 1, 0), cols) if rows else (0, cols)
        if suffix == ".xlsx":
            from openpyxl import load_workbook

            from ..preview import zip_entry_count

            # xlsx 是压缩包：20MB 的压缩文件也可能解出几 GB，先看总量/条目数。
            count = zip_entry_count(path)
            if count is not None and count > _MAX_OFFICE_ENTRIES:
                return None, None
            try:
                with zipfile.ZipFile(path) as z:
                    infos = z.infolist()
                    if len(infos) > _MAX_OFFICE_ENTRIES:
                        return None, None
                    total = 0
                    for info in infos:
                        total += max(0, int(info.file_size))
                        if total > 64 << 20:
                            return None, None
            except (OSError, zipfile.BadZipFile):
                return None, None
            wb = load_workbook(path, read_only=True, data_only=True)
            try:
                ws = wb[wb.sheetnames[0]]
                return max((ws.max_row or 1) - 1, 0), ws.max_column
            finally:
                wb.close()
    except Exception:  # noqa: BLE001  文件坏了/格式怪：列表里不显示行列就行
        return None, None
    return None, None


@router.get("/api/data/files")
def list_data_files():
    """读区里有哪些文件 —— 侧栏"数据 / 文件"面板的数据源。

    只读名字/大小/行列，不读内容：这个接口会被界面频繁调用，
    一旦开始解析整张表，打开侧栏就卡。
    上传支持任意类型，所以这里也列任意普通文件；`data_like` 只告诉前端
    "要不要显示画像按钮"，不代表文件能不能传。
    """
    # 先只 stat（便宜），按 mtime 取最近的 200 个，再给这 200 个算行列（贵）。
    # 反过来"先截断再排序"的话，os.walk 的顺序是文件系统顺序 —— 最新的产物
    # 很可能根本不在列表里，用户会以为"我刚生成的东西丢了"。
    found: list[tuple[int, Path, str, int]] = []
    seen: set[str] = set()
    for root in CONFIG.read_dirs:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d != "__pycache__"
                           and not _is_reparse(Path(dirpath) / d)]
            for name in filenames:
                if len(found) >= _SCAN_MAX:
                    break
                p = Path(dirpath) / name
                if _is_reparse(p):
                    continue
                rel_parts = p.relative_to(root).parts
                if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                # 读区可能被手工指到程序/工作区：列表也不能把 .env、日志、
                # 会话记录等敏感文件的名字和大小透出去。
                if state.SANDBOX.sensitive_reason(p):
                    continue
                key = str(p)          # 用真实路径去重：两个读区里各有一个 a.csv 是两份文件
                if key in seen:
                    continue
                seen.add(key)
                found.append((int(st.st_mtime), p, p.relative_to(root).as_posix(), st.st_size))
            if len(found) >= _SCAN_MAX:
                break
        if len(found) >= _SCAN_MAX:
            break
    found.sort(key=lambda x: x[0], reverse=True)
    out: list[dict] = []
    for mtime, p, rel, size in found[:200]:
        rows, cols = _shape(p)
        out.append({
            "name": p.name,
            "path": str(p),
            "rel": rel,
            "bytes": size,
            "mtime": mtime,
            "rows": rows,
            "cols": cols,
            "data_like": p.suffix.lower() in DATA_SUFFIX,
        })
    return {"files": out, "dirs": [str(d) for d in CONFIG.read_dirs]}


@router.post("/api/upload")
async def upload(request: Request, name: str = ""):
    """把拖进来的文件写进读区。

    用**原始 body** 而不是 multipart：少一个 `python-multipart` 依赖，
    前端 `fetch(url, {body: file})` 直接传，代码两边都短。

    支持任意文件类型（视频 / 音频 / 压缩包 / 无扩展名都行）。写入走
    「临时文件 + 分块落盘 + 原子占名/改名」：2 GB 的视频也不会整块塞进内存，
    传一半失败也不会在读区留下半成品，同名并发上传也不会互相覆盖。
    """
    _begin_upload()
    part: Path | None = None
    part_path: Path | None = None
    claimed: Path | None = None
    try:
        folder = _read_root()
        folder.mkdir(parents=True, exist_ok=True)
        safe = _clean_name(name)
        # 上传只能落数据文件，不能借读区覆盖 .env/models/schedules 等程序状态。
        low = safe.lower()
        if (low in {"schedules.json", "schedule_runs.jsonl", "models.json",
                     "custom_prompt.json", "splash.json", "laser.log"}
                or low.startswith((".env", "models.json.", "remote-audit",
                                   "usage.", "metrics."))):
            raise HTTPException(403, "这个文件名属于程序配置/状态，不能上传")
        try:
            state.SANDBOX.resolve(str(folder / safe))
        except SandboxError as e:
            raise HTTPException(403, str(e)) from e
        limit_label = f"{MAX_BYTES / (1024 ** 3):g} GB"

        # 先看 Content-Length，能挡就挡；没有长度就边收边数。
        length = request.headers.get("content-length")
        expected = 0
        if length:
            try:
                expected = max(0, int(length))
                if expected > MAX_BYTES:
                    raise HTTPException(413, f"文件太大（上限 {limit_label}）")
            except ValueError:
                expected = 0
        _check_space(folder, expected, f"上传（上限 {limit_label}）")
        _cleanup_upload_parts(folder)

        fd, tmp_name = tempfile.mkstemp(prefix=".upload-", suffix=".part",
                                        dir=str(folder))
        part = Path(tmp_name)
        part_path = part
        with _UPLOAD_LOCK:
            _ACTIVE_PARTS.add(str(part))
        total = 0
        remote_upload = bool(state.REQUEST_REMOTE.get(False))
        next_space_check = _UPLOAD_CHUNK * 8
        with os.fdopen(fd, "wb") as out:
            buf = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_BYTES:
                    raise HTTPException(413, f"文件太大（上限 {limit_label}）")
                buf.extend(chunk)
                # 每 8 MB 落一次盘：既不让内存跟着文件大小长，也不至于每
                # 64 KB 就切一次线程。写盘放线程池，避免卡住 SSE 心跳。
                if len(buf) >= _UPLOAD_CHUNK:
                    data = bytes(buf)
                    buf.clear()
                    await asyncio.to_thread(out.write, data)
                # 分块传输时没有 Content-Length，只能边写边看盘；至少保住
                # 32MB 的余量，别把系统盘写到完全没空间。
                if total >= next_space_check:
                    if remote_upload and not LEASE.active():
                        raise HTTPException(
                            403, "远程写入租约已过期，上传已停止；请让电脑端重新开启。")
                    free = await asyncio.to_thread(_disk_free, folder)
                    if free is not None and free < _UPLOAD_RESERVE:
                        raise HTTPException(
                            507, "磁盘剩余空间不足 32MB，已停止上传；请清理磁盘后重试")
                    next_space_check = total + _UPLOAD_CHUNK * 8
            if buf:
                await asyncio.to_thread(out.write, bytes(buf))
            await asyncio.to_thread(out.flush)
            await asyncio.to_thread(os.fsync, out.fileno())
        if total == 0:
            raise HTTPException(400, "文件是空的")

        # 上传已经完成，再原子占名并替换占位文件：
        # 拖了 2GB 的几分钟里不会在读区留一个空文件；最后一步仍不覆盖任何已有文件。
        if remote_upload and not LEASE.active():
            raise HTTPException(
                403, "远程写入租约已过期，上传已停止；请让电脑端重新开启。")
        claimed = _claim_name(folder, safe)
        # claim 之后、replace 之前再查一次：慢盘上这段时间也可能跨过租约尾。
        if remote_upload and not LEASE.active():
            try:
                claimed.unlink(missing_ok=True)
            except OSError:
                pass
            raise HTTPException(
                403, "远程写入租约已过期，上传已停止；请让电脑端重新开启。")
        await asyncio.to_thread(os.replace, part, claimed)
        target = claimed
        part = None
        claimed = None
    except HTTPException:
        raise
    except OSError as e:
        raise HTTPException(500, f"写不进去：{e}") from e
    finally:
        if part is not None:
            try:
                part.unlink()
            except OSError:
                pass
        if claimed is not None:
            try:
                claimed.unlink()
            except OSError:
                pass
        _end_upload(part_path)
    return {"ok": True, "name": target.name, "path": str(target),
            "rel": target.relative_to(folder).as_posix(), "bytes": total}


# 后缀 → kind 的唯一正本在 app/schemas.py（2026-11-22 起两份合一，
# 原来的 _OUT_KIND 与 executor 的 KIND_MAP 各抄一份、已经漂移）。
from ..schemas import KIND_MAP as _OUT_KIND


def _reparse_from(root: Path, target: Path) -> bool:
    """target 必须在 root 下；逐级检查 root 以下的每一层是否 symlink/junction。"""
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    cur = root
    for part in rel.parts:
        cur = cur / part
        if _is_reparse(cur):
            return True
    return False


def _has_reparse_component(path: str) -> bool:
    """按虚拟路径映射出逻辑路径（不 resolve），逐级查目录链接。"""
    try:
        logical = state.SANDBOX.logical_path(path)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    roots = [*(CONFIG.read_dirs or []), *(CONFIG.write_dirs or []),
             Path(BASE_DIR), Path(RESOURCE_DIR)]
    for root in roots:
        root = Path(root)
        if logical == root or root in logical.parents:
            return _reparse_from(root, logical)
    # 不在任何已知根里：resolve 阶段还会拒绝，这里不额外放行。
    return any(_is_reparse(p) for p in (logical, *logical.parents))


def _read_area(target: Path) -> bool:
    """文件是不是落在读区（用户原始数据）里。"""
    try:
        resolved = target.resolve()
    except OSError:
        return False
    for root in CONFIG.read_dirs:
        try:
            if resolved.is_relative_to(Path(root).resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def _trash_file(target: Path) -> Path:
    """把读区文件移进写区的 `.trash/`，而不是直接 unlink。

    删除用户原始数据是不可逆的；先移入隐藏的回收目录，误删还能找回来。
    `.trash` 以点开头，数据/成品列表本来就不会扫到它。
    """
    if not CONFIG.write_dirs:
        raise HTTPException(500, "还没有配置写区目录，没地方放删除备份")
    trash = Path(CONFIG.write_dirs[0]) / ".trash"
    try:
        trash.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(409, f"建删除备份目录失败：{e}") from e
    dest = trash / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}-{target.name}"
    try:
        shutil.move(str(target), str(dest))
    except OSError as e:
        raise HTTPException(409, f"删不掉（文件可能正被占用）：{e}") from e
    return dest


@router.delete("/api/file/delete")
def delete_file(path: str):
    """删除读区/写区里的一个文件（数据面板/成品列表的「删」）。

    只删普通文件：目录、符号链接、junction 一律拒绝，避免误删整个目录或
    顺着链接删到别处。路径仍走 Sandbox，越界会被挡。
    """
    # 必须在 resolve **之前**看原始路径：resolve 会跟随链接，之后检查的
    # 是链接目标，反而会把“删除链接”变成“删除原件”。
    if _has_reparse_component(path):
        raise HTTPException(400, "不删除符号链接/目录链接")
    try:
        target = state.SANDBOX.resolve(path, must_exist=True)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    if not target.is_file():
        raise HTTPException(400, "只能删除文件，不能删除目录")
    if _is_reparse(target):
        raise HTTPException(400, "不删除符号链接/目录链接")
    # `is_own` 把 BASE_DIR 下所有东西（含默认 workspace/data）都算程序文件，
    # 导致数据面板连用户自己的数据也删不掉。这里只保护真正的程序目录，
    # 工作区/读写区里的用户文件允许删（仍会过敏感文件与沙箱校验）。
    try:
        resolved = target.resolve()
    except OSError as e:
        raise HTTPException(400, f"路径打不开：{e}") from e
    _base = BASE_DIR.resolve()
    try:
        in_program = resolved.parent == _base or any(
            resolved.is_relative_to((_base / name).resolve())
            for name in ("app", "resources", "ext", "skills", "web", "mobile",
                         ".venv", "build", "dist", "release"))
    except OSError:
        in_program = True
    if in_program:
        raise HTTPException(403, "程序自身文件不能通过数据面板删除")
    rel = state.SANDBOX.rel(target)
    trash_path = ""
    if _read_area(target):
        # 读区是用户自己的原始数据：不直接删，移进 output/.trash 备份。
        dest = _trash_file(target)
        trash_path = state.SANDBOX.rel(dest)
    else:
        try:
            target.unlink()
        except OSError as e:
            raise HTTPException(409, f"删不掉（文件可能正被占用）：{e}") from e
    return {"ok": True, "path": rel, "name": target.name,
            "trashed": bool(trash_path), "trash_path": trash_path}


@router.get("/api/data/profile")
def data_profile(path: str):
    """快速画像：**不走模型**，直接调 `profile_data` 工具。

    为什么值得单开一个接口：数据面板上"这张表能不能用"本来就是一秒内能回答的事，
    现在得发一轮对话、等模型规划、再等它调工具 —— 为了看一眼"有没有缺失值"
    花 40 秒和一次额度，没人会这么干，于是这个能力等于不存在。
    """
    rel = str(path or "").strip()
    if not rel:
        raise HTTPException(400, "缺少 path")
    from ..registry import ToolContext

    ctx = ToolContext(sandbox=state.SANDBOX, artifacts_dir=CONFIG.write_dir,
                      run_id="profile", task="")
    res = state.REGISTRY.call("profile_data", {"source": rel}, ctx)
    if not res.ok:
        raise HTTPException(400, res.error or "画像失败")
    return {"summary": res.summary, "warnings": list(res.warnings),
            "notes": list(getattr(res, "notes", []) or []),
            "data": res.data}


@router.get("/api/output/files")
def list_output_files(limit: int = 40):
    """写区里有哪些成品 —— 侧栏「成品」面板的数据源。

    和「数据」面板是一对：那个回答"能拿什么来分析"，这个回答"上次做出来的在哪"。
    没有它，一份上周生成的报告只能回到那段对话里往回翻，翻不到就等于没了。

    只读名字/大小/时间，不解析内容（打开预览才去转 HTML）。
    """
    out: list[dict] = []
    for root in CONFIG.write_dirs:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d != "__pycache__"
                           and not _is_reparse(Path(dirpath) / d)]
            for name in filenames:
                if len(out) >= _SCAN_MAX:     # 兜底：写区被当成收件箱塞满时别把界面拖死
                    break
                p = Path(dirpath) / name
                if _is_reparse(p):
                    continue
                # 写区可能被手工指到程序/工作区：成品列表也不能绕过沙箱的
                # 敏感路径保护（.env / models.json / runs / conversations 等）。
                try:
                    state.SANDBOX.resolve(str(p))
                except SandboxError:
                    continue
                rel_parts = p.relative_to(root).parts
                if any(part.startswith(".") or part == "__pycache__" for part in rel_parts):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                out.append({
                    "name": p.name,
                    "path": str(p),
                    "rel": p.relative_to(root).as_posix(),
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "kind": _OUT_KIND.get(p.suffix.lower(), "file"),
                })
            if len(out) >= _SCAN_MAX:
                break
        if len(out) >= _SCAN_MAX:
            break
    # 先收齐（上限 _SCAN_MAX）再按时间排序，最后才截到 200：
    # 边收边截会让"最新的成品"取决于文件系统遍历顺序。
    out.sort(key=lambda x: x["mtime"], reverse=True)
    # total 是扫描到的真实成品总数：左侧标题不能拿 files 的长度当总数，
    # 否则超过 40 个之后永远卡在“成品 · 40”，按刷新也不会变。
    return {"files": out[: max(1, min(limit, 200))],
            "total": len(out),
            "truncated": len(out) >= _SCAN_MAX,
            "dirs": [str(d) for d in CONFIG.write_dirs]}


def _allowed_roots() -> list[Path]:
    return [*CONFIG.read_dirs, *CONFIG.write_dirs]


# ── 成品全文搜索 ───────────────────────────────────────────────
# 写区里几百个文件，按时间翻是翻不到的。这里现扫现搜，不建索引：
# 一次搜几十毫秒到几百毫秒，比维护一份会过期的索引省事得多。
# 只碰文本类 + docx/xlsx（那两种是 zip，抽 XML 里的字），pdf/图片跳过 ——
# 抽 PDF 文本要引第三方库，为一个搜索框不值得。
_SEARCH_TEXT = {".html", ".htm", ".svg", ".csv", ".tsv", ".txt", ".md",
                ".json", ".log", ".yaml", ".yml"}
_SEARCH_ZIP = {".docx", ".xlsx", ".xlsm"}
_MAX_TEXT = 300_000          # 单文件最多读这么多字，够搜，也不至于被 50MB 的日志拖死
_TEXT_CACHE: dict[tuple[str, int, int], str] = {}


def _decode_head(raw: bytes, encodings: tuple[str, ...]) -> str:
    """解码一段"可能从多字节字符中间被切断"的字节。

    截断只可能坏在末尾几个字节：出错位置靠后就丢掉那半个字符重解一次；
    位置靠前说明编码猜错了，换下一个。`latin-1` 永不失败，兜住最后一种情况。
    """
    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError as e:
            if e.start >= len(raw) - 4:
                try:
                    return raw[: e.start].decode(enc)
                except UnicodeDecodeError:
                    pass
            continue
    return raw.decode("utf-8", "replace")


def _file_text(p: Path) -> str:
    """取一份可搜索的纯文本。按 (路径, mtime, 大小) 缓存，重复搜同一个词不再读盘。"""
    try:
        state.SANDBOX.resolve(str(p))
    except SandboxError:
        return ""
    try:
        st = p.stat()
    except OSError:
        return ""
    key = (str(p), int(st.st_mtime), int(st.st_size))
    if key in _TEXT_CACHE:
        return _TEXT_CACHE[key]
    suf = p.suffix.lower()
    text = ""
    try:
        if suf in _SEARCH_ZIP:
            with zipfile.ZipFile(p) as z:
                name = "word/document.xml" if suf == ".docx" else "xl/sharedStrings.xml"
                try:
                    with z.open(name) as f:
                        # 只读上限内的字节：压缩包可以很小但解压后几个 GB，
                        # 整段 read() 会把进程内存直接打满。
                        xml = f.read(_MAX_TEXT * 2).decode("utf-8", "ignore")
                except (KeyError, RuntimeError, NotImplementedError):
                    xml = ""
            text = re.sub(r"<[^>]+>", " ", xml)
        elif suf in _SEARCH_TEXT:
            if st.st_size > _MAX_TEXT * 2:
                # 大文件只读开头：整份读进来的话，一份 200MB 的日志会让进程
                # 瞬间多出几百 MB（原文一份 + split 一份），搜索框点一下就可能被 OOM。
                with p.open("rb") as f:
                    raw = f.read(_MAX_TEXT * 2)
                text = _decode_head(raw, ("utf-8-sig", "gbk", "utf-8", "latin-1"))
            else:
                text = ""
                for enc in ("utf-8-sig", "gbk", "utf-8", "latin-1"):
                    try:
                        text = p.read_text(encoding=enc)
                        break
                    except (UnicodeDecodeError, OSError):
                        continue
            if suf in (".html", ".htm", ".svg"):
                text = re.sub(r"<[^>]+>", " ", text)
    except (OSError, zipfile.BadZipFile):
        text = ""
    text = " ".join(text.split())[:_MAX_TEXT]
    if len(_TEXT_CACHE) > 60:
        _TEXT_CACHE.clear()      # 简单粗暴：比 LRU 好懂，也不会无限长
    _TEXT_CACHE[key] = text
    return text


@router.get("/api/output/search")
def search_outputs(q: str, limit: int = 20):
    """在成品里搜正文。返回命中文件 + 最多三段上下文。"""
    needle = (q or "").strip().lower()
    if len(needle) < 2:
        raise HTTPException(400, "至少输入两个字再搜")
    limit = max(1, min(int(limit or 20), 50))
    # 上限跟 list_output_files 内部那个 200 对齐：写 300 也是被夹到 200，
    # 只会让人以为"搜了 300 个"。
    listed = list_output_files(limit=200).get("files") or []
    hits: list[dict] = []
    for f in listed:
        p = Path(f["path"])
        suf = p.suffix.lower()
        if suf not in _SEARCH_TEXT and suf not in _SEARCH_ZIP:
            continue
        text = _file_text(p)
        if not text:
            continue
        low = text.lower()
        first = low.find(needle)
        if first < 0:
            continue
        snippets = []
        start = 0
        while len(snippets) < 3:
            i = low.find(needle, start)
            if i < 0:
                break
            a, b = max(0, i - 40), min(len(text), i + len(needle) + 40)
            snippets.append(("…" if a else "") + text[a:b] + ("…" if b < len(text) else ""))
            start = i + len(needle)
        hits.append({**f, "hits": low.count(needle), "snippets": snippets})
        if len(hits) >= limit:
            break
    return {"q": q, "files": hits, "scanned": len(listed)}


@router.post("/api/reveal")
def reveal(payload: dict):
    """在资源管理器里定位一个成品；给的是目录就直接把目录打开。

    只允许读区/写区里的路径 —— 这个接口本质是"让系统打开一个位置"，
    放开的话等于给了任意文件定位能力，没必要。

    `which="read"|"write"` 是给输入栏 ＋ 里的「打开数据目录」用的：
    前端不必先查一遍配置才能拿到路径，也就不会出现"按钮点了没反应、
    因为刚才那次 /api/data/files 还没回来"。
    """
    raw = str(payload.get("path") or "").strip()
    which = str(payload.get("which") or "").strip()
    if not raw and which in ("read", "write"):
        dirs = CONFIG.read_dirs if which == "read" else CONFIG.write_dirs
        if not dirs:
            raise HTTPException(
                400, "还没有配置读区目录" if which == "read" else "还没有配置写区目录")
        p = dirs[0]
        try:
            # 目录还没建（刚装的程序、用户手动删过）时就地建一个：
            # 这里报"文件已经不在了"对用户毫无意义，他只是想看看文件放哪。
            p.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(500, f"建目录失败：{e}") from e
    elif raw:
        if raw.startswith(("\\\\", "//", "\\?\\", "\\\\.\\")):
            raise HTTPException(400, "不支持 UNC/设备路径")
        p = Path(raw).expanduser()
    else:
        raise HTTPException(400, "缺少 path")
    try:
        p = p.resolve()
    except OSError as e:
        raise HTTPException(400, f"路径不合法：{e}") from e
    roots = []
    for r in _allowed_roots():
        try:
            roots.append(r.resolve())
        except OSError:
            continue
    if not any(p == r or r in p.parents for r in roots):
        raise HTTPException(403, "只能打开读区/写区里的文件")
    if not p.exists():
        raise HTTPException(404, "文件已经不在了（可能被清理过）")
    if os.name != "nt":
        raise HTTPException(400, "只有 Windows 桌面版支持定位文件")
    try:
        if p.is_dir():
            # 目录直接打开（`/select` 会跳到上一级并选中这个文件夹，多走一步）
            subprocess.Popen(["explorer", str(p)])
        else:
            # explorer 的 /select 要写成同一个参数：/select,"C:\path\a.csv"
            subprocess.Popen(["explorer", f'/select,{p}'])
    except OSError as e:
        raise HTTPException(500, f"打不开资源管理器：{e}") from e
    return {"ok": True, "path": str(p)}


@router.post("/api/notify")
def ping_desktop(payload: dict | None = None):
    """跑完了提醒一下：任务栏闪 +（可关的）一声提示音。

    前端只在"页面不可见"时调（切走了才需要提醒）。开关控制的是**声音**，
    闪任务栏一直有 —— 它不吵人，但能让人一眼看见。
    """
    payload = payload or {}
    res = sysnotify.notify(title=str(payload.get("title") or "LAser"),
                           body=str(payload.get("body") or ""),
                           sound=bool(CONFIG.notify_sound))
    return {"ok": True, **res}
