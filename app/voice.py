"""朗读：把回复交给本机的 GPT-SoVITS 语音克隆服务念出来。

## 这套服务不是本项目的

它在 `F:\\dsh\\plugins\\napcat\\tts` —— 用户给自己的 QQ 机器人搭的 GPT-SoVITS v2Pro，
由 `启动语音服务.bat` 在 `127.0.0.1:9880` 起一个 FastAPI。这里**只调用**它：
不安装、不修改、更不把那 13.9GB 的模型打进 exe（包会从 54MB 变成十几个 G）。

## 接口形状（读 `api_v2.py` 源码确认过，不是猜的）

    GET /tts?text=…&text_lang=zh&ref_audio_path=<服务侧绝对路径>&prompt_text=…
            &prompt_lang=zh&text_split_method=cut5&batch_size=1&media_type=wav
            &streaming_mode=false&temperature=…&speed_factor=…（其余推理参数同名传）
    成功 → 裸 wav 字节（audio/wav）
    失败 → 400 + {"message": "…"}（参考音频读不到、时长不在 3~10 秒都是这条）

另外三个端点用来"换嗓子 / 看状态"：`/set_sovits_weights`、`/set_gpt_weights`、
`/cache_info`（返回服务**实际加载**的权重路径 —— 只信本地记账会在服务重启后
拿底模合成，音色听着像换了个人）。

## 声线：直接读机器人那份配置，不复制

`VOICE_HOME/qqbot/config.json -> voice.clone.styles`。为什么读它而不是抄一份：
换录音、调 `infer` 参数之后 QQ 和 LAser 必须同时变；抄一份就等着两边不一样。
`refs/` 下每段 wav（配同名 .txt 转写）也算一条声线 —— 情绪参考音频
（`缇宝_温柔` / `缇宝_撒娇` …）本来就是这个用途。

配置里 `engine: edge` 的声线（要靠微软在线合成）本程序没有那条链路，
列出来但标成不可用并写明原因；`engine: rvc` 的（缇宝）用它自己的 GPT-SoVITS
微调权重 + 参考音频走 clone —— 音色还是同一个人，韵律来源不同。

## 故意没做的两件事

1. **不做显存闸门**。QQ 侧那套 `gpu_guard` 有四个阈值、专门为 8G 卡量过；
   照搬只会在别的机器上误拒。合成失败就把服务返回的原话透给用户。
2. **不自动回退 edge-tts**。换个嗓子念，比"念不出来"更像 bug —— 宁可说清楚
   "服务没起来"，也不要突然变成另一个声音。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import CONFIG
from .childenv import clean_env


class VoiceError(Exception):
    """带错误码的朗读错误。码要能区分"去开服务"和"换句话念"。

    `transient` 决定要不要自动重试：服务刚崩在重启、显存被别的程序抢走、
    权重加载到一半 —— 这些都是等一秒就可能好的；而"参考音频不在 3~10 秒"
    这种，重试一百次也一样，白等还多占显存。
    """

    def __init__(self, code: str, message: str, hint: str = "",
                 status: int = 400, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status
        self.transient = transient


# 本机服务：**绕开系统代理**。开了 VPN/代理的机器上，urllib 默认会按 HTTPS_PROXY
# 把 127.0.0.1 的请求也送到代理去，结果就是"服务明明在跑却连不上"。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

CONNECT_TIMEOUT = 3.0
# 冷启动要加载模型（实测十几秒），第一句给足时间；之后通常 2~5 秒
READ_TIMEOUT = 240.0


# ---------------------------------------------------------------- 配置读取

_LOCK = threading.RLock()
_QQ_CACHE: dict = {"path": "", "mtime": 0.0, "data": {}}


def _qq_config() -> dict:
    """读机器人的 config.json（按 mtime 缓存，改了立刻生效，不用重启）。"""
    path = Path(CONFIG.voice_config)
    try:
        st = path.stat()
    except OSError:
        return {}
    with _LOCK:
        if _QQ_CACHE["path"] == str(path) and _QQ_CACHE["mtime"] == st.st_mtime:
            return _QQ_CACHE["data"]
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    with _LOCK:
        _QQ_CACHE.update(path=str(path), mtime=st.st_mtime, data=data)
    return data


def _clone_cfg() -> dict:
    voice = _qq_config().get("voice") or {}
    clone = voice.get("clone") or {}
    return clone if isinstance(clone, dict) else {}


def service_url() -> str:
    return (CONFIG.voice_service or "http://127.0.0.1:9880").rstrip("/")


def port_open(url: str, timeout: float = 0.4) -> bool:
    """某个 HTTP 地址的端口在不在监听。比发一个合成请求快得多，可以随手调。

    抽出来是因为现在有两个服务要探：9880（GPT-SoVITS）和 9885（RVC）。
    """
    try:
        parts = urllib.parse.urlparse(url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def online(timeout: float = 0.4) -> bool:
    """GPT-SoVITS 服务端口在不在监听。"""
    return port_open(service_url(), timeout=timeout)


# ---------------------------------------------------------------- 声线

_INFER_DEFAULTS = {
    "top_k": 15, "top_p": 1.0, "temperature": 1.0, "repetition_penalty": 1.35,
    "speed_factor": 1.0, "fragment_interval": 0.3, "seed": -1,
    "parallel_infer": True, "text_split_method": "cut5",
    "batch_size": 1, "batch_threshold": 0.75, "split_bucket": True,
    "sample_steps": 32, "super_sampling": False,
    "overlap_length": 2, "min_chunk_length": 16,
}

# RVC 换音色（`engine: "rvc"` 的声线）。
#
# 为什么不能直接当 clone 用：机器人那边这类声线是「GPT-SoVITS 出源 →
# RVC 把音色换成目标角色」。只走 clone 得到的是微调权重的原始音色，
# 少了 RVC 那一步的明亮度和音高（缇宝实测 349Hz → 374Hz），听起来"不像"。
#
# 默认值照 QQbot 那边调好的来，尤其是 f0_up_key：GPT 源本身就是角色音色，
# 只补 1 个半音；+5 是给 edge 晓晓 262Hz 校准的，套在 GPT 源上会变尖。
_RVC_DEFAULTS = {
    "enabled": True,
    "url": "http://127.0.0.1:9885",
    "f0_up_key_gpt": 1,
    "index_rate": 0.75,
    "protect": 0.5,
    "rms_mix_rate": 0.45,
    "resample_sr": 0,
    "model_tag": "",
    "timeout": 90.0,
}
_RVC_INT_KEYS = {"f0_up_key_gpt", "resample_sr"}
_RVC_FLOAT_KEYS = {"index_rate", "protect", "rms_mix_rate", "timeout"}

_INT_KEYS = {"top_k", "seed", "sample_steps", "batch_size", "overlap_length",
             "min_chunk_length"}
_FLOAT_KEYS = {"top_p", "temperature", "repetition_penalty", "speed_factor",
               "fragment_interval", "batch_threshold"}
_BOOL_KEYS = {"parallel_infer", "split_bucket", "super_sampling"}
_STR_KEYS = {"text_split_method"}


def _coerce_infer(raw: dict) -> dict:
    """把配置里的推理参数收敛成接口能接受的类型；白名单外的一律丢掉。

    丢而不是报错：配置是给人手改的，多写一个键不该让整条链路不可用。
    """
    out: dict = {}
    for k, v in (raw or {}).items():
        k = str(k)
        try:
            if k in _INT_KEYS:
                out[k] = int(v)
            elif k in _FLOAT_KEYS:
                out[k] = float(v)
            elif k in _BOOL_KEYS:
                out[k] = (v.strip().lower() in ("1", "true", "yes", "on")
                          if isinstance(v, str) else bool(v))
            elif k in _STR_KEYS:
                s = str(v).strip()
                if s:
                    out[k] = s
        except (TypeError, ValueError):
            continue
    return out


def _rvc_params(clone: dict, entry: dict) -> dict:
    """RVC 参数：内置默认 < `clone.rvc` < 声线自己的 `rvc`。

    和 infer 一样的三层合并，理由也一样：机器人那边可能按模型调过
    `index_rate/protect`，LAser 不该用一套新的默认值把它盖掉。
    """
    out = dict(_RVC_DEFAULTS)
    for src in (clone.get("rvc") or {}, entry.get("rvc") or {}):
        if not isinstance(src, dict):
            continue
        for k, v in src.items():
            if k not in _RVC_DEFAULTS:
                continue
            try:
                if k in _RVC_INT_KEYS:
                    out[k] = int(v)
                elif k in _RVC_FLOAT_KEYS:
                    out[k] = float(v)
                elif k == "enabled":
                    out[k] = (v.strip().lower() in ("1", "true", "yes", "on")
                              if isinstance(v, str) else bool(v))
                elif k in ("url", "model_tag"):
                    s = str(v).strip()
                    if s:
                        out[k] = s
            except (TypeError, ValueError):
                continue
    # 源侧补静音：RVC 推理会裁掉输入两端，不垫的话起音和最后一个字的余音
    # 会一起被削掉（机器人实测源尾 0.5~1.0s → 转换后 0.035~0.15s）。
    out["source_pad_pre_ms"] = max(0, int(clone.get("source_pad_pre_ms") or 150))
    out["source_pad_post_ms"] = max(0, int(clone.get("source_pad_post_ms") or 450))
    return out


def _sidecar_text(ref: str) -> str:
    """参考音频旁边同名 .txt 就是它说的那句话（`.lab` 也认）。

    机器人那边靠这个做到"换录音不用改配置"，这里沿用同一条约定。
    """
    try:
        if not str(ref or "").strip():
            return ""
        p = Path(ref)
        for suffix in (".txt", ".lab"):
            f = p.with_suffix(suffix)
            if f.is_file():
                text = f.read_text(encoding="utf-8-sig").strip().replace("*", "")
                if text:
                    return re.sub(r"\s+", " ", text)
    except OSError:
        pass
    return ""


def _style_entry(name: str, raw, clone: dict) -> dict | None:
    entry = raw if isinstance(raw, dict) else {"ref": str(raw or "")}
    ref = str(entry.get("ref") or "").strip()
    engine = str(entry.get("engine")
                 or clone.get("default_engine") or "clone").strip().lower()
    if engine == "edge":
        return _edge_style_entry(name, entry)
    problem = ""
    if not ref:
        problem = "没配参考音频（普通克隆声线必须有 3~10 秒干声）"
    elif not Path(ref).is_file():
        problem = f"参考音频不在了：{ref}"
    infer = dict(_INFER_DEFAULTS)
    infer.update(_coerce_infer(clone.get("infer") or {}))
    infer.update(_coerce_infer(entry.get("infer") or {}))
    # `engine: rvc` 的声线：GPT 源出韵律 → 9885 换音色。参数只有这类声线才有。
    rvc = _rvc_params(clone, entry) if engine == "rvc" else {}
    return {
        "name": str(name),
        "engine": engine,
        "usable": not problem,
        "problem": problem,
        "ref": ref,
        "ref_name": Path(ref).name if ref else "",
        "prompt_lang": str(entry.get("prompt_lang") or "zh").strip() or "zh",
        "prompt_text": (str(entry.get("prompt_text") or "").strip()
                        or _sidecar_text(ref)),
        "infer": infer,
        "rvc": rvc,
        "sovits": str(entry.get("sovits") or "").strip(),
        "gpt": str(entry.get("gpt") or "").strip(),
        "source": "config",
    }


def _edge_style_entry(name: str, raw: dict) -> dict:
    """机器人配置里 `engine: edge` 的声线：参数照它自己的 `edge` 块，能念就给可用。

    以前这类声线一律标"本程序没有那条链路"，现在有了 —— 让它们真正能用，
    比在界面上写一句技术说明有用。
    """
    from . import edge as _edge

    cfg = raw.get("edge") if isinstance(raw.get("edge"), dict) else {}
    ov = _edge.overrides()
    try:
        params = _edge.normalize(
            rate=ov["rate"] or str(cfg.get("rate") or ""),
            pitch=ov["pitch"] or str(cfg.get("pitch") or ""),
            volume=ov["volume"] or str(cfg.get("volume") or ""),
            voice=str(cfg.get("voice") or ""),
        )
    except _edge.EdgeError as exc:
        return {"name": str(name), "engine": "edge", "usable": False,
                "problem": exc.message, "ref": "", "ref_name": "", "prompt_text": "",
                "prompt_lang": "", "infer": {}, "rvc": {}, "sovits": "", "gpt": "",
                "source": "config", "voice": str(cfg.get("voice") or "")}
    ok = _edge.available()
    return {
        "name": str(name), "engine": "edge", "usable": ok,
        "problem": "" if ok else "没装 edge-tts（pip install edge-tts）",
        "ref": "", "ref_name": "", "prompt_text": "", "prompt_lang": "",
        "infer": {}, "rvc": {}, "sovits": "", "gpt": "", "source": "config",
        "voice": params["voice"], "rate": params["rate"],
        "pitch": params["pitch"], "volume": params["volume"],
    }


def styles() -> list[dict]:
    """可用声线清单：机器人配过的（含不可用的，带原因）+ refs/ 里每条录音。

    缓存 2 秒：一次朗读请求里会被问好几遍（状态、选声线、合成），
    每次都去 stat 一堆文件没必要；2 秒足够让"刚换了录音"立刻生效。
    """
    now = time.monotonic()
    with _LOCK:
        hit = _STYLES_CACHE.get("at", 0.0)
        if _STYLES_CACHE.get("items") is not None and now - hit < 2.0:
            return [dict(x) for x in _STYLES_CACHE["items"]]

    clone = _clone_cfg()
    out: list[dict] = []
    seen: set[str] = set()
    for name, raw in (clone.get("styles") or {}).items():
        # 只留**正常声线**：带下划线的是情绪变体（缇宝_温柔 / 缇宝_撒娇），
        # 界面上一次列七八条反而不知道该选哪个；要试情绪，用 edge 那边的参数。
        if _is_variant(name):
            continue
        item = _style_entry(name, raw, clone)
        if item:
            out.append(item)
            seen.add(item["name"])

    # refs/ 里没被 config 覆盖的录音：情绪参考音频就是这么用的，
    # 权重继承 default_style（同一批素材训练出来的模型，换了参考音频仍是同一个人）。
    default_name = str(clone.get("default_style") or "")
    base_s2 = str(clone.get("base_sovits") or "").strip()
    base_s1 = str(clone.get("base_gpt") or "").strip()
    for item in out:
        if item["name"] == default_name:
            base_s2 = item["sovits"] or base_s2
            base_s1 = item["gpt"] or base_s1
            break

    refs_dir = Path(CONFIG.voice_home) / "tts" / "refs"
    if refs_dir.is_dir():
        try:
            wavs = sorted(refs_dir.glob("*.wav"))
        except OSError:
            wavs = []
        for wav in wavs:
            name = wav.stem
            if name in seen or _is_variant(name):
                continue
            infer = dict(_INFER_DEFAULTS)
            infer.update(_coerce_infer(clone.get("infer") or {}))
            out.append({
                "name": name, "engine": "clone", "usable": True, "problem": "",
                "ref": str(wav), "ref_name": wav.name,
                "prompt_lang": "zh",
                "prompt_text": _sidecar_text(str(wav)),
                "infer": infer,
                "rvc": {},
                "sovits": base_s2, "gpt": base_s1, "source": "refs",
            })
            seen.add(name)

    # 在线声线（edge-tts）：另一条链路，跟本机服务在不在没关系
    try:
        from . import edge as _edge

        out.extend(_edge.styles())
    except Exception:  # noqa: BLE001 —— edge 装坏了不该连累克隆声线
        _LOG.warning("edge 声线加载失败，本次只列本机声线", exc_info=True)

    with _LOCK:
        _STYLES_CACHE.update(at=now, items=[dict(x) for x in out])
    return out


def _is_variant(name: str) -> bool:
    """情绪变体（名字里带下划线，如 `缇宝_温柔`）—— 只在需要时用，默认不列。"""
    return "_" in str(name or "")


_STYLES_CACHE: dict = {"at": 0.0, "items": None}


def _edge_payload() -> dict:
    """给状态接口的 edge 摘要。装坏了也只是这一项为不可用，不影响别的字段。"""
    try:
        from . import edge as _edge

        return _edge.debug_payload()
    except Exception:  # noqa: BLE001 —— 状态接口不能因为一个子模块挂掉整页
        return {"available": False, "presets": [], "override": {}, "debug": False,
                "last": {}}


def reset_cache() -> None:
    with _LOCK:
        _STYLES_CACHE.update(at=0.0, items=None)


def default_style(list_items: list[dict] | None = None) -> str:
    """默认用哪条：`VOICE_STYLE` > 机器人配置的 default_style > 第一条可用的。"""
    items = list_items if list_items is not None else styles()
    usable = [x for x in items if x["usable"]]
    want = (CONFIG.voice_style or "").strip()
    if want:
        for x in usable:
            if x["name"] == want:
                return want
    conf = str(_clone_cfg().get("default_style") or "").strip()
    if conf:
        for x in usable:
            if x["name"] == conf:
                return conf
    return usable[0]["name"] if usable else ""


def pick_style(name: str | None = None) -> dict:
    items = styles()
    usable = [x for x in items if x["usable"]]
    if not usable:
        raise VoiceError(
            "no_style",
            "没有可用的声线：没找到参考音频，或者语音服务那套配置不在本机",
            hint=f"看 VOICE_HOME（当前 {CONFIG.voice_home}）下的 qqbot/config.json 与 tts/refs",
            status=503,
        )
    want = (name or "").strip() or default_style(items)
    for x in usable:
        if x["name"] == want:
            return x
    # 点名要的声线不存在/不可用：说清楚是谁，别悄悄换成别人
    for x in items:
        if x["name"] == want:
            raise VoiceError("style_unusable", f"声线「{want}」不可用：{x['problem']}",
                             hint="换一个声线，或把参考音频放回原处", status=400)
    raise VoiceError("style_unknown", f"没有叫「{want}」的声线", status=400)


def status() -> dict:
    """给前端的一整页状态：开关、服务在不在、有哪些声线、缺什么。"""
    items = styles()
    usable = [x for x in items if x["usable"]]
    conf_ok = Path(CONFIG.voice_config).is_file()
    service = service_url()
    up = online() if CONFIG.voice_enabled else False
    hint = ""
    if not CONFIG.voice_enabled:
        hint = "朗读功能关着，打开「设置 → 语音」里的开关就能用。"
    elif not conf_ok:
        hint = (f"没找到声线配置：{CONFIG.voice_config}。"
                "把 VOICE_HOME 指到 QQ 机器人的安装目录（下面有 qqbot/config.json）")
    elif not usable:
        hint = "找到了声线配置，但没有可用的参考音频（refs/ 里要有 3~10 秒的 wav）"
    elif not up:
        hint = ("语音服务没在跑。点下面的「启动 GPT+RVC」（两个一起拉），"
                "或者手动双击 tts\\启动语音服务.bat 和 启动RVC服务.bat；"
                "起好之后这里会自动变成在线")
    default_name = default_style(items)
    # RVC 地址始终给一个（停用按钮要知道去关哪个端口），但"没起来"的红色
    # 提示只在默认声线真的是 rvc 时才有意义 —— 其它声线用不到它。
    rvc_url = str(_RVC_DEFAULTS["url"])
    is_rvc_default = False
    for x in usable:
        if x["name"] == default_name and str(x.get("engine") or "").lower() == "rvc":
            rvc_url = str((x.get("rvc") or {}).get("url") or rvc_url)
            is_rvc_default = True
            break
    # RVC 是独立进程，不依赖 GPT-SoVITS：出声音的那个没起来时，它可能照样在监听。
    # 以前这里写成 `if voice_enabled and up`，GPT 一挂就把 RVC 也报成"没在跑"，
    # 界面于是催用户再去开一次 RVC —— 白折腾一场。
    rvc_up = port_open(rvc_url) if CONFIG.voice_enabled else False
    if is_rvc_default and up and not rvc_up:
        # 刚点过启动时别急着说"没在跑"：模型要十来秒才 listen。
        # 但超过两分钟还没起来，就说明是**起不来了** —— 这时候再让人"等十来秒"
        # 是骗人；该让他去看那个控制台窗口里的报错（写死旧盘符、显存不够都在这）。
        launched = _LAUNCHED.get("rvc") or 0.0
        waited = time.time() - launched if launched else 0.0
        if 0 < waited < _START_GRACE:
            hint = f"RVC 正在加载（{int(waited)} 秒前点过启动），模型要十来秒。"
        elif _START_GRACE <= waited <= 600:
            hint = ("RVC 点了启动但一直没监听：看那个控制台窗口里的报错。"
                    "最常见的是脚本写死了搬盘前的旧路径，或显存被别的程序占着。")
        else:
            hint = ("换音色服务（RVC）没在跑：声音会退回近似音色。"
                    "双击 tts\\启动RVC服务.bat，等十来秒再念一次。")
    elif is_rvc_default and not up and rvc_up:
        hint = ("GPT-SoVITS 没在跑（RVC 换音色已经在监听）。"
                "点下面的「启动 GPT+RVC」把出声的那个也拉起来。")
    # "跟随配置"那个档要显示配置里到底是多少，否则用户不知道自己在跟随什么
    style_speed = 0.0
    for x in usable:
        if x["name"] == default_name:
            style_speed = float((x.get("infer") or {}).get("speed_factor") or 1.0)
            break
    return {
        "enabled": CONFIG.voice_enabled,
        "service": service,
        "online": up,
        "wake": CONFIG.voice_wake,
        "launcher": bool(launcher()),
        "rvc_launcher": bool(rvc_launcher()),
        "config": str(CONFIG.voice_config),
        "config_ok": conf_ok,
        "home": str(CONFIG.voice_home),
        "style": default_name,
        "style_speed": style_speed,
        "auto": CONFIG.voice_auto,
        "max_chars": CONFIG.voice_max_chars,
        "speed": CONFIG.voice_speed,
        "volume": CONFIG.voice_volume,
        "retry": CONFIG.voice_retry,
        # 换音色服务（RVC）：只有当默认声线是 rvc 时才有值
        "rvc_url": rvc_url,
        "rvc_online": rvc_up,
        "hint": hint,
        # edge（在线）这条链路的现状：装没装、预置声线、调试区要的参数与最近一次
        "edge": _edge_payload(),
        "styles": [
            {"name": x["name"], "usable": x["usable"], "problem": x["problem"],
             "engine": x["engine"], "source": x["source"],
             "ref": x["ref_name"], "has_prompt": bool(x["prompt_text"])}
            for x in items
        ],
    }


# ---------------------------------------------------------------- 文本清洗

_TAG_RE = re.compile(r"<[a-zA-Z]+[:：][^<>]*>")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_MD_RE = re.compile(r"[*_`~#>]+")
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u2669\u266C-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f]")
_JA_RE = re.compile(r"[\u3040-\u30ff]")
_KO_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def clean(text: str) -> str:
    """给 TTS 前清洗：删掉"念不出来"的东西，保留标点（标点决定韵律）。

    为什么不直接把原文丢过去：回复里有 markdown（`**加粗**`、代码块、表格）、
    链接、emoji。TTS 遇到它们要么整段跳过（听起来缺字），要么按字符硬读
    （读成"星号星号"）。只删这些，数字/英文/标点全留。
    """
    s = str(text or "")
    s = _FENCE_RE.sub("，", s)          # 代码块整段不念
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


def detect_lang(text: str) -> str:
    """文本主语言 → text_lang（zh / en / ja / ko）。

    按信息量比而不是"有没有"：一个 hello 只占一个词的时长，不能拿 5 个字母
    去压 4 个汉字。中文里夹几个英文词仍判 zh，交给 cut5 混合切分。
    """
    s = str(text or "")
    if len(_JA_RE.findall(s)) >= 2:
        return "ja"
    if len(_KO_RE.findall(s)) >= 2:
        return "ko"
    han = len(_HAN_RE.findall(s))
    words = len(re.findall(r"[A-Za-z]+", s))
    if han >= words:
        return "zh"
    if words >= 2 or len(_LATIN_RE.findall(s)) >= 4:
        return "en"
    return "zh"


# ---------------------------------------------------------------- HTTP

def _get(url: str, timeout: float = READ_TIMEOUT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "LAser-voice/1.0"})
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read()


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    """把服务返回的 {"message": …} 抠出来。它写得挺准确，别丢。"""
    try:
        raw = exc.read().decode("utf-8", "replace")
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])
        return raw[:300] or f"HTTP {exc.code}"
    except Exception:  # noqa: BLE001
        return f"HTTP {exc.code}"


def _wake(wait_port: bool = True) -> bool:
    """请 watchdog 拉起服务：写文件 → 轮询端口。

    这是机器人那边的握手方式（`qqbot/data/tts.wakeup` 由 watchdog 守着，
    闲置超时会卸载显存、收到文件再拉起来）。

    **但要先确认"有没有人值守"**：没有 watchdog 在跑时，这个文件只会躺在磁盘上，
    照原样等满 `VOICE_WAKE_WAIT`（90 秒）就是让人对着转圈干等。watchdog 收到文件
    会立刻 unlink，所以 4 秒内文件还在 = 没人管，直接认输并让调用方提示"去双击 bat"。

    `wait_port=False` 给「启动服务」按钮用：确认有人在管就返回，不在这里等模型
    加载（那要几十秒）—— 前端会轮询状态。
    """
    marker = Path(CONFIG.voice_home) / "qqbot" / "data" / "tts.wakeup"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        return False

    deadline = time.monotonic() + max(5.0, CONFIG.voice_wake_wait)
    probe = time.monotonic() + 4.0
    consumed = False
    while time.monotonic() < deadline:
        if online():
            return True
        if not consumed:
            if not marker.exists():
                consumed = True        # 被 watchdog 收走了：它在跑，接着等模型加载
                if not wait_port:
                    return True        # 按钮场景：有人在管就够了
            elif time.monotonic() > probe:
                return False           # 文件还躺着 → 没人值守
        time.sleep(0.6)
    return False


def _wake_rvc(url: str, wait: float = 4.0) -> bool:
    """请 watchdog 拉起 RVC（`qqbot/data/rvc.wakeup`）。

    和 `_wake()` 的区别：RVC 冷启动 8~13 秒，没必要在这里等到端口起来 ——
    只等 4 秒确认"有没有人值守"（watchdog 收到文件会立刻 unlink），
    剩下的交给前端轮询状态。
    """
    marker = Path(CONFIG.voice_home) / "qqbot" / "data" / "rvc.wakeup"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        return False
    deadline = time.monotonic() + max(1.0, wait)
    while time.monotonic() < deadline:
        if port_open(url, timeout=0.3):
            return True
        if not marker.exists():
            return True                # 被 watchdog 收走了：它在管
        time.sleep(0.3)
    return False


def launcher() -> Path | None:
    """GPT-SoVITS 的启动脚本（用户自己那套，纯 ASCII 名的也认）。

    只认 `<VOICE_HOME>/tts/` 下的固定名字，**不接受任意路径** —— 这个按钮会真的
    执行文件，配置文件里写什么就执行什么的话，等于给 .env 开了一个执行入口。
    """
    folder = Path(CONFIG.voice_home) / "tts"
    for name in ("启动语音服务.bat", "start_tts.bat"):
        cand = folder / name
        if cand.is_file():
            return cand
    return None


def rvc_launcher() -> Path | None:
    """RVC 换音色服务的启动脚本。

    和 `launcher()` 一样只认固定名字：这个按钮会真的执行文件，配置里写什么
    就执行什么等于开了个执行入口。
    """
    folder = Path(CONFIG.voice_home) / "tts"
    for name in ("启动RVC服务.bat", "start_rvc.bat"):
        cand = folder / name
        if cand.is_file():
            return cand
    return None


def _default_rvc() -> tuple[str, bool]:
    """默认声线是 rvc 时返回 (url, 在线)，否则 ("", False)。

    "默认声线"才算数：用户选了 edge/普通 clone 的时候，RVC 开不开都不影响
    这一句念得好不好，不必逼他多开一个占显存的进程。
    """
    items = styles()
    name = default_style(items)
    for x in items:
        if x["name"] == name and str(x.get("engine") or "").lower() == "rvc":
            url = str((x.get("rvc") or {}).get("url") or _RVC_DEFAULTS["url"])
            up = port_open(url) if CONFIG.voice_enabled else False
            return url, up
    return "", False


# 「启动服务」的节流：从点火到监听端口实测 20 秒（冷启动加载模型）。
# 这期间 `online()` 还是 False，不拦的话每点一次就多起一个进程 ——
# 两个模型同时往显存里塞，轻则白等，重则 OOM 把两个都弄死。
# GPT 和 RVC 各记一份时间：共用一个计时器会出现"点了 GPT 之后 120 秒内
# 点不动 RVC"。
_START_GRACE = 120.0
_LAUNCH_LOCK = threading.Lock()
_LAUNCHED: dict[str, float] = {}


def reset_start_state() -> None:
    """清掉"刚点过启动"的记账（自测用；正常运行不需要调）。"""
    with _LAUNCH_LOCK:
        _LAUNCHED.clear()


def _port_of(url: str) -> int:
    try:
        parts = urllib.parse.urlparse(str(url or ""))
        return int(parts.port or (443 if parts.scheme == "https" else 80))
    except (TypeError, ValueError):
        return 0


def _local_port(url: str) -> int:
    """只接受本机回环地址的端口；远程/0.0.0.0 一律返回 0，绝不按它杀进程。"""
    try:
        parts = urllib.parse.urlparse(str(url or ""))
        host = (parts.hostname or "").lower()
        port = int(parts.port or (443 if parts.scheme == "https" else 80))
    except (TypeError, ValueError):
        return 0
    if host not in ("127.0.0.1", "localhost", "::1"):
        return 0
    return port if 0 < port < 65536 else 0


def _pid_command(pid: int) -> str:
    """取进程命令行；拿不到就返回空串（调用方按"不认识"处理，不杀）。"""
    try:
        out = subprocess.run(
            ["wmic", "process", "where", f"processid={int(pid)}",
             "get", "CommandLine", "/value"],
            capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = out.stdout.decode("utf-8", "ignore")
        if "\x00" in text:                 # wmic 在老系统上回 UTF-16
            text = out.stdout.decode("utf-16-le", "ignore")
        line = next((x.split("=", 1)[1] for x in text.splitlines()
                     if x.startswith("CommandLine=") and "=" in x), "")
        if line.strip():
            return line.strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\").CommandLine"],
            capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.decode("utf-8", "ignore").strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _pid_is_voice(pid: int, name: str) -> bool:
    """确认 PID 真的是这两个语音服务，防止配置写错时误杀别的程序。"""
    low = _pid_command(pid).lower().replace("\\", "/")
    if not low:
        return False
    if name == "RVC":
        return any(k in low for k in ("rvc", "infer-web", "retrieval-based"))
    return any(k in low for k in ("sovits", "gpt_sovits", "gpt-sovits", "api_v2"))


def _port_pid(port: int) -> int:
    """端口对应的 LISTENING 进程 PID；没有返回 0。

    用 netstat 而不是 psutil：少一个依赖，停用按钮也只需要这一件事。
    """
    if port <= 0:
        return 0
    try:
        out = subprocess.run(
            ["netstat", "-ano"], capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = out.stdout.decode("utf-8", "ignore")
    except (OSError, subprocess.SubprocessError):
        return 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[-2].upper() != "LISTENING":
            continue
        if parts[1].endswith(f":{port}"):
            try:
                return int(parts[-1])
            except ValueError:
                continue
    return 0


def _launch(bat: Path, slot: str) -> tuple[bool, str]:
    """点一次启动脚本，同一 slot 120 秒内只点一次。

    返回 (是否点火, 给用户的话)。节流理由和原来一样：加载模型要 20 秒，
    这期间端口还是关的，连点会同时塞两个模型进显存。
    """
    with _LAUNCH_LOCK:
        waited = time.time() - _LAUNCHED.get(slot, 0.0)
        if _LAUNCHED.get(slot) and waited < _START_GRACE:
            return False, (f"刚才已经点过一次了（{int(waited)} 秒前），模型还在加载 —— "
                           "再等十几秒；真要重来，把那个控制台窗口关掉再来点")
        try:
            # 用 start 起一个独立控制台窗口：脚本里带 pause，窗口留着用户才看得见日志、
            # 也才知道"关掉窗口 = 停服务"。挂在本进程上会在退出时被一起带走。
            subprocess.Popen(
                ["cmd", "/c", "start", "", str(bat)],
                cwd=str(bat.parent),
                env=clean_env(),
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
                close_fds=True,
            )
        except OSError as exc:
            raise VoiceError("launch", f"启动失败：{exc}", status=500) from exc
        _LAUNCHED[slot] = time.time()
    return True, ""


def start_service() -> dict:
    """设置页那个「启动服务」按钮：GPT-SoVITS 和 RVC 一起拉。

    每条链路都是"watchdog 优先、bat 兜底"：
      1. 已经在跑 → 不动；
      2. 机器人的 watchdog 在值守 → 写唤醒文件（不弹新窗口，也不占屏）；
      3. 都没有 → 打开它自己的 bat（控制台窗口留着，关掉就停）。

    **不等模型加载完**：那要十几秒到一分钟，请求挂在那儿只会让人以为界面卡了。
    前端收到"已请求启动"后自己轮询 `/api/voice/status`。
    """
    gpt_up = online()
    rvc_url = _default_rvc()[0] or _RVC_DEFAULTS["url"]
    rvc_up = port_open(rvc_url)
    rvc_bat = rvc_launcher()
    notes: list[str] = []
    fired = False

    if gpt_up:
        notes.append("GPT-SoVITS 已经在跑")
    elif CONFIG.voice_wake and _wake(wait_port=False):
        # 不把 gpt_up 置 True：这里只是"确认有人在管"，端口还没起。
        # 返回 online=False 让前端继续轮询，比谎报在线好。
        fired = True
        notes.append("已唤醒 GPT-SoVITS")
    else:
        bat = launcher()
        if not bat:
            raise VoiceError(
                "no_launcher", "没找到 GPT-SoVITS 启动脚本",
                hint=f"应当在 {Path(CONFIG.voice_home) / 'tts'} 下有个 启动语音服务.bat",
                status=404,
            )
        if _launch(bat, "gpt")[0]:
            fired = True
            notes.append("已打开 GPT-SoVITS 启动脚本")
        else:
            notes.append("GPT-SoVITS 刚才已经点过，还在加载")

    if rvc_up:
        notes.append("RVC 已经在跑")
    elif CONFIG.voice_wake and _wake_rvc(rvc_url):
        rvc_up = True
        fired = True
        notes.append("已请求 watchdog 拉起 RVC")
    elif rvc_bat:
        started, why = _launch(rvc_bat, "rvc")
        if started:
            fired = True
            notes.append("已打开 RVC 启动脚本")
        else:
            notes.append(why)
    else:
        notes.append("没找到 tts\\启动RVC服务.bat，换音色不会生效")

    return {"started": fired, "online": gpt_up, "rvc_online": rvc_up,
            "message": "；".join(notes)
                       + "。模型加载要十几秒到一分钟，就绪后这里会自动变成在线"}


def stop_service() -> dict:
    """停掉 GPT-SoVITS 和 RVC，并让 watchdog 别再拉起来。

    先写 `qqbot/data/stop.flag`：watchdog 的正常退出路径会把两个服务一起带走；
    没值守时按端口找 PID taskkill。两条都做，谁先到都算停。
    只动 9880/9885 的 LISTENING 进程，不碰别的。

    注意这会**同时停掉 QQ 机器人的语音**（它和 LAser 共用这两个服务），
    下次启动机器人/watchdog 会自动恢复 —— 返回文案里必须说清。
    """
    flag = Path(CONFIG.voice_home) / "qqbot" / "data" / "stop.flag"
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass

    rvc_url = _default_rvc()[0] or _RVC_DEFAULTS["url"]
    stopped: list[str] = []
    failed: list[str] = []
    import os

    current = os.getpid()
    for url, name in ((service_url(), "GPT-SoVITS"), (rvc_url, "RVC")):
        port = _local_port(url)
        if not port:
            failed.append(f"{name}(不是本机回环地址，未杀进程)")
            continue
        pid = _port_pid(port)
        # 绝不杀自己：要是 voice_service 被误填成 LAser 自己的端口，
        # taskkill 会把整个程序带走（自测里踩到过，表现为"无输出 exit 1"）。
        if not pid or pid == current:
            continue
        # 端口上可能是任何程序（用户改错端口、别的服务恰好占用），
        # 必须从命令行确认是语音服务才动手。
        if not _pid_is_voice(pid, name):
            failed.append(f"{name}({port})")
            continue
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stopped.append(f"{name}({port})")
        except (OSError, subprocess.SubprocessError):
            failed.append(f"{name}({port})")
    _LAUNCHED.clear()
    _WEIGHTS.update(sovits="", gpt="")
    time.sleep(0.4)
    msg = ("已停用：" + "、".join(stopped)) if stopped else "当前没有在跑的语音服务"
    if stopped:
        msg += "。QQ 机器人的语音也会一起停，下次启动机器人会自动恢复"
    if failed:
        msg += "；没停掉：" + "、".join(failed) + "（可能刚被 watchdog 拉起，再点一次）"
    return {"online": online(), "rvc_online": port_open(rvc_url),
            "stopped": stopped, "failed": failed, "message": msg}


# ---------------------------------------------------------------- 换权重

_LOG = logging.getLogger(__name__)

_WEIGHTS = {"sovits": "", "gpt": ""}
_WEIGHTS_LOCK = threading.Lock()


def _loaded_weights() -> tuple[str, str] | None:
    """问服务"你实际加载的是哪套"。老版 api_v2 没这两个字段 → None。"""
    try:
        info = json.loads(_get(service_url() + "/cache_info", timeout=5).decode(
            "utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    if "t2s_weights_path" not in info or "vits_weights_path" not in info:
        return None
    return (str(info.get("t2s_weights_path") or ""),
            str(info.get("vits_weights_path") or ""))


def _same_path(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return (str(Path(a)).replace("\\", "/").lower()
            == str(Path(b)).replace("\\", "/").lower())


def _switch_weights(entry: dict) -> None:
    """切到这条声线的微调权重（配了才切）。

    判断要不要切**以服务自报为准**：服务被重启过就会回到 yaml 里的底模，
    而本地还记着"已经切过"—— 只看本地记账会拿底模合成，音色发闷（QQ 侧踩过）。
    """
    want_s2 = entry.get("sovits") or ""
    want_s1 = entry.get("gpt") or ""
    if not want_s2 and not want_s1:
        return
    with _WEIGHTS_LOCK:
        cur = _loaded_weights()
        if cur is not None:
            need_s2 = bool(want_s2 and not _same_path(cur[1], want_s2))
            need_s1 = bool(want_s1 and not _same_path(cur[0], want_s1))
        else:
            need_s2 = bool(want_s2 and want_s2 != _WEIGHTS["sovits"])
            need_s1 = bool(want_s1 and want_s1 != _WEIGHTS["gpt"])
        if not need_s2 and not need_s1:
            return
        try:
            if need_s2:
                q = urllib.parse.urlencode({"weights_path": want_s2})
                _get(f"{service_url()}/set_sovits_weights?{q}", timeout=120)
                _WEIGHTS["sovits"] = want_s2
            if need_s1:
                q = urllib.parse.urlencode({"weights_path": want_s1})
                _get(f"{service_url()}/set_gpt_weights?{q}", timeout=120)
                _WEIGHTS["gpt"] = want_s1
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise VoiceError(
                "weights", f"切换声线权重失败：{e}",
                hint="确认 tts_infer.yaml 和权重文件都还在原处", status=502,
                transient=True) from e


# ---------------------------------------------------------------- 缓存

def _cache_key(text: str, entry: dict, infer: dict,
               extra: dict | None = None) -> str:
    """缓存键：同样的话 + 同样的声线 + 同样的参数才复用。

    `extra` 给 RVC 那种"还有一组额外参数"的链路用 —— 改了 f0_up_key/index_rate
    必须换一个文件，否则调参等于没调（机器人那边踩过同样的坑）。
    """
    ref = entry.get("ref") or ""
    ref_tag = ""
    if ref:
        try:
            st = Path(ref).stat()
            ref_tag = f"{Path(ref).name}:{st.st_size}:{int(st.st_mtime)}"
        except OSError:
            ref_tag = Path(ref).name
    payload = "|".join((
        entry.get("name") or "", text, json.dumps(infer, sort_keys=True),
        ref_tag, Path(entry.get("sovits") or "").name, Path(entry.get("gpt") or "").name,
        entry.get("prompt_text") or "",
        json.dumps(extra or {}, sort_keys=True),
    ))
    safe = re.sub(r"[^\w\u4e00-\u9fa5]", "", entry.get("name") or "style") or "style"
    # 扩展名跟引擎走：缓存文件本身就是"可直接播的音频"，返回时靠后缀定 mime
    ext = "mp3" if entry.get("engine") == "edge" else "wav"
    return f"{safe}_{hashlib.md5(payload.encode('utf-8')).hexdigest()[:16]}.{ext}"


def _mime_of(key: str) -> str:
    return "audio/mpeg" if str(key).endswith(".mp3") else "audio/wav"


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
        files = sorted([*root.glob("*.wav"), *root.glob("*.mp3")],
                       key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for p in files[:-limit] if len(files) > limit else []:
        try:
            p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 合成

def _effective_infer(entry: dict) -> dict:
    """这条声线这次实际用的推理参数：声线自带的那份 + 设置里的语速覆盖。

    `VOICE_SPEED=0` 表示"跟随语音服务配置"——那套参数是按参考音频调过的，
    我们不该一上来就用 1.0 把节奏和音色一起改掉。
    """
    infer = dict(entry.get("infer") or {})
    speed = float(CONFIG.voice_speed or 0)
    if speed > 0:
        infer["speed_factor"] = max(0.3, min(speed, 2.0))
    return infer


def _pad_wav_bytes(data: bytes, pre_ms: int, post_ms: int) -> bytes:
    """在 wav 前后垫静音。

    RVC 推理会在输入两端补 padding 算完再裁掉，裁剪会连**真实语音的起音和
    最后一个字的余音**一起削掉（机器人实测：源尾 0.5~1.0s → 转换后
    0.035~0.15s）。先垫一层，被裁的就是这层静音。

    只用标准库 `wave`：GPT-SoVITS 输出是 32k/16bit/mono 的规范 wav，
    为这点事引一个音频库不值当。解析不了就原样返回 —— 宁可少垫，
    不要因为一段奇怪的 wav 让整句念不出来。
    """
    import io
    import wave

    if not data or (pre_ms <= 0 and post_ms <= 0):
        return data
    try:
        with wave.open(io.BytesIO(data), "rb") as r:
            params = r.getparams()
            frames = r.readframes(r.getnframes())
    except (wave.Error, EOFError, OSError):
        return data
    rate = int(params.framerate or 32000)
    width = int(params.sampwidth or 2)
    channels = int(params.nchannels or 1)

    def silence(ms: int) -> bytes:
        return b"\x00" * max(0, int(rate * max(0, ms) / 1000)) * width * channels

    buf = io.BytesIO()
    try:
        with wave.open(buf, "wb") as w:
            w.setparams(params)
            w.writeframes(silence(pre_ms) + frames + silence(post_ms))
    except (wave.Error, OSError):
        return data
    return buf.getvalue()


def _convert_rvc(src_wav: bytes, rvc: dict) -> bytes | None:
    """把一段源音频交给 9885 换音色。失败返回 None，由调用方决定怎么退。"""
    import os
    import tempfile

    folder = Path(CONFIG.voice_cache_dir)
    tmp = ""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="rvc_src_", suffix=".wav", dir=str(folder))
        with os.fdopen(fd, "wb") as f:
            f.write(src_wav)
    except OSError:
        return None
    try:
        q = {
            "input": tmp,
            "f0_up_key": int(rvc.get("f0_up_key_gpt", 1)),
            "index_rate": float(rvc.get("index_rate", 0.75)),
            "protect": float(rvc.get("protect", 0.5)),
            "rms_mix_rate": float(rvc.get("rms_mix_rate", 0.45)),
            "resample_sr": int(rvc.get("resample_sr", 0)),
        }
        base = str(rvc.get("url") or _RVC_DEFAULTS["url"]).rstrip("/")
        data = _get(f"{base}/convert?{urllib.parse.urlencode(q)}",
                    timeout=float(rvc.get("timeout", 90)))
        return data if len(data) >= 1024 else None
    except (urllib.error.URLError, OSError, ValueError):
        return None
    finally:
        try:
            if tmp:
                os.unlink(tmp)
        except OSError:
            pass


def _prepare(text: str) -> tuple[str, bool]:
    """清洗 + 截断。返回 `(能念的字, 是否被截过)`。"""
    spoken = clean(text)
    if len(spoken) < 1:
        raise VoiceError("empty", "这句话里没有能念出来的字", status=400)
    limit = max(20, CONFIG.voice_max_chars)
    truncated = len(spoken) > limit
    if truncated:
        spoken = spoken[:limit].rstrip("，。、,")
    return spoken, truncated


def _render(spoken: str, entry: dict, truncated: bool) -> tuple[bytes, dict]:
    """给定声线，把它念出来（先查缓存，失败按设置重试）。"""
    engine = str(entry.get("engine") or "clone").lower()
    if engine == "edge":
        return _render_edge(spoken, entry, truncated)
    if engine == "rvc":
        return _render_rvc(spoken, entry, truncated)
    infer = _effective_infer(entry)
    key = _cache_key(spoken, entry, infer)

    cached = _cache_get(key)
    if cached:
        return cached, {"style": entry["name"], "cached": True,
                        "chars": len(spoken), "truncated": truncated,
                        "lang": detect_lang(spoken), "mime": _mime_of(key),
                        "engine": entry.get("engine") or "clone"}

    # 只重试"临时故障"（服务 5xx / 连接断 / 返回空音频）：
    # 调大重试次数前先想清楚 —— 每次重试都要占一次显存，白试三次比不试更烦。
    attempts = 1 + max(0, min(int(CONFIG.voice_retry or 0), 3))
    last: VoiceError | None = None
    for i in range(attempts):
        try:
            return _synth_once(spoken, entry, infer, key, truncated)
        except VoiceError as exc:
            last = exc
            if not exc.transient or i >= attempts - 1:
                raise
            time.sleep(0.8 * (i + 1))
    raise last or VoiceError("synth", "合成失败", status=502)


def _render_clone(spoken: str, entry: dict, truncated: bool) -> tuple[bytes, dict]:
    """强制走 clone（不看 engine）。RVC 要的"源"就是它。"""
    src = {**entry, "engine": "clone", "rvc": {}}
    return _render(spoken, src, truncated)


def _render_rvc(spoken: str, entry: dict, truncated: bool) -> tuple[bytes, dict]:
    """`engine: rvc`：先用同一套权重合成源，再让 9885 换成目标音色。

    为什么要这一步：机器人那边这类声线是「GPT-SoVITS 出源 → RVC 换音色」，
    只走 clone 得到的是微调权重的原始音色，缺了 RVC 的明亮度和音高
    （缇宝实测 349Hz → 374Hz），听起来"不像"。

    失败策略：RVC 不在/转换失败时回退 clone（同一角色的近似音色），
    info 里标 `fallback: "clone"` 让界面能说清楚。不报错是因为朗读是附带
    功能，少一层换色比"点了没声"好；不回退 edge 是因为那是另一个人。
    """
    rvc = dict(entry.get("rvc") or {})
    if not rvc.get("enabled", True):
        return _render_clone(spoken, entry, truncated)

    infer = _effective_infer(entry)
    key = _cache_key(spoken, entry, infer, extra={
        k: rvc.get(k) for k in ("url", "f0_up_key_gpt", "index_rate", "protect",
                                "rms_mix_rate", "resample_sr", "model_tag")
    })
    cached = _cache_get(key)
    if cached:
        return cached, {"style": entry["name"], "cached": True,
                        "chars": len(spoken), "truncated": truncated,
                        "lang": detect_lang(spoken), "mime": _mime_of(key),
                        "engine": "rvc"}

    src_data, src_info = _render_clone(spoken, entry, truncated)
    url = str(rvc.get("url") or _RVC_DEFAULTS["url"])
    if not port_open(url):
        return src_data, {**src_info, "engine": "rvc", "fallback": "clone",
                          "hint": f"RVC 服务没在跑（{url}），这句用了近似音色"}
    padded = _pad_wav_bytes(src_data, int(rvc.get("source_pad_pre_ms") or 0),
                            int(rvc.get("source_pad_post_ms") or 0))
    out = _convert_rvc(padded, rvc)
    if out is None:
        return src_data, {**src_info, "engine": "rvc", "fallback": "clone",
                          "hint": "RVC 换音色失败，这句用了近似音色"}
    _cache_put(key, out)
    return out, {"style": entry["name"], "cached": False,
                 "chars": len(spoken), "truncated": truncated,
                 "lang": detect_lang(spoken), "mime": _mime_of(key),
                 "engine": "rvc"}


def synthesize(text: str, style: str | None = None) -> tuple[bytes, dict]:
    """把一段字合成 wav。返回 `(字节, 说明)`，说明里有声线名与是否命中缓存。"""
    if not CONFIG.voice_enabled:
        raise VoiceError("off", "朗读功能关着",
                         hint="设置 → 语音，把开关打开", status=403)
    spoken, truncated = _prepare(text)
    return _render(spoken, pick_style(style), truncated)


def synth_with_ref(text: str, *, ref: str, prompt_text: str = "",
                   prompt_lang: str = "", name: str = "自定义",
                   infer: dict | None = None) -> tuple[bytes, dict]:
    """用一段**表外**的参考音频合成。

    为什么单独开这个口子：启动旁白要用"原版那把嗓子"（从原片里截出来的
    3.45 秒），但那条嗓子不该混进 QQ 机器人的声线表 —— 那是人家自己的资产目录，
    多一条会跟着出现在它的设置里。所以这里临时拼一条 entry，走同一条
    清洗 / 缓存 / 切权重 / 重试链路，只是不落进 `styles()`。
    """
    if not CONFIG.voice_enabled:
        raise VoiceError("off", "朗读功能关着",
                         hint="设置 → 语音，把开关打开", status=403)
    ref_path = Path(ref).expanduser()
    if not ref_path.is_file():
        raise VoiceError("no_ref", f"参考音频不在：{ref}", status=400)
    # **必须给服务绝对值**：`ref_audio_path` 是"服务那侧的文件路径"，
    # 相对路径会按服务自己的工作目录去解析，然后一句 "tts failed" 打发你。
    ref_path = ref_path.resolve()

    spoken, truncated = _prepare(text)
    prompt = (prompt_text or "").strip() or _sidecar_text(str(ref_path))
    # 参考音频说什么语言决定 prompt_lang：英文参考配中文台词是 GPT-SoVITS 支持的
    # 跨语种零样本，但 prompt_lang 写错会让音色明显走样。
    lang = (prompt_lang or "").strip().lower()
    if lang not in ("zh", "en", "ja", "ko", "yue"):
        lang = "zh" if re.search(r"[\u4e00-\u9fff]", prompt) else "en"

    entry = {
        "name": name, "engine": "clone", "usable": True, "problem": "",
        "ref": str(ref_path), "ref_name": ref_path.name,
        "prompt_lang": lang, "prompt_text": prompt,
        "infer": {**_INFER_DEFAULTS, **_coerce_infer(infer or {})},
        "sovits": "", "gpt": "", "source": "custom",
    }
    # 缓存键里必须带上"服务此刻加载的是哪套权重"。
    # 自定义参考音频的 entry 不写 sovits/gpt，键里就没有权重名 —— 换过权重
    # （比如从缇宝微调切到底模）再合成同一句话，会命中上一版权重留下的音频，
    # 听起来像"换了嗓子却没生效"。问一次 /cache_info 把真实权重记进键里。
    if online():
        loaded = _loaded_weights()
        if loaded:
            entry["gpt"], entry["sovits"] = loaded
    return _render(spoken, entry, truncated)


def _render_edge(spoken: str, entry: dict, truncated: bool) -> tuple[bytes, dict]:
    """edge 在线合成：不占显存、要联网，失败原因跟克隆那条链路完全不同。"""
    from . import edge as _edge

    key = _cache_key(spoken, entry, {})
    cached = _cache_get(key)
    if cached:
        return cached, {"style": entry["name"], "cached": True,
                        "chars": len(spoken), "truncated": truncated,
                        "lang": detect_lang(spoken), "mime": _mime_of(key),
                        "engine": "edge"}

    attempts = 1 + max(0, min(int(CONFIG.voice_retry or 0), 3))
    last: VoiceError | None = None
    for i in range(attempts):
        try:
            data = _edge.synth(spoken, entry)
        except _edge.EdgeError as exc:
            last = VoiceError(exc.code, exc.message, hint=exc.hint,
                              status=exc.status, transient=exc.transient)
            if not exc.transient or i >= attempts - 1:
                raise last from exc
            time.sleep(0.8 * (i + 1))
            continue
        if len(data) < 1024:
            last = VoiceError("edge_empty", "edge 返回的音频是空的", status=502,
                              transient=True)
            if i >= attempts - 1:
                raise last
            continue
        _cache_put(key, data)
        return data, {"style": entry["name"], "cached": False,
                      "chars": len(spoken), "truncated": truncated,
                      "lang": detect_lang(spoken), "mime": _mime_of(key),
                      "engine": "edge"}
    raise last or VoiceError("edge_failed", "edge 合成失败", status=502)


def _synth_once(spoken: str, entry: dict, infer: dict, key: str,
                truncated: bool) -> tuple[bytes, dict]:
    """真正发一次请求。失败抛 VoiceError，由外层决定要不要重试。"""
    if not online():
        if CONFIG.voice_wake and _wake():
            pass
        else:
            raise VoiceError(
                "offline",
                f"语音服务没在跑（{service_url()}）",
                hint=("点设置里的「启动语音服务」；或者手动双击 "
                      "tts\\启动语音服务.bat。第一次要加载模型，十几秒后自动恢复"),
                status=503,
            )

    _switch_weights(entry)

    lang = detect_lang(spoken)
    params = {
        "text": spoken,
        "text_lang": lang,
        "ref_audio_path": entry["ref"],
        "prompt_text": entry["prompt_text"],
        "prompt_lang": entry["prompt_lang"],
        "media_type": "wav",
        "streaming_mode": "false",
    }
    params.update(infer)
    # 布尔要写成 true/false，Python 的 True 会被 FastAPI 当成未知值
    params = {k: ("true" if v is True else "false" if v is False else v)
              for k, v in params.items()}
    url = f"{service_url()}/tts?{urllib.parse.urlencode(params)}"

    try:
        data = _get(url)
    except urllib.error.HTTPError as e:
        msg = _http_error_message(e)
        # 4xx 是"这次请求本身不对"（参考音频不合格、参数越界），重试没意义；
        # 5xx / 429 是"服务这会儿不行了"，值得等一下再试。
        raise VoiceError(
            "synth", f"语音服务拒绝了这次合成：{msg}",
            hint=("参考音频要 3~10 秒的干声；详细原因看 tts\\logs\\api_*.log"),
            status=502, transient=(e.code >= 500 or e.code == 429),
        ) from e
    except (urllib.error.URLError, OSError) as e:
        raise VoiceError(
            "offline", f"连不上语音服务（{service_url()}）：{e}",
            hint="服务可能刚崩；看 tts\\logs\\api_*.log", status=503,
            transient=True) from e

    if len(data) < 1024:
        raise VoiceError("synth", "服务返回的音频是空的", status=502, transient=True)

    _cache_put(key, data)
    return data, {"style": entry["name"], "cached": False, "chars": len(spoken),
                  "truncated": truncated, "lang": lang,
                  "mime": _mime_of(key), "engine": entry.get("engine") or "clone"}
