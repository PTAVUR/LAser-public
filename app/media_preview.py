"""音频/视频预览：浏览器能播的直接播，不能播的用 ffmpeg 转一份缓存。

NCM 是加密容器：先解密出里面的 MP3/FLAC/OGG/WAV（不需要 ffmpeg），再交给播放器。

设计约束：
- 默认不限制时长/分辨率/缓存大小（用户可在 .env 调）；
- 但最多同时跑 2 个转码，避免把桌面 CPU 占死；
- 有进度、可取消，取消/失败会删掉半成品；
- 缓存放在用户应用数据目录，不进工作区，模型读不到；
- 没有 ffmpeg 时明确报“需要转码但未安装”，不回退成播放失败。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import ncm
from .childenv import clean_env

NCM_EXTS = {".ncm"}
AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus",
    ".wma", ".ape", ".amr", ".aiff", ".aif", ".mka", ".ac3", ".dts",
    ".mid", ".midi", ".weba",
}
AUDIO_EXTS |= NCM_EXTS
VIDEO_EXTS = {
    ".mp4", ".m4v", ".webm", ".ogv", ".mov", ".mkv", ".avi", ".flv",
    ".wmv", ".ts", ".mts", ".m2ts", ".3gp", ".rmvb", ".rm", ".mpg",
    ".mpeg", ".vob", ".asf", ".f4v",
}
NATIVE_AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".oga",
                ".opus", ".weba"}
NATIVE_VIDEO = {".mp4", ".m4v", ".webm", ".ogv", ".mov", ".3gp"}

MIME_TYPES = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".aac": "audio/aac", ".flac": "audio/flac", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".opus": "audio/ogg", ".wma": "audio/x-ms-wma",
    ".ape": "audio/x-ape", ".amr": "audio/amr", ".aiff": "audio/aiff",
    ".aif": "audio/aiff", ".mka": "audio/x-matroska", ".ac3": "audio/ac3",
    ".dts": "audio/vnd.dts", ".mid": "audio/midi", ".midi": "audio/midi",
    ".weba": "audio/webm",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".ogv": "video/ogg", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo", ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv",
    ".ts": "video/mp2t", ".mts": "video/mp2t", ".m2ts": "video/mp2t",
    ".3gp": "video/3gpp", ".rmvb": "video/vnd.rn-realvideo",
    ".rm": "application/vnd.rn-realmedia", ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg", ".vob": "video/dvd", ".asf": "video/x-ms-asf",
    ".f4v": "video/x-f4v",
}

_MAX_JOBS = 2
# 排队/运行中的任务总数上限：每个请求都起一个线程，若不封顶，用户连续点几次
# 就能把线程和磁盘 IO 全堆在 ffmpeg 前面。超过这个数直接回 429，让用户先等一等。
_MAX_ACTIVE_JOBS = 8
_SEM = threading.Semaphore(_MAX_JOBS)
_LOCK = threading.Lock()
_JOBS: dict[str, "Job"] = {}
_JOB_KEEP_SECONDS = 24 * 3600
_CACHE_DIR_NAME = "media-preview"


class BusyError(RuntimeError):
    """排队中的转码任务太多。API 层把它翻译成 429，而不是假装开始转码。"""


def _ffmpeg_timeout() -> int:
    """单次转码的最长等待秒数。

    默认 30 分钟；也接受 .env 里已有的 MEDIA_TIMEOUT，避免用户为同一类事情
    配两个开关。配坏了/配成 0 就退回默认值，绝不让超时失效。
    """
    raw = (os.getenv("MEDIA_PREVIEW_TIMEOUT")
           or os.getenv("MEDIA_TIMEOUT") or "").strip()
    try:
        value = int(raw) if raw else 1800
    except ValueError:
        value = 1800
    return max(60, value)



def kind_of(path: Path | str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in AUDIO_EXTS:
        return "audio"
    if suffix in VIDEO_EXTS:
        return "video"
    return ""


def mime_of(path: Path | str) -> str:
    return MIME_TYPES.get(Path(path).suffix.lower(), "")


def is_native(path: Path | str) -> bool:
    suffix = Path(path).suffix.lower()
    return suffix in NATIVE_AUDIO or suffix in NATIVE_VIDEO


def is_ncm(path: Path | str) -> bool:
    return Path(path).suffix.lower() in NCM_EXTS


def requires_ffmpeg(path: Path | str) -> bool:
    """只有浏览器不能直接播、需要 ffmpeg 转码的格式才返回 True。

    原生 MP3/MP4 等直接走 /api/file；NCM 只需要解密，不依赖 ffmpeg。
    """
    if is_ncm(path):
        return False
    return kind_of(path) in ("audio", "video") and not is_native(path)


def cache_home() -> Path:
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "LAser" / _CACHE_DIR_NAME
    base = os.getenv("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "laser" / _CACHE_DIR_NAME


def _tool(name: str) -> str:
    raw = (os.getenv(name.upper() + "_EXE") or "").strip()
    if raw and Path(raw).is_file():
        return raw
    return shutil.which(name) or ""


def ffmpeg_available() -> bool:
    return bool(_tool("ffmpeg") and _tool("ffprobe"))


def _cache_key(src: Path) -> str:
    try:
        st = src.stat()
        raw = f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        raw = str(src)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _probe_duration(ffprobe: str, src: Path) -> float:
    try:
        p = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(src)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, env=clean_env(), check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if p.returncode == 0:
            return float((json.loads(p.stdout or "{}").get("format") or {}).get("duration") or 0)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


@dataclass
class Job:
    id: str
    src: Path
    kind: str
    output: Path
    status: str = "queued"      # queued | running | done | error | cancelled
    progress: float = 0.0
    error: str = ""
    created: float = field(default_factory=time.time)
    proc: subprocess.Popen | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    duration: float = 0.0
    mode: str = "ffmpeg"        # ffmpeg | ncm

    def public(self) -> dict:
        return {
            "ok": self.status not in ("error", "cancelled"),
            "job_id": self.id,
            "status": self.status,
            "progress": round(self.progress, 1),
            "error": self.error,
            "kind": self.kind,
            "url": f"/api/media/output/{self.id}?v={int(self.created)}"
                   if self.status == "done" else "",
            "direct": is_native(self.src),
            "duration": int(self.duration or 0),
        }


def _cleanup_old_jobs() -> None:
    """清掉过期任务记录，并**同时删掉它们对应的缓存文件**。

    只 pop 字典不删文件的话，界面上「缓存」会一直涨，用户点清理前根本不知道
    这些是已经被忘掉的转码产物。删之前确认没有别的任务还引用同一个输出。
    """
    now = time.time()
    removed: list[Path] = []
    with _LOCK:
        old = [k for k, v in _JOBS.items()
               if v.status in ("done", "error", "cancelled")
               and now - v.created > _JOB_KEEP_SECONDS]
        for k in old:
            job = _JOBS.pop(k, None)
            if job is None:
                continue
            if any(other.output == job.output for other in _JOBS.values()):
                continue
            removed.append(job.output)
    for path in removed:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _discard_output(job: Job) -> None:
    """删掉失败/取消任务的半成品；若已有新任务复用同一输出则不要删。"""
    with _LOCK:
        if any(other is not job and other.output == job.output
               for other in _JOBS.values()):
            return
    try:
        job.output.unlink(missing_ok=True)
    except OSError:
        pass


def start(src: Path, kind: str) -> Job:
    """开始（或复用）一个转码任务；同一源文件复用同一个输出。"""
    _cleanup_old_jobs()
    home = cache_home()
    home.mkdir(parents=True, exist_ok=True)
    mode = "ncm" if is_ncm(src) else "ffmpeg"
    if mode == "ncm":
        # 输出后缀跟容器里的真实格式走：MP3 就存 .mp3，FLAC 就存 .flac。
        # 读头失败时先按 .mp3 建任务，让 _run 把明确错误带回前端。
        fmt = "mp3"
        try:
            fmt = str(ncm.open_ncm(src).get("format") or "mp3").lower()
        except Exception:  # noqa: BLE001
            pass
        if fmt not in ("mp3", "flac", "ogg", "wav"):
            fmt = "mp3"
        ext = "." + fmt
    else:
        ext = ".mp4" if kind == "video" else ".m4a"
    output = home / (_cache_key(src) + ext)
    with _LOCK:
        for job in list(_JOBS.values()):
            if (job.src == src and job.kind == kind
                    and job.status in ("queued", "running", "done")):
                # 缓存可能刚被「清理预览缓存」删掉：别把一个已完成但文件没了的
                # 任务再交回去，否则前端拿到 URL 只会 404。
                if job.status == "done" and not job.output.is_file():
                    _JOBS.pop(job.id, None)
                    break
                return job
        active = sum(1 for v in _JOBS.values()
                     if v.status in ("queued", "running"))
        if active >= _MAX_ACTIVE_JOBS:
            raise BusyError(
                f"排队中的预览任务太多（最多 {_MAX_ACTIVE_JOBS} 个），请稍后再试。")
        job = Job(id="media_" + uuid.uuid4().hex[:12], src=src, kind=kind,
                  output=output, mode=mode)
        _JOBS[job.id] = job
    if output.is_file() and output.stat().st_size > 0:
        job.status = "done"
        job.progress = 100.0
        return job
    threading.Thread(target=_run, args=(job,), daemon=True,
                     name=f"laser-media-preview-{job.id}").start()
    return job


def get(job_id: str) -> Job | None:
    with _LOCK:
        return _JOBS.get(str(job_id or ""))


def cancel(job_id: str) -> bool:
    job = get(job_id)
    if not job or job.status not in ("queued", "running"):
        return False
    job.cancel.set()
    job.status = "cancelled"
    p = job.proc
    if p is not None:
        try:
            p.terminate()
        except Exception:  # noqa: BLE001
            pass
    return True


def _run_ncm(job: Job) -> None:
    """NCM 不走 ffmpeg：解密出里面的 MP3/FLAC/OGG/WAV 就能直接播。"""
    try:
        free = shutil.disk_usage(job.output.parent).free
        if free < 512 * 1024 * 1024:
            job.status = "error"
            job.error = "磁盘剩余空间不足 512MB，已停止解密。"
            return
    except OSError:
        pass

    def progress(pct: float) -> None:
        job.progress = min(99.0, float(pct))

    try:
        ncm.decode_to(job.src, job.output, progress=progress, cancel=job.cancel)
        if job.cancel.is_set():
            job.status = "cancelled"
            job.error = "已取消"
        elif not job.output.is_file() or job.output.stat().st_size <= 0:
            job.status = "error"
            job.error = "解密后没有生成有效音频"
        else:
            job.status = "done"
            job.progress = 100.0
    except ncm.NcmError as e:
        if job.cancel.is_set():
            job.status = "cancelled"
            job.error = "已取消"
        else:
            job.status = "error"
            job.error = e.message + (f"（{e.hint}）" if e.hint else "")
    except Exception as e:  # noqa: BLE001
        job.status = "error"
        job.error = f"{type(e).__name__}: {e}"
    finally:
        if job.status != "done":
            _discard_output(job)
        job.proc = None


def _run(job: Job) -> None:
    if job.cancel.is_set():
        return
    job.status = "queued"
    with _SEM:
        if job.cancel.is_set():
            return
        job.status = "running"
        if job.mode == "ncm":
            _run_ncm(job)
            return
        ffmpeg, ffprobe = _tool("ffmpeg"), _tool("ffprobe")
        if not ffmpeg or not ffprobe:
            job.status = "error"
            job.error = "本机没有 ffmpeg/ffprobe；请安装 ffmpeg 后再试，或先下载文件用系统播放器。"
            return
        job.duration = _probe_duration(ffprobe, job.src)
        # 粗略检查磁盘：至少留 512MB；不限制输出大小，但不能把盘写死。
        try:
            free = shutil.disk_usage(job.output.parent).free
            if free < 512 * 1024 * 1024:
                job.status = "error"
                job.error = "磁盘剩余空间不足 512MB，已停止转码。"
                return
        except OSError:
            pass
        timeout = _ffmpeg_timeout()
        args = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(job.src), "-progress", "pipe:1", "-nostats"]
        if job.kind == "video":
            args += ["-map", "0:v:0?", "-map", "0:a:0?",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                     "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                     "-movflags", "+faststart", str(job.output)]
        else:
            args += ["-vn", "-c:a", "aac", "-b:a", "192k",
                     "-movflags", "+faststart", str(job.output)]
        err_file = None
        timer: threading.Timer | None = None
        timed_out = False
        try:
            # stderr 必须落到临时文件，不能用 PIPE：没人读的管道写满（约 64KB）
            # 之后 ffmpeg 会阻塞，父进程却在等 stdout 的下一行 —— 双方一起死锁。
            err_file = tempfile.TemporaryFile(mode="w+b")
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=err_file,
                text=True, encoding="utf-8", errors="replace",
                env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            job.proc = proc

            def _on_timeout() -> None:
                nonlocal timed_out
                # 进程刚好在计时器触发前结束：不要再 kill（PID 可能已被复用）。
                if proc.poll() is not None:
                    return
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(timeout, _on_timeout)
            timer.daemon = True
            timer.start()

            assert proc.stdout is not None
            for line in proc.stdout:
                if job.cancel.is_set():
                    break
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        us = int(line.split("=", 1)[1])
                        if job.duration > 0:
                            job.progress = min(99.0, us / 1_000_000 / job.duration * 100)
                    except ValueError:
                        pass

            if job.cancel.is_set():
                # 取消后不再读 stdout，先关掉读端，避免 wait() 时 ffmpeg 又写满管道。
                try:
                    proc.stdout.close()
                except OSError:
                    pass
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    code = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    code = proc.wait()
            else:
                code = proc.wait()

            if job.cancel.is_set():
                job.status = "cancelled"
                job.error = "已取消"
            elif code != 0:
                err = ""
                try:
                    err_file.seek(0, os.SEEK_END)
                    size = err_file.tell()
                    err_file.seek(max(0, size - 4000))
                    err = err_file.read().decode("utf-8", "replace").strip()[-600:]
                except Exception:  # noqa: BLE001
                    pass
                job.status = "error"
                if timed_out:
                    job.error = f"转码超过 {timeout} 秒，已终止。可以调大 .env 的 MEDIA_TIMEOUT 再试。"
                else:
                    job.error = err or f"ffmpeg 退出码 {code}"
            elif not job.output.is_file() or job.output.stat().st_size <= 0:
                job.status = "error"
                job.error = "ffmpeg 没有生成有效文件"
            else:
                job.status = "done"
                job.progress = 100.0
        except Exception as e:  # noqa: BLE001
            job.status = "error"
            job.error = f"{type(e).__name__}: {e}"
        finally:
            if timer is not None:
                timer.cancel()
            if err_file is not None:
                try:
                    err_file.close()
                except OSError:
                    pass
            if job.status != "done":
                _discard_output(job)
            job.proc = None


def cache_stats() -> dict:
    home = cache_home()
    files = list(home.glob("*")) if home.is_dir() else []
    total = 0
    for p in files:
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return {"dir": str(home), "files": len(files), "bytes": total}


def clear_cache() -> dict:
    home = cache_home()
    removed = 0
    with _LOCK:
        active = [v for v in _JOBS.values() if v.status in ("queued", "running")]
        busy = {str(v.output) for v in active}
        # NCM 解密先写 `.<输出名>.<pid>...tmp`：清理缓存时不能把这个正在写的
        # 临时文件删掉，否则任务会以“解密后没有生成有效音频”莫名失败。
        busy_stems = {v.output.stem for v in active if v.mode == "ncm"}
        # 缓存文件清掉后，已结束的任务记录也没有意义了（URL 只会 404）。
        for key, job in list(_JOBS.items()):
            if job.status not in ("queued", "running") and str(job.output) not in busy:
                _JOBS.pop(key, None)
    if home.is_dir():
        for p in home.glob("*"):
            if not p.is_file() or str(p) in busy:
                continue
            if p.name.startswith(".") and any(
                    p.name.startswith(f".{stem}.") for stem in busy_stems):
                continue
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return {"ok": True, "removed": removed, **cache_stats()}
