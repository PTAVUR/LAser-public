"""Microsoft Edge 在线语音（`edge-tts`）：另一条朗读链路。

为什么单开一个模块，而不是塞进 `voice.py`：

- 它跟本机 GPT-SoVITS **完全是两回事**：不占显存、要联网、返回 mp3 而不是 wav、
  失败原因是"被墙 / 参数非法 / 这个音色不存在"，跟"参考音频不合格"不是一类；
- 调试时要看的是**真实请求参数**（voice / rate / pitch / volume）和耗时，
  把这份记账放在 `voice.py` 里会把那个已经不短的文件再撑大。

对外只暴露四件事：`available()`、`styles()`（给声线下拉用）、`synth()`、
`last()`（最近一次合成的调试信息）。参数由 `app/config.py` 的 `voice_edge_*`
控制 —— 留空表示"用各声线自己的预置值"。
"""
from __future__ import annotations

import asyncio
import re
import threading
import time

from .config import CONFIG

# 预置声线：名字是给人看的，voice 是微软那边的 ID。
# 挑的都是中文常用音色 + 一个英文，够覆盖"念中文/念英文"两种场合。
PRESETS: dict[str, dict] = {
    "晓晓": {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"},
    "晓伊": {"voice": "zh-CN-XiaoyiNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"},
    "云希": {"voice": "zh-CN-YunxiNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"},
    "云扬": {"voice": "zh-CN-YunyangNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"},
    "Aria": {"voice": "en-US-AriaNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"},
}

DEFAULT_VOICE = PRESETS["晓晓"]["voice"]


class EdgeError(Exception):
    """带错误码的 edge 合成错误。`transient` 决定要不要重试（网络抖动值得重试）。"""

    def __init__(self, code: str, message: str, hint: str = "",
                 status: int = 502, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status
        self.transient = transient


# ---------------------------------------------------------------- 参数规范化

def _pct(value: str, default: str = "+0%") -> str:
    """`10` / `+10` / `10%` / `-5%` → `+10%` / `+10%` / `+10%` / `-5%`。

    微软那两个参数只认带符号的百分比；用户手输 `10` 是常态，这里替他补齐，
    而不是丢一个 400 回去让他猜格式。
    """
    raw = str(value or "").strip().replace("％", "%")
    if not raw:
        return default
    m = re.fullmatch(r"([+-]?\d{1,3})\s*%?", raw)
    if not m:
        raise EdgeError("edge_param", f"语速/音量格式不对：{raw}",
                        hint="写成 10% 或 +10% / -5% 都可以", status=400)
    num = max(-100, min(int(m.group(1)), 200))
    return f"{num:+d}%"


def _hz(value: str, default: str = "+0Hz") -> str:
    """`10` / `+10Hz` / `-5Hz` → `+10Hz`。音高单位是 Hz，不是百分比。"""
    raw = str(value or "").strip().replace("Ｈ", "H").replace("ｈ", "h")
    if not raw:
        return default
    m = re.fullmatch(r"([+-]?\d{1,3})\s*(?:[Hh]z)?", raw)
    if not m:
        raise EdgeError("edge_param", f"音高格式不对：{raw}",
                        hint="写成 10Hz 或 +10Hz / -5Hz 都可以", status=400)
    num = max(-100, min(int(m.group(1)), 100))
    return f"{num:+d}Hz"


def _voice_id(value: str) -> str:
    """只收"像 voice ID"的东西（字母数字、连字符、下划线）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not re.fullmatch(r"[A-Za-z]{2,3}-[A-Za-z]{2,}-[A-Za-z0-9]+Neural", raw):
        raise EdgeError("edge_param", f"音色 ID 看着不像：{raw}",
                        hint="形如 zh-CN-XiaoxiaoNeural（在调试区点「列出在线音色」可查）",
                        status=400)
    return raw


def normalize(rate: str = "", pitch: str = "", volume: str = "",
              voice: str = "", *, fallback_voice: str = "") -> dict:
    """把三组参数规范成微软认的写法；`voice` 空就用 fallback（再空用默认）。

    对外公开是因为 `voice.py` 解析机器人配置里 `engine: edge` 的声线时要用同一套
    规则 —— 两边各写一遍迟早不一致（`+4%` / `4%` / `4` 都得认）。
    """
    return {
        "voice": _voice_id(voice) or fallback_voice or DEFAULT_VOICE,
        "rate": _pct(rate, "+0%"),
        "pitch": _hz(pitch, "+0Hz"),
        "volume": _pct(volume, "+0%"),
    }


# ---------------------------------------------------------------- 声线表

def available() -> bool:
    """装了 `edge-tts` 才算可用（没装就是这条链路整个不存在，不是"暂时失败"）。"""
    try:
        import edge_tts  # noqa: F401
    except Exception:  # noqa: BLE001 —— 装坏了/缺依赖都算不可用
        return False
    return True


def overrides() -> dict:
    """调试区填的全局覆盖（留空就是 None，表示"用预置值"）。"""
    return {
        "rate": (CONFIG.voice_edge_rate or "").strip(),
        "pitch": (CONFIG.voice_edge_pitch or "").strip(),
        "volume": (CONFIG.voice_edge_volume or "").strip(),
        "voice": (CONFIG.voice_edge_voice or "").strip(),
    }


def styles() -> list[dict]:
    """给 `voice.styles()` 追加的 edge 声线。

    每条都带**算好之后的**参数（预置 + 调试覆盖），这样合成时不用再想一遍
    "到底用哪个值"，调试区改了立刻生效。
    """
    if not available():
        return []
    out: list[dict] = []
    ov = overrides()
    for name, base in PRESETS.items():
        try:
            entry = {
                "name": name, "engine": "edge", "usable": True, "problem": "",
                "source": "edge",
                "ref": "", "ref_name": "", "prompt_text": "", "prompt_lang": "",
                "infer": {}, "sovits": "", "gpt": "",
                "voice": base["voice"],
                "rate": _pct(ov["rate"], base["rate"]),
                "pitch": _hz(ov["pitch"], base["pitch"]),
                "volume": _pct(ov["volume"], base["volume"]),
            }
        except EdgeError:
            continue                     # 参数填坏了：这条先不出现在下拉里
        out.append(entry)

    # 调试区填了自定义音色：多出一条「自定义」，方便试任意 voice
    if ov["voice"]:
        try:
            voice_id = _voice_id(ov["voice"])
        except EdgeError:
            voice_id = ""
        if voice_id:
            out.append({
                "name": "自定义", "engine": "edge", "usable": True, "problem": "",
                "source": "edge",
                "ref": "", "ref_name": "", "prompt_text": "", "prompt_lang": "",
                "infer": {}, "sovits": "", "gpt": "",
                "voice": voice_id,
                "rate": _pct(ov["rate"], "+0%"),
                "pitch": _hz(ov["pitch"], "+0Hz"),
                "volume": _pct(ov["volume"], "+0%"),
            })
    return out


# ---------------------------------------------------------------- 合成

_LAST: dict = {}
_LAST_LOCK = threading.Lock()


def last() -> dict:
    """最近一次合成的调试信息（参数、耗时、字节、错误原文）。"""
    with _LAST_LOCK:
        return dict(_LAST)


def _remember(**kw) -> None:
    with _LAST_LOCK:
        _LAST.clear()
        _LAST.update(kw)


def _run(coro, timeout: float):
    """在同步世界（FastAPI 的 def 路由跑在线程池里）里跑一次协程。

    直接用 `asyncio.run` 就行：本函数所在线程没有事件循环；万一有（比如以后
    换成 async 路由），就退到独立线程里跑，避免 "event loop is already running"。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout))

    box: dict = {}

    def _worker():
        try:
            box["ok"] = asyncio.run(asyncio.wait_for(coro, timeout=timeout))
        except Exception as exc:  # noqa: BLE001 —— 暂存后由调用线程原样抛出
            box["err"] = exc

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    th.join(timeout + 5)
    if "err" in box:
        raise box["err"]
    return box.get("ok")


async def _stream(text: str, voice: str, rate: str, pitch: str, volume: str) -> bytes:
    import edge_tts

    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume)
    buf = bytearray()
    async for chunk in comm.stream():
        if chunk.get("type") == "audio":
            buf += chunk["data"]
    return bytes(buf)


def synth(text: str, entry: dict, timeout: float = 45.0) -> bytes:
    """念一句，返回 mp3 字节。失败抛 `EdgeError`（带 code/hint/transient）。"""
    if not available():
        raise EdgeError("edge_missing", "没装 edge-tts，这条链路用不了",
                        hint="pip install edge-tts（或重装本程序依赖）", status=503)
    voice = str(entry.get("voice") or DEFAULT_VOICE)
    rate = str(entry.get("rate") or "+0%")
    pitch = str(entry.get("pitch") or "+0Hz")
    volume = str(entry.get("volume") or "+0%")
    started = time.time()
    try:
        data = _run(_stream(text, voice, rate, pitch, volume), timeout)
    except TimeoutError as exc:
        _remember(at=started, ok=False, voice=voice, rate=rate, pitch=pitch,
                  volume=volume, chars=len(text), elapsed=time.time() - started,
                  error=f"超时（{timeout:.0f} 秒）")
        raise EdgeError("edge_timeout", f"edge 合成超时（{timeout:.0f} 秒没返回）",
                        hint="检查网络/代理；edge 需要连 Microsoft 的在线服务",
                        status=504, transient=True) from exc
    except EdgeError:
        raise
    except Exception as exc:      # edge-tts 的异常类型不固定，统一翻译
        msg = f"{type(exc).__name__}: {exc}"[:300]
        _remember(at=started, ok=False, voice=voice, rate=rate, pitch=pitch,
                  volume=volume, chars=len(text), elapsed=time.time() - started,
                  error=msg)
        raise EdgeError("edge_failed", f"edge 合成失败：{msg}",
                        hint="音色 ID 是否存在、网络是否通；调试区能看到原始报错",
                        status=502, transient=True) from exc

    if len(data) < 1024:
        _remember(at=started, ok=False, voice=voice, rate=rate, pitch=pitch,
                  volume=volume, chars=len(text), elapsed=time.time() - started,
                  error="返回的音频是空的")
        raise EdgeError("edge_empty", "edge 返回的音频是空的",
                        hint="换个音色再试；连续这样多半是账号/接口变了", status=502,
                        transient=True)
    _remember(at=started, ok=True, voice=voice, rate=rate, pitch=pitch,
              volume=volume, chars=len(text), elapsed=time.time() - started,
              bytes=len(data), error="")
    return data


# ---------------------------------------------------------------- 在线音色表

_VOICES: dict = {"at": 0.0, "items": []}
_VOICES_LOCK = threading.Lock()


def voices(prefix: str = "", limit: int = 400) -> dict:
    """拉一次微软的在线音色表（缓存 10 分钟）。

    这是调试用：用户想知道"到底有哪些 voice ID 可以填"。返回的是精简后的
    `[{id, gender, locale, name}]`，不是原始结构。
    """
    with _VOICES_LOCK:
        fresh = _VOICES["items"] and (time.monotonic() - _VOICES["at"]) < 600
        items = list(_VOICES["items"])
    if not fresh:
        if not available():
            raise EdgeError("edge_missing", "没装 edge-tts，查不了在线音色",
                            status=503)
        try:
            import edge_tts

            raw = _run(edge_tts.list_voices(), 30)
        except TimeoutError as exc:
            raise EdgeError("edge_timeout", "拉取在线音色超时", status=504,
                            transient=True) from exc
        except Exception as exc:
            raise EdgeError("edge_failed", f"拉取在线音色失败：{exc}",
                            hint="需要能连上 Microsoft 的 edge 服务",
                            status=502, transient=True) from exc
        items = [{"id": v.get("ShortName", ""),
                  "gender": v.get("Gender", ""),
                  "locale": v.get("Locale", ""),
                  "name": (v.get("FriendlyName") or "").split(" - ")[0]}
                 for v in raw if v.get("ShortName")]
        with _VOICES_LOCK:
            _VOICES.update(at=time.monotonic(), items=items)

    key = (prefix or "").strip().lower()
    hit = [v for v in items if not key or key in v["id"].lower()
           or key in v["name"].lower() or key in v["locale"].lower()]
    return {"count": len(hit), "total": len(items), "items": hit[:limit]}


def debug_payload() -> dict:
    """给设置面板的「Edge 调试」用的一份现状。"""
    ov = overrides()
    return {
        "available": available(),
        "presets": [{"name": n, "voice": b["voice"]} for n, b in PRESETS.items()],
        "override": ov,
        "debug": bool(CONFIG.voice_edge_debug),
        "last": last(),
    }
