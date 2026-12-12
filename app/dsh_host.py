"""dsh 插件的宿主桥：用 Node 子进程跑 cordis 插件，通过 stdio 行 JSON 通话。

## 两种宿主

| 模式 | 用的是什么 | 什么时候用 |
|---|---|---|
| `kernel` | **真的** dsh 服务（`dsh-llm` / `dsh-tools` / `dsh-host-webserver` …） | 本机装了 dsh（找到 `@deepseek-ai/dsh-llm` 那一堆包） |
| `emulate` | 自己仿的 cordis 骨架 + 桩 | 没装 dsh，但装了 Node |

两者的区别不是"高级/低级"，而是**插件能不能真的干活**：emulate 模式下
`ctx.llm.registerAdapter(...)` 打在一个假对象上，插件的模型一个都不会出现；
kernel 模式下那是真的 LlmRuntime，适配器注册进去就能调用。

## kernel 模式怎么工作

dsh 本体在 `…/node_modules/@deepseek-ai/` 下是一堆**可以独立启动**的 npm 包
（305 个）。`dsh_kernel.mjs` 新建一个 cordis Context，把这些真服务一个个装进去，
再把插件装进这个内核。于是：

- `ctx.webServer.register(...)` 真的在 127.0.0.1 上开路由 → 本程序转发 `/plugin-api/…`
- `ctx.llm.registerAdapter(...)` 真的进 LlmRuntime → 本程序的门面把它变成
  一个 OpenAI 兼容端点，插件提供的模型能在模型列表里选、能真的调用
- `ctx.tools.register(...)` 真的进 ToolRuntime → 本程序读 `tools.schemas()` 接成工具
- `ctx.credentials` 是真的凭据服务，插件存 Key 的地方有了

没装 dsh 的机器上退回 emulate：插件仍然能装上、纯逻辑工具仍然能跑，
但依赖 dsh 服务的部分照旧是桩，`limits` 里会写清楚。

**Node 是可选依赖**：连 Node 都没有时，dsh 插件显示"需要 Node"，原生插件照常工作。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# 两个宿主脚本跟 app 包放在一起（随 exe 打包），而不是放进 plugins/ ——
# 后者是用户可改的目录，宿主丢了所有 dsh 插件就都装不上了。
KERNEL_SCRIPT = Path(__file__).with_name("dsh_kernel.mjs")
HOST_SCRIPT = Path(__file__).with_name("dsh_host.mjs")

_startup_timeout = 40.0
_call_timeout = 300.0


class BridgeError(RuntimeError):
    pass


# ── 选宿主：真内核 还是 兼容层 ────────────────────────────────────────
# 抽成纯函数是因为这段判断有 3(设置) × 2(有没有 dsh 包) × 2(脚本在不在) 种组合，
# 塞在 start() 里只能靠"跑一遍看看"来验证。现在可以逐条断言。
def kernel_plan(want: str, has_packages: bool, script_ok: bool) -> tuple[str, str]:
    """返回 (mode, 原因)。mode 是 "kernel" 或 "emulate"。

    * `off`：用户明确只要兼容层 —— 不起 Node 内核、也不报错。
    * `on` ：用户明确要真内核 —— 缺条件就**不降级**，让人看到问题。
    * `auto`：有就用，没有就退，是最省心的默认。
    """
    want = (want or "auto").strip().lower()
    if want == "off":
        return "emulate", "设置里选了「只用兼容层」"
    if not has_packages:
        if want == "on":
            return "emulate", "设置要求真内核，但本机没找到 dsh 的 @deepseek-ai 包"
        return "emulate", "没找到 dsh 包"
    if not script_ok:
        if want == "on":
            return "emulate", "设置要求真内核，但内核脚本 dsh_kernel.mjs 不在"
        return "emulate", "内核脚本不在"
    return "kernel", ""


# ── 找 dsh ──────────────────────────────────────────────────────────
def find_dsh_packages() -> Path | None:
    """找 dsh 的 `@deepseek-ai` 包目录。找不到就返回 None（退回 emulate）。

    探测顺序：环境变量 → DSH_HOME 反推 → 常见安装位置。
    只认"里面有 dsh-llm 这个包"的目录 —— 有个同名空目录不算。
    """
    def looks_right(path: Path | None) -> bool:
        return bool(path) and (path / "dsh-llm" / "package.json").is_file()

    env = (os.getenv("DSH_PACKAGES") or "").strip().strip('"')
    if env and looks_right(Path(env)):
        return Path(env)

    candidates: list[Path] = []
    home = (os.getenv("DSH_HOME") or "").strip().strip('"')
    if home:
        # DSH_HOME 指向数据目录；程序本体一般在它的兄弟目录 app/ 下
        base = Path(home)
        candidates += [base.parent / "app" / "node_modules" / "@deepseek-ai",
                       base.parent / "node_modules" / "@deepseek-ai"]
    for drive in ("C:", "D:", "E:", "F:"):
        candidates.append(Path(f"{drive}/dsh/本体/app/node_modules/@deepseek-ai"))

    for path in candidates:
        if looks_right(path):
            return path
    return None


# 回环地址的转发一律不走代理（见 DshBridge.proxy 里的注释）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class DshBridge:
    """一个 dsh 插件 = 一个 Node 子进程 + 一条双向管道。"""

    def __init__(self, plugin, cfg) -> None:
        self.plugin = plugin
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict]] = {}
        self._lock = threading.Lock()
        # 写 stdio 管道的独立锁（见 _send 的注释）：和 _lock 分开，
        # 避免"等应答"和"写请求"两件事互相阻塞。
        self._write_lock = threading.Lock()
        self._reader: threading.Thread | None = None
        self._ready = threading.Event()
        self._outq: queue.Queue = queue.Queue()

        self.mode = "emulate"
        self.requested = "auto"          # 用户选的 auto / on / off
        self.packages: Path | None = None
        self.port = 0                    # kernel 模式下 dsh webServer 的端口
        self.tools: dict[str, dict] = {}
        self.commands: dict[str, dict] = {}
        self.prompts: list[dict] = []
        self.routes: list[dict] = []     # 插件注册的 HTTP 路由（可转发）
        self.models: list[dict] = []     # 插件注册的模型提供方
        self.services: list[str] = []    # kernel 里真的起来的服务
        # 插件的哪些能力被本程序**真的接住了**。和 limits 是一对：
        # adapted 说"接管了"，limits 说"这个做不到"。
        self.adapted: set[str] = set()
        self.limits: set[str] = set()
        self.logs: list[str] = []
        self.error = ""

    # ── 启动 ────────────────────────────────────────────────
    def start(self) -> None:
        node = _find_node()
        if node is None:
            raise BridgeError(
                "没找到 Node。dsh 插件要靠它跑；装好 Node 后重开程序即可，"
                "或者改用 Python 原生插件。")

        self.packages = find_dsh_packages()
        self.requested = (getattr(self.cfg, "plugin_kernel", "auto") or "auto").strip().lower()
        mode, why = kernel_plan(self.requested, self.packages is not None,
                               KERNEL_SCRIPT.is_file())
        if mode == "kernel":
            try:
                self._start_kernel(node)
                return
            except BridgeError as e:
                if self.requested == "on":
                    # 明确要真内核时不偷偷降级：插件显示"不可用 + 原因"比
                    # "看起来正常、其实全空转"好得多。
                    self.error = f"真内核没起来：{e}"
                    self.limits.add("kernel")
                    raise
                # auto 模式：真内核起不来不是世界末日，退回仿制宿主，
                # 至少纯逻辑插件还能跑 —— 但要把原因记下来。
                self.logs.append(f"[kernel] 真内核没起来（{e}），退回兼容模式")
                self._stop_proc()
                self.limits.add("kernel")
        else:
            self.logs.append(f"[kernel] {why}")
            self.limits.add("kernel")
            if self.requested == "on":
                # 说好了"必须真内核"就不能走到兼容层：否则界面上插件是"已启用"、
                # 实际全是桩，用户会对着一个功能全空转的插件查半天。
                # 标不可用 + 写清缺什么，比偷偷降级有用得多。
                self.error = why
                raise BridgeError(why)

        self._start_emulate(node)

    def _popen(self, argv: list[str]) -> None:
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        # 插件的环境变量 = 最小系统环境 + `.env` 里的 PLUGIN_ENV。
        # 绝不能继承整个 os.environ：`.env` 的 Key/token 已经 load_dotenv 进去了，
        # 第三方插件会直接读走。
        from .childenv import clean_env
        env = clean_env(dict(getattr(self.cfg, "plugin_env", {}) or {}))
        self.proc = subprocess.Popen(
            argv, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=flags,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name=f"dsh-{self.plugin.id}")
        self._reader.start()
        threading.Thread(target=self._stderr_loop, daemon=True).start()

    def _start_kernel(self, node: str) -> None:
        entry = (self.plugin.path / self.plugin.entry) if self.plugin.path else None
        if entry is None or not entry.is_file():
            raise BridgeError(f"找不到 dsh 插件入口：{self.plugin.entry}")

        self.mode = "kernel"
        argv = [
            node, str(KERNEL_SCRIPT),
            "--packages", str(self.packages),
            "--entry", str(entry),
            "--id", self.plugin.id,
            "--data", str(_data_dir(self.cfg, self.plugin.id)),
        ]
        self._popen(argv)
        if not self._ready.wait(_startup_timeout):
            self._stop_proc()
            raise BridgeError("dsh 内核 40 秒内没就绪")

    def _start_emulate(self, node: str) -> None:
        if not HOST_SCRIPT.is_file():
            raise BridgeError(f"宿主脚本丢了：{HOST_SCRIPT}")
        self.mode = "emulate"
        self._popen([node, str(HOST_SCRIPT)])
        # 仿制宿主的 ready 要等 load 时才发；这里只确认进程没立刻退出，
        # 后面 load 用短超时，避免“宿主活着但不应答”把启动拖到 300 秒。
        if not self._ready.wait(15.0):
            proc = self.proc
            if proc is None or proc.poll() is not None:
                self._stop_proc()
                raise BridgeError("dsh 仿制宿主启动失败")

    def _stop_proc(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass

    def _read_loop(self) -> None:
        proc = self.proc
        assert proc and proc.stdout
        for line in proc.stdout:
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            self._handle(msg)
        # 管道断了：把所有等待中的请求叫醒，别让调用方一直挂着
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for event, box in pending:
            box["error"] = "Node 宿主已退出"
            event.set()

    def _stderr_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            text = line.strip()
            if text:
                self.logs.append(text)
                del self.logs[:-50]        # 只留最近 50 行，别把内存吃满

    def _handle(self, msg: dict) -> None:
        rid = msg.get("id")
        if rid is not None:
            with self._lock:
                item = self._pending.pop(int(rid), None)
            if item:
                event, box = item
                box.update(msg)
                event.set()
            return

        kind = str(msg.get("type") or "")
        if kind == "boot":
            self.services = [str(s) for s in (msg.get("services") or [])]
            self.port = int(msg.get("port") or 0)
            for name in msg.get("adapted") or []:
                self.adapted.add(str(name))
        elif kind == "ready":
            self._absorb_ready(msg)
            self._ready.set()
        elif kind == "routes":
            self._absorb_routes(msg.get("routes"))
        elif kind == "route":
            self._absorb_routes([{"kind": msg.get("kind"), "path": msg.get("path")}])
        elif kind == "register_tool":
            self.tools[str(msg.get("name"))] = msg
            self.adapted.add("tools")
        elif kind == "register_command":
            name = str(msg.get("name") or "").strip().lstrip("/")
            if name:
                self.commands[name] = msg
                self.adapted.add("commands")
        elif kind == "add_prompt":
            text = str(msg.get("text") or "").strip()
            if text:
                self.prompts.append({"text": text, "name": str(msg.get("name") or "")})
                self.adapted.add("prompt")
        elif kind == "adapter":
            self.adapted.add(str(msg.get("name") or ""))
        elif kind == "limit":
            self.limits.add(f"{msg.get('service')}.{msg.get('prop')}")
        elif kind == "log":
            self.logs.append(str(msg.get("message") or ""))
            del self.logs[:-50]

    def _absorb_ready(self, msg: dict) -> None:
        """kernel 的 ready 带着完整的清单，一次性收下。

        **先收再判错**：插件的 apply 可能注册完工具、跑到第三行才抛
        （实测一个探针插件就是"工具注册成功，`systemPrompt.context` 少传参数抛了"）。
        先判错再返回的话，那些已经注册好的工具会被整批丢掉 ——
        用户看到一个"不可用"的插件，其实它一半是好的。
        """
        failure = str(msg.get("error") or "") if msg.get("ok") is False else ""
        for spec in msg.get("tools") or []:
            name = str(spec.get("name") or "").strip()
            if name:
                self.tools[name] = {
                    "name": name,
                    "description": str(spec.get("description") or ""),
                    "params": spec.get("params") or {},
                }
        for spec in msg.get("commands") or []:
            name = str(spec.get("name") or "").strip().lstrip("/")
            if name:
                self.commands[name] = {
                    "name": name,
                    "description": str(spec.get("description") or ""),
                }
        for item in msg.get("prompts") or []:
            text = str(item.get("text") or "").strip()
            if text:
                self.prompts.append({"text": text, "name": str(item.get("name") or "")})
        self.models = list(msg.get("models") or [])
        self._absorb_routes(msg.get("routes"))
        for name in msg.get("adapted") or []:
            self.adapted.add(str(name))
        for name in msg.get("limits") or []:
            self.limits.add(str(name))
        for name in msg.get("dropped") or []:
            self.limits.add(str(name))
        if self.tools:
            self.adapted.add("tools")
        if self.commands:
            self.adapted.add("commands")
        if self.prompts:
            self.adapted.add("prompt")
        if any((p.get("models") or []) for p in self.models):
            self.adapted.add("models")
        if msg.get("port"):
            self.port = int(msg["port"])
        if failure:
            # 不可用 ≠ 没贡献：工具/命令照样进清单，界面上"不可用"那句会带原因。
            self.error = failure

    def _absorb_routes(self, items) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            if path and path not in {r["path"] for r in self.routes}:
                self.routes.append({"kind": str(item.get("kind") or "prefix"), "path": path})
                self.adapted.add("routes")

    # ── 请求 ────────────────────────────────────────────────
    def call_tool(self, name: str, args: dict, session: str = "",
                  timeout: float = _call_timeout) -> dict:
        """调一个插件工具。返回统一形状（和 emulate 宿主一致）。

        `session` 是这一段对话的 id：插件拿它区分"谁在问"，
        不传的话它只能看到一个固定值，多段对话会共用一个状态。
        """
        result = self.request("call_tool",
                              {"name": name, "args": args, "session": session},
                              timeout=timeout) or {}
        if self.mode == "emulate":
            # 老宿主回的是 {data: ...}，原样透传
            return result
        return {
            "data": {
                "summary": result.get("summary") or "",
                "data": result.get("data"),
                "error": result.get("error"),
            }
        }

    def call_command(self, name: str, arg: str = "", timeout: float = 30.0) -> str:
        """跑一条插件命令。

        超时比工具调用短得多（30 秒对 300 秒）：命令是用户**正盯着屏幕等**的
        一问一答，卡住半分钟他就以为程序死了。而工具调用是模型在跑，慢一点正常。
        """
        result = self.request("call_command", {"name": name, "arg": arg}, timeout=timeout)
        return str((result or {}).get("text") or "")

    def request(self, method: str, params: dict, timeout: float = _call_timeout) -> Any:
        if self.proc is None or self.proc.poll() is not None:
            raise BridgeError("Node 宿主已经不在运行了")
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            event = threading.Event()
            box: dict = {}
            self._pending[rid] = (event, box)
        self._send({"id": rid, "method": method, "params": params})
        if not event.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise BridgeError(f"{method} 超过 {timeout:.0f} 秒没回（插件可能卡住了）")
        if "error" in box:
            raise BridgeError(str(box["error"]))
        return box.get("result")

    def notify(self, method: str, params: dict) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self._send({"method": method, "params": params})

    def _send(self, msg: dict) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise BridgeError("Node 宿主没起来")
        # 写管道必须串行。工具调用是**多个线程同时**进来的（多智能体并行、插件命令
        # 又跑在线程池里），而 `write` + `flush` 不是原子操作 ——
        # 两个线程交错写，Node 那边会收到半行 JSON，readline 拼出一句坏消息后直接丢掉，
        # 两边都卡到超时。用独立的写锁，不和 pending 表那把锁嵌套。
        with self._write_lock:
            try:
                self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError) as e:
                raise BridgeError(f"写不进 Node 宿主：{e}") from e

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.notify("shutdown", {})
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass
            self.proc = None

    # ── 转发 ────────────────────────────────────────────────
    def proxy(self, path: str, method: str = "GET", body: bytes = b"",
              headers: dict | None = None, timeout: float = 60.0) -> tuple[int, bytes, str]:
        """把一次 HTTP 请求转给内核里的 dsh webServer。

        返回 (状态码, 响应体, content-type)。插件自己写的路由收到的是原生
        node `req/res`，所以这里必须是**真的** HTTP 转发 —— 不能在 Python 里
        假装调用一下 handler（那需要 node 的 req/res 对象）。
        """
        if self.mode != "kernel" or not self.port:
            raise BridgeError("这个插件没有运行中的 HTTP 服务")
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, data=body if body else None, method=method)
        for key, value in (headers or {}).items():
            if key.lower() in ("host", "content-length", "connection"):
                continue
            req.add_header(key, value)
        try:
            # **必须绕开系统代理**：本机回环请求走代理会得到
            # `upstream connect failed: 目标计算机积极拒绝` —— 报错看着像插件挂了，
            # 其实是 HTTP_PROXY 把 127.0.0.1 也拦去代理了。
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
                return r.status, r.read(), r.headers.get("Content-Type", "application/octet-stream")
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers.get("Content-Type", "application/json")
        except (urllib.error.URLError, OSError) as e:
            raise BridgeError(f"转发给插件失败：{e}") from e


_PLUGIN_ID_RE = re.compile(r"^[a-z0-9._-]{1,64}$")


def _data_dir(cfg, plugin_id: str) -> Path:
    """插件的数据目录：和 .env / models.json 放一起，跟着程序走。

    为什么不放 workspace：workspace 是给模型读写的工作区，用户可能整个换掉。
    插件把状态放那儿，换一次工作区就"插件的配置全没了"。
    """
    plugin_id = str(plugin_id or "")
    if not _PLUGIN_ID_RE.match(plugin_id) or plugin_id in (".", ".."):
        raise ValueError(f"插件 id 不合法：{plugin_id[:64]}")
    env_path = Path(getattr(cfg, "env_path", "") or "").expanduser()
    base = env_path.parent if str(env_path) else Path(".")
    path = base / ".plugin-data" / plugin_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _find_node() -> str | None:
    """找 Node。环境变量优先，其次 PATH。

    不写死路径：dsh 自带的那份在它自己的 node_modules 里，用户删了 dsh 就没了；
    PATH 里那份才是稳定的。
    """
    override = (os.getenv("NODE_EXE") or "").strip().strip('"')
    if override and Path(override).is_file():
        return override
    return shutil.which("node")


def activate_dsh(plugin, host, cfg) -> None:
    """加载一个 dsh 插件：起宿主 → 加载入口 → 把它的工具接进 registry。"""
    entry = (plugin.path / plugin.entry) if plugin.path else None
    if entry is None or not entry.is_file():
        raise FileNotFoundError(f"找不到 dsh 插件入口：{plugin.entry}")
    try:
        entry.resolve().relative_to(plugin.path.resolve())
    except (OSError, ValueError):
        raise FileNotFoundError(f"dsh 插件入口越界：{plugin.entry}") from None

    bridge = DshBridge(plugin, cfg)
    bridge.start()
    plugin.module = bridge
    plugin.contributes["_mode"] = bridge.mode

    try:
        if bridge.mode == "emulate":
            bridge.request("load", {
                "entry": str(entry),
                "pluginId": plugin.id,
                "config": dict(host.config_snapshot or {}),
                "options": {},
            }, timeout=30.0)
        if bridge.error:
            # 部分插件在 apply 的最后一步报错，但工具/命令已经注册了。
            # 有可用能力就保留桥，把错误写进 plugin.error；一个都没有才放弃。
            if bridge.tools or bridge.commands:
                plugin.error = bridge.error
                plugin.reason = bridge.error
                bridge.logs.append(f"插件报告错误（已保留可用能力）：{bridge.error}")
            else:
                raise BridgeError(bridge.error)
    except BridgeError:
        bridge.stop()
        raise

    # 工具：插件在 apply 里注册的（emulate 模式是回传的，kernel 模式从
    # ToolRuntime 的 schemas() 读）。两种模式收进同一张表。
    for spec in bridge.tools.values():
        tool = _make_proxy_tool(plugin, bridge, spec)
        host.add_tool(plugin, tool)

    # 斜杠命令：插件的 `ctx.commands.register` → 本程序的 `/命令`。
    # 重名只记一笔、不抛：一个命令装不上，不该让整个插件变成"不可用"。
    for name, spec in bridge.commands.items():
        try:
            host.add_command(plugin, name, str(spec.get("description") or ""),
                             _make_command(plugin, bridge, name))
        except ValueError as e:
            bridge.logs.append(f"命令 /{name} 没接上：{e}")
            bridge.limits.add(f"commands.{name}")

    # 提示词段：插件的 `ctx.systemPrompt.context` → 规划提示词末尾
    for item in bridge.prompts:
        host.add_prompt(plugin, item["text"])

    # 插件要听的运行事件：cordis 的 ctx.on 用的是 dsh 的事件名（session/event 之类），
    # 本程序的事件名是自己的。这里只做"同名直通"：插件订阅 run_finished 就能收到。
    # 不硬做名字映射 —— 猜错了插件会收到自己不认识的数据，比收不到更难查。
    for event in ("run_started", "plan", "step_start", "step_end", "run_finished", "notice_err"):
        host.add_handler(plugin, event, _make_forwarder(bridge, event))

    # 把没实现的服务记进 limits，界面直接告诉用户"这插件缺什么"。
    # **不写进 reason**：reason 是"这个插件为什么不可用"，而依赖缺失不等于不可用 ——
    # 工具和事件照常工作，只是那部分能力没有。两者混在一起界面会显示两遍同一句话。
    plugin.contributes["_limits"] = sorted(bridge.limits)
    # 真接住了哪些能力。和 limits 成对出现：一个说"能用什么"，一个说"缺什么"。
    plugin.contributes["_adapted"] = sorted(bridge.adapted)
    # 插件自己的 HTTP 接口（设置页、看板、SSE）。本程序按前缀转发，
    # 前端就能把它的界面/数据真的用起来，而不是只显示一个"已启用"。
    if bridge.routes:
        plugin.contributes["_routes"] = [dict(r) for r in bridge.routes]
        plugin.contributes["_api_port"] = bridge.port
    # 插件注册的模型（kernel 模式才有）。界面据此把它们列进可选模型。
    providers = [p for p in bridge.models if p.get("models")]
    if providers:
        plugin.contributes["_models"] = providers
        # 同步进模型库：装完插件就能在模型列表里选它提供的模型。
        # 失败只记一行日志 —— 插件本身照常可用，只是那些模型没进列表。
        try:
            from .models import sync_from_plugin

            for item in providers:
                sync_from_plugin(cfg, plugin.id, str(item.get("provider") or plugin.id),
                                 list(item.get("models") or []))
        except Exception as e:  # noqa: BLE001
            bridge.logs.append(f"模型没同步进库：{type(e).__name__}: {e}")


def _make_command(plugin, bridge: DshBridge, name: str):
    """把 Node 侧的命令处理函数包成本程序的 `/命令`。"""

    def fn(arg: str = "") -> str:
        try:
            return bridge.call_command(name, str(arg or ""))
        except BridgeError as e:
            return f"插件 {plugin.id} 的命令 /{name} 执行失败：{e}"

    return fn


def _make_forwarder(bridge: DshBridge, event: str):
    def handler(payload: dict) -> None:
        bridge.notify("event", {"name": event, "data": payload})

    return handler


def _make_proxy_tool(plugin, bridge: DshBridge, spec: dict):
    """把 Node 侧的工具包成 Python 的 Tool：模型调它 → 转发给 Node → 拿回结果。"""
    from .registry import Tool
    from .schemas import ToolResult

    name = str(spec.get("name") or "").strip()
    description = str(spec.get("description") or "").strip() or f"{plugin.name} 提供的工具"
    params = spec.get("params") if isinstance(spec.get("params"), dict) else {}

    from .plugins import _build_args_model
    args_model = _build_args_model(f"{plugin.id}_{name}", params)

    def caveat() -> str:
        """插件依赖了 dsh 的哪些能力 —— 有就提醒模型别把结果当真。

        为什么要进 summary 而不是 notes：notes 只写进 trace 和文件产物，
        **不进模型上下文**。插件拿桩跑出来的结果可能是假的，模型必须看得见这句话。
        也不能进 warnings —— 那会触发一次重规划，而重规划解决不了"服务不存在"。
        """
        if not bridge.limits:
            return ""
        return f"（注意：该插件依赖 dsh 的 {len(bridge.limits)} 项本程序没有的能力，结果可能不完整）"

    def fn(ctx, **kwargs):
        # 去掉没填的可选参数：本程序建参数模型时它们的默认值是 None，
        # 而 JS 那边的函数签名默认值只对"键不存在"生效 —— 传个 null 过去
        # 会把插件自己的默认值盖掉（`opts.note ?? "默认"` 拿到的是 null 不是默认）。
        args = {k: v for k, v in kwargs.items() if v is not None}
        # 会话 id 要带给插件：它常拿这个做压缩/缓存的键，缺了就退化成
        # "整个进程一个会话"，两段对话的状态会串在一起。
        session = str(getattr(ctx, "conv_id", "") or getattr(ctx, "run_id", "") or "")
        try:
            result = bridge.call_tool(name, args, session=session)
        except BridgeError as e:
            return ToolResult(ok=False, error_code="PLUGIN_FAILED",
                              error=f"插件 {plugin.id} 的工具 {name} 执行失败：{e}")
        data = (result or {}).get("data")
        # 插件可以返回字符串（当 summary）或 {"summary":..., "data":..., "artifacts":[...]}
        if isinstance(data, dict):
            return ToolResult(
                ok=bool(data.get("ok", True)) and not data.get("error"),
                data=data.get("data", data),
                summary=(str(data.get("summary") or "") + caveat())[:2000],
                artifacts=[str(a) for a in (data.get("artifacts") or [])],
                error=data.get("error"),
                error_code=data.get("error_code") or ("PLUGIN_FAILED" if data.get("error") else None),
                notes=[f"由插件 {plugin.name}（{plugin.id}）提供"],
            )
        return ToolResult(
            ok=True, data={"result": data},
            summary=((str(data) if data is not None else f"{name} 执行完成") + caveat())[:2000],
            notes=[f"由插件 {plugin.name}（{plugin.id}）提供"],
        )

    return Tool(
        name=name,
        description=description,
        category="compute",
        args_model=args_model,
        fn=fn,
        # 代理工具在 Node 子进程里拥有本机写权限，保守按写工具处理；
        # 远程无写入租约时由 ToolRegistry 统一拒绝。
        write=True,
    )
