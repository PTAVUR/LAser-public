"""Tailscale 探测与 Serve 配置。

只在用户明确开启“跨网络访问”时才调用；不安装客户端、不读密钥，
所有命令都用固定 argv、`shell=False`，并走 `clean_env()`，避免把
`.env` 里的 API Key / 配对码带进子进程。

Tailscale 的 HTTPS 证书由管理台开启（MagicDNS + HTTPS Certificates），
程序只负责：找到 CLI → 确认已登录 → 用 `tailscale serve` 把本机
127.0.0.1 的 HTTP 后端发布到 tailnet。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .childenv import clean_env

_WIN_CANDIDATES = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    r"C:\Program Files (x86)\Tailscale\tailscale.exe",
)


@dataclass(frozen=True)
class TailscaleState:
    installed: bool
    cli: str
    logged_in: bool
    online: bool
    dns_name: str
    tailnet: str
    backend_state: str
    error: str


_CACHE_LOCK = threading.Lock()
_CACHE: tuple[float, TailscaleState | None] = (0.0, None)
_CACHE_SECONDS = 5.0


def find_cli() -> str:
    """找 tailscale 可执行文件；找不到返回空串。"""
    found = shutil.which("tailscale")
    if found:
        return found
    if os.name == "nt":
        for raw in _WIN_CANDIDATES:
            p = Path(raw)
            if p.is_file():
                return str(p)
        # 有些安装器只把目录加进用户 PATH，没有刷新当前进程
        for base in (os.getenv("ProgramFiles"), os.getenv("ProgramFiles(x86)")):
            if base:
                p = Path(base) / "Tailscale" / "tailscale.exe"
                if p.is_file():
                    return str(p)
    return ""


def _run(args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    cli = find_cli()
    if not cli:
        return 127, "", "未找到 tailscale 命令"
    try:
        proc = subprocess.run(  # noqa: S603 —— 固定 argv，不经过 shell
            [cli, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=clean_env(),
            check=False,
            # GUI 版 console=False；不加这个，设置页每次探测都可能闪黑框。
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "Tailscale 命令超时"
    except OSError as e:
        return 1, "", f"{type(e).__name__}: {e}"


def status(force: bool = False) -> TailscaleState:
    """带 5 秒缓存的 Tailscale 状态；设置页会连续读两次，不能每次都起进程。"""
    global _CACHE
    now = time.monotonic()
    with _CACHE_LOCK:
        at, cached = _CACHE
        if not force and cached is not None and now - at < _CACHE_SECONDS:
            return cached
    state = _status_uncached()
    with _CACHE_LOCK:
        _CACHE = (now, state)
    return state


def _status_uncached() -> TailscaleState:
    """解析 `tailscale status --json`；失败时保留可读原因。"""
    cli = find_cli()
    if not cli:
        return TailscaleState(False, "", False, False, "", "", "", "未安装 Tailscale")
    code, out, err = _run(["status", "--json"])
    if code != 0 or not out.strip():
        reason = (err or out or "Tailscale 状态读取失败").strip()
        return TailscaleState(True, cli, False, False, "", "", "", reason[:300])
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        return TailscaleState(True, cli, False, False, "", "", "",
                              f"Tailscale 状态不是 JSON：{e}")
    self_info = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    backend = str(data.get("BackendState") or "").strip()
    dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".")
    online = bool(self_info.get("Online"))
    logged_in = backend == "Running" and bool(dns_name)
    tailnet = str(data.get("MagicDNSSuffix") or "").strip().rstrip(".")
    if not tailnet and dns_name:
        # MagicDNS 名字形如 host.tailXXXX.ts.net；去掉第一段就是 tailnet 后缀。
        tailnet = dns_name.split(".", 1)[1] if "." in dns_name else ""
    err_text = ""
    if not logged_in:
        err_text = {
            "NeedsLogin": "Tailscale 还没登录",
            "Stopped": "Tailscale 已停止",
            "NoState": "Tailscale 尚未启动",
            "NeedsMachineAuth": "这台设备还没在 Tailscale 管理台批准",
        }.get(backend, f"Tailscale 状态：{backend or '未知'}")
        if backend == "Running" and not dns_name:
            err_text = "Tailscale 已连接，但读不到 MagicDNS 机器名（请开启 MagicDNS）"
    return TailscaleState(True, cli, logged_in, online, dns_name, tailnet,
                          backend, err_text)


def serve_status() -> tuple[bool, str]:
    """返回 (命令是否成功, `tailscale serve status` 原文)。

    失败和“没有配置”必须分开：失败时绝不能把它当成空配置继续 `--yes`，
    否则可能在读不到现状的情况下覆盖用户的 Serve 映射。
    """
    code, out, err = _run(["serve", "status"], timeout=8.0)
    if code != 0:
        return False, (err or out or "tailscale serve status 失败").strip()
    return True, out.strip()


def serve_status_text() -> str:
    ok, text = serve_status()
    return text if ok else ""


def _serve_json() -> dict | None:
    """`serve status --json` 的结构化结果；旧版本不支持时返回 None。"""
    code, out, err = _run(["serve", "status", "--json"], timeout=8.0)
    if code != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def find_target_mapping(internal_port: int) -> tuple[str, int] | None:
    """在 Serve 配置里精确找“指向本程序内部端口”的那条映射。

    返回 (主机名, 外部 HTTPS 端口)。这样重启后再次启用时能复用原映射，
    而不是因为文本里出现了自己的 target 就误判失败；也不会猜错端口去关
    用户自己的 443 映射。
    """
    target = f"http://127.0.0.1:{int(internal_port)}".rstrip("/")
    data = _serve_json()
    if not data:
        return None
    web = data.get("Web")
    if not isinstance(web, dict):
        return None
    for key, cfg in web.items():
        host, sep, port_text = str(key).rpartition(":")
        if not sep or not port_text.isdigit():
            continue
        handlers = (cfg or {}).get("Handlers") if isinstance(cfg, dict) else None
        if not isinstance(handlers, dict):
            continue
        for handler in handlers.values():
            if not isinstance(handler, dict):
                continue
            proxy = str(handler.get("Proxy") or "").rstrip("/")
            if proxy == target:
                return host, int(port_text)
    return None


def _port_in_use(text: str, port: int) -> bool:
    """粗判 Serve 文本里是否已经占用某个 HTTPS 端口。"""
    if not text:
        return False
    if port == 443:
        # 只要有任何 https:// 映射，就不碰 443；显式 :443 也算占用。
        return bool(re.search(r"https://", text))
    return f":{port}" in text


def _pick_port(existing: str, preferred: tuple[int, ...]) -> int:
    """优先 443；已有其他 Serve 配置时避开它，改用 9443+；全占用返回 0。"""
    if not existing:
        return 443
    for port in preferred:
        if not _port_in_use(existing, port):
            return port
    return 0


def url_for(dns_name: str, port: int) -> str:
    name = (dns_name or "").strip().rstrip(".")
    if not name:
        return ""
    return f"https://{name}" if port == 443 else f"https://{name}:{port}"


def ensure_serve(internal_port: int, preferred: tuple[int, ...] = (443, 9443, 9444, 9445)) -> dict:
    """把本机 HTTP 后端发布到 tailnet，返回 {ok,url,port,error}。

    不动已有配置：如果 `serve status` 已经是空，才用 443；否则避开已占用端口。
    如果当前 Serve 已经指向我们的端口，直接复用（端口未知时按 443 处理）。
    """
    st = status(force=True)
    if not st.installed:
        return {"ok": False, "url": "", "port": 0, "error": st.error}
    if not st.logged_in:
        return {"ok": False, "url": "", "port": 0, "error": st.error or "Tailscale 未登录"}
    status_ok, existing = serve_status()
    if not status_ok:
        return {"ok": False, "url": "", "port": 0,
                "error": "无法读取现有 Tailscale Serve 配置，已停止自动覆盖：" + existing[:300]}
    target = f"http://127.0.0.1:{int(internal_port)}"
    found = find_target_mapping(internal_port)
    if found:
        host, port = found
        return {"ok": True, "url": url_for(host or st.dns_name, port),
                "port": port, "error": ""}
    if target in existing:
        # 旧版 CLI 不支持 --json 时才走到这里：文本里已经指向本程序，但
        # 无法安全判断对应哪个外部端口（可能还有用户自己的 443 映射）。
        # 宁可让用户手动确认，也不猜端口。
        return {"ok": False, "url": "", "port": 0,
                "error": "Serve 里已经有指向本程序的映射；为避免误关别的端口，请先手动检查 tailscale serve status。"}
    port = _pick_port(existing, preferred)
    if not port:
        return {"ok": False, "url": "", "port": 0,
                "error": "443/9443/9444/9445 都已被 Serve 占用，未自动覆盖。"}
    code, out, err = _run([
        "serve", "--bg", "--yes", f"--https={port}", target,
    ], timeout=20.0)
    if code != 0:
        reason = (err or out or "tailscale serve 失败").strip()
        return {"ok": False, "url": "", "port": port, "error": reason[:400]}
    return {"ok": True, "url": url_for(st.dns_name, port), "port": port, "error": ""}


def disable_serve(port: int, internal_port: int) -> dict:
    """只关闭本程序在指定端口上的映射，不 reset 其他 Serve 配置。"""
    if not port:
        return {"ok": False, "error": "没有记录 Tailscale Serve 端口"}
    # 按“端口 + 本程序 target”关闭，不碰同端口下用户自己的 path。
    target = f"http://127.0.0.1:{int(internal_port)}"
    code, out, err = _run([
        "serve", f"--https={int(port)}", target, "off",
    ], timeout=15.0)
    if code != 0:
        reason = (err or out or "tailscale serve 关闭失败").strip()
        return {"ok": False, "error": reason[:400]}
    return {"ok": True, "error": ""}
