"""`/api/plugins` 相关路由。

插件和技能是两套东西（见 app/plugins.py 开头那张表），接口也分开：
技能在「设置 → 技能」，插件在「设置 → 插件」。混在一起用户会以为
"插件 = 更高级的技能"，然后拿技能的用法去套插件。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from ..config import CONFIG
from ..market import MarketError
from ..market import check_updates as market_check_updates
from ..market import install as market_install
from ..market import search as market_search
from ..market import uninstall as market_uninstall
from ..market import update as market_update
from ..plugins import HOST

router = APIRouter()


async def _confirm_remote(request: Request, kind: str, title: str,
                          detail: str) -> None:
    """远程插件动作必须电脑端确认；本机来源直接放行。

    用异步等待，不占 FastAPI 线程池：否则 8 个待确认动作就能把线程池
    占满，连电脑端轮询 `/api/remote/actions` 都拿不到线程。
    """
    from .. import remote_confirm
    from ..remote_policy import LEASE, audit
    from .remote import desktop_ok

    if desktop_ok(request):
        return
    if not LEASE.active():
        audit("remote.plugin", False, peer=request.client.host if request.client else "",
              path=request.url.path, detail="远程写入租约未开启")
        raise HTTPException(403, "远程写入未开启。请先在电脑上开启 30 分钟临时写入。")
    if remote_confirm.too_many_pending():
        raise HTTPException(429, "待确认的远程动作太多，请先在电脑上处理。")
    peer = request.client.host if request.client else ""
    ok = await remote_confirm.request_action_async(kind, title, detail, peer)
    if ok and not LEASE.active():
        ok = False   # 等待确认的 60 秒里租约可能刚好过期
    audit("remote.plugin", ok, peer=peer, path=request.url.path,
          detail=("电脑已确认：" if ok else "电脑未确认/超时：") + title)
    if not ok:
        raise HTTPException(403, "电脑端没有确认（或 60 秒内未响应），插件操作已取消。")


@router.get("/api/plugins")
def get_plugins():
    """插件清单：有哪些、开没开、能不能用、贡献了什么。

    `limits` 那一项只对 dsh 插件有意义 —— 它列出"这个插件依赖了 dsh 的哪些服务，
    在本程序里没有对应实现"。装之前先看一眼，比装完发现没反应强。
    """
    return {
        "root": str(CONFIG.plugins_root),
        "exists": CONFIG.plugins_root.is_dir(),
        **HOST.status(),
    }


@router.post("/api/plugins/reload")
def reload_plugins():
    """重新扫描并加载（改完插件不用重启程序）。

    为什么要重载而不是热更新：插件是 import 进来的模块，Python 没法可靠地把
    已加载的模块换掉（旧引用还挂在 registry 上）。重载 = 清空注册表 + 重新 import，
    语义简单，不会出现"一半新一半旧"。
    """
    try:
        plugins = HOST.load(CONFIG, force=True)
    except Exception as e:  # noqa: BLE001 —— 加载器本身应该不抛，兜一层给界面看
        raise HTTPException(500, f"重载插件失败：{type(e).__name__}: {e}") from e
    # 工具清单必须跟着重建：插件贡献的工具是在 build_registry 里合并进去的，
    # 只重载 HOST 不重建注册表的话，模型那边仍然拿着**旧工具表** ——
    # 停用的插件还能被调用，新加的插件调不到。
    from .. import state

    state.rebuild_registry()
    return {
        "ok": True,
        "count": len(plugins),
        "available": sum(1 for p in plugins if p.available),
        **HOST.status(),
    }


@router.post("/api/plugins/switch")
def switch_plugin(payload: dict):
    """启用 / 停用一个插件，立即生效。

    停用不是卸载：文件还在、列表里还看得见（灰掉），随时能再开回来。
    真正的删除走 /api/plugins/uninstall。
    """
    pid = str((payload or {}).get("id") or "").strip()
    if not pid:
        raise HTTPException(400, "没说是哪个插件")
    enabled = bool((payload or {}).get("enabled"))

    from ..config import apply_plugin_switch

    try:
        apply_plugin_switch(CONFIG, pid, enabled)
    except OSError as e:
        raise HTTPException(500, f"写配置失败（{CONFIG.env_path}）：{e}") from e

    try:
        plugins = HOST.load(CONFIG, force=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"重新加载插件失败：{type(e).__name__}: {e}") from e

    if not enabled:
        # 停用之后这些模型点进去只会报"插件没运行"，而用户在列表里分不出
        # 它和一条真的坏配置 —— 直接从库里摘掉（重新启用时插件加载会再同步回来）。
        try:
            from ..models import drop_from_plugin

            drop_from_plugin(CONFIG, pid)
        except Exception:  # noqa: BLE001
            pass

    from .. import state

    state.rebuild_registry()      # 见 reload 里那段注释
    target = next((p for p in plugins if p.id == pid), None)
    if target is None:
        # 扫完发现没有这个 id：多半是另一个窗口刚把它卸载了。
        # 不能回 ok=True —— 界面会显示"已启用 xxx"，而列表里根本没这条。
        # .env 里那个孤立的 id 留着不管：下次真装上同名插件时它会自动生效，
        # 那正是用户点这一下想要的。
        raise HTTPException(404, f"没有叫 {pid} 的插件（可能刚被卸载）")
    return {
        "ok": True,
        "id": pid,
        "enabled": bool(target.enabled),
        "available": bool(target.available),
        "reason": target.reason,
        **HOST.status(),
    }


# ── 插件市场（从 dsh 社区目录下载插件）──────────────────────────
@router.get("/api/plugins/market")
def search_market(q: str = "", limit: int = 30, category: str = "", refresh: int = 0):
    """搜 dsh 插件市场。目录是一次拉全量、本地过滤，所以搜索是毫秒级的。

    `refresh=1` 才真的去网上重拉。默认先用手里的目录（内存 → 磁盘），
    这样"打开设置页"不会每次都等十兆下载；而用户点"刷新目录"时，
    他明确知道自己要等一会儿。
    """
    if not CONFIG.plugins_market:
        return {"enabled": False, "items": [], "total": 0,
                "error": "插件市场已关闭（.env 里 PLUGINS_MARKET=0）"}
    try:
        result = market_search(CONFIG, query=q, limit=limit, category=category,
                               refresh=bool(refresh))
    except MarketError as e:
        # 市场不可用不该是一个 500：用户能看懂"连不上"并重试，
        # 而 500 在界面上长得像"程序坏了"。
        raise HTTPException(502, str(e)) from e
    result["enabled"] = True
    return result


@router.get("/api/plugins/updates")
def plugin_updates(refresh: int = 0):
    """检测已装 dsh 插件是否有市场新版本；只读，不自动替换。"""
    if not CONFIG.plugins_market:
        return {"enabled": False, "items": [], "checked": 0}
    try:
        result = market_check_updates(CONFIG, HOST.plugins, refresh=bool(refresh))
    except MarketError as e:
        raise HTTPException(502, str(e)) from e
    result["enabled"] = True
    return result


@router.post("/api/plugins/update")
async def update_plugin(payload: dict, request: Request):
    """One-click update with a backup; stops the old plugin before replacing files."""
    pid = str((payload or {}).get("id") or "").strip()
    version = str((payload or {}).get("version") or "").strip()
    if not pid:
        raise HTTPException(400, "没说是哪个插件")
    target = next((p for p in HOST.plugins if p.id == pid), None)
    if target is None:
        raise HTTPException(404, f"没有叫 {pid} 的插件")
    await _confirm_remote(request, "plugin.update",
                          f"更新插件：{target.name or pid}",
                          f"来源：{getattr(target, 'source', '') or '本地目录'}；版本：{version or '最新'}")
    try:
        out = await run_in_threadpool(
            market_update, CONFIG, target, version=version,
            before_replace=HOST.stop_all)
    except MarketError as e:
        # 失败时把旧插件重新加载回来，别让它一直处于 stop 状态。
        try:
            HOST.load(CONFIG, force=True)
        except Exception:
            pass
        raise HTTPException(400, str(e)) from e
    from .. import state
    await run_in_threadpool(state.rebuild_registry)
    return out


@router.post("/api/plugins/install")
async def install_plugin(payload: dict, request: Request):
    """装一个插件。body：`{name}`（目录里的条目名）或 `{spec}`（包名/仓库地址）。

    这个接口是**同步**的：下载 + 解包 + 写清单 + 重载插件，一般 3～20 秒。
    做成后台任务就要多一套"任务进度"的接口和界面，而用户此刻就盯着这一个按钮。
    """
    if not CONFIG.plugins_market:
        raise HTTPException(400, "插件市场已关闭（.env 里 PLUGINS_MARKET=0）")
    body = payload or {}
    name = str(body.get("name") or "").strip()
    spec = str(body.get("spec") or "").strip()
    version = str(body.get("version") or "").strip()
    if not name and not spec:
        raise HTTPException(400, "没说是哪个插件")
    await _confirm_remote(request, "plugin.install",
                          f"安装插件：{name or spec}",
                          f"来源：{spec or name}；版本：{version or '最新'}")
    try:
        out = await run_in_threadpool(
            market_install, CONFIG, spec=spec, name=name, version=version)
    except MarketError as e:
        raise HTTPException(400, str(e)) from e
    # 装完必须重建工具注册表。插件是"刚刚才接上"的，不重建的话它的工具
    # 在模型眼里根本不存在，界面上却写着「已接管 工具」—— 用户会以为模型不肯用。
    # 2026-11-02 实测：装完 billion-context，/api/status 只有 28 个工具；
    # 手动点一次「重载」才变成 34 个。
    from .. import state

    await run_in_threadpool(state.rebuild_registry)
    return out


@router.post("/api/plugins/kernel")
def set_kernel_mode(payload: dict):
    """切换 dsh 插件的宿主：`auto` / `on`（必须真内核）/ `off`（只用兼容层）。

    立即生效 —— 重载插件就是重起那些 Node 桥，几秒钟。
    返回值里带 `host_mode`（最后用了什么）和 `host_mode_requested`（你要什么）：
    选 on 但本机没 dsh 时，这两个会不一样，界面据此说清楚。
    """
    mode = str((payload or {}).get("mode") or "").strip().lower()
    if mode not in ("auto", "on", "off"):
        raise HTTPException(400, "mode 只能是 auto / on / off")

    from ..config import apply_kernel_mode

    try:
        apply_kernel_mode(CONFIG, mode)
    except (OSError, ValueError) as e:
        raise HTTPException(400, f"改不了宿主模式：{e}") from e

    try:
        HOST.load(CONFIG, force=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"重新加载插件失败：{type(e).__name__}: {e}") from e

    from .. import state

    state.rebuild_registry()
    return {"ok": True, "mode": mode, **HOST.status()}


@router.post("/api/plugins/repair")
def repair_plugin(payload: dict):
    """给已经装好的插件**补装依赖**。

    为什么需要这个入口：依赖是"装的那一刻"装的，但这几种情况会缺：
    早期版本根本不装第三方依赖（那时候装进来的插件都缺）、
    装的时候 npm 抽风、或者用户从别处手工拷了个目录进来。
    让用户"删了重装"太粗暴 —— 他可能已经配过它、插件也可能已经从市场下架了。

    失败不抛 500：装依赖失败本身就是"结果"，界面要据此说"还是不可用，原因是…"。
    """
    pid = str((payload or {}).get("id") or "").strip()
    if not pid or "/" in pid or "\\" in pid or ".." in pid:
        raise HTTPException(400, "插件 id 不合法")
    dest = CONFIG.plugins_root / pid
    if not (dest / "plugin.json").is_file():
        raise HTTPException(404, f"没有叫 {pid} 的插件")

    from ..market import MarketError, _read_package_json, _write_stubs, install_deps

    try:
        pkg = _read_package_json(dest)
    except MarketError as e:
        raise HTTPException(400, str(e)) from e

    result = install_deps(dest, CONFIG, pkg)
    # 桩也重扫一遍：老插件的桩是按旧规则生成的（那时候 `import i from"x"`
    # 这种无空格写法扫不到、`as` 后面取成了别名）。重扫一次就等于用新规则重修。
    stubs = _write_stubs(dest)
    plugins = HOST.load(CONFIG, force=True)
    from .. import state

    state.rebuild_registry()
    target = next((p for p in plugins if p.id == pid), None)
    return {
        "ok": bool(result.get("ok")),
        "deps": result,
        "stubs": stubs,
        "available": bool(target and target.available),
        "error": (target.error if target else "插件不在了"),
        **HOST.status(),
    }


def _api_console(pid: str, bridge) -> str:
    """插件接口的简易控制台：列出它注册的路由，能直接发请求看返回。

    为什么不做成"直接转发根路径"：插件普遍只对具体子路径应答，根路径 404。
    用户点「接口」是想看看这个插件能提供什么，那正好把清单摊开。
    """
    import html as _html
    import json as _json

    routes = [r for r in bridge.routes if not r["path"].startswith("/__laser")]
    routes_json = _json.dumps([r["path"] for r in routes], ensure_ascii=False)
    chips = "".join(
        f'<button class="chip" type="button" data-path="{_html.escape(r["path"])}">'
        f'{_html.escape(r["path"])}</button>'
        for r in routes) or '<span class="muted">这个插件没有注册 HTTP 路由</span>'

    title = _html.escape(pid)
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>{title} · 插件接口</title>
<style>
  :root{{color-scheme:light dark;--bg:#fff;--fg:#1b1b1f;--dim:#6b6b76;--line:#e6e6ea;
        --soft:#f7f7f9;--brand:#e8792b}}
  @media (prefers-color-scheme:dark){{:root{{--bg:#16161a;--fg:#ececf1;--dim:#9a9aa5;
        --line:#2a2a31;--soft:#1d1d22}}}}
  body{{margin:0;padding:22px 24px;background:var(--bg);color:var(--fg);
       font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
  h1{{font-size:15px;margin:0 0 4px;font-weight:600}}
  p.sub{{margin:0 0 14px;color:var(--dim);font-size:12.5px}}
  .chips{{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}}
  .chip{{font:inherit;font-size:12px;padding:3px 10px;border-radius:999px;cursor:pointer;
        border:1px solid var(--line);background:var(--soft);color:var(--fg)}}
  .chip:hover{{border-color:var(--brand);color:var(--brand)}}
  .row{{display:flex;gap:8px;margin-bottom:12px}}
  input{{flex:1;font:inherit;padding:7px 10px;border-radius:8px;
        border:1px solid var(--line);background:var(--bg);color:var(--fg)}}
  button.go{{font:inherit;padding:7px 16px;border-radius:8px;cursor:pointer;
            border:1px solid var(--brand);background:var(--brand);color:#fff}}
  pre{{margin:0;padding:12px 14px;border-radius:10px;background:var(--soft);
      border:1px solid var(--line);overflow:auto;max-height:60vh;font-size:12.5px}}
  .muted{{color:var(--dim);font-size:12.5px}}
</style></head><body>
<h1>{title}</h1>
<p class="sub">下面是这个插件自己注册的接口。点一下填进输入框，回车发请求，返回原样显示。</p>
<div class="chips">{chips}</div>
<div class="row">
  <input id="p" placeholder="输入子路径，例如 /api/our-free-model/summary" autocomplete="off">
  <button class="go" type="button" id="go">请求</button>
</div>
<pre id="out">（还没发请求）</pre>
<script>
const ROUTES = {routes_json};
const base = location.pathname.endsWith("/") ? location.pathname.slice(0, -1) : location.pathname;
const input = document.getElementById("p"), out = document.getElementById("out");
function fill(p){{ input.value = p; input.focus(); }}
document.querySelectorAll(".chip").forEach(b => b.onclick = () => fill(b.dataset.path));
input.addEventListener("keydown", e => {{ if(e.key === "Enter") go(); }});
document.getElementById("go").onclick = go;
async function go(){{
  const sub = input.value.trim();
  if(!sub){{ out.textContent = "先填一个子路径"; return; }}
  const url = base + (sub.startsWith("/") ? sub : "/" + sub);
  out.textContent = "请求中…";
  try {{
    const r = await fetch(url, {{ headers: {{ accept: "application/json,*/*" }} }});
    const text = await r.text();
    let body = text;
    try {{ body = JSON.stringify(JSON.parse(text), null, 2); }} catch {{}}
    out.textContent = "HTTP " + r.status + "\n\n" + body.slice(0, 200000);
  }} catch(e) {{ out.textContent = "请求失败：" + e.message; }}
}}
// 只有一个前缀路由时，直接把前缀填进去省一次输入
if(ROUTES.length === 1) fill(ROUTES[0]);
</script></body></html>"""


@router.api_route("/plugin-api/{pid}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def plugin_api(pid: str, path: str, request: Request):
    """把请求转给插件自己开的 HTTP 接口。

    插件在 dsh 里是靠 `ctx.webServer.register(...)` 提供设置页、看板和 SSE 的。
    这些接口跑在插件自己的小 HTTP 服务上（内核模式下就是真的 dsh webServer）。
    本程序按 `/plugin-api/<插件id>/<原路径>` 转发，前端就能真的把它用起来 ——
    只显示一个"已启用"却看不到它做了什么，等于没装。

    **为什么是真转发而不是在 Python 里调一下 handler**：插件的 handler 拿的是
    原生 node `req`/`res`，它要写状态码、要 `writeHead`、要挂 SSE ——
    在 Python 里伪造这两个对象只能做到"看起来像"，做不了流式。
    """
    from ..dsh_host import BridgeError

    bridge = HOST.bridge(pid)
    if bridge is None:
        raise HTTPException(404, f"插件 {pid} 没在运行（可能被停用或没加载成功）")
    if bridge.mode != "kernel" or not bridge.port:
        raise HTTPException(
            400, f"插件 {pid} 没有自己的 HTTP 服务（兼容模式只接工具和命令，不接界面）")

    # 根路径不给转发，给一页**接口控制台**：插件自己通常不对 `/` 应答
    # （实测 dsh-our-free-model 的 `/` 是 404），直接转发过去浏览器只会看到
    # 一行 `{"error":"not found"}`，用户以为"按钮坏了"。
    if not path:
        return HTMLResponse(_api_console(pid, bridge))

    target = "/" + path
    if request.url.query:
        target += "?" + request.url.query

    # 插件 API 是转发到第三方进程的入口：先按 Content-Length 挡大包，
    # 没有长度（chunked）也拒绝，避免无上限读进内存。
    cl = (request.headers.get("content-length") or "").strip()
    if request.method not in ("GET", "HEAD", "OPTIONS") and not cl.isdigit():
        raise HTTPException(411, "缺少 Content-Length，无法限制插件请求体大小")
    if cl.isdigit() and int(cl) > 32 * 1024 * 1024:
        raise HTTPException(413, "插件请求体太大（最多 32MB）")
    if request.headers.get("transfer-encoding"):
        # 分块上传无法在读取前知道大小；这里不是文件上传口，直接拒绝。
        raise HTTPException(411, "插件接口不接受分块请求体")
    body = await request.body()
    # 插件是第三方进程：不能把 LAser 的桌面/会话 Cookie、Authorization
    # 或代理头转给它，否则插件页面/日志就能拿到整台电脑的钥匙。
    drop = {"cookie", "authorization", "proxy-authorization",
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
            "x-real-ip", "forwarded"}
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in drop}
    if "accept" not in {k.lower() for k in headers}:
        headers["accept"] = "*/*"

    try:
        # 必须丢进线程池：`bridge.proxy` 是同步 urllib，最长等 60 秒。
        # 直接在事件循环里调，一个慢插件接口就会把 SSE 心跳和所有请求一起卡死。
        status, payload, ctype = await run_in_threadpool(
            bridge.proxy, target, request.method, body, headers)
    except BridgeError as e:
        raise HTTPException(502, str(e)) from e

    # 只透传正文和类型：插件的 `content-length` 是它自己那份响应的，
    # 照抄会把本程序的响应头带歪；Cookie/Set-Cookie 也不转（两边不同源）。
    return Response(content=payload, status_code=status, media_type=ctype)


@router.post("/api/plugins/dsh-ui")
def open_dsh_ui():
    """拉起 dsh 自己的浏览器界面（插件 UI 只有在它自己的壳里才画得出来）。

    见 app/dsh_web.py 开头的注释：dsh 插件的界面是一段 `window.__ModuleLoader__`
    模块，要有 React 和 slots 服务才能跑，而那套壳只存在于 dsh 的前端包里。
    """
    from ..dsh_host import find_dsh_packages
    from ..dsh_web import launch

    result = launch(find_dsh_packages(), list(HOST.plugins))
    if not result.get("ok"):
        raise HTTPException(502, result.get("error") or "dsh 界面没起来")
    return result


@router.get("/api/plugins/dsh-ui")
def dsh_ui_status():
    from ..dsh_web import status

    return status()


@router.post("/api/plugins/uninstall")
async def uninstall_plugin(payload: dict, request: Request):
    """卸一个插件：目录挪进 `plugins/.trash/`，不是真删。"""
    pid = str((payload or {}).get("id") or "").strip()
    if not pid:
        raise HTTPException(400, "没给插件 id")
    await _confirm_remote(request, "plugin.uninstall",
                          f"卸载插件：{pid}",
                          "插件目录会移到 plugins/.trash/，模型与工具会从注册表撤掉。")
    try:
        out = await run_in_threadpool(market_uninstall, CONFIG, pid)
    except MarketError as e:
        raise HTTPException(400, str(e)) from e
    # 卸掉的插件不会再加载，它注册的模型留在库里就是几条点了必报错的僵尸条目
    try:
        from ..models import drop_from_plugin

        drop_from_plugin(CONFIG, pid)
    except Exception:  # noqa: BLE001
        pass
    # 工具/命令也要从注册表里撤掉：不重建的话模型还看得见它们，
    # 一调就是"插件没运行"（和停用那条路要的效果一样）
    from .. import state

    await run_in_threadpool(state.rebuild_registry)
    return out
