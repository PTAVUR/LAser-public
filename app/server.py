"""HTTP 层：一次运行 = 一个 worker 线程 + 一条 SSE 事件流。

为什么用 SSE 而不是 WebSocket：事件是单向的（后端 → 前端），SSE 浏览器原生支持、
断线自动重连、服务端就一个 async generator，比 WS 少一半代码。

**这个文件只做装配**：建 app、装异常兜底、挂路由。具体接口按功能分在 app/api/ 下
（settings / fix / skills / music / runs / conversations），共享状态在 app/state.py。
"""
from __future__ import annotations

import hmac
import re
import sys
import threading
import time
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import log, state
from .api import (conversations as api_conversations, data as api_data,
                  fix as api_fix, media as api_media, models as api_models,
                  music as api_music, opendesign as api_opendesign,
                  plugins as api_plugins, remote as api_remote,
                  runs as api_runs, schedules as api_schedules,
                  settings as api_settings, skills as api_skills,
                  usage as api_usage, voice as api_voice)
from .config import CONFIG
from .remote_policy import LEASE, audit

app = FastAPI(title="LAser", version="1.0")

CONFIG.ensure_dirs()


# 允许的 Host 主机名。`testserver` 不在这里，只在自测的本机 TestClient 上单独放行。
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host_ok(value: str) -> bool:
    """Host 头里的主机名是不是本机（端口不参与判断：端口是启动时临时选的）。

    校验 Host 是防 DNS rebinding 的唯一手段：攻击者把自己的域名解析到 127.0.0.1，
    浏览器就会认为"同源"，于是页面里的 JS 可以读走本接口返回的任何东西。
    光校验 Origin 挡不住 —— 那种情况下 Origin 是攻击者的域名，但 GET 根本不带 Origin。
    """
    host = (value or "").strip().lower()
    if not host:
        return False                    # 没有 Host 的请求不再放行
    if host.startswith("["):            # IPv6：[::1]:8000
        host = host[1:].split("]", 1)[0]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host in _ALLOWED_HOSTS


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _same_origin(request: Request, origin: str) -> bool:
    """Origin 必须与浏览器看到的 scheme+host+port 完全一致。

    只比主机名会放过 `localhost:3000` 这种同机不同端口的页面（SameSite Cookie
    仍会被带上）；端口一起比，"本机另一个服务"就不能冒充主界面。
    反向代理（Tailscale Serve）会终止 TLS 并把请求转到 127.0.0.1，此时
    request.url 是 http://127.0.0.1，而浏览器 Origin 是 https://<主机名>；
    只有在 TCP 来源确实是本机回环时，才信代理给的 Host/Proto。
    """
    try:
        o = urlparse(origin)
        target = request.url
        if api_remote.peer_loopback(request):
            fh = api_remote.proxy_host(request)
            fs = api_remote.proxy_scheme(request)
            if fh:
                target = urlparse(f"{fs}://{fh}")
        op = o.port or _default_port(o.scheme)
        up = target.port or _default_port(target.scheme)
        return (o.scheme, (o.hostname or "").lower(), op) == (
            target.scheme, (target.hostname or "").lower(), up)
    except Exception:  # noqa: BLE001
        return False


def _bootstrap_nav(request: Request) -> bool:
    """启动页是 `NavigateToString`（源为 null）画的，揭幕时再跳到本地服务。

    浏览器会把这次顶层跳转标成 `Sec-Fetch-Site: cross-site`，探活图片
    `/api/ping.gif` 也一样。它们是应用自己的启动流程，不是跨站攻击。
    放行规则只到"非 /api 的 GET/HEAD"：页面导航不会改数据，API 仍然一律拒绝；
    有些旧 WebView 不送 Sec-Fetch-Mode/Dest，所以不靠这两个头做判断。
    """
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.url.path
    # 只放行启动流程真正需要的几个页面/图标；不要再用“非 /api”
    # 作为条件——否则跨站 GET 可以触发 /plugin-api 等插件副作用。
    return path in {
        "/", "/login", "/splash", "/__desktop", "/logo.png",
        "/manifest.json", "/sw.js", "/icon-180.png", "/icon-192.png",
        "/icon-512.png", "/api/ping.gif",
    }


# 这些本机无 Cookie 也能访问：页面壳、探活、登录页、客户端报错、公开 CA。
# 其余本机请求必须有桌面启动 Cookie，否则按远程处理/拒绝。
_LOCAL_OPEN = {
    "/", "/login", "/splash", "/__desktop", "/logo.png", "/preview-window",
    "/manifest.json", "/sw.js", "/icon-180.png", "/icon-192.png",
    "/icon-512.png", "/api/ping.gif", "/api/health", "/api/client-error",
    "/api/remote/ca.crt",
}


def _guard_reject(request: Request, detail: str) -> JSONResponse:
    """拒绝时留一行日志：用户只看到 JSON，没有这行很难查是哪个头触发的。"""
    log.warn(
        "http/guard",
        f"{request.method} {request.url.path} -> 403 {detail}；"
        f"origin={request.headers.get('origin') or '-'} "
        f"site={request.headers.get('sec-fetch-site') or '-'} "
        f"mode={request.headers.get('sec-fetch-mode') or '-'} "
        f"dest={request.headers.get('sec-fetch-dest') or '-'}")
    return JSONResponse(status_code=403, content={"detail": detail})


# 远程会话默认聊天/看进度；这些管理接口必须在本机操作。
# 文件写入/删除另有 30 分钟租约（见 _remote_write_required）；
# 插件安装、工作区、模型/密钥、修错配置、技能开关、定时任务、本机服务
# 都不该由一台可能丢失的手机来改。
_REMOTE_ADMIN_PREFIXES = (
    "/api/settings", "/api/models", "/api/plugins", "/api/skills",
    "/api/local-ai", "/api/llm", "/api/fix", "/api/voice", "/api/plugin",
    # OpenDesign 关联会执行本机程序，只允许桌面端触发。
    "/api/opendesign",
    # 定时任务会脱离当前租约长期运行，不能让手机拿 30 分钟租约留一条后台任务。
    "/api/schedules",
)
_REMOTE_ADMIN_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


_REMOTE_PLUGIN_ACTIONS = {
    "/api/plugins/install", "/api/plugins/update", "/api/plugins/uninstall",
}


def _remote_admin_blocked(request: Request) -> bool:
    path = request.url.path
    # 远程普通设置走单独的字段白名单接口；它不碰 Key/base_url/模型库。
    if path.rstrip("/") == "/api/settings/remote-safe":
        return False
    # 插件安装/更新/卸载允许远程发起，但端点内部还要租约 + 电脑端确认。
    if path.rstrip("/") in _REMOTE_PLUGIN_ACTIONS:
        return False
    # 插件 API 等于"运行第三方代码的入口"，整条只允许本机；
    # reveal 是让电脑打开资源管理器，也不该由手机触发。
    if (path.startswith("/plugin-api/") or path.startswith("/api/plugin/")
            or path.rstrip("/") == "/api/reveal"
            # 修错历史含完整错误原文/源码片段，不属于远程聊天权限
            or path.startswith("/api/fix")):
        return True
    # GET 版 speak 也能真的合成语音，不能因为方法不是 POST 就漏过去。
    if path.rstrip("/") == "/api/voice/speak":
        return True
    if request.method not in _REMOTE_ADMIN_METHODS:
        return False
    if path.startswith(_REMOTE_ADMIN_PREFIXES):
        return True
    if path == "/api/notify":
        return True
    # 一次清空全部历史/永久清空回收站属于不可逆批量操作，远程租约也不够。
    if request.method == "DELETE" and path.rstrip("/") == "/api/runs":
        return True
    if (request.method == "DELETE"
            and (path.startswith("/api/conversations/trash/")
                 or path.startswith("/api/conversation/trash/"))):
        return True
    return False


# 本机专属管理接口：除了 TCP 来源是回环，还必须带桌面窗口启动时种下的
# HttpOnly Cookie。否则同机 nginx 默认不写 X-Forwarded-* 时，远程请求
# 会被当成桌面，绕过全部远程鉴权。
_DESKTOP_ONLY_PREFIXES = (
    "/api/settings", "/api/models", "/api/plugins", "/api/skills",
    "/api/schedules", "/api/local-ai", "/api/llm", "/api/fix", "/api/voice",
    "/api/reveal", "/plugin-api", "/api/plugin", "/api/opendesign",
    "/api/remote/pair", "/api/remote/lease",
    "/api/remote/tailscale", "/api/remote/actions", "/api/remote/qr",
    # 媒体缓存的清空/统计只允许桌面。手机 API 配置是“远程可改、但必须
    # 租约+电脑确认”的入口，不能在这里一刀切；端点内部用 desktop_ok 判。
    "/api/media/cache",
)


def _desktop_ok(request: Request) -> bool:
    # 统一实现放在 remote.py：TestClient 或 /__desktop 种下的 HttpOnly Cookie。
    return api_remote.desktop_ok(request)


def _desktop_only(request: Request) -> bool:
    path = request.url.path.rstrip("/") or "/"
    if path == "/api/settings/remote-safe":
        return False          # 远程普通设置白名单，明确允许远程
    return any(path == p or path.startswith(p + "/") for p in _DESKTOP_ONLY_PREFIXES)


# 这些是“写文件/删数据”的入口：默认拒绝，电脑端开启 30 分钟租约后放行。
_REMOTE_WRITE_EXACT = {
    "/api/upload",          # POST
    "/api/file/delete",     # DELETE
}


def _remote_write_required(request: Request) -> bool:
    path = request.url.path.rstrip("/") or "/"
    if path in _REMOTE_WRITE_EXACT:
        return True
    if path.startswith("/api/data/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        return True
    if path.startswith("/api/schedules") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        return True
    if request.method == "POST" and re.match(
            r"^/api/run/[^/]+/(restore|plan)$", path):
        return True
    if request.method == "POST" and re.match(
            r"^/api/conversation/[^/]+/(export|rollback|head|meta|main)$", path):
        return True
    if request.method == "POST" and re.match(
            r"^/api/conversations/[^/]+/restore$", path):
        return True
    if request.method == "DELETE" and (
            path.startswith("/api/conversation/") or path.startswith("/api/conversations/")
            or path.startswith("/api/runs") or path.startswith("/api/run/")):
        return True
    return False


def _secure_request(request: Request) -> bool:
    """远程请求是否已经过 TLS（直接 HTTPS 或本机受信反代）。"""
    if request.url.scheme == "https":
        return True
    # proxy_scheme 只在本机回环来源时接受 X-Forwarded-Proto / Forwarded；
    # 直连远程客户端自己声明 https 不会被相信。
    return api_remote.proxy_scheme(request) == "https"


async def _guard_request(request: Request, call_next):
    """门卫。两条路（2026-11-26 M0 起有第二条）：

    · **本机来源**（桌面窗 / 自测）：沿用原有校验 —— Host 白名单防 DNS
      rebinding，Origin 只认本机。一条没改；
    · **远程访问开着且来源不是本机**（手机/PWA）：一律要会话 Cookie
      （`/login` 一族除外），带 Origin 时还要同源。`/api/file` 能读走
      整个工作区、`/api/run` 能花额度 —— 门必须比"连得上"严。
      Host 白名单在这里不再适用（手机用哪个 IP/域名进来事先不知道），
      DNS rebinding 由 SameSite=Strict 的 Cookie 兜底：evil.com 即便解析到
      本机，浏览器也不会带上我们域下的会话 Cookie，401 挡住。
    """
    remote_active = bool(getattr(CONFIG, "remote_access", False))
    path = request.url.path

    # 全局请求体门禁：分块 body 一律拒绝（上传口除外），普通 JSON/API
    # 请求再限制 Content-Length。只卡登录口会让 /api/run 等认证端点被
    # 超大 chunked body 打成内存 DoS。
    if path != "/api/upload" and request.headers.get("transfer-encoding"):
        return JSONResponse(status_code=413,
                            content={"detail": "不接受分块请求体，请带 Content-Length"})
    if (request.method in ("POST", "PUT", "PATCH")
            and path != "/api/upload" and not path.startswith("/plugin-api/")):
        cl = (request.headers.get("content-length") or "").strip()
        if cl.isdigit() and int(cl) > 8 * 1024 * 1024:
            return JSONResponse(status_code=413,
                                content={"detail": "请求体太大（最多 8MB）"})
    local_peer = api_remote.peer_local(request)
    # 桌面权限只认 TestClient / 桌面 Cookie。clients.host 是 127.0.0.1 也
    # 可能只是本机反代；本机反代不带 X-Forwarded-* 时不能因此放行。
    desktop_ok = _desktop_ok(request)
    # 本机身份仍要求 TCP 回环（否则远程带着 Cookie 也会走远程鉴权），
    # 在这个前提下桌面 Cookie 或公开页面才可信。
    local_trusted = local_peer and (desktop_ok or path in _LOCAL_OPEN)
    if local_peer and not desktop_ok and _desktop_only(request):
        # 手机页面需要轮询租约倒计时；仅放行这个只读 GET。
        if not (request.method == "GET"
                and path.rstrip("/") == "/api/remote/lease"):
            return JSONResponse(
                status_code=403,
                content={"detail": "该设置只接受桌面窗口访问。"},
            )
    # 远程开关关闭时，任何没有桌面 Cookie 的请求都拒绝 —— 包括本机反代/
    # Tailscale Serve 转进来的、Host 被改写成 127.0.0.1 的请求。
    if not remote_active and not local_trusted:
        return JSONResponse(
            status_code=403,
            content={"detail": "远程访问已关闭；请从 LAser 桌面程序进入。"},
        )
    # 登录页和前端报错口是未认证也能到的；先按 Content-Length 挡掉超大 body，
    # 否则 FastAPI 会先把几 GB JSON 读进内存，限速/鉴权都来不及生效。
    if path in ("/auth/login", "/api/client-error"):
        cl = (request.headers.get("content-length") or "").strip()
        if not cl.isdigit():
            return JSONResponse(status_code=411, content={"detail": "缺少 Content-Length"})
        if int(cl) > 64 * 1024:
            return JSONResponse(status_code=413, content={"detail": "请求体太大"})
    if remote_active and not local_trusted:
        # 远程功能保留，但传输必须是 HTTPS：直接 TLS，或本机受信反代终止 TLS。
        if getattr(CONFIG, "remote_https_only", True) and not _secure_request(request):
            return JSONResponse(
                status_code=403,
                content={"detail": (
                    "远程访问必须使用 HTTPS。LAN 直连请等待程序自动证书就绪，"
                    "跨网络请用 Tailscale；也可手动配置 REMOTE_TLS_CERT/KEY。"
                )},
            )
        path = request.url.path
        # 不需要会话的极小集合：登录页 / 登录登出 / 登录页要用的图标 /
        # 启动探活 / 前端报错上报（未登录页面的报错也该能到达）。
        if (path not in _REMOTE_OPEN and not path.startswith("/auth/")
                and not api_remote.session_ok(request)):
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "未登录：先打开 /login，用配对码连接这台电脑。"},
                )
            return RedirectResponse("/login", status_code=302)
        # 远程会话也不能读取桌面管理接口/触发本机管理动作；
        # remote-safe、租约倒计时、脱敏后的 /api/settings 是明确白名单。
        remote_safe_get = (
            request.method == "GET"
            and (path.rstrip("/") == "/api/remote/lease"
                 or path.rstrip("/") == "/api/settings")
        )
        if _desktop_only(request) and not remote_safe_get:
            return JSONResponse(
                status_code=403,
                content={"detail": "该设置只允许在电脑本机访问。"},
            )
        if _remote_write_required(request):
            if not LEASE.active():
                audit("remote.write", False, peer=request.client.host if request.client else "",
                      path=path, detail="远程写入租约未开启")
                return JSONResponse(
                    status_code=403,
                    content={"detail": "远程写入未开启。请到电脑「设置 → 远程」开启 30 分钟临时写入。"},
                )
            audit("remote.write", True, peer=request.client.host if request.client else "",
                  path=path, detail="租约内放行")
        if _remote_admin_blocked(request):
            return JSONResponse(
                status_code=403,
                content={"detail": "该设置只允许在电脑本机上修改（手机端仅用于聊天和查看）。"},
            )
        origin = (request.headers.get("origin") or "").strip()
        site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if origin and origin.lower() != "null":
            if not _same_origin(request, origin):
                return _guard_reject(request, "只接受同源界面发起的请求")
        elif (origin.lower() == "null" or site == "cross-site") \
                and not _bootstrap_nav(request):
            return _guard_reject(request, "不接受跨站发起的请求")
        return await call_next(request)

    # ── 原有本机逻辑（一字未动）─────────────────────────────────────
    host = _host_only(request.headers.get("host") or "")
    # TestClient 的 Host 是 testserver；只允许真正的 testclient，不能
    # 让本机反代通过伪造 Host: testserver 绕过。
    client_host = ""
    try:
        client_host = (request.client.host or "") if request.client else ""
    except Exception:  # noqa: BLE001
        pass
    if not _host_ok(host) and not (host == "testserver" and client_host == "testclient"):
        return JSONResponse(status_code=403, content={"detail": "只接受本机访问"})
    origin = (request.headers.get("origin") or "").strip()
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if origin and origin.lower() != "null":
        if not _same_origin(request, origin):
            return _guard_reject(request, "只接受本机界面发起的请求")
    elif (origin.lower() == "null" or site == "cross-site") \
            and not _bootstrap_nav(request):
        return _guard_reject(request, "不接受跨站发起的请求")
    return await call_next(request)


@app.middleware("http")
async def _request_remote_context(request: Request, call_next):
    """给每个请求标一个“是否远程”的 contextvar。

    同步端点在线程池里执行时 anyio 会复制 contextvars，定时任务的创建接口
    因此能读到真实来源；调度线程没有请求上下文，改用 schedules.json 里
    持久化的 `remote` 标记。两者都指向同一条规则：只认桌面 Cookie。
    权限判断仍然由 `_guard_request` 做，这里只传递标记。
    """
    token = state.REQUEST_REMOTE.set(not api_remote.desktop_ok(request))
    try:
        return await _guard_request(request, call_next)
    finally:
        state.REQUEST_REMOTE.reset(token)


# 远程模式下不需要会话的路径（见上面中间件的注释，逐条都有理由）
_REMOTE_OPEN = {"/login", "/logo.png", "/api/ping.gif", "/api/client-error",
                "/api/remote/ca.crt",
                "/manifest.json", "/sw.js", "/icon-180.png", "/icon-192.png",
                "/icon-512.png"}


def _host_only(value: str) -> str:
    """Host 头去掉端口 / IPv6 方括号，只留主机名部分。"""
    host = (value or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if ":" in host:
        host = host.rsplit(":", 1)[0]
    return host


# 单独用 uvicorn 起后端（开发/调试）时 desktop.main 不会跑，钩子得在这里补装。
# install() 是幂等的，桌面模式重复调用没有副作用。
log.install()


_PING_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)

@app.on_event("startup")
async def _on_startup() -> None:
    """记下主事件循环，并起定时巡检。

    定时任务是从普通线程起的（没有 loop），而运行会话要把事件送回 SSE 流，
    所以必须借用主循环这一份。顺手在这里启动巡检线程：uvicorn / 桌面端
    两条路都会经过 startup，不用各写一遍。
    """
    import asyncio

    from . import scheduler

    state.MAIN_LOOP = asyncio.get_running_loop()
    scheduler.start()
    _warm_local_ai()


def _warm_local_ai() -> None:
    """启动时探一次硬件；开了本地小模型就顺手把服务拉起来。

    放在后台线程里：探测要起 nvidia-smi（约 100 ms），加载模型要 40~120 秒 ——
    都不能挡首屏。硬件结果会缓存到 workspace，设置页打开时直接读。
    """
    def work() -> None:
        try:
            from . import localai

            hw = localai.probe()
            log.info("localai/probe",
                     f"CPU {hw['cpu']['threads']} 线程 / 内存 {hw['ram_gb']} GB / "
                     f"独显 {hw['gpu']['name'] or '无'} {hw['gpu']['vram_gb']} GB")
            if CONFIG.local_ai and CONFIG.local_ai_autostart:
                got = localai.start(CONFIG.local_ai_cpu_pct, wait=False,
                            threads=CONFIG.local_ai_threads,
                            target=CONFIG.local_ai_target)
                if not got.get("ok"):
                    log.warn("localai/start", got.get("error") or "启动失败")
        except Exception as e:  # noqa: BLE001 —— 本地模型是加分项，不能挡住启动
            log.exc("localai/warm", e)

    threading.Thread(target=work, daemon=True, name="localai-warm").start()


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    """停掉巡检线程。

    没有这一条时 `scheduler.stop()` 全项目没人调用，进程退出前它一直在 tick；
    headless 模式下（没有 desktop 那套清理）就会看到一个已经关掉的程序还在定时跑任务。
    """
    from . import localai, scheduler

    try:
        scheduler.stop()
    except Exception as e:  # noqa: BLE001
        log.exc("scheduler/stop", e)
    try:
        localai.shutdown()  # 默认停掉（别留 7.6 GB 的孤儿）；开了 keep_alive 就留着
    except Exception as e:  # noqa: BLE001
        log.exc("localai/stop", e)


@app.exception_handler(Exception)
async def _log_unhandled(request: Request, exc: Exception):
    """兜住所有没被端点自己处理的异常。

    没有这一层，FastAPI 默认只把栈打到 uvicorn 的 logging（格式随版本变、
    打包后还可能被吞），而且回给前端的是一句纯文本 —— 前端 `r.json()` 直接炸，
    真正的错误就此消失。现在：栈进 laser.log，前端拿到一份能读的 JSON。
    """
    log.exc(f"http {request.method} {request.url.path}", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "服务器内部错误，详细堆栈已写入 laser.log"},
    )


_CLIENT_ERR_LOCK = threading.Lock()
_CLIENT_ERR_HITS: dict[str, list[float]] = {}
_CLIENT_ERR_WINDOW = 60.0
_CLIENT_ERR_MAX = 20
_CLIENT_ERR_MAX_KEYS = 1024


def _client_error_allowed(request: Request) -> bool:
    """按来源限制前端报错的频率，避免未认证接口被刷爆日志/内存。"""
    peer = api_remote._peer(request)[:64] or "?"
    now = time.time()
    with _CLIENT_ERR_LOCK:
        hits = [t for t in _CLIENT_ERR_HITS.get(peer, [])
                if now - t < _CLIENT_ERR_WINDOW]
        if len(_CLIENT_ERR_HITS) > _CLIENT_ERR_MAX_KEYS:
            stale = [k for k, v in _CLIENT_ERR_HITS.items()
                     if not v or now - v[-1] >= _CLIENT_ERR_WINDOW]
            for k in stale:
                _CLIENT_ERR_HITS.pop(k, None)
            if len(_CLIENT_ERR_HITS) >= _CLIENT_ERR_MAX_KEYS and peer not in _CLIENT_ERR_HITS:
                oldest = min(_CLIENT_ERR_HITS, key=lambda k: _CLIENT_ERR_HITS[k][-1])
                _CLIENT_ERR_HITS.pop(oldest, None)
        if len(hits) >= _CLIENT_ERR_MAX:
            _CLIENT_ERR_HITS[peer] = hits
            return False
        hits.append(now)
        _CLIENT_ERR_HITS[peer] = hits
        return True


@app.post("/api/client-error")
async def client_error(payload: dict, request: Request):
    """前端 JS 报错上报口。

    页面里的异常没有 console 可看（桌面端没有开发者工具），不主动上报就等于不存在。
    这里只做记录，不回任何敏感信息；服务只监听 127.0.0.1，不对外开放。
    远程模式下这个口未认证可达，所以消息要清掉换行并加固定前缀，且按来源限速 ——
    否则任何人都能往 laser.log 里注入伪造日志行或刷爆磁盘。
    """
    if not _client_error_allowed(request):
        return JSONResponse(status_code=429, content={"ok": False})
    kind = re.sub(r"[^\w.-]", "", str(payload.get("kind") or "js"))[:20] or "js"
    msg = (str(payload.get("message") or "")[:600]
           .replace("\r", " ").replace("\n", " "))
    stack = str(payload.get("stack") or "")[:3000].replace("\r", "")
    if msg:
        # 栈缩进一级，和 Python 侧 traceback 的排版一致，日志里一眼能分出
        # "哪一行是错误、哪几行是栈"
        tail = "".join("\n    " + ln for ln in stack.splitlines()) if stack else ""
        log.warn(f"frontend/{kind}", "[client-error] " + msg + tail)
    return {"ok": True}


@app.get("/splash")
def splash_preview():
    """启动动画的预览页。

    桌面版的窗口一开出来就是这段 HTML（内联在窗口里，不走服务）；
    这里给浏览器留一份同样的页面，方便"先在浏览器里看一眼再决定要不要开"。
    带 `?preview=1` 时不等于后端就绪，演完直接进主界面。

    只要求资源在：开没开、今天演没演过都不该拦住预览 —— 用户往往正是
    在关掉之后想先看一眼再决定要不要打开。
    """
    from .splash import assets_ok, render

    if not assets_ok():
        raise HTTPException(404, "动画资源缺失（web/splash 不在包里）")
    html = render("/", preview=True)
    if not html:
        raise HTTPException(500, "启动动画资源读取失败")
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    })


# 首页缓存：key = (mtime_ns, size)，变了才重读重拼
_INDEX_CACHE: dict = {"key": None, "html": "", "build": "0"}


@app.get("/__desktop")
def desktop_entry(t: str = ""):
    """桌面窗口的一次性入口：校验进程级 token，种 HttpOnly Cookie 后回首页。

    token 只在一开始出现在 URL 里；桌面窗口通过 pywebview 直接加载，
    不经浏览器历史/外部网络。它让“本机回环”不再等同于“桌面”。
    """
    want = (state.DESKTOP_TOKEN or "").strip()
    got = (t or "").strip()
    if want and got and hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8")):
        next_url = "/"
        state.DESKTOP_TOKEN = ""
    else:
        # 独立预览窗走这里：token 已绑定好一个 /preview-window 跳转目标。
        next_url = state.take_preview_token(got)
        if not next_url:
            raise HTTPException(404, "入口无效")
    resp = RedirectResponse(next_url, status_code=302)
    # Cookie 的值与入口 token 分开：入口 token 用一次就作废，Cookie 用
    # 独立的长期随机值。这样入口链接即使进了历史/Referer 也不能重放。
    cookie_value = (state.DESKTOP_COOKIE_VALUE or "").strip()
    resp.set_cookie(
        state.DESKTOP_COOKIE, cookie_value,
        httponly=True, samesite="strict", path="/",
        secure=False,          # 桌面窗口走 http://127.0.0.1
        max_age=7 * 86400,
    )
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/")
def index():
    """首页。

    **不能走 FileResponse**：它会带 ETag/Last-Modified，WebView2 会拿去做启发式缓存 ——
    换了新 exe 之后界面还是旧的（踩过：加了"设主支"却完全没反应，用户以为功能没做）。
    这里直接读文件、显式 no-store，并且带一个 X-Laser-Build（文件时间），
    出问题时一眼能看出跑的是哪一版页面。
    """
    path = CONFIG.web_dir / "index.html"
    try:
        st = path.stat()
    except OSError:
        raise HTTPException(500, "web/index.html 缺失") from None
    # 按 (mtime, size) 缓存：首页一万多行、几百 KB，每刷新一次就整份读盘 + 全串
    # replace 一次没有意义；但缓存又不能不看 mtime —— 开发时改完 html 刷新就该生效。
    key = (int(st.st_mtime_ns), int(st.st_size))
    if _INDEX_CACHE["key"] != key:
        html = path.read_text(encoding="utf-8")
        build = str(int(st.st_mtime))
        # 界面上"关于 → 界面版本"显示的字符串（用户靠它确认自己跑的是哪一版）。
        # 打包版用 laser.spec 写死的打包时间：单文件 exe 解压后 mtime 是落盘时间，
        # 每次启动都变，拿它当版本号等于没标。
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
        if getattr(sys, "frozen", False):
            try:
                from ._build import BUILD as _B
                stamp = (_B or stamp) + "（打包版）"
            except Exception:      # noqa: BLE001  _build.py 没生成就退回文件时间
                pass
        html = html.replace('name="laser-build" content="dev"',
                            f'name="laser-build" content="{stamp}"', 1)
        _INDEX_CACHE.update({"key": key, "html": html, "build": build})
    return HTMLResponse(
        _INDEX_CACHE["html"],
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "X-Laser-Build": _INDEX_CACHE["build"],
            "X-Frame-Options": "SAMEORIGIN",
            "Content-Security-Policy": "frame-ancestors 'self'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.post("/api/preview/window")
def preview_window_url(payload: dict, request: Request):
    """给独立预览窗换一个一次性入口。

    独立预览窗可能是新的 WebView 会话，不带主窗口的 HttpOnly Cookie。
    主窗口凭桌面 Cookie 拿 token，预览窗先访问 `/__desktop?t=...` 种下
    自己的 Cookie，再跳转到 `/preview-window`，后续 iframe/图片请求就正常了。
    """
    if not api_remote.desktop_ok(request):
        raise HTTPException(403, "只有桌面窗口可以打开独立预览")
    path = str((payload or {}).get("path") or "").strip()
    if not path:
        raise HTTPException(400, "缺少要预览的文件路径")
    next_url = "/preview-window?" + urlencode({
        "path": path,
        "name": str((payload or {}).get("name") or ""),
        "kind": str((payload or {}).get("kind") or ""),
    })
    token = state.issue_preview_token(next_url)
    return {"url": "/__desktop?" + urlencode({"t": token})}


@app.get("/preview-window")
def preview_window():
    """独立桌面预览窗的壳页面。

    主界面通过 pywebview.create_window 打开它；这是真正的 OS 窗口，
    可以拖到主程序外面。页面本身只负责 iframe/媒体播放器和工具栏。
    """
    path = CONFIG.web_dir / "preview.html"
    try:
        html = path.read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(500, "web/preview.html 缺失") from None
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    })


@app.get("/logo.png")
def logo():
    """界面上的品牌标识（exe 图标同一张母版缩小）。

    走二进制直接返回，不用 FileResponse —— 理由同首页：它带 ETag/Last-Modified，
    WebView2 会把旧图标缓存住，换了图标还显示上一版。图标很小（十几 KB），
    每次重读文件没有成本；带一条 Content-Length 让浏览器知道进度就够了。
    """
    path = CONFIG.web_dir / "logo.png"
    if not path.exists():
        raise HTTPException(404, "web/logo.png 缺失")
    return Response(
        path.read_bytes(),
        media_type="image/png",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


_PWA_ASSETS = {
    "manifest.json": "application/manifest+json; charset=utf-8",
    "sw.js": "application/javascript; charset=utf-8",
    "icon-180.png": "image/png",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
}


@app.get("/manifest.json")
@app.get("/sw.js")
@app.get("/icon-180.png")
@app.get("/icon-192.png")
@app.get("/icon-512.png")
def pwa_asset(request: Request):
    """PWA 安装所需的 manifest / Service Worker / 图标。

    这些文件以前只在 web/ 目录里，没有任何路由 —— 页面引用了却全是 404，
    手机浏览器因此永远弹不出「添加到主屏幕」。这里只发白名单内的固定文件，
    不开放目录遍历。
    """
    name = request.url.path.lstrip("/")
    path = CONFIG.web_dir / name
    if name not in _PWA_ASSETS or not path.is_file():
        raise HTTPException(404, f"web/{name} 缺失")
    return Response(
        path.read_bytes(),
        media_type=_PWA_ASSETS[name],
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/api/ping.gif")
def ping():
    """1×1 透明 GIF，只用来回答"服务起来了没"。

    为什么不用 /api/status 探测：启动画面是 NavigateToString 加载的（origin 为 null），
    在那里 fetch 会撞 CORS，而**加载一张图片不受这个限制**。
    启动画面靠 onload/onerror 判断，比想尽办法绕 CORS 稳得多。
    """
    return Response(
        content=_PING_GIF,
        media_type="image/gif",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/health")
def health():
    """无敏感字段的探活口：桌面启动/自检用它，避免为了探活而放开 /api/status。"""
    return {"ok": True, "app": "LAser"}


@app.get("/api/status")
def status(request: Request):
    ok, msg = CONFIG.ready()
    payload = {
        "ready": ok,
        "message": msg,
        "mock": CONFIG.mock,
        "model": CONFIG.model,
        "base_url": CONFIG.base_url,
        "tools": state.REGISTRY.names(),
        "categories": state.REGISTRY.categories(),
        "max_steps": CONFIG.max_steps,
        "max_replans": CONFIG.max_replans,
        "fx_scroll": CONFIG.fx_scroll,
        "fx_overshoot": CONFIG.fx_overshoot,
        "read_dir": str(CONFIG.read_dir),
        "write_dir": str(CONFIG.write_dir),
        "read_dirs": [str(p) for p in CONFIG.read_dirs],
        "write_dirs": [str(p) for p in CONFIG.write_dirs],
        "default_paths": CONFIG.default_paths,
        "skills": [s.public() for s in getattr(state.REGISTRY, "skills", [])
                    if not getattr(s, "hidden", False)],
        "skills_root": str(CONFIG.skills_root),
        "doc_engine": _doc_engine_status(),
    }
    # 远程会话也需要 ready/mock/fx/skills 来画界面，但不能拿到本机路径/网关。
    # 这里按请求身份脱敏，而不是把整条接口设成桌面专属，免得远程界面半残。
    if not api_remote.desktop_authorized(request):
        for key in ("base_url", "read_dir", "write_dir", "read_dirs",
                    "write_dirs", "default_paths", "skills_root",
                    "max_steps", "max_replans", "doc_engine"):
            payload.pop(key, None)
        payload["message"] = "已就绪" if ok else "模型未就绪"
        for skill in payload.get("skills") or []:
            if isinstance(skill, dict):
                skill.pop("path", None)
                for sub in skill.get("subskills") or []:
                    if isinstance(sub, dict):
                        sub.pop("path", None)
    return payload


def _doc_engine_status() -> dict:
    try:
        from .libreoffice import status as lo_status

        return lo_status()
    except Exception as e:  # noqa: BLE001
        return {"available": False, "engine": "", "exe": "", "version": "",
                "hint": f"文档内核状态读取失败：{type(e).__name__}"}

# 路由挂载：具体路径在前，带 {id} 的在后，静态壳最后。
app.include_router(api_data.router)
app.include_router(api_settings.router)
app.include_router(api_remote.router)
app.include_router(api_models.router)
app.include_router(api_fix.router)
app.include_router(api_skills.router)
app.include_router(api_music.router)
app.include_router(api_media.router)
app.include_router(api_voice.router)
app.include_router(api_runs.router)
app.include_router(api_conversations.router)
app.include_router(api_plugins.router)
app.include_router(api_opendesign.router)
app.include_router(api_schedules.router)
app.include_router(api_usage.router)

# 插件自己声明的 HTTP 接口。挂在这里而不是各 api 模块里：插件的路由是**运行时**
# 才知道的（清单里写着 contributes.http），静态 import 不可能列出来。
# 失败只打日志 —— 一个插件的路由挂了，不该让整个界面起不来。
try:
    from .plugins import HOST as _PLUGIN_HOST

    # bind_app 之后，`load` 会顺带把插件接口挂上（每次真重载都重挂，见 bind_app 注释）
    _PLUGIN_HOST.bind_app(app)
    _PLUGIN_HOST.load(CONFIG)
    # load 在 state 导入期可能已经执行过（_loaded=True 会早退）；这里显式再挂一次，
    # 否则重启后原生插件的 HTTP 路由不会出现在新 app 上。
    _PLUGIN_HOST.include_routes(app)
    _n = _PLUGIN_HOST.route_count()
    if _n:
        print(f"[插件] 挂载了 {_n} 条插件接口")
except Exception as _e:  # noqa: BLE001
    print(f"[插件] 接口挂载跳过：{type(_e).__name__}: {_e}")
