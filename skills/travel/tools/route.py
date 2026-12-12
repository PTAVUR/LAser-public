"""铁路 / 空铁联程规划工具：把「路线程序」当成本地库调用。

和 `web.py` 那种"直接发 HTTP"的工具不同，这里接的是一整个现成程序，所以有三条
必须守住的约定（改代码时别放宽）：

1. **不改原程序**。路线程序原样放在 `ext/route/`，这里按文件路径 import 它的
   `planner.py`，调 `search_routes()` / `check_route()` 拿结构化数据 ——
   不去解析它的 stdout。文本解析在换行、编码、进度行上一碰就碎。
2. **代码可以随 exe 释放，但数据/缓存必须落在可写目录**。planner 会把 cache/ 和
   data/ 写在**自己所在目录**；`app/skills.py` 首次启动会把 exe 内的 ext/route 代码
   释放到 exe 旁边，再让 planner 在这里生成数据。直接让 planner 在 PyInstaller
   临时解压目录里跑，退出就白干。路径可由 `.env` 的 `ROUTE_HOME` 改。
3. **它要联网**。查询会访问 12306 与火车票网，所以 `network=True`，走执行器的授权门；
   工具内部不再自作主张放行。

## 外部来源与许可

- 「路线程序」（`ext/route/`）是**本项目自己的另一份实现**（Python + C++ 双版本，
  同作者），不是第三方开源项目，也没有套用开源模板；它内部的算法与数据源清单
  详见 `ext/route/planner.py` 文件头的「外部来源与许可」。
- 本文件只做「按路径加载 + 缓存 + 结果整形」，没有引入任何第三方路线规划库。
- 对外分发时请注意 `ext/route/planner.py` 里列的第 4/5/6 项（火车票网 / 12306 /
  飞常准）都是非授权页面数据，仅限个人研究，不可再分发抓取结果。
"""
from __future__ import annotations

import importlib.util
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.registry import Tool, ToolContext
from app.schemas import ToolResult
from app.tools.chart import _esc

_MOD: Any = None
# 同一条 OD 的查询结果缓存。用户"改成 5 天""换个日期看看"时，从/到站点没变，
# 路线枚举却要重新跑一遍（冷查 90 秒起）—— 这是最影响"反复调方案"体验的地方。
# 只缓存成功结果；查询本身与日期无关（时刻表按日相同，日期只影响余票）。
_ROUTE_CACHE: dict[tuple, tuple[float, list]] = {}
_ROUTE_CACHE_TTL = 600.0        # 10 分钟，够一轮反复调整用
_ROUTE_CACHE_MAX = 24
_CACHE_LOCK = threading.Lock()
_MOD_HOME: Path | None = None
_MOD_LOCK = threading.Lock()

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def cached_search(planner, frm: str, to: str, min_x: int, max_x: int, *,
                  budget: int, deadline_s: int, on_fetch=None) -> tuple[list, float]:
    """查路线，短时间内同一对 OD 直接复用上次结果。

    返回 `(routes, age)`：`age` 是这份结果已经放了多久（0 表示这次真的查了）。
    调用方要把 age 告诉用户 —— 复用的结果可能已经过了几分钟，
    假装是刚查的就不诚实了。
    """
    # budget/deadline 决定结果是否完整：低预算截断的缓存不能喂给高预算查询。
    key = (str(frm).strip(), str(to).strip(), int(min_x), int(max_x),
           int(budget), int(deadline_s))
    now = time.time()
    with _CACHE_LOCK:
        hit = _ROUTE_CACHE.get(key)
    if hit and now - hit[0] <= _ROUTE_CACHE_TTL:
        return hit[1], now - hit[0]

    routes = planner.search_routes(frm, to, min_x, max_x,
                                   budget=budget, on_fetch=on_fetch,
                                   deadline_s=deadline_s)
    if routes:
        with _CACHE_LOCK:
            _ROUTE_CACHE[key] = (time.time(), routes)
            if len(_ROUTE_CACHE) > _ROUTE_CACHE_MAX:
                old = sorted(_ROUTE_CACHE, key=lambda k: _ROUTE_CACHE[k][0])
                for k in old[: len(old) // 2]:
                    _ROUTE_CACHE.pop(k, None)
    return routes, 0.0


def clear_cache() -> None:
    with _CACHE_LOCK:
        _ROUTE_CACHE.clear()


def planner_module(cfg) -> Any:
    """加载路线程序的 planner 模块（进程内只加载一次）。

    用 importlib 按路径加载而不是 `sys.path` + `import planner`：agent 自己也叫
    planner.py，同名模块会直接串味，调试起来非常难看。
    """
    global _MOD, _MOD_HOME
    home = Path(getattr(cfg, "route_home", None) or Path("ext") / "route").expanduser()
    entry = home / "planner.py"
    if not entry.is_file():
        raise FileNotFoundError(
            f"没找到路线程序：{entry}。"
            "把「路线程序」整个文件夹放到程序目录的 ext/route 下，"
            "或在 .env 里用 ROUTE_HOME 指向它。"
        )
    with _MOD_LOCK:
        if _MOD is not None and _MOD_HOME == home:
            return _MOD
        spec = importlib.util.spec_from_file_location("laser_route_planner", entry)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载路线程序模块：{entry}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["laser_route_planner"] = mod
        # 坑：planner.py 用 `sys.executable` 的父目录当数据根目录（`getattr(sys,"frozen")`
        # 为真时）。被打进 LAser.exe 之后 sys.frozen 也是真，于是它会去 exe 根目录找
        # cache/data —— 那里没有，只能重抓一遍。加载期间临时摘掉 frozen 标记，
        # 让它老老实实按 `__file__`（也就是 ext/route）定位。
        frozen = getattr(sys, "frozen", None)
        if frozen is not None:
            del sys.frozen
        try:
            spec.loader.exec_module(mod)
        finally:
            if frozen is not None:
                sys.frozen = frozen
        _MOD, _MOD_HOME = mod, home
        return mod


# ---------- 展示层的小工具：把分钟数变成人话 ----------
def _hhmm(minute: int) -> str:
    m = int(minute) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _dur_text(minutes: int) -> str:
    d, rest = divmod(int(minutes), 1440)
    h, m = divmod(rest, 60)
    return (f"{d}天" if d else "") + f"{h}小时{m:02d}分"


def _legs(route: list[dict]) -> list[dict]:
    out: list[dict] = []
    for k, leg in enumerate(route):
        air = leg.get("mode") == "air"
        # 航班腿的 dep 是"当天最早可乘"的时刻，不是真的班次 —— 印成 02:00 会让人
        # 以为有一班凌晨两点的飞机。写成"当日多班"更接近它在程序里的真实含义。
        item = {
            "seq": k + 1,
            "mode": "air" if air else "rail",
            "train": "✈ 航班" if air else str(leg.get("train", "")),
            "from": leg.get("frm", ""),
            "to": leg.get("to", ""),
            "depart": "当日多班" if air else _hhmm(leg["dep"]),
            "arrive": "" if air else _hhmm(leg["arr"]),
            "duration": _dur_text(leg.get("dur", 0)),
        }
        if k:  # 换乘等待：衔接得紧不紧，比总时长更能说明这条方案靠不靠谱
            item["wait"] = _dur_text(leg["dep"] - route[k - 1]["arr"])
        else:
            item["wait"] = "—"
        out.append(item)
    return out


def _is_air(route: list[dict]) -> bool:
    return any(leg.get("mode") == "air" for leg in route)


def _rows(planner, routes: list[list[dict]], top: int) -> list[dict]:
    rows = []
    for i, route in enumerate(routes[:top], 1):
        total = route[-1]["arr"] - route[0]["dep"]
        # 航班腿只有"当天最早可乘"，写成 02:00 会被当成真有这班飞机
        first_air = route[0].get("mode") == "air"
        last_air = route[-1].get("mode") == "air"
        rows.append(
            {
                "no": i,
                "transfers": len(route) - 1,
                "depart": "当日多班" if first_air else _hhmm(route[0]["dep"]),
                "arrive": "当日多班" if last_air else _hhmm(route[-1]["arr"]),
                "total": _dur_text(total),
                "overnight": route[-1]["arr"] >= 1440 and not last_air,
                "price": planner.fmt_price(route),
                "mode": "air" if _is_air(route) and all(
                    leg.get("mode") == "air" for leg in route) else (
                    "mixed" if _is_air(route) else "rail"),
                "legs": _legs(route),
            }
        )
    return rows


def _ticket_rows(result: dict) -> list[dict]:
    rows = []
    for k, info in enumerate(result.get("legs", []), 1):
        leg = info.get("leg", {})
        seats = info.get("seats") or {}
        rows.append(
            {
                "seq": k,
                "train": str(leg.get("train", "")),
                "from": leg.get("frm", ""),
                "to": leg.get("to", ""),
                "ok": bool(info.get("ok")),
                "buy": info.get("buy", ""),
                "note": info.get("note", ""),
                "seats": "、".join(f"{s} {v}" for s, v in list(seats.items())[:6]),
            }
        )
    return rows


_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>
  body{{margin:0;background:#fff;color:#1F2328;font-family:"Microsoft YaHei","PingFang SC",sans-serif;
    font-size:14px;line-height:1.7;padding:28px 32px}}
  h1{{font-size:19px;font-weight:600;margin:0 0 6px}}
  .meta{{color:#8A8A85;font-size:12.5px;margin-bottom:22px}}
  .r{{border:1px solid #E8E8E4;border-radius:10px;padding:14px 18px;margin:0 0 14px}}
  .r h2{{font-size:14.5px;margin:0 0 8px;font-weight:600}}
  .tag{{display:inline-block;background:#EEF4FB;color:#185FA5;border-radius:5px;
    padding:1px 7px;font-size:12px;margin-right:6px}}
  table{{border-collapse:collapse;width:100%;font-size:13px;margin-top:6px}}
  th,td{{text-align:left;padding:5px 8px;border-bottom:1px solid #F0F0EC}}
  th{{color:#8A8A85;font-weight:400;font-size:12.5px}}
  .dim{{color:#8A8A85}}
</style></head><body>
<h1>{title}</h1>
<div class="meta">{meta}</div>
{body}
</body></html>"""


def _render_html(title: str, meta: str, rows: list[dict]) -> str:
    blocks = []
    for r in rows:
        segs = "".join(
            f"<tr><td>{_esc(l['train'])}</td><td>{_esc(l['from'])} → {_esc(l['to'])}</td>"
            f"<td>{(l['depart'] if l['mode'] == 'air' else l['depart'] + ' – ' + l['arrive'])}</td>"
            f"<td class='dim'>{l['duration']}</td>"
            f"<td class='dim'>{_esc(l.get('wait', ''))}</td></tr>"
            for l in r["legs"]
        )
        blocks.append(
            f"<div class='r'><h2>方案 {r['no']}　{_esc(r['depart'])} → {_esc(r['arrive'])}"
            f"{'（次日）' if r['overnight'] else ''}</h2>"
            f"<span class='tag'>{r['transfers']} 次换乘</span>"
            f"<span class='tag'>全程 {r['total']}</span>"
            f"<span class='tag'>{_esc(r['price'])}</span>"
            "<table><tr><th>车次</th><th>区间</th><th>时刻</th><th>历时</th><th>换乘等待</th></tr>"
            f"{segs}</table></div>"
        )
    return _HTML.format(title=_esc(title), meta=_esc(meta), body="".join(blocks))


# ---------- 工具本体 ----------
class RoutePlanArgs(BaseModel):
    from_station: str = Field(
        min_length=1,
        description="出发车站或城市，如 北京南 / 上海。城市名先用 web_search 确认有无火车站；没有就换附近站",
    )
    to_station: str = Field(
        min_length=1,
        description="到达车站或城市，如 上海虹桥 / 杭州。城市名先用 web_search 确认有无火车站；没有就换附近站",
    )
    min_transfers: int = Field(default=0, ge=0, le=4, description="最少换乘次数，默认 0")
    max_transfers: int = Field(default=2, ge=0, le=4, description="最多换乘次数，默认 2；只要直达就填 0")
    top: int = Field(default=5, ge=1, le=15, description="返回几条方案，默认 5")
    include_flights: bool = Field(
        default=True,
        description="是否把空铁联程/直飞方案也算进来；用户明确说'坐高铁'时设 false",
    )
    check_tickets: bool = Field(
        default=False, description="是否再查一次余票（会明显变慢，问到'有没有票'时才开）"
    )
    date: str = Field(default="", description="查余票的乘车日期 YYYY-MM-DD，留空按明天")
    report: bool = Field(default=False, description="是否额外生成一份可下载的 HTML")
    timeout_s: int = Field(default=90, ge=20, le=240, description="查询最长耗时（秒）")


def _route_plan(
    ctx: ToolContext,
    from_station: str,
    to_station: str,
    min_transfers: int = 0,
    max_transfers: int = 2,
    top: int = 5,
    include_flights: bool = True,
    check_tickets: bool = False,
    date: str = "",
    report: bool = False,
    timeout_s: int = 90,
) -> ToolResult:
    frm = from_station.strip()
    to = to_station.strip()
    if not frm or not to:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="出发地和目的地都不能为空")
    if frm == to:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="出发地和目的地是同一个地方")
    if min_transfers > max_transfers:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error=f"换乘次数区间不合法：最少 {min_transfers} 次 > 最多 {max_transfers} 次",
        )
    if date and not _DATE_RE.match(date):
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"日期格式应为 YYYY-MM-DD，收到 {date!r}")

    try:
        planner = planner_module(ctx.cfg)
    except (FileNotFoundError, ImportError) as e:
        return ToolResult(ok=False, error_code="ROUTE_MISSING", error=str(e))

    # 站/城市预检：没有火车站的城市直接交给 planner，会只得到一条“没路线”，
    # 模型很容易把同一句再问一遍。这里先明确告诉它：换附近站，别再原样重试。
    def _resolved_stations(name: str):
        try:
            return planner.resolve(name)[0]
        except Exception:  # noqa: BLE001 —— 站名库暂时不可用时不拦路，继续走原查询
            return None

    for side, label, name in (("from", "出发地", frm), ("to", "目的地", to)):
        stations = _resolved_stations(name)
        if stations is not None and not stations:
            return ToolResult(
                ok=False,
                error_code="NO_STATION",
                error=(
                    f"{label}「{name}」没有查到火车站。请先用 web_search 搜索"
                    f"「{name} 附近 火车站」或「{name} 附近 高铁站」，把最近的站名"
                    f"传给 route_plan，并在回答中说明「{name} 没有火车站，我用了附近的站」；"
                    "如果搜不到，直接问用户最近的火车站，不要用同一个城市名反复调用。"
                ),
                data={"side": side, "city": name},
            )

    # 本地站名预检之后才要求联网；没有网络时也能明确告诉用户“没有火车站”。
    if not ctx.network_allowed:
        return ToolResult(
            ok=False, error_code="NET_DENIED",
            error="路线规划要连 12306，需要先允许联网",
        )

    # 进度回调：planner 每抓一次数据就回一句，这里按 1.5 秒节流再往界面上推，
    # 否则一次查询能刷出上百条 notice，把步骤区顶没。
    last = [0.0]

    def on_fetch(n: int, msg: str) -> None:
        now = time.time()
        if now - last[0] >= 1.5:
            last[0] = now
            try:
                ctx.emit({"type": "notice", "level": "info",
                          "message": f"路线查询中（{n}）：{str(msg)[:80]}"})
            except Exception:  # noqa: BLE001
                pass

    # 取消看门狗：planner 是**协作式**取消（置标志 + 各循环里 _ck() 抛异常），
    # 所以要把 session 的取消状态桥过去，点停止才会在 0.5 秒内真正中断。
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.5):
            try:
                if ctx.cancelled():
                    planner.set_cancel(True)
                    return
            except Exception:  # noqa: BLE001
                return

    planner.set_cancel(False)
    watcher = threading.Thread(target=watch, daemon=True, name="route-cancel")
    watcher.start()
    t0 = time.time()
    try:
        routes, age = cached_search(
            planner, frm, to, min_transfers, max_transfers,
            budget=100, on_fetch=on_fetch, deadline_s=max(20, min(int(timeout_s), 240)),
        )
    except planner.Cancelled:
        return ToolResult(ok=False, error_code="USER_CANCELLED",
                          error="你点了停止，路线查询已中断")
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="ROUTE_ERROR",
                          error=f"路线程序查询失败：{type(e).__name__}: {e}")
    finally:
        stop.set()
        planner.set_cancel(False)

    cost = int((time.time() - t0) * 1000)
    if not routes:
        return ToolResult(
            ok=False, error_code="NO_ROUTE",
            error=f"没有查到 {frm} → {to} 的路线（用时 {cost}ms）。"
                  "常见原因：站名/城市名写错（可先用城市名，如「北京」而不是「北京南站」）、"
                  "该方向超出预售期或数据未缓存、换乘次数上限设得太小。",
        )

    # 路线程序把"直飞"排在前面（1 段、总时长最短），但用户说"怎么走"时通常先想看铁路。
    # 所以展示顺序改成：纯铁路 → 空铁/直飞；"最优"也只在铁路里挑，航班单独说明。
    rail = [r for r in routes if not _is_air(r)]
    air = [r for r in routes if _is_air(r)]
    ordered = rail + (air if include_flights else [])
    if not ordered:
        return ToolResult(
            ok=False, error_code="NO_ROUTE",
            error=f"{frm} → {to} 只查到直飞/空铁方案，没有纯铁路方案（共 {len(air)} 条）。"
                  "如果接受联程，把 include_flights 打开再试。",
        )

    rows = _rows(planner, ordered, top)
    best = rows[0]

    warnings: list[str] = []
    notes: list[str] = []          # 只给人看的信息，不触发重规划
    try:
        state = planner.api_state()
        if state.get("degraded"):
            warnings.append("12306 接口不稳定，本次结果只覆盖了可用缓存，路线可能不全")
    except Exception:  # noqa: BLE001
        pass

    tickets = None
    if check_tickets:
        day = date or planner.tomorrow()
        try:
            planner.api_begin_query()
            res = planner.check_route(ordered[0], day)
            tickets = {"date": day, "ok": bool(res.get("ok")),
                       "fail_leg": res.get("fail"), "legs": _ticket_rows(res)}
            if not tickets["ok"]:
                warnings.append(
                    f"{day} 的余票：第 {(tickets['fail_leg'] or 0) + 1} 段无票，"
                    "首条方案不可直接购买，可以换一个方案或改日期"
                )
        except planner.Cancelled:
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="你点了停止，余票查询已中断")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"余票查询没成功（{type(e).__name__}），先按时刻给结论")

    if age and age > 5:
        # 用 notes 而不是 warnings：这是"结果是几分钟前的缓存"，不是"结果不可信"。
        # 写进 warnings 会让执行器判定"需要重规划"，于是每查一条线都白跑一次
        # 20~40 秒的模型调用，而重查还是命中同一份缓存 —— 纯浪费（2026-10-31 实测）。
        notes.append(f"路线复用了 {int(age // 60) or 1} 分钟前的一次查询结果（同一条线，"
                     "票价时刻不会变），需要最新余票请把 check_tickets 打开")
    summary = (
        f"{frm} → {to}：找到 {len(ordered)} 条可达方案"
        f"（换乘 {min_transfers}~{max_transfers} 次）。"
        f"按总用时最快的：{best['transfers']} 次换乘 {best['legs'][0]['train'].strip()} "
        f"{best['depart']}→{best['arrive']}，全程 {best['total']}，{best['price']}"
    )
    if air and include_flights and rail:
        summary += f"；另有 {len(air)} 条空铁/直飞方案（未计入最快）"
    if tickets:
        summary += f"；{tickets['date']} 余票：{'全程有票' if tickets['ok'] else '部分区段无票'}"

    artifacts: list[str] = []
    if report:
        name = f"route_{time.strftime('%H%M%S')}.html"
        target = ctx.artifacts_dir / name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                _render_html(
                    f"{frm} → {to} 路线方案",
                    f"{len(ordered)} 条可达方案 · 换乘 {min_transfers}~{max_transfers} 次 · "
                    f"数据源 12306 / 火车票网 · 生成于 {time.strftime('%Y-%m-%d %H:%M')}",
                    rows,
                ),
                encoding="utf-8",
            )
            artifacts.append(f"output/{ctx.run_id}/{name}")
        except OSError as e:
            warnings.append(f"报告没写成（{e}），结果仍在下面的数据里")

    return ToolResult(
        ok=True,
        data={
            "from": frm,
            "to": to,
            "count": len(ordered),
            "elapsed_ms": cost,
            "routes": rows,
            "tickets": tickets,
        },
        summary=summary,
        warnings=warnings,
        notes=notes,
        artifacts=artifacts,
    )


TOOLS = [
    Tool(
        name="route_plan",
        description=(
            "铁路 / 空铁联程路线规划：给出发地、目的地（车站名或城市名）和换乘次数范围，"
            "返回若干可行方案（车次、时刻、换乘等待、票价估算），可顺带查指定日期余票。"
            "城市名先用 web_search 确认有无火车站；没有就换最近站，并在回答里说明"
        ),
        category="net",
        args_model=RoutePlanArgs,
        fn=_route_plan,
        network=True,        # 会访问 12306 / 火车票网，必须先经用户授权
        write=True,          # 会落一份路线对比的 HTML 产物
    ),
]
