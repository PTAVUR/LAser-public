"""旅行计划（skill）：一次调用把「怎么去 + 到了玩什么 + 要带什么」一起给出来。

为什么不交给模型自己拼步骤（route_plan + web_search）：
执行器是**串行**的，而路线程序冷启动要 30~60 秒 —— 串行等于让"搜景点"干等一分钟。
这里用线程池让两条线同时跑：

    T1  路线程序 search_routes（可取消，带超时）
    T2  景点推荐   T3 美食   T4 天气穿衣   T5 注意事项

都回来之后做**一次** LLM 调用，把检索片段整理成结构化建议（没有 Key 时退回原文要点，
不编造）。最后落一份可预览的 HTML 行程单。

「出发地必须由用户说」这条规则主要靠提示词守；工具这层再兜一道：
from_city 为空直接返回 NEED_DEPARTURE，让执行器回去问一句，绝不自己猜一个默认值 ——
猜错等于整份计划作废。

## 外部来源与许可

- **无第三方库**：并发、HTML 排版、字符串处理都是标准库 + 自写模板；
  行程单的 `PAGE` 模板是本项目原创，没有套用任何 HTML 报告/邮件模板。
- **数据来源**：景点与美食片段来自 `web_search`（Bing 网页结果或 Tavily / 博查 API），
  路线来自本项目自己的 `ext/route`。生成物里会带 `参考来源` 区块列出原始链接，
  引用内容的版权归原站点 —— 这一点是刻意保留的，别去掉。
- 总结用的 LLM 走 `.env` 里配置的服务（默认 DeepSeek），由用户自备 Key。
"""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel, Field

from app.llm import LLM
from app.registry import Tool, ToolContext
from app.schemas import ToolResult
from app.tools.chart import _esc
from app.tools.web import _check_public_url, _http_get, html_to_text, search_web


def _route():
    """取同一技能里的路线模块（`tools/route.py`）。

    两个模块同属"路线规划 / 旅行计划"这一个技能：`route.py` 负责把路线程序桥进来
    并格式化车次，`travel.py` 在它的基础上排整趟行程。

    不在文件顶部 import —— 那样模块顺序一变或 `route.py` 被删，整个技能都加载不了；
    现在只有真的调 travel_plan 时才报一句明确的错。
    """
    from app.skills import tool_module

    mod = tool_module("travel", "route")
    if mod is None:
        raise RuntimeError("路线模块（tools/route.py）没加载成功，旅行计划用不了")
    return mod

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SYNTH_SYSTEM = """你是旅行计划助手。下面给你目的地、用户偏好、可达的交通方案，以及刚检索到的网页片段。

请整理成 JSON（不要 markdown 代码块、不要解释）：
{
 "itinerary": [{"day": 1, "title": "这一天的主题，8 字内", "items": ["上午做什么", "下午做什么", "晚上吃什么"]}],
 "highlights": [{"name": "景点/片区名", "why": "一句话说明为什么值得去，40 字内"}],
 "food":      [{"name": "菜名或店/街区", "why": "一句话，40 字内"}],
 "clothing":  ["按当地天气该带什么，一条一句"],
 "tips":      ["实用提醒，一条一句"],
 "cautions":  ["需要注意/避坑的事，一条一句"]
}

硬性规则：
0. 景点/美食的**名字**可以来自你自己的常识（资料常常只给一堆泛泛的介绍）；
   但票价、开放时间、是否要预约、航班车次这类**会变的事实**只能来自资料，
   资料没有就别写。资料与常识冲突时以资料为准。
1. 资料之外的细节不要编；但如果资料里没有天气（很常见），clothing 要按**该地该月份的
   一般气候**给具体建议（例如"11 月成都多阴雨、白天 10~18℃，带薄外套和雨具"），
   末尾补一句"以出发前实时预报为准"——只写"自己查天气"等于没写。
2. 每条控制在 40 字内，highlights 最多 6 个，其余每类最多 5 条；itinerary 每天 items 最多 4 条。
3. 不要写具体票价/门票金额（资料里的价格可能过期），需要提就说"以官方渠道为准"。
   itinerary 要正好排满用户的天数，每天 2~4 件事，别把一天塞 8 个景点。
4. 用户偏好要体现出来：偏亲子就优先适合孩子的，偏美食就多给吃的。"""


# ─────────────────────────────────────────────────────────────
# 参数与查询构造
# ─────────────────────────────────────────────────────────────
class TravelPlanArgs(BaseModel):
    to_city: str = Field(min_length=1, description="目的地城市，如 成都 / 大理")
    from_city: str = Field(
        default="",
        description="出发城市。必须来自用户的明确表述；用户没说就留空，不要自己猜",
    )
    from_station: str = Field(
        default="",
        description="可选：离出发城市最近的火车站。城市没有火车站时，先用 web_search 找到再填",
    )
    to_station: str = Field(
        default="",
        description="可选：离目的地城市最近的火车站。城市没有火车站时，先用 web_search 找到再填",
    )
    date: str = Field(default="", description="出发日期 YYYY-MM-DD，留空按今天")
    days: int = Field(default=2, ge=1, le=15, description="玩几天，默认 2 天")
    preferences: list[str] = Field(
        default_factory=list,
        description="用户偏好，如 ['亲子', '美食', '预算有限', '自然风光']，没提就留空",
    )
    max_transfers: int = Field(default=1, ge=0, le=4,
                              description="最多换乘几次；跨省长途 1 次足够，次数越多查得越慢")
    include_flights: bool = Field(default=True, description="是否把直飞/空铁方案算进来")
    timeout_s: int = Field(default=90, ge=30, le=240, description="路线查询最长耗时（秒）")


def _queries(to_city: str, prefs: list[str], date: dt.date) -> dict[str, str]:
    taste = " ".join(prefs[:3]).strip()
    return {
        "sights": f"{to_city} 旅游攻略 必去景点 {taste}".strip(),
        "plan": f"{to_city} 旅游攻略 行程安排 几天",
        "food": f"{to_city} 美食攻略 必吃 小吃",
        "weather": f"{to_city} {date.month}月 天气 穿什么",
        "tips": f"{to_city} 旅游 注意事项 避坑",
        "traffic": f"{to_city} 交通 攻略 地铁 机场",
    }


def _snippets(results: list[dict], limit: int = 5) -> list[dict]:
    out = []
    for r in results[:limit]:
        if r.get("error"):
            continue
        out.append({"title": (r.get("title") or "").strip(),
                    "url": r.get("url") or "",
                    "snippet": (r.get("snippet") or "").strip()})
    return [s for s in out if s["title"] or s["snippet"]]


# ─────────────────────────────────────────────────────────────
# 三条腿：路线 / 搜索 / 汇总
# ─────────────────────────────────────────────────────────────
def _route_task(ctx: ToolContext, planner, args: TravelPlanArgs,
                stop: threading.Event) -> tuple[list, str]:
    """查路线。沿用 route_plan 的取消看门狗，点停止能真的中断。"""
    last = [0.0]

    def on_fetch(n: int, msg: str) -> None:
        now = time.time()
        if now - last[0] >= 2.0:
            last[0] = now
            try:
                ctx.emit({"type": "notice", "level": "info",
                          "message": f"正在查路线（{n}）：{str(msg)[:60]}"})
            except Exception:  # noqa: BLE001
                pass

    def watch() -> None:
        while not stop.wait(0.5):
            try:
                if ctx.cancelled():
                    planner.set_cancel(True)
                    return
            except Exception:  # noqa: BLE001
                return

    planner.set_cancel(False)
    watcher = threading.Thread(target=watch, daemon=True, name="travel-cancel")
    watcher.start()
    try:
        # 走缓存：改天数/改偏好时起终点没变，没必要把同一个 OD 再枚举一遍
        routes, age = _route().cached_search(
            planner, args.from_station or args.from_city,
            args.to_station or args.to_city, 0, args.max_transfers,
            # 预算和墙钟都收紧：路线程序按候选站逐个探测，放开了能跑好几分钟。
            # 旅行计划只要 2~3 个像样的方案，不需要把全网换乘点都试一遍。
            budget=55, on_fetch=on_fetch,
            deadline_s=max(20, min(int(args.timeout_s), 80)),
        )
        if age > 5:
            ctx.emit({"type": "notice", "level": "info",
                      "message": f"这次沿用 {int(age // 60) or 1} 分钟前的路线结果（同一条线），"
                                 "省掉一次几十秒的查询"})
        return routes, ""
    except planner.Cancelled:
        raise
    except Exception as e:  # noqa: BLE001
        return [], f"路线查询失败：{type(e).__name__}: {e}"
    finally:
        stop.set()
        planner.set_cancel(False)


def _search_task(ctx: ToolContext, query: str, deep: bool = False) -> list[dict]:
    """搜索 +（可选）抓排名第一的正文。

    只靠摘要时，模型拿到的往往是"某旅游网站推荐榜单"这种标题，写出来的景点全是
    "市中心""慢生活"这类空话 —— 摘要里没有具体名字。deep=True 时把首条结果的正文
    也抓下来喂给它，代价是几秒，而这几秒正好藏在等路线的那一分钟里。
    """
    try:
        results, _provider = search_web(query, 5, ctx.cfg)
        snips = _snippets(results)
    except Exception as e:  # noqa: BLE001
        return [{"error": f"{type(e).__name__}: {e}"}]

    if deep:
        # 前三条里挑一条能打开的：百科/知乎经常 403，头条有时是空壳
        for cand in snips[:3]:
            url = cand.get("url") or ""
            if not url:
                continue
            try:
                _check_public_url(url, allow_local=bool(getattr(ctx.cfg, "net_allow_local", False)))
                final, ctype, page = _http_get(
                    url, timeout=12,
                    allow_fake_ip=bool(getattr(ctx.cfg, "net_allow_proxy", True)))
                if "html" not in ctype.lower() and "text" not in ctype.lower():
                    continue
                body = html_to_text(page).strip()
                if len(body) < 400:
                    continue
                snips.insert(0, {"title": cand["title"] + "（正文）",
                                 "url": final or url, "snippet": body[:1800]})
                break
            except Exception:  # noqa: BLE001
                continue      # 抓不到不影响摘要，换下一个
    return snips


def _fallback_sections(snips: dict[str, list[dict]]) -> dict[str, list]:
    """没有大模型时：把检索结果的标题+摘要直接当要点，至少不空手。"""
    def items(key: str, n: int = 5) -> list[dict]:
        out = []
        for s in snips.get(key, [])[:n]:
            why = (s.get("snippet") or "").strip()
            out.append({"name": (s.get("title") or "参考")[:40],
                        "why": (why[:60] + "…") if len(why) > 60 else why})
        return out

    return {
        "highlights": items("sights", 6),
        "food": items("food"),
        "clothing": [s["snippet"][:60] for s in snips.get("weather", [])[:3] if s.get("snippet")],
        "tips": [s["snippet"][:60] for s in snips.get("tips", [])[:3] if s.get("snippet")],
        "cautions": [],
    }


def _synthesize(cfg, args: TravelPlanArgs, routes_txt: str,
                snips: dict[str, list[dict]]) -> tuple[dict, str]:
    """一次 LLM 调用把资料整理成结构化建议。返回（结构, 失败原因）。"""
    if getattr(cfg, "mock", False):
        return {}, "离线规则模式，未调用大模型"
    if not (cfg.key() or cfg.is_plugin_model):
        return {}, "没有配置可用的 API Key（含备用 Key/插件模型）"

    blocks = []
    for key, label in (("sights", "景点"), ("plan", "行程"), ("food", "美食"),
                       ("weather", "天气"), ("tips", "注意事项"), ("traffic", "市内交通")):
        for i, s in enumerate(snips.get(key, [])[:5], 1):
            # 正文可能有 2000 字，截到 500：够模型认名字和要点，又别把提示词撑爆
            blocks.append(f"[{label}{i}] {s['title']}｜{(s['snippet'] or '')[:500]}")
    if not blocks:
        return {}, "没有检索到可用资料"

    prefs = "、".join(args.preferences) if args.preferences else "（未指定）"
    user = (
        f"【目的地】{args.to_city}\n"
        f"【出发地】{args.from_city}\n"
        f"【日期】{args.date}，共 {args.days} 天\n"
        f"【用户偏好】{prefs}\n\n"
        f"【交通方案】\n{routes_txt or '（没查到，可在回答里说明交通需另行确认）'}\n\n"
        f"【检索资料】\n" + "\n".join(blocks[:22]) + "\n\n请输出 JSON。"
    )
    try:
        data = LLM(cfg).chat_json(SYNTH_SYSTEM, user, max_tokens=2200)
        if not isinstance(data, dict):
            return {}, "模型返回的不是 JSON 对象"
        return data, ""
    except Exception as e:  # noqa: BLE001
        return {}, f"{type(e).__name__}: {e}"


# ─────────────────────────────────────────────────────────────
# 行程单（HTML，跟着报告一起进产物区）
# ─────────────────────────────────────────────────────────────
PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  :root{{--ink:#1F2328;--ink2:#5F5E5A;--ink3:#8A8A85;--line:#E8E8E4;--soft:#F7F7F4;
    --brand:#185FA5;--warm:#9A6B3F}}
  *{{box-sizing:border-box}}
  body{{margin:0;padding:30px 34px;background:#fff;color:var(--ink);
    font-family:"Microsoft YaHei","PingFang SC","Hiragino Sans GB",-apple-system,sans-serif;
    font-size:14px;line-height:1.75}}
  .kicker{{font-size:12px;letter-spacing:.08em;color:var(--brand);margin-bottom:6px}}
  h1{{font-size:23px;font-weight:600;margin:0 0 6px}}
  .meta{{color:var(--ink3);font-size:12.5px;margin-bottom:22px}}
  .meta b{{color:var(--ink2);font-weight:500}}
  h2{{font-size:14.5px;font-weight:600;margin:26px 0 10px;padding-left:9px;
    border-left:3px solid var(--brand)}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px}}
  .card{{border:1px solid var(--line);border-radius:10px;padding:11px 13px;background:#fff}}
  .card .n{{font-weight:600;margin-bottom:3px}}
  .card .w{{color:var(--ink2);font-size:12.5px;line-height:1.65}}
  ul{{margin:0;padding-left:19px}}
  li{{margin:3px 0;font-size:13px}}
  .day{{display:flex;gap:12px;margin:10px 0}}
  .day .d{{flex:0 0 34px;height:34px;border-radius:50%;background:#EEF4FB;color:var(--brand);
    display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:600}}
  .day .c{{flex:1 1 auto;border-left:2px solid var(--line);padding-left:12px}}
  .day .t{{font-weight:600;margin-bottom:2px}}
  .day ul{{margin:2px 0 0;padding-left:18px}}
  .route{{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-bottom:9px}}
  .route .h{{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}}
  .route .t{{font-weight:600}}
  .tag{{font-size:11.5px;color:var(--brand);background:#EEF4FB;border:1px solid #D9E6F7;
    border-radius:5px;padding:1px 6px}}
  .route table{{border-collapse:collapse;width:100%;font-size:12.5px;margin-top:4px}}
  .route th,.route td{{text-align:left;padding:4px 7px;border-bottom:1px solid #F2F2EE}}
  .route th{{color:var(--ink3);font-weight:400;font-size:12px}}
  .src{{margin-top:22px;padding-top:12px;border-top:1px dashed var(--line);
    color:var(--ink3);font-size:12px;line-height:1.9}}
  .src a{{color:var(--brand);text-decoration:none;word-break:break-all}}
  .note{{background:var(--soft);border-radius:8px;padding:10px 12px;color:var(--ink2);
    font-size:12.5px;margin-top:8px}}
</style></head><body>
<div class="kicker">LAser · 旅行计划</div>
<h1>{title}</h1>
<div class="meta">{meta}</div>
{itinerary}
{routes}
{highlights}
{food}
{clothing}
{tips}
{cautions}
{sources}
</body></html>"""


def _card_list(items: list, kind: str) -> str:
    if not items:
        return ""
    if kind == "dict":
        inner = "".join(
            f'<div class="card"><div class="n">{_esc(i.get("name", ""))}</div>'
            f'<div class="w">{_esc(i.get("why", ""))}</div></div>'
            for i in items if isinstance(i, dict)
        )
    else:
        inner = "<ul>" + "".join(f"<li>{_esc(str(i))}</li>" for i in items) + "</ul>"
        return inner
    return f'<div class="grid">{inner}</div>'


def _itinerary_html(days: list) -> str:
    blocks = []
    for d in days or []:
        if not isinstance(d, dict):
            continue
        items = "".join(f"<li>{_esc(str(i))}</li>" for i in (d.get("items") or [])[:6])
        if not items:
            continue
        blocks.append(
            f'<div class="day"><div class="d">D{_esc(str(d.get("day", "")))}</div>'
            f'<div class="c"><div class="t">{_esc(str(d.get("title", "")))}</div>'
            f"<ul>{items}</ul></div></div>"
        )
    return "<h2>行程安排</h2>" + "".join(blocks) if blocks else ""


def _routes_html(rows: list[dict]) -> str:
    if not rows:
        return ('<h2>交通方案</h2><div class="note">这次没查到可用车次，'
                "可以换个日期或放宽换乘次数再试；也可以让我按你的出发地重查一次。</div>")
    blocks = []
    for r in rows:
        legs = "".join(
            f"<tr><td>{_esc(l['train'])}</td>"
            f"<td>{_esc(l['from'])} → {_esc(l['to'])}</td>"
            f"<td>{_esc(l['depart'])} – {_esc(l['arrive'])}</td>"
            f"<td>{_esc(l['duration'])}</td><td>{_esc(l.get('wait', ''))}</td></tr>"
            for l in r["legs"]
        )
        blocks.append(
            f'<div class="route"><div class="h"><span class="t">方案 {r["no"]}'
            f'　{_esc(r["depart"])} → {_esc(r["arrive"])}</span>'
            f'<span class="tag">{r["transfers"]} 次换乘</span>'
            f'<span class="tag">{_esc(r["total"])}</span>'
            f'<span class="tag">{_esc(r["price"])}</span></div>'
            "<table><tr><th>车次</th><th>区间</th><th>时刻</th>"
            f"<th>历时</th><th>换乘等待</th></tr>{legs}</table></div>"
        )
    return "<h2>交通方案</h2>" + "".join(blocks)


def _sources_html(snips: dict[str, list[dict]]) -> str:
    seen, lines = set(), []
    for key in ("sights", "plan", "food", "weather", "tips", "traffic"):
        for s in snips.get(key, []):
            url = s.get("url") or ""
            if not url or url in seen:
                continue
            seen.add(url)
            lines.append(f'<a href="{_esc(url)}" target="_blank" rel="noopener">'
                         f"{_esc(s.get('title') or url)}</a>")
    if not lines:
        return ""
    return '<div class="src"><b>参考来源</b><br>' + "<br>".join(lines[:12]) + "</div>"


def _build_html(args: TravelPlanArgs, rows: list[dict], sec: dict,
                snips: dict[str, list[dict]], note: str) -> str:
    prefs = "、".join(args.preferences) if args.preferences else "未指定"
    meta = (f"出发地 <b>{_esc(args.from_city)}</b> · 目的地 <b>{_esc(args.to_city)}</b>"
            f" · 出发 <b>{_esc(args.date)}</b> · 共 <b>{args.days}</b> 天"
            f" · 偏好 <b>{_esc(prefs)}</b>")
    body = {
        "itinerary": _itinerary_html(sec.get("itinerary", [])),
        "routes": _routes_html(rows),
        "highlights": ("<h2>值得去的地方</h2>" + _card_list(sec.get("highlights", []), "dict"))
        if sec.get("highlights") else "",
        "food": ("<h2>吃点好的</h2>" + _card_list(sec.get("food", []), "dict"))
        if sec.get("food") else "",
        "clothing": ("<h2>穿什么 / 带什么</h2>" + _card_list(sec.get("clothing", []), "list"))
        if sec.get("clothing") else "",
        "tips": ("<h2>行前提醒</h2>" + _card_list(sec.get("tips", []), "list"))
        if sec.get("tips") else "",
        "cautions": ("<h2>注意与避坑</h2>" + _card_list(sec.get("cautions", []), "list"))
        if sec.get("cautions") else "",
        "sources": _sources_html(snips),
    }
    html = PAGE.format(
        title=f"{args.to_city} {args.days} 天行程",
        meta=meta + (f"<br>{_esc(note)}" if note else ""),
        **body,
    )
    return html


# ─────────────────────────────────────────────────────────────
# 工具本体
# ─────────────────────────────────────────────────────────────
def _travel_plan(
    ctx: ToolContext,
    to_city: str,
    from_city: str = "",
    from_station: str = "",
    to_station: str = "",
    date: str = "",
    days: int = 2,
    preferences: list[str] | None = None,
    max_transfers: int = 1,
    include_flights: bool = True,
    timeout_s: int = 90,
) -> ToolResult:
    to_city = (to_city or "").strip()
    from_city = (from_city or "").strip()
    if not to_city:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="目的地不能为空")

    # 出发地必须由用户说：这里不猜、不用默认值，直接让执行器回去问一句
    if not from_city:
        return ToolResult(
            ok=False, error_code="NEED_DEPARTURE",
            error="我还缺一个信息：你从**哪个城市**出发？说一句我就把路线、景点、天气和"
                  "要带的东西一起给你排好。（时间没说就按今天算，也可以一起告诉我）",
        )

    today = dt.date.today()
    day, date_note = today, ""
    if date:
        if not DATE_RE.match(date):
            return ToolResult(ok=False, error_code="BAD_ARGS",
                              error=f"日期格式应为 YYYY-MM-DD，收到 {date!r}")
        try:
            day = dt.date.fromisoformat(date)
        except ValueError:
            return ToolResult(ok=False, error_code="BAD_ARGS", error=f"日期不合法：{date}")
        # 模型算错日期很常见（它没有时钟），给了过去的日期时按今天兜住并说明
        if day < today:
            date_note = f"你给的 {day} 已经过去了，这次按今天 {today} 算"
            day = today
    args = TravelPlanArgs(
        to_city=to_city, from_city=from_city,
        from_station=(from_station or "").strip(),
        to_station=(to_station or "").strip(),
        date=day.isoformat(), days=days,
        preferences=[str(p).strip() for p in (preferences or []) if str(p).strip()],
        max_transfers=max_transfers, include_flights=include_flights, timeout_s=timeout_s,
    )

    if not ctx.network_allowed:
        return ToolResult(
            ok=False, error_code="NET_DENIED",
            error="旅行计划要连 12306 和搜索引擎，需要先允许联网",
        )

    try:
        rt = _route()
        planner = rt.planner_module(ctx.cfg)
    except (FileNotFoundError, ImportError) as e:
        return ToolResult(ok=False, error_code="ROUTE_MISSING", error=str(e))

    # 城市没有火车站时，别把城市名直接丢给路线程序空跑一轮；让模型先搜附近站。
    for side, label, name in (
        ("from", "出发地", args.from_station or args.from_city),
        ("to", "目的地", args.to_station or args.to_city),
    ):
        try:
            stations = planner.resolve(name)[0]
        except Exception:  # noqa: BLE001 —— 站名库不可用时按原路径继续
            continue
        if not stations:
            field = "from_station" if side == "from" else "to_station"
            return ToolResult(
                ok=False,
                error_code="NO_STATION",
                error=(
                    f"{label}「{name}」没有查到火车站。请先用 web_search 搜索"
                    f"「{name} 附近 火车站」或「{name} 附近 高铁站」，把最近的站名填到"
                    f" travel_plan 的 `{field}`，并在回答中说明用了附近站；"
                    "如果搜不到，直接问用户最近的火车站，不要用同一个城市名反复调用。"
                ),
                data={"side": side, "city": name},
            )

    q = _queries(args.to_city, args.preferences, day)
    ctx.emit({"type": "notice", "level": "info",
              "message": f"开始规划：{args.from_city} → {args.to_city}（{args.date}，{args.days} 天），"
                         "路线和当地信息并行查"})

    stop = threading.Event()
    snips: dict[str, list[dict]] = {}
    route_err = ""
    rows: list[dict] = []
    t0 = time.time()

    # 注意：没用 `with ThreadPoolExecutor(...)`。它在退出时会 shutdown(wait=True)，
    # 而路线线程可能在 socket 上卡住几十秒 —— 那样"超时"形同虚设，整个请求陪着等。
    # 改成显式 shutdown(wait=False)：超时就把结果丢掉，线程在后台自然结束。
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="travel")
    try:
        f_route = pool.submit(_route_task, ctx, planner, args, stop)
        deep_keys = {"sights", "plan"}   # 这两路最需要正文，别的看摘要就够
        f_search = {k: pool.submit(_search_task, ctx, v, k in deep_keys)
                    for k, v in q.items()}

        # 先收搜索（几秒就有），再去等路线 —— 用户至少能早点看到"当地信息好了"
        for key, fut in f_search.items():
            try:
                snips[key] = fut.result(timeout=25)
            except Exception as e:  # noqa: BLE001
                snips[key] = [{"error": f"{type(e).__name__}: {e}"}]
        got = sum(len(v) for v in snips.values())
        ctx.emit({"type": "notice", "level": "info",
                  "message": f"当地信息已就绪（{got} 条参考），继续等路线结果"})

        left = max(20, int(args.timeout_s) - int(time.time() - t0))
        try:
            routes, route_err = f_route.result(timeout=left)
            if routes:
                # 铁路优先展示（和 route_plan 一致）；用户只要高铁时把联程/直飞剔掉
                rail = [r for r in routes if not rt._is_air(r)]
                air = [r for r in routes if rt._is_air(r)]
                ordered = rail + (air if args.include_flights else [])
                rows = rt._rows(planner, ordered, 3) if ordered else []
        except planner.Cancelled:
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="你点了停止，旅行计划已中断")
        except TimeoutError:
            planner.set_cancel(True)
            route_err = f"路线查询超过 {left} 秒，先给你当地信息"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if ctx.cancelled():
        return ToolResult(ok=False, error_code="USER_CANCELLED",
                          error="你点了停止，旅行计划已中断")

    # 给模型看的路线摘要（不用整段 HTML）
    routes_txt = "\n".join(
        f"{r['no']}. {r['transfers']} 次换乘 " +
        " / ".join(f"{l['train']} {l['from']}→{l['to']} {l['depart']}-{l['arrive']}"
                   for l in r["legs"]) +
        f"（全程 {r['total']}，{r['price']}）"
        for r in rows
    )

    sec, llm_err = _synthesize(ctx.cfg, args, routes_txt, snips)
    if not sec.get("highlights") and not sec.get("tips"):
        sec = _fallback_sections(snips)

    html = _build_html(args, rows, sec, snips, llm_err)
    name = ctx.sandbox.safe_name(f"{args.to_city}_旅行计划_{args.date}.html")
    out = ctx.artifacts_dir / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")

    warnings: list[str] = []
    # 出发地是不是"本轮说的"？模型会把上文聊过的城市抄进来 ——
    # 真实案例：上一轮"从北京去新疆玩一周"，下一轮只说"我想去新疆玩"，
    # 它却把"北京"当成本次出发地。这里做软核对：不在本轮原话里就标出来。
    # 不拦（"回老家"这种指代是合理的），但必须让用户看得见这个值是哪来的。
    task_text = getattr(ctx, "task", "") or ""
    if from_city and from_city not in task_text:
        warnings.append(
            f"出发地「{from_city}」没有出现在你这句话里，是按上文沿用的；"
            f"如果不是从这里出发，说一声我重排"
        )
    if date_note:
        warnings.append(date_note)
    if route_err:
        warnings.append(route_err)
    if not rows and not route_err:
        warnings.append("没查到可用车次，交通部分需要换个日期或放宽换乘再试")
    if all(not s.get("url") for s in snips.get("sights", [])):
        warnings.append("景点搜索结果偏少，建议出发前再用地图 App 核对营业时间")
    if llm_err and not sec.get("highlights"):
        warnings.append(f"当地信息只做了原文摘录：{llm_err}")

    cost = int(time.time() - t0)
    summary = (f"{args.from_city} → {args.to_city}（{args.date}，{args.days} 天）："
               f"{len(rows) and str(len(rows)) + ' 条路线' or '路线未查到'}，"
               f"行程 {len(sec.get('itinerary') or [])} 天、景点 {len(sec.get('highlights') or [])} 个、"
               f"美食 {len(sec.get('food') or [])} 条、提醒 "
               f"{len(sec.get('tips') or []) + len(sec.get('cautions') or [])} 条，用时 {cost}s")

    return ToolResult(
        ok=True,
        data={
            "from": args.from_city, "to": args.to_city, "date": args.date,
            "days": args.days, "preferences": args.preferences,
            "routes": rows,
            "itinerary": sec.get("itinerary", []),
            "highlights": sec.get("highlights", []),
            "food": sec.get("food", []),
            "clothing": sec.get("clothing", []),
            "tips": sec.get("tips", []),
            "cautions": sec.get("cautions", []),
            "elapsed_ms": cost * 1000,
        },
        summary=summary,
        warnings=warnings,
        artifacts=[ctx.sandbox.rel(out)],
    )


TOOLS = [
    Tool(
        name="travel_plan",
        description=(
            "旅行计划：给出发地、目的地、日期与偏好，并发做三件事 —— 查铁路/空铁路线、"
            "搜当地景点与美食、整理天气穿衣与注意事项，最后出一份可预览的行程单。"
            "城市没有火车站时，先用 web_search 找最近站，填 from_station / to_station"
        ),
        category="net",
        args_model=TravelPlanArgs,
        fn=_travel_plan,
        network=True,        # 要连 12306 与搜索引擎，必须先经用户授权
        write=True,          # 会生成可预览的行程单 HTML
    ),
]
