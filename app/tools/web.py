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

import html as _html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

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

    def __init__(self, allow_local: bool = False) -> None:
        self.allow_local = allow_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl, allow_local=self.allow_local)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _classify(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """把解析结果分三档：public 可用 / private 内网 / hard 绝对不行。"""
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return "hard"
    if ip.is_private:
        return "private"        # 10/8、172.16/12、192.168/16、fc00::/7，含 IPv6 特殊段
    if not ip.is_global:
        # CGNAT（100.64/10，Tailscale 也在这段）、文档段、保留段：都不是公网。
        return "hard"
    return "public"


def _check_public_url(url: str, allow_local: bool = False) -> None:
    """只允许 http/https，且不能指向本机或内网。

    **任何一个解析结果是内网/保留地址就拒绝**（除非 NET_ALLOW_LOCAL=1）。
    以前"只要有一个公网地址就放行"是为了照顾 split-horizon DNS，但那也给了
    攻击者一个混合解析（公网 + 127.0.0.1）绕过守卫的机会；安全优先。
    """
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

    verdicts: dict[str, list[str]] = {"public": [], "private": [], "hard": []}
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
    if verdicts["private"]:
        if allow_local:
            return
        raise _NetBlocked(
            f"{host} 只解析到内网地址 {verdicts['private'][0]}（校园网/公司内网常见）。"
            "确实要访问的话，在 .env 里加一行 NET_ALLOW_LOCAL=1 再重启。"
        )
    if verdicts["public"]:
        return
    raise _NetBlocked(f"{host} 没有可用的公网地址，已拒绝")


def _explain_net_error(e: Exception) -> str:
    """把 urllib 的错误翻译成用户能看懂的一句话。

    默认的 "HTTP Error 412: Precondition Failed" 对用户毫无意义 ——
    真相是"这个站点开了反爬，换一个来源"，这类话必须写在错误里，
    否则模型只会原样重试，用户只会看到一串英文。
    """
    if isinstance(e, urllib.error.HTTPError):
        code = e.code
        if code in (401, 403):
            return f"对方站点拒绝访问（HTTP {code}），可能需要登录或有反爬限制，换个来源试试"
        if code == 412:
            return "对方站点要求浏览器环境（HTTP 412），多为反爬/WAF，换一个来源试试"
        if code == 404:
            return "页面不存在（HTTP 404），检查网址是否写错"
        if code == 429:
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


def _http_get(url: str, timeout: int = TIMEOUT, max_bytes: int = MAX_BYTES,
              allow_local: bool = False) -> tuple[str, str, str]:
    """返回（最终 URL, content-type, 解码后的文本）。

    `allow_local` 只用于放行内网（NET_ALLOW_LOCAL=1 时）；搜索固定走公网。
    """
    # 连接前再校验一次，缩小 DNS rebinding 的时间窗（调用方通常已校验过）。
    _check_public_url(url, allow_local=allow_local)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        },
    )
    # 用带守卫的 opener，而不是裸 urlopen：后者跟 302 时不会回来问我们一句
    opener = urllib.request.build_opener(_GuardedRedirect(allow_local))
    with opener.open(req, timeout=timeout) as r:
        ctype = r.headers.get("Content-Type", "") or ""
        raw = r.read(max_bytes)
        charset = r.headers.get_content_charset()
        final = r.geturl() or url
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
    """粗暴但够用的正文抽取：去脚本样式 → 块级标签转换行 → 去标签 → 压缩空白。"""
    s = _BLOCK_RE.sub(" ", page)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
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
        url, raw_title = m.group(1), m.group(2)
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


def _search_bing(query: str, limit: int) -> tuple[list[dict], str]:
    q = urllib.parse.quote_plus(query)
    last: Exception | None = None
    for host in ("https://cn.bing.com/search?q=", "https://www.bing.com/search?q="):
        try:
            _, _, page = _http_get(host + q + "&setlang=zh-CN&ensearch=0", timeout=12)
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

    if provider == "tavily" and key:
        return _search_tavily(query, limit, key)
    if provider == "bocha" and key:
        return _search_bocha(query, limit, key)
    return _search_bing(query, limit)


# ─────────────────────────────────────────────────────────────
# 工具定义
# ─────────────────────────────────────────────────────────────
class WebSearchArgs(BaseModel):
    query: str = Field(description="搜索关键词，用自然语言写清楚要查什么")
    max_results: int = Field(default=5, description="返回多少条结果，1-10")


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

    if not results:
        return ToolResult(
            ok=True,
            data={"query": query, "engine": engine, "results": []},
            summary=f"{engine} 没有返回结果：{query}",
            warnings=["搜索结果为 0 条，可能关键词太窄或搜索引擎临时限流"],
        )

    for r in results:
        ctx.web_notes.append(f"[{engine}] {r['title']}\n{r['url']}\n{r['snippet']}")
    # 记下候选网址：摘要不够用时，执行器会打开原文再答一次
    for r in results:
        if r.get("url") and r["url"] not in ctx.web_urls:
            ctx.web_urls.append(r["url"])

    heads = "；".join(f"{r['title'][:36]}" for r in results[:3])
    return ToolResult(
        ok=True,
        data={"query": query, "engine": engine, "results": results},
        summary=f"{engine} 搜到 {len(results)} 条：{heads}",
    )


class FetchUrlArgs(BaseModel):
    url: str = Field(description="要抓取的网页地址，必须是完整的 http/https URL")
    max_chars: int = Field(default=4000, description="返回正文的最大字数，500-12000")
    save: bool = Field(
        default=False, description="是否把正文另存为 output/web/ 下的 md 文件，便于引用"
    )


def _fetch_url(ctx: ToolContext, url: str, max_chars: int = 4000,
               save: bool = False) -> ToolResult:
    if not ctx.network_allowed:
        return _denied()
    if save and not getattr(ctx, "allow_write", True):
        return ToolResult(
            ok=False, error_code="REMOTE_WRITE_DENIED",
            error="远程运行没有写入租约，不能把网页保存到 output/。"
                  "请先在电脑「设置 → 远程」开启 30 分钟临时写入。")
    url = (url or "").strip()
    limit = max(500, min(int(max_chars or 4000), 12000))
    allow_local = bool(getattr(ctx.cfg, "net_allow_local", False))
    try:
        _check_public_url(url, allow_local=allow_local)
    except ValueError as e:
        # 内网 / 非 http 协议：这是被策略挡下的，不是网络故障，错误码要分开
        return ToolResult(ok=False, error_code="NET_BLOCKED", error=f"拒绝访问：{e}")
    try:
        final, ctype, page = _http_get(url, allow_local=allow_local)
    except Exception as e:  # noqa: BLE001
        return ToolResult(
            ok=False,
            error_code="NET_ERROR",
            error=f"抓取失败：{_explain_net_error(e)}",
        )

    if "html" not in ctype.lower() and "text" not in ctype.lower():
        return ToolResult(
            ok=False,
            error_code="UNSUPPORTED",
            error=f"该地址不是网页（Content-Type: {ctype or '未知'}），只支持抓取 HTML/文本",
        )

    text = html_to_text(page)
    clipped = len(text) > limit
    body = text[:limit]

    artifacts: list[str] = []
    if save and body:
        name = ctx.sandbox.safe_name(
            (urllib.parse.urlparse(final).netloc or "page") + "-" + str(int(len(body)))
        )
        out = ctx.artifacts_dir / "web" / f"{name[:60]}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"# {final}\n\n{body}\n", encoding="utf-8")
        artifacts.append(ctx.sandbox.rel(out))

    ctx.web_notes.append(f"[网页] {final}\n{body[:2000]}")

    warnings: list[str] = []
    if len(body) < 200:
        warnings.append("正文很短，可能是需要 JS 渲染的页面或反爬拦截，内容可能不可用")
    return ToolResult(
        ok=True,
        data={"url": final, "chars": len(text), "truncated": clipped,
              "text": body},
        summary=f"抓取 {urllib.parse.urlparse(final).netloc}：正文 {len(text)} 字"
                + ("（已截断）" if clipped else ""),
        warnings=warnings,
        artifacts=artifacts,
    )


TOOLS = [
    Tool(
        name="web_search",
        description="联网搜索网页，返回标题/网址/摘要。需要外部信息、新闻、政策、常识时用",
        category="net",
        args_model=WebSearchArgs,
        fn=_web_search,
        network=True,
    ),
    Tool(
        name="fetch_url",
        description="抓取指定网页的正文文本，用来核对搜索结果的细节",
        category="net",
        args_model=FetchUrlArgs,
        fn=_fetch_url,
        network=True,
    ),
]
