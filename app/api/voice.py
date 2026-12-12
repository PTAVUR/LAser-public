"""`/api/voice` 相关路由：朗读。

为什么要经过后端、不让前端直连 9880：

1. **跨域**：9880 是别人起的 FastAPI，没给本站开 CORS；
2. **路径**：`ref_audio_path` 要传服务那侧的绝对路径，这本机路径不该出现在前端；
3. **错误**：服务失败返回 400 + `{"message": …}`，得翻译成"下一步该怎么办"。

合成一次要几秒（冷启动十几秒），所以这里的超时给得很宽；前端在等的时候
显示"合成中"，不是卡死。
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import as_bool
from .. import edge, localai, voice
from ..config import CONFIG, apply_edge_settings, apply_voice_settings
from ..voice import VoiceError

router = APIRouter()

# 本地 ASR 一次只能吃一段音频：模型/线程池被 40 个并发请求同时占满时，
# 每个请求都要等到超时，桌面聊天也会跟着卡。拿不到锁直接 429，让客户端稍后再试。
_ASR_LOCK = threading.Semaphore(1)

# 按来源限速：同一段会话/同一 IP 至少间隔 1 秒，每分钟最多 30 次。
# 目的不是鉴权，而是防手机重试风暴/多设备抢唯一的转写槽。
_ASR_RATE_LOCK = threading.Lock()
_ASR_HITS: dict[str, list[float]] = {}
_ASR_INTERVAL = 1.0
_ASR_PER_MIN = 30


def _asr_source(request: Request) -> str:
    """来源 key：优先会话 Cookie（哈希后存），否则用 IP。"""
    try:
        from .remote import COOKIE, peer_loopback

        token = (request.cookies.get(COOKIE) or "").strip()
        if token:
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
            return "s:" + digest
        host = (request.client.host if request.client else "") or "unknown"
        if peer_loopback(request):
            fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
            if fwd:
                host = fwd
        return "ip:" + host
    except Exception:  # noqa: BLE001
        host = (request.client.host if request.client else "") or "unknown"
        return "ip:" + host


def _asr_rate_check(request: Request) -> tuple[bool, int]:
    """返回 (allowed, retry_after_seconds)。"""
    now = time.monotonic()
    key = _asr_source(request)
    with _ASR_RATE_LOCK:
        hits = [t for t in _ASR_HITS.get(key, []) if now - t < 60]
        wait = 0.0
        if hits and now - hits[-1] < _ASR_INTERVAL:
            wait = _ASR_INTERVAL - (now - hits[-1])
        elif len(hits) >= _ASR_PER_MIN:
            wait = 60 - (now - hits[0])
        if wait > 0:
            _ASR_HITS[key] = hits
            return False, max(1, int(math.ceil(wait)))
        hits.append(now)
        _ASR_HITS[key] = hits
        # 防止字典随来源无限增长：超过 1024 个来源时清掉一分钟没活动的。
        if len(_ASR_HITS) > 1024:
            for old, old_hits in list(_ASR_HITS.items()):
                if not [t for t in old_hits if now - t < 60]:
                    _ASR_HITS.pop(old, None)
        return True, 0


def _fail(e: VoiceError) -> JSONResponse:
    """失败要带 code/hint：前端据此决定是"去开服务"还是"换句话念"。"""
    return JSONResponse(status_code=e.status, content={
        "code": e.code, "message": e.message, "hint": e.hint})


@router.get("/api/voice/status")
def voice_status():
    """开关 / 服务在不在 / 有哪些声线（含不可用的原因）。"""
    return voice.status()


# ── ASR：电脑端 Gemma 4 E2B 音频塔，手机只负责录 WAV ────────────
# 只做转写，不做问答；手机拿到文字后先放进输入框让用户确认。
# 独立命名空间 /api/asr，避免和上面的 TTS /api/voice 混淆。

def _asr_install_state() -> tuple[bool, str]:
    """检测本地小模型是否真的装好（仓库 + venv + 权重）。

    小模型是**选装件**：没装时所有语音入口都必须安静地消失，
    云端大模型的聊天/任务路径完全不受影响。
    """
    try:
        rd = localai.readiness()
        return bool(rd.get("ok")), "、".join(str(x) for x in (rd.get("missing") or []))
    except Exception as e:  # noqa: BLE001
        return False, f"检测失败：{type(e).__name__}"


@router.get("/api/asr/status")
def asr_status(response: Response):
    """本地语音模型是否装好、服务是否在跑、能不能转写。

    `installed` / `enabled` / `available` 分开，手机只认 `available`：
      - 没装：麦克风隐藏，云端大模型的聊天/任务照常；
      - 装了但服务没跑：先隐藏；开关只决定要不要自动拉起；
      - 服务 ready + asr：麦克风出现，开关关着也按实际能力可用。
    """
    # 手机每 20 秒轮询一次；不能让它读到缓存的“不可用”，否则模型就绪后
    # 麦克风永远不出现。
    response.headers["Cache-Control"] = "no-store"
    installed, _missing = _asr_install_state()
    enabled = bool(CONFIG.local_ai)
    if not installed:
        return {"available": False, "installed": False, "enabled": enabled,
                "ready": False, "model": "gemma-4-E2B", "cloud_ok": True,
                "reason": "未安装本地语音模型（选装）；云端大模型不受影响"}
    try:
        st = localai.status()
    except Exception as e:  # noqa: BLE001
        return {"available": False, "installed": True, "enabled": enabled,
                "ready": False, "model": "gemma-4-E2B", "cloud_ok": True,
                "reason": f"本地小模型状态读取失败：{type(e).__name__}"}
    # 只看“实际能不能转”，不看开关键：服务是手动起过、或开机自启的，
    # 只要健康检查说 ready+asr，麦克风就该出现。开关只决定要不要自动拉起。
    ready = bool(st.get("running")) and bool(st.get("ready")) \
        and bool(st.get("asr", False))
    reason = ""
    if not st.get("running"):
        reason = ("本地小模型已安装，但没有运行；可在电脑设置里启用"
                  if not enabled else "本地小模型服务没在运行")
    elif not st.get("ready"):
        reason = "本地小模型正在加载"
    elif not st.get("asr"):
        reason = "当前本地服务没有音频转写能力"
    return {"available": ready, "installed": True, "enabled": enabled,
            "ready": bool(st.get("ready")), "model": "gemma-4-E2B",
            "cloud_ok": True, "reason": reason}


@router.post("/api/asr/transcribe")
async def asr_transcribe(request: Request):
    """手机上传 16k 单声道 WAV；电脑用 Gemma 4 E2B 转成文字。"""
    installed, _missing = _asr_install_state()
    if not installed:
        return JSONResponse(status_code=503, content={
            "ok": False,
            "error": "未安装本地语音模型（选装）；云端大模型不受影响"})
    try:
        st = await asyncio.to_thread(localai.status)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=503, content={
            "ok": False, "error": f"本地小模型状态读取失败：{type(e).__name__}"})
    if not st.get("running") or not st.get("ready") or not st.get("asr"):
        return JSONResponse(status_code=503, content={
            "ok": False,
            "error": "本地小模型没就绪" if not st.get("ready") else "本地模型没有音频能力"})
    cl = (request.headers.get("content-length") or "").strip()
    if not cl.isdigit():
        raise HTTPException(411, "缺少 Content-Length，无法限制音频大小")
    if int(cl) > 8 * 1024 * 1024:
        raise HTTPException(413, "音频太大（最多 8MB）")
    # 限速在**读 body 之前**：否则重试风暴每次先传 8MB 才拿到 429。
    allowed, retry_after = _asr_rate_check(request)
    if not allowed:
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            content={"ok": False,
                     "error": f"语音转写太频繁，请 {retry_after} 秒后再试"})
    data = await request.body()
    if not data:
        raise HTTPException(400, "没有收到音频")
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(413, "音频太大（最多 8MB）")

    def _run_transcribe():
        # 锁必须在**工作线程内部**持有：协程被取消时 to_thread 的线程不会停，
        # 在协程 finally 里释放会让下一段音频和仍在跑的这段同时进模型。
        if not _ASR_LOCK.acquire(blocking=False):
            return {"ok": False, "busy": True}
        try:
            return localai.transcribe(data)
        finally:
            _ASR_LOCK.release()

    result = await asyncio.to_thread(_run_transcribe)
    if result.get("busy"):
        return JSONResponse(status_code=429,
            headers={"Retry-After": "1"},
            content={"ok": False, "error": "语音转写正在忙，请等上一段结束后再试"})
    if not result.get("ok"):
        return JSONResponse(status_code=502, content={
            "ok": False, "error": result.get("error") or "转写失败"})
    return {"ok": True, "text": result.get("text") or "",
            "ms": int(result.get("ms") or 0)}


def _wav(data: bytes, info: dict) -> Response:
    """音频直出（克隆是 wav，edge 是 mp3）。两个端点共用一份头，
    免得只改一边，前端读到的字段时有时无。"""
    return Response(content=data, media_type=info.get("mime") or "audio/wav",
                    headers={
        "Cache-Control": "no-store",
        # 头里只放 ASCII：声线名是中文，塞进 header 会编码错误
        "X-Voice-Cached": "1" if info["cached"] else "0",
        "X-Voice-Chars": str(info["chars"]),
        "X-Voice-Truncated": "1" if info["truncated"] else "0",
        "X-Voice-Engine": info.get("engine") or "clone",
        # RVC 没起来时回退 clone：值只有 "clone" 或空（ASCII，能进 header）。
        # 界面据此说一句"用了近似音色"，否则用户只会觉得"今天嗓子不对"。
        "X-Voice-Fallback": str(info.get("fallback") or ""),
    })


@router.post("/api/voice/speak")
def voice_speak(payload: dict | None = None):
    """正文 → wav 字节。

    用 POST 而不是 GET：一段结论几百字，中文百分号编码后 GET 的 URL 会顶到
    几 KB，有些中间层会直接 414；POST 没有这个问题。
    """
    body = payload or {}
    try:
        data, info = voice.synthesize(str(body.get("text") or ""),
                                     str(body.get("style") or "") or None)
    except VoiceError as e:
        return _fail(e)
    return _wav(data, info)


@router.get("/api/voice/speak")
def voice_speak_get(text: str = "", style: str = ""):
    """同一个东西的 GET 版：只给"在地址栏里试一句"用，短句才合适。"""
    try:
        data, info = voice.synthesize(text, style or None)
    except VoiceError as e:
        return _fail(e)
    return _wav(data, info)


@router.post("/api/voice/start")
def voice_start():
    """一键启动语音服务（在跑就什么都不做）。

    返回得很快：真拉起服务要十几秒到一分钟加载模型，这里只负责"把火点着"，
    前端拿到 202 之后自己轮询 /api/voice/status 看什么时候在线。
    """
    try:
        return voice.start_service()
    except VoiceError as e:
        return _fail(e)


@router.post("/api/voice/stop")
def voice_stop():
    """停掉 GPT-SoVITS + RVC，并让 watchdog 别再拉起。

    会连 QQ 机器人的语音一起停（共用两个服务）—— 返回的 message 里写明，
    界面原样显示就行。
    """
    return voice.stop_service()


@router.post("/api/voice/settings")
def voice_settings(payload: dict | None = None):
    """保存语音设置。字段缺省 = 这次不改（只切开关不该抹掉服务地址）。"""
    body = payload or {}
    try:
        apply_voice_settings(
            enabled=None if body.get("enabled") is None else as_bool(body.get("enabled")),
            service=None if body.get("service") is None else str(body.get("service")),
            style=None if body.get("style") is None else str(body.get("style")),
            auto=None if body.get("auto") is None else as_bool(body.get("auto")),
            max_chars=None if body.get("max_chars") is None
            else int(body.get("max_chars")),
            speed=None if body.get("speed") is None else float(body.get("speed")),
            volume=None if body.get("volume") is None else int(body.get("volume")),
            retry=None if body.get("retry") is None else int(body.get("retry")),
        )
    except OSError as e:
        return JSONResponse(status_code=500, content={
            "code": "save", "message": f"写入配置失败：{e}", "hint": ""})
    except (TypeError, ValueError) as e:
        return JSONResponse(status_code=400, content={
            "code": "bad_request", "message": f"语音设置参数不合法：{e}", "hint": ""})
    # 声线可能换了（style 改了），别让 2 秒缓存把旧结果顶回去
    voice.reset_cache()
    return {"ok": True, **voice.status()}


# ---------------------------------------------------------------- edge（在线）

@router.get("/api/voice/edge")
def edge_state():
    """edge 这条链路装没装、有哪些预置声线、调试参数、最近一次合成。"""
    return edge.debug_payload()


@router.post("/api/voice/edge/settings")
def edge_settings(payload: dict | None = None):
    """保存调试区的全局覆盖。留空字符串 = 回到各声线的预置值。

    参数在这里就规范化（`10` / `+10%` 都收），填错了当场报，不写进 .env 再让人
    等到合成时才发现。
    """
    body = payload or {}
    # 音色单独处理：`normalize` 对空串会回落成默认音色（那是给合成用的），
    # 但"清空自定义音色"要的正是空串，否则会凭空多出一条「自定义」声线。
    def _raw(key: str) -> str:
        return ("" if body.get(key) is None else str(body.get(key))).strip()

    try:
        norm = edge.normalize(rate=_raw("rate"), pitch=_raw("pitch"),
                              volume=_raw("volume"), voice=_raw("voice"))
    except edge.EdgeError as e:
        return JSONResponse(status_code=e.status, content={
            "code": e.code, "message": e.message, "hint": e.hint})

    # 空字符串是"用预置值"，不能被规范化成 +0% —— 否则调试区再也退不回预置
    try:
        apply_edge_settings(
            voice=None if body.get("voice") is None else (norm["voice"] if _raw("voice") else ""),
            rate=None if body.get("rate") is None else (norm["rate"] if _raw("rate") else ""),
            pitch=None if body.get("pitch") is None else (norm["pitch"] if _raw("pitch") else ""),
            volume=None if body.get("volume") is None else (norm["volume"] if _raw("volume") else ""),
            debug=None if body.get("debug") is None else bool(body.get("debug")),
        )
    except (OSError, TypeError, ValueError) as e:
        return JSONResponse(status_code=500, content={
            "code": "save", "message": f"写入配置失败：{e}", "hint": ""})
    voice.reset_cache()
    return {"ok": True, **edge.debug_payload()}


@router.get("/api/voice/edge/voices")
def edge_voices(q: str = "", limit: int = 60):
    """在线音色表（调试用）：给"自定义音色"填 ID 时查。"""
    try:
        return edge.voices(q, max(1, min(int(limit), 200)))
    except edge.EdgeError as e:
        return JSONResponse(status_code=e.status, content={
            "code": e.code, "message": e.message, "hint": e.hint})


@router.post("/api/voice/edge/preview")
def edge_preview(payload: dict | None = None):
    """不保存、直接按这组参数念一句 —— 调试时听完再决定要不要落盘。"""
    body = payload or {}
    text = str(body.get("text") or "这是一句 Edge 语音试听。").strip()[:200]
    try:
        norm = edge.normalize(
            rate=str(body.get("rate") or ""),
            pitch=str(body.get("pitch") or ""),
            volume=str(body.get("volume") or ""),
            voice=str(body.get("voice") or ""),
        )
        data = edge.synth(text, {**norm, "name": "edge-preview"})
    except edge.EdgeError as e:
        return JSONResponse(status_code=e.status, content={
            "code": e.code, "message": e.message, "hint": e.hint})
    return Response(content=data, media_type="audio/mpeg", headers={
        "Cache-Control": "no-store",
        "X-Voice-Engine": "edge",
    })
