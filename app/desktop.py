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
import sys
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn

from . import log
from .config import CONFIG

WINDOW_TITLE = "LAser · 本地智能体"
WINDOW_SIZE = (1440, 900)
MIN_SIZE = (1080, 680)

# 探活 127.0.0.1 不能走系统代理：设了 HTTP_PROXY 的机器上，urllib 默认 opener
# 会把本机请求也发给代理，于是后端明明起来了却一直"启动超时"（dsh_host 里踩过）。
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pick_port(preferred: int) -> int:
    """端口被占就临时要一个空闲端口，不要让用户看到地址冲突报错。"""
    for port in (preferred, 0):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
            chosen = sock.getsockname()[1]
            return chosen
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError("找不到可用端口")


class NativeApi:
    """暴露给前端的原生能力（目前只有一个：弹系统文件夹选择框）。

    pywebview 会把这里的公开方法挂到页面的 `window.pywebview.api` 上；
    用浏览器打开时没有这个对象，前端会自动退化成"手动粘贴路径"。
    选目录必须走原生对话框：让用户手打 `D:\\数据\\2026` 很容易多一个空格。
    """

    def __init__(self) -> None:
        # 必须以下划线开头。pywebview 起窗口时会把 js_api 对象的**公开属性**
        # 递归枚举一遍，好在 JS 侧生成调用入口；`self.window` 这种公开引用会被它
        # 一路走到 Window.native → .NET 窗体的 AccessibilityObject，
        # 于是启动时刷几千条 COM 异常、日志涨到几 MB、界面直接"未响应"。
        # 私有属性会被跳过（util.get_functions 里 `name.startswith('_')` 就 continue）。
        self._window = None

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
    def __init__(self, port: int):
        super().__init__(daemon=True, name="laser-http")
        self.port = port
        self.server: uvicorn.Server | None = None

    def run(self) -> None:
        from .server import app as fastapi_app

        # 远程访问开着才绑所有网卡（REMOTE_ACCESS=1，重启生效）；
        # 默认仍然只绑回环 —— 绑定面就是攻击面，不用的网卡一寸都不多开。
        host = "0.0.0.0" if getattr(CONFIG, "remote_access", False) else "127.0.0.1"
        # 记住"这次进程实际绑到了所有网卡"：用户运行中关掉远程开关时，
        # 监听不会立刻收回来，但鉴权不能跟着关 —— 否则局域网用 Host: localhost
        # 就能冒充本机。server.py 的中间件同时看 remote_access 和这个值。
        object.__setattr__(CONFIG, "remote_bound", host == "0.0.0.0")
        cfg = uvicorn.Config(
            fastapi_app,
            host=host,
            port=self.port,
            log_level="warning",
            access_log=False,
            # 只信任本机反代（Tailscale Serve / 本机 nginx）写来的 X-Forwarded-For。
            # 不跟 FORWARDED_ALLOW_IPS 环境变量走：否则局域网客户端伪造
            # `X-Forwarded-For: 127.0.0.1` 就会被当成本机来源，绕过远程鉴权。
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1,::1",
        )
        self.server = uvicorn.Server(cfg)
        try:
            self.server.run()
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 服务异常退出：{type(e).__name__}: {e}", file=sys.stderr)

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True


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
    """
    from .splash import available, mark_shown, render, screen

    if screen() == "none":
        return (_blank_html().replace("__LOGO__", _logo_img())
                .replace("__TARGET__", target))

    if available():
        html = render(target)
        if html:
            # `SPLASH_MODE=daily` 时记一笔"今天演过了"。其它模式这个函数是空操作 ——
            # 默认不该在 data/ 里留状态文件。
            mark_shown()
            return html
    return _SPLASH_TEMPLATE.replace("__LOGO__", _logo_img()).replace("__TARGET__", target)


def _shutdown() -> None:
    """退出清理：巡检线程、插件的 Node 宿主、dsh web 的 Node 都要收掉。

    这些原本只在进程被强杀时才结束 —— 表现是"窗口关了，任务管理器里还有 node.exe"，
    而巡检线程一直活到进程退出。
    """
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


def _boot_window(window, server: ServerThread, url: str, timeout: float = 90.0) -> None:
    """在 pywebview 的线程里跑：先让启动画面画出来，再启动服务，就绪后切页面。

    为什么要留那 150ms：pandas / fastapi 这一串导入会猛吃 GIL，
    如果和界面线程建 WebView2 撞在一起，窗口就会先"假死"几秒。
    """
    time.sleep(0.15)
    server.start()
    print(f"[LAser] 后端启动中 {url}")
    if not wait_ready(url + "/api/status", timeout=timeout):
        print("[LAser] 后端启动超时；启动画面会在约 50 秒后提示查看 laser.log")
        return
    print(f"[LAser] 服务已就绪 {url}，正在加载界面")
    from .splash import available

    if available():
        # 动画版启动画面自己负责跳转：它等的是"动画演完 + 后端就绪"两个条件。
        # 这里直接 load_url 会把动画从中间掐断（它要演十几秒，后端两秒就好了）。
        try:
            window.evaluate_js("window.__LASER_READY__ = true")
            print("[LAser] 已通知启动画面：可以揭幕了")
            return
        except Exception as e:  # noqa: BLE001
            print(f"[LAser] 通知启动画面失败（退回直接加载）：{type(e).__name__}: {e}")

    try:
        window.load_url(url)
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
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, p)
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
    except Exception as e:  # noqa: BLE001  释放失败不该拦住启动
        print(f"[LAser] 内置技能释放跳过：{type(e).__name__}: {e}")

    port = pick_port(args.port)
    url = f"http://127.0.0.1:{port}"
    server = ServerThread(port)

    # ── 无界面模式（仅调试） ──────────────────────────────
    if args.selftest or args.headless:
        server.start()
        if not wait_ready(url + "/api/status"):
            server.stop()
            return _fatal("后端启动超时，请检查依赖是否装全（pip install -r requirements.txt）")
        print(f"[LAser] 服务已就绪 {url}")

        if args.selftest:
            with _NO_PROXY_OPENER.open(url + "/api/status", timeout=3) as r:
                print("[LAser] /api/status ->", r.read().decode("utf-8")[:160])
            # 导出的三个依赖是**可选能力**：缺了不该拦住启动，但打包后最容易漏，
            # 所以自检里单独报一声（漏了 docx 模板的话，Word 导出会在用户手里才炸）
            for mod, label in (("docx", "Word"), ("fpdf", "PDF"), ("openpyxl", "Excel")):
                try:
                    __import__(mod)
                    print(f"[LAser] 导出 {label} 依赖可用")
                except Exception as e:  # noqa: BLE001
                    print(f"[LAser] 导出 {label} 依赖缺失：{type(e).__name__}: {e}")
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
            server.stop()
            print("[LAser] 自检通过")
            return 0

        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        server.stop()
        return 0

    # ── 桌面模式：先开窗（启动画面），服务在后台线程起 ──────────
    # 同一用户只允许一个窗口实例：两个实例会各自读改写 .env/models/schedules，
    # 后保存的旧值会覆盖先保存的新值（进程内锁管不到另一个进程）。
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
            html=splash_html(url),  # 立刻有画面，而不是让用户盯着黑屏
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
        # 关窗时记下位置和大小：下次打开回到原处。
        # 不加这一条，程序永远开在屏幕正中同一个尺寸 —— 双屏用户每次都要手动挪。
        try:
            window.events.closing += lambda: _save_geom(window)
        except Exception:  # noqa: BLE001  pywebview 换 API 也不该让窗口起不来
            pass
        print(f"[LAser] 窗口就位 {time.strftime('%H:%M:%S')}")
        # start(func) 在 GUI 起来之后于后台线程调用 func；
        # 服务**在这里**才启动 —— 先让启动画面画出来，再让 pandas 去抢 CPU。
        webview.start(_boot_window, (window, server, url))
    except Exception as e:  # noqa: BLE001
        return _fatal(
            f"窗口启动失败：{type(e).__name__}: {e}\n\n"
            "最常见的原因是本机缺少 Edge WebView2 运行时。\n"
            "安装后重试：https://developer.microsoft.com/microsoft-edge/webview2/"
        )

    _shutdown()
    server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
