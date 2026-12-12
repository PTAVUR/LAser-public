"""插件：把程序里写死的地方变成**可挂钩的扩展点**。

## 和 skills 是什么关系

两件事，别混：

| | `skills/` | `plugins/` |
|---|---|---|
| 解决什么 | **给模型加能力**：工具 + 提示词 | **给程序加行为**：钩子、接口、模型、命令 |
| 谁能看见 | 模型（工具清单、prompt.md） | 程序（事件、HTTP 路由、前端） |
| 典型用途 | 查天气、查路线、转格式 | 跑完发通知、加一条 API、换一个模型通道 |

一个能力如果"模型要用它办事"，写 skill；如果"程序要在某个时刻做点什么"，
写 plugin。两边都能注册工具，但 plugin 多了程序侧的六个扩展点。

## 扩展点

| 扩展点 | 声明 | 插件能做 |
|---|---|---|
| `tools` | `contributes.tools: true` | 用 `api.register_tool()` 加工具给模型 |
| `prompt` | `contributes.prompt: true` | 用 `api.add_prompt()` 往规划提示词里加一段 |
| `events` | `contributes.events: [...]` | `api.on("run_finished", fn)` 听运行事件 |
| `http` | `contributes.http: true` | `api.route()` 挂一条 HTTP 接口给界面调 |
| `commands` | `contributes.commands: true` | `api.command()` 注册 `/斜杠命令` |
| `models` | `contributes.models: true` | **预留**（见本文末尾） |
| `preview` | `contributes.preview: true` | **预留**（见本文末尾） |

## 目录

```
plugins/<id>/
  plugin.json     清单（id/name/kind/contributes/entry/credit）
  main.py         原生插件入口：def setup(api)
  index.js        dsh 兼容插件入口（ESM，export apply(ctx)）
  cordis.patch.yml  dsh 的挂载声明
```

## 三条硬规矩

**1. 插件坏了不能拖垮程序。** 清单写错、import 失败、setup 抛异常 —— 都只在插件列表里
显示「不可用 + 原因」，主流程照常。这条和 skills 一个标准。

**2. 插件跑在主进程里，是可信代码。** 沙箱挡的是模型（防止它读写不该碰的文件），
不是插件。用户自己装的插件本来就该有本机权限，给它加一层假沙箱只会让人误以为安全。
所以文档里要写清楚：**装插件 = 信任它**。

**3. 事件分发不能拖慢执行。** 插件的 handler 跑在独立线程里，通过队列串行消费；
队列满了就丢（插件跟丢了要学会自己重算，而不是让主流程卡住）。

## 关于 `models` 和 `preview` 为什么留空

`models`（换一个模型 provider）要动 `llm.py` 的客户端构造与工具调用协议，
`preview`（自定义产物预览）要动前端 `web/index.html` 的渲染分支 —— 这两处
耦合面比前五个大得多，贸然开个半成品接口会让人写出来的插件在升级后全废。
先把前五个做扎实，这两个等真有人需要时再按同样的形状加。
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# FastAPI 的 Request 必须在**模块全局**可见：本文件有 `from __future__ import annotations`，
# 注解是字符串，FastAPI 用 get_type_hints 在模块全局里解析类型。写在函数里它就找不到，
# 然后把这一个参数当成必填查询参数 —— 插件路由统统 422（实测）。
try:  # 只跑 CLI 时不装 fastapi 也能用插件里的非 HTTP 部分
    from fastapi import Request  # noqa: F401
    from fastapi.responses import JSONResponse
    _HAS_FASTAPI = True
except ImportError:  # pragma: no cover
    Request = object  # type: ignore[assignment,misc]
    JSONResponse = None  # type: ignore[assignment]
    _HAS_FASTAPI = False

MANIFEST = "plugin.json"
DEFAULT_ENTRY = "main.py"
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9._-]{1,64}$")

# 分发给插件的事件。**只发里程碑**，不发 thinking_delta 那种高频流 ——
# 那会让插件线程变成瓶颈，而插件对"模型正在想第几个字"也做不了什么。
EVENT_TYPES = ("run_started", "plan", "step_start", "step_end", "run_finished", "notice_err")


@dataclass
class Plugin:
    id: str
    name: str
    version: str = ""
    # native = 本项目的 Python 插件；dsh = 兼容 DeepSeek Harness 的 cordis 插件
    kind: str = "native"
    path: Path | None = None
    entry: str = DEFAULT_ENTRY
    contributes: dict = field(default_factory=dict)
    # 第三方来源（和 skill 的 credit 同一套形状；界面只显示 label）
    credit: dict = field(default_factory=dict)
    source: dict = field(default_factory=dict)
    by_default: bool = True
    # 运行时状态
    enabled: bool = True
    available: bool = True
    reason: str = ""
    error: str = ""
    tools: list[str] = field(default_factory=list)
    # 这个插件注册的 `/命令`。单独列出来是为了界面上能直接看见
    # "装了它之后能敲什么"，否则命令是隐形的 —— 用户不知道它存在。
    commands: list[str] = field(default_factory=list)
    module: Any = None
    api: Any = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "kind": self.kind,
            "contributes": dict(self.contributes or {}),
            "credit": dict(self.credit or {}),
            "source": dict(self.source or {}),
            "enabled": self.enabled,
            "available": self.available,
            "reason": self.reason,
            "error": self.error,
            "tools": list(self.tools),
            "commands": list(self.commands),
            "path": str(self.path) if self.path else "",
            # dsh 插件能做什么、不能做什么 —— 界面上直接告诉用户，
            # 免得装完发现"这插件是给 dsh 界面用的，在这儿没反应"
            "limits": list((self.contributes or {}).get("_limits") or []),
            # 反过来：哪些能力被本程序**真的接住了**（工具 / 命令 / 提示词段）
            "adapted": list((self.contributes or {}).get("_adapted") or []),
        }


class PluginAPI:
    """插件能碰到的**全部**东西。

    刻意只给这几个方法：插件拿不到 registry、sandbox、executor 的内部状态。
    想加工具就只能走 `register_tool`，加接口就只能走 `route` —— 这样"插件能干什么"
    是可枚举的，而不是"反正它 import 了 app 包，什么都能改"。
    """

    def __init__(self, plugin: Plugin, host: PluginHost) -> None:
        self.plugin = plugin
        self._host = host

    # ── 1. 工具 ──────────────────────────────────────────────
    def register_tool(self, name: str, description: str, fn: Callable,
                      params: dict | None = None, args_model: Any = None,
                      category: str = "compute", network: bool = False,
                      interactive: bool = False, write: bool = True):
        """给模型加一个工具。

        `fn(ctx, **kwargs)` 的写法与内置工具一致（`ctx` 是 ToolContext）。

        `params` 用简单字典描述参数，省得插件去 import pydantic：

        ```python
        api.register_tool("weather", "查天气", my_fn, params={
            "city": {"type": "str", "desc": "城市名", "required": True},
            "days": {"type": "int", "desc": "预报几天", "required": False},
        })
        ```

        也可以直接传 `args_model=你的BaseModel`（高级用法）。
        """
        from .registry import Tool

        model = args_model or _build_args_model(f"{self.plugin.id}_{name}", params or {})
        tool = Tool(
            name=name, description=description, category=category,
            args_model=model, fn=_adapt_fn(self.plugin, name, fn),
            network=network, interactive=interactive, write=write,
        )
        self._host.add_tool(self.plugin, tool)
        return tool

    # ── 2. 提示词 ────────────────────────────────────────────
    def add_prompt(self, text: str) -> None:
        """往规划提示词里加一段（放在所有技能规则之后）。

        用它来给模型立"领域规矩"：本公司的口径、必须遵守的格式、不许做的事。
        加进去的内容对**每一次规划**都生效，所以写短一点、只写真正通用的。
        """
        if str(text or "").strip():
            self._host.add_prompt(self.plugin, str(text).strip())

    # ── 3. 事件 ──────────────────────────────────────────────
    def on(self, event: str, handler: Callable[[dict], None]) -> None:
        """监听运行事件。`event` 取 run_started / plan / step_start / step_end /
        run_finished / notice_err（出错时的通知）。

        handler 收到事件 dict（就是前端看到的那个）。跑在**插件线程**里，
        不要在里面做耗时超过几秒的事 —— 队列满了会丢事件。
        """
        self._host.add_handler(self.plugin, event, handler)

    # ── 4. HTTP ─────────────────────────────────────────────
    def route(self, method: str, path: str, handler: Callable):
        """挂一条 HTTP 接口。`path` 必须以 `/api/plugin/<插件id>` 开头。

        为什么要限制前缀：不加限制的插件可以把 `/` 抢走、把设置接口覆盖掉 ——
        排障时会变成"程序坏了"，其实是某个插件接管了路由。限定前缀之后，
        "谁加的接口"从 URL 上一眼能看出来。
        """
        prefix = f"/api/plugin/{self.plugin.id}"
        if not str(path).startswith(prefix):
            raise ValueError(
                f"插件路由必须挂在 {prefix} 下（收到 {path}）。"
                "这样出问题时一眼能看出是谁加的接口。")
        self._host.add_route(self.plugin, str(method).upper(), str(path), handler)

    # ── 5. 命令 ──────────────────────────────────────────────
    def command(self, name: str, description: str, fn: Callable[[str], str]) -> None:
        """注册一个 `/名字 参数` 斜杠命令。`fn(arg_text) -> 要显示的文本`。

        命令在**发任务之前**就拦下来，不进模型 —— 适合"清缓存""看状态"
        这种不该花一次模型调用的事。
        """
        self._host.add_command(self.plugin, name, description, fn)

    # ── 杂项 ────────────────────────────────────────────────
    def log(self, message: str) -> None:
        print(f"[插件 {self.plugin.id}] {message}")

    @property
    def config(self) -> dict:
        """只读的配置快照（模型名、工作区路径等）。改不了东西，只用来读。"""
        return dict(self._host.config_snapshot)


def _adapt_fn(plugin: Plugin, name: str, fn: Callable) -> Callable:
    """把插件的返回值统一成 ToolResult，并兜住异常。

    **插件作者不该为了写个工具去 import ToolResult** —— 返回字符串或字典
    是最自然的事（"我今天查了 3 条"）。所以在这里做适配，而不是把门槛
    转嫁给写插件的人：

    | 插件返回 | 变成 |
    |---|---|
    | `ToolResult` | 原样 |
    | `str` | `summary=它` |
    | `dict`（含 ok/summary/data/artifacts/error） | 按字段填 |
    | 其它 | `summary=str(它)`，原始值放 data |

    异步函数也支持：插件写 `async def` 时在这里跑完（工具调用发生在执行器
    的工作线程里，不在事件循环上，可以安全地 `asyncio.run`）。
    """
    from .schemas import ToolResult

    def wrapped(ctx, **kwargs):
        try:
            raw = fn(ctx, **kwargs)
            if inspect.isawaitable(raw):
                import asyncio

                raw = asyncio.run(raw)
        except Exception as e:  # noqa: BLE001 —— 插件抛异常不能带崩主循环
            return ToolResult(
                ok=False, error_code="PLUGIN_ERROR",
                error=f"插件 {plugin.id} 的工具 {name} 出错：{type(e).__name__}: {e}",
            )
        return _as_result(raw, plugin, name)

    return wrapped


def _as_result(raw: Any, plugin: Plugin, name: str):
    from .schemas import ToolResult

    if isinstance(raw, ToolResult):
        return raw
    if isinstance(raw, dict) and ("ok" in raw or "summary" in raw):
        return ToolResult(
            ok=bool(raw.get("ok", True)),
            summary=str(raw.get("summary") or "")[:2000],
            data=raw.get("data"),
            artifacts=[str(a) for a in (raw.get("artifacts") or [])],
            warnings=[str(w) for w in (raw.get("warnings") or [])],
            error=raw.get("error"),
            error_code=raw.get("error_code") or ("PLUGIN_ERROR" if raw.get("error") else None),
        )
    if isinstance(raw, str):
        return ToolResult(ok=True, summary=raw[:2000], data={"result": raw})
    return ToolResult(ok=True, summary=str(raw)[:2000], data={"result": raw})


def _build_args_model(name: str, params: dict) -> Any:
    """把插件报上来的参数声明变成一个 pydantic 模型。

    要同时认两种写法：

    * 原生插件（`plugin.json` 里手写的）：`{"city": {"type": "str", "desc": "…"}}`
    * **dsh 插件的标准 JSON Schema**：`{"type": "object", "properties": {…}, "required": […]}`

    只认前一种时，后一种会被当成"有两个必填参数，一个叫 type、一个叫 properties"，
    于是插件工具每次调用都报 `type: Field required; properties: Field required` ——
    看着像插件坏了，其实是这边没认出它的 schema（2026-11-02 实测 billion-context
    的 `acp_status`：规划对了、调用直接失败）。

    要更复杂的校验时插件仍可以自己传 `args_model`，这条路径不变。
    """
    from pydantic import Field, create_model

    _TYPES = {"str": str, "string": str, "int": int, "integer": int,
              "float": float, "number": float, "bool": bool, "boolean": bool,
              "list": list, "array": list, "dict": dict, "object": dict}
    raw = params if isinstance(params, dict) else {}

    if str(raw.get("type") or "").lower() == "object" and isinstance(raw.get("properties"), dict):
        need = {str(x) for x in (raw.get("required") or [])}
        fields: dict[str, Any] = {}
        for key, spec in raw["properties"].items():
            spec = spec if isinstance(spec, dict) else {}
            py_type = _TYPES.get(str(spec.get("type") or "string"), str)
            desc = str(spec.get("description") or spec.get("desc") or "")
            if key in need:
                fields[key] = (py_type, Field(..., description=desc))
            else:
                default = spec.get("default")
                if py_type is list and default is None:
                    default = []
                elif py_type is dict and default is None:
                    default = {}
                fields[key] = (py_type, Field(default, description=desc))
        return create_model(f"{name}Args", **fields)

    fields = {}
    for key, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {"desc": str(spec)}
        py_type = _TYPES.get(str(spec.get("type") or "str"), str)
        desc = str(spec.get("desc") or "")
        if spec.get("required", True):
            fields[key] = (py_type, Field(..., description=desc))
        else:
            default = spec.get("default")
            if py_type is list and default is None:
                default = []
            elif py_type is dict and default is None:
                default = {}
            fields[key] = (py_type, Field(default, description=desc))
    return create_model(f"{name}Args", **fields)


class PluginHost:
    """所有插件的容器 + 事件分发器。全局一个，进程内共享。"""

    def __init__(self) -> None:
        self.plugins: list[Plugin] = []
        self._tools: list[tuple[Plugin, Any]] = []
        self._prompts: list[tuple[Plugin, str]] = []
        self._routes: list[tuple[Plugin, str, str, Callable]] = []
        self._commands: dict[str, tuple[Plugin, str, Callable]] = {}
        self._handlers: dict[str, list[tuple[Plugin, Callable]]] = {}
        self.config_snapshot: dict = {}
        self._loaded = False
        self._lock = threading.Lock()
        # FastAPI 实例（由 server.py 启动时 bind_app）。有了它，每次真重载都会
        # 自动重挂插件接口 —— 见 bind_app 的注释：四个入口少调一个就是半生效状态。
        self._app = None
        # 事件分发的后台队列：handler 慢不能拖住执行器
        self._queue: queue.Queue = queue.Queue(maxsize=500)
        self._worker: threading.Thread | None = None
        self.dropped = 0

    # ── 加载 ────────────────────────────────────────────────
    def bind_app(self, app) -> None:
        """记下 FastAPI 实例，之后每次**真重载**都会自动重挂插件接口。

        为什么放在宿主里，而不是让四个入口各自调：改插件的入口有 reload / switch /
        install / uninstall，漏掉任何一个都会出现半生效状态 ——
        装好了但它的接口 404，或者卸了接口还活着（2026-11-01 两处都踩过）。
        """
        self._app = app

    def route_count(self) -> int:
        """当前插件声明了几条 HTTP 接口（启动日志用它报个数）。"""
        return len(self._routes)

    def stop_all(self) -> None:
        """停掉所有插件的子进程/模块，供更新/卸载替换目录前调用。"""
        with self._lock:
            self._reset()
            self._loaded = False

    def _sync_routes(self) -> None:
        if getattr(self, "_app", None) is not None:
            self.include_routes(self._app)

    def load(self, cfg, force: bool = False) -> list[Plugin]:
        """扫描并加载全部插件。**失败绝不抛异常**，只标记这一个不可用。"""
        if self._loaded and not force:
            return self.plugins

        with self._lock:
            if self._loaded and not force:
                return self.plugins
            self._load_locked(cfg)
        # 出了锁再重挂：`include_routes` 自己要拿同一把锁，而它是普通 Lock
        # （不可重入），在 with 里调会直接死锁。
        self._sync_routes()
        return self.plugins

    def _load_locked(self, cfg) -> None:
        """真正的扫描加载。调用方必须已经持有 `_lock`。"""
        self._reset()
        self.config_snapshot = {
            "model": str(getattr(cfg, "model", "") or ""),
            "workspace": str(getattr(cfg, "workspace", "") or ""),
            "read_dirs": [str(p) for p in (getattr(cfg, "read_dirs", ()) or ())],
            "write_dirs": [str(p) for p in (getattr(cfg, "write_dirs", ()) or ())],
        }
        root = _plugins_root(cfg)
        if not root.is_dir():
            self._loaded = True
            return

        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "_", "__")):
                continue
            if not (child / MANIFEST).is_file():
                continue
            plugin = _read_manifest(child)
            if plugin is None:
                continue
            plugin.enabled = _is_enabled(cfg, plugin)
            self.plugins.append(plugin)
            if not plugin.enabled:
                continue
            try:
                self._activate(plugin, cfg)
            except Exception as e:  # noqa: BLE001 —— 单个插件坏了不能拖垮程序
                # setup 可能已经注册了一半工具/路由：失败时必须撤回，
                # 否则“不可用”的插件仍会出现在工具清单里，调用就报错。
                self._rollback(plugin)
                plugin.available = False
                plugin.error = f"{type(e).__name__}: {e}"
                plugin.reason = "加载失败，详见错误"
        self._loaded = True

    def _rollback(self, plugin: Plugin) -> None:
        """撤回一个插件已经注册到宿主里的工具/提示词/路由/命令/事件。"""
        pid = getattr(plugin, "id", "")
        if not pid:
            return
        self._tools = [(p, t) for p, t in self._tools if getattr(p, "id", "") != pid]
        self._prompts = [(p, s) for p, s in self._prompts if getattr(p, "id", "") != pid]
        self._routes = [r for r in self._routes if getattr(r[0], "id", "") != pid]
        self._commands = {k: v for k, v in self._commands.items()
                          if getattr(v[0], "id", "") != pid}
        for event, handlers in list(self._handlers.items()):
            self._handlers[event] = [
                (p, h) for p, h in handlers if getattr(p, "id", "") != pid]
        try:
            plugin.tools.clear()
            plugin.commands.clear()
        except Exception:  # noqa: BLE001
            pass

    def _reset(self) -> None:
        # 先关掉上一批插件的**外部进程**再清空列表。
        #
        # dsh 插件的 module 是 DshBridge —— 一个 Node 子进程。重载时如果只是把
        # `self.plugins` 清空，旧进程的 stdin 管道还开着，它不会自己退；重载十次
        # 就是十个 node 常驻。这个泄漏在"改插件 → 重载 → 再看"的循环里几乎必然发生。
        for plugin in self.plugins:
            stop = getattr(plugin.module, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001 —— 关不掉旧进程不该挡住重载
                    pass
        self.plugins = []
        self._tools = []
        self._prompts = []
        self._routes = []
        self._commands = {}
        self._handlers = {}

    def _activate(self, plugin: Plugin, cfg) -> None:
        plugin.api = PluginAPI(plugin, self)
        if plugin.kind == "dsh":
            from .dsh_host import activate_dsh   # 延迟导入：不用 dsh 插件的人不必装 Node

            activate_dsh(plugin, self, cfg)
            return
        plugin.module = _load_module(plugin)
        setup = getattr(plugin.module, "setup", None)
        if not callable(setup):
            raise ValueError("main.py 里没有 setup(api) 函数")
        setup(plugin.api)

    # ── 插件调用的注册口（只给 PluginAPI 用）─────────────────
    def add_tool(self, plugin: Plugin, tool) -> None:
        # 重名就拒：两个插件抢同一个工具名，模型会调到哪个全看加载顺序，
        # 这种"看运气"的行为必须在装的时候就说清楚。
        for p, t in self._tools:
            if t.name == tool.name:
                raise ValueError(f"工具名 {tool.name} 已被插件 {p.id} 占用")
        self._tools.append((plugin, tool))
        plugin.tools.append(tool.name)

    def add_prompt(self, plugin: Plugin, text: str) -> None:
        self._prompts.append((plugin, text))

    def add_route(self, plugin: Plugin, method: str, path: str, handler: Callable) -> None:
        self._routes.append((plugin, method, path, handler))

    def add_command(self, plugin: Plugin, name: str, description: str, fn: Callable) -> None:
        key = str(name or "").strip().lstrip("/")
        if not key:
            raise ValueError("命令名不能为空")
        if key in self._commands:
            raise ValueError(f"命令 /{key} 已被插件 {self._commands[key][0].id} 占用")
        self._commands[key] = (plugin, description, fn)
        plugin.commands.append(key)

    def add_handler(self, plugin: Plugin, event: str, handler: Callable) -> None:
        if event not in EVENT_TYPES:
            raise ValueError(
                f"不认识的事件 {event!r}。可用：{', '.join(EVENT_TYPES)}")
        self._handlers.setdefault(event, []).append((plugin, handler))
        self._ensure_worker()

    # ── 给主程序用的读取口 ──────────────────────────────────
    def tools(self) -> list[Any]:
        # 只暴露已启用且加载成功的插件：失败插件即使残留注册项也不能给模型看到。
        return [t for p, t in self._tools
                if bool(getattr(p, "enabled", True))
                and bool(getattr(p, "available", True))]

    def prompt_text(self) -> str:
        if not self._prompts:
            return ""
        lines = ["## 插件附加规则（来自已安装的插件）"]
        for plugin, text in self._prompts:
            lines.append(f"### {plugin.name}\n{text}")
        return "\n\n".join(lines)

    def commands(self) -> dict[str, dict]:
        return {k: {"plugin": p.id, "description": d} for k, (p, d, _) in self._commands.items()}

    def run_command(self, name: str, arg: str = "") -> str | None:
        item = self._commands.get(str(name or "").strip().lstrip("/"))
        if item is None:
            return None
        plugin, _desc, fn = item
        try:
            return str(fn(arg) or "")
        except Exception as e:  # noqa: BLE001
            return f"插件 {plugin.id} 执行 /{name} 出错：{type(e).__name__}: {e}"

    def include_routes(self, app) -> int:
        """把插件的 HTTP 接口挂到 FastAPI 上。返回挂了几条。

        **每次挂之前先把上一轮挂的摘掉**。路由的视图是 `_wrap_route(plugin, handler)`，
        闭包把这个 plugin 对象连同它的 handler 一起钉住了，后果有两个：

        - 停用插件后接口还能访问 —— "停用"说的是不加载，结果它还在应答；
        - 重载插件后同一路径会挂上第二条（旧的那条仍在列表前面），
          请求打给谁取决于顺序，用户改完插件代码发现"没生效"，很难查到是这儿。

        摘法就是 `app.routes.remove(...)`：FastAPI 的路由表就是个列表，
        删掉之后匹配不到，闭包随之释放。正在处理的那个请求不受影响（路由对象
        已经在调用栈上了）。
        """
        mounted = getattr(app, "_laser_plugin_routes", [])
        # 摘 + 挂这一整段要串起来：两个窗口同时切换插件时，`remove` 和 `append`
        # 会交错（"读列表 → 逐个删 → 清空记录 → 再挂"不是一步），
        # 结果是路由挂了两遍或者一遍都没挂。用宿主那把锁，load 也是它 ——
        # 调用方都是"load 完再 include"，锁已经释放，不会嵌套。
        with self._lock:
            for route in list(mounted):
                try:
                    app.routes.remove(route)
                except ValueError:
                    pass              # 已经被别处摘掉了，不算错
            app._laser_plugin_routes = []

            if not self._routes:
                return 0
            count = 0
            for plugin, method, path, handler in self._routes:
                # `app.add_api_route(...)` **没有返回值**（FastAPI 里它的签名就是 -> None），
                # 所以不能 `route = app.add_api_route(...)` —— 那样拿到的是 None，
                # 记下来的全是 None，`app.routes.remove(None)` 抛 ValueError 被吞掉，
                # 于是"摘掉上一轮"从来就没生效过（实测：停用后接口照样 200，
                # 而且每重载一次就多挂一条同路径的路由）。
                # 改成按"前后长度差一"取那一条。
                before = len(app.routes)
                app.add_api_route(
                    path, _wrap_route(plugin, handler), methods=[method],
                    name=f"plugin_{plugin.id}_{count}", include_in_schema=True,
                )
                if len(app.routes) > before:
                    app._laser_plugin_routes.append(app.routes[-1])
                count += 1
            return count

    # ── 事件分发 ────────────────────────────────────────────
    def fire(self, event: dict) -> None:
        """把一条运行事件发给插件。**不阻塞**：塞队列就走。"""
        if not self._handlers:
            return
        kind = str((event or {}).get("type") or "")
        if kind == "notice":
            # notice 有十七八处，全是"正在汇总""还在拆步骤"这种进度话。
            # 只把 err 级转给插件 —— 插件要听的是"出事了"，不是"在干活"。
            if (event or {}).get("level") != "err":
                return
            kind = "notice_err"
        elif kind not in EVENT_TYPES:
            return
        if not self._handlers.get(kind):
            return
        try:
            self._queue.put_nowait((kind, dict(event or {})))
        except queue.Full:
            self.dropped += 1        # 插件跟丢事件是自己太慢，不能让主流程等

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._drain, daemon=True, name="plugin-events")
        self._worker.start()

    def _drain(self) -> None:
        while True:
            name, payload = self._queue.get()
            for plugin, handler in self._handlers.get(name, []):
                started = time.monotonic()
                try:
                    handler(payload)
                except Exception as e:  # noqa: BLE001 —— 插件抛异常不能影响别人
                    plugin.error = f"事件 {name} 处理出错：{type(e).__name__}: {e}"
                cost = time.monotonic() - started
                if cost > 2.0:
                    plugin.reason = f"处理 {name} 用了 {cost:.1f} 秒，会拖慢事件"

    def bridge(self, pid: str):
        """取某个插件的 Node 桥；不是 dsh 插件（或没加载）就返回 None。

        模型库要拿它现查内核端口 —— 存死端口的话程序一重启那些模型就废了。
        """
        from .dsh_host import DshBridge

        for plugin in self.plugins:
            if plugin.id == pid and isinstance(plugin.module, DshBridge):
                return plugin.module
        return None

    def status(self) -> dict:
        # 宿主模式：`kernel` 是真 dsh 内核、`emulate` 是兼容层。
        # 把"用户选了什么"和"最后用了什么"一起给出去 —— 选了真内核却退回兼容层时，
        # 界面上必须能看出是被降级了，而不是插件"莫名不好用"。
        from .dsh_host import DshBridge

        bridges = [p.module for p in self.plugins if isinstance(p.module, DshBridge)]
        modes = {b.mode for b in bridges}
        requested = next((b.requested for b in bridges), "auto")
        return {
            "plugins": [p.public() for p in self.plugins],
            "commands": self.commands(),
            "tool_count": len(self._tools),
            "dropped_events": self.dropped,
            "host_mode": (sorted(modes)[0] if len(modes) == 1 else ("mixed" if modes else "")),
            "host_mode_requested": requested or "auto",
        }


def _wrap_route(plugin: Plugin, handler: Callable):
    """把插件的 handler 包成 FastAPI 视图：兼容同步/异步、自动兜异常。

    为什么兜：插件 handler 抛异常时，FastAPI 会返回 500 并打一整页 traceback，
    用户看到的是"程序崩了"。这里改成结构化错误，并注明是哪个插件的哪条路由。

    **`Request` 必须在模块顶层导入**（见文件头的 import）。本文件开了
    `from __future__ import annotations`，注解全是字符串；FastAPI 用
    `get_type_hints` 在**模块全局**里找 `Request`，函数内 import 的名字它看不见 ——
    结果把 `request` 当成一个必填的查询参数，访问时返回 422（实测踩过）。
    """
    import inspect

    from fastapi import Request  # noqa: F401 —— 只是为了 get_type_hints 能解析

    async def view(request: Request):
        from fastapi.responses import JSONResponse

        try:
            payload: dict = {}
            if request.method in ("POST", "PUT", "PATCH"):
                try:
                    payload = await request.json()
                except Exception:  # noqa: BLE001
                    payload = {}
            kwargs = {"body": payload, "query": dict(request.query_params)}
            call = (lambda: handler(**kwargs) if _accepts_kwargs(handler)
                    else handler())
            if inspect.iscoroutinefunction(handler):
                result = call()
            else:
                # 原生插件的 handler 多半是同步阻塞函数（读文件/发 HTTP）。
                # 直接放在事件循环里会把 SSE 心跳和其它请求一起卡住。
                from starlette.concurrency import run_in_threadpool

                result = await run_in_threadpool(call)
            if inspect.isawaitable(result):
                result = await result
            return JSONResponse(result if isinstance(result, (dict, list)) else {"data": result})
        except Exception as e:  # noqa: BLE001
            hint = ""
            if isinstance(e, TypeError) and "positional argument" in str(e):
                # 最常见的写法错误：形参起了别的名字（`ctx, req`、`request`…）。
                # `_accepts_kwargs` 只认 body / query / **kwargs，认不出来就会
                # 退化成 `handler()` —— 于是"参数少了一个"，而这句报错本身
                # 完全看不出是命名问题（2026-11-01 自己踩到）。
                hint = "（handler 的形参要叫 body / query，或者干脆不带参数）"
            return JSONResponse(
                {"error": f"插件 {plugin.id} 的接口出错：{type(e).__name__}: {e}{hint}",
                 "plugin": plugin.id},
                status_code=500,
            )

    return view


def _accepts_kwargs(fn: Callable) -> bool:
    import inspect

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(p.kind is inspect.Parameter.VAR_KEYWORD or p.name in ("body", "query")
               for p in sig.parameters.values())


def _plugins_root(cfg) -> Path:
    raw = str(getattr(cfg, "plugins_root", "") or "").strip()
    return Path(raw) if raw else Path("plugins")


def _is_enabled(cfg, plugin: Plugin) -> bool:
    """这个插件该不该启用。四层判定，越靠前越"新"：

    1. `PLUGINS_OFF` → 关（界面上刚点的"停用"）
    2. `PLUGINS_ON`  → 开（界面上刚点的"启用"，能盖过插件的 `default:false`）
    3. `PLUGINS` 白名单（手写在 .env 里的，语义和 `SKILLS` 完全一致）：
       没表态时按插件自己的 `default`，写 `none` 全关，其余只开列出来的
    4. 都没有 → 插件的 `default`

    为什么 1/2 在白名单前面：那两个是用户在界面上刚点的，比配置文件里手写的
    白名单更新。反过来的话，用户在界面上启用了某个插件，一次刷新又变回关的，
    会以为按钮坏了。
    """
    on = getattr(cfg, "plugins_on", frozenset()) or frozenset()
    off = getattr(cfg, "plugins_off", frozenset()) or frozenset()
    if plugin.id in off:
        return False
    if plugin.id in on:
        return True

    raw = getattr(cfg, "plugins_enabled", frozenset()) or frozenset()
    if not raw:
        return plugin.by_default
    if "_none_" in raw:
        return False
    return plugin.id in raw


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _read_manifest(path: Path) -> Plugin | None:
    try:
        data = json.loads((path / MANIFEST).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = str(data.get("id") or path.name).strip()
    if not _PLUGIN_ID_RE.match(pid) or pid in (".", ".."):
        # 插件 id 会参与目录名/模块名/HTTP 路由；只允许稳定的小写字符，
        # 防止 `../` 或平台保留字符把落点带到别处。
        return None
    return Plugin(
        id=pid,
        name=str(data.get("name") or pid),
        version=str(data.get("version") or ""),
        kind=str(data.get("kind") or "native").strip().lower(),
        path=path,
        entry=str(data.get("entry") or DEFAULT_ENTRY),
        contributes=data.get("contributes") if isinstance(data.get("contributes"), dict) else {},
        credit=data.get("credit") if isinstance(data.get("credit"), dict) else {},
        source=data.get("source") if isinstance(data.get("source"), dict) else {},
        by_default=_flag(data.get("default", True)),
        enabled=_flag(data.get("default", True)),
    )


def _load_module(plugin: Plugin):
    entry = (plugin.path / plugin.entry) if plugin.path else None
    if entry is None or not entry.is_file():
        raise FileNotFoundError(f"找不到入口文件：{plugin.entry}")
    # 清单里的 entry 是用户可改的：必须仍落在插件自己目录内，
    # 不能写成 `../../app/xxx.py` 把宿主代码当插件加载。
    try:
        entry.resolve().relative_to(plugin.path.resolve())
    except (OSError, ValueError):
        raise FileNotFoundError(f"插件入口越界：{plugin.entry}") from None
    name = f"laser_plugin_{plugin.id}"
    spec = importlib.util.spec_from_file_location(name, entry)
    if spec is None or spec.loader is None:
        raise ImportError(f"加载不了 {entry}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── 全局单例 ────────────────────────────────────────────────────
# （2026-11-22 审查）这里原来还有模块级 load()/status() 包装，全项目
# 所有调用方都直接用 HOST.load()/HOST.status()，0 个 import —— 已删。
HOST = PluginHost()
