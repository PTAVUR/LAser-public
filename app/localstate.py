# -*- coding: utf-8 -*-
"""本地状态压缩的客户端：把 compaction.summarize() 接到常驻服务上。

为什么单开一个模块
------------------
`compaction.py` 原来只认云端大模型。本地这条要在**失败/超时/没启动**时安静地退回去，
不能把异常甩给调用方（压缩失败不该让这一轮跑不起来）。把 HTTP、健康缓存、文本互转
收在这里，compaction 那边只留一个 if。

开关
----
默认关闭，显式设置才启用：

    LASER_LOCAL_STATE=1              # 总开关
    LASER_STATE_URL=http://127.0.0.1:8791
    LASER_STATE_TIMEOUT=3.0          # 秒，超了就退回云端

格式
----
服务返回的 `text` 已经是 `【已完成】…\n【待办】…\n【约束】…` 的渲染结果，
和 `docs/01` 里状态压缩的口径一致；`parse` 负责把这个渲染结果读回 dict，
这样下一轮压缩才能做「改口覆盖 / 撤销」而不是简单追加。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

SECTIONS = {"【已完成】": "done", "【待办】": "todo", "【约束】": "constraints"}

_dead_until = 0.0          # 服务不可用时，60 秒内不再重试，避免每次压缩都等超时

# 只连 127.0.0.1：**必须绕开系统代理**。企业机器上设了 HTTP_PROXY 又没把
# no_proxy 加上 127.0.0.1 时，请求会被送到代理，本地服务永远连不上，
# 表现成"这个开关开了没反应"（dsh_host 里踩过同一个坑）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def enabled(feature: str = "") -> bool:
    """总开关 + 该功能自己的开关。`feature` 传空 = 只看总开关。

    两个来源：
    - 设置页（`.env` 的 `LOCAL_AI` / `LOCAL_AI_<功能>`）—— 正常用户的路径；
    - `LASER_LOCAL_STATE=1`（老用法，直接指服务地址）—— 保持兼容，
      这种情况不细看功能开关，开了就是三个功能都走本地。
    """
    raw = (os.getenv("LASER_LOCAL_STATE") or "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    try:
        from .config import CONFIG

        if not getattr(CONFIG, "local_ai", False):
            return False
        if not feature:
            return True
        return bool(getattr(CONFIG, f"local_ai_{feature}", False))
    except Exception:  # noqa: BLE001 —— 读不到配置就当没开，绝不因此报错
        return False


def _url() -> str:
    raw = (os.getenv("LASER_STATE_URL") or "").strip()
    if raw:
        return raw.rstrip("/")
    try:
        from .config import CONFIG

        port = int(getattr(CONFIG, "local_ai_port", 8791) or 8791)
    except Exception:  # noqa: BLE001
        port = 8791
    return f"http://127.0.0.1:{port}"


def _timeout() -> float:
    try:
        return float(os.getenv("LASER_STATE_TIMEOUT") or 5.0)
    except ValueError:
        return 5.0          # 写坏了就用默认值，别让一次手滑把本地这条路关掉


def parse(text: str) -> dict:
    """把 `【已完成】a；b` 这种渲染结果读回 dict。读不出来就给空状态。"""
    out = {"done": [], "todo": [], "constraints": []}
    cur = None
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        hit = next((k for k in SECTIONS if line.startswith(k)), None)
        if hit:
            cur = SECTIONS[hit]
            line = line[len(hit):].strip()
        if not cur or not line:
            continue
        for item in line.replace("；", ";").split(";"):
            item = item.strip(" 。，,")
            if item:
                out[cur].append(item)
    return out


# 压缩提示词：ollama 那条路用**生成**要 JSON。内置服务是按 logit 逐字段打分，
# 口径不同；这里的措辞尽量把字段语义写死，减少模型自由发挥。
_SYS_COMPRESS = (
    "你是对话状态压缩器。只输出一个 JSON 对象，三个键 done / todo / constraints，"
    "每个键是字符串数组。done 放已经交付的事，todo 放还没做的事，constraints 放用户"
    "明确提出的限制（格式、口径、时间范围等）。没有内容就给空数组，不要解释、不要客套。"
)


def _compress_ollama(lines: list, prior_text: str, timeout: float | None) -> str | None:
    """走 ollama：要一段 JSON，再渲染成和内置服务一样的「标签行」格式。"""
    from . import localai

    prior = parse(prior_text)
    body = []
    for k, title in (("done", "已完成"), ("todo", "待办"), ("constraints", "约束")):
        if prior.get(k):
            body.append(f"已知{title}：" + "；".join(prior[k]))
    body.append("最近对话：")
    body.extend(str(x) for x in lines[-12:])
    r = localai.ollama_chat(_SYS_COMPRESS, "\n".join(body), json_mode=True,
                            timeout=timeout or 20.0, num_predict=300)
    _note("compress", ok=bool(r.get("ok")), ms=int(r.get("ms") or 0),
          chars=len(r.get("text") or ""), backend="ollama")
    if not r.get("ok"):
        return None
    try:
        data = json.loads(r["text"])
    except ValueError:
        return None                      # 不是 JSON 就当这一轮没成，退回云端
    if not isinstance(data, dict):
        return None
    out = {"done": [], "todo": [], "constraints": []}
    for k in out:
        v = data.get(k)
        if isinstance(v, str):
            v = [v]
        if isinstance(v, list):
            out[k] = [str(x).strip(" 　-·") for x in v if str(x).strip()]
    if not any(out.values()):
        return None
    head = {"done": "【已完成】", "todo": "【待办】", "constraints": "【约束】"}
    return "\n".join(f"{head[k]} " + "；".join(out[k]) for k in ("done", "todo", "constraints")
                     if out[k])


def compress(lines: list, prior_text: str = "", timeout: float | None = None) -> str | None:
    """压缩前几轮对话；任何异常都返回 None，由调用方退回云端。

    有 ollama 模型就走 ollama（秒级、不用等内置服务加载），否则走内置服务。
    """
    global _dead_until
    if not enabled("compress") or time.time() < _dead_until:
        return None
    try:
        from . import localai

        if localai.backend()["kind"] == "ollama":
            return _compress_ollama(lines, prior_text, timeout)
    except Exception:  # noqa: BLE001 —— 选后端失败就当内置服务
        pass
    body = json.dumps({
        "history": list(lines),
        "prior": parse(prior_text),
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{_url()}/compress", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.time()
    try:
        with _OPENER.open(req, timeout=timeout or _timeout()) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError:
        _note("compress", ok=False, ms=int((time.time() - t0) * 1000))
        return None                          # 服务在，但这单出错了：下次还试
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        # 连接被拒 = 服务没起来，60 秒内别再等；
        # 超时只说明这一次慢（首次前向要编译），不拉黑，否则一开机就 60 秒不能用
        if isinstance(e, urllib.error.URLError) and not isinstance(e.reason, TimeoutError):
            _dead_until = time.time() + 60
        return None
    text = str(data.get("text") or "").strip()
    if text:
        _note_live()
    _note("compress", ok=bool(text), ms=int((time.time() - t0) * 1000), chars=len(text))
    return text or None


def _note(event: str, **fields) -> None:
    """记一条运行指标。**只记数字和布尔值**，不记用户内容 —— metrics 模块会吞掉一切异常。"""
    try:
        from . import metrics

        metrics.note(event, **fields)
    except Exception:  # noqa: BLE001 —— 指标坏了绝不能影响压缩
        pass


def _note_live() -> None:
    """顺手记一次真实吞吐（给"越用越准"那条曲线用）。失败一律忽略。"""
    try:
        from . import localai

        localai.note_live()
    except Exception:  # noqa: BLE001
        pass


def overlap(a: str, b: str) -> float:
    """字符二元组覆盖率，用于在调模型之前把候选砍到个位数。"""
    A = {a[i:i + 2] for i in range(len(a) - 1)} or {a}
    B = {b[i:i + 2] for i in range(len(b) - 1)} or {b}
    if not A or not B:
        return 0.0
    return len(A & B) / min(len(A), len(B))


_SYS_EQUIV = (
    "你在判断两条请求能不能复用同一份执行计划。只回答一个字：能 或 不能。"
    "只有目标、对象、范围、口径都一致才算能；换了说法但意思一样算能；"
    "多一个条件、少一个条件、换了时间范围都算不能。"
)


def _equiv_ollama(a: str, b: str, timeout: float | None) -> bool:
    from . import localai

    r = localai.ollama_chat(_SYS_EQUIV,
                            f"请求一：{a[:300]}\n请求二：{b[:300]}",
                            json_mode=False, timeout=timeout or 8.0, num_predict=8)
    if not r.get("ok"):
        return False
    t = (r.get("text") or "").strip()
    return t.startswith("能") or t.lower().startswith("yes")


def equivalent(a: str, b: str, timeout: float | None = None) -> bool:
    """问本地模型：这两条请求能不能复用同一份计划。任何异常都当「不等价」。"""
    global _dead_until
    if not enabled("equiv") or time.time() < _dead_until:
        return False
    try:
        from . import localai

        if localai.backend()["kind"] == "ollama":
            return _equiv_ollama(a, b, timeout)
    except Exception:  # noqa: BLE001
        pass
    body = json.dumps({"a": a, "b": b}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{_url()}/equivalent", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout or _timeout()) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError:
        return False
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        if isinstance(e, urllib.error.URLError) and not isinstance(e.reason, TimeoutError):
            _dead_until = time.time() + 60
        return False
    return bool(data.get("equiv"))


_diag_dead_until = 0.0

# 七类归因（和 Sub-LAser 的 failure_spec 保持同一套代号）：
# 闭集 + 建议查表，不让模型自由发挥。
_DIAG_CATS = {
    "args": "补齐或改正参数后重试；缺的字段先问用户，不要猜",
    "file": "确认路径存在、编码/表头/格式可读；换一份输入或换个读法再试",
    "perm": "换到可写目录或申请权限；被占用的文件先释放句柄",
    "net": "先重试一次；仍失败就换通道或稍后再试，不要连续重试",
    "dep": "安装缺失的依赖/命令；环境问题不要靠重试解决",
    "timeout": "调大预算或拆成子任务分片处理；连续超时要降级",
    "output": "拿着要求逐项核对结果，定位到具体字段/尺寸/数量后重做",
}
# 这两类重试没用（换算法修不好权限和缺依赖）
_DIAG_NO_RETRY = {"perm", "dep"}

_SYS_DIAG = (
    "你在给一条失败信息归类，只能从这七类里选一个：\n"
    "args 参数缺失或格式不对；file 文件/路径/内容对不上；perm 权限或安全拦截；"
    "net 连不上或服务报错；dep 缺依赖或环境没起来；timeout 超时；"
    "output 跑通了但结果不符合要求。\n"
    "只输出 JSON：{\"cat\": \"七类之一\"}，不要解释。"
)


def _diagnose_ollama(error_text: str, context: str,
                     timeout: float | None) -> dict | None:
    """走 ollama 归因。**判不出干净的一类就返回 None**（不猜）。

    `conf` 给 0.9 是因为调用方要求 ≥0.9 才会用它；这代表"我们敢用"，
    不是模型自报的概率 —— 生成接口拿不到 logits，自报置信度没有意义。
    """
    from . import localai

    q = f"失败信息：{error_text[:500]}"
    if context:
        q += f"\n上下文：{context[:200]}"
    r = localai.ollama_chat(_SYS_DIAG, q, json_mode=True,
                            timeout=timeout or 8.0, num_predict=32)
    if not r.get("ok"):
        return None
    raw = (r.get("text") or "").strip().lower()
    cat = ""
    try:
        cat = str((json.loads(raw) or {}).get("cat") or "").strip().lower()
    except ValueError:
        cat = raw
    if cat not in _DIAG_CATS:
        return None
    _note("diag", cat=cat, conf=0.9, backend="ollama")
    return {"available": True, "cat": cat, "conf": 0.9,
            "advice": _DIAG_CATS[cat], "retry_useful": cat not in _DIAG_NO_RETRY,
            "via": "ollama", "ms": r.get("ms", 0)}


def diagnose(error_text: str, context: str = "", timeout: float | None = None) -> dict | None:
    """给一条失败信息归类。服务不可用、没挂归因适配器、任何异常都返回 None。

    超时给得比压缩短（1.5 秒）：归因本身只要 300ms，而它是在**失败路径**上调用的
    —— 用户已经在等一次失败了，这里再等 5 秒会很显眼。连不上就拉黑 60 秒，
    否则服务没起时每次失败都白等一轮 TCP 重试（实测 2 秒）。
    """
    global _diag_dead_until
    if not enabled("diagnose") or time.time() < _diag_dead_until \
            or not (error_text or "").strip():
        return None
    try:
        from . import localai

        if localai.backend()["kind"] == "ollama":
            return _diagnose_ollama(error_text, context, timeout)
    except Exception:  # noqa: BLE001
        pass
    body = json.dumps({"error": error_text[:600], "context": context[:200]},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{_url()}/diagnose", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout or _diag_timeout()) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError:
        return None                       # 服务在，这单出错：下次还试
    except Exception as e:  # noqa: BLE001 —— 归因是锦上添花，任何错都不能影响主流程
        # 任何异常都歇 30 秒：Windows 上连一个没人监听的端口，是**超时**（1.5 秒）
        # 而不是「拒绝连接」，不歇的话每次失败都要白等这一轮。
        _diag_dead_until = time.time() + float(
            15 if isinstance(e, TimeoutError) else 30)
        return None
    if not data.get("available"):
        return None
    _note_live()
    return data


def _diag_timeout() -> float:
    try:
        return float(os.getenv("LASER_DIAG_TIMEOUT") or 1.5)
    except ValueError:
        return 1.5


def lines_of(seg: list, max_rounds: int = 20) -> list:
    """把待压轮次转成「角色：内容」的行。"""
    out = []
    for t in seg[-max_rounds:]:
        task = str(getattr(t, "task", "") or "").strip()
        if not task:
            continue
        out.append(f"用户：{task[:240]}")
        reply = str(getattr(t, "reply", "") or "").strip()
        if reply:
            out.append(f"助手：{reply[:260]}")
    return out
