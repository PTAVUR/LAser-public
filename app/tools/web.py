"""联网工具：网页搜索 + 抓取正文。

三条硬约束（都是有意为之，改代码时别放宽）：

1. **必须经过用户同意**。工具自己也会再查一次 `ctx.network_allowed`，
   就算有人绕过执行器的 consent gate 直接调 `registry.call`，也依然会被拒。
2. **只用标准库**。不引入 requests / bs4 / httpx —— 打包体积一米都不涨，
   而搜索引擎的 HTML 结构用正则足够解析。
3. **只读**。只发 GET（搜索 API 除外），不执行页面脚本、不跟随下载、
   响应体积封顶，也不允许访问本机 / 内网地址（防止被诱导去读 127.0.0.1 的服务）。

## 外部来源与许可

- **无第三方代码**：HTML 取正文、Bing 结果页解析、内网地址判定都是自写正则与
  标准库调用，没有引入 requests / bs4 / googlesearch 之类的库或片段。
- **搜索后端**：`cn.bing.com` / `www.bing.com` 的网页结果（HTML，非官方 API），
  以及可选的两个第三方检索 API —— Tavily（`api.tavily.com`）、博查（`api.bochaai.com`），
  由 `.env` 的 `SEARCH_PROVIDER` 选择，Key 由用户自备。
  前者的页面结构可能随时改，解析失败表现为「Bing 搜索失败」，不静默返回空。
- **合规**：只抓取一次、单次上限 2MB、不落盘、不做站点批量遍历；使用者需自行
  遵守目标站点的 robots 与服务条款。抓到的正文版权属于原站点。
"""
from __future__ import annotations

import gzip
import html as _html
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel, Field

from ..registry import Tool, ToolContext
from ..schemas import ToolResult

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
)
TIMEOUT = 15
MAX_BYTES = 2_000_000

_BLOCK_RE = re.compile(r"<(script|style|noscript|iframe|svg|template)\b[^>]*>.*?</\1>",
                       re.S | re.I)
_BOILER_RE = re.compile(
    r"<(nav|header|footer|aside|form|dialog|menu)\b[^>]*>.*?</\1>", re.S | re.I)
_MAIN_RE = re.compile(r"<(main|article)\b[^>]*>(.*?)</\1>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u00a0\u3000]+")
_BREAK_RE = re.compile(r"<(br|/p|/div|/li|/tr|/h[1-6]|/section|/article|/table)\b[^>]*>",
                       re.I)


# ─────────────────────────────────────────────────────────────
# 基础设施：HTTP + 文本抽取
# ─────────────────────────────────────────────────────────────
def _denied() -> ToolResult:
    return ToolResult(
        ok=False,
        error_code="NET_DENIED",
        error="用户没有允许联网访问，这一步被拒绝了。请先向用户说明要访问什么、征得同意后再试。",
    )


class _NetBlocked(ValueError):
    """被联网策略挡下（内网地址 / 非 http 协议）。

    单独一个类型是为了和"网络本身出问题"分开：前者是**我们**拒绝的，
    要回 NET_BLOCKED 让模型知道"换目标"没用；后者回 NET_ERROR，可以重试。
    """


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    """重定向也要过一遍内网检查。

    为什么必须做：`_check_public_url` 只校验用户给的那个地址，而 urllib 默认
    会**自动跟随 302**。一个公网页面把请求指到 `http://127.0.0.1:8802/api/settings`，
    本机的接口就被抓走了 —— 这是 SSRF 最经典的那条路，且在"让模型自己决定抓哪个
    链接"的场景里完全可能被诱导。
    """

    def __init__(self, allow_local: bool = False,
                 allow_fake_ip: bool = False) -> None:
        self.allow_local = allow_local
        self.allow_fake_ip = allow_fake_ip

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl, allow_local=self.allow_local,
                          allow_fake_ip=self.allow_fake_ip)
        return super().redirect_request(
            req, fp, code, msg, headers, _ascii_url(newurl))


_FAKE_IP_NETS = (ipaddress.ip_network("198.18.0.0/15"),)


def _is_fake_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip in net for net in _FAKE_IP_NETS)


def _proxy_enabled() -> bool:
    """系统/环境里有没有配置 HTTP(S) 代理（Clash 系统代理/环境变量）。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:  # noqa: BLE001
        return False
    return any(str(proxies.get(k) or "").strip()
               for k in ("http", "https", "all"))


def _classify(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """把解析结果分四档：public 可用 / fake 代理哨兵 / private 内网 / hard 绝对不行。"""
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return "hard"
    if _is_fake_ip(ip):
        return "fake"           # 198.18.0.0/15：Clash/Mihomo/sing-box fake-IP
    if ip.is_private:
        return "private"        # 10/8、172.16/12、192.168/16、fc00::/7，含 IPv6 特殊段
    if not ip.is_global:
        # CGNAT（100.64/10，Tailscale 也在这段）、文档段、保留段：都不是公网。
        return "hard"
    return "public"


def _ascii_url(url: str) -> str:
    """把含中文/非 ASCII 的 URL 转成 http.client 能发送的 ASCII 形式。

    只编码 path/query/fragment，主机名走 IDNA；已有的 %XX 保留，避免二次编码。
    """
    raw = str(url or "").strip()
    if not raw:
        return raw
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname or ""
        if host:
            try:
                ascii_host = host.encode("idna").decode("ascii")
            except (UnicodeError, ValueError):
                ascii_host = host
            if ":" in ascii_host and not ascii_host.startswith("["):
                ascii_host = f"[{ascii_host}]"
            try:
                port = parts.port
            except ValueError:
                port = None
            userinfo = ""
            if parts.username is not None:
                userinfo = urllib.parse.quote(parts.username, safe="")
                if parts.password is not None:
                    userinfo += ":" + urllib.parse.quote(parts.password, safe="")
                userinfo += "@"
            netloc = userinfo + ascii_host + (f":{port}" if port else "")
        else:
            netloc = parts.netloc
        path = urllib.parse.quote(
            parts.path, safe="/:@!$&'()*+,;=-._~%")
        query = urllib.parse.quote(
            parts.query, safe="=&?/:;+,%@!$'()*[]-._~")
        fragment = urllib.parse.quote(
            parts.fragment, safe="=&?/:;+,%@!$'()*[]-._~")
        return urllib.parse.urlunsplit(
            (parts.scheme, netloc, path, query, fragment))
    except Exception:  # noqa: BLE001
        return raw


def _check_public_url(url: str, allow_local: bool = False,
                      allow_fake_ip: bool = False) -> None:
    """只允许 http/https，且不能指向本机或内网。

    **任何一个解析结果是内网/保留地址就拒绝**（除非 NET_ALLOW_LOCAL=1）。
    以前"只要有一个公网地址就放行"是为了照顾 split-horizon DNS，但那也给了
    攻击者一个混合解析（公网 + 127.0.0.1）绕过守卫的机会；安全优先。
    """
    url = _ascii_url(url)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise _NetBlocked(f"只支持 http/https，收到的是 {parsed.scheme or '空'}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise _NetBlocked("URL 里没有主机名")

    if host.lower() in ("localhost", "localhost.localdomain"):
        raise _NetBlocked("不允许访问本机地址")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise _NetBlocked(f"域名解析失败：{host}（{e}）") from e

    verdicts: dict[str, list[str]] = {"public": [], "fake": [],
                                      "private": [], "hard": []}
    for info in infos:
        ip_str = info[4][0].split("%")[0]
        ip = ipaddress.ip_address(ip_str)
        bucket = verdicts[_classify(ip)]
        if ip_str not in bucket:
            bucket.append(ip_str)

    if verdicts["hard"]:
        raise _NetBlocked(
            f"{host} 解析到本机/保留地址 {verdicts['hard'][0]}，已拒绝"
        )
    if verdicts["fake"] and not (allow_local or allow_fake_ip):
        raise _NetBlocked(
            f"{host} 解析到代理 fake-IP {verdicts['fake'][0]}（Clash/Mihomo/"
            "sing-box 常见）。开启系统代理后在 .env 设 NET_ALLOW_PROXY=1，"
            "或直接设 NET_ALLOW_LOCAL=1。"
        )
    if verdicts["private"]:
        if allow_local:
            return
        raise _NetBlocked(
            f"{host} 只解析到内网地址 {verdicts['private'][0]}（校园网/公司内网常见）。"
            "确实要访问的话，在 .env 里加一行 NET_ALLOW_LOCAL=1 再重启。"
        )
    if verdicts["public"] or (verdicts["fake"] and (allow_local or allow_fake_ip)):
        return
    raise _NetBlocked(f"{host} 没有可用的公网地址，已拒绝")


def _explain_net_error(e: Exception, url: str = "") -> str:
    """把 urllib 的错误翻译成用户能看懂的一句话。

    默认的 "HTTP Error 412: Precondition Failed" 对用户毫无意义 ——
    真相是"这个站点开了反爬，换一个来源"，这类话必须写在错误里，
    否则模型只会原样重试，用户只会看到一串英文。
    """
    host = (urllib.parse.urlsplit(_ascii_url(url)).hostname or "").lower()
    if isinstance(e, urllib.error.HTTPError):
        code = e.code
        if code in (401, 403):
            if host.endswith("baike.baidu.com"):
                return ("百度百科启用了反爬 WAF（HTTP 403），脚本抓取会被拒；"
                        "换搜索摘要、官网或其它来源，不要重试同一链接")
            if host.endswith("zh.wikipedia.org"):
                return ("维基百科拒绝脚本访问（HTTP 403/429），"
                        "换官方 API、其它语言站点或搜索摘要")
            return f"对方站点拒绝访问（HTTP {code}），可能需要登录或有反爬限制，换个来源试试"
        if code == 412:
            return "对方站点要求浏览器环境（HTTP 412），多为反爬/WAF，换一个来源试试"
        if code == 404:
            return "页面不存在（HTTP 404），检查网址是否写错"
        if code == 429:
            if host.endswith("zh.wikipedia.org"):
                return "维基百科反爬限流（HTTP 429），稍后再试或换其它来源"
            return "被对方站点限流（HTTP 429），稍后再试或换来源"
        if code >= 500:
            return f"对方站点服务异常（HTTP {code}）"
        return f"对方返回 HTTP {code}"
    if isinstance(e, urllib.error.URLError):
        text = str(getattr(e, "reason", e))
        low = text.lower()
        if "timed out" in low or "timeout" in low:
            return "连接超时（网络不通，或目标站点被拦截）"
        if "handshake" in low:
            return "TLS 握手失败（连接被中断，常见于访问被屏蔽的站点）"
        if "getaddrinfo" in low or "name or service not known" in low:
            return "域名解析失败"
        return f"网络不可达：{text}"
    return f"{type(e).__name__}: {e}"


_CACHE_TTL = 300
_CACHE_MAX = 40
_CACHE: dict[str, tuple[float, tuple[str, str, str]]] = {}
_CACHE_LOCK = threading.Lock()
_WEB_LIST_LOCK = threading.Lock()


def _cache_get(key: str):
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] <= _CACHE_TTL:
            return hit[1]
        if hit:
            _CACHE.pop(key, None)
    return None


def _cache_put(key: str, value: tuple[str, str, str]) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            oldest = min(_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _CACHE.pop(oldest, None)
        _CACHE[key] = (time.monotonic(), value)


def _retryable_net_error(e: Exception) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500 or e.code in (408, 425)
    text = str(e).lower()
    return isinstance(e, (TimeoutError, socket.timeout, ConnectionError)) or any(
        k in text for k in ("timed out", "timeout", "temporarily unavailable",
                            "connection reset", "connection aborted",
                            "remote end closed"))


def _http_get(url: str, timeout: int = TIMEOUT, max_bytes: int = MAX_BYTES,
              allow_local: bool = False,
              allow_fake_ip: bool = False) -> tuple[str, str, str]:
    """返回（最终 URL, content-type, 解码后的文本）。

    HTTP 先行：URL 归一化 → 安全校验 → 5 分钟缓存 → 临时错误重试一次。
    403/404/429 不重试，直接交给上层换来源或浏览器兜底。
    """
    url = _ascii_url(url)
    _check_public_url(url, allow_local=allow_local,
                      allow_fake_ip=allow_fake_ip)
    key = f"{url}|{timeout}|{max_bytes}|{int(allow_local)}|{int(allow_fake_ip)}"
    cached = _cache_get(key)
    if cached is not None:
        return cached

    last: Exception | None = None
    for attempt in (1, 2):
        try:
            value = _http_get_once(url, timeout=timeout, max_bytes=max_bytes,
                                   allow_local=allow_local,
                                   allow_fake_ip=allow_fake_ip)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 2 or not _retryable_net_error(e):
                raise
            time.sleep(0.35 * attempt)
        else:
            _cache_put(key, value)
            return value
    raise last or RuntimeError("下载失败")


def _decode_body(raw: bytes, encoding: str, max_bytes: int) -> bytes:
    """带输出上限的解压；坏压缩流明确失败，不把二进制当正文。"""
    low = str(encoding or "").lower()
    if "gzip" in low:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
            return f.read(max_bytes + 1)[:max_bytes]
    if "deflate" in low:
        for wbits in (15 + 32, 15, -15):
            try:
                obj = zlib.decompressobj(wbits)
                out = obj.decompress(raw, max_bytes + 1)
                return out[:max_bytes]
            except zlib.error:
                continue
        raise ValueError("deflate 内容损坏")
    return raw[:max_bytes]


def _http_get_once(url: str, timeout: int = TIMEOUT, max_bytes: int = MAX_BYTES,
                   allow_local: bool = False,
                   allow_fake_ip: bool = False) -> tuple[str, str, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Cache-Control": "no-cache",
        },
    )
    # 用带守卫的 opener，而不是裸 urlopen：后者跟 302 时不会回来问我们一句
    opener = urllib.request.build_opener(
        _GuardedRedirect(allow_local, allow_fake_ip))
    with opener.open(req, timeout=timeout) as r:
        ctype = r.headers.get("Content-Type", "") or ""
        encoding = (r.headers.get("Content-Encoding") or "").lower()
        raw = r.read(max_bytes)
        charset = r.headers.get_content_charset()
        final = r.geturl() or url
    raw = _decode_body(raw, encoding, max_bytes)
    if not charset:
        m = re.search(rb'charset=["\']?([\w-]+)', raw[:2048], re.I)
        charset = m.group(1).decode("ascii", "ignore") if m else ""
    for enc in (charset, "utf-8", "gbk", "latin-1"):
        if not enc:
            continue
        try:
            return final, ctype, raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return final, ctype, raw.decode("utf-8", "ignore")


def html_to_text(page: str) -> str:
    """正文抽取：去脚本/导航/页脚，优先 article/main，保留标题与表格行。"""
    s = _BLOCK_RE.sub(" ", page)
    s = _BOILER_RE.sub(" ", s)
    # 有 article/main 时只取最长那段正文；没有就退回整页。
    best = ""
    for m in _MAIN_RE.finditer(s):
        chunk = m.group(2)
        if len(chunk) > len(best):
            best = chunk
    if len(best) >= 500:
        s = best
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(
        r"<h([1-6])\b[^>]*>(.*?)</h\1>",
        lambda m: "\n" + "#" * int(m.group(1)) + " " + m.group(2) + "\n",
        s, flags=re.S | re.I)
    s = re.sub(r"</td>", "\t", s, flags=re.I)
    s = _BREAK_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = _html.unescape(s)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in s.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ─────────────────────────────────────────────────────────────
# 搜索后端
# ─────────────────────────────────────────────────────────────
_H2_A_RE = re.compile(
    r"<h2[^>]*>\s*<a[^>]*href=\"(https?://[^\"]+)\"[^>]*>(.*?)</a>", re.S | re.I
)
_P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S | re.I)


def _parse_bing(page: str, limit: int) -> list[dict]:
    """从 Bing 结果页抓标题 / 链接 / 摘要。

    不按 <li class="b_algo"> 切块：bing 的块里可能再嵌 <li>，非贪婪匹配会把块切碎。
    直接用「h2 里的标题链接」当锚点，再去它后面找最近的一段 <p> 当摘要，稳得多。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for m in _H2_A_RE.finditer(page):
        url, raw_title = _html.unescape(m.group(1)), m.group(2)
        if "bing.com" in url or "microsofttranslator" in url:
            continue
        title = html_to_text(raw_title).replace("\n", " ").strip()
        if not title or url in seen:
            continue
        seen.add(url)
        tail = page[m.end(): m.end() + 3000]
        pm = _P_RE.search(tail)
        snippet = html_to_text(pm.group(1)).replace("\n", " ").strip() if pm else ""
        out.append({"title": title[:160], "url": url, "snippet": snippet[:400]})
        if len(out) >= limit:
            break
    return out


def _parse_bing_rss(page: str, limit: int) -> list[dict]:
    """Bing RSS：比结果页 HTML 稳定，免 Key 的首选。"""
    out: list[dict] = []
    try:
        root = ET.fromstring(str(page or ""))
    except ET.ParseError:
        return []
    channel = root.find("channel")
    if channel is None:
        return []
    for item in channel.findall("item"):
        title = html_to_text(item.findtext("title") or "").replace("\n", " ").strip()
        url = _html.unescape((item.findtext("link") or "").strip())
        desc = html_to_text(item.findtext("description") or "").replace("\n", " ").strip()
        if not title or not url or "bing.com" in url or "microsofttranslator" in url:
            continue
        out.append({"title": title[:160], "url": url,
                    "snippet": desc[:400]})
        if len(out) >= limit:
            break
    return out


def _search_bing(query: str, limit: int,
                 allow_fake_ip: bool = True) -> tuple[list[dict], str]:
    q = urllib.parse.quote_plus(query)
    last: Exception | None = None
    bases = ("https://cn.bing.com/search", "https://www.bing.com/search")
    # 1) RSS 优先：结构稳定，不受 b_algo 样式改动影响。
    for base in bases:
        try:
            _, _, page = _http_get(
                base + "?format=rss&q=" + q + "&setlang=zh-CN&ensearch=0",
                timeout=12, allow_fake_ip=allow_fake_ip)
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        results = _parse_bing_rss(page, limit)
        if results:
            return results, "bing-rss"
    # 2) HTML 结果页兜底。
    for base in bases:
        try:
            _, _, page = _http_get(base + "?q=" + q + "&setlang=zh-CN&ensearch=0",
                                   timeout=12, allow_fake_ip=allow_fake_ip)
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        results = _parse_bing(page, limit)
        if results:
            return results, "bing"
    if last:
        raise RuntimeError(f"Bing 搜索失败：{type(last).__name__}: {last}")
    return [], "bing"


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 20) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", **headers}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(MAX_BYTES).decode("utf-8", "ignore"))


def _search_tavily(query: str, limit: int, key: str) -> tuple[list[dict], str]:
    data = _post_json(
        "https://api.tavily.com/search",
        {"api_key": key, "query": query, "max_results": limit,
         "search_depth": "basic", "include_answer": False},
        {},
    )
    results = [
        {"title": (x.get("title") or "")[:160], "url": x.get("url", ""),
         "snippet": (x.get("content") or "")[:400]}
        for x in (data.get("results") or [])
    ]
    return results, "tavily"


def _search_bocha(query: str, limit: int, key: str) -> tuple[list[dict], str]:
    data = _post_json(
        "https://api.bochaai.com/v1/web-search",
        {"query": query, "count": limit, "summary": True},
        {"Authorization": f"Bearer {key}"},
    )
    pages = ((data.get("data") or {}).get("webPages") or {}).get("value") or []
    results = [
        {"title": (x.get("name") or "")[:160], "url": x.get("url", ""),
         "snippet": (x.get("snippet") or x.get("summary") or "")[:400]}
        for x in pages
    ]
    return results, "bocha"


def search_web(query: str, limit: int, cfg) -> tuple[list[dict], str]:
    """按配置选后端：显式指定 > 有 Key 的付费 API > Bing 页面解析（免 Key）。"""
    provider = (getattr(cfg, "search_provider", "") or "").strip().lower()
    key = (getattr(cfg, "search_key", "") or "").strip()
    if provider not in ("tavily", "bocha", "bing", ""):
        provider = ""
    # （2026-11-22 审查）这里原来还有一行
    #   provider = "tavily" if key and getattr(cfg,"search_provider","")=="tavily" else ""
    # 可证明是死代码：能走到它时 provider 必为空串，而它比较的又是**未 lower**
    # 的原始值 —— 原始值真是 "tavily" 的话上面第 318 行早就是非空了。
    # 真实意图由下面两行完整表达：有 Key 用 tavily，没 Key 用 bing。
    if not provider:
        if key:
            provider = "tavily"
        else:
            provider = "bing"

    allow_fake = bool(getattr(cfg, "net_allow_proxy", True)
                      or getattr(cfg, "net_allow_local", False))
    if provider == "tavily" and key:
        try:
            return _search_tavily(query, limit, key)
        except Exception:  # noqa: BLE001
            return _search_bing(query, limit, allow_fake_ip=allow_fake)
    if provider == "bocha" and key:
        try:
            return _search_bocha(query, limit, key)
        except Exception:  # noqa: BLE001
            return _search_bing(query, limit, allow_fake_ip=allow_fake)
    return _search_bing(query, limit, allow_fake_ip=allow_fake)


# ─────────────────────────────────────────────────────────────
# 工具定义
# ─────────────────────────────────────────────────────────────
class WebSearchArgs(BaseModel):
    query: str = Field(description="搜索关键词，用自然语言写清楚要查什么")
    max_results: int = Field(default=5, description="返回多少条结果，1-10")


_SEARCH_STOP_TERMS = {
    "介绍", "介绍一下", "简介", "概况", "资料", "信息", "特色", "排名",
    "校史", "学科", "校区", "怎么样", "是什么", "有哪些", "如何", "怎么",
}


def _core_query_term(terms: list[str]) -> str:
    """挑最像“实体名”的词：排除泛化词和纯数字，取最长。"""
    candidates = [
        x for x in terms
        if x not in _SEARCH_STOP_TERMS and not x.isdigit()
    ]
    return max(candidates or terms, key=len) if terms else ""


def _results_match(results: list[dict], terms: list[str]) -> bool:
    """结果里至少出现一个查询词，避免把“浙江省”当成“浙江师范大学”。"""
    blob = " ".join(
        f"{r.get('title', '')} {r.get('snippet', '')} {r.get('url', '')}"
        for r in results
    )
    return any(term and term in blob for term in terms)


def _web_search(ctx: ToolContext, query: str, max_results: int = 5) -> ToolResult:
    if not ctx.network_allowed:
        return _denied()
    query = (query or "").strip()
    if not query:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="搜索关键词不能为空")
    limit = max(1, min(int(max_results or 5), 10))

    try:
        results, engine = search_web(query, limit, ctx.cfg)
    except Exception as e:  # noqa: BLE001  网络不可用要给出可读原因，不能崩主循环
        return ToolResult(
            ok=False,
            error_code="NET_ERROR",
            error=f"搜索失败（{type(e).__name__}）：{e}。可以换个关键词或直接抓已知网址。",
        )

    notes: list[str] = []
    terms = [x for x in re.split(r"[\s,，;；、]+", query) if len(x) >= 2]
    effective_query = query
    # 只看“核心实体词”，不能因为“独具特色”里出现了“特色”就判定
    # “北京大学 简介 校史 特色”的搜索结果相关 —— 这是上次北大 PPT
    # 把北京旅游攻略当成正文的直接原因。
    core = _core_query_term(terms)
    if core and (not results or not _results_match(results, [core])):
        if core != query:
            try:
                alt_results, alt_engine = search_web(core, limit, ctx.cfg)
            except Exception:  # noqa: BLE001
                alt_results = []
            if alt_results and _results_match(alt_results, [core]):
                results, engine = alt_results, alt_engine
                effective_query = core
                notes.append(f"原查询「{query}」的结果里没有「{core}」，已改用实体名重搜")
        if results and not _results_match(results, [core]):
            notes.append(f"搜索结果里没有出现核心实体「{core}」，建议先搜实体名/官网")

    if not results:
        return ToolResult(
            ok=True,
            data={"query": query, "engine": engine, "results": [],
                  "effective_query": effective_query},
            summary=f"{engine} 没有返回结果：{effective_query}",
            warnings=["搜索结果为 0 条，可能关键词太窄或搜索引擎临时限流"],
            notes=notes,
        )

    with _WEB_LIST_LOCK:
        for r in results:
            ctx.web_notes.append(
                f"[{engine}] {r['title']}\n{r['url']}\n{r['snippet']}")
        # 记下候选网址：摘要不够用时，执行器会打开原文再答一次
        for r in results:
            if r.get("url") and r["url"] not in ctx.web_urls:
                ctx.web_urls.append(r["url"])

    heads = "；".join(f"{r['title'][:36]}" for r in results[:3])
    return ToolResult(
        ok=True,
        data={"query": query, "engine": engine, "results": results,
              "effective_query": effective_query},
        summary=f"{engine} 搜到 {len(results)} 条：{heads}",
        notes=notes,
    )


_TEMPLATE_URL_RE = re.compile(r"\{\{.*?\}\}|\{\s*s\d+", re.I)


def _is_placeholder_url(url: str) -> bool:
    """模型把参数写成 `{{s3...}}` / `{s3.url}`，不是真链接。"""
    return bool(_TEMPLATE_URL_RE.search(str(url or "")))


def _site_adapter(url: str) -> dict | None:
    """对已知站点改用官方/结构化入口，减少 HTML 解析和反爬失败。"""
    try:
        parsed = urllib.parse.urlsplit(_ascii_url(url))
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    # GitHub blob 页面 → raw 纯文本，避免整页 HTML。
    if host == "github.com" and "/blob/" in path:
        raw_path = path.replace("/blob/", "/", 1)
        return {"kind": "github-raw", "url": "https://raw.githubusercontent.com" + raw_path}
    # 维基百科 → 官方 extract API；当前代理 IP 被限流时再回退原页面。
    if host.endswith(".wikipedia.org") and "/wiki/" in path:
        title = urllib.parse.unquote(path.split("/wiki/", 1)[1])
        api = (f"https://{host}/w/api.php?action=query&prop=extracts"
               "&explaintext=1&format=json&redirects=1&titles=")
        return {"kind": "wikipedia-api", "url": api + urllib.parse.quote(title),
                "title": title}
    return None


def _wiki_extract(page: str) -> str:
    try:
        data = json.loads(page)
    except ValueError:
        return ""
    pages = ((data.get("query") or {}).get("pages") or {})
    for item in pages.values():
        if isinstance(item, dict) and item.get("extract"):
            return str(item["extract"])
    return ""


_SKIP_DIRECT_HOSTS = {"baike.baidu.com"}
_NO_BROWSER_HOSTS = {"baike.baidu.com", "zh.wikipedia.org"}


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(_ascii_url(url)).hostname or "").lower()
    except ValueError:
        return ""


def _norm_url(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(_ascii_url(url))
        path = p.path.rstrip("/") or "/"
        host = (p.hostname or "").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = p.port
        except ValueError:
            port = None
        netloc = host + (f":{port}" if port else "")
        return urllib.parse.urlunsplit(
            (p.scheme.lower(), netloc, path, p.query, ""))
    except Exception:  # noqa: BLE001
        return str(url or "").strip()


def _find_search_snippet(ctx: ToolContext, url: str) -> tuple[str, str]:
    """从本轮 web_search 的 notes 里找同一 URL 的摘要，作为抓取失败的降级。"""
    target = _norm_url(url)
    for note in list(getattr(ctx, "web_notes", []) or []):
        text = str(note or "")
        if not text.startswith("[") or text.startswith(("[网页]", "[摘要]")):
            continue
        lines = text.splitlines()
        if len(lines) < 2:
            continue
        if _norm_url(lines[1]) != target:
            continue
        title = re.sub(r"^\[[^\]]+\]\s*", "", lines[0]).strip()
        snippet = "\n".join(lines[2:]).strip()
        if snippet:
            return title, snippet
    return "", ""


def _degraded_result(url: str, reason: str, snippet: str = "",
                    title: str = "") -> ToolResult:
    """来源不可达时的软失败：能回退摘要就回退，绝不把 403 变成任务失败。"""
    body = snippet.strip()
    if body:
        return ToolResult(
            ok=True,
            data={"url": url, "text": body, "chars": len(body),
                  "mode": "snippet", "degraded": True, "title": title},
            summary=f"原页不可达，已改用搜索摘要：{title or _host_of(url)}",
            warnings=[reason, "原页没有拿到全文，结论请以搜索摘要/其它来源为准"],
        )
    return ToolResult(
        ok=True,
        data={"url": url, "text": "", "chars": 0,
              "mode": "unavailable", "degraded": True,
              "unavailable": True},
        summary=f"原页不可达，且没有搜索摘要：{_host_of(url)}",
        warnings=[reason, "这个来源先跳过；换官网/其它来源，不要重试同一链接"],
    )


class FetchUrlArgs(BaseModel):
    url: str = Field(
        description="要抓取的网页地址，必须是完整的 http/https URL；"
                    "不要写 {{s3...}}、'另一权威页 URL' 这类占位符"
    )
    max_chars: int = Field(default=4000, description="返回正文的最大字数，500-12000")
    save: bool = Field(
        default=False, description="是否把正文另存为 output/web/ 下的 md 文件，便于引用"
    )
    browser: bool = Field(
        default=False,
        description="HTTP 抓不到/页面需要 JS 时才用本机 Edge/Chrome 渲染；默认关闭"
    )


def _content_text(page: str, ctype: str, adapter_kind: str = "") -> tuple[str, str]:
    """按 Content-Type / 站点适配器决定怎么把响应变成正文。"""
    low = str(ctype or "").lower()
    if adapter_kind == "wikipedia-api":
        extracted = _wiki_extract(page)
        if extracted:
            return extracted, "wikipedia-api"
    if "json" in low:
        return str(page or "").strip(), "json"
    if "pdf" in low:
        return "", "pdf"
    if "html" in low or "xhtml" in low:
        return html_to_text(page), "html"
    if "xml" in low or "rss" in low:
        return str(page or "").strip(), "xml"
    if low.startswith("text/") or "plain" in low:
        return str(page or "").strip(), "text"
    return "", "unknown"


def _find_browser() -> str:
    try:
        from ..ppt.html_deck import find_edge

        edge = find_edge()
        if edge:
            return edge
    except Exception:  # noqa: BLE001
        pass
    for path in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"):
        import os

        if os.path.isfile(path):
            return path
    return ""


def _browser_fetch(url: str, timeout: int = 40) -> tuple[str, str, str]:
    """失败升级：用本机 Edge/Chrome 的 --dump-dom 抓取一次。

    浏览器会执行页面 JS，所以把 DNS 限制到目标主机的已验证公网 IP，
    其它主机（localhost/内网/元数据/第三方跟踪）一律解析失败。
    """
    browser = _find_browser()
    if not browser:
        raise RuntimeError("本机没有 Edge/Chrome，无法启用浏览器抓取")
    host = _host_of(url)
    target_ip = ""
    target_kind = ""
    try:
        for info in socket.getaddrinfo(host, None):
            ip_str = info[4][0].split("%")[0]
            kind = _classify(ipaddress.ip_address(ip_str))
            if kind == "public":
                target_ip, target_kind = ip_str, kind
                break
            if kind == "fake" and not target_ip:
                target_ip, target_kind = ip_str, kind
    except Exception:  # noqa: BLE001
        target_ip = ""
    if host and target_ip and target_kind == "public":
        resolver = f"MAP {host} {target_ip}, MAP * ~NOTFOUND"
    else:
        resolver = ("MAP localhost ~NOTFOUND, MAP 127.0.0.1 ~NOTFOUND, "
                    "MAP 169.254.169.254 ~NOTFOUND")
    with tempfile.TemporaryDirectory(prefix="laser-web-browser-") as td:
        profile = tempfile.mkdtemp(prefix="profile-", dir=td)
        cmd = [
            browser, "--headless=new", "--disable-gpu",
            "--no-first-run", "--disable-extensions",
            "--disable-background-networking", "--hide-scrollbars",
            "--run-all-compositor-stages-before-draw",
            "--virtual-time-budget=8000",
            f"--host-resolver-rules={resolver}",
            f"--user-data-dir={profile}", "--dump-dom", _ascii_url(url),
        ]
        try:
            from ..childenv import clean_env

            proxy = {k: v for k, v in os.environ.items()
                     if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                      "NO_PROXY", "http_proxy", "https_proxy",
                                      "all_proxy", "no_proxy")}
            env = clean_env(proxy)
        except Exception:  # noqa: BLE001
            env = None
        try:
            cp = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("浏览器抓取超时（40 秒）") from e
        dom = str(cp.stdout or "")
        if len(dom) < 200:
            raise RuntimeError(
                "浏览器没有返回有效 DOM（可能需要登录/验证码，或站点直接拦截）")
        return _ascii_url(url), "text/html; browser", dom


def _fetch_url(ctx: ToolContext, url: str, max_chars: int = 4000,
               save: bool = False, browser: bool = False) -> ToolResult:
    if not ctx.network_allowed:
        return _denied()
    if save and not getattr(ctx, "allow_write", True):
        return ToolResult(
            ok=False, error_code="REMOTE_WRITE_DENIED",
            error="远程运行没有写入租约，不能把网页保存到 output/。"
                  "请先在电脑「设置 → 远程」开启 30 分钟临时写入。")
    url = (url or "").strip()
    if not url:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error="fetch_url 缺少真实 URL：请从 web_search 结果里选一个完整链接，"
                  "不要留空或写“另一权威页 URL”这类描述。")
    if _is_placeholder_url(url):
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error=f"fetch_url 的 url 是模板占位符（{url[:40]}），不是真实链接。"
                  "请把 {{s3...}} 换成搜索结果里的具体 http/https 地址；"
                  "没有合适链接就跳过抓取，用已有摘要写作。")
    if getattr(ctx, "cancelled", lambda: False)():
        return ToolResult(ok=False, error_code="USER_CANCELLED",
                          error="用户已停止，取消抓取")
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError:
        scheme = ""
    if not scheme:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error=f"fetch_url 的 url 不是完整地址（{url[:60]}），"
                  "必须以 http:// 或 https:// 开头。")
    limit = max(500, min(int(max_chars or 4000), 12000))
    allow_local = bool(getattr(ctx.cfg, "net_allow_local", False))
    allow_fake = (allow_local
                  or bool(getattr(ctx.cfg, "net_allow_proxy", True)))
    try:
        _check_public_url(url, allow_local=allow_local,
                          allow_fake_ip=allow_fake)
    except ValueError as e:
        # 内网 / 非 http 协议：这是被策略挡下的，不是网络故障，错误码要分开
        return ToolResult(ok=False, error_code="NET_BLOCKED", error=f"拒绝访问：{e}")

    host = _host_of(url)
    if host in _SKIP_DIRECT_HOSTS:
        title, snippet = _find_search_snippet(ctx, url)
        return _degraded_result(
            url, f"{host} 对脚本抓取有反爬限制，已跳过原页", snippet, title)

    adapter = _site_adapter(url)
    request_url = adapter["url"] if adapter else url
    mode = "http"
    last: Exception | None = None
    page = None
    ctype = ""
    final = url
    try:
        final, ctype, page = _http_get(request_url, allow_local=allow_local,
                                       allow_fake_ip=allow_fake)
    except Exception as e:  # noqa: BLE001
        last = e
        # 官方/结构化入口失败时回退原页面，再决定是否升级浏览器。
        if adapter and request_url != url:
            try:
                final, ctype, page = _http_get(url, allow_local=allow_local,
                                               allow_fake_ip=allow_fake)
                adapter = None
            except Exception as e2:  # noqa: BLE001
                last = e2
    auth_block = (isinstance(last, urllib.error.HTTPError)
                  and last.code in (401, 403, 429))
    if (page is None and browser and host not in _NO_BROWSER_HOSTS
            and not auth_block):
        try:
            final, ctype, page = _browser_fetch(url)
            mode = "browser"
        except Exception as e:  # noqa: BLE001
            last = e
    if page is None:
        reason = _explain_net_error(last or RuntimeError("没有返回内容"), url)
        title, snippet = _find_search_snippet(ctx, url)
        return _degraded_result(url, reason, snippet, title)

    text, kind = _content_text(page, ctype, adapter["kind"] if adapter else "")
    if kind == "pdf":
        title, snippet = _find_search_snippet(ctx, url)
        if snippet:
            return _degraded_result(
                url, "该地址是 PDF，未直接解析，已改用搜索摘要", snippet, title)
        return ToolResult(
            ok=False, error_code="UNSUPPORTED",
            error="该地址是 PDF，fetch_url 目前只抓 HTML/文本/JSON/XML；"
                  "请换一个网页来源，或先用下载/文档工具处理 PDF。")
    if kind == "unknown":
        return ToolResult(
            ok=False, error_code="UNSUPPORTED",
            error=f"该地址不是可识别文本/网页（Content-Type: {ctype or '未知'}），"
                  "已拒绝把二进制内容当正文。")

    # HTTP 拿到但正文过短：多半是 SPA/反爬；显式 browser=true 时再升级一次。
    if (browser and kind == "html" and len(text) < 300
            and host not in _NO_BROWSER_HOSTS and host not in _SKIP_DIRECT_HOSTS):
        try:
            bfinal, bctype, bpage = _browser_fetch(url)
            btext = html_to_text(bpage)
            if len(btext) > len(text):
                final, ctype, page, text = bfinal, bctype, bpage, btext
                mode = "browser"
                kind = _content_text(page, ctype, "")[1]
        except Exception:  # noqa: BLE001
            pass

    clipped = len(text) > limit
    body = text[:limit]

    artifacts: list[str] = []
    if save and body:
        import hashlib

        slug = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()[:8]
        name = ctx.sandbox.safe_name(
            (urllib.parse.urlparse(url).netloc or "page") + "-" + slug)
        out = ctx.artifacts_dir / "web" / f"{name[:60]}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"# {final}\n\n{body}\n", encoding="utf-8")
        artifacts.append(ctx.sandbox.rel(out))

    with _WEB_LIST_LOCK:
        ctx.web_notes.append(f"[网页] {final}\n{body[:2000]}")

    warnings: list[str] = []
    if len(body) < 200:
        warnings.append("正文很短，可能是需要 JS 渲染的页面或反爬拦截；"
                        "可设 browser=true 再试，或直接换来源")
    if mode == "browser":
        warnings.append("HTTP 抓取失败/过短，已用本机浏览器兜底")
        warnings.append("浏览器模式会执行页面 JS；仅用于可信公开页面，不要用它访问登录/支付/内网")
    return ToolResult(
        ok=True,
        data={"url": url, "final_url": final, "request_url": request_url,
              "chars": len(text), "truncated": clipped, "text": body,
              "mode": mode, "kind": kind,
              "degraded": len(body) < 200 or mode == "browser"},
        summary=f"抓取 {urllib.parse.urlparse(url).netloc}：正文 {len(text)} 字"
                + ("（浏览器渲染）" if mode == "browser" else "")
                + ("（已截断）" if clipped else ""),
        warnings=warnings,
        artifacts=artifacts,
    )


class FetchUrlsArgs(BaseModel):
    urls: list[str] | str = Field(
        description="一次抓取 2-5 个候选页，必须是完整 http/https URL；"
                    "也可以是换行/逗号分隔的字符串"
    )
    max_chars: int = Field(default=3000, description="每个网页返回正文的最大字数")
    browser: bool = Field(
        default=False,
        description="HTTP 抓不到/需要 JS 时用本机 Edge/Chrome 兜底"
    )


def _fetch_urls(ctx: ToolContext, urls: list[str] | str, max_chars: int = 3000,
                browser: bool = False) -> ToolResult:
    if not ctx.network_allowed:
        return _denied()
    if isinstance(urls, str):
        urls = re.split(r"[\n,，;；]+", urls)
    cleaned = []
    seen: set[str] = set()
    for raw in urls or []:
        u = str(raw or "").strip()
        key = _norm_url(u)
        if u and key not in seen:
            seen.add(key)
            cleaned.append(u)
        if len(cleaned) >= 5:
            break
    if not cleaned:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="fetch_urls 至少给 1 个 URL")
    limit = max(500, min(int(max_chars or 3000), 8000))

    def one(u: str):
        if getattr(ctx, "cancelled", lambda: False)():
            return u, ToolResult(ok=False, error_code="USER_CANCELLED",
                                 error="用户已停止，取消批量抓取")
        return u, _fetch_url(ctx, u, max_chars=limit, save=False,
                             browser=browser)

    with ThreadPoolExecutor(max_workers=1 if browser else min(3, len(cleaned))) as pool:
        results = list(pool.map(one, cleaned))

    rows: list[dict] = []
    success = 0
    soft = 0
    warnings: list[str] = []
    for u, r in results:
        data = r.data if isinstance(r.data, dict) else {}
        text = str(data.get("text") or "")
        if r.ok:
            soft += 1
            if text:
                success += 1
            else:
                warnings.append(f"{u}：原页不可达，未获得正文，请换来源")
            rows.append({
                "url": u, "ok": True, "chars": data.get("chars"),
                "text": text, "mode": data.get("mode"),
                "degraded": data.get("degraded", False),
                "final_url": data.get("final_url"),
            })
        else:
            warnings.append(f"{u}：{r.error}")
            rows.append({"url": u, "ok": False, "error": r.error,
                         "error_code": r.error_code})
    if not success:
        if soft:
            return ToolResult(
                ok=True,
                data={"results": rows, "count": len(rows), "ok_count": 0,
                      "text": "", "degraded": True},
                summary=f"批量抓取未获得正文（{soft}/{len(rows)} 个来源不可达）",
                warnings=warnings,
            )
        codes = [str(x.get("error_code") or "") for x in rows
                 if x.get("error_code")]
        code = "BAD_ARGS" if "BAD_ARGS" in codes else (
            "USER_CANCELLED" if "USER_CANCELLED" in codes else "NET_ERROR")
        return ToolResult(
            ok=False, error_code=code,
            error="批量抓取全部失败：" + "；".join(warnings[:3]),
            data={"results": rows, "count": len(rows), "ok_count": 0},
            warnings=warnings,
        )
    joined = "\n\n".join(
        f"## {x['url']}\n{x['text'][:limit]}" for x in rows if x["text"]
    )
    return ToolResult(
        ok=True,
        data={"results": rows, "count": len(rows), "ok_count": success,
              "text": joined[:limit * min(success, 3)],
              "degraded": bool(warnings)},
        summary=f"批量抓取 {success}/{len(rows)} 个页面获得正文",
        warnings=warnings,
    )


TOOLS = [
    Tool(
        name="web_search",
        description=("联网搜索网页，返回标题/网址/摘要。需要外部信息、新闻、政策、"
                     "常识时用。搜索结果只是资料，不能直接当 PPT/文档正文；"
                     "先提炼成自己的话再用。"),
        category="net",
        args_model=WebSearchArgs,
        fn=_web_search,
        network=True,
    ),
    Tool(
        name="fetch_url",
        description=("抓取指定网页的正文文本。HTTP 失败且确认页面需要 JS 时，"
                     "把 browser 设为 true 用本机浏览器兜底"),
        category="net",
        args_model=FetchUrlArgs,
        fn=_fetch_url,
        network=True,
    ),
    Tool(
        name="fetch_urls",
        description=("一次并行抓取 2-5 个候选页，返回每个页面的正文和失败原因；"
                     "比逐个 fetch_url 少几轮，适合搜索后核对多个来源"),
        category="net",
        args_model=FetchUrlsArgs,
        fn=_fetch_urls,
        network=True,
    ),
]
