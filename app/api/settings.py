"""`/api/settings` 相关路由。"""
from __future__ import annotations

import threading
import time
from dataclasses import replace

from fastapi import APIRouter, HTTPException

from .. import state
from ..config import (CONFIG, DEFAULT_READ_DIR, DEFAULT_WRITE_DIR, WorkspaceError,
                      apply_network, apply_orch_settings, apply_parallel_settings,
                      apply_settings, apply_splash_settings, apply_workspace)
from ..llm import LLM, LLMError
from ..subagent import sub_config

router = APIRouter()
from .skills import _count_files


_CONCURRENCY_LOCK = threading.Lock()


@router.get("/api/settings")
def get_settings():
    """返回当前接入配置（Key 只给打码后的形式）。"""
    return CONFIG.public()


# ── 手机端 API 配置（用户明确要求手机可自填，并选择同步哪些字段）──
# 只允许 base_url / model / api_key 这三项；手机不能改工作区/插件等。
_MOBILE_API_FIELDS = {"base_url", "model", "api_key"}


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
def mobile_api_set(payload: dict):
    """手机保存 API 配置；fields 里勾了哪几项就只改哪几项。

    这是唯一一处允许远程写 API 配置的入口（由用户明确要求）：
    仍然要求已登录的远程会话；不改其它设置，也不会把完整 Key 回传。
    """
    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, list):
        raise HTTPException(400, "fields 必须是数组")
    fields = {str(x).strip() for x in raw_fields if str(x).strip()}
    unknown = fields - _MOBILE_API_FIELDS
    if unknown:
        raise HTTPException(400, "不支持的字段：" + "、".join(sorted(unknown)))

    base = str(payload.get("base_url") or "").strip()
    model = str(payload.get("model") or "").strip()
    key = str(payload.get("api_key") or "").strip()

    if "base_url" in fields:
        if not base or not (base.startswith("http://") or base.startswith("https://")):
            raise HTTPException(400, "接口地址要以 http:// 或 https:// 开头")
        if len(base) > 300:
            raise HTTPException(400, "接口地址太长")
    if "model" in fields:
        if not model:
            raise HTTPException(400, "模型名不能为空")
        if len(model) > 120:
            raise HTTPException(400, "模型名太长")
    if "api_key" in fields and not key:
        raise HTTPException(400, "勾选了同步 Key，但 Key 输入框是空的")

    if fields:
        apply_settings(
            api_key=key if "api_key" in fields else CONFIG.own_key(),
            base_url=base if "base_url" in fields else CONFIG.base_url,
            model=model if "model" in fields else CONFIG.model,
            mock=False,
        )
    return mobile_api_get()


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
        )
    except (OSError, ValueError) as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e

    now = (CONFIG.local_ai_cpu_pct, CONFIG.local_ai_threads,
           CONFIG.local_ai_target, CONFIG.local_ai_backend)
    note = ""
    if CONFIG.local_ai:
        if (not was_enabled) or now != old:
            # 换后端时先把旧的那条停掉：从 service 切到 ollama 还留着一个
            # 占 4 GB 显存的进程，等于白占。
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
        elif localai.status().get("ready"):
            note = "服务已在跑"
    else:
        localai.stop()
        note = "已关闭，后台进程已退出"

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
    mock = bool(payload.get("mock"))
    api_key = (payload.get("api_key") or "").strip()
    base_url = (payload.get("base_url") or "").strip()
    model = (payload.get("model") or "").strip()
    # 「用回内置备用 Key」：显式清空自己那把。否则表单留空会被当成"沿用"，
    # 填过自己 Key 的人就再也退不回备用那把了（实测踩到）。
    use_fallback = bool(payload.get("use_fallback"))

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
            else bool(payload.get("wait_hint")),
            wait_hint_music=None if payload.get("wait_hint_music") is None
            else bool(payload.get("wait_hint_music")),
            fx_scroll=None if payload.get("fx_scroll") is None
            else bool(payload.get("fx_scroll")),
            fx_overshoot=None if payload.get("fx_overshoot") is None
            else bool(payload.get("fx_overshoot")),
            # 跑完提示音：前端不传就保持原值（和上面几个开关同一套约定）
            notify_sound=None if payload.get("notify_sound") is None
            else bool(payload.get("notify_sound")),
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
    except (OSError, TypeError, ValueError) as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    return {"ok": True, **CONFIG.public()}


@router.post("/api/settings/orchestrator")
def save_orchestrator(payload: dict):
    """多机器人（Orchestrator 式分工）：架构开关 + 复核开关。

    字段缺省 = 这次不改（与 /api/settings/parallel 同一套约定）。
    切换**只影响下一轮**：正在跑的那一轮用的是启动那一刻的配置快照。
    执行模型不在这里配 —— 它就是「多智能体」里从 AI 的那套 SUB_* 凭据，
    两处共用一套，免得出现"两个输入框各指一个模型"的歧义。
    """
    arch = payload.get("agent_arch")
    if arch is not None and str(arch).strip().lower() not in ("classic", "orchestrator"):
        raise HTTPException(400, "agent_arch 只能是 classic 或 orchestrator")
    try:
        apply_orch_settings(
            agent_arch=None if arch is None else str(arch).strip().lower(),
            orch_verify=payload.get("orch_verify"),
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except OSError as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
    return {"ok": True, **CONFIG.public()}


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
    if not cfg.key():
        return {"ok": False, "verdict": "no_key",
                "detail": "还没有配置 API Key，先在「接入 API」里填一个。"}

    if not _CONCURRENCY_LOCK.acquire(blocking=False):
        return {"ok": False, "verdict": "busy",
                "detail": "上一次检测还没结束，稍等一下再点。"}
    try:
        from concurrent.futures import ThreadPoolExecutor

        def once() -> float:
            client = LLM(cfg)._client_or_raise()
            t0 = time.time()
            client.chat.completions.create(
                model=cfg.model,
                messages=[{"role": "user", "content": "只回复 OK 两个字母"}],
                max_tokens=8,
                temperature=0,
            )
            return time.time() - t0

        try:
            base = once()
            t0 = time.time()
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(once) for _ in range(2)]
                for f in futs:
                    f.result()
            both = time.time() - t0
        except Exception as e:  # noqa: BLE001 —— 测不通要说人话，不是把栈丢给前端
            msg = str(e)
            code = getattr(e, "status_code", None) or getattr(e, "status", None)
            limited = (code == 429) or ("429" in msg) or ("rate limit" in msg.lower())
            return {
                "ok": False,
                "verdict": "limited" if limited else "error",
                "detail": ("这个接口对并发有限制（429）。开了并行大概率更慢，"
                           "建议把开关关掉。" if limited else f"请求失败：{msg[:200]}"),
            }

        ratio = (both / base) if base > 0 else 0.0
        parallel = ratio < 1.6
        return {
            "ok": True,
            "verdict": "parallel" if parallel else "serial",
            "base_ms": int(base * 1000),
            "both_ms": int(both * 1000),
            "ratio": round(ratio, 2),
            "detail": (
                f"单次 {base * 1000:.0f}ms，两次并发 {both * 1000:.0f}ms（{ratio:.1f}×）—— "
                + ("接口支持并发，可以打开多智能体并行。"
                   if parallel else
                   "两次请求几乎排成了两倍时间，说明服务端在排队；开并行不会变快，建议关掉。")
            ),
        }
    finally:
        _CONCURRENCY_LOCK.release()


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
            enabled=None if body.get("enabled") is None else bool(body.get("enabled")),
            mode=None if body.get("mode") is None else str(body.get("mode")),
            theme=None if body.get("theme") is None else str(body.get("theme")),
            speed=None if body.get("speed") is None else float(body.get("speed")),
            voice=None if body.get("voice") is None else bool(body.get("voice")),
            volume=None if body.get("volume") is None else float(body.get("volume")),
            sound=None if body.get("sound") is None else bool(body.get("sound")),
            skip=None if body.get("skip") is None else bool(body.get("skip")),
            confirm=None if body.get("confirm") is None else bool(body.get("confirm")),
            identity=None if body.get("identity") is None else str(body.get("identity")),
        )
    except (OSError, TypeError, ValueError) as e:
        raise HTTPException(500, f"写入配置失败（{CONFIG.env_path}）：{e}") from e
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
