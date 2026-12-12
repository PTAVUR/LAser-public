"""OpenDesign 桥接：安装探测 + 本地 daemon + 最小 MCP stdio 客户端。

设计取舍：
- 不把 OpenDesign 打进 LAser。用户自己安装 OpenDesign，LAser 只做桥。
- 探测只扫用户选中的目录及下两层；找到 `Open Design.exe` 或 `od.cmd/od.exe`
  后，再按安装包的已知相对路径找 daemon CLI。
- MCP 用 stdio JSON-RPC，不引入额外 Python 依赖；进程只在本机回环上代理
  OpenDesign daemon，不把用户项目上传到第三方。
- MCP 服务器由 OpenDesign 自己提供（`od mcp` 或打包的 `Open Design.exe` +
  `daemon-cli.mjs`）。LAser 不复制它的代码，只通过协议调用。

外部来源：OpenDesign（nexu-io/open-design，Apache-2.0）的 CLI/MCP 协议。
本文件是 LAser 自己的探测、启动和 JSON-RPC 客户端实现。
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import CONFIG

MAX_DEPTH = 2
OD_PROBE_TOKEN = "open-design-cli:mcp-install:v1"
DEFAULT_DAEMON = "http://127.0.0.1:7456"
_OD_NAMES = {"od.exe", "od.cmd", "od.bat", "od.ps1"}
_EXE_NAMES = {"open design.exe", "opendesign.exe", "open-design.exe"}
_SKIP_DIRS = {
    ".git", ".svn", ".hg", "__pycache__", ".cache", ".tmp", "temp",
    "logs", "log", "dist", "build", ".venv", "venv", "node_modules",
    ".next", ".pnpm-store",
}
_MCP_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


class OpenDesignError(RuntimeError):
    """给界面/工具看的可读错误。"""


@dataclass
class Install:
    home: Path
    kind: str                 # od | exe
    program: Path
    daemon_cli: Path | None = None
    package_json: Path | None = None
    version: str = ""

    def public(self) -> dict:
        return {
            "home": str(self.home),
            "kind": self.kind,
            "program": str(self.program),
            "daemon_cli": str(self.daemon_cli) if self.daemon_cli else "",
            "version": self.version,
        }


@dataclass
class State:
    install: Install | None = None
    client: "MCPClient | None" = None
    daemon_url: str = DEFAULT_DAEMON
    tools: list[dict] = field(default_factory=list)
    error: str = ""
    daemon_proc: subprocess.Popen | None = None


_STATE = State()
_LOCK = threading.RLock()


def _spawn_argv(command: str | Path, args: list[str]) -> list[str]:
    path = str(command)
    suffix = Path(path).suffix.lower()
    if suffix in (".cmd", ".bat"):
        return ["cmd.exe", "/d", "/s", "/c", subprocess.list2cmdline([path, *args])]
    if suffix == ".ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", path, *args]
    return [path, *args]


def _run_capture(argv: list[str], timeout: float = 15.0,
                 env: dict | None = None) -> subprocess.CompletedProcess:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout, creationflags=flags,
        env=env or None,
    )


def _probe_od(path: Path) -> bool:
    try:
        cp = _run_capture(
            _spawn_argv(path, ["mcp", "install", "--open-design-cli-probe"]),
            timeout=12,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return OD_PROBE_TOKEN in ((cp.stdout or "") + (cp.stderr or ""))


def _package_meta(exe: Path) -> tuple[bool, Path | None, str]:
    base = exe.parent
    for rel in ("resources/app/package.json",
                "resources/app/prebundled/package.json",
                "package.json"):
        p = base / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        name = " ".join(str(data.get(k) or "") for k in
                        ("name", "productName", "description")).lower()
        if "open-design" in name or "open design" in name or "opendesign" in name:
            return True, p, str(data.get("version") or "")
    # 打包的 asar 内部 package.json 读不到，但 exe 名 + app.asar 已足够识别。
    if (base / "resources" / "app.asar").is_file() and "open design" in exe.name.lower():
        return True, None, ""
    return False, None, ""


def _daemon_cli(exe: Path) -> Path | None:
    base = exe.parent
    for rel in (
        "resources/app/prebundled/daemon/daemon-cli.mjs",
        "resources/app/daemon/daemon-cli.mjs",
        "resources/app/dist/daemon-cli.mjs",
        "resources/app/prebundled/daemon/cli.mjs",
    ):
        p = base / rel
        if p.is_file():
            return p
    return None


def _iter_program_files(root: Path, max_depth: int = MAX_DEPTH):
    root = root.resolve()
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_file(follow_symlinks=False):
                    yield Path(entry.path)
                elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                    name = entry.name.lower()
                    if name in _SKIP_DIRS or name.startswith("."):
                        continue
                    stack.append((Path(entry.path), depth + 1))
            except OSError:
                continue
    # 源码安装常见的 shim 在 node_modules/.bin；只查这一处，不遍历整个
    # node_modules，避免选到项目根目录时扫描几万个文件。
    for rel in ("node_modules/.bin/od.cmd", "node_modules/.bin/od.exe",
                "node_modules/.bin/od"):
        p = root / rel
        if p.is_file():
            yield p


def detect_install(folder: str | Path) -> Install:
    """只扫描 folder 及下两层，识别 OpenDesign 桌面版或 od CLI。"""
    root = Path(folder).expanduser()
    try:
        root = root.resolve()
    except OSError as e:
        raise OpenDesignError(f"目录不可访问：{folder}（{e}）") from e
    if not root.is_dir():
        raise OpenDesignError(f"不是文件夹：{root}")
    ods: list[Path] = []
    exes: list[Path] = []
    for p in _iter_program_files(root):
        low = p.name.lower()
        if low in _OD_NAMES:
            ods.append(p)
        elif low in _EXE_NAMES:
            exes.append(p)
    # 先验证 od；Windows 的 coreutils 也可能叫 od.exe，必须用 OpenDesign
    # 自己的 probe token 区分。
    for p in ods:
        if _probe_od(p):
            return Install(home=p.parent, kind="od", program=p)
    for p in exes:
        ok, pkg, version = _package_meta(p)
        if ok:
            return Install(home=p.parent, kind="exe", program=p,
                           daemon_cli=_daemon_cli(p), package_json=pkg,
                           version=version)
    names = "、".join(sorted(_OD_NAMES | _EXE_NAMES))
    raise OpenDesignError(
        f"在「{root}」及下两层没有找到可用的 OpenDesign。"
        f"已查找：{names}。请选择 Open Design 的安装目录，"
        "或包含 od.cmd/od.exe 的目录。"
    )


def _http_json(url: str, payload: dict | None = None,
               timeout: float = 2.0) -> dict | None:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw.decode("utf-8")) if raw else {}
    except (OSError, urllib.error.URLError, ValueError, TimeoutError):
        return None


def daemon_ok(url: str = DEFAULT_DAEMON, timeout: float = 1.5) -> bool:
    data = _http_json(url.rstrip("/") + "/api/health", timeout=timeout)
    return bool(data and data.get("ok"))


def mcp_install_info(url: str = DEFAULT_DAEMON, timeout: float = 3.0) -> dict | None:
    data = _http_json(url.rstrip("/") + "/api/mcp/install-info", timeout=timeout)
    return data if isinstance(data, dict) else None


def _wait_daemon(url: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if daemon_ok(url):
            return True
        time.sleep(0.5)
    return False


def _od_health_files() -> list[Path]:
    """OpenDesign daemon-health.json：里面有 daemon sidecar 的 PID。"""
    bases: list[Path] = []
    for env in ("APPDATA", "LOCALAPPDATA"):
        raw = os.getenv(env)
        if raw:
            bases.append(Path(raw) / "Open Design" / "namespaces")
            bases.append(Path(raw) / "OpenDesign" / "namespaces")
    out: list[Path] = []
    for base in bases:
        try:
            out.extend(base.glob("*/data/diagnostics/daemon-health.json"))
        except OSError:
            continue
    return out


def _listening_ports_for_pids(pids: set[int]) -> list[int]:
    """Windows: 用 netstat -ano 找这些 PID 的本地监听端口。"""
    if os.name != "nt" or not pids:
        return []
    try:
        cp = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    ports: list[int] = []
    for line in (cp.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        try:
            pid = int(parts[4])
        except ValueError:
            continue
        if pid not in pids:
            continue
        local = parts[1]
        try:
            port = int(local.rsplit(":", 1)[-1])
        except (ValueError, IndexError):
            continue
        if port not in ports:
            ports.append(port)
    return ports


def discover_daemon_url(install: Install | None,
                        preferred: str = DEFAULT_DAEMON) -> str:
    """先试配置/默认地址；再根据 OpenDesign 运行中的 daemon PID 找动态端口。"""
    candidates: list[str] = []
    for raw in (preferred, _STATE.daemon_url, DEFAULT_DAEMON):
        url = str(raw or "").strip().rstrip("/")
        if url and url not in candidates:
            candidates.append(url)
    for url in candidates:
        if daemon_ok(url, timeout=1.0):
            return url

    if os.name != "nt":
        return ""
    pids: set[int] = set()
    for p in sorted(_od_health_files(), key=lambda x: x.stat().st_mtime,
                    reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
            if pid > 0 and str(data.get("state") or "").lower() in (
                    "running", "starting", "starting-daemon", "booting"):
                pids.add(pid)
        except (OSError, ValueError, TypeError):
            continue
    for port in _listening_ports_for_pids(pids):
        url = f"http://127.0.0.1:{port}"
        if daemon_ok(url, timeout=1.0):
            return url
    return ""


def _start_daemon(install: Install, url: str, timeout: float = 30.0) -> bool:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    port = url.rsplit(":", 1)[-1] if url.count(":") >= 2 else "7456"
    commands: list[tuple[list[str], dict | None]] = []
    env = os.environ.copy()
    if install.kind == "od":
        commands.append((_spawn_argv(install.program,
                                     ["daemon", "start", "--headless",
                                      "--port", port]), None))
        commands.append((_spawn_argv(install.program,
                                     ["--no-open", "--port", port]), None))
    elif install.daemon_cli:
        env_node = env | {"ELECTRON_RUN_AS_NODE": "1"}
        commands.append(([str(install.program), str(install.daemon_cli),
                          "daemon", "start", "--headless", "--port", port],
                         env_node))
        commands.append(([str(install.program), str(install.daemon_cli),
                          "--no-open", "--port", port], env_node))
    commands.append(([str(install.program), "--no-sandbox"], None))

    wait_each = max(8.0, timeout / max(1, len(commands)))
    for argv, extra_env in commands:
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, creationflags=flags,
                env=extra_env or env, cwd=str(install.home),
            )
        except OSError:
            continue
        _STATE.daemon_proc = proc
        if _wait_daemon(url, wait_each):
            return True
        if proc.poll() is None:
            # 进程还活着但端口没起来：给它留一条命，继续试下一种；
            # 成功的那条会覆盖 _STATE.daemon_proc。
            try:
                proc.terminate()
            except OSError:
                pass
    return False


def ensure_daemon(install: Install, url: str = DEFAULT_DAEMON,
                  timeout: float = 30.0) -> str:
    found = discover_daemon_url(install, url)
    if found:
        _STATE.daemon_url = found
        return found
    if _start_daemon(install, url, timeout=timeout):
        found = discover_daemon_url(install, url)
        if found:
            _STATE.daemon_url = found
            return found
    if _wait_daemon(url, 2.0):
        _STATE.daemon_url = url.rstrip("/")
        return _STATE.daemon_url
    raise OpenDesignError(
        "已找到 OpenDesign，但本地服务没有启动。请先打开 Open Design "
        "桌面版，或在安装目录里确认 od.cmd 可用，然后再点「测试 MCP」。"
    )


def _launch_spec(install: Install, url: str) -> dict[str, Any]:
    info = mcp_install_info(url)
    if info and info.get("command"):
        command = str(info["command"])
        args = [str(x) for x in (info.get("args") or [])]
        env = {str(k): str(v) for k, v in (info.get("env") or {}).items()}
        # 打包环境可能回 `od` 这个 PATH 名；Windows 桌面版不一定写 shim。
        if command == "od":
            if install.kind == "od":
                command = str(install.program)
            elif install.daemon_cli:
                args = [str(install.daemon_cli), *args]
                command = str(install.program)
                env.setdefault("ELECTRON_RUN_AS_NODE", "1")
        return {"command": command, "args": args, "env": env,
                "cwd": str(install.home)}
    if install.kind == "od":
        return {"command": str(install.program),
                "args": ["mcp", "--daemon-url", url], "env": {},
                "cwd": str(install.home)}
    if install.daemon_cli:
        return {"command": str(install.program),
                "args": [str(install.daemon_cli), "mcp",
                         "--daemon-url", url],
                "env": {"ELECTRON_RUN_AS_NODE": "1"},
                "cwd": str(install.home)}
    return {"command": str(install.program),
            "args": ["--no-sandbox"], "env": {}, "cwd": str(install.home)}


class MCPClient:
    """够用的 MCP stdio 客户端：initialize / tools/list / tools/call。"""

    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        self.proc: subprocess.Popen | None = None
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue] = {}
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr: list[str] = []
        self._stderr_thread: threading.Thread | None = None
        self.tools: list[dict] = []
        self.capabilities: dict = {}
        self.error = ""

    @property
    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def start(self) -> None:
        if self.alive:
            return
        command = str(self.spec.get("command") or "").strip()
        if not command:
            raise OpenDesignError("MCP 启动命令为空")
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in (self.spec.get("env") or {}).items()})
        # 让 MCP 子进程明确连到本地 daemon。
        env.setdefault("OD_DAEMON_URL", _STATE.daemon_url or DEFAULT_DAEMON)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        argv = _spawn_argv(command, [str(x) for x in (self.spec.get("args") or [])])
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace", bufsize=1, creationflags=flags, env=env,
            cwd=self.spec.get("cwd") or None,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name="laser-od-mcp")
        self._reader.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True,
                                               name="laser-od-mcp-err")
        self._stderr_thread.start()
        last_error = ""
        for protocol in _MCP_PROTOCOLS:
            try:
                init = self.request("initialize", {
                    "protocolVersion": protocol,
                    "capabilities": {},
                    "clientInfo": {"name": "LAser", "version": "1.0"},
                }, timeout=12)
                self.capabilities = dict((init or {}).get("capabilities") or {})
                self.notify("notifications/initialized")
                result = self.request("tools/list", {}, timeout=12)
                self.tools = list((result or {}).get("tools") or [])
                self.error = ""
                return
            except OpenDesignError as e:
                last_error = str(e)
        self.close()
        raise OpenDesignError(f"MCP 初始化失败：{last_error or '无响应'}")

    def _read_loop(self) -> None:
        proc = self.proc
        if not proc or not proc.stdout:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if mid is not None and mid in self._pending:
                    self._pending[mid].put(msg)
                elif "method" in msg and mid is not None:
                    # 服务端主动请求：明确回 method not found，避免它等死。
                    self._write({"jsonrpc": "2.0", "id": mid,
                                 "error": {"code": -32601,
                                           "message": "not supported by LAser"}})
        except (OSError, ValueError):
            pass
        finally:
            for q in list(self._pending.values()):
                q.put({"error": {"message": "MCP 进程已退出"}})

    def _stderr_loop(self) -> None:
        proc = self.proc
        if not proc or not proc.stderr:
            return
        try:
            for line in proc.stderr:
                text = line.strip()
                if text:
                    self._stderr.append(text)
                    self._stderr = self._stderr[-20:]
        except OSError:
            pass

    def _write(self, obj: dict) -> None:
        proc = self.proc
        if not proc or not proc.stdin:
            raise OpenDesignError("MCP 进程未启动")
        payload = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (OSError, ValueError) as e:
                raise OpenDesignError(f"MCP 写入失败：{e}") from e

    def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def request(self, method: str, params: dict | None = None,
                timeout: float = 60.0) -> dict:
        self._next_id += 1
        mid = self._next_id
        q: queue.Queue = queue.Queue(maxsize=1)
        self._pending[mid] = q
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._write(msg)
            try:
                reply = q.get(timeout=timeout)
            except queue.Empty as e:
                raise OpenDesignError(
                    f"MCP 请求超时：{method}（{timeout:.0f}s）"
                ) from e
        finally:
            self._pending.pop(mid, None)
        if reply.get("error"):
            err = reply["error"]
            raise OpenDesignError(str(err.get("message") or err))
        return reply.get("result") or {}

    def call_tool(self, name: str, arguments: dict | None = None,
                  timeout: float = 120.0) -> dict:
        result = self.request("tools/call", {
            "name": str(name), "arguments": arguments or {},
        }, timeout=timeout)
        return result

    def list_resources(self, timeout: float = 20.0) -> list[dict]:
        """列出 MCP resources：设计系统 DESIGN.md、skills、active context。"""
        out: list[dict] = []
        cursor = ""
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            result = self.request("resources/list", params, timeout=timeout)
            out.extend(result.get("resources") or [])
            cursor = str(result.get("nextCursor") or "")
            if not cursor:
                break
        return out

    def read_resource(self, uri: str, timeout: float = 30.0) -> list[dict]:
        result = self.request("resources/read", {"uri": str(uri)}, timeout=timeout)
        return list(result.get("contents") or [])

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if not proc:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass


def _home() -> Path | None:
    raw = getattr(CONFIG, "opendesign_home", None)
    return Path(raw) if raw else None


def _daemon_url() -> str:
    raw = str(getattr(CONFIG, "opendesign_daemon_url", "") or DEFAULT_DAEMON)
    return raw.strip().rstrip("/") or DEFAULT_DAEMON


def _close_client() -> None:
    if _STATE.client:
        try:
            _STATE.client.close()
        except Exception:  # noqa: BLE001
            pass
    _STATE.client = None
    _STATE.tools = []


def status(refresh: bool = False) -> dict:
    with _LOCK:
        home = _home()
        if home and (refresh or (_STATE.install is None and not _STATE.error)):
            try:
                _STATE.install = detect_install(home)
                _STATE.error = ""
            except OpenDesignError as e:
                _STATE.install = None
                _STATE.error = str(e)
        inst = _STATE.install
        url = _STATE.daemon_url or _daemon_url()
        if inst and not daemon_ok(url, timeout=0.6):
            found = discover_daemon_url(inst, url)
            if found:
                _STATE.daemon_url = url = found
        ok = daemon_ok(url, timeout=0.6) if (home or inst) else False
        client = _STATE.client
        return {
            "configured": bool(home),
            "home": str(home) if home else "",
            "installed": bool(inst),
            "install": inst.public() if inst else None,
            "daemon_url": url,
            "daemon_ok": ok,
            "mcp_connected": bool(client and client.alive),
            "tools": [str(x.get("name") or "") for x in _STATE.tools if x],
            "capabilities": sorted((client.capabilities or {}).keys())
            if client else [],
            "resources": bool(client and "resources" in (client.capabilities or {})),
            "error": _STATE.error,
        }


def connect(folder: str | Path) -> dict:
    global _STATE
    with _LOCK:
        inst = detect_install(folder)
        _close_client()
        _STATE.install = inst
        _STATE.error = ""
        try:
            from .config import apply_opendesign

            apply_opendesign(str(inst.home))
        except Exception:  # noqa: BLE001
            pass
        try:
            url = ensure_daemon(inst, _daemon_url())
            _STATE.daemon_url = url
            client = MCPClient(_launch_spec(inst, url))
            client.start()
            _STATE.client = client
            _STATE.tools = list(client.tools)
            _STATE.error = ""
        except OpenDesignError as e:
            _STATE.error = str(e)
            raise
        except Exception as e:  # noqa: BLE001
            _STATE.error = f"{type(e).__name__}: {e}"
            raise OpenDesignError(_STATE.error) from e
        return status()


def test() -> dict:
    with _LOCK:
        home = _home()
        if not home:
            raise OpenDesignError("还没有关联 OpenDesign。先选择安装目录。")
        inst = _STATE.install or detect_install(home)
        _STATE.install = inst
        url = ensure_daemon(inst, _daemon_url())
        _STATE.daemon_url = url
        if _STATE.client and _STATE.client.alive:
            result = _STATE.client.request("tools/list", {}, timeout=20)
            _STATE.tools = list((result or {}).get("tools") or [])
        else:
            _close_client()
            client = MCPClient(_launch_spec(inst, url))
            client.start()
            _STATE.client = client
            _STATE.tools = list(client.tools)
        _STATE.error = ""
        return status()


def _ensure_client() -> "MCPClient":
    if not (_STATE.client and _STATE.client.alive):
        test()
    if not (_STATE.client and _STATE.client.alive):
        raise OpenDesignError("OpenDesign MCP 没有连接")
    return _STATE.client


def call(tool: str, arguments: dict | None = None,
         timeout: float = 120.0) -> dict:
    with _LOCK:
        return _ensure_client().call_tool(tool, arguments or {}, timeout=timeout)


def _builtin_design_root() -> Path | None:
    """OpenDesign 安装里自带的 design-systems 目录（不依赖 daemon 的 workspace 目录）。"""
    home = None
    if _STATE.install is not None:
        home = Path(_STATE.install.home)
    if home is None:
        home = _home()
    if home is None:
        return None
    for candidate in (home / "resources" / "open-design" / "design-systems",
                      home / "design-systems"):
        if candidate.is_dir():
            return candidate
    return None


def _builtin_design_resources() -> list[dict]:
    root = _builtin_design_root()
    if root is None:
        return []
    out = []
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir() or not (d / "DESIGN.md").is_file():
                continue
            out.append({
                "uri": f"od://design-systems/{d.name}/DESIGN.md",
                "name": d.name,
                "description": "OpenDesign 自带设计系统（daemon 权限受限时本地读取）",
                "mimeType": "text/markdown",
            })
    except OSError:
        return []
    return out


def _read_builtin_design_resource(uri: str) -> dict | None:
    """daemon 因 workspace 绑定缺失拒绝读取自带 design-system 时，从安装目录直读。"""
    m = re.match(r"^od://design-systems/([^/]+)/(.+)$", str(uri or ""))
    if not m:
        return None
    ds_id, rel = m.group(1), m.group(2)
    if ds_id.startswith("user:") or ".." in Path(rel).parts:
        return None
    root = _builtin_design_root()
    if root is None:
        return None
    target = (root / ds_id / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    if not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    return {
        "uri": str(uri),
        "contents": [{"uri": str(uri), "mimeType": "text/markdown", "text": text}],
        "text": text,
        "truncated": False,
        "chars": len(text),
    }


def resources(kind: str = "") -> list[dict]:
    """列出 OpenDesign 资源；kind 可按 URI 过滤 design-systems / skills。"""
    with _LOCK:
        items = _ensure_client().list_resources()
    key = str(kind or "").strip().lower()
    if key in ("", "all", "resource", "design", "design-system", "design-systems"):
        seen = {str(x.get("uri") or "") for x in items}
        for x in _builtin_design_resources():
            if x["uri"] not in seen:
                items.append(x)
                seen.add(x["uri"])
    if key and key not in ("all", "resource"):
        items = [x for x in items if key in str(x.get("uri") or "").lower()]
    return items


def read_resource(uri: str, max_chars: int = 20000) -> dict:
    """读取一个 MCP resource（例如设计系统的 DESIGN.md）。"""
    target = str(uri or "").strip()
    if not target:
        raise OpenDesignError("缺少 resource uri")
    limit = max(1000, min(200000, int(max_chars or 20000)))
    # 自带设计系统是安装目录里的只读文件：先本地直读，不等 daemon。
    # 这样 daemon 没启动/权限受限时也不会卡几十秒。
    fallback = _read_builtin_design_resource(target)
    if fallback is not None:
        text = str(fallback.get("text") or "")
        fallback.update({
            "text": text[:limit],
            "truncated": len(text) > limit,
            "chars": len(text),
        })
        return fallback
    try:
        with _LOCK:
            contents = _ensure_client().read_resource(target)
    except Exception as e:  # noqa: BLE001
        # OpenDesign 的 daemon 对 workspace 绑定的 design_system 会返回 403；
        # 自带设计系统是只读安装文件，没有绑定，直接从安装目录回退读取。
        if ("permission_denied" in str(e).lower()
                or "permission denied" in str(e).lower()):
            fallback = _read_builtin_design_resource(target)
            if fallback is not None:
                text = str(fallback.get("text") or "")
                fallback.update({
                    "text": text[:limit],
                    "truncated": len(text) > limit,
                    "chars": len(text),
                })
                return fallback
        raise
    text = ""
    for item in contents:
        if isinstance(item, dict):
            text += str(item.get("text") or "")
    return {
        "uri": target,
        "contents": contents,
        "text": text[:limit],
        "truncated": len(text) > limit,
        "chars": len(text),
    }


def disconnect() -> dict:
    with _LOCK:
        _close_client()
        _STATE.error = ""
        return status()


def shutdown() -> None:
    with _LOCK:
        _close_client()


atexit.register(shutdown)
