"""`/api/settings` 相关路由。"""
from __future__ import annotations

import ipaddress
import socket
import urllib.parse
from dataclasses import replace

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import as_bool
from .remote import desktop_authorized

from .. import log, state
from ..remote_policy import LEASE
from ..config import (CONFIG, CUSTOM_PROMPT_MAX, DEFAULT_READ_DIR, DEFAULT_WRITE_DIR,
                      WorkspaceError, apply_custom_prompt, apply_network,
                      apply_orch_settings, apply_parallel_settings, apply_settings,
                      apply_splash_settings, apply_ui_settings, apply_workspace)
from ..llm import LLM, LLMError
from ..model_check import format_issues, probe_concurrency, validate_orchestrator
from ..models import ModelError
from ..models import activate as model_activate
from ..models import public as model_public
from ..remote_policy import audit
from ..subagent import sub_config

router = APIRouter()
from .skills import _count_files


# 远程会话不该看到的本机路径/网关/密钥提示。`/api/settings`、`remote-safe`
# 和 `/api/status` 用同一份清单，避免一个端点脱敏、另一个原样下发。
_PRIVATE_SETTING_KEYS = (
    "env_path", "base_url", "sub_base_url", "fix_base_url",
    "message", "skills_root", "runs_root", "workspace",
    "read_dir", "write_dir", "read_dirs", "write_dirs", "default_paths",
    "local_ai_home", "local_ai_ollama_url", "voice_home", "voice_service",
    "doc_engine",
)


def _redacted_public(data: dict | None) -> dict:
    out = dict(data or {})
    for key in _PRIVATE_SETTING_KEYS:
        out.pop(key, None)
    out["remote"] = True
    return out


def _redacted_models() -> dict:
    """模型库给远程的最小视图：名称/启用状态够用，网关地址不下发。"""
    pub = dict(model_public(CONFIG) or {})
    # 顶层 `path` 是 models.json 的绝对路径，远程视图不能带出去。
    pub.pop("path", None)
    for group in ("providers", "items"):
        for item in pub.get(group) or []:
            if isinstance(item, dict):
                for key in ("base_url", "api_key", "key", "env_path"):
                    item.pop(key, None)
    return pub


@router.get("/api/settings")
def get_settings(request: Request):
    """返回当前接入配置（Key 只给打码后的形式）。

    远程会话拿到的是脱敏视图：路径、完整网关 URL 等桌面信息不下发；
    远程仍能读到模型名/是否就绪等界面必需字段。
    """
    data = CONFIG.public()
    if not desktop_authorized(request):
        data = _redacted_public(data)
    return data


# ── 手机端 API 配置（用户明确要求手机可自填，并选择同步哪些字段）──
# 只允许 base_url / model / api_key 这三项；手机不能改工作区/插件等。
_MOBILE_API_FIELDS = {"base_url", "model", "api_key"}


def _url_host(value: str) -> str:
    try:
        return (urllib.parse.urlsplit(value).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _url_origin(value: str) -> tuple[str, str, int]:
    """规范化 origin：scheme + host + 显式端口。只比较 host 会漏掉换端口。"""
    try:
        p = urllib.parse.urlsplit(value)
    except ValueError:
        return ("", "", 0)
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").lower().rstrip(".")
    try:
        port = p.port
    except ValueError:
        port = None
    if not port:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def _internal_host(host: str) -> bool:
    """接口地址是否指向本机/内网。

    远程改 base_url 等于让电脑按攻击者指定的地址发请求（还可能带上刚
    填的 Key），必须挡住回环、私网、链路本地和常见的本地域名。已经在用
    的内网地址保持原样不拦：用户可能只是在手机上把路径/端口改回来。
    """
    if not host:
        return True
    if host in {"localhost", "localhost.localdomain", "ip6-localhost"}:
        return True
    if host.endswith(".localhost"):
        return True
    for suffix in (".local", ".internal", ".home.arpa", ".lan"):
        if host.endswith(suffix):
            return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # inet_aton 风格（2130706433 / 127.1 / 0x7f000001）不是合法
        # ipaddress 字符串，但系统解析器可能当回环处理，一并按内网拒绝。
        labels = host.split(".")
        if all(x.isdigit() for x in labels if x):
            return True
        if host.startswith("0x") or any(x.startswith("0x") for x in labels):
            return True
        return False
    return not addr.is_global


def _resolves_private(host: str) -> bool:
    """DNS 解析后再判一次：`evil.example -> 127.0.0.1` 不能靠字面 host 绕过。

    DNS rebinding 仍有时间窗，但远程改 base_url 这种一次性操作先把
    明显指向内网的解析结果挡住，比只看字符串强。
    """
    if not host:
        return True
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return True            # 解析不了就不让远程改，失败关闭
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return True
        if not addr.is_global:
            return True
    return False


def _clean_prompt(value) -> str:
    if not isinstance(value, str):
        raise HTTPException(400, "个性化提示词必须是文本")
    text = value.strip()
    if len(text) > CUSTOM_PROMPT_MAX:
        raise HTTPException(400, f"个性化提示词最多 {CUSTOM_PROMPT_MAX} 个字符")
    return text


@router.get("/api/mobile/api")
def mobile_api_get():
    pub = CONFIG.public()
    return {
        "base_url": pub.get("base_url", ""),
        "model": pub.get("model", ""),
        "api_key_masked": pub.get("api_key_masked", ""),
        "has_key": bool(pub.get("has_key")),
        "key_source": pub.get("key_source", "none"),
    }


@router.post("/api/mobile/api")
async def mobile_api_set(payload: dict, request: Request):
    """手机保存 API 配置；fields 里勾了哪几项就只改哪几项。

    这是唯一一处允许远程写 API 配置的入口（由用户明确要求）：
    仍然要求已登录的远程会话；不改其它设置，也不会把完整 Key 回传。
    安全约束：远程把 base_url 换到新地址时，如果这次没有一起提交新 Key，
    旧 Key 会被清掉 —— 否则下一轮会把原 Key 发到新地址。
    """
    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, list):
        raise HTTPException(400, "fields 必须是数组")
    fields = {str(x).strip() for x in raw_fields if str(x).strip()}
    unknown = fields - _MOBILE_API_FIELDS
    if unknown:
        raise HTTPException(400, "不支持的字段：" + "、".join(sorted(unknown)))
    if (not desktop_authorized(request)
            and ({"base_url", "api_key"} & fields)
            and not LEASE.active()):
        raise HTTPException(
            403, "远程修改接口地址/Key 需要先在电脑开启 30 分钟临时写入。")

    base = str(payload.get("base_url") or "").strip()
    model = str(payload.get("model") or "").strip()
    key = str(payload.get("api_key") or "").strip()
    remote = not desktop_authorized(request)
    base_changed = bool(
        "base_url" in fields
        and _url_origin(base) != _url_origin(CONFIG.base_url))

    if "base_url" in fields:
        if not base or not (base.startswith("http://") or base.startswith("https://")):
            raise HTTPException(400, "接口地址要以 http:// 或 https:// 开头")
        if remote and not base.startswith("https://"):
            raise HTTPException(400, "远程修改接口地址必须使用 HTTPS")
        if len(base) > 300:
            raise HTTPException(400, "接口地址太长")
        if remote and base_changed:
            new_host = _url_host(base)
            private = await run_in_threadpool(_resolves_private, new_host)
            if _internal_host(new_host) or private:
                raise HTTPException(
                    400, "远程不能把接口地址改到本机或内网；请到电脑「设置 → 模型」里修改。")
            if "api_key" not in fields:
                # 不换 Key 只换地址时，备用 Key/从 AI Key 仍会被带到新地址。
                raise HTTPException(400, "远程更换接口地址时必须同时提交新的 API Key。")
    if "model" in fields:
        if not model:
            raise HTTPException(400, "模型名不能为空")
        if len(model) > 120:
            raise HTTPException(400, "模型名太长")
    if "api_key" in fields and not key:
        raise HTTPException(400, "勾选了同步 Key，但 Key 输入框是空的")

    if remote and (("api_key" in fields) or base_changed):
        # Key 或接口主机变化等于把后续模型请求改道；租约只能证明“现在允许写”，
        # 仍要在电脑上确认一次，避免丢失手机静默改 .env。
        from .. import remote_confirm

        if remote_confirm.too_many_pending():
            raise HTTPException(429, "待确认的远程动作太多，请先在电脑上处理。")
        peer = request.client.host if request.client else ""
        ok = await remote_confirm.request_action_async(
            "api.config", "远程修改模型接口/Key",
            f"地址：{base or CONFIG.base_url}；{'包含新 Key' if 'api_key' in fields else '不改 Key'}",
            peer)
        audit("remote.api.config", bool(ok), peer=peer,
              path="/api/mobile/api",
              detail="base_url" if "base_url" in fields else "api_key")
        if not ok or not LEASE.active():
            raise HTTPException(403, "电脑端没有确认、确认期间租约已过期，或 60 秒内未响应；配置未修改。")

    if fields:
        # 远程改 base_url 且没有同时提交新 Key：旧 Key 不能再沿用到新地址。
        # 本机（桌面/自测）保持原来的“留空不改 Key”行为。
        clear_key = bool(remote and base_changed and "api_key" not in fields)
        await run_in_threadpool(
            apply_settings,
            api_key=key if "api_key" in fields else ("" if clear_key else CONFIG.own_key()),
            base_url=base if "base_url" in fields else CONFIG.base_url,
            model=model if "model" in fields else CONFIG.model,
            mock=False,
        )
        if remote and base_changed:
            # 从 AI 的 Key 也绑在旧地址上；换地址必须清掉，不能让并行/多机器人
            # 继续把 SUB_API_KEY 发到新网关。用户需要重新配置从 AI 凭据。
            from ..config import apply_parallel_settings
            await run_in_threadpool(
                apply_parallel_settings, None, None, "", "", "", None, None, None)
        if clear_key:
            return {**mobile_api_get(), "key_cleared": True}
    return mobile_api_get()


# ── 个性化提示词：电脑设置页 + 手机同步 ─────────────────────────────
# 手机只能通过这个口读写"提示词"这一项；其它设置仍然只允许本机改。
# 电脑端关掉同步后，手机推上来的内容不落盘，避免"我明明关了同步"还被覆盖。

@router.get("/api/settings/prompt")
def prompt_get():
    return {"prompt": CONFIG.custom_prompt, "sync": CONFIG.custom_prompt_sync}


@router.post("/api/settings/prompt")
def prompt_set(payload: dict):
    prompt = _clean_prompt(payload.get("prompt", ""))
    sync = payload.get("sync")
    try:
        apply_custom_prompt(prompt, None if sync is None else bool(sync))
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"保存个性化提示词失败：{e}") from e
    return {"ok": True, "prompt": CONFIG.custom_prompt,
            "sync": CONFIG.custom_prompt_sync}


@router.get("/api/mobile/prompt")
def mobile_prompt_get():
    return {"prompt": CONFIG.custom_prompt, "sync": CONFIG.custom_prompt_sync}


@router.post("/api/mobile/prompt")
def mobile_prompt_set(payload: dict):
    if not CONFIG.custom_prompt_sync:
        return {"ok": False, "sync": False,
                "error": "电脑端已关闭提示词同步",
                "prompt": CONFIG.custom_prompt}
    prompt = _clean_prompt(payload.get("prompt", ""))
    try:
        apply_custom_prompt(prompt, True)
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"保存个性化提示词失败：{e}") from e
    return {"ok": True, "prompt": CONFIG.custom_prompt, "sync": True}


# ── 本地小模型（Sub-LAser）──────────────────────────────────────────

@router.get("/api/local-ai")
def local_ai_state(pct: int | None = None, threads: int | None = None,
                   target: str | None = None):
    """设置页那一个组要用的全部数据：硬件、两根推拉条、预估、曲线、实测点数、服务状态。

    硬件探测要起 nvidia-smi（约 100ms）+ 读一次注册表，走的是带 7 天缓存的 `probe()`；
    服务状态走 HTTP，服务没起时 1.5 秒返回。

    `pct` / `threads` / `target` 传了就算这一组的预估（拖推拉条时用），
    不传用已保存的值。计算放在服务端而不是前端：层数取整、显存余量、线程夹紧
    这些口径只该有一份。
    """
    from .. import localai

    tk = target if target is not None else CONFIG.local_ai_target
    cpu_pct = int(CONFIG.local_ai_cpu_pct if pct is None else max(0, min(100, int(pct))))
    th = int(CONFIG.local_ai_threads if threads is None else max(0, int(threads)))
    rd = localai.readiness()
    hw = localai.probe()
    cur = localai.curve()
    pl = localai.plan(cpu_pct, cur, threads=th, target=tk)
    be = localai.backend()
    return {
        "enabled": CONFIG.local_ai,
        # 后端：kind=ollama 表示走 ollama（推拉条那些参数不适用），
        # kind=service 表示内置服务；why 说清"为什么没用 ollama"。
        "backend": be,
        "backend_setting": CONFIG.local_ai_backend,
        "ollama_model": CONFIG.local_ai_ollama_model,
        "features": {"compress": CONFIG.local_ai_compress,
                     "diagnose": CONFIG.local_ai_diagnose,
                     "equiv": CONFIG.local_ai_equiv},
        "cpu_pct": cpu_pct,
        "threads": th,
        # target 是"实际用了哪块"（auto 解析后的结果），target_setting 是用户选的那一项。
        # 前端下拉框要回填 target_setting，否则选了"自动"会被显示成具体某块卡。
        "target": pl["target"],
        "target_setting": CONFIG.local_ai_target,
        "port": CONFIG.local_ai_port,
        "autostart": CONFIG.local_ai_autostart,
        "keep_alive": CONFIG.local_ai_keep_alive,
        "home": CONFIG.local_ai_home,
        "readiness": rd,
        "hardware": hw,
        "limits": {"threads_total": hw["cpu"]["threads"],
                   "threads_max": hw["cpu"]["max_for_ai"],
                   "reserved_threads": localai.MIN_FREE_THREADS,
                   "cpu_layers_allowed": hw["cpu"]["cpu_layers_allowed"],
                   "layers_total": localai._layers_total()},
        "backends": {"igpu_ready": localai._igpu_backend_ready(),
                     "cuda": bool(hw["gpu"].get("present"))},
        "plan": pl,
        "curve": {"a_ms": cur["a_ms"], "b_ms": cur["b_ms"], "source": cur["source"],
                  "points": cur["points"], "weights_gb": cur["weights_gb"],
                  "gpu_bw": cur["gpu_bw"], "threads_ref": cur.get("threads_ref", 0)},
        "samples": localai.samples(20),
        "recommend": localai.recommend(pl["target"]),
        "whole": localai.whole_curve(10, threads=pl["threads"], target=pl["target"]),
        "service": localai.status(),
    }


@router.get("/api/metrics")
def get_metrics(days: float = 30):
    """本机模型"跑得怎么样"：压缩/归因/缺参/缓存的真实分布。

    读的是 `workspace/metrics.jsonl`（一行一个事件，只记数字和布尔值）。
    这里只做汇总：原始文件仍归用户所有，面板上会把路径和大小显示出来，想删随时删。
    """
    from .. import metrics

    d = max(1.0, min(365.0, float(days or 30)))
    return {"ok": True, "days": d, **metrics.summary(d)}


@router.post("/api/local-ai")
def save_local_ai(payload: dict):
    """保存开关、比例、线程数与设备。这四项任一变化都要重启服务才生效。"""
    from .. import localai
    from ..config import apply_local_ai

    pct = payload.get("cpu_pct")
    try:
        pct = None if pct is None else max(0, min(100, int(pct)))
    except (TypeError, ValueError):
        raise HTTPException(400, "cpu_pct 要是 0~100 的整数") from None
    th = payload.get("threads")
    try:
        th = None if th is None else max(0, int(th))
    except (TypeError, ValueError):
        raise HTTPException(400, "threads 要是非负整数（0 = 自动）") from None
    tk = payload.get("target")
    if tk is not None and str(tk).strip().lower() not in ("auto", "dgpu", "igpu", "cpu"):
        raise HTTPException(400, "target 只能是 auto / dgpu / igpu / cpu")
    be = payload.get("backend")
    if be is not None and str(be).strip().lower() not in ("auto", "ollama", "service"):
        raise HTTPException(400, "backend 只能是 auto / ollama / service")
    home = payload.get("home")
    if home is not None and not isinstance(home, str):
        raise HTTPException(400, "home 必须是字符串路径")

    enabled = payload.get("enabled")
    was_enabled = CONFIG.local_ai
    old = (CONFIG.local_ai_cpu_pct, CONFIG.local_ai_threads,
           CONFIG.local_ai_target, CONFIG.local_ai_backend)
    try:
        apply_local_ai(
            enabled=None if enabled is None else bool(enabled),
            compress=payload.get("compress"),
            diagnose=payload.get("diagnose"),
            equiv=payload.get("equiv"),
            cpu_pct=pct,
            threads=th,
            target=None if tk is None else str(tk).strip().lower(),
            backend=None if be is None else str(be).strip().lower(),
            ollama_model=payload.get("ollama_model"),
            autostart=payload.get("autostart"),
            keep_alive=payload.get("keep_alive"),
            home=home,
        )
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e

    now = (CONFIG.local_ai_cpu_pct, CONFIG.local_ai_threads,
           CONFIG.local_ai_target, CONFIG.local_ai_backend)
    note = ""
    if CONFIG.local_ai:
        service = localai.status()
        running = bool(service.get("running"))
        changed = (not was_enabled) or now != old
        if changed:
            # 换后端/参数时，只有服务原本就在跑，或用户开了“打开程序时自动启动”，
            # 才自动重启；否则只保存设置，等用户点「立即启动」再拉起。
            if running or CONFIG.local_ai_autostart:
                if running:
                    localai.stop()
                got = localai.start(CONFIG.local_ai_cpu_pct, wait=False,
                                    threads=CONFIG.local_ai_threads,
                                    target=CONFIG.local_ai_target)
                if got.get("ok"):
                    note = got.get("note") or "正在启动，首次要 40~120 秒"
                else:
                    note = f"没起来：{got.get('error')}"
                    if got.get("hint"):
                        note += f"（{got['hint']}）"
            else:
                note = "已保存；当前未自动启动，点「立即启动」才会拉起服务"
        elif running:
            note = "服务已在跑"
        else:
            note = "已保存；当前未启动"
    else:
        localai.stop()
        note = "已关闭，后台服务已停止"

    return {"ok": True, "note": note, "service": localai.status(),
            "plan": localai.plan(CONFIG.local_ai_cpu_pct,
                                 threads=CONFIG.local_ai_threads,
                                 target=CONFIG.local_ai_target),
            **CONFIG.public()}


@router.post("/api/local-ai/service")
def local_ai_service(payload: dict | None = None):
    """start / stop 服务。设置页里的「立即启动」「停止」。"""
    from .. import localai

    act = str((payload or {}).get("action") or "start").strip().lower()
    if act == "stop":
        localai.stop()
        return {"ok": True, "service": localai.status()}
    if act == "start":
        got = localai.start(CONFIG.local_ai_cpu_pct, wait=False,
                            threads=CONFIG.local_ai_threads,
                            target=CONFIG.local_ai_target)
        return {"ok": bool(got.get("ok")), "error": got.get("error", ""),
                "hint": got.get("hint", ""), "note": got.get("note", ""),
                "service": localai.status()}
    raise HTTPException(400, "action 只能是 start / stop")


@router.post("/api/local-ai/bench")
def local_ai_bench(payload: dict | None = None):
    """在当前比例上真跑几次，记下实测 tok/s（会更新曲线）。"""
    from .. import localai

    st = localai.status()
    if not st.get("ready"):
        raise HTTPException(400, "本地小模型服务没在跑：先启用，等它就绪再测")
    rounds = int((payload or {}).get("rounds") or 3)
    got = localai.bench(CONFIG.local_ai_cpu_pct, rounds=max(1, min(rounds, 5)))
    if not got.get("ok"):
        raise HTTPException(500, got.get("error") or "测速失败")
    cur = localai.curve()
    return {"ok": True, "measured": got, "curve": cur,
            "plan": localai.plan(CONFIG.local_ai_cpu_pct, cur,
                                 threads=CONFIG.local_ai_threads,
                                 target=CONFIG.local_ai_target),
            "samples": localai.samples(20)}


@router.post("/api/settings")
def save_settings(payload: dict):
    mock = as_bool(payload.get("mock"))
    api_key = (payload.get("api_key") or "").strip()
    base_url = (payload.get("base_url") or "").strip()
    model = (payload.get("model") or "").strip()
    # 「用回内置备用 Key」：显式清空自己那把。否则表单留空会被当成"沿用"，
    # 填过自己 Key 的人就再也退不回备用那把了（实测踩到）。
    use_fallback = as_bool(payload.get("use_fallback"))

    if not mock:
        if not use_fallback and not api_key and not CONFIG.key():
            raise HTTPException(400, "接入大模型需要填写 API Key")
        if not model:
            raise HTTPException(400, "请填写模型名称")

    if use_fallback:
        api_key = ""
    elif not api_key:
        # 表单留空 = 沿用「自己那把」，**不是**沿用当前生效的那把：
        # 后者的语义会把备用 Key 悄悄抄进 OPENAI_API_KEY，之后就分不清是谁的额度了。
        api_key = CONFIG.own_key()

    try:
        # 提醒开关：前端不传（None）就保持原值，免得只改 Key 却把开关重置了
        apply_settings(
            api_key, base_url, model, mock,
            wait_hint=None if payload.get("wait_hint") is None
            else as_bool(payload.get("wait_hint")),
            wait_hint_music=None if payload.get("wait_hint_music") is None
            else as_bool(payload.get("wait_hint_music")),
            fx_scroll=None if payload.get("fx_scroll") is None
            else as_bool(payload.get("fx_scroll")),
            fx_overshoot=None if payload.get("fx_overshoot") is None
            else as_bool(payload.get("fx_overshoot")),
            # 跑完提示音：前端不传就保持原值（和上面几个开关同一套约定）
            notify_sound=None if payload.get("notify_sound") is None
            else as_bool(payload.get("notify_sound")),
        )
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e

    # 设置页改的是"当前这一条"的 Key/地址/模型 —— 模型库里的那条也要跟着变，
    # 否则头部显示 A、列表里还是 B（两处各说各话，用户不知道哪个是真的）。
    from ..models import ModelError, public as models_public, sync_active

    try:
        models = sync_active(CONFIG)
    except ModelError:
        models = models_public(CONFIG)     # 库写不了不影响这次保存
    return {"ok": True, **CONFIG.public(), "models": models}


@router.post("/api/settings/remote-safe")
def save_remote_safe(payload: dict, request: Request):
    """远程普通设置：只允许交互开关和“选择已有模型”。

    API Key / base_url / 模型库增删改仍然走本机；这里不接受这些字段，
    即使前端误传也不会落盘。
    """
    allowed = {"wait_hint", "wait_hint_music", "fx_scroll", "fx_overshoot",
               "notify_sound", "model_id"}
    unknown = set(payload or {}) - allowed
    if unknown:
        raise HTTPException(400, "远程设置不支持字段：" + "、".join(sorted(unknown)))
    flags = {}
    for key in ("wait_hint", "wait_hint_music", "fx_scroll",
                "fx_overshoot", "notify_sound"):
        if key in (payload or {}):
            value = payload.get(key)
            if value is not None and not isinstance(value, bool):
                raise HTTPException(400, f"{key} 必须是布尔值")
            flags[key] = value
    model_id = str((payload or {}).get("model_id") or "").strip()
    old_model_id = ""
    old_llm = (CONFIG.own_key(), CONFIG.base_url, CONFIG.model, CONFIG.mock)
    old_flags = {k: getattr(CONFIG, k) for k in flags if flags[k] is not None}
    applied_flags = False
    try:
        if model_id:
            data = model_public(CONFIG)
            item = next((x for x in data["items"] if x["id"] == model_id), None)
            if item is None:
                raise HTTPException(400, "模型库里没有这一条")
            if item.get("is_plugin"):
                raise HTTPException(400, "插件提供的模型不能从远程切换")
            # 公开视图不含明文 Key；从模型库原始条目里比一把，避免“同一个
            # 网关、同一个模型、只换 Key”被当成普通切换而绕过租约。
            from ..models import load as _load_models

            raw_items = _load_models(CONFIG).get("items") or []
            raw_item = next((x for x in raw_items if x.get("id") == model_id), {})
            item_key = str(raw_item.get("api_key") or raw_item.get("key") or "").strip()
            changed = (item.get("base_url") != CONFIG.base_url
                       or item.get("model") != CONFIG.model
                       or item_key != str(CONFIG.own_key() or "").strip())
            if (not desktop_authorized(request) and not LEASE.active()
                    and changed):
                raise HTTPException(
                    403, "远程切换不同网关/模型/Key 的条目需要电脑开启 30 分钟临时写入。")
            old_model_id = str(data.get("active") or "")
        # 这两个写入各自是原子的，但合在一起不是。先确定模型合法，再写；
        # 后一步失败就把前一步回滚，避免“开关改了、模型没换”这种半套配置。
        apply_ui_settings(**flags)
        applied_flags = True
        if model_id:
            model_activate(CONFIG, model_id)
    except HTTPException:
        raise
    except (OSError, ValueError, ModelError) as e:
        if model_id:
            try:
                if old_model_id:
                    model_activate(CONFIG, old_model_id)
                else:
                    from ..config import apply_settings

                    apply_settings(old_llm[0], old_llm[1], old_llm[2],
                                   mock=bool(old_llm[3]))
            except Exception:  # noqa: BLE001 —— 回滚失败也报原始错误
                pass
        if applied_flags:
            try:
                apply_ui_settings(**old_flags)
            except Exception:  # noqa: BLE001
                pass
        raise HTTPException(500, f"保存远程设置失败：{e}") from e
    audit("remote.settings.safe", True,
          peer=request.client.host if request.client else "",
          path="/api/settings/remote-safe",
          detail="model=" + (model_id or "unchanged"))
    return {"ok": True, **_redacted_public(CONFIG.public()),
            "models": _redacted_models()}


@router.post("/api/settings/network")
def save_network(payload: dict):
    """联网策略：ask（每次问）/ always（不再问）/ never（禁止）。

    搜索 Key 只有前端真的填了才传，传空字符串表示清空，
    不传（None）表示保持原值 —— 免得切个开关就把 Key 抹掉。
    """
    try:
        apply_network(
            consent=payload.get("net_consent"),
            provider=payload.get("search_provider"),
            key=payload.get("search_api_key"),
        )
    except ValueError as e:
        # 取值不合法是调用方的问题，给 400；顺便把"合法值有哪些"带给前端
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    return {"ok": True, **CONFIG.public()}


@router.post("/api/settings/parallel")
def save_parallel(payload: dict):
    """多智能体并行：开关、并发数、从 AI 的凭据。

    字段缺省（前端没传）= 这次不改 —— 只切开关不该把已经填好的从 AI Key 抹掉。
    从 AI 的三个凭据传**空字符串**才是"清空"（回到继承主 AI），
    因为输入框留空就是这个意思。
    """
    try:
        apply_parallel_settings(
            parallel=payload.get("parallel"),
            parallel_max=payload.get("parallel_max"),
            sub_api_key=payload.get("sub_api_key"),
            sub_base_url=payload.get("sub_base_url"),
            sub_model=payload.get("sub_model"),
            sub_retries=payload.get("sub_retries"),
            parallel_net=payload.get("parallel_net"),
            parallel_delegate=payload.get("parallel_delegate"),
        )
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    except (TypeError, ValueError) as e:
        raise HTTPException(400, f"并行设置参数不合法：{e}") from e
    return {"ok": True, **CONFIG.public()}


@router.post("/api/settings/orchestrator")
def save_orchestrator(payload: dict):
    """多机器人（Orchestrator 式分工）：架构、复核、规划/执行模型。

    字段缺省 = 这次不改（与 /api/settings/parallel 同一套约定）。
    切到 orchestrator 时先预检：模型还在不在、有没有 Key、同模型时网关能不能并发。
    预检不过**不落盘**，错误里带 `[CODE]`，修错助手可以按码定位。
    """
    arch = payload.get("agent_arch")
    if arch is not None and str(arch).strip().lower() not in ("classic", "orchestrator"):
        raise HTTPException(400, "agent_arch 只能是 classic 或 orchestrator")
    arch_val = (CONFIG.agent_arch if arch is None else str(arch).strip().lower())
    planner_enabled = (CONFIG.orch_planner if "orch_planner" not in payload
                       else payload.get("orch_planner"))
    if not isinstance(planner_enabled, bool):
        raise HTTPException(400, "orch_planner 必须是布尔值")
    planner = (CONFIG.orch_planner_model if "orch_planner_model" not in payload
               else str(payload.get("orch_planner_model") or "").strip())
    worker = (CONFIG.orch_worker_model if "orch_worker_model" not in payload
              else str(payload.get("orch_worker_model") or "").strip())

    warnings: list[dict] = []
    if arch_val == "orchestrator" and not CONFIG.mock:
        try:
            check = validate_orchestrator(
                CONFIG, planner, worker, probe=True,
                planner_enabled=planner_enabled)
        except Exception as e:  # noqa: BLE001 —— 预检自己坏了也要给用户一句话
            log.exc("orchestrator/config", e, note="模型预检异常")
            raise HTTPException(500, f"模型预检失败：{type(e).__name__}: {e}") from e
        warnings = list(check.get("warnings") or [])
        if check.get("errors"):
            text = format_issues(check["errors"])
            log.warn("orchestrator/config", "保存被拒绝：" + text)
            raise HTTPException(400, text)

    try:
        apply_orch_settings(
            agent_arch=None if arch is None else arch_val,
            orch_planner=None if "orch_planner" not in payload else planner_enabled,
            orch_verify=payload.get("orch_verify"),
            orch_planner_model=(None if "orch_planner_model" not in payload
                                else planner),
            orch_worker_model=(None if "orch_worker_model" not in payload
                               else worker),
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    return {"ok": True, **CONFIG.public(), "warnings": warnings}


@router.post("/api/llm/concurrency")
def check_concurrency(payload: dict | None = None):
    """测一下这个接口能不能**真并发**（发 3 个极短请求，耗的额度可忽略）。

    为什么要有这个按钮：有些网关会把并发请求悄悄排队，开了并行反而更慢；
    有些对同一把 Key 限 1 并发，第二个请求直接 429。与其现场演示时才发现，
    不如提前点一下。

    判定是**基线对比**：先单独发一次计时 `base`，再同时发两次计时 `both`。
      both ≈ base      → 真并发
      both ≈ 2 × base  → 服务端在排队
      429 / rate limit → 有并发限制
    """
    which = str((payload or {}).get("which") or "main").strip().lower()
    cfg = CONFIG if which != "sub" else sub_config(CONFIG)
    return probe_concurrency(cfg)


@router.get("/api/settings/splash")
def get_splash():
    """启动动画的当前设置（开关/时机/主题/速度/旁白…）。"""
    from .. import splash

    return {**splash.settings(), "available": splash.available()}


@router.post("/api/settings/splash")
def save_splash(payload: dict | None = None):
    """保存启动动画设置。字段缺省 = 这次不改（和别的设置同一套约定）。

    动画只在窗口开出来那一刻演，所以这里是**下次启动生效**；
    返回设置是让界面把控件回显成刚落盘的值。
    """
    from .. import splash

    body = payload or {}
    try:
        apply_splash_settings(
            screen=None if body.get("screen") is None else str(body.get("screen")),
            enabled=None if body.get("enabled") is None else as_bool(body.get("enabled")),
            mode=None if body.get("mode") is None else str(body.get("mode")),
            theme=None if body.get("theme") is None else str(body.get("theme")),
            speed=None if body.get("speed") is None else float(body.get("speed")),
            voice=None if body.get("voice") is None else as_bool(body.get("voice")),
            volume=None if body.get("volume") is None else float(body.get("volume")),
            sound=None if body.get("sound") is None else as_bool(body.get("sound")),
            skip=None if body.get("skip") is None else as_bool(body.get("skip")),
            confirm=None if body.get("confirm") is None else as_bool(body.get("confirm")),
            identity=None if body.get("identity") is None else str(body.get("identity")),
        )
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    except (TypeError, ValueError) as e:
        raise HTTPException(400, f"启动动画设置参数不合法：{e}") from e
    return {"ok": True, **splash.settings(), "available": splash.available()}


@router.get("/api/settings/workspace")
def get_workspace():
    """当前读区/写区（都可以是多个目录），以及各自有多少文件（给设置面板显示）。"""
    return {
        "read_dir": str(CONFIG.read_dir),          # 兼容：第一个
        "write_dir": str(CONFIG.write_dir),
        "read_dirs": [{"path": str(p), "exists": p.is_dir(), "files": _count_files(p)}
                      for p in CONFIG.read_dirs],
        "write_dirs": [{"path": str(p), "exists": p.is_dir(), "files": _count_files(p)}
                       for p in CONFIG.write_dirs],
        "default_reads": [str(DEFAULT_READ_DIR)],
        "default_writes": [str(DEFAULT_WRITE_DIR)],
        "default_read": str(DEFAULT_READ_DIR),
        "default_write": str(DEFAULT_WRITE_DIR),
        "default_paths": CONFIG.default_paths,
        "max_dirs": 8,
    }


@router.post("/api/settings/workspace")
def save_workspace(payload: dict):
    """改读区/写区：校验 → 建目录 → 写 .env → 重建沙箱，**立刻生效**。

    正在跑的任务不受影响（它拿的是旧的 sandbox 对象），下一次运行就用新的 ——
    这比"改完要求重启"友好，也不会把跑一半的任务搞崩。
    """

    if payload.get("reset"):
        read_raws, write_raws = [str(DEFAULT_READ_DIR)], [str(DEFAULT_WRITE_DIR)]
    else:
        # 新格式是数组；老的 read_dir/write_dir 单值也认（老前端/脚本）
        read_raws = payload.get("read_dirs")
        write_raws = payload.get("write_dirs")
        if read_raws is None and payload.get("read_dir"):
            read_raws = [payload.get("read_dir")]
        if write_raws is None and payload.get("write_dir"):
            write_raws = [payload.get("write_dir")]
        if not read_raws or not write_raws:
            raise HTTPException(400, "读区和写区都至少要有一个目录")

    try:
        reads, writes = apply_workspace(read_raws, write_raws)
    except WorkspaceError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e

    state.SANDBOX = state.build_sandbox()
    return {
        "ok": True,
        "read_dirs": [{"path": str(p), "exists": p.is_dir(), "files": _count_files(p)}
                      for p in reads],
        "write_dirs": [{"path": str(p), "exists": p.is_dir(), "files": _count_files(p)}
                       for p in writes],
        "read_dir": str(reads[0]),
        "write_dir": str(writes[0]),
        "default_paths": CONFIG.default_paths,
    }


@router.post("/api/settings/test")
def test_settings(payload: dict):
    """用表单里的值试连一次，不落盘。填错 Key 时能立刻知道，而不是等任务失败。"""
    api_key = (payload.get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "请先填写 API Key")

    tmp = replace(
        CONFIG,
        api_key=api_key,
        base_url=(payload.get("base_url") or "").strip() or CONFIG.base_url,
        model=(payload.get("model") or "").strip() or CONFIG.model,
    )
    try:
        reply = LLM(tmp).ping()
    except LLMError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "reply": reply, "model": tmp.model, "base_url": tmp.base_url}
