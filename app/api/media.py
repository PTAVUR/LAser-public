"""音频/视频预览的转码与缓存接口。"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from .. import media_preview, state
from ..remote_policy import LEASE
from ..sandbox import SandboxError
from .remote import desktop_authorized, desktop_ok

router = APIRouter()


def _needs_write(request: Request) -> bool:
    """转码相关的读/取消/取产物都要和创建口同一道门。

    远程会话拿到 job_id 也不该能拉本机转码产物或取消本机任务。
    """
    return not (desktop_ok(request) or LEASE.active())


def _assert_write(request: Request) -> None:
    if _needs_write(request):
        raise HTTPException(
            403, "远程预览转码需要先在电脑「设置 → 远程」开启 30 分钟临时写入。")


@router.post("/api/media/transcode")
def media_transcode(payload: dict, request: Request):
    # 转码会跑 ffmpeg 并写缓存，属于远程写入/本机进程操作；远程必须租约。
    _assert_write(request)
    raw = str((payload or {}).get("path") or "").strip()
    if not raw:
        raise HTTPException(400, "缺少文件路径")
    try:
        target = state.SANDBOX.resolve(raw, must_exist=True)
    except SandboxError as e:
        raise HTTPException(403, str(e)) from e
    if not target.is_file():
        raise HTTPException(400, "不是文件")
    kind = media_preview.kind_of(target)
    if kind not in ("audio", "video"):
        raise HTTPException(400, "这个文件不是音频/视频")
    if media_preview.is_native(target):
        # 浏览器能直接播的格式不需要转码：返回一个已完成的结果，
        # 避免 requires_ffmpeg()=False 时仍去启动 ffmpeg 的语义矛盾。
        return {
            "ok": True, "job_id": "", "status": "done", "progress": 100.0,
            "error": "", "kind": kind, "direct": True, "duration": 0,
            "url": "/api/file?path=" + quote(str(target), safe="") + "&download=0",
        }
    if media_preview.requires_ffmpeg(target) and not media_preview.ffmpeg_available():
        raise HTTPException(
            503, "本机没有 ffmpeg/ffprobe，无法转码；可以下载文件用系统播放器打开。")
    try:
        job = media_preview.start(target, kind)
    except media_preview.BusyError as e:
        raise HTTPException(429, str(e)) from e
    return job.public()


@router.get("/api/media/transcode/{job_id}")
def media_transcode_status(job_id: str, request: Request):
    _assert_write(request)
    job = media_preview.get(job_id)
    if job is None:
        raise HTTPException(404, "转码任务不存在或已过期")
    return job.public()


@router.post("/api/media/transcode/{job_id}/cancel")
def media_transcode_cancel(job_id: str, request: Request):
    _assert_write(request)
    if not media_preview.cancel(job_id):
        raise HTTPException(404, "转码任务不存在或已结束")
    return {"ok": True}


@router.get("/api/media/output/{job_id}")
def media_output(job_id: str, request: Request):
    _assert_write(request)
    job = media_preview.get(job_id)
    if job is None or job.status != "done" or not job.output.is_file():
        raise HTTPException(404, "转码结果还没准备好")
    # 转码产物是 .mp4/.m4a；NCM 解密出来可能是 .mp3/.flac/.ogg/.wav，
    # 不能一律按 audio/mp4 下发 —— nosniff 下浏览器会拒绝播放。
    mime = (media_preview.mime_of(job.output)
            or ("video/mp4" if job.kind == "video" else "audio/mp4"))
    resp = FileResponse(job.output, media_type=mime,
                        headers={"Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff"})
    resp.headers["Content-Disposition"] = 'inline; filename="preview' + job.output.suffix + '"'
    return resp


@router.get("/api/media/cache")
def media_cache_status(request: Request):
    if not desktop_authorized(request):
        raise HTTPException(403, "媒体缓存只能在电脑本机查看/清理")
    return JSONResponse(media_preview.cache_stats(),
                        headers={"Cache-Control": "no-store"})


@router.delete("/api/media/cache")
def media_cache_clear(request: Request):
    if not desktop_authorized(request):
        raise HTTPException(403, "媒体缓存只能在电脑本机查看/清理")
    return media_preview.clear_cache()
