"""大模型客户端（OpenAI 兼容接口，可换 DeepSeek / 通义 / 智谱 / 本地 vLLM）。

这里唯一值得说的设计：**不要相信模型一定返回合法 JSON**。
实际跑起来大概每二十次会崩一次（多一个逗号、包一层 markdown 代码块、把数组写进字符串），
所以做了三道防线：剥代码块 → 截取最外层花括号 → 去尾逗号，再不行就把报错回喂重试。

外部来源：客户端用官方 `openai` SDK（Apache-2.0）连 OpenAI 兼容协议，默认指向
DeepSeek（`api.deepseek.com`），也可换成通义/智谱/本地 vLLM。JSON 修复的降级链、
客户端池都是本文件自写，未引入任何 Agent 编排框架；结构化输出的校验与重试也在这里手写。
提示词在 `app/planner.py` 里，也是自写。
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from .config import Config


class LLMError(Exception):
    pass


class LLMRepetition(LLMError):
    """模型在推理里连续复读同一句/同一段；由 chat_json 重试，避免无限烧 token。"""

    def __init__(self, sample: str) -> None:
        self.sample = sample
        super().__init__(f"模型推理复读：{sample[:120]}")


class LLMAbort(RuntimeError):
    """用户主动中断（停止 / 改道）。

    单独一个基类是为了让 `RunCancelled` / `PlanRedirected` 穿过
    `_request` / `_stream_call` 的通用 `except Exception` 时**不被包装成
    LLMError**。以前这里会被包成"调用大模型失败"，规划器收不到原类型，
    用户点「停止」看到的却是一条红色错误。
    """


# 客户端复用池：原来每次运行都新建一个 OpenAI 客户端（内部带连接池），
# 跑完只等 GC，连接与 socket 得靠回收才能释放。桌面端一天跑几十上百次，
# 这些对象会不停创建销毁 —— 这里按 (key, base_url) 复用，并给池子设上限。
_CLIENTS: dict[tuple[str, str], Any] = {}
_CLIENT_LOCK = threading.Lock()
_CLIENT_MAX = 4


def live_base_url(url: str) -> str:
    """把 `kernel://<插件id>` 展开成插件内核**此刻**的地址。

    插件内核的端口由系统分配，每次启动都不一样，所以模型库里只能存符号名。
    展开放在调用时做，插件重载、程序重启都不会让模型失效。
    """
    text = str(url or "")
    if not text.startswith("kernel://"):
        return text
    pid = text[len("kernel://"):].split("/")[0].strip()
    try:
        from .plugins import HOST
        bridge = HOST.bridge(pid)
        if bridge is not None and getattr(bridge, "port", 0):
            return f"http://127.0.0.1:{bridge.port}/__laser/v1"
    except Exception:  # noqa: BLE001 —— 解不开就走下面的报错，别把调用链打断
        pass
    raise LLMError(f"插件 {pid} 提供的模型现在用不了：它的内核没在运行（插件被停用或加载失败）")


def _shared_client(cfg: Config):
    # 用 `key()` 而不是 `api_key`：自己没填时要退到随包带的备用 Key，
    # 客户端池也必须按"实际用的那把"分组，否则换 Key 后还复用旧连接。
    base = live_base_url(cfg.base_url)
    key = (cfg.key() or "empty", base)
    with _CLIENT_LOCK:
        client = _CLIENTS.get(key)
        if client is not None:
            return client
        try:
            from openai import OpenAI
        except ImportError as e:  # pragma: no cover
            raise LLMError(f"未安装 openai 库：{e}") from e
        # `max_retries=0`：SDK 自己默认重试 2 次，会把调用方设的 15/60 秒超时
        # 悄悄放大成三四倍（"探活 15 秒"变成 60 秒）。重试由上面的 `_request` 统一管，
        # 它知道哪些错误值得重试、也会记日志。
        client = OpenAI(api_key=cfg.key() or "empty", base_url=base, max_retries=0)
        # 只淘汰最老的一个，**且不主动 close**：界面里"测试连接"会用一份临时配置
        # 建客户端，这时另一个线程可能正在读同一条连接，close 早了会把跑着的任务打断。
        # 从池里摘掉之后没人引用，引用计数会负责关它。
        if len(_CLIENTS) >= _CLIENT_MAX:
            oldest = next(iter(_CLIENTS))
            _CLIENTS.pop(oldest, None)
        _CLIENTS[key] = client
        return client


# ─────────────────────────────────────────────────────────────
# 失败诊断：把 SDK 抛出来的东西翻成「哪里坏了 + 下一步做什么」
#
# 为什么值得单独写一段：界面上的红条会滚走，用户事后能看到的只有 laser.log。
# 而 `APIConnectionError: Connection error.` 这句话既没说是 Key 的问题还是网络的问题，
# 也没说该干什么 —— 把它翻成人话，是"报错"和"能修"的区别。
# ─────────────────────────────────────────────────────────────
_RETRY_DELAY = 0.8          # 可恢复错误的重试间隔（秒）
_RETRY_IF_EMPTY = 1         # 流式只在"一个字都没吐"时才重试，避免思考区出现半截重复


def _short(text: str, limit: int = 300) -> str:
    t = " ".join((text or "").split())
    return t[:limit] + ("…" if len(t) > limit else "")


def _norm_repeat(text: str) -> str:
    """给"近似复读"用的归一化：去掉空白和标点，只留下字/数字。

    T5 实测：模型会把同一段理由换几个标点、加几个空格再抄一遍；
    只比较原文会让它一直溜到 max_tokens。归一化后再做窗口计数，
    才能在不误杀正常表格/代码的前提下提前发现。
    """
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _near_repeat_sample(text: str, *, kind: str = "reason") -> str:
    """归一化后的块/句重复检测；没有就返回空串。

    只对长文本生效，窗口 80~120 字。reason 更敏感（规划推理复读代价最高），
    content 稍宽松，避免把正常的 Markdown 列表/表格误判。
    """
    if not text or len(text) < 240:
        return ""
    low = text.lstrip()
    # 合法 JSON 计划里的重复键/工具名是结构，不是复读；交给 parse_json 处理。
    if kind == "content" and low[:1] in ("{", "["):
        return ""
    norm = _norm_repeat(text)
    if len(norm) < 240:
        return ""
    window = 80 if kind == "reason" else 120
    need = 3
    # 只看尾部一段：规划复读通常在最近几千字里形成；扫全文会拖慢流式回调。
    start = max(0, len(norm) - 20000)
    counts: dict[str, int] = {}
    for i in range(start, max(start, len(norm) - window + 1), 10):
        key = norm[i:i + window]
        if len(key) < window:
            break
        n = counts.get(key, 0) + 1
        counts[key] = n
        if n >= need:
            return text[-min(len(text), 400):]
    # 句子级近似：只对长句、出现 4 次才判；短句的重复多半是强调/字段名。
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", text) if s.strip()]
    seen: dict[str, int] = {}
    for s in sentences:
        key = _norm_repeat(s)
        if len(key) < 80:
            continue
        seen[key] = seen.get(key, 0) + 1
        if seen[key] >= 4:
            return s
    return ""


def _repetition_sample(text: str, *, kind: str = "reason") -> str:
    """找出"复读"的样本；没有就返回空串。

    先保留原来的精确连续复读检测；再加归一化后的近似块/句检测。
    `kind=reason` 用于推理流，`kind=content` 用于正文，`kind=text` 用于收尾文本。
    """
    if not text:
        return ""
    # 长段落只要原样出现两次就足够可疑；模型复读并不总是相邻，
    # 也可能在几段别的推演之后又抄回来。验收口径也是“≥80 字 ≥2 次”。
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    seen_para: dict[str, int] = {}
    for p in paras:
        seen_para[p] = seen_para.get(p, 0) + 1
        if len(p) >= 80 and seen_para[p] >= 2:
            return p
    # 短段落重复很多次同样是打转（42 字 × 15 次见过）；别只盯长段落。
    for p, n in seen_para.items():
        if len(p) >= 30 and n >= 4:
            return p
    near = _near_repeat_sample(text, kind=kind)
    if near:
        return near
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 3:
        a, b, c = lines[-3], lines[-2], lines[-1]
        if len(a) >= 12 and a == b == c:
            return a
    # 多行整块复读：同一块连续出现 3 次。模型很爱把同一段理由
    # 换行后再抄两遍，单看最后三行反而不相等，会漏掉。
    if len(lines) >= 6:
        for k in range(2, min(12, len(lines) // 3) + 1):
            c = lines[-k:]
            if lines[-3 * k:-2 * k] == lines[-2 * k:-k] == c:
                return "\n".join(c)
    # 段落整体复读（空行分隔）
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if len(blocks) >= 3:
        a, b, c = blocks[-3], blocks[-2], blocks[-1]
        if len(a) >= 40 and a == b == c:
            return a
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?])", text) if s.strip()]
    if len(sentences) >= 3:
        a, b, c = sentences[-3], sentences[-2], sentences[-1]
        if len(a) >= 12 and a == b == c:
            return a
    for n in (80, 60, 40):
        if len(text) >= 3 * n and text[-n:] == text[-2 * n:-n] == text[-3 * n:-2 * n]:
            return text[-n:]
    return ""


def _collapse_repeats(text: str) -> str:
    """去掉明显的连续复读：连续相同行、连续相同段落。

    只处理"一模一样且紧挨着"的块；不碰正常的分点/引用，也不做模糊相似度，
    避免把用户真需要的重复数据（比如同一行表格）误删。自由文本收尾用。
    """
    if not text or len(text) < 40:
        return text
    lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        key = line.strip()
        if key.startswith("```"):
            in_fence = not in_fence
            lines.append(line)
            continue
        # 表格行/代码块里的重复是数据，不是模型复读。
        if in_fence or key.startswith("|"):
            lines.append(line)
            continue
        if key and lines and key == lines[-1].strip():
            continue
        lines.append(line)
    blocks = [b.strip() for b in re.split(r"\n\s*\n", "\n".join(lines)) if b.strip()]
    deduped: list[str] = []
    for block in blocks:
        # 含表格/代码块的段落不参与整段去重。
        if "```" in block or any(line.lstrip().startswith("|")
                                 for line in block.splitlines()):
            deduped.append(block)
            continue
        if deduped and block == deduped[-1]:
            continue
        deduped.append(block)
    return "\n\n".join(deduped)


def _http_status(e: Exception) -> int | None:
    """尽量从 SDK 异常里掏出 HTTP 状态码。不同版本字段名不一样，都试一遍。"""
    v = getattr(e, "status_code", None)
    if isinstance(v, int):
        return v
    resp = getattr(e, "response", None)
    v = getattr(resp, "status_code", None)
    return v if isinstance(v, int) else None


def _is_private_ip(ip: str) -> bool:
    try:
        import ipaddress

        return ipaddress.ip_address(ip).is_private
    except Exception:  # noqa: BLE001
        return False


def _resolve_host(base_url: str) -> tuple[str, list[str]]:
    """把 base_url 的主机名解析成 IP。解析不出来就返回空列表。

    只在**已经连不上之后**才调用：校内网关的域名常常直接解析到 10.x 内网地址，
    这时"连不上"和"没连校园网/VPN"其实是同一件事 —— 但用户看到的只是一句
    Connection error，不知道该去检查网络还是检查代理，这一步就是把话说明白。
    """
    try:
        from socket import getaddrinfo
        from urllib.parse import urlparse

        host = urlparse(base_url).hostname or ""
        if not host:
            return "", []
        ips: list[str] = []
        for info in getaddrinfo(host, None):
            ip = str(info[4][0]).split("%")[0]
            if ip not in ips:
                ips.append(ip)
        return host, ips
    except Exception:  # noqa: BLE001
        return "", []


def _proxy_env() -> str:
    """当前进程实际会用的代理（httpx 默认读这几个环境变量）。空表示直连。"""
    import os

    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return f"{k}={v}"
    return ""


def _conn_advice(cfg) -> str:
    """连不上时给一句能直接照做的话，而不是"检查你的网络"。"""
    host, ips = _resolve_host(live_base_url(getattr(cfg, "base_url", "") or ""))
    proxy = _proxy_env()
    if not ips:
        return (f"域名 {host or '接口地址'} 解析不出来 —— 先确认这台机器能上网、"
                f"DNS 正常；用了 VPN 的话看它是否把 DNS 也接管了。")
    private = [ip for ip in ips if _is_private_ip(ip)]
    if private:
        tip = (f"{host} 解析到内网地址 {private[0]}，这是校内/公司内网关，"
               f"只有连上校园网或 VPN 才访问得到。")
    else:
        tip = f"{host} 解析到 {ips[0]}，但连接被拒绝或超时 —— 多半是代理或防火墙拦了。"
    if proxy:
        tip += f" 当前进程走代理（{proxy}），代理没开或分流规则不对也会这样，可以试试关掉代理直连。"
    return tip


def _diagnose(e: Exception, cfg=None) -> tuple[str, str, bool]:
    """返回（原因，建议动作，值不值得重试一次）。"""
    name = type(e).__name__
    low = f"{name} {e}".lower()
    status = _http_status(e)

    if "timeout" in low or "timed out" in low:
        return ("请求超时", "模型迟迟没返回。等几秒重试一次；反复超时就换响应更快的 MODEL。", True)
    if any(k in low for k in ("connection", "connect", "proxy", "ssl", "handshake",
                              "getaddrinfo", "name or service")):
        advice = _conn_advice(cfg) if cfg is not None else \
            "核对设置里的地址，以及本机代理 —— 校内网关通常要走直连。"
        return ("连不上模型服务", advice, True)
    if status in (401, 403):
        return ("Key 不被接受",
                "到「设置 → 接入大模型」重新填一次 Key，注意首尾别带空格。", False)
    if status == 404:
        return ("地址或模型名不存在",
                "核对 OPENAI_BASE_URL 是否以 /v1 结尾、MODEL 名字有没有拼错。", False)
    if status == 429:
        return ("被限流或额度用尽", "等半分钟再跑；仍不行就换 Key 或换模型。", True)
    if status in (400, 413) and any(k in low for k in ("context", "too long", "maximum",
                                                      "length exceed", "token")):
        if "max_tokens" in low:
            return ("输出预算超过模型上限", "调低 MAX_STEPS 或换单次输出上限更高的模型。", False)
        return ("上下文超长", "把任务拆小，或换上下文窗口更大的模型。", False)
    if status and status >= 500:
        return ("模型服务异常", "网关侧的问题，通常几十秒后自己恢复。", True)
    return (name, "把 laser.log 里这一行连同前后几行发给开发者。", False)


def _root_cause(e: Exception) -> str:
    """沿着 __cause__ 一路挖到最底层。

    SDK 的 `APIConnectionError: Connection error.` 本身没有信息量，
    真正的原因（`[WinError 10061] 目标计算机积极拒绝`、`getaddrinfo failed`）
    藏在最里面那一层。只记最外层等于没记。
    """
    cur, depth = e, 0
    while depth < 6:
        nxt = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        if nxt is None or nxt is cur:
            break
        cur, depth = nxt, depth + 1
    return f"{type(cur).__name__}: {_short(str(cur), 200)}" if cur is not e else ""


def _log_failure(kind: str, e: Exception, cfg, attempt: int, will_retry: bool) -> None:
    """把失败原因写一行到 stdout —— 桌面模式下 stdout 就是 laser.log。

    不打印 Key，也只截取错误正文的前 240 字（够看出原因，又不会把整页 HTML 灌进日志）。
    """
    tail = "，将重试一次" if will_retry else ""
    extra = ""
    if "连不上" in kind:
        host, ips = _resolve_host(getattr(cfg, "base_url", "") or "")
        extra += f" resolve={host or '-'}->{','.join(ips) or '解析失败'}"
        proxy = _proxy_env()
        extra += f" proxy={proxy or '直连'}"
    root = _root_cause(e)
    if root:
        extra += f" cause={root}"
    line = (f"[LAser] 大模型调用失败（{kind}）第 {attempt} 次{tail} "
            f"model={cfg.model} base={cfg.base_url} status={_http_status(e) or '-'} "
            f"{type(e).__name__}: {_short(str(e), 200)}{extra}")
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001  日志写不了也不能影响主流程
        pass


def _force_fail(cfg) -> None:
    """调试开关：`LLM_FORCE_FAIL=1` 时不发请求，直接抛一条拟真错误。

    存在的理由：降级路径（模型调不通 → 规则规划器兜底 → 界面红条）平时几乎跑不到，
    而它恰恰是最需要被验证的一段 —— 演示前想确认"断网时界面长什么样"，
    总不能真去拔网线。走这里抛，链路与真实故障完全一致。
    """
    if getattr(cfg, "force_llm_fail", False):
        # 日志里也要留一行，否则自测/演示时"明明失败了却没有记录"，排查时对不上。
        try:
            print(f"[LAser] 大模型调用失败（强制模拟）model={cfg.model} "
                  f"base={cfg.base_url}", flush=True)
        except Exception:  # noqa: BLE001
            pass
        raise LLMError(
            "调用大模型失败（强制模拟）：LLM_FORCE_FAIL=1 已打开，"
            "这一条是调试用的假错误，把它改回 0 就恢复真实调用"
        )


def _strip_fences(text: str) -> str:
    t = text.strip()
    if "```" in t:
        # 去掉 ```json ... ``` 包裹
        blocks = re.findall(r"```(?:json|JSON)?\s*(.*?)```", t, re.S)
        if blocks:
            return max(blocks, key=len).strip()
        t = t.replace("```", "")
    return t.strip()


def _balanced_object(text: str) -> str:
    """截取第一个 { 到与它匹配的 }，容忍后面还跟着解释文字。"""
    start = text.find("{")
    if start < 0:
        return text
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return text[start:]


def parse_json(text: str) -> dict[str, Any]:
    """要一个 JSON **对象**。

    声明返回 dict，所以非对象的结果必须在这里拦掉：模型偶尔会回 `[1,2]` 或 `"ok"`，
    `_balanced_object` 找不到 `{` 时又是原样返回 —— 不校验的话调用方会在
    `data.get(...)` 上抛 AttributeError，被归类成"程序 bug"而不是"模型输出脏"。
    """
    t = _balanced_object(_strip_fences(text))
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        repaired = re.sub(r",\s*([}\]])", r"\1", t)  # 去尾逗号
        repaired = repaired.replace("\u201c", '"').replace("\u201d", '"')
        data = json.loads(repaired)
    if not isinstance(data, dict):
        raise ValueError(f"需要 JSON 对象，模型给的是 {type(data).__name__}")
    return data


class _Timeout:
    """超时哨兵。用对象而不是 None：`fn` 本身可能真的返回 None。"""

    def __repr__(self) -> str:  # pragma: no cover
        return "<TIMEOUT>"


TIMEOUT = _Timeout()


def call_with_timeout(fn, timeout: float):
    """跑 `fn`，最多等 `timeout` 秒；超时返回 `TIMEOUT`。

    **为什么不用 ThreadPoolExecutor**：executor 的工作线程不是 daemon，
    进程退出时 atexit 会 join 它们 —— 实测设 6 秒超时、进程却拖到 90 秒才结束。
    原生 daemon 线程才能真正"不等它"。

    **为什么需要它**：Swift 的 SDK 超时只管单次 HTTP 请求；推理模型可能一直在
    吐 thinking、迟迟不结束，一次规划能拖到十几分钟（实测 294 秒仍在"想"）。
    界面上就是永久转圈，用户除了强杀没有别的办法。
    """
    if timeout is None or timeout <= 0:
        return fn()
    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001 —— 原样抛回去，由调用方分类
            box["e"] = e

    import threading

    th = threading.Thread(target=run, daemon=True, name="llm-call")
    th.start()
    th.join(timeout)
    if th.is_alive():
        return TIMEOUT
    if "e" in box:
        raise box["e"]      # type: ignore[misc]
    return box.get("v")


class LLM:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        # 最近一次调用的结束原因。`length` 表示被 max_tokens 截断 ——
        # 截断造成的 JSON 非法，重试同样的预算只会再截一次（白烧两次调用），
        # 所以这个值要留给 chat_json 判断"该放大预算"还是"该追问格式"。
        self.last_finish_reason: str | None = None
        # 这一次运行用掉多少 token（累加）。界面在结论下面显示一行用量，
        # 长任务跑到一半大家心里才有数 —— 以前跑一小时也不知道烧了多少。
        self.usage: dict[str, int] = {
            "prompt": 0, "completion": 0, "calls": 0,
            "cached": 0, "cache_write": 0, "cache_seen": 0, "reasoning": 0,
            # 只返回 total、不拆分输入/输出的网关：把 total 单独记账，
            # 不要硬塞成 prompt/completion。
            "total_only": 0, "breakdown": 0,
        }
        self._usage_lock = threading.Lock()
        # 有的网关不认 `stream_options`，一次失败后就永久关掉，别每次都先撞一遍。
        self._usage_off = False

    def _add_usage(self, u) -> None:
        """把一次响应的 usage 累加进来。字段缺了就当 0 —— 用量是附加信息，
        绝不能因为它把一次正常调用搞失败。

        具体字段兼容放在 `usage_parse.normalize_usage()`：那里同时认 OpenAI、
        Anthropic、DeepSeek，以及把 usage 再套一层、数字写成字符串、
        只给 total 或只给缓存命中率的非标准网关。
        """
        from .usage_parse import normalize_usage

        got = normalize_usage(u)
        with self._usage_lock:
            for key in ("prompt", "completion", "cached",
                        "cache_write", "reasoning"):
                self.usage[key] += int(got.get(key, 0) or 0)
            self.usage["calls"] += 1
            if got.get("cache_seen"):
                self.usage["cache_seen"] += 1
            if got.get("breakdown"):
                self.usage["breakdown"] += 1
            else:
                self.usage["total_only"] += int(got.get("total", 0) or 0)

    # 超时语义（三档，调用方按需选）：
    #   None → 用配置里的 LLM_TIMEOUT（普通对话、收尾这类"该有个上限"的调用）
    #   > 0  → 就用这个值
    #   <= 0 → **不设上限**。推理模型写长教案能想十几分钟，任何总时长上限都会把它
    #          半路掐死；这类调用改由执行器的"看门狗 + 用户决定"接管，比硬超时讲道理。
    # 为什么"不设上限"落到一个具体数字：SDK 只接受秒数/超时对象，塞 None 会退回它的
    # 默认值（600 秒）。给一天，等于不限，同时不必依赖 SDK 内部的超时类型。
    _FOREVER = 86400.0

    def _timeout_arg(self, timeout: float | None) -> float:
        if timeout is None:
            return self.cfg.llm_timeout
        return timeout if timeout > 0 else self._FOREVER

    def _client_or_raise(self):
        # 配置可能在界面里被改过（换了 Key 或地址），由 (key, base_url) 决定复用哪个客户端
        return _shared_client(self.cfg)

    def _request(self, fn, retries: int = 1):
        """跑一次 SDK 调用；失败先分类记日志，可恢复的自动重试。

        为什么只重试一次：重试是为了跨过网关的瞬时抖动（429 / 5xx / 超时），
        不是替用户反复烧钱。鉴权、参数错、上下文超长这几类，再试也不会好。
        """
        for attempt in range(retries + 1):
            _force_fail(self.cfg)
            try:
                return fn()
            except Exception as e:  # noqa: BLE001
                if isinstance(e, LLMAbort):
                    raise            # 用户中断：原样交给规划器/执行器分类
                kind, advice, retryable = _diagnose(e, self.cfg)
                will_retry = retryable and attempt < retries
                _log_failure(kind, e, self.cfg, attempt + 1, will_retry)
                if not will_retry:
                    raise LLMError(
                        f"调用大模型失败（{kind}）：{advice}"
                        f"｜原始错误：{type(e).__name__}: {_short(str(e), 200)}"
                    ) from e
                # 退避而不是等长重试：429/网关限流要的就是"越等越久"，
                # 固定 0.8 秒连打三次只会把限流窗口越拉越长。
                time.sleep(_RETRY_DELAY * (2 ** attempt))
        raise LLMError("调用大模型失败：重试后仍未成功")  # pragma: no cover

    def ping(self, timeout: float = 15.0, allow_empty: bool = False) -> str:
        """最小代价探活：发一条极短的请求，用来验证 Key / 地址 / 模型是否可用。

        不重试：这是"现在到底通不通"的即时判断，等两轮反而让人以为界面卡住。
        max_tokens 给 64 而不是 8 —— 推理型模型会先把预算花在思考上，给 8 个 token
        的结果是"连得上但一个字都没有"，看起来像故障其实是预算不足。
        """
        client = self._client_or_raise()
        resp = self._request(
            lambda: client.chat.completions.create(
                model=self.cfg.model,
                messages=[{"role": "user", "content": "只回复两个字：可用"}],
                max_tokens=64,
                temperature=0,
                timeout=timeout,
            ),
            retries=0,
        )
        if not resp.choices:
            raise LLMError("模型返回了空结果（连得上，但没有 choices）")
        text = (resp.choices[0].message.content or "").strip()
        if not text:
            if allow_empty:
                # 手动添加模型时只验证“地址/Key/模型名能通”。推理模型可能把
                # 64 token 全花在思考上，正文为空但接口是正常的；不能因此拒绝。
                return ""
            finish = getattr(resp.choices[0], "finish_reason", None)
            raise LLMError(
                f"连得上，但模型没有返回任何内容（finish_reason={finish}）。"
                "多半是模型把预算全用在思考上 —— 换一个非推理模型，或调大 max_tokens"
            )
        return text

    def _guard(self):
        """这次请求的脱敏器。关掉时返回 None，调用处就不用到处写分支。

        懒加载：`redact` 要在读配置之后才用得上，而 llm 是最底层模块之一，
        顶层 import 它会把"导入顺序"变成一个坑。
        """
        try:
            from .redact import Guard, extra_words

            if not getattr(self.cfg, "redact", True):
                return None
            return Guard(extra_words(getattr(self.cfg, "redact_extra", "")))
        except Exception:  # noqa: BLE001 —— 脱敏器坏了也不能让模型调不了
            return None

    def _penalty_kwargs(self) -> dict[str, float]:
        """自由文本的复读抑制参数；0 表示不传。

        只用于 `chat()`（收尾总结/联网作答）和明确标了 `penalty=True` 的
        `chat_with_messages()`。规划 JSON / 工具参数不传：那些地方键名、工具名
        本来就会重复，频率惩罚反而可能把结构压坏。
        """
        out: dict[str, float] = {}
        for name in ("frequency_penalty", "presence_penalty"):
            try:
                val = float(getattr(self.cfg, name, 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            val = max(0.0, min(2.0, val))
            if val > 0:
                out[name] = val
        return out

    def chat(self, system: str, user: str, max_tokens: int = 2400,
             thinking: bool | None = None) -> str:
        """`thinking=False` 要网关关掉推理链。

        收尾总结这种短活必须关：实测 600 token 的预算会被思考全部吃掉，
        正文是空的（finish=length），用户看到的是"任务完成"但一个字都没有。
        """
        client = self._client_or_raise()
        extra: dict = {}
        if thinking is False:
            extra["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        g = self._guard()
        msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        if g:
            msgs = g.apply(msgs)
        resp = self._request(lambda: client.chat.completions.create(
            model=self.cfg.model,
            messages=msgs,
            temperature=self.cfg.temperature,
            max_tokens=max_tokens,
            **self._penalty_kwargs(),
            # 以前这里不传 timeout，会退回 SDK 默认值，`.env` 的 LLM_TIMEOUT
            # 对收尾总结/网页汇总不生效。统一按配置里的那一档走。
            timeout=self._timeout_arg(None),
            **extra,
        ))
        # usage 也要记（2026-11-22 审查）：chat_with_messages 一直有这行，
        # 这里漏了 —— 收尾/网页汇总走的恰恰是 chat()，用量面板会少算这两段。
        if getattr(resp, "usage", None):
            self._add_usage(resp.usage)
        if not resp.choices:
            raise LLMError("模型返回了空结果")
        self.last_finish_reason = getattr(resp.choices[0], "finish_reason", None)
        text = resp.choices[0].message.content or ""
        text = g.restore(text) if g else text
        # 收尾/联网作答也要有复读保护：以前只去连续相同行，近似复读会整段交付。
        hit = _repetition_sample(text, kind="text")
        if hit:
            raise LLMRepetition(hit)
        return _collapse_repeats(text)

    def chat_json(self, system: str, user: str, retries: int = 2,
                  max_tokens: int = 2400, on_delta=None,
                  timeout: float | None = None) -> dict[str, Any]:
        """要 JSON。

        传了 `on_delta` 就走流式：边生成边把增量吐出去，界面上才能把"思考过程"
        以半透明文字实时展示。JSON 解析仍然在整段收完之后做 —— 展示和解析是两回事。

        重试分两种，混在一起修不好：
        - **被截断**（finish_reason=length）：提示词再强调也没用，必须放大预算；
          否则两次重试都会在同一个位置断掉，最后白白降级到规则规划器。
        - **格式脏**：预算够，是模型多写了逗号或解释文字，把报错回喂即可。
        """
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        budget = max_tokens
        last_err: Exception | None = None
        # 复读重试时关掉思考链：同一段推理已经证明会打转，再给它一次
        # “继续想”只会继续复读；直接让它按已有信息输出 JSON 更可靠。
        quiet_retry = False
        _clean_retry = False
        for _attempt in range(retries + 1):
            self.last_finish_reason = None
            try:
                if quiet_retry:
                    raw = self.chat_with_messages(
                        messages, budget, timeout, thinking=False,
                        detect_repetition=True)
                else:
                    raw = (
                        self._stream_call(messages, on_delta, budget, timeout)
                        if on_delta is not None
                        else self.chat_with_messages(
                            messages, budget, timeout, detect_repetition=True)
                    )
            except LLMRepetition as e:
                last_err = e
                if _attempt >= retries:
                    break
                # 通知 UI 结束旧思考段，下一轮增量从新段开始，避免把第一轮
                # 已显示的复读文字和第二轮继续拼在同一块面板里。
                if on_delta is not None:
                    try:
                        on_delta("reset", "")
                    except Exception:  # noqa: BLE001
                        pass
                quiet_retry = True
                messages.append({"role": "assistant", "content": "（回答因复读被截断）"})
                messages.append({
                    "role": "user",
                    "content": (
                        f"你刚才在回答/推理里反复重复同一段：{e.sample[:120]}。"
                        "不要再复读；基于已经得到的信息，直接输出完整 JSON。\n"
                        "如果卡在“规划时不知道数字 / 该选哪个工具”上，按默认规则直接决策：\n"
                        "- 报告/Word 正文不需要在规划时写数字：用 conclusion_from 或 from_step；\n"
                        "- 不要在 render_report / export_document / write_file 之间反复比较，"
                        "选一个能产出交付物的即可；\n"
                        "- 口径/定义有歧义（平均单笔销售额、客单价）按默认：每行一笔，"
                        "对销售额取 mean，写进 assumptions，不要反复推演；\n"
                        "- 仍未确定就输出当前最优计划，不要继续推演。"
                    ),
                })
                continue
            if (on_delta is not None and "\ufffd" in raw
                    and not _clean_retry):
                # 有的网关会在流式 SSE 里把多字节汉字截成两半，SDK 解出来就是
                # U+FFFD。规划 JSON 里的查询词一旦变成“简�?”，搜索就会跑偏。
                # 这种情况改用非流式重取一次，拿完整的 UTF-8 文本。
                _clean_retry = True
                messages.append({"role": "assistant", "content": raw[:2000]})
                messages.append({
                    "role": "user",
                    "content": ("上一次输出里出现了乱码替换字符（�）。请重新输出"
                                "完整 JSON；中文必须是正常字符，不要用 � 代替。"),
                })
                on_delta = None
                continue
            try:
                return parse_json(raw)
            except Exception as e:
                last_err = e
                if self.last_finish_reason == "length":
                    # 截断的唯一正解是**放大预算重写**，不是让模型压缩内容。
                    # 让它"写精简点"等于用质量换长度：教案里被砍掉的往往是
                    # 具体步骤和坑，留下的反而是漂亮空话。
                    # 上限按网关实测（接受 32000）：再大只会报参数错误。
                    budget = min(int(budget * 2.0), 32000)
                    messages.append({"role": "assistant", "content": raw[:800]})
                    messages.append({
                        "role": "user",
                        "content": "上一次输出被长度上限截断了（JSON 不完整）。"
                        f"这次预算已放大到 {budget} tokens，请**把内容完整写出来**："
                        "该有的条目一条都不能少，只删掉重复的解释、空行和客套话。"
                        "仍然只输出一个 JSON 对象，不要 markdown 代码块。",
                    })
                    continue
                messages.append({"role": "assistant", "content": raw[:2000]})
                messages.append(
                    {
                        "role": "user",
                        "content": f"你上一次的输出不是合法 JSON（错误：{e}）。"
                        "请只输出一个 JSON 对象，不要 markdown 代码块、不要任何解释文字。",
                    }
                )
        if isinstance(last_err, LLMRepetition):
            raise LLMError(
                "模型在推理里连续复读，重试后仍未停止；这次没有生成完整计划。"
                "可以把任务拆小、换一个模型，或稍后再试。"
            )
        if self.last_finish_reason == "length":
            raise LLMError(
                f"模型输出连续被 max_tokens 截断（最后一次预算 {budget}），"
                "可在 .env 调大 PLAN_MAX_TOKENS，或把这次的任务拆小"
            )
        raise LLMError(f"模型连续 {retries + 1} 次没有返回合法 JSON：{last_err}")

    def _stream_call(self, messages: list[dict], on_delta, max_tokens: int,
                     timeout: float | None = None) -> str:
        """流式调用。

        DeepSeek 系模型会把推理过程放在 `reasoning_content` 里，普通模型没有这个字段
        —— 两种都照顾：有 reasoning_content 就标成 reason，否则正文内容也算"思考"，
        因为用户本来就只想看到"它在产出什么"。
        """
        client = self._client_or_raise()
        parts: list[str] = []
        g = self._guard()
        send = g.apply(messages) if g else messages

        def emit(kind: str, text: str) -> None:
            if not text:
                return
            if g:
                text = g.feed(kind, text)
                if not text:
                    return
            on_delta(kind, text)

        def run() -> str:
            parts.clear()
            reason_all = ""
            content_all = ""
            if g:
                g.reset_stream()      # 重试时不能带着上一次没吐完的半截占位符
            self.last_finish_reason = None
            kw = dict(
                model=self.cfg.model,
                messages=send,
                temperature=self.cfg.temperature,
                max_tokens=max_tokens,
                stream=True,
                timeout=self._timeout_arg(timeout),
            )
            if not self._usage_off:
                # 流式默认不返回 usage，要显式要。有的网关/老 SDK 不认这个参数，
                # 下面兜住：去掉它再发一次，用量拿不到也照常跑。
                kw["stream_options"] = {"include_usage": True}
            try:
                stream = client.chat.completions.create(**kw)
            except Exception:
                if self._usage_off or "stream_options" not in kw:
                    raise
                self._usage_off = True
                kw.pop("stream_options", None)
                stream = client.chat.completions.create(**kw)
            try:
                for chunk in stream:
                    u = getattr(chunk, "usage", None)
                    if u:
                        self._add_usage(u)
                    choices = getattr(chunk, "choices", None)
                    if not choices:
                        continue
                    if getattr(choices[0], "finish_reason", None):
                        self.last_finish_reason = choices[0].finish_reason
                    delta = choices[0].delta
                    reason = getattr(delta, "reasoning_content", None)
                    if reason:
                        reason_all += reason
                        hit = _repetition_sample(reason_all, kind="reason")
                        if hit:
                            raise LLMRepetition(hit)
                        emit("reason", reason)
                    text = getattr(delta, "content", None)
                    if text:
                        content_all += text
                        # 复读不一定在 reasoning_content 里：有些网关把整段
                        # 理由直接塞进 content，之前只查 reason 会一直漏。
                        hit = _repetition_sample(content_all, kind="content")
                        if hit:
                            raise LLMRepetition(hit)
                        parts.append(text)
                        emit("content", text)
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
            # 扣在缓冲里的尾巴（可能只是半个占位符）在这里补发
            if g:
                for kind in ("reason", "content"):
                    tail = g.flush(kind)
                    if tail:
                        on_delta(kind, tail)
                return g.restore("".join(parts))
            return "".join(parts)

        # 流式只在"一个字都没吐出来"时重试：已经吐了一半再接一遍，
        # 思考区会出现两段重复文字，比直接报错更让人困惑。
        for attempt in range(_RETRY_IF_EMPTY + 1):
            _force_fail(self.cfg)
            try:
                return run()
            except LLMRepetition:
                raise            # 交给 chat_json 换一句提示重试，不包装成普通调用失败
            except Exception as e:  # noqa: BLE001
                if isinstance(e, LLMAbort):
                    raise            # 用户中断：不能被包成"模型调用失败"
                kind, advice, retryable = _diagnose(e, self.cfg)
                will_retry = retryable and not parts and attempt < _RETRY_IF_EMPTY
                _log_failure(kind, e, self.cfg, attempt + 1, will_retry)
                if not will_retry:
                    raise LLMError(
                        f"调用大模型失败（{kind}）：{advice}"
                        f"｜原始错误：{type(e).__name__}: {_short(str(e), 200)}"
                    ) from e
                # 退避而不是等长重试：429/网关限流要的就是"越等越久"，
                # 固定 0.8 秒连打三次只会把限流窗口越拉越长。
                time.sleep(_RETRY_DELAY * (2 ** attempt))
        raise LLMError("调用大模型失败：流式重试后仍未成功")  # pragma: no cover

    def chat_tools(self, messages: list[dict], tools: list[dict],
                   max_tokens: int = 1200, timeout: float | None = None) -> Any:
        """一次带 `tools` 的调用，返回原始 message（可能带 `tool_calls`）。

        子智能体走这条路而不是 `chat_json`：见 `ToolRegistry.openai_tools` 的说明 ——
        让模型"选函数填参数"比"手写 JSON 计划"稳定得多。
        """
        client = self._client_or_raise()
        g = self._guard()
        send = g.apply(messages) if g else messages

        def call():
            return client.chat.completions.create(
                model=self.cfg.model,
                messages=send,
                tools=tools,
                tool_choice="auto",
                max_tokens=max_tokens,
                temperature=0,
                timeout=self._timeout_arg(timeout),
            )

        resp = self._request(call, retries=1)
        # usage 记账（2026-11-22 审查补）：子智能体全走这条路，漏了的话
        # spawn_task 烧掉的 token 在用量面板里永远是 0。
        if getattr(resp, "usage", None):
            self._add_usage(resp.usage)
        if not resp.choices:
            # 空 choices 是这套网关的**常态**（预算被思考吃光时不报错、直接返回空列表）。
            # 不挡的话这里抛 IndexError，绕过 _diagnose 的全部错误分类，
            # 子智能体那条链会把"模型额度用完了"显示成"程序自身的问题"。
            raise LLMError("模型返回了空结果（通常是推理把 max_tokens 用光了）")
        self.last_finish_reason = getattr(resp.choices[0], "finish_reason", None)
        msg = resp.choices[0].message
        if g:
            # 工具参数里也可能带着原文（模型把手机号写进文件名之类），一起还原
            if msg.content:
                msg.content = g.restore(msg.content)
            for tc in (getattr(msg, "tool_calls", None) or []):
                try:
                    tc.function.arguments = g.restore(tc.function.arguments or "")
                except Exception:  # noqa: BLE001 —— 只读对象就算了，别为还原失败炸掉
                    pass
        return msg

    def chat_with_messages(self, messages: list[dict], max_tokens: int = 2400,
                           timeout: float | None = None,
                           thinking: bool | None = None,
                           penalty: bool = False,
                           detect_repetition: bool = False) -> str:
        """`thinking=False` 要求网关关掉推理链。

        为什么要这个开关：这个模型对"起个标题"这种小活也会先想一两千 token，
        实测 48/200/1200 的预算全被思考吃掉、正文是空的（finish=length）。
        关掉之后同一条提示词 8 秒内直接出结果。
        不同网关认的参数不一样，这里用 vLLM / SGLang 系的写法
        （`chat_template_kwargs.enable_thinking`）—— 不认的网关会忽略它，
        顶多退回"慢但正确"，不会报错。
        """
        client = self._client_or_raise()
        extra: dict = {}
        if thinking is False:
            extra["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        g = self._guard()
        send = g.apply(messages) if g else messages
        resp = self._request(lambda: client.chat.completions.create(
            model=self.cfg.model,
            messages=send,
            temperature=self.cfg.temperature,
            max_tokens=max_tokens,
            **(self._penalty_kwargs() if penalty else {}),
            timeout=self._timeout_arg(timeout),
            **extra,
        ))
        if getattr(resp, "usage", None):
            self._add_usage(resp.usage)
        if not resp.choices:
            self.last_finish_reason = None
            return ""
        self.last_finish_reason = getattr(resp.choices[0], "finish_reason", None)
        text = resp.choices[0].message.content or ""
        text = g.restore(text) if g else text
        if detect_repetition:
            hit = _repetition_sample(text, kind="text")
            if hit:
                raise LLMRepetition(hit)
        return _collapse_repeats(text) if penalty else text
