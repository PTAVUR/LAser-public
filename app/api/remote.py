"""远程访问（2026-11-26 M0）：手机 / 局域网浏览器连电脑上的 LAser。

设计三句话：
1. **默认一切与本机无异** —— `REMOTE_ACCESS` 没开时这个模块就是死的，
   `server.py` 的本机校验（Host/Origin 白名单）原样生效；
2. 开了之后，**非本机来源的每个请求都要会话 Cookie**（`/login` 一族除外）：
   `/api/file` 能读走整个工作区、`/api/run` 能花你的额度 —— 这不是可以
   裸奔的端口。校验在 `server.py` 的中间件里做，这里只管发 cookie；
3. 会话是**无状态的 HMAC 签名 Cookie，密钥就是配对码本身** ——
   配对码一换，所有旧会话立即失效，这就是"重置踢线"，不需要会话表。

为什么不用 starlette 的 SessionMiddleware：它要会话字典、要另存一个
secret（谁保管 secret 又是一个问题）；这里密钥=配对码，旋转即撤销，
代码不到三十行，并且登录失败限速也在同一处看住。
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import socket
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import remote_confirm, state, tailscale
from ..config import CONFIG, apply_remote_settings, mask_secret
from ..remote_policy import LEASE, audit

router = APIRouter()

COOKIE = "laser_session"
SESSION_DAYS = 30.0

# 本机来源：桌面窗（127.0.0.1）、自测 TestClient（testclient）、
# IPv6 回环。服务默认只绑回环，这几个来源不需要会话。
LOCAL_PEERS = {"127.0.0.1", "::1", "localhost", "testclient"}


def peer_loopback(request: Request) -> bool:
    """只看 TCP 来源是不是回环，**不看代理头**（用于判断能否信任代理头）。"""
    try:
        host = (request.client.host or "") if request.client else ""
    except Exception:  # noqa: BLE001
        host = ""
    return host in LOCAL_PEERS


def _first_header(value: str) -> str:
    return (value or "").split(",", 1)[0].strip()


def proxy_scheme(request: Request) -> str:
    """浏览器看到的 scheme。

    只有请求确实来自本机回环（Tailscale Serve / 本机 nginx）时才信
    `X-Forwarded-Proto` / `Forwarded`；公网直连伪造这个头不会让它变成 https。
    """
    if peer_loopback(request):
        proto = _first_header(request.headers.get("x-forwarded-proto")).lower()
        if not proto:
            fwd = request.headers.get("forwarded") or ""
            m = re.search(r"(?i)(?:^|;)\s*proto=\"?([^;\",]+)", fwd)
            if m:
                proto = m.group(1).strip().lower()
        if proto in ("http", "https"):
            return proto
    return request.url.scheme


def proxy_host(request: Request) -> str:
    """浏览器看到的 Host（含端口）；代理没给 X-Forwarded-Host 就用 Host。"""
    if peer_loopback(request):
        fh = _first_header(request.headers.get("x-forwarded-host"))
        if not fh:
            fwd = request.headers.get("forwarded") or ""
            m = re.search(r"(?i)(?:^|;)\s*host=\"?([^;\",]+)", fwd)
            if m:
                fh = m.group(1).strip()
        if fh:
            return fh
    return request.headers.get("host") or request.url.netloc


def peer_local(request: Request) -> bool:
    """这个请求是不是从本机发来的（桌面窗 / 自测 / 插件回调）。

    注意：**带反向代理头就不能再算本机**。Tailscale Serve / nginx 把公网
    请求转到 127.0.0.1 时，TCP 来源看起来就是本机；如果只看 client.host，
    手机请求会被当成桌面窗，直接绕过会话 Cookie。代理头是"这请求经过转发"
    的明确信号，一律按远程处理（失败关闭）。

    这个函数**只回答“来源是否回环、是否可信代理”**，不能拿来当授权判断：
    本机 nginx 不写 `X-Forwarded-*` 时，远程请求也是 127.0.0.1。桌面权限
    一律走 `desktop_ok()`。
    """
    try:
        for name in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                     "forwarded", "x-real-ip"):
            if (request.headers.get(name) or "").strip():
                return False
    except Exception:  # noqa: BLE001 —— client 元组残缺时按"来源不明"处理
        return False
    return peer_loopback(request)


def desktop_ok(request: Request) -> bool:
    """请求是否拥有桌面权限：TestClient，或桌面入口种下的 HttpOnly Cookie。

    不能只看 TCP 来源是不是回环 —— 本机反向代理（nginx / Tailscale Serve）
    默认不改写完的转发头时，手机请求的 client.host 也是 127.0.0.1。桌面权限
    只认启动入口 `/__desktop?t=...` 发下的进程级 Cookie；这个 Cookie 不是
    普通远程会话，不能由登录配对码换出来。
    """
    try:
        peer = (request.client.host or "") if request.client else ""
    except Exception:  # noqa: BLE001
        peer = ""
    if peer == "testclient":
        return True
    got = (request.cookies.get(state.DESKTOP_COOKIE) or "").strip()
    want = (state.DESKTOP_COOKIE_VALUE or "").strip()
    return bool(got and want and hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8")))


def desktop_authorized(request: Request) -> bool:
    """桌面 Cookie + 真实回环来源，才算本机高权限。

    `desktop_ok` 只回答“有没有桌面 Cookie”。如果 Cookie 被导出/复制到另一台
    设备，单看它会把远程请求当成桌面。配对码、租约、确认队列这类高危操作
    再要求 TCP 来源是回环（TestClient 也算），失败关闭。
    """
    return desktop_ok(request) and peer_loopback(request)


# ── 会话：exp 时间戳 + HMAC（密钥=配对码），无状态 ──────────────────

def _mac(data: str) -> str:
    key = (CONFIG.remote_token or "").encode("utf-8")
    return hmac.new(key, data.encode("utf-8"), hashlib.sha256).hexdigest()


def session_cookie_value() -> str:
    exp = int(time.time() + SESSION_DAYS * 86400)
    return f"{exp}.{_mac(str(exp))}"


def session_ok(request: Request) -> bool:
    # 没配配对码 = 没有锁。此时任何用空密钥签出来的 Cookie 都能过 ——
    # 必须失败关闭，等设置页/手写 .env 补上一把钥匙。
    if not (CONFIG.remote_token or "").strip():
        return False
    val = (request.cookies.get(COOKIE) or "").strip()
    exp, _, mac = val.partition(".")
    # 先限长再 int：Python 3.11 对超长数字串会抛 ValueError，不能变成 500。
    if not exp.isdigit() or len(exp) > 12 or not mac:
        return False
    try:
        expires = int(exp)
    except ValueError:
        return False
    if expires < time.time():
        return False
    # 常量时间比较：会话值是可伪造输入，不许走短路比较
    return hmac.compare_digest(mac.encode("utf-8"), _mac(exp).encode("utf-8"))


# ── 登录失败限速：按来源 IP 记账，窗口 5 分钟 5 次 ──────────────────
# 没必要上持久化：目标只是不让"在线爆破配对码"变成现实，
# 重启清零可接受（配对码本身是 12 位十六进制，爆破窗口本来就关着）。

_FAILS: dict[str, list[float]] = {}
_FAIL_LOCK = threading.Lock()
_FAIL_WINDOW = 300.0
_FAIL_MAX = 5
# 来源 IP 是外部输入，不能让它把内存撑大：上限之外只保留仍在窗口内的桶。
_FAIL_MAX_KEYS = 2048


def _prune_fails(now: float) -> None:
    """清掉已经过了限速窗口的来源（调用方必须持有 _FAIL_LOCK）。"""
    stale = [k for k, v in _FAILS.items()
             if not v or now - v[-1] >= _FAIL_WINDOW]
    for k in stale:
        _FAILS.pop(k, None)


def _peer_locked(peer: str) -> bool:
    peer = str(peer or "?")[:64]
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILS.get(peer, []) if now - t < _FAIL_WINDOW]
        # 空桶不落账：没失败过的来源不该占一个 key。
        if hits:
            _FAILS[peer] = hits
        else:
            _FAILS.pop(peer, None)
        if len(_FAILS) > _FAIL_MAX_KEYS:
            _prune_fails(now)
        return len(hits) >= _FAIL_MAX


def _note_fail(peer: str) -> None:
    peer = str(peer or "?")[:64]
    now = time.time()
    with _FAIL_LOCK:
        if peer not in _FAILS and len(_FAILS) >= _FAIL_MAX_KEYS:
            _prune_fails(now)
            if len(_FAILS) >= _FAIL_MAX_KEYS:
                oldest = min(_FAILS, key=lambda k: _FAILS[k][-1])
                _FAILS.pop(oldest, None)
        _FAILS.setdefault(peer, []).append(now)


def _note_ok(peer: str) -> None:
    with _FAIL_LOCK:
        _FAILS.pop(str(peer or "?")[:64], None)


def _peer(request: Request) -> str:
    # Tailscale Serve/nginx 转到回环时，真实设备在 X-Forwarded-For；
    # 不取它会让所有手机共用一个限速桶，一台输错锁死全部。
    try:
        if peer_loopback(request):
            for name in ("x-forwarded-for", "x-real-ip"):
                value = _first_header(request.headers.get(name) or "")
                if value:
                    return value[:64]
        return ((request.client.host or "?") if request.client else "?")[:64]
    except Exception:  # noqa: BLE001
        return "?"


# ── 路由 ────────────────────────────────────────────────────────────

@router.get("/login")
def login_page(request: Request):
    """配对登录页。不需要会话 —— 它就是换会话的地方。

    已经登录（且不是点了新的配对链接）就直接进主界面：否则手机按返回键
    会回到登录表单，看起来像"掉登录了"。

    与首页同一条纪律：no-store。配对码可能出现在 URL 的 `?t=` 里
    （配对链接直达），页面自己读完就 `history.replaceState` 抹掉，
    别让它留在地址栏和后退栈里。
    """
    if (not request.query_params.get("t")
            and not request.query_params.get("pair")
            and session_ok(request)):
        return RedirectResponse("/", status_code=302)
    path = CONFIG.web_dir / "login.html"
    try:
        html = path.read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(500, "web/login.html 缺失") from None
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "SAMEORIGIN",
        "Content-Security-Policy": "frame-ancestors 'self'",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/auth/login")
def auth_login(payload: dict, request: Request, response: Response):
    """配对码换会话 Cookie。错码只报"不对"，不提示长度/格式（少给观察者信息）。"""
    peer = _peer(request)
    if _peer_locked(peer):
        raise HTTPException(429, "尝试次数太多，请 5 分钟后再试。")
    token = str((payload or {}).get("token") or "").strip()
    want = (CONFIG.remote_token or "").strip()
    if not want or not token or not hmac.compare_digest(token.encode("utf-8"), want.encode("utf-8")):
        _note_fail(peer)
        raise HTTPException(401, "配对码不对。到电脑的「设置 → 远程」里查看或重新生成。")
    _note_ok(peer)
    response.set_cookie(
        COOKIE, session_cookie_value(),
        max_age=int(SESSION_DAYS * 86400),
        httponly=True, samesite="strict", path="/",
        # 走 https（Tailscale Serve / 反代）时带上 Secure；局域网 http 不能带，
        # 否则浏览器根本不会回传，手机直接登不进去。
        secure=proxy_scheme(request) == "https",
    )
    return {"ok": True, "days": int(SESSION_DAYS)}


@router.post("/auth/logout")
def auth_logout(request: Request, response: Response):
    """登出就是删 Cookie；无状态会话没有服务端可清的东西。"""
    response.delete_cookie(
        COOKIE, path="/",
        # 与登录时的 Secure 属性保持一致：https 下删的也是 Secure 那颗
        secure=proxy_scheme(request) == "https",
    )
    return {"ok": True}


def _lan_ip() -> str:
    """本机局域网 IPv4（只从主机名解析结果里挑，不发起外网连接）。

    优先 RFC1918 网段；198.18/15 是代理/测试网段，Radmin 这类虚拟网卡
    排在后面。返回空串表示没找到。
    """
    infos = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        pass
    # Windows 上 getaddrinfo(主机名) 有时只返回一个地址；补一次
    # gethostbyname_ex，和 security/tls.local_ipv4_addresses 的口径一致。
    extra: list[str] = []
    try:
        _, _, extra = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        pass
    best: tuple[int, str] | None = None
    candidates = [str(info[4][0]).split("%")[0] for info in infos] + list(extra)
    for ip in candidates:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        if addr in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if addr in ipaddress.ip_network("10.0.0.0/8"):
            score = 0
        elif addr in ipaddress.ip_network("192.168.0.0/16"):
            score = 1
        elif addr in ipaddress.ip_network("172.16.0.0/12"):
            score = 2
        elif addr.is_private:
            score = 3
        else:
            score = 4
        if best is None or score < best[0]:
            best = (score, ip)
    return best[1] if best else ""


def _auto_tls_active() -> bool:
    """当前 leaf 是否就是自动证书；手动证书时不能发旧 CA。"""
    try:
        from ..security.tls import LEAF_CERT_FILE, default_home

        active = Path(CONFIG.remote_tls_cert).resolve()
        auto = (default_home() / LEAF_CERT_FILE).resolve()
        return active == auto and active.is_file()
    except Exception:  # noqa: BLE001
        return False


@router.get("/api/remote/status")
def remote_status(request: Request):
    """远程访问的当前状态（中间件已保证：本机来源或已登录才能到这）。"""
    lan_ip = _lan_ip()
    lan_port = int(getattr(CONFIG, "remote_lan_port", 8443) or 8443)
    ts = tailscale.status()
    ts_port = int(getattr(CONFIG, "remote_tailscale_port", 0) or 0)
    ts_url = (tailscale.url_for(ts.dns_name, ts_port)
              if ts.dns_name and ts_port else "")
    mode = str(getattr(CONFIG, "remote_mode", "auto") or "auto")
    tls_ready = False
    tls_error = ""
    if (getattr(CONFIG, "remote_tls_cert", "")
            and getattr(CONFIG, "remote_tls_key", "")):
        try:
            from ..security.tls import validate_material

            tls_ready, tls_error = validate_material(
                Path(CONFIG.remote_tls_cert), Path(CONFIG.remote_tls_key))
        except Exception as e:  # noqa: BLE001
            tls_error = f"{type(e).__name__}: {e}"
    resp = {
        "enabled": bool(CONFIG.remote_access),
        # 前端用它决定要不要显示管理按钮：桌面 Cookie 才是真的本机窗口。
        "local": desktop_authorized(request),
        "token_masked": mask_secret(CONFIG.remote_token),
        "lan_ip": lan_ip,
        "lan_url": (f"https://{lan_ip}:{lan_port}"
                    if lan_ip and mode != "tailscale" and tls_ready else ""),
        "lan_port": lan_port,
        "mode": mode,
        "tls_auto": bool(getattr(CONFIG, "remote_tls_auto", True)),
        "tls_ready": tls_ready,
        "tls_error": tls_error,
        "tailscale": {
            "installed": ts.installed,
            "logged_in": ts.logged_in,
            "online": ts.online,
            "dns_name": ts.dns_name,
            "tailnet": ts.tailnet,
            "error": ts.error,
        },
        "tailscale_url": ts_url,
        "tailscale_port": ts_port,
        "write": LEASE.status(),
        "bound": bool(getattr(CONFIG, "remote_bound", False)),
        # 真实监听状态；配置开启但 HTTPS 绑定失败时不能显示成“已绑定”。
        "bind": (f"0.0.0.0:{lan_port}"
                 if getattr(CONFIG, "remote_bound", False) else "127.0.0.1"),
    }
    return JSONResponse(content=resp, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    })


@router.get("/api/remote/ca.crt")
def remote_ca_cert():
    """下载本机 CA 证书（公开材料，不含私钥）。

    浏览器首次访问 LAN 地址时需要安装它；LAser App 用配对 payload 里的
    CA 指纹/公钥，不需要用户手动装。允许未登录取，因为登录前就要用。
    """
    from ..security.tls import CA_CERT_FILE, default_home

    if not _auto_tls_active():
        raise HTTPException(404, "当前使用的是手动证书，没有可下载的自动 CA")
    path = default_home() / CA_CERT_FILE
    if not path.is_file():
        raise HTTPException(404, "当前没有自动生成的本地 CA 证书")
    return Response(
        path.read_bytes(),
        media_type="application/x-x509-ca-cert",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Content-Disposition": 'attachment; filename="laser-local-ca.crt"',
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/api/remote/lease")
def remote_lease_get():
    """当前临时写入租约（登录后的远程也能看倒计时）。"""
    return {"ok": True, **LEASE.status()}


@router.post("/api/remote/lease")
def remote_lease_set(payload: dict, request: Request):
    """开启/关闭远程写入租约。只能桌面窗口操作。"""
    if not desktop_authorized(request):
        audit("remote.lease", False, peer=_peer(request), path="/api/remote/lease",
              detail="非本机尝试修改租约")
        raise HTTPException(403, "远程写入只能在电脑本机上开启/关闭")
    enabled = (payload or {}).get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "enabled 必须是布尔值")
    seconds = (payload or {}).get("seconds", 1800)
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        raise HTTPException(400, "seconds 必须是整数") from None
    state = LEASE.enable(seconds) if enabled else LEASE.disable()
    audit("remote.lease", True, peer=_peer(request), path="/api/remote/lease",
          detail=f"enabled={enabled} seconds={seconds}")
    return {"ok": True, **state}


@router.get("/api/remote/actions")
def remote_actions(request: Request):
    """电脑端轮询：有哪些远程高风险动作在等确认。"""
    if not desktop_authorized(request):
        raise HTTPException(403, "远程动作确认只能在电脑本机查看")
    return {"items": remote_confirm.pending()}


@router.post("/api/remote/actions/{action_id}")
def remote_action_resolve(action_id: str, payload: dict, request: Request):
    if not desktop_authorized(request):
        raise HTTPException(403, "远程动作确认只能在电脑本机操作")
    approve = (payload or {}).get("approve")
    if not isinstance(approve, bool):
        raise HTTPException(400, "approve 必须是布尔值")
    ok = remote_confirm.resolve(action_id, approve)
    if not ok:
        raise HTTPException(404, "这个动作已经结束或不存在")
    audit("remote.action", approve, peer=_peer(request),
          path="/api/remote/actions", detail=f"{action_id} approve={approve}")
    return {"ok": True, "approved": approve}


@router.post("/api/remote/tailscale")
def remote_tailscale_set(payload: dict, request: Request):
    """检测/启用/关闭 Tailscale Serve。只能电脑本机操作。

    `enable` 使用当前请求所在的内部 HTTP 端口（桌面本机调用就是
    uvicorn 的 loopback 端口），不会把 LAN 的 8443 当成后端。
    """
    if not desktop_authorized(request):
        audit("remote.tailscale", False, peer=_peer(request),
              path="/api/remote/tailscale", detail="非本机尝试修改 Tailscale")
        raise HTTPException(403, "Tailscale 设置只能在电脑本机上修改")
    action = str((payload or {}).get("action") or "status").strip().lower()
    if (action == "enable"
            and str(getattr(CONFIG, "remote_mode", "auto")) == "lan"):
        raise HTTPException(400, "当前访问模式是「只用 LAN」，不会启用 Tailscale。")
    if action == "status":
        st = tailscale.status()
        return {
            "ok": True,
            "installed": st.installed,
            "logged_in": st.logged_in,
            "online": st.online,
            "dns_name": st.dns_name,
            "tailnet": st.tailnet,
            "error": st.error,
            "serve": tailscale.serve_status_text(),
        }
    internal_port = int(getattr(state, "SERVER_PORT", 0) or request.url.port or CONFIG.port or 0)
    if action == "enable":
        # 上次内部端口与这次不同（8000 被占时会临时换端口）：先把旧 target
        # 的映射摘掉，避免 Serve 里留下一条指向死端口的记录。
        saved_port = int(getattr(CONFIG, "remote_tailscale_port", 0) or 0)
        saved_internal = int(getattr(CONFIG, "remote_tailscale_internal_port", 0) or 0)
        if saved_port and saved_internal and saved_internal != internal_port:
            try:
                tailscale.disable_serve(saved_port, saved_internal)
            except Exception:  # noqa: BLE001 —— 清理失败不挡新映射
                pass
        got = tailscale.ensure_serve(internal_port)
        if got.get("ok"):
            try:
                apply_remote_settings(
                    tailscale_port=int(got.get("port") or 443),
                    tailscale_internal_port=internal_port,
                )
            except (OSError, ValueError):
                object.__setattr__(CONFIG, "remote_tailscale_port",
                                   int(got.get("port") or 443))
                object.__setattr__(CONFIG, "remote_tailscale_internal_port",
                                   internal_port)
        audit("remote.tailscale.enable", bool(got.get("ok")), peer=_peer(request),
              path="/api/remote/tailscale", detail=str(got.get("error") or ""))
        return {"ok": bool(got.get("ok")), **got}
    if action == "disable":
        port = int(getattr(CONFIG, "remote_tailscale_port", 0) or 0)
        saved_internal = int(getattr(CONFIG, "remote_tailscale_internal_port", 0) or 0)
        got = tailscale.disable_serve(port, saved_internal or internal_port)
        if got.get("ok"):
            try:
                apply_remote_settings(tailscale_port=0, tailscale_internal_port=0)
            except (OSError, ValueError):
                object.__setattr__(CONFIG, "remote_tailscale_port", 0)
                object.__setattr__(CONFIG, "remote_tailscale_internal_port", 0)
        audit("remote.tailscale.disable", bool(got.get("ok")), peer=_peer(request),
              path="/api/remote/tailscale", detail=str(got.get("error") or ""))
        return {"ok": bool(got.get("ok")), **got}
    raise HTTPException(400, "action 只能是 status / enable / disable")


@router.post("/api/remote/pair")
def remote_pair(payload: dict, request: Request):
    """返回配对码明文，用于拼「配对链接」。**仅桌面窗口**：
    已登录的手机也不行 —— 拿到明文就等于拿到钥匙，这扇门只在电脑上开。
    `regenerate=true` 顺手换新码（旧会话全部失效）。
    """
    if not desktop_authorized(request):
        raise HTTPException(403, "配对码只在电脑本机上查看/生成")
    if (payload or {}).get("regenerate"):
        apply_remote_settings(regenerate=True)
    token = (CONFIG.remote_token or "").strip()
    if not token:
        # 没码就现生成一把（开了远程却没锁的情况在这里兜住）
        apply_remote_settings(regenerate=True)
        token = (CONFIG.remote_token or "").strip()
    lan_ip = _lan_ip()
    lan_port = int(getattr(CONFIG, "remote_lan_port", 8443) or 8443)
    mode = str(getattr(CONFIG, "remote_mode", "auto") or "auto")
    ts = tailscale.status()
    ts_port = int(getattr(CONFIG, "remote_tailscale_port", 0) or 0)
    ca_fp = ""
    tls_fp = ""
    if _auto_tls_active():
        try:
            from ..security.tls import CA_CERT_FILE, default_home, fingerprint_file

            ca_fp = fingerprint_file(default_home() / CA_CERT_FILE)
        except Exception:  # noqa: BLE001 —— 手动证书/旧配置没有本地 CA
            ca_fp = ""
    try:
        from ..security.tls import fingerprint_file

        if getattr(CONFIG, "remote_tls_cert", ""):
            tls_fp = fingerprint_file(Path(CONFIG.remote_tls_cert))
    except Exception:  # noqa: BLE001
        tls_fp = ""
    return {
        "ok": True,
        "token": token,
        "lan_url": (f"https://{lan_ip}:{lan_port}"
                    if lan_ip and mode != "tailscale" else ""),
        "tailscale_url": (tailscale.url_for(ts.dns_name, ts_port)
                          if ts.dns_name and ts_port else ""),
        "ca_fingerprint": ca_fp,
        "tls_fingerprint": tls_fp,
        "mode": mode,
    }


@router.post("/api/settings/remote")
def save_remote_settings(payload: dict, request: Request):
    """设置页「远程」分组的保存口。仅桌面窗口：远程访问的开关不该被手机改。"""
    if not desktop_authorized(request):
        raise HTTPException(403, "远程访问的设置只在电脑本机上改")
    enabled = payload.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(400, "enabled 必须是布尔值")
    if enabled is False:
        # 关闭时立即撤销租约/待确认，并换码让所有旧会话失效；
        # HTTPS listener 会拒绝新请求，进程重启后连监听也收回。
        LEASE.disable()
        remote_confirm.cancel_all()
        # 只关本程序自己的 Serve 映射，避免远程开关关了、tailnet 仍能打进来。
        port = int(getattr(CONFIG, "remote_tailscale_port", 0) or 0)
        inner = int(getattr(CONFIG, "remote_tailscale_internal_port", 0)
                    or getattr(state, "SERVER_PORT", 0) or 0)
        if port:
            try:
                tailscale.disable_serve(port, inner)
            except Exception:  # noqa: BLE001
                pass
    try:
        apply_remote_settings(
            enabled=None if enabled is None else bool(enabled),
            regenerate=bool((payload or {}).get("regenerate")) or (enabled is False),
            mode=(payload or {}).get("mode"),
            tailscale_port=0 if enabled is False else None,
            tailscale_internal_port=0 if enabled is False else None,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, **CONFIG.public()}


def _qr_response(link: str, request: Request | None) -> Response:
    if request is not None and not desktop_authorized(request):
        raise HTTPException(403, "配对二维码只在电脑本机上生成")
    link = (link or "").strip()
    if (not link or len(link) > 512
            or not (link.startswith("http://") or link.startswith("https://"))):
        raise HTTPException(400, "link 必须是 http(s) 地址")
    try:
        from urllib.parse import urlparse

        if (urlparse(link).hostname or "") == "":
            raise HTTPException(400, "link 的主机名不合法")
        import io

        import qrcode
        from qrcode.image.svg import SvgPathImage

        q = qrcode.QRCode(border=2, box_size=8,
                          error_correction=qrcode.constants.ERROR_CORRECT_M)
        q.add_data(link)
        q.make()
        buf = io.BytesIO()
        q.make_image(image_factory=SvgPathImage).save(buf)
        return Response(
            buf.getvalue(),
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )
    except HTTPException:
        raise
    except ImportError as e:  # 懒依赖：没装就明说怎么装
        raise HTTPException(500, "服务端缺少 qrcode 库：在程序环境里 pip install qrcode") from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"二维码生成失败：{type(e).__name__}: {e}") from e


@router.get("/api/remote/qr")
def remote_qr(link: str = "", request: Request = None):
    """GET 保留给旧客户端/自测；新前端用 POST，避免明文配对码进代理日志。"""
    return _qr_response(link, request)


@router.post("/api/remote/qr")
def remote_qr_post(payload: dict, request: Request):
    """二维码生成（POST）：链接在请求体里，不进 URL/反代访问日志。"""
    return _qr_response(str((payload or {}).get("link") or ""), request)
