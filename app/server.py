"""HTTP 层：一次运行 = 一个 worker 线程 + 一条 SSE 事件流。

为什么用 SSE 而不是 WebSocket：事件是单向的（后端 → 前端），SSE 浏览器原生支持、
断线自动重连、服务端就一个 async generator，比 WS 少一半代码。

**这个文件只做装配**：建 app、装异常兜底、挂路由。具体接口按功能分在 app/api/ 下
（settings / fix / skills / music / runs / conversations），共享状态在 app/state.py。
"""
from __future__ import annotations

import sys
import threading
import time
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import log, state
from .api import (conversations as api_conversations, data as api_data,
                  fix as api_fix, models as api_models, music as api_music,
                  plugins as api_plugins, remote as api_remote,
                  runs as api_runs, schedules as api_schedules,
                  settings as api_settings, skills as api_skills,
                  usage as api_usage, voice as api_voice)
from .config import CONFIG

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
    if path == "/api/ping.gif":
        return True
    return not path.startswith("/api/")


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


# 远程会话只用于聊天/看进度；这些管理接口必须在本机操作。
# 插件安装、工作区、模型/密钥、修错配置、技能开关、定时任务、本机服务
# 都不该由一台可能丢失的手机来改。
_REMOTE_ADMIN_PREFIXES = (
    "/api/settings", "/api/models", "/api/plugins", "/api/skills",
    "/api/schedules", "/api/local-ai", "/api/llm", "/api/fix", "/api/voice",
)
_REMOTE_ADMIN_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _remote_admin_blocked(request: Request) -> bool:
    path = request.url.path
    # 插件 API 等于"运行第三方代码的入口"，整条只允许本机；
    # reveal 是让电脑打开资源管理器，也不该由手机触发。
    if path.startswith("/plugin-api/") or path.rstrip("/") == "/api/reveal":
        return True
    # GET 版 speak 也能真的合成语音，不能因为方法不是 POST 就漏过去。
    if path.rstrip("/") == "/api/voice/speak":
        return True
    if request.method not in _REMOTE_ADMIN_METHODS:
        return False
    if path.startswith(_REMOTE_ADMIN_PREFIXES):
        return True
    if path.startswith("/api/data/") or path == "/api/notify":
        return True
    if request.method == "DELETE" and (
            path.startswith("/api/conversation/") or path.startswith("/api/conversations/")
            or path.startswith("/api/runs") or path.startswith("/api/run/")):
        return True
    return False


@app.middleware("http")
async def _local_origin_only(request: Request, call_next):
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
    remote_active = bool(getattr(CONFIG, "remote_access", False)
                         or getattr(CONFIG, "remote_bound", False))
    # 登录页和前端报错口是未认证也能到的；先按 Content-Length 挡掉超大 body，
    # 否则 FastAPI 会先把几 GB JSON 读进内存，限速/鉴权都来不及生效。
    if request.url.path in ("/auth/login", "/api/client-error"):
        cl = (request.headers.get("content-length") or "").strip()
        if cl.isdigit() and int(cl) > 64 * 1024:
            return JSONResponse(status_code=413, content={"detail": "请求体太大"})
    if remote_active and not api_remote.peer_local(request):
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
    # TestClient 的 Host 是 testserver；只在本机来源（自测）时放行，否则拒绝。
    if not _host_ok(host) and not (host == "testserver" and api_remote.peer_local(request)):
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


# 远程模式下不需要会话的路径（见上面中间件的注释，逐条都有理由）
_REMOTE_OPEN = {"/login", "/logo.png", "/api/ping.gif", "/api/client-error",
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


@app.post("/api/client-error")
async def client_error(payload: dict):
    """前端 JS 报错上报口。

    页面里的异常没有 console 可看（桌面端没有开发者工具），不主动上报就等于不存在。
    这里只做记录，不回任何敏感信息；服务只监听 127.0.0.1，不对外开放。
    """
    kind = str(payload.get("kind") or "js")[:20]
    msg = str(payload.get("message") or "")[:600]
    stack = str(payload.get("stack") or "")[:3000]
    if msg:
        # 栈缩进一级，和 Python 侧 traceback 的排版一致，日志里一眼能分出
        # "哪一行是错误、哪几行是栈"
        tail = "".join("\n    " + ln for ln in stack.splitlines()) if stack else ""
        log.warn(f"frontend/{kind}", msg + tail)
    return {"ok": True}


@app.get("/splash")
def splash_preview():
    """启动动画的预览页。

    桌面版的窗口一开出来就是这段 HTML（内联在窗口里，不走服务）；
    这里给浏览器留一份同样的页面，方便"先在浏览器里看一眼再决定要不要开"。
    带 `?preview=1` 时不等于后端就绪，演完直接进主界面。
    """
    from .splash import available, render

    if not available():
        raise HTTPException(404, "启动动画没开（SPLASH=off）或资源缺失")
    html = render("/", preview=True)
    if not html:
        raise HTTPException(500, "启动动画资源读取失败")
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    })


# 首页缓存：key = (mtime_ns, size)，变了才重读重拼
_INDEX_CACHE: dict = {"key": None, "html": "", "build": "0"}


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


@app.get("/api/status")
def status():
    ok, msg = CONFIG.ready()
    return {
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
        "skills": [s.public() for s in getattr(state.REGISTRY, "skills", [])],
        "skills_root": str(CONFIG.skills_root),
    }

# 路由挂载：具体路径在前，带 {id} 的在后，静态壳最后。
app.include_router(api_data.router)
app.include_router(api_settings.router)
app.include_router(api_remote.router)
app.include_router(api_models.router)
app.include_router(api_fix.router)
app.include_router(api_skills.router)
app.include_router(api_music.router)
app.include_router(api_voice.router)
app.include_router(api_runs.router)
app.include_router(api_conversations.router)
app.include_router(api_plugins.router)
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
    _n = _PLUGIN_HOST.route_count()
    if _n:
        print(f"[插件] 挂载了 {_n} 条插件接口")
except Exception as _e:  # noqa: BLE001
    print(f"[插件] 接口挂载跳过：{type(_e).__name__}: {_e}")
