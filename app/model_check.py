"""规划 / 执行模型的预检：选得对不对、网关能不能同时接两路。

这层不负责切换模型，只回答两个问题：
1. 模型库里这两条还在不在、有没有 Key、窗口是不是小得离谱；
2. 两条如果指向同一个「网关 + 模型」，网关到底支不支持并发对话。

第 2 条必须实测：同一个模型名在不同网关上的并发策略完全不同（有的能并行，
有的会把第二个请求排队，有的直接 429）。只看配置猜不出来，所以保存时
会发 3 个极短请求（与「并行执行 → 测接口」同一套判定），结果缓存 10 分钟。
"""
from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .llm import LLM
from .models import ModelError, config_for_id, load as load_models, public as public_models
from .subagent import sub_config

# 缓存锁与探测锁分开：只拿一把探测锁的话，第二个请求会在缓存查询处
# 等第一个探测结束（最多 30 秒），根本走不到下面的 `busy` 分支。
_PROBE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}
_PROBE_TTL = 600.0          # 10 分钟；网关策略不会每秒变
_PROBE_TIMEOUT = 12.0       # 单个探测请求；三个请求最多 ~36 秒
_SMALL_CONTEXT = 16000      # 低于这个值提示"可能装不下计划/工具清单"
_TINY_CONTEXT = 4000        # 低于这个值直接拒绝：连系统提示词都不够


class OrchestratorConfigError(RuntimeError):
    """多机器人模型预检失败。message 是给用户和修错助手看的完整说明。"""

    def __init__(self, issues: list[dict]):
        self.issues = issues
        super().__init__(format_issues(issues))


def _cache_key(cfg) -> str:
    """缓存键不能存明文 Key：只取哈希，且不写日志。"""
    raw_key = (cfg.key() or "").encode("utf-8")
    key_hash = hashlib.sha256(raw_key).hexdigest()[:16] if raw_key else ""
    return f"{cfg.base_url.rstrip('/')}|{cfg.model}|{key_hash}"


def _plugin_problem(cfg) -> str:
    """插件模型的内核没在跑时给一句能定位的话；不是插件模型就返回空串。"""
    if not getattr(cfg, "is_plugin_model", False):
        return ""
    pid = getattr(cfg, "plugin_id", lambda: "")() or "?"
    try:
        status = getattr(cfg, "plugin_running", lambda: None)()
    except Exception:  # noqa: BLE001
        status = None
    if status is True:
        return ""
    if status is False:
        return (f"插件 {pid} 没有运行（可能已停用或加载失败），"
                "它提供的模型现在用不了。先到「设置 → 插件」处理。")
    return (f"插件 {pid} 不在当前插件列表里（可能还没加载完、或已被卸载），"
            "它提供的模型现在用不了。")


def probe_concurrency(cfg) -> dict:
    """测一个模型配置能不能真并发；返回和 /api/llm/concurrency 同形状的结果。"""
    plugin_problem = _plugin_problem(cfg)
    if plugin_problem:
        return {"ok": False, "verdict": "plugin_not_running",
                "detail": plugin_problem}
    if not (cfg.key() or cfg.is_plugin_model):
        return {"ok": False, "verdict": "no_key",
                "detail": "这个模型没有配置 API Key，先在「通用 → 我的模型」里补上。"}

    ck = _cache_key(cfg)
    now = time.time()
    with _CACHE_LOCK:
        hit = _PROBE_CACHE.get(ck)
        if hit and now - hit[0] < _PROBE_TTL:
            return dict(hit[1])

    # 不阻塞界面：上一次检测还没结束就明确说 busy，让用户稍后再试。
    if not _PROBE_LOCK.acquire(blocking=False):
        return {"ok": False, "verdict": "busy",
                "detail": "上一次并发检测还没结束，稍等一下再保存。"}

    def once() -> float:
        client = LLM(cfg)._client_or_raise()
        t0 = time.time()
        client.chat.completions.create(
            model=cfg.model,
            messages=[{"role": "user", "content": "只回复 OK 两个字母"}],
            max_tokens=8,
            temperature=0,
            timeout=_PROBE_TIMEOUT,
        )
        return time.time() - t0

    try:
        try:
            # 单次探测也必须有自己的截止时间（SDK 的 timeout 不能全信）。
            single = ThreadPoolExecutor(max_workers=1)
            try:
                base = single.submit(once).result(timeout=_PROBE_TIMEOUT + 3.0)
            finally:
                single.shutdown(wait=False, cancel_futures=True)
            t0 = time.time()
            # 线程池本身也要设截止时间：SDK 的 timeout 偶尔不生效（连接已建立、
            # 服务端不吐字），`with` 退出时会无限等 worker，界面就卡在"正在检测"。
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                futs = [pool.submit(once) for _ in range(2)]
                deadline = t0 + _PROBE_TIMEOUT + 3.0
                for f in futs:
                    f.result(timeout=max(0.1, deadline - time.time()))
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            both = time.time() - t0
        except TimeoutError:
            return {"ok": False, "verdict": "timeout",
                    "detail": (f"并发探测超过 {_PROBE_TIMEOUT + 3:.0f} 秒没有返回，"
                               "先按“未确认支持并发”处理；稍后或换网络再测。")}
        except Exception as e:  # noqa: BLE001 —— 测不通要说人话，不是把栈丢给前端
            msg = str(e)
            code = getattr(e, "status_code", None) or getattr(e, "status", None)
            limited = (code == 429) or ("429" in msg) or ("rate limit" in msg.lower())
            result = {
                "ok": False,
                "verdict": "limited" if limited else "error",
                "detail": ("这个接口对并发有限制（429）。规划/执行选同一个模型会互相挤，"
                           "建议换一个执行模型。" if limited else f"请求失败：{msg[:200]}"),
            }
            return result

        ratio = (both / base) if base > 0 else 0.0
        parallel = ratio < 1.6
        result = {
            "ok": True,
            "verdict": "parallel" if parallel else "serial",
            "base_ms": int(base * 1000),
            "both_ms": int(both * 1000),
            "ratio": round(ratio, 2),
            "detail": (
                f"单次 {base * 1000:.0f}ms，两次并发 {both * 1000:.0f}ms（{ratio:.1f}×）—— "
                + ("接口支持并发。" if parallel
                   else "两次请求几乎排成了两倍时间，说明服务端在排队。")
            ),
        }
        with _CACHE_LOCK:
            _PROBE_CACHE[ck] = (time.time(), result)
        return dict(result)
    finally:
        _PROBE_LOCK.release()


def _issue(code: str, message: str, hint: str = "") -> dict:
    return {"code": code, "message": message, "hint": hint}


def format_issues(issues: list[dict]) -> str:
    """一行一个，带错误码 —— 修错助手能按码定位，用户也能直接搜。"""
    return "；".join(
        f"[{x.get('code') or 'ORCH'}] {x.get('message') or ''}"
        + (f"（{x['hint']}）" if x.get("hint") else "")
        for x in issues if x
    )


def _same_backend(a, b) -> bool:
    return ((a.base_url or "").rstrip("/").lower()
            == (b.base_url or "").rstrip("/").lower()
            and (a.model or "").strip() == (b.model or "").strip())


def _brief(cfg, mid: str, pubs: dict) -> dict:
    item = pubs.get(mid) or {}
    return {
        "id": mid,
        "name": item.get("name") or cfg.model,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "context_window": cfg.context_window,
        "is_plugin": cfg.is_plugin_model,
    }


def validate_orchestrator(cfg, planner_id: str, worker_id: str,
                          *, probe: bool = True,
                          planner_enabled: bool = True) -> dict:
    """检查规划/执行模型组合，返回 {ok, errors, warnings, planner, worker}。

    `probe=False` 只做静态检查（模型存在、Key、窗口），不发网络请求；
    保存和真正起跑时用 True，确保"同模型 + 串行网关"当场被拦下。
    `planner_enabled=False` 时只验证执行模型：规划器关闭是合法配置，
    不能再因为旧 planner_id 失效而拒绝保存/起跑。
    """
    errors: list[dict] = []
    warnings: list[dict] = []
    planner_id = str(planner_id or "").strip() if planner_enabled else ""
    worker_id = str(worker_id or "").strip()
    planner_cfg = None

    try:
        data = load_models(cfg)
        pubs = {x["id"]: x for x in public_models(cfg)["items"]}
        ids = {x["id"] for x in data["items"]}
    except Exception as e:  # noqa: BLE001 —— 模型库坏了也要给一句人话
        errors.append(_issue("MODEL_LIBRARY", f"读不到模型库：{type(e).__name__}: {e}",
                             "检查程序目录下的 models.json 是否有写权限/是否损坏。"))
        return {"ok": False, "errors": errors, "warnings": warnings,
                "planner": None, "worker": None}

    try:
        if not planner_enabled:
            planner_cfg = None
        elif planner_id:
            if planner_id not in ids:
                errors.append(_issue("PLANNER_MISSING",
                                     f"规划模型不在模型库里（id={planner_id}）。",
                                     "重新打开设置，在「我的模型」里选一条还在的。"))
                planner_cfg = None
            elif not pubs.get(planner_id, {}).get("enabled", True):
                errors.append(_issue("PLANNER_DISABLED", "规划模型已停用。",
                                     "在「我的模型」里启用它，或换一条模型。"))
                planner_cfg = None
            else:
                planner_cfg = config_for_id(cfg, planner_id)
        else:
            planner_cfg = cfg
            warnings.append(_issue("PLANNER_DEFAULT", "没有单独选规划模型，将使用当前主模型。",
                                   "在「多机器人」里选一个规划模型，避免主模型切走后行为跟着变。"))

        if worker_id:
            if worker_id not in ids:
                errors.append(_issue("WORKER_MISSING",
                                     f"执行模型不在模型库里（id={worker_id}）。",
                                     "重新打开设置，在「我的模型」里选一条还在的。"))
                worker_cfg = None
            elif not pubs.get(worker_id, {}).get("enabled", True):
                errors.append(_issue("WORKER_DISABLED", "执行模型已停用。",
                                     "在「我的模型」里启用它，或换一条模型。"))
                worker_cfg = None
            else:
                worker_cfg = config_for_id(cfg, worker_id)
        else:
            worker_cfg = sub_config(cfg)
            warnings.append(_issue("WORKER_DEFAULT", "没有单独选执行模型，将沿用「从 AI 凭据」。",
                                   "想让规划/执行真正分开，给执行侧选一个更快的模型。"))
    except ModelError as e:
        errors.append(_issue("MODEL_NOT_FOUND", str(e),
                             "在「我的模型」里重新选择规划/执行模型。"))
        return {"ok": False, "errors": errors, "warnings": warnings,
                "planner": None, "worker": None}

    for role, code, c in (("规划", "PLANNER", planner_cfg),
                          ("执行", "WORKER", worker_cfg)):
        if c is None:
            continue
        plugin_problem = _plugin_problem(c)
        if plugin_problem:
            errors.append(_issue(
                f"{code}_PLUGIN_NOT_RUNNING", plugin_problem,
                "到「设置 → 插件」启用/重载这个插件，或换一个普通网关模型。"))
        if not c.base_url:
            errors.append(_issue(f"{code}_NO_BASE", f"{role}模型没有接口地址。",
                                 "在「我的模型」里补上 base_url。"))
        if not (c.key() or c.is_plugin_model):
            errors.append(_issue(f"{code}_NO_KEY", f"{role}模型没有 API Key。",
                                 "在「我的模型」里给这条补 Key；插件模型需要插件在运行。"))
        if c.context_window and c.context_window < _TINY_CONTEXT:
            errors.append(_issue(f"{code}_CONTEXT_TINY",
                                 f"{role}模型的上下文窗口只有 {c.context_window}，装不下计划和工具清单。",
                                 "换一个窗口至少 16K 的模型，或在模型库里把窗口填对。"))
        elif c.context_window and c.context_window < _SMALL_CONTEXT:
            warnings.append(_issue(f"{code}_CONTEXT_SMALL",
                                   f"{role}模型窗口只有 {c.context_window}，长任务可能被截断。"))

    if (planner_cfg is not None and worker_cfg is not None
            and not _plugin_problem(planner_cfg)
            and not _plugin_problem(worker_cfg)
            and (planner_id or worker_id) and _same_backend(planner_cfg, worker_cfg)):
        if probe:
            result = probe_concurrency(worker_cfg)
            verdict = str(result.get("verdict") or "")
            if verdict == "busy":
                warnings.append(_issue(
                    "SAME_MODEL_PROBE_BUSY",
                    "同模型并发检测正在进行中，本次先放行；建议稍后再保存一次确认。",
                    "如果网关实际串行，运行中可能变慢或 429。"))
            elif not (result.get("ok") and verdict == "parallel"):
                errors.append(_issue(
                    "SAME_MODEL_NO_CONCURRENCY",
                    "规划模型和执行模型指向同一个网关、同一个模型，且并发检测未通过："
                    + str(result.get("detail") or "无法确认支持并发。"),
                    "换一个执行模型；或者让网关支持并发后再选同一个模型。"
                    "修错助手可在日志里搜 SAME_MODEL_NO_CONCURRENCY。"))
            else:
                warnings.append(_issue(
                    "SAME_MODEL_PARALLEL",
                    "规划和执行是同一条模型，网关并发检测通过；仍建议分开以隔离故障和配额。",
                    "不是错误；如果只想用一个模型，可以保持。"))
        else:
            warnings.append(_issue(
                "SAME_MODEL_UNVERIFIED",
                "规划模型和执行模型是同一条；还没做并发检测。",
                "保存时会自动测；如果网关不支持并发，会被拒绝。"))

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "planner": _brief(planner_cfg, planner_id, pubs) if planner_cfg else None,
        "worker": _brief(worker_cfg, worker_id, pubs) if worker_cfg else None,
    }
