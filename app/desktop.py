"""LAser 桌面外壳。

后端还是那个 FastAPI，前端还是那份 index.html，只是把浏览器换成一个
**原生窗口**（Windows 上走 Edge WebView2）。对外只提供桌面端一种形态。

    python -m app.desktop             正常启动窗口
    python -m app.desktop --selftest  只验证服务能起来，不开窗口（CI/自测用）
    python -m app.desktop --headless  只起后端不开界面（调试用，不对外开放入口）

为什么不用 Electron：这里没有任何 Node 构建需求，Electron 只会让安装包从
几十兆涨到几百兆，还得为演示环境准备 Node；pywebview 复用系统自带的
WebView2，一条命令装完。

## 外部来源与许可

- **pywebview**（BSD-3-Clause）：只按官方 API 用法调用 `create_window` / `js_api` /
  `create_file_dialog`，没有复制它的示例工程结构。窗口内启动页（`_SPLASH_TEMPLATE`）
  是本项目自写的，没有用 PyInstaller 的 `pyi_splash`（见 laser.spec 的 excludes）。
- **Microsoft Edge WebView2 Runtime**：由 pywebview 调起系统已安装的运行时，
  不随本包分发；未安装时由 pywebview 负责提示。
- 窗口图标 `assets/icon.ico` 由 `scripts/make_icon.py` 从母版 `assets/icon_source.png` 派生。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

import uvicorn

from . import log, state
from .config import CONFIG

WINDOW_TITLE = "LAser · 本地智能体"
WINDOW_SIZE = (1440, 900)
MIN_SIZE = (1080, 680)

# 探活 127.0.0.1 不能走系统代理：设了 HTTP_PROXY 的机器上，urllib 默认 opener
# 会把本机请求也发给代理，于是后端明明起来了却一直"启动超时"（dsh_host 里踩过）。
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pick_port(preferred: int, host: str = "127.0.0.1") -> int:
    """端口被占就临时要一个空闲端口，不要让用户看到地址冲突报错。

    `host` 要跟实际监听地址一致：LAN HTTPS 绑 0.0.0.0，只在 127.0.0.1
    上试端口会漏掉“别的网卡已占用”的情况。
    """
    for port in (preferred, 0):
        sock = socket.socket()
        try:
            sock.bind((host, port))
            chosen = sock.getsockname()[1]
            return chosen
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError("找不到可用端口")


class PreviewWindowApi:
    """独立预览窗口自己的最小 JS API：只负责关闭自己。"""

    def __init__(self) -> None:
        self._window = None

    def close_window(self) -> bool:
        try:
            if self._window is not None:
                self._window.destroy()
            return True
        except Exception:  # noqa: BLE001
            return False


class NativeApi:
    """暴露给前端的原生能力：选目录 + 打开独立预览窗口。

    pywebview 会把这里的公开方法挂到页面的 `window.pywebview.api` 上；
    用浏览器打开时没有这个对象，前端会自动退化成应用内弹窗。
    """

    def __init__(self) -> None:
        # 必须以下划线开头。pywebview 起窗口时会把 js_api 对象的**公开属性**
        # 递归枚举一遍，好在 JS 侧生成调用入口；`self.window` 这种公开引用会被它
        # 一路走到 Window.native → .NET 窗体的 AccessibilityObject，
        # 于是启动时刷几千条 COM 异常、日志涨到几 MB、界面直接"未响应"。
        # 私有属性会被跳过（util.get_functions 里 `name.startswith('_')` 就 continue）。
        self._window = None
        # 独立预览窗要留住引用，否则被 GC 后窗口会莫名其妙消失。
        self._previews: list = []

    def open_preview_window(self, url: str, title: str = "预览") -> bool:
        """打开一个真正的桌面窗口，可以拖到主程序窗口外面。

        只允许打开同源的 `/preview-window`，或带一次性预览 token 的
        `/__desktop` 入口（后者先给预览窗种自己的 Cookie）；避免 JS 侧把
        任意地址（包括 file://、外部网站或内网接口）交给原生窗口。
        """
        import webview

        try:
            base = urlsplit(str(self._window.get_current_url() or ""))
            target = urlsplit(str(url or ""))
        except Exception:  # noqa: BLE001
            return False
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            return False
        target_path = target.path.rstrip("/")
        # 普通预览直接开 /preview-window；独立 WebView 没有主窗口 Cookie 时，
        # 先开同源 /__desktop?t=... 种 Cookie，再 302 到 /preview-window。
        if target_path not in ("/preview-window", "/__desktop"):
            return False
        if target_path == "/__desktop" and not target.query:
            return False
        name = " ".join(str(title or "预览").split())[:80] or "预览"
        try:
            api = PreviewWindowApi()
            win = webview.create_window(
                name,
                url=target.geturl(),
                width=1100,
                height=800,
                min_size=(420, 300),
                resizable=True,
                confirm_close=False,
                text_select=True,
                js_api=api,
            )
            if win is None:
                return False
            api._window = win
            self._previews.append(win)
            try:
                win.events.closed += lambda: self._forget_preview(win)
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 打开独立预览窗口失败：{type(e).__name__}: {e}")
            return False

    def _forget_preview(self, win) -> None:
        try:
            self._previews.remove(win)
        except ValueError:
            pass

    def close_all_previews(self) -> bool:
        """主窗关闭时一并销毁独立预览窗，避免 BrowserView.instances 让进程不退出。"""
        try:
            for win in list(self._previews):
                try:
                    win.destroy()
                except Exception:  # noqa: BLE001
                    pass
            self._previews.clear()
            return True
        except Exception:  # noqa: BLE001
            return False

    def pick_folder(self, current: str = "") -> str:
        import webview

        start = current if current and Path(current).is_dir() else str(CONFIG.root)
        try:
            picked = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=start)
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 选择目录失败：{type(e).__name__}: {e}")
            return ""
        if not picked:
            return ""
        return picked[0] if isinstance(picked, (list, tuple)) else str(picked)


class ServerThread(threading.Thread):
    """一个进程里跑两个 uvicorn listener，但共享同一个事件循环。

    - `127.0.0.1:<port>`：桌面窗口、Tailscale Serve 的后端，始终只绑回环；
    - `0.0.0.0:<remote_port>`：LAN 直连，只在远程访问 + 证书都就绪时启动。

    两个 Server 的 lifespan 不能都开：主 HTTP 负责 FastAPI startup/shutdown，
    HTTPS 用 `lifespan="off"`。这样 scheduler/插件/本地 AI 只会初始化一次，
    而 SSE、RunSession、取消标记仍然在同一个 loop 上。
    """

    def __init__(self, port: int, remote_port: int | None = None,
                 tls_cert: str = "", tls_key: str = "", tls_auto: bool = False):
        super().__init__(daemon=True, name="laser-http")
        self.port = port
        self.remote_port = remote_port
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.tls_auto = tls_auto
        self.tls_context: ssl.SSLContext | None = None
        self.server: uvicorn.Server | None = None
        self.servers: list[uvicorn.Server] = []
        self._lock = threading.Lock()

    def run(self) -> None:
        from .server import app as fastapi_app

        import asyncio

        http_cfg = uvicorn.Config(
            fastapi_app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            # 只信任本机反代（Tailscale Serve / 本机 nginx）写来的 X-Forwarded-For。
            # 不跟 FORWARDED_ALLOW_IPS 环境变量走：否则局域网客户端伪造
            # `X-Forwarded-For: 127.0.0.1` 就会被当成本机来源，绕过远程鉴权。
            # 不交给 uvicorn 的 ProxyHeadersMiddleware：它会在应用看到之前
            # 改写 request.client，导致我们无法再判断“真实 TCP 来源是不是
            # 本机反代”。这里保留原始 peer，由 server.py 自己解析受信代理头。
            proxy_headers=False,
            lifespan="on",
        )
        http = uvicorn.Server(http_cfg)

        https: uvicorn.Server | None = None
        if self.remote_port and self.tls_cert and self.tls_key:
            if Path(self.tls_cert).is_file() and Path(self.tls_key).is_file():
                try:
                    # 自己建 SSLContext 并在后台续签时原地重载证书：uvicorn 只在
                    # 启动时读一次 ssl_certfile，程序连续跑过 leaf 有效期后
                    # 新连接会全部握手失败。这里把 context 留在手里，
                    # `load_cert_chain` 对后续握手生效，不用重启/断开会话。
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                    ctx.load_cert_chain(self.tls_cert, self.tls_key)
                    self.tls_context = ctx
                    https_cfg = uvicorn.Config(
                        fastapi_app,
                        host="0.0.0.0",
                        port=self.remote_port,
                        log_level="warning",
                        access_log=False,
                        proxy_headers=False,
                        lifespan="off",       # 关键：startup/shutdown 只跑一次
                        ssl_context_factory=lambda cfg, default: ctx,
                    )
                    https = uvicorn.Server(https_cfg)
                    if self.tls_auto:
                        threading.Thread(target=self._renew_tls_loop, daemon=True,
                                         name="laser-tls-renew").start()
                except Exception as e:  # noqa: BLE001
                    # 证书损坏/权限问题只关闭远程 HTTPS，本地 HTTP 必须照常启动。
                    self.tls_context = None
                    https = None
                    print(f"[LAser] 远程证书加载失败，LAN HTTPS 未启动："
                          f"{type(e).__name__}: {e}", file=sys.stderr)
            else:
                print("[LAser] 远程证书文件不存在，LAN HTTPS 未启动；"
                      "跨网络仍可走 Tailscale。", file=sys.stderr)

        with self._lock:
            self.server = http
            self.servers = [s for s in (http, https) if s is not None]

        # 默认按“没绑定所有网卡”处理；HTTPS 真正起来后再置 True。
        object.__setattr__(CONFIG, "remote_bound", False)
        try:
            asyncio.run(self._serve(http, https))
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 服务异常退出：{type(e).__name__}: {e}", file=sys.stderr)
        finally:
            object.__setattr__(CONFIG, "remote_bound", False)

    def _renew_tls_loop(self) -> None:
        """每 6 小时检查一次自动证书；到期前 30 天原地续签并重载。

        手动证书不碰：用户自己的续签流程（certbot 等）可能正在替换文件，
        程序擅自调用 load_cert_chain 反而会读到写了一半的文件。
        """
        from .security.tls import default_home, ensure_tls_material

        while True:
            time.sleep(6 * 3600)
            try:
                ensure_tls_material(default_home())
                ctx = self.tls_context
                if ctx is not None:
                    ctx.load_cert_chain(self.tls_cert, self.tls_key)
            except Exception as e:  # noqa: BLE001 —— 续签失败不能让进程退出
                print(f"[LAser] 自动 HTTPS 证书续签失败：{type(e).__name__}: {e}",
                      file=sys.stderr)

    async def _serve(self, http: uvicorn.Server,
                     https: uvicorn.Server | None) -> None:
        import asyncio

        http_task = asyncio.create_task(http.serve())
        # 先等主 HTTP 完成 lifespan.startup，再开 HTTPS：
        # 否则远程请求可能在 state.MAIN_LOOP 设置前到达。
        while not http.started and not http.should_exit:
            if http_task.done():
                break
            await asyncio.sleep(0.02)
        if http_task.done() or http.should_exit:
            await asyncio.gather(http_task, return_exceptions=True)
            return

        tasks: list[asyncio.Task] = [http_task]
        if https is not None:
            https_task = asyncio.create_task(https.serve())
            tasks.append(https_task)
            while not https.started and not https.should_exit:
                if https_task.done():
                    break
                await asyncio.sleep(0.02)
            if https.started:
                object.__setattr__(CONFIG, "remote_bound", True)
            else:
                # HTTPS 绑定/证书失败只关闭远程 listener，不能拖死本地桌面。
                print("[LAser] LAN HTTPS 启动失败；本地桌面继续运行。",
                      file=sys.stderr)
                https.should_exit = True
                await asyncio.gather(https_task, return_exceptions=True)
                tasks = [http_task]
                https = None
                object.__setattr__(CONFIG, "remote_bound", False)

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if http_task in done:
            for server in (http, https):
                if server is not None:
                    server.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)
        else:
            # HTTPS 中途失败只收掉远程 listener，本地桌面 HTTP 继续跑。
            if https is not None:
                https.should_exit = True
            await asyncio.gather(https_task, return_exceptions=True)
            object.__setattr__(CONFIG, "remote_bound", False)
            await http_task

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            servers = list(self.servers)
        for server in servers:
            server.should_exit = True
        # 等 lifespan/shutdown 真正跑完：localai/scheduler 的清理都在那里。
        # join 超时只是兜底，不能让关窗口永久卡住。
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=timeout)


def wait_ready(url: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with _NO_PROXY_OPENER.open(url, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _fatal(message: str) -> int:
    """桌面版没有"降级到浏览器"这条路了，起不来就必须把原因说清楚。

    打包后没有控制台，静默失败等于"双击没反应"，所以弹一个系统对话框。
    """
    print(f"[LAser] {message}", file=sys.stderr)
    if CONFIG.frozen:
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "LAser 启动失败", 0x10)
        except Exception:
            pass
    return 1


def _rotate_log_at_startup() -> None:
    """日志是追加写的，不轮转的话用几个月能涨到几十 MB。

    超过 2MB 就把当前这份挪成 .old（保留上一份，排查崩溃时有用）。
    **必须在 log.install() 打开句柄之前做** —— 打开之后再 rename，Windows 上必然失败。
    """
    try:
        log_path = CONFIG.log_path
        if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
            old = log_path.with_name(log_path.name + ".old")
            old.unlink(missing_ok=True)
            log_path.rename(old)
    except OSError:
        pass


def _ensure_streams() -> None:
    """GUI 模式下 `sys.stdout` 可能是 None，直接 print 会抛异常（表现为双击没反应）。

    统一把输出写进 laser.log：既避免崩溃，也方便把日志发给对方排查。

    **复用 log 模块已经打开的那个句柄，不另开一份**：两个句柄各带缓冲地写同一个文件，
    日志的时间线会交错；Windows 上第二个句柄还会让轮转的 rename 永远失败。
    """
    need_log = (sys.stdout is None) or (sys.stderr is None) or CONFIG.frozen
    if not need_log:
        return
    f = log.stream()
    if f is None:
        # 目录只读（例如放在 Program Files）时放弃写日志，不能因此起不来
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = sys.stdout
        return
    try:
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 =====\n")
    except (OSError, ValueError):
        pass
    if sys.stdout is None or CONFIG.frozen:
        sys.stdout = f
    if sys.stderr is None or CONFIG.frozen:
        sys.stderr = f


# 启动画面里的标识：**就是 exe 图标那一张**（web/logo.png 内联成 data URI）。
#
# 为什么不用矢量：2026-10-30 晚换的稿子里，那个 A 是异形（左腿落底、右腿短、底横左伸），
# 手写 path 只能描个大概，一旦和 exe 图标差一点，双击时看到的和任务栏上的就是两张图。
# 为什么必须内联：启动页在本地服务起来**之前**就要显示（NavigateToString，origin 为 null），
# 等不了 /logo.png。图标压到 256px 只有十几 KB，base64 进 HTML 完全可接受。
def _logo_img() -> str:
    import base64

    path = CONFIG.web_dir / "logo.png"
    try:
        raw = path.read_bytes()
    except OSError:                     # 缺图不能让启动页整页白屏，退回纯文字
        return ""
    return ('<img class="logo" alt="LAser" src="data:image/png;base64,'
            + base64.b64encode(raw).decode("ascii") + '">')


# 启动画面的 HTML。用 __LOGO__ / __TARGET__ 占位再 replace，
# 不走 f-string —— 里面有 CSS 和 JS，大括号加倍写错一次就整页白屏。
_SPLASH_TEMPLATE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="color-scheme" content="light">
<style>
  html,body{height:100%;margin:0;background:#F5F6F7;overflow:hidden;
    font-family:"Microsoft YaHei","PingFang SC",-apple-system,sans-serif;
    -webkit-user-select:none;user-select:none}
  .wrap{height:100%;display:flex;flex-direction:column;
    align-items:center;justify-content:center;gap:20px;padding:0 24px}
  .logo{width:60px;height:60px}
  .title{font-size:19px;font-weight:500;color:#0F1115;letter-spacing:.02em}
  .hint{font-size:12.5px;color:#81858C;margin-top:-10px;height:18px}
  .bar{width:170px;height:3px;border-radius:2px;background:#EBEEF2;overflow:hidden}
  .bar i{display:block;width:42%;height:100%;border-radius:2px;background:#4176E6;
    animation:slide 1.15s ease-in-out infinite}
  @keyframes slide{0%{transform:translateX(-100%)}100%{transform:translateX(340%)}}
  .fail{display:none;max-width:430px;text-align:center;font-size:12.5px;
    color:#61666B;line-height:1.95}
  .fail b{display:block;margin-bottom:7px;font-size:13.5px;font-weight:500;color:#0F1115}
  .fail code{background:#EBEEF2;padding:1px 6px;border-radius:4px;font-size:12px}
  .fail a{color:#4176E6;text-decoration:none}
  .fail a:hover{text-decoration:underline}
</style></head><body><div class="wrap">
__LOGO__
<div class="title">LAser</div>
<div class="hint" id="hint">正在启动本地服务…</div>
<div class="bar" id="bar"><i></i></div>
<div class="fail" id="fail">
  <b>本地服务没能启动</b>
  请把程序目录下的 <code>laser.log</code> 发给开发者。<br>
  常见原因：依赖没装全、端口被占用、杀毒软件拦截。<br>
  <a href="#" id="retry">重试一次</a>
</div>
</div>
<script>
(function(){
  var TARGET = "__TARGET__";
  var PROBE  = TARGET + "/api/ping.gif";
  var tries = 0, slowShown = false;
  var hint = document.getElementById('hint');
  var bar  = document.getElementById('bar');
  var fail = document.getElementById('fail');

  function giveUp(){
    bar.style.display  = 'none';
    fail.style.display = 'block';
    hint.textContent   = '';
  }

  var T0 = Date.now();

  function go(){
    if (tries > 140) { giveUp(); return; }     // 140 × 350ms ≈ 50 秒
    tries++;
    var img = new Image();
    img.onload = function(){
      // 正常情况下由宿主去切页面（它 know 什么时候切、切到哪）。
      // 这里只负责把状态说清楚；**万一宿主没切过去**（15 秒还没动静），
      // 页面自己跳 —— 总比让用户对着一个"就绪了"的启动画面干等强。
      if (Date.now() - T0 > 15000) {
        try { location.replace(TARGET); } catch (e) { location.href = TARGET; }
        return;
      }
      hint.textContent = '服务已就绪，正在打开界面…';
      setTimeout(go, 400);
    };
    img.onerror = function(){
      if (!slowShown && tries === 34) {        // 约 12 秒后换一句更安抚的话
        slowShown = true;
        hint.textContent = '第一次启动会慢一些，正在加载数据…';
      }
      setTimeout(go, 350);
    };
    img.src = PROBE + "?t=" + Date.now();     // 加时间戳，免得被缓存成"已就绪"
  }

  document.getElementById('retry').onclick = function(e){
    e.preventDefault();
    tries = 0; slowShown = false;
    fail.style.display = 'none';
    bar.style.display  = 'block';
    hint.textContent = '正在重试…';
    go();
  };

  setTimeout(go, 200);
})();
</script>
</body></html>"""


def _blank_html() -> str:
    """「关闭启动画面」时的页面：一片纯色等后端就绪。

    为什么不干脆返回空串：窗口总得有个东西画，而且这套模板里带着**等就绪再跳转**
    的探测脚本 —— 抽掉它就没人负责把窗口切到界面上了。
    内容用 visibility 藏起来而不是 display:none，是为了让**失败提示还能弹出来**：
    后端真挂掉时对着一片空白，用户连"去看 laser.log"都想不到。
    """
    return _SPLASH_TEMPLATE.replace(
        "</style>",
        "  /* 关闭启动画面：启动阶段什么都不显示，失败提示照旧 */\n"
        "  .wrap>*{visibility:hidden}\n"
        "  .wrap>.fail{visibility:visible}\n"
        "</style>", 1)


def splash_html(target: str) -> str:
    """窗口刚开出来时先显示的东西。

    默认用 `web/splash/` 那套动画（来自 dsh 插件 dsh-startup-screen），
    它要演十几秒，所以揭幕时机交给它自己判断（见 _boot_window）。
    `SPLASH=none` 时只留一片纯色；`SPLASH=off` 或资源缺失时退回原来那张极简图。

    `SPLASH_MODE=daily` 的“今天演过了”**不在这里记**：生成页面就记账会让
    _boot_window 里再判 `available()` 时翻假，动画页刚出来就被主界面顶掉。
    """
    from .splash import available, render, screen

    if screen() == "none":
        return (_blank_html().replace("__LOGO__", _logo_img())
                .replace("__TARGET__", target))

    if available():
        html = render(target)
        if html:
            return html
    return _SPLASH_TEMPLATE.replace("__LOGO__", _logo_img()).replace("__TARGET__", target)


def _release_blocked_handlers() -> None:
    """叫醒正在等电脑确认的远程请求，否则 HTTP 优雅退出会卡满 60 秒。"""
    try:
        from . import remote_confirm

        remote_confirm.cancel_all()
    except Exception:  # noqa: BLE001
        pass


def _shutdown() -> None:
    """退出清理：巡检线程、插件的 Node 宿主、dsh web 的 Node 都要收掉。

    这些原本只在进程被强杀时才结束 —— 表现是"窗口关了，任务管理器里还有 node.exe"，
    而巡检线程一直活到进程退出。
    """
    _release_blocked_handlers()
    try:
        from . import scheduler

        scheduler.stop()
    except Exception:  # noqa: BLE001 —— 退出路径上不值得再报错
        pass
    try:
        from .plugins import HOST

        HOST.stop_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import dsh_web

        dsh_web.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import remote_confirm

        remote_confirm.cancel_all()
    except Exception:  # noqa: BLE001
        pass
    try:
        # 关窗口时直接停一次；FastAPI 的 shutdown 还会再调一次，幂等。
        # 不依赖 server 线程是否来得及跑完 lifespan，避免留下 7.6 GB 的孤儿服务。
        from . import localai

        localai.shutdown()
    except Exception:  # noqa: BLE001
        pass


def _boot_window(window, server: ServerThread, url: str,
                 entry_url: str = "", timeout: float = 90.0) -> None:
    """在 pywebview 的线程里跑：先让启动画面画出来，再启动服务，就绪后切页面。

    为什么要留那 150ms：pandas / fastapi 这一串导入会猛吃 GIL，
    如果和界面线程建 WebView2 撞在一起，窗口就会先"假死"几秒。
    """
    time.sleep(0.15)
    server.start()
    print(f"[LAser] 后端启动中 {url}")
    if not wait_ready(url + "/api/health", timeout=timeout):
        print("[LAser] 后端启动超时；启动画面会在约 50 秒后提示查看 laser.log")
        return
    print(f"[LAser] 服务已就绪 {url}，正在加载界面")
    from .splash import available, mark_shown

    if available():
        # `SPLASH_MODE=daily` 在这里才记“今天演过了”。不能提前到 splash_html()
        # 里：那会让上面这句 available() 翻假，动画页会被下面的 load_url 顶掉
        # （2026-12-03 实机故障：splash.json 刚写，日志同一秒就“界面已加载”）。
        mark_shown()
        # 动画版启动画面自己负责跳转：它等的是"动画演完 + 后端就绪"两个条件。
        # 这里直接 load_url 会把动画从中间掐断（它要演十几秒，后端两秒就好了）。
        try:
            window.evaluate_js("window.__LASER_READY__ = true")
            print("[LAser] 已通知启动画面：可以揭幕了")
            return
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 通知启动画面失败（退回直接加载）：{type(e).__name__}: {e}")

    try:
        window.load_url(entry_url or url)
        print("[LAser] 界面已加载")
    except Exception as e:  # noqa: BLE001
        # 切不过去也不要静默：启动画面 20 秒后会自己跳过去
        print(f"[LAser] 切换界面失败：{type(e).__name__}: {e}")


def _geom_path() -> Path:
    from .config import CONFIG

    return Path(CONFIG.workspace) / "window.json"


def _load_geom() -> dict:
    """上次关窗时的位置与大小。

    读不到、或者数值明显不合理就用默认值：在 4K 上存过位置、换到 1080p 打开时，
    窗口会整个落在屏幕外 —— "打开看不见窗口"比"记不住位置"严重得多。
    """
    try:
        data = json.loads(_geom_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict = {}
    try:
        w, h = int(data.get("width")), int(data.get("height"))
        if MIN_SIZE[0] <= w <= 6000 and MIN_SIZE[1] <= h <= 6000:
            out["width"], out["height"] = w, h
    except (TypeError, ValueError):
        pass
    try:
        x, y = int(data.get("x")), int(data.get("y"))
        if -4000 <= x <= 8000 and -4000 <= y <= 8000:
            out["x"], out["y"] = x, y
    except (TypeError, ValueError):
        pass
    return out


def _save_geom(window) -> None:
    try:
        data = {"x": int(window.x), "y": int(window.y),
                "width": int(window.width), "height": int(window.height)}
    except Exception:  # noqa: BLE001  有些后端不暴露几何信息
        return
    try:
        p = _geom_path()
        from .atomic import atomic_write_json
        atomic_write_json(p, data, indent=0)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    # 顺序有讲究：先轮转旧日志（此时文件还没被打开），再装日志拿到句柄，
    # 最后把 stdout/stderr 指到**同一个**句柄上。
    _rotate_log_at_startup()
    # 在解析参数之前装：连"--selftest 参数写错"这种早期异常也要能落盘
    log.install()
    _ensure_streams()
    parser = argparse.ArgumentParser(prog="LAser", add_help=True)
    parser.add_argument("--port", type=int, default=CONFIG.port)
    parser.add_argument("--selftest", action="store_true", help="只验证服务可启动")
    parser.add_argument("--headless", action="store_true",
                        help="只起后端不开界面（调试用）")
    args = parser.parse_args(argv)

    ok, msg = CONFIG.ready()
    if not ok:
        print(f"[LAser] {msg}")
    if CONFIG.created_env:
        print(f"[LAser] 已生成默认配置：{CONFIG.env_path}")

    # 首次启动把打包进来的技能落到 exe 旁边 —— 别人只拿到一个 exe 也能直接用
    try:
        from .skills import seed_default_skills

        seeded = seed_default_skills(CONFIG)
        if seeded:
            print(f"[LAser] 已释放内置技能：{', '.join(seeded)}")
            # state 在模块导入时已建过注册表；刚补进来的技能要立刻生效。
            state.rebuild_registry()
    except Exception as e:  # noqa: BLE001  释放失败不该拦住启动
        print(f"[LAser] 内置技能释放跳过：{type(e).__name__}: {e}")

    port = pick_port(args.port)
    state.SERVER_PORT = port
    url = f"http://127.0.0.1:{port}"
    entry_url = f"{url}/__desktop?t={quote(state.DESKTOP_TOKEN)}"

    # 同一用户只允许一个窗口实例：必须在生成 TLS 证书之前。
    # 两个实例同时写同一份 ca/key/cert 会交错，最后得到不配对的证书。
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.CreateMutexW(None, False, "Local\\LAserDesktop")
            if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
                return _fatal("LAser 已经在运行了。请切到已有窗口；如需重开，先完全退出它。")
            globals()["_SINGLE_INSTANCE_HANDLE"] = handle
        except Exception:  # noqa: BLE001 —— 锁失败不该拦住启动
            pass

    # 单实例锁拿到之后再跑保留清理：两个实例同时压同一个 run 会互相删文件。
    # 后台线程不阻塞启动；用户 run 超期只压缩，缓存/版本按上限删。
    try:
        from .retention import startup_prune

        threading.Thread(target=startup_prune, args=(CONFIG,),
                         daemon=True).start()
    except Exception:  # noqa: BLE001 清理失败绝不能拦住启动
        pass

    # 远程 LAN 直连：有手动证书就用手动；否则自动生成本机 CA + leaf。
    # 证书失败不阻止程序启动；只是 LAN HTTPS 不可用，Tailscale 仍可走内部 HTTP。
    tls_cert = str(getattr(CONFIG, "remote_tls_cert", "") or "").strip()
    tls_key = str(getattr(CONFIG, "remote_tls_key", "") or "").strip()
    tls_auto = False
    remote_port: int | None = None
    # tailscale 模式是严格“只走 Tailscale”：不生成 LAN 证书、不绑 0.0.0.0。
    if CONFIG.remote_access and str(getattr(CONFIG, "remote_mode", "auto")) != "tailscale":
        manual_ok = bool(tls_cert and tls_key
                         and Path(tls_cert).is_file() and Path(tls_key).is_file())
        if manual_ok:
            try:
                from .security.tls import validate_material

                ok_cert, why = validate_material(Path(tls_cert), Path(tls_key))
                if not ok_cert:
                    raise ValueError(why)
            except Exception as e:  # noqa: BLE001
                print(f"[LAser] 手动 TLS 证书/私钥无法加载：{type(e).__name__}: {e}；"
                      "将尝试自动证书。", file=sys.stderr)
                manual_ok = False
        if not manual_ok and CONFIG.remote_tls_auto:
            try:
                from .security.tls import default_home, ensure_tls_material

                material = ensure_tls_material(default_home())
                tls_cert = str(material.cert_path)
                tls_key = str(material.key_path)
                tls_auto = True
                object.__setattr__(CONFIG, "remote_tls_cert", tls_cert)
                object.__setattr__(CONFIG, "remote_tls_key", tls_key)
                print(f"[LAser] 已生成本机 HTTPS 证书：{material.cert_path}")
            except Exception as e:  # noqa: BLE001
                print(f"[LAser] 自动 HTTPS 证书失败：{type(e).__name__}: {e}；"
                      "LAN 直连将不可用，跨网络仍可走 Tailscale。", file=sys.stderr)
                tls_cert = tls_key = ""
        elif not manual_ok:
            # 手动证书加载失败、自动证书又关着：别拿那对坏文件去起 HTTPS。
            tls_cert = tls_key = ""
        if tls_cert and tls_key and Path(tls_cert).is_file() and Path(tls_key).is_file():
            configured_lan = int(getattr(CONFIG, "remote_lan_port", 8443) or 8443)
            remote_port = pick_port(configured_lan, host="0.0.0.0")
            # 临时冲突只改本次运行，不写回 .env：否则 8443 空出来后程序
            # 仍会一直用随机端口。下次启动会重新优先尝试用户保存的端口。
            object.__setattr__(CONFIG, "remote_lan_port", remote_port)
        else:
            print("[LAser] 远程访问已开启，但没有可用的 HTTPS 证书；"
                  "LAN 直连未启动。", file=sys.stderr)
    server = ServerThread(port, remote_port, tls_cert, tls_key, tls_auto=tls_auto)

    # ── 无界面模式（仅调试） ──────────────────────────────
    if args.selftest or args.headless:
        server.start()
        if not wait_ready(url + "/api/health"):
            _release_blocked_handlers()
            server.stop()
            server.join(timeout=5)
            _shutdown()
            return _fatal("后端启动超时，请检查依赖是否装全（pip install -r requirements.txt）")
        print(f"[LAser] 服务已就绪 {url}")

        if args.selftest:
            with _NO_PROXY_OPENER.open(url + "/api/health", timeout=3) as r:
                print("[LAser] /api/health ->", r.read().decode("utf-8")[:160])
            # 导出的三个依赖是**可选能力**：缺了不该拦住启动，但打包后最容易漏，
            # 所以自检里单独报一声（漏了 docx 模板的话，Word 导出会在用户手里才炸）
            for mod, label in (("docx", "Word"), ("fpdf", "PDF"), ("openpyxl", "Excel")):
                try:
                    __import__(mod)
                    print(f"[LAser] 导出 {label} 依赖可用")
                except Exception as e:  # noqa: BLE001
                    print(f"[LAser] 导出 {label} 依赖缺失：{type(e).__name__}: {e}")
            try:
                from .libreoffice import status as lo_status

                st = lo_status()
                engine = st.get("engine") or "none"
                print(f"[LAser] 文档引擎："
                      f"{'可用 ' + st.get('version', '') if st.get('available') else '不可用'}"
                      f"[{engine}]（{st.get('exe') or st.get('hint')}）")
            except Exception as e:  # noqa: BLE001
                print(f"[LAser] 文档引擎检测失败：{type(e).__name__}: {e}")
            # 技能是外置目录：打包后最容易漏拷 skills/ 或 ext/route，
            # 自检里把"加载到了哪几个、哪些不可用"直接说出来，比进界面才发现好
            try:
                from .skills import skill_list

                for s in skill_list(CONFIG):
                    if s["enabled"] and s["available"]:
                        print(f"[LAser] 技能可用：{s['name']}（{', '.join(s['tools'])}）")
                    elif s["enabled"]:
                        print(f"[LAser] 技能不可用：{s['name']} —— {s['reason']}")
            except Exception as e:  # noqa: BLE001
                print(f"[LAser] 技能清单读取失败：{type(e).__name__}: {e}")
            _release_blocked_handlers()
            server.stop()
            server.join(timeout=5)
            _shutdown()
            print("[LAser] 自检通过")
            return 0

        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        _release_blocked_handlers()
        server.stop()
        server.join(timeout=5)
        _shutdown()
        return 0

    try:
        import webview
    except ImportError:
        return _fatal(
            "缺少桌面窗口组件 pywebview。\n\n"
            "请先安装依赖：pip install -r requirements.txt"
        )

    # WebView2 默认按 Chromium 的自动播放策略走：没有用户手势就不给放声音。
    # 启动动画的旁白正是在"没有任何点击"的情况下开念的 —— 不加这个参数，
    # 第一句会被静默吞掉，直到用户点一下 SKIP 才出声（那已经演完了）。
    # 这个变量由 WebView2 加载器自己读，必须在 create_window 之前设。
    _args = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
    _flag = "--autoplay-policy=no-user-gesture-required"
    if _flag not in _args:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (_args + " " + _flag).strip()

    # 下载：pywebview 默认**是关的**（`webview.settings['ALLOW_DOWNLOADS'] = False`）。
    # 关着的时候 WebView2 的 DownloadStarting 一进来就 `args.Cancel = True`，
    # 表现就是"点「下载」没反应"—— 页面什么都没发生，也不报错（2026-11-01 用户报的
    # 正是这个）。打开之后它自己弹一个原生「另存为」框，存到用户选的位置。
    # 包 try：万一以后这个键变成只读，也不该让整个窗口起不来。
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:  # noqa: BLE001
        pass

    geom = _load_geom()
    try:
        native = NativeApi()
        window = webview.create_window(
            WINDOW_TITLE,
            html=splash_html(entry_url),  # 立刻有画面，而不是让用户盯着黑屏
            width=geom.get("width", WINDOW_SIZE[0]),
            height=geom.get("height", WINDOW_SIZE[1]),
            # 上次关窗的位置。第一次打开没有记录时 pywebview 自己居中。
            x=geom.get("x"), y=geom.get("y"),
            min_size=MIN_SIZE,
            text_select=True,
            confirm_close=False,
            js_api=native,          # 设置面板里的「选择…」按钮靠它弹原生目录框
        )
        native._window = window

        def _on_closing():
            # 关窗时记下位置和大小：下次打开回到原处。
            _save_geom(window)
            try:
                from . import state

                active = [s for s in list(state.RUNS.values()) if not s.finished]
            except Exception:  # noqa: BLE001
                try:
                    native.close_all_previews()
                except Exception:  # noqa: BLE001
                    pass
                return True          # 状态读不到也不能把窗口锁死
            if not active:
                try:
                    native.close_all_previews()
                except Exception:  # noqa: BLE001
                    pass
                return True
            # pywebview 6.x：closing 处理器返回 **False = 取消关闭**，
            # True/None = 放行。还有任务在跑时先问一句，避免误点 × 把
            # 正在写的报告/PPT 拦腰截断。
            try:
                leave = window.create_confirmation_dialog(
                    "还有任务在运行",
                    f"还有 {len(active)} 个任务在运行。现在关闭会中断它们，确定要退出吗？",
                )
            except Exception:  # noqa: BLE001
                try:
                    native.close_all_previews()
                except Exception:  # noqa: BLE001
                    pass
                return True          # 弹框失败时放行，不能因此永远关不掉
            if not leave:
                return False         # 用户点“取消” = 不关
            # 用户确认退出：只发取消信号，立即放行。不要在 closing 里 sleep 等
            # 线程收尾 —— 那会把窗口冻成“未响应”，而且等完仍返回 False 就永远关不掉。
            for s in active:
                try:
                    s.cancel()
                except Exception:  # noqa: BLE001
                    pass
            try:
                native.close_all_previews()
            except Exception:  # noqa: BLE001
                pass
            return True

        try:
            window.events.closing += _on_closing
        except Exception:  # noqa: BLE001  pywebview 换 API 也不该让窗口起不来
            pass
        print(f"[LAser] 窗口就位 {time.strftime('%H:%M:%S')}")
        # start(func) 在 GUI 起来之后于后台线程调用 func；
        # 服务**在这里**才启动 —— 先让启动画面画出来，再让 pandas 去抢 CPU。
        webview.start(_boot_window, (window, server, url, entry_url))
    except Exception as e:  # noqa: BLE001
        # 启动失败也必须把已经拉起的服务/本地模型/插件宿主收掉，否则缺 WebView2
        # 这种首启失败会留下 node.exe 和 7.6GB 的模型进程。
        try:
            server.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            _shutdown()
        except Exception:  # noqa: BLE001
            pass
        return _fatal(
            f"窗口启动失败：{type(e).__name__}: {e}\n\n"
            "最常见的原因是本机缺少 Edge WebView2 运行时。\n"
            "安装后重试：https://developer.microsoft.com/microsoft-edge/webview2/"
        )

    # 先停 HTTP（不再接新请求、让 lifespan 收尾），再收本地模型/插件。
    server.stop()
    _shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
