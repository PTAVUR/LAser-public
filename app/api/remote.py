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

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import CONFIG, apply_remote_settings, mask_secret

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
        if fh:
            return fh
    return request.headers.get("host") or request.url.netloc


def peer_local(request: Request) -> bool:
    """这个请求是不是从本机发来的（桌面窗 / 自测 / 插件回调）。

    注意：**带反向代理头就不能再算本机**。Tailscale Serve / nginx 把公网
    请求转到 127.0.0.1 时，TCP 来源看起来就是本机；如果只看 client.host，
    手机请求会被当成桌面窗，直接绕过会话 Cookie。代理头是"这请求经过转发"
    的明确信号，一律按远程处理（失败关闭）。
    """
    try:
        for name in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                     "forwarded", "x-real-ip"):
            if (request.headers.get(name) or "").strip():
                return False
    except Exception:  # noqa: BLE001 —— client 元组残缺时按"来源不明"处理
        return False
    return peer_loopback(request)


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
    if not exp.isdigit() or not mac:
        return False
    if int(exp) < time.time():
        return False
    # 常量时间比较：会话值是可伪造输入，不许走短路比较
    return hmac.compare_digest(mac, _mac(exp))


# ── 登录失败限速：按来源 IP 记账，窗口 5 分钟 5 次 ──────────────────
# 没必要上持久化：目标只是不让"在线爆破配对码"变成现实，
# 重启清零可接受（配对码本身是 12 位十六进制，爆破窗口本来就关着）。

_FAILS: dict[str, list[float]] = {}
_FAIL_LOCK = threading.Lock()
_FAIL_WINDOW = 300.0
_FAIL_MAX = 5


def _peer_locked(peer: str) -> bool:
    with _FAIL_LOCK:
        hits = [t for t in _FAILS.get(peer, []) if time.time() - t < _FAIL_WINDOW]
        _FAILS[peer] = hits
        return len(hits) >= _FAIL_MAX


def _note_fail(peer: str) -> None:
    with _FAIL_LOCK:
        _FAILS.setdefault(peer, []).append(time.time())


def _note_ok(peer: str) -> None:
    with _FAIL_LOCK:
        _FAILS.pop(peer, None)


def _peer(request: Request) -> str:
    try:
        return (request.client.host or "?") if request.client else "?"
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
    if not want or not token or not hmac.compare_digest(token, want):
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
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return ""
    best: tuple[int, str] | None = None
    for info in infos:
        ip = str(info[4][0]).split("%")[0]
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


@router.get("/api/remote/status")
def remote_status():
    """远程访问的当前状态（中间件已保证：本机来源或已登录才能到这）。"""
    return {
        "enabled": bool(CONFIG.remote_access),
        "token_masked": mask_secret(CONFIG.remote_token),
        "lan_ip": _lan_ip(),
        # 绑定要重启才生效 —— 状态里如实说，别让界面显示一个假象。
        "bind": "0.0.0.0（需重启生效）" if CONFIG.remote_access else "127.0.0.1",
    }


@router.post("/api/remote/pair")
def remote_pair(payload: dict, request: Request):
    """返回配对码明文，用于拼「配对链接」。**仅本机来源**：
    已登录的手机也不行 —— 拿到明文就等于拿到钥匙，这扇门只在电脑上开。
    `regenerate=true` 顺手换新码（旧会话全部失效）。
    """
    if not peer_local(request):
        raise HTTPException(403, "配对码只在电脑本机上查看/生成")
    if (payload or {}).get("regenerate"):
        apply_remote_settings(regenerate=True)
    token = (CONFIG.remote_token or "").strip()
    if not token:
        # 没码就现生成一把（开了远程却没锁的情况在这里兜住）
        apply_remote_settings(regenerate=True)
        token = (CONFIG.remote_token or "").strip()
    return {"ok": True, "token": token}


@router.post("/api/settings/remote")
def save_remote_settings(payload: dict, request: Request):
    """设置页「远程」分组的保存口。仅本机：远程访问的开关不该被手机改。"""
    if not peer_local(request):
        raise HTTPException(403, "远程访问的设置只在电脑本机上改")
    enabled = payload.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(400, "enabled 必须是布尔值")
    apply_remote_settings(
        enabled=None if enabled is None else bool(enabled),
        regenerate=bool((payload or {}).get("regenerate")),
    )
    return {"ok": True, **CONFIG.public()}


def _qr_response(link: str, request: Request | None) -> Response:
    if request is not None and not peer_local(request):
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
