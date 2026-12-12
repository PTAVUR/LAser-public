"""起一个 dsh 自己的浏览器界面，用来显示插件的**原版 UI**。

## 为什么需要它

dsh 插件的界面（`client.js`）不是 HTML，是一段跑在 dsh 前端壳里的模块：

```js
window.__ModuleLoader__.load({ id, factory: require => { const React = require('react'); ... } })
```

它要求 `react` / `react-dom` 和一套 `slots` / `locale` 服务，而这套壳只存在于
dsh 自己的前端包里（React 是打进那个 bundle 的，没有独立产物可以借）。
所以"在本程序里重新渲染一遍"这条路走不通 —— 能做的只有两件：
把它的 HTTP 接口转发过来（`/plugin-api/…`，已经做了），或者**用它自己的壳**。

这里就是第二条：`dsh --profile web` 起的是 dsh 真正的浏览器界面，
插件的设置页在里面是原样的。本程序只负责把它拉起来、拿到带 token 的地址。

## 插件怎么进去

`--patch <yml>` 能往 profile 里追加条目。所以 LAser 装的 dsh 插件
（`plugins/<id>/`）会被写成一条 overlay 注进去 —— 用户在 LAser 里装的插件，
在 dsh 界面里也能看到。

**已经在 dsh 的 web profile 里装过的插件不重复注入**：同一个适配器注册两次
会报 `an adapter for provider "x" is already registered`，那条插件就整个起不来
（实测踩过）。
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

# 只在真正需要时才起（用户点"打开 dsh 界面"）。它是个完整 harness，
# 冷启动 20~40 秒，常驻着白占内存。
_URL_RE = re.compile(r"(https?://[^\s]*\?token=[A-Za-z0-9_-]+)")

_lock = threading.Lock()
_state: dict = {"proc": None, "url": "", "error": "", "plugins": []}


def _dsh_bin(packages: Path | None) -> Path | None:
    """dsh 的 CLI 入口。`packages` 是 …/@deepseek-ai 目录。"""
    if not packages:
        return None
    candidate = packages / "dsh" / "lib" / "bin.js"
    return candidate if candidate.is_file() else None


def _already_in_profile(home: Path, plugin_id: str) -> bool:
    """这个插件是不是已经装进 dsh 的 web profile 了。

    装过还再注一次的话，dsh-llm 会拒绝重复注册适配器，整条插件起不来。
    """
    profile = home / "profiles" / "web" / "node_modules"
    if not profile.is_dir():
        return False
    for entry in profile.iterdir():
        if entry.name == plugin_id or entry.name.endswith(f"/{plugin_id}"):
            return True
        manifest = entry / "package.json"
        if manifest.is_file():
            try:
                if json.loads(manifest.read_text(encoding="utf-8")).get("name") == plugin_id:
                    return True
            except (OSError, ValueError):
                continue
    return False


def _overlay(plugins: list, home: Path, folder: Path) -> Path | None:
    """把 LAser 装的 dsh 插件写成 dsh 的 patch 覆盖层。没有可加的就不写。"""
    rows = []
    for plugin in plugins:
        if getattr(plugin, "kind", "") != "dsh" or not plugin.path:
            continue
        if (not re.fullmatch(r"[a-z0-9._-]{1,64}", str(plugin.id or ""))
                or str(plugin.id) in (".", "..")):
            continue
        entry = plugin.path / plugin.entry
        if not entry.is_file() or _already_in_profile(home, plugin.id):
            continue
        try:
            entry.resolve().relative_to(plugin.path.resolve())
        except (OSError, ValueError):
            continue
        rows.append((plugin.id, entry.as_posix()))
    if not rows:
        return None

    lines = ["# 由 LAser 生成：把本程序里装的 dsh 插件注进 dsh 的 web profile", "- insert:"]
    for pid, path in rows:
        lines.append(f"    - id: laser-{pid}")
        lines.append(f"      name: 'file:///{path.lstrip('/')}'")
    target = folder / "overlay.yml"
    # O_EXCL：私有目录里也坚持独占创建；覆盖层内容会进 dsh 的启动参数，
    # 不能被同机其它进程提前放一个同名文件替换掉。
    fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    return target


def launch(packages: Path | None, plugins: list, timeout: float = 120.0) -> dict:
    """起 dsh 界面并返回它的地址。已经在跑就直接复用。"""
    with _lock:
        proc = _state.get("proc")
        if proc is not None and proc.poll() is None and _state.get("url"):
            return {"ok": True, "url": _state["url"], "reused": True,
                    "plugins": _state.get("plugins", [])}

        binary = _dsh_bin(packages)
        if binary is None:
            return {"ok": False, "error": "没找到 dsh 的命令行入口，无法打开它的界面"}
        from .dsh_host import _find_node

        node = _find_node()
        if not node:
            return {"ok": False, "error": "没找到 Node，无法打开 dsh 界面"}

        home = Path(os.getenv("DSH_HOME") or (Path.home() / ".dsh")).expanduser()
        # 私有临时目录：覆盖层里有本机插件路径，不能放在共享 TEMP 的固定文件名上；
        # 每次启动一个 mkdtemp，进程拿到地址/失败后立刻删掉。
        tmpdir = Path(tempfile.mkdtemp(prefix="laser-dsh-ui-"))
        try:
            overlay = _overlay(plugins, home, tmpdir)
        except BaseException:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise

        # `--patch` 必须紧跟 `--profile web`：它是**启动器**的参数，放在
        # `--host/--port` 之后会被当成 web app 的参数，报 `unknown option '--patch'`
        # （而且这个错只有把子进程的输出读回来才看得见，否则就是"没起来"）。
        argv = [node, str(binary), "--profile", "web"]
        if overlay is not None:
            argv += ["--patch", str(overlay)]
        argv += ["--host", "127.0.0.1", "--port", "0", "--no-open"]

        # 工作目录必须是**装了 node_modules 的那一层**（…/app）。
        # `@deepseek-ai/dsh/lib/bin.js` 的 parents 是 lib→dsh→@deepseek-ai→node_modules→app，
        # 拿错一层它会在解析 profile 之前就退出（只花 4 秒，且没有明显报错）。
        workdir = None
        for candidate in (packages.parent.parent if packages else None,
                          Path.home() / ".dsh"):
            if candidate is not None and (candidate / "node_modules").is_dir():
                workdir = candidate
                break
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        from .childenv import clean_env
        try:
            proc = subprocess.Popen(
                argv, cwd=str(workdir) if workdir else None,
                env=clean_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=flags,
            )
        except BaseException:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise

        # stdout 的 readline 是阻塞的：子进程一直不吐换行时，主循环里的
        # deadline 永远不会被检查，请求线程会无限挂住。用一个读线程把行
        # 送进队列，主循环按剩余时间取。
        lines: queue.Queue = queue.Queue()
        collect = {"on": True}

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if collect["on"]:
                        lines.put(line)
            except (OSError, ValueError):
                pass
            finally:
                lines.put(None)

        threading.Thread(target=_reader, daemon=True, name="dsh-ui-reader").start()

        url = ""
        tail: list[str] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                line = lines.get(timeout=min(0.5, max(0.01, deadline - time.time())))
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line is None:
                break
            tail.append(line.strip())
            del tail[:-8]
            match = _URL_RE.search(line)
            if match:
                url = match.group(1)
                # 拿到地址后继续把管道读空，但不再往队列里堆
                collect["on"] = False
                break

        if not url:
            try:
                proc.kill()
            except OSError:
                pass
            shutil.rmtree(tmpdir, ignore_errors=True)
            # 把子进程最后几行带上：起不来的原因（缺包、profile 坏了）都在这几句里，
            # 只回一句"没起来"等于让用户去猜。
            reason = " / ".join(t for t in tail[-3:] if t)[:300]
            return {"ok": False,
                    "error": f"dsh 界面试了 {timeout:.0f} 秒没起来" + (f"：{reason}" if reason else "")}

        # dsh 已在启动时读完 patch；临时覆盖层和它所在目录都可以删了。
        shutil.rmtree(tmpdir, ignore_errors=True)
        _state.update({"proc": proc, "url": url, "error": "",
                       "plugins": [p.id for p in plugins]})
        # 读线程会继续把 stdout 读空（拿到地址后只丢弃），不必再起一个 _drain：
        # 两个线程同时读同一个 pipe 会互相抢行。
        return {"ok": True, "url": url, "reused": False,
                "patched": bool(overlay), "plugins": _state["plugins"]}


def stop() -> None:
    with _lock:
        proc = _state.get("proc")
        _state.update({"proc": None, "url": ""})
    if proc is None:
        return
    try:
        proc.kill()
    except OSError:
        pass


def status() -> dict:
    proc = _state.get("proc")
    alive = bool(proc is not None and proc.poll() is None)
    return {"running": alive, "url": _state.get("url", "") if alive else "",
            "plugins": _state.get("plugins", []) if alive else []}
