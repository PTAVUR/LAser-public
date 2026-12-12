"""朗读：Microsoft Edge 在线语音（`edge-tts`）。

为什么经过后端、不让前端直连：
1. `edge-tts` 是 Python 包，浏览器里没有现成的等价物；
2. 合成一次要几秒，失败原因需要后端翻译成"下一步该怎么办"；
3. 音频缓存落在本机，第二次念同一段不用再联网。

这是一条**在线**链路：不占显存，但需要能连上 Microsoft 的语音服务。
声音、语速、音高、音量的可选值由 `app/edge.py` 提供，这里只负责
清洗正文、截断、查缓存、重试和给前端一份状态。
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from pathlib import Path

from . import edge
from .config import CONFIG

# 沿用原来的错误类型名：API 和测试都按 `VoiceError` 捕获。
VoiceError = edge.EdgeError


# ---------------------------------------------------------------- 文本清洗

_TAG_RE = re.compile(r"<[a-zA-Z]+[:：][^<>]*>")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_MD_RE = re.compile(r"[*_`~#>]+")
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u2669\u266C-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f]")


def clean(text: str) -> str:
    """给 TTS 前清洗：删掉代码块、链接、markdown 符号和 emoji，保留标点。"""
    s = str(text or "")
    s = _FENCE_RE.sub("，", s)
    s = _TAG_RE.sub("", s)
    s = _URL_RE.sub("，", s)
    s = _EMOJI_RE.sub("", s)
    s = _MD_RE.sub("", s)
    s = _CTRL_RE.sub("", s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\s*\n\s*", "，", s)
    s = re.sub(r"\s*([，。！？、,.!?;；:：])\s*", r"\1", s)
    s = re.sub(r"([，。！？、,.!?;；:：])\1+", r"\1", s)
    return s.strip(" ，,")


def _prepare(text: str) -> tuple[str, bool]:
    """清洗 + 截断。返回 `(能念的字, 是否被截过)`。"""
    spoken = clean(text)
    if not spoken:
        raise VoiceError("empty", "这句话里没有能念出来的字", status=400)
    limit = max(20, min(int(CONFIG.voice_max_chars), 4000))
    truncated = len(spoken) > limit
    if truncated:
        spoken = spoken[:limit].rstrip("，。、,")
    return spoken, truncated


# ---------------------------------------------------------------- 声线

def online() -> bool:
    """edge-tts 装了没有（这条链路整个是否可用）。"""
    return edge.available()


def styles() -> list[dict]:
    return edge.styles()


def default_style(items: list[dict] | None = None) -> str:
    """`VOICE_STYLE` 里选的那条；不在就退回第一条可用的。"""
    items = items if items is not None else styles()
    usable = [x for x in items if x.get("usable")]
    want = (CONFIG.voice_style or "").strip()
    if want:
        for x in usable:
            if x["name"] == want:
                return want
    return usable[0]["name"] if usable else ""


def pick_style(name: str | None = None) -> dict:
    items = styles()
    usable = [x for x in items if x.get("usable")]
    if not usable:
        raise VoiceError(
            "no_style",
            "没有可用的在线声线：先安装 edge-tts",
            hint="pip install edge-tts（或重装本程序依赖）",
            status=503,
        )
    want = (name or "").strip() or default_style(items)
    for x in usable:
        if x["name"] == want:
            return x
    raise VoiceError("style_unknown", f"没有叫「{want}」的声线", status=400)


def reset_cache() -> None:
    """声线表实时计算，切换设置后不需要额外失效；保留这个名字给调用方。"""
    return None


# ---------------------------------------------------------------- 缓存

_CACHE_LOCK = threading.Lock()


def _cache_key(text: str, entry: dict) -> str:
    payload = "|".join((
        str(entry.get("name") or ""), text,
        str(entry.get("voice") or ""), str(entry.get("rate") or ""),
        str(entry.get("pitch") or ""), str(entry.get("volume") or ""),
    ))
    safe = re.sub(r"[^\w\u4e00-\u9fa5]", "", str(entry.get("name") or "style")) or "style"
    return f"{safe}_{hashlib.md5(payload.encode('utf-8')).hexdigest()[:16]}.mp3"


def _cache_get(key: str) -> bytes | None:
    p = Path(CONFIG.voice_cache_dir) / key
    try:
        if p.is_file() and p.stat().st_size > 1024:
            return p.read_bytes()
    except OSError:
        pass
    return None


def _cache_put(key: str, data: bytes) -> None:
    try:
        d = Path(CONFIG.voice_cache_dir)
        d.mkdir(parents=True, exist_ok=True)
        p = d / key
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        _cache_prune(200)
    except OSError:
        pass


def _cache_prune(limit: int) -> None:
    root = Path(CONFIG.voice_cache_dir)
    try:
        files = sorted([*root.glob("*.mp3")], key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for p in files[:-limit] if len(files) > limit else []:
        try:
            p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 状态 / 合成

def status() -> dict:
    items = styles()
    usable = [x for x in items if x.get("usable")]
    available = edge.available()
    return {
        "enabled": bool(CONFIG.voice_enabled),
        "online": available,
        "config_ok": bool(usable),
        "styles": items,
        "style": default_style(items),
        "auto": bool(CONFIG.voice_auto),
        "max_chars": int(CONFIG.voice_max_chars),
        "volume": int(CONFIG.voice_volume),
        "retry": int(CONFIG.voice_retry),
        "hint": "" if available else "没装 edge-tts：pip install edge-tts",
        "engine": "edge",
        "edge": edge.debug_payload(),
    }


def synthesize(text: str, style: str | None = None) -> tuple[bytes, dict]:
    """把一段字合成 mp3。返回 `(字节, 说明)`，说明里有声线名与是否命中缓存。"""
    if not CONFIG.voice_enabled:
        raise VoiceError("off", "朗读功能关着",
                         hint="设置 → 语音，把开关打开", status=403)
    spoken, truncated = _prepare(text)
    entry = pick_style(style)
    key = _cache_key(spoken, entry)

    with _CACHE_LOCK:
        cached = _cache_get(key)
    if cached:
        return cached, {"style": entry["name"], "cached": True,
                        "chars": len(spoken), "truncated": truncated,
                        "mime": "audio/mpeg", "engine": "edge"}

    attempts = 1 + max(0, min(int(CONFIG.voice_retry or 0), 3))
    last: VoiceError | None = None
    for i in range(attempts):
        try:
            data = edge.synth(spoken, entry)
            if len(data) < 1024:
                raise VoiceError("edge_empty", "edge 返回的音频是空的",
                                 status=502, transient=True)
            with _CACHE_LOCK:
                _cache_put(key, data)
            return data, {"style": entry["name"], "cached": False,
                          "chars": len(spoken), "truncated": truncated,
                          "mime": "audio/mpeg", "engine": "edge"}
        except VoiceError as exc:
            last = exc
            if not exc.transient or i >= attempts - 1:
                raise
            time.sleep(0.8 * (i + 1))
    raise last or VoiceError("edge_failed", "edge 合成失败", status=502)
