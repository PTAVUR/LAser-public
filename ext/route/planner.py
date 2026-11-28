# planner.py — 路线枚举引擎: 买长乘短 + 换乘次数筛选 + 换乘间隔校验 + 12306余票判断
# 数据源: 火车票网(车站全部车次/车次经停详情/站站时刻) + 12306公开余票接口(免登录)
# 时间模型: leg 只存 dep_min(当天出发分钟) 和 dur(运行分钟), 绝对时刻=dep_min+k*1440 取满足换乘间隔的最小k
# 用法(测试): python -X utf8 planner.py --search 出发站 到达站 [换乘下限 上限]  |  --check 出发站 到达站 日期
#
# ── 外部来源与许可 ───────────────────────────────────────────────────────────
# 本文件没有任何第三方 Python 库依赖（只用标准库），也没有套用开源路线规划引擎
# （未使用 OTP / GraphHopper / pandana 等）：枚举、换乘校验、买长乘短都是自写。
#
# 引用到的**外部数据与公共服务**（这几项有署名/条款要求，对外发布时必须保留）：
#
# 1. OpenFlights 航线库 `data/routes.dat` —— 用来判断两机场之间有无直飞。
#    取自 github.com/jpatokal/openflights（见下方 route_pairs()）。
#    许可：ODbL 1.0 + 数据库内容条款。**要求署名**：使用其数据需注明
#    "Airport/route data from OpenFlights.org, licensed under ODbL"。
#    本项目只在本地缓存 `-OD-` 标记的直飞对，不分发该数据文件本身。
#
# 2. 机场/城市地理编码 `photon.komoot.io` —— Photon，基于 OpenStreetMap 数据。
#    许可：OSM 数据 ODbL 1.0，**要求署名** "© OpenStreetMap contributors"。
#
# 3. 道路驾车距离 `router.project-osrm.org` —— OSRM 官方 demo 服务器
#    （OSRM 本身 BSD-2-Clause，地图数据同样是 OSM/ODbL）。
#    demo 服务器明确声明「仅供演示、不保证可用与限流」，不要用作生产依赖。
#
# 4. 火车票网 `search.huochepiao.com` / `www.huochepiao.com` —— 车次与经停数据。
#    非开放接口、无授权，靠页面解析获得；版权归站点。仅个人研究/学习用途，
#    不得再分发抓取结果，也不要做批量遍历（代码里已有站点间 0.5s 间隔与缓存）。
#
# 5. 12306 `kyfw.12306.cn` 余票查询 —— 未登录的公开查询接口，非官方开放 API。
#    仅按车次少量查询，结果只用于本机展示；请遵守铁路客户服务中心的使用条款。
#
# 6. 飞常准 `aeroview.variflight.com` —— 机场列表（名称/城市/经纬度），
#    由 scrape.py 抓取后落到 data/latest。同样是页面数据，版权归原站。
#
# 若能换成有明确授权的数据源，请优先替换 4/5/6 三项。
# ─────────────────────────────────────────────────────────────────────────────
import hashlib, json, os, random, re, sys, threading, time, urllib.error, urllib.request, urllib.parse, pathlib, datetime, email.message

HERE = pathlib.Path(sys.executable).parent if getattr(sys, "frozen", False) else pathlib.Path(__file__).parent
DATA = HERE / "data"

# 缓存统一布局（两版一致）：
#   cache/web/   网页原始响应（按 url 的散列命名）
#   cache/api/   12306 接口结果（legs_<hash>.json / stops_<hash>.json，TTL 1 天 / 7 天）
CACHE_ROOT = HERE / "cache"
CACHE = CACHE_ROOT / "web"
API_CACHE = CACHE_ROOT / "api"

def _migrate_cache():
    """旧版把网页缓存放在 data/schedule/cache：升级时整体平移，避免缓存全失效"""
    old = DATA / "schedule" / "cache"
    if old.is_dir() and not CACHE.exists():
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            old.rename(CACHE)
        except OSError:
            pass
_migrate_cache()

def _hash64(s):
    """与 C++ 版 Hash64 完全一致的 FNV-1a 64 位，保证两版缓存文件名可对照"""
    h = 14695981039346656037
    for b in s.encode("utf-8"):
        h = ((h ^ b) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return "%016x" % h
BASE = "http://search.huochepiao.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
SAME_STATION_BUF, SAME_CITY_BUF, MAX_WAIT = 30, 30, 360  # 换乘预筛间隔/最大等候(分钟); 同城换乘的真实时间由地图校验
FAST_PREFIX, FAST_STATION_BUF = "GDC", 15  # 高铁/动车/城际之间同站换乘 15 分钟足够(与 C++ 版一致)
# ---------- 换乘点候选池（换乘点不写死）----------
# 接口只能反推"本站→目的城市"的车次，所以换乘点必须自己找出来。候选来自四层并集：
#   L1 走廊站   O→D 直达车次的经停站（已在内存，零额外请求；天然含沿线小站）
#   L2 大枢纽   手工种子，跨线换乘靠它（保证冷启动可用，数量受限）
#   L3 学习索引 历史上同时与出发城市、目的城市有连接记录的站 → 越用越全
#   L4 目的城市 该城市其它车站（同城换点）
# 探测按"先证后查"：先查 H→D，为空直接丢弃，不浪费 O→H 那次请求。
HUBS = (
    "北京南", "北京西", "北京丰台", "天津", "天津西", "石家庄", "太原南", "济南西",
    "青岛北", "郑州东", "西安北", "兰州西", "武汉", "汉口", "长沙南", "南昌西",
    "杭州东", "南京南", "合肥南", "徐州东", "上海虹桥", "苏州", "广州南", "深圳北",
    "南宁东", "昆明南", "贵阳北", "重庆北", "成都东", "沈阳北", "大连北", "长春",
    "哈尔滨西", "呼和浩特东", "银川", "西宁", "乌鲁木齐", "福州", "厦门北",
)
HUB_L2_MAX = 30     # 单次最多探测这么多个 L2 种子（其余靠缓存，下一轮自然命中）
HUB_L3_MAX = 12     # 单次最多采用这么多个索引命中的站
HUB_LEG_MAX = 4     # 每个换乘点最多产出几条方案（防刷屏）
HUB_BRANCH_MAX = 12 # 经停回溯阶段最多新增几次探测
MAX_ROUTES = 120    # 单次最多返回几条方案（界面列表上限；测得更大值可临时调高）

# ---------- 换乘点学习索引（两版共用同一文件与格式）----------
# {"v":1,"updated":"...","st":{"石家庄":{"北京":215,"上海":10,...}}}
# 写入时机：leftTicket 成功 → 记录两端互通；车次经停成功 → 记录沿线站与首末站城市互通。
# 作用：把"用过一次的换乘点"永久留下，也让支线上的小站随使用逐步进入候选池。
IDX_F = API_CACHE / "station_index.json"
_IDX, _IDX_DIRTY = [None], [False]
IDX_CITY_CAP = 40   # 每个站最多保留这么多个城市记录，控制索引体积

def _idx():
    """索引格式 v2（扁平对，两版都能三行解析完）：
    {"v":2,"updated":"...","hub_off":30,"st":["石家庄|北京|215","石家庄|上海|10"]}
    也能读旧的 v1（嵌套字典），读到后按 v2 写回。"""
    if _IDX[0] is None:
        d = {"v": 2, "st": {}, "hub_off": 0}
        try:
            raw = json.loads(IDX_F.read_text("utf-8"))
            if isinstance(raw, dict):
                st = raw.get("st")
                if isinstance(st, dict):                 # v1 兼容
                    for k, v in st.items():
                        if isinstance(v, dict):
                            d["st"][k] = {kk: int(vv) for kk, vv in v.items()}
                elif isinstance(st, list):               # v2
                    for it in st:
                        parts = str(it).split("|")
                        if len(parts) == 3:
                            d["st"].setdefault(parts[0], {})[parts[1]] = int(parts[2] or 0)
                d["hub_off"] = int(raw.get("hub_off", 0) or 0)
        except Exception:
            pass
        _IDX[0] = d
    return _IDX[0]

def idx_note(st, city, n=1):
    if not st or not city or st == city:
        return
    e = _idx()["st"].setdefault(st, {})
    e[city] = e.get(city, 0) + n
    _IDX_DIRTY[0] = True

def idx_save():
    if not _IDX_DIRTY[0]:
        return
    try:
        API_CACHE.mkdir(parents=True, exist_ok=True)
        d = _idx()
        pairs = []
        for st, cc in d["st"].items():          # 每站只留连接最多的若干城市，控制体积
            for c, n in sorted(cc.items(), key=lambda kv: -kv[1])[:IDX_CITY_CAP]:
                pairs.append("%s|%s|%d" % (st, c, n))
        obj = {"v": 2, "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
               "hub_off": int(d.get("hub_off", 0) or 0), "st": pairs}
        tmp = IDX_F.with_name("station_index.tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), "utf-8")
        tmp.replace(IDX_F)                      # 原子替换：两版同时写也不会写坏
        _IDX_DIRTY[0] = False
    except Exception:
        pass
STATION_MARGIN = 10  # 地图通行时间之外的进站余量(分钟)
FALLBACK_CITY_MIN = 60  # 地图不可用时的同城换乘默认校验值

def station_buf(prev_train, next_train):
    """同一车站换乘的预筛间隔: 高铁/动车/城际之间 15 分, 涉及普速 30 分。
    只应在"同站换乘"场景调用; 同城换点(换车站/换机场)仍用 SAME_CITY_BUF,
    因为那两个常量数值相同(都是 30), 不能用值来判断场景。"""
    a = (prev_train or "").split("/")[0][:1]
    b = (next_train or "").split("/")[0][:1]
    if a and b and a in FAST_PREFIX and b in FAST_PREFIX:
        return FAST_STATION_BUF
    return SAME_STATION_BUF
EVENT = lambda e: None  # 进度回调, app.py 注入

_lock, _last = threading.Lock(), [0.0]
_lt_last = [0.0]

# ---------- 任务中断（枚举/抓取/查余票） ----------
# 协作式取消：界面置标志，各关键循环检查后抛 Cancelled，向上冒泡到 worker 线程。
class Cancelled(Exception):
    """用户主动中断任务"""

_CANCEL = [False]

def set_cancel(on):
    _CANCEL[0] = bool(on)

def cancel_requested():
    return _CANCEL[0]

def _ck():
    if _CANCEL[0]:
        raise Cancelled("cancelled by user")
# 火车票网兜底路径的熔断开关：站点限流/门禁拒连时，同一个进程内反复重试
# 纯属浪费（实测一次完整枚举能被 16 次失败重试拖掉 75 秒）。连续失败即熔断，
# 下次查询开始时重置，给站点恢复的机会。
_HTML_FAIL = [0]
_HTML_DEAD = [False]
_ST_LEGS = {}   # 站 → 该站到目的地的区间车次（同一次查询内复用，避免重复请求）
_state = {"interval": 0.4, "streak": 0}  # 自适应间隔: 顺畅时0.4s, 断连按1.7x放大(上限2.5s), 连续15次成功缓慢回落
_PACE_JITTER = (0.85, 1.35)   # 间隔随机抖动: 固定节拍最容易被测出是脚本, ±30% 更接近真人
def _pace():
    with _lock:
        w = _state["interval"] * random.uniform(*_PACE_JITTER) - (time.perf_counter() - _last[0])
        if w > 0:
            time.sleep(w)
        _last[0] = time.perf_counter()

def _pace_lt():
    with _lock:
        w = 0.3 * random.uniform(*_PACE_JITTER) - (time.perf_counter() - _lt_last[0])
        if w > 0:
            time.sleep(w)
        _lt_last[0] = time.perf_counter()

def pace_hit():
    _state["streak"] += 1
    if _state["streak"] >= 15:
        _state["interval"] = max(0.4, _state["interval"] * 0.9)
        _state["streak"] = 0

def pace_miss():
    _state["interval"] = min(2.5, _state["interval"] * 1.7)
    _state["streak"] = 0

def current_interval():
    return round(_state["interval"], 2)

class _NR(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None

_OP = urllib.request.build_opener(_NR)
_LT_OP = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
_LT_OP.addheaders = [("User-Agent", UA), ("Accept-Language", "zh-CN,zh;q=0.9")]

def _raw(url, cookie=""):
    h = {"User-Agent": UA, "Accept": "text/html,*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        h["Cookie"] = cookie
    try:
        with _OP.open(urllib.request.Request(url, headers=h), timeout=60) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except Exception:
        return 0, b"", email.message.Message()

REDIR_F = DATA / "schedule" / "redir.json"
_REDIR = [None]
def _redir():
    if _REDIR[0] is None:
        try:
            _REDIR[0] = json.loads(REDIR_F.read_text("utf-8"))
        except Exception:
            _REDIR[0] = {}
    return _REDIR[0]

def _redir_save():
    try:
        REDIR_F.parent.mkdir(parents=True, exist_ok=True)
        REDIR_F.write_text(json.dumps(_redir(), ensure_ascii=False), "utf-8")
    except Exception:
        pass

_chal = {}  # 挑战通过后的Cookie全局复用, 避免每页重走三步舞
def smart_get(url):
    """火车票网抓取: 跟随重定向 + 收集Cookie + 自动解'执行JS设Cookie'挑战(与浏览器行为一致); 记录最终URL以省去302跳"""
    cookies = dict(_chal)
    u0 = url
    fails = 0
    for _ in range(8):
        ck = "; ".join(f"{k}={v}" for k, v in cookies.items())
        _pace()
        status, body, hdrs = _raw(url, ck)
        if status == 0:  # 连接被断开: 退避后重试同一URL, 并拉大自适应间隔
            if _HTML_DEAD[0]:
                return b""
            pace_miss()
            fails += 1
            if fails >= 2:
                return b""
            time.sleep(1.5)
            continue
        pace_hit()
        for line in hdrs.get_all("Set-Cookie") or []:
            nv = line.split(";")[0]
            if "=" in nv:
                k, v = nv.split("=", 1)
                cookies[k.strip()] = v.strip()
        if status in (301, 302, 303, 307) and hdrs.get("Location"):
            url = urllib.parse.urljoin(url, hdrs["Location"])
            continue
        if len(body) < 2000 and "p,a,c,k,e,d" in body.decode("gbk", "replace"):
            tok, sec = cookies.get("token"), cookies.get("secret")
            if tok and sec:
                cookies.pop("token", None), cookies.pop("secret", None)
                cookies["t"], cookies["r"] = tok, str(int(sec) - 100)
                continue
        for k in list(cookies):
            if k in ("t", "r") or k.startswith("ASPSESS"):
                _chal[k] = cookies[k]
        if url != u0:
            _redir()[u0] = url
            _redir_save()
        return body
    return b""

def fetch(url):
    _ck()
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / (hashlib.md5(url.encode("utf-8")).hexdigest() + ".html")
    if f.exists():
        return f.read_bytes()
    if _HTML_DEAD[0]:   # 站点已熔断：不再联网，交给上层降级
        return b""
    final = _redir().get(url)
    f2 = CACHE / (hashlib.md5(final.encode("utf-8")).hexdigest() + ".html") if final and final != url else None
    if f2 and f2.exists():
        return f2.read_bytes()
    b = b""
    for _ in range(2):  # 限流/断连退避重试(快速失败: 连续失败由熔断接管)
        b = smart_get(final or url)
        if len(b) > 1200:
            break
        if _HTML_DEAD[0]:
            break
        time.sleep(1.5)
    if len(b) > 1000:
        _HTML_FAIL[0] = 0
        f.write_bytes(b)
        f2url = _redir().get(url)
        if f2url and f2url != url:
            f2b = CACHE / (hashlib.md5(f2url.encode("utf-8")).hexdigest() + ".html")
            if not f2b.exists():
                f2b.write_bytes(b)
    else:
        _HTML_FAIL[0] += 1
        if _HTML_FAIL[0] >= 2 and not _HTML_DEAD[0]:   # 连续 2 页失败才熔断，单次抖动不放弃兜底
            _HTML_DEAD[0] = True
            print("    [降级] 火车票网连续取页失败，本轮改用 12306 接口 / 缓存继续")
    return b

class Budget(Exception):
    pass

def make_req(budget, on_fetch, deadline_s=420):
    """计数抓取器: 只对真实网络请求计数, 缓存命中免费; 超页数预算或墙钟截止、或连续4页失败(熔断)时抛 Budget"""
    n, miss = [0], [0]
    t0 = time.perf_counter()
    def req(url, msg):
        f = CACHE / (hashlib.md5(url.encode("utf-8")).hexdigest() + ".html")
        if f.exists():
            return fetch(url)
        if n[0] >= budget or time.perf_counter() - t0 > deadline_s:
            raise Budget
        n[0] += 1
        if on_fetch:
            on_fetch(n[0], msg)
        b = fetch(url)
        if len(b) > 1000:
            miss[0] = 0
        else:  # 失败页: 连续4页失败视为被限流, 熔断整个搜索
            miss[0] += 1
            if miss[0] >= 4:
                raise Budget
        return b
    return req, n

def _mins(s):
    m = re.match(r"^(\d{1,2}):(\d{2})$", (s or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None

def _dur(s):
    h = re.search(r"(\d+)小时", s or ""); mi = re.search(r"(\d+)分", s or "")
    return (int(h.group(1)) * 60 if h else 0) + (int(mi.group(1)) if mi else 0)

def _gbk(b):
    return b.decode("gbk", "replace")

# ---------- 火车票网 HTML: 时刻数据（兜底路径，12306 不可用时启用）----------
def _html_station_trains(S, req):
    """车站全部经停车次: [(车次(含/复合), 本站开车分钟|None, 该车终到站)]  — 终到车开车时间为空自动剔除"""
    b = req(f"{BASE}/chaxun/resultz.asp?txtChezhan={urllib.parse.quote(S.encode('gbk'))}", f"车站:{S}")
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", _gbk(b), re.S):
        if "/checi/" not in tr:
            continue
        t = re.search(r'href="/checi/([^"]+)"', tr)
        raw_tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        tds = [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", x)) for x in raw_tds]
        if t and len(tds) >= 5:
            dep = _mins(tds[3])
            if dep is not None:
                m2 = re.search(r"<br[^>]*>(.+)", raw_tds[1], re.S)
                term = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", m2.group(1))) if m2 else ""
                out.append((t.group(1), dep, term))
    return out

def _train_sort(item, D_city=None):
    """预算优先级: 终到站目的地城市优先, 其次G/D, 再按发车时间"""
    T, dep, term = item
    return (0 if city_of(term) == D_city else 1, 0 if T[0] in "GD" else 1, dep)

def _html_train_stops(T, req):
    """车次经停: [(站名, 到达分钟|None(始发), 开车分钟|None(终到), 天数1基, 累计km)]"""
    b = req(f"{BASE}/checi/{T}", f"车次:{T}")
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", _gbk(b), re.S):
        tds = [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", x)) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) >= 9 and re.match(r"^[GDCZTKLY]\d", tds[0]) and tds[2]:
            out.append((tds[2], _mins(tds[3]), _mins(tds[4]), int(tds[7] or 1), int(re.sub(r"\D", "", tds[8]) or 0)))
    return out

def _html_sts_query(O, D, req):
    """站站查询: [{train,frm,dep_min,to,arr_min,dur,km}]"""
    b = req(f"{BASE}/chaxun/result.asp?txtChuFa={urllib.parse.quote(O.encode('gbk'))}&txtDaoDa={urllib.parse.quote(D.encode('gbk'))}&Submit=%D5%BE%D5%BE%B2%E9%D1%AF", f"站站:{O}→{D}")
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", _gbk(b), re.S):
        if "/checi/" not in tr:
            continue
        t = re.search(r'href="/checi/([^"]+)"', tr)
        tds = [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", x)) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if t and len(tds) >= 10 and _mins(tds[2]) is not None:
            dep = _mins(tds[2])
            out.append({"train": t.group(1), "frm": tds[1], "dep_min": dep, "to": tds[3],
                        "dur": _dur(tds[5]), "km": int(re.sub(r"\D", "", tds[6]) or 0)})
    return out

def mk_edge(T, stops, i, j):
    """车次详情 → 一条'乘短'边: 上下车站均在车上; dur=跨天修正后的运行分钟"""
    a, b = stops[i], stops[j]
    if a[2] is None or b[1] is None:
        return None
    dur = (b[3] - a[3]) * 1440 + b[1] - a[2]
    if dur <= 0:
        return None
    return {"train": T, "frm": a[0], "dep_min": a[2], "to": b[0], "dur": dur, "km": b[4] - a[4]}

# ---------- 12306: 余票 ----------
_CODES = None
_CODES_LOCK = threading.Lock()   # UI 预载线程与 worker 可能同时触发 codes()

def codes():
    global _CODES
    if _CODES is not None:
        return _CODES
    with _CODES_LOCK:
        if _CODES is not None:
            return _CODES
        CACHE.mkdir(parents=True, exist_ok=True)
        f = CACHE / "station_name.js"
        if not f.exists() or f.stat().st_size < 50000:
            err = None
            for _ in range(2):   # 码表是全部查询的前提, 网络抖动时重试一次而不是整个搜索崩掉
                try:
                    _pace()
                    data = _LT_OP.open("https://kyfw.12306.cn/otn/resources/js/framework/station_name.js", timeout=60).read()
                    txt = data.decode("utf-8", "replace")
                    if "@" not in txt or txt.count("|") < 2000:
                        raise RuntimeError("station_name.js 内容异常（可能是错误页）")
                    tmp = f.with_name("station_name.js.tmp")
                    tmp.write_bytes(data)       # 原子替换：坏/半个文件不会留下
                    os.replace(tmp, f)
                    err = None
                    break
                except Exception as e:
                    err = e
                    time.sleep(1.0)
            if err is not None:
                raise err
        txt = f.read_text("utf-8", "replace")
        tel, city, pys, pyf = {}, {}, {}, {}
        for e in txt.split("@")[1:]:
            fs = e.split("|")
            if len(fs) >= 8:
                tel[fs[1]], city[fs[1]] = fs[2], fs[7]
                pys[fs[1]], pyf[fs[1]] = fs[0], fs[3]   # 简拼(首字母) / 全拼，供车站搜索
        if len(tel) < 1000:      # 解析结果不合理：删掉坏文件，下次重下，而不是静默返回空码表
            try:
                f.unlink()
            except OSError:
                pass
            raise RuntimeError("车站码表损坏（仅解析到 %d 站），已删除，请重试" % len(tel))
        _CODES = {"tel": tel, "city": city, "pys": pys, "pyf": pyf}
    return _CODES

def tel(S):
    return codes()["tel"].get(S, "")

def city_of(S):
    if not S:
        return ""    # 空站名(如火车票网某行解析不出终到站)不能越界
    return codes()["city"].get(S) or (S[:-1] if S[-1] in "东西南北" and len(S) > 2 else S)

def search_stations(q, limit=200):
    """城市 / 车站搜索：支持 汉字 / 全拼 / 拼音首字母 / 城市。
    返回 [(站名, 城市, 电报码, 全拼)]，按相似度排序（精确=前缀=包含 > 城市 > 拼音）。"""
    q = (q or "").strip().lower()
    if not q:
        return []
    cs = codes()
    tel, city, pys, pyf = cs["tel"], cs["city"], cs["pys"], cs["pyf"]
    hits = []
    for name in tel:
        score = None
        if name == q:
            score = 0
        elif name.startswith(q):
            score = 1
        elif q in name:
            score = 2
        if score is None:
            c = city.get(name, "")
            if c and q in c:
                score = 3
        if score is None:
            ps, pf = pys.get(name, ""), pyf.get(name, "")
            if ps and ps.startswith(q):
                score = 2
            elif pf and pf.startswith(q):
                score = 2
            elif pf and q in pf:
                score = 4
        if score is not None:
            hits.append((score, len(name), name))
    hits.sort()
    return [(n, city.get(n, ""), tel[n], pyf.get(n, "")) for _s, _l, n in hits[:limit]]

def resolve(name):
    """兼容车站与城市输入: 返回(车站列表, 城市)。
    - 输入车站名 → [该车站]
    - 输入城市名(含北京/上海这类同名车站) → 该城市全部车站
    - 兼容"北京市"这类带市后缀的写法"""
    name = (name or "").strip()
    cs = codes()
    for nm in (name, name[:-1] if name.endswith("市") and len(name) > 2 else ""):
        if not nm:
            continue
        if nm in cs["tel"]:
            city = cs["city"].get(nm, nm)
            if nm == city:
                sts = sorted(s for s, c in cs["city"].items() if c == city)
                return (sts if len(sts) > 1 else [nm]), city
            return [nm], city
        sts = sorted(s for s, c in cs["city"].items() if c == nm)
        if sts:
            return sts, nm
    if len(name) >= 2:
        pref = sorted(s for s in cs["tel"] if s.startswith(name))
        if pref:
            return pref, cs["city"].get(pref[0], name)
    return [], ""

# ===========================================================================
# 12306 接口数据源（主路径）
#   相比火车票网 HTML 抓取：无 JS 门禁、无需解析 GBK 表格、单次响应 0.4~0.6 秒，
#   且字段是结构化 JSON。三个能力：
#     /leftTicket/queryG   区间车次（含经停车次）+ 发到时刻 + 历时  → sts_query
#     /czxx/queryByTrainNo 车次完整经停（站名/到达/开车/站序）      → train_stops
#     /otn/resources/.../station_name.js  站名↔电报码↔城市（已有）
#   注意：12306 没有"某站全部经停车次"的接口，station_trains 仍走火车票网 HTML。
#   实测（2026-10）：1 秒间隔连续 10 次查询 10/10 成功；queryByTrainNo 的站码参数
#   传空也返回完整经停，故只需 train_no。
# ===========================================================================
LT_BASE = "https://kyfw.12306.cn/otn"
_LT_SESS = [False]
_TRAIN_NO = {}          # 车次号 → 12306 内部编号（查经停必需）
_API_USED = [0]         # 本次会话 API 调用数（独立预算，不占 HTML 页数预算）
_API_MAX = 600          # 单次查询最多调 600 次接口
_API_INTERVAL = [0.3]   # 接口基础间隔(秒), 可由设置调整(set_api_interval); 0.3 为实测稳定值
_API_BACKOFF = [1.0]    # 自适应倍率 1.0~4.0: 出错放大 1.5x, 连续成功缓慢回落到 1.0
_API_FAIL = [0]         # 连续失败计数
_API_DEAD = [False]     # 连续失败过多 → 本次会话直接走 HTML，避免反复超时
_api_last = [0.0]

class ApiUnavailable(RuntimeError):
    """接口暂时不可用（冷却/预算/会话失败）：不是「连续失败」，不应计入熔断。"""


def api_begin_query():
    """一次用户查询开始时调用：把「本次查询」的接口预算与熔断状态清零。

    原来的 _API_USED 只在进程启动时是 0，一个进程里查 2~3 次就会永久
    触发「单次查询最多 600 次」的限制，表现为之后所有查询都无返回。
    """
    _API_USED[0] = 0
    _API_FAIL[0] = 0
    _API_DEAD[0] = False


def set_api_interval(sec):
    """设置接口基础间隔(秒); 限制在 0.2~2.0。调小会更快但更容易触发 12306 限流。
    实际间隔 = 基础间隔 × 自适应倍率 × 随机抖动(0.85~1.35), 避免固定节拍被识别。"""
    try:
        _API_INTERVAL[0] = max(0.2, min(2.0, float(sec)))
    except (TypeError, ValueError):
        pass

def _pace_api():
    """接口间隔默认 0.3 秒（实测长期稳定），可经 set_api_interval 调整。
    完整枚举一次约 100~200 次调用，间隔直接决定总耗时。"""
    with _lock:
        w = _API_INTERVAL[0] * _API_BACKOFF[0] * random.uniform(*_PACE_JITTER) \
            - (time.perf_counter() - _api_last[0])
        if w > 0:
            time.sleep(w)
        _api_last[0] = time.perf_counter()

def _api_backoff_up():
    _API_BACKOFF[0] = min(4.0, _API_BACKOFF[0] * 1.5)

def _api_backoff_down():
    _API_BACKOFF[0] = max(1.0, _API_BACKOFF[0] * 0.9)

# ---- 每日接口预算：防止一天内反复大批量抓取把 IP 打进风控 ----
_DAILY_F = API_CACHE / ".api_daily"
_DAILY_MAX = 6000       # 正常使用(每日几次完整枚举+一两轮初版抓取)远低于此值

def _daily_check_inc():
    """计数并检查当日预算。返回 False=超限（当天不再发请求）。异常时放行，不因统计故障阻断业务。"""
    try:
        d = datetime.date.today().isoformat()
        obj = json.loads(_DAILY_F.read_text("utf-8")) if _DAILY_F.exists() else {}
        if obj.get("d") != d:
            obj = {"d": d, "n": 0}
        if int(obj.get("n", 0)) >= _DAILY_MAX:
            return False
        obj["n"] = int(obj.get("n", 0)) + 1
        API_CACHE.mkdir(parents=True, exist_ok=True)
        _DAILY_F.write_text(json.dumps(obj, ensure_ascii=False), "utf-8")
        return True
    except Exception:
        return True

def _daily_used():
    try:
        obj = json.loads(_DAILY_F.read_text("utf-8"))
        return int(obj.get("n", 0)) if obj.get("d") == datetime.date.today().isoformat() else 0
    except Exception:
        return 0

# ---- 跨进程抓取互斥：GUI 自动抓取 / 计划任务 / 初版数据脚本同时跑会叠加请求频率 ----
_LOCK_F = API_CACHE / ".fetching"

def fetch_lock_acquire(owner="fetch", stale_sec=1800):
    """返回 True=拿到锁；False=已有实例在抓（锁未超过 stale_sec）。
    锁内容 "时间戳|pid|owner"；超过 stale_sec 视为崩溃残留，允许抢占。"""
    try:
        if _LOCK_F.exists():
            try:
                parts = _LOCK_F.read_text("utf-8").strip().split("|")
                if time.time() - float(parts[0]) < stale_sec:
                    return False
            except Exception:
                pass
        API_CACHE.mkdir(parents=True, exist_ok=True)
        _LOCK_F.write_text("%.0f|%d|%s" % (time.time(), os.getpid(), owner), "utf-8")
        return True
    except OSError:
        return True     # 锁文件不可写时放行，不因锁故障阻断业务

def fetch_lock_release():
    """只释放本进程持有的锁（pid 校验），避免误删别的实例的锁"""
    try:
        if _LOCK_F.exists():
            parts = _LOCK_F.read_text("utf-8").strip().split("|")
            if len(parts) >= 2 and parts[1] == str(os.getpid()):
                _LOCK_F.unlink()
    except OSError:
        pass

# 限流冷却：12306 触发风控后会对该 IP 连续返回错误页，硬打只会拉长封禁窗口。
# 解冻时间写到缓存目录，期间所有接口请求直接放弃，上层自然降级用缓存。
# 冷却时长分级：当天第 1 次 180s，之后翻倍（360/720/…），上限 1800s；跨天重置。
# "刚解冻又被封"通常是解冻后立刻猛打，递增冷却才能真正让风控窗口过去。
_COOLDOWN_F = API_CACHE / ".cooldown"
_COOLDOWN_LEVEL_F = API_CACHE / ".cooldown_level"
_COOLDOWN_SEC = 300     # 兼容旧调用方

def _cooldown_level_up():
    d = datetime.date.today().isoformat()
    try:
        obj = json.loads(_COOLDOWN_LEVEL_F.read_text("utf-8"))
    except Exception:
        obj = {}
    if obj.get("d") != d:
        obj = {"d": d, "n": 0}
    obj["n"] = int(obj.get("n", 0)) + 1
    try:
        API_CACHE.mkdir(parents=True, exist_ok=True)
        _COOLDOWN_LEVEL_F.write_text(json.dumps(obj), "utf-8")
    except OSError:
        pass
    return obj["n"]

def api_cooldown_remain():
    try:
        until = int(_COOLDOWN_F.read_text("utf-8").strip())
    except Exception:
        return 0
    return max(0, until - int(time.time()))

def api_cooldown_set(sec=None):
    """进入冷却。sec=None 时按当天触发次数分级（180s 起、翻倍、上限 1800s）。"""
    n = _cooldown_level_up()
    if sec is None:
        sec = min(180 * (2 ** (n - 1)), 1800)
    try:
        API_CACHE.mkdir(parents=True, exist_ok=True)
        _COOLDOWN_F.write_text(str(int(time.time()) + sec), "utf-8")
        EVENT({"phase": "msg",
               "msg": f"接口触发限流，进入 {sec} 秒冷却（今日第 {n} 次，期间只用缓存）"})
    except OSError:
        pass

def _lt_session():
    if _LT_SESS[0]:
        return True
    _pace_api()
    try:
        _LT_OP.open(LT_BASE + "/leftTicket/init?linktypeid=dc", timeout=30).read()
        _LT_SESS[0] = True
        return True
    except Exception:
        return False

def _api(path, params, timeout=30, cookie=""):
    _ck()                               # 用户中断：在每次接口调用前响应
    if api_cooldown_remain():
        raise ApiUnavailable("api cooldown")
    if _API_DEAD[0] or _API_USED[0] >= _API_MAX:
        raise ApiUnavailable("api unavailable")
    if not _daily_check_inc():          # 当日预算用尽：停一整天，避免把 IP 打进长期风控
        api_cooldown_set(86400)
        raise ApiUnavailable("daily budget exceeded")
    if not _lt_session():
        raise ApiUnavailable("no session")
    _pace_api()
    _API_USED[0] += 1
    u = LT_BASE + path + "?" + urllib.parse.urlencode(params)
    headers = {
        "Referer": LT_BASE + "/leftTicket/init?linktypeid=dc",
        "X-Requested-With": "XMLHttpRequest", "Accept": "*/*"}
    if cookie:
        headers["Cookie"] = cookie      # 余票查询需要前端那套 _jc_save_* 查询上下文
    req = urllib.request.Request(u, headers=headers)
    try:
        # 12306 会偶发返回带 UTF-8 BOM 的 JSON（实测 queryG 出现），utf-8-sig 可兼容无 BOM 情况
        raw = _LT_OP.open(req, timeout=timeout).read().decode("utf-8-sig", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):        # 明确的限流状态码：立即冷却，别等错误页判据
            api_cooldown_set()
            raise ApiUnavailable("api blocked(%d)" % e.code)
        _api_backoff_up()
        raise
    except Exception:
        _api_backoff_up()               # 超时/断连：放大后续间隔
        raise
    if raw.lstrip().startswith("<"):      # 返回 HTML 而不是 JSON：已被风控拦住
        api_cooldown_set()
        raise ApiUnavailable("api blocked")
    j = json.loads(raw)
    _API_FAIL[0] = 0
    _api_backoff_down()                 # 连续成功缓慢回落到基础间隔
    return j

def _api_date():
    """12306 只开放约 15 天预售期；取明天。时刻表本身稳定，日期不影响车次编排"""
    return (datetime.date.today() + datetime.timedelta(days=1)).isoformat()

def _dur_hhmm(s):
    m = re.match(r"^(\d{1,2}):(\d{2})$", (s or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None

# --- 接口结果落盘缓存：时刻数据本身很稳定，没必要每次查询都联网 ---
_STS_TTL = 1 * 86400    # 区间车次：按天失效（临客/周末图会有微调）
_STOPS_TTL = 7 * 86400  # 车次经停：一周失效（调图才会变）
_LEGS_V = 2             # v2 起带 fno/tno/of/ot；旧 v1 仍可读，leg_actual 会退化为经停表匹配

def _cache_read(path, ttl):
    try:
        if path.exists() and time.time() - path.stat().st_mtime < ttl:
            return json.loads(path.read_text("utf-8"))
    except Exception:
        pass
    return None

def _cache_write(path, obj):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), "utf-8")
        os.replace(tmp, path)
    except Exception:
        pass

def _int0(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return 0

def api_sts_query(O, D):
    """12306 区间车次 → 与 sts_query 同构 [{train,frm,dep_min,to,dur,km}]
    返 [] = 该区间确实无车次；返 None = 接口不可用（需回退 HTML）

    注意（2026-10 实测）：leftTicket/queryG 返回的是「两端城市」之间的车次，
    行内 f[6]/f[7] 是列车始发/终到站，f[16]/f[17] 是本行实际匹配到的
    上/下车站序号。v2 缓存把 fno/tno/of/ot 一并落盘，供
    leg_actual() 用经停表还原真实上下车站，避免把「北京→上海」的 T109
    标成「北京南→上海虹桥」。"""
    _ck()
    ck = API_CACHE / ("legs_%s.json" % _hash64("%s|%s" % (O, D)))
    hit = _cache_read(ck, _STS_TTL)
    if isinstance(hit, dict):
        # 缓存里同时存了"车次→内部编号"，命中时一并恢复，
        # 否则本进程的 train_stops 拿不到 train_no, 只能回退 HTML。
        for k, v in (hit.get("tn") or {}).items():
            if v and k not in _TRAIN_NO:
                _TRAIN_NO[k] = v
        if hit.get("v") == _LEGS_V or "legs" in hit:
            # 旧版 v1 的 legs 没有 fno/tno/of/ot，leg_actual() 会退化为
            # 「按站名/城市在经停表里找上下车站」，仍能还原真实站，不必整批作废。
            return hit.get("legs") or []
    if isinstance(hit, list):
        # C++ 版写的是 [{t,n,d,u}]，转成内部结构并恢复内部编号
        conv = []
        for it in hit:
            if isinstance(it, dict) and "t" in it:
                if it.get("n") and it["t"] not in _TRAIN_NO:
                    _TRAIN_NO[it["t"]] = it["n"]
                conv.append({"train": it["t"], "frm": O, "to": D,
                             "dep_min": int(it.get("d", 0) or 0),
                             "dur": int(it.get("u", 0) or 0), "km": 0})
            elif isinstance(it, dict) and "train" in it:
                conv.append(it)
        return conv
    try:
        of, dt = tel(O), tel(D)
        if not (of and dt):
            return None
        j = _api("/leftTicket/queryG", {
            "leftTicketDTO.train_date": _api_date(),
            "leftTicketDTO.from_station": of,
            "leftTicketDTO.to_station": dt,
            "purpose_codes": "ADULT"})
        if not isinstance(j.get("data"), dict):
            raise RuntimeError("unexpected payload")   # 非正常结构：不落缓存
        rows = j["data"].get("result") or []
        out = []
        for raw in rows:
            f = urllib.parse.unquote(raw).split("|")
            if len(f) < 30:
                continue
            dep, dur = _mins(f[8]), _dur_hhmm(f[10])
            if dep is None or not dur:
                continue
            out.append({"train": f[3], "frm": O, "dep_min": dep, "to": D,
                        "dur": dur, "km": 0,
                        "fno": _int0(f[16]), "tno": _int0(f[17]),
                        "of": f[6] if len(f) > 6 else "",
                        "ot": f[7] if len(f) > 7 else ""})
            _TRAIN_NO[f[3]] = f[2]      # 顺手缓存内部编号，供 train_stops 用
        if out:
            # 学习索引：这两端确实有车可乘，记下来供以后当换乘点候选
            idx_note(O, city_of(D))
            idx_note(D, city_of(O))
        _cache_write(ck, {"v": _LEGS_V, "legs": out,
                          "tn": {l["train"]: _TRAIN_NO[l["train"]]
                                 for l in out if l["train"] in _TRAIN_NO}})
        return out
    except Cancelled:
        raise                       # 用户中断必须向上冒泡，不能被当成接口失败
    except ApiUnavailable:
        return None                 # 冷却/预算/会话：不是「连续失败」，不计入熔断
    except Exception:
        _API_FAIL[0] += 1
        if _API_FAIL[0] >= 12:
            _API_DEAD[0] = True     # 连续 12 次失败才判接口不可用（偶发拒绝属正常）
        return None

def api_train_stops(T):
    """12306 车次经停 → 与 train_stops 同构 [(站名,到达,开车,天数,km)]
    12306 不返回天数与里程：天数按"到达早于上一站发车即次日"推断，里程置 0"""
    _ck()
    tn = _TRAIN_NO.get(T) or _TRAIN_NO.get(T.split("/")[0])
    if not tn:
        return None                 # 没拿到内部编号：交给 HTML 版
    ck = API_CACHE / ("stops_%s.json" % _hash64(tn))
    hit = _cache_read(ck, _STOPS_TTL)
    if hit is not None:
        if hit and isinstance(hit[0], dict):
            # C++ 版写的是 [{"s":站名,"a":到达,"d":开车}]，补天数与里程
            out, day, prev = [], 1, None
            for it in hit:
                arr = it.get("a", -1)
                dep = it.get("d", -1)
                arr = None if arr is None or int(arr) < 0 else int(arr)
                dep = None if dep is None or int(dep) < 0 else int(dep)
                if prev is not None and arr is not None and arr < prev:
                    day += 1
                out.append((it.get("s", ""), arr, dep, day, 0))
                prev = dep if dep is not None else arr
            return out or None
        return [tuple(x) for x in hit]
    try:
        j = _api("/czxx/queryByTrainNo", {
            "train_no": tn, "from_station_telecode": "", "to_station_telecode": "",
            "depart_date": _api_date()})
        if not isinstance(j.get("data"), dict):
            raise RuntimeError("unexpected payload")   # 非正常结构：不落缓存
        rows = j["data"].get("data") or []
        if not rows:
            return None
        out, day, prev, last = [], 1, None, len(rows) - 1
        for i, s in enumerate(rows):
            name = (s.get("station_name") or "").strip()
            if not name:
                continue
            arr = _mins(s.get("arrive_time"))
            dep = _mins(s.get("start_time"))
            if i == 0:
                arr = None          # 始发站没有到达时刻
            if i == last:
                dep = None          # 终到站不能作为上车站（否则会凭空多出续乘边）
            if arr is None and dep is None:
                continue
            if prev is not None and arr is not None and arr < prev:
                day += 1            # 跨零点
            out.append((name, arr, dep, day, 0))
            prev = dep if dep is not None else arr
        if not out:
            return None
        if len(out) >= 2:
            # 学习索引：同一趟车上的站与"首站城市/末站城市"互通。
            # 支线小站正是靠这一条进入候选池的（如某趟 石家庄→上海 带出沿线各站）。
            c_head, c_tail = city_of(out[0][0]), city_of(out[-1][0])
            for x in out:
                idx_note(x[0], c_head)
                idx_note(x[0], c_tail)
            idx_note(out[0][0], c_tail)
            idx_note(out[-1][0], c_head)
        _cache_write(ck, out)
        return out
    except Cancelled:
        raise
    except ApiUnavailable:
        return None                 # 冷却/预算：不计入连续失败
    except Exception:
        _API_FAIL[0] += 1
        if _API_FAIL[0] >= 12:
            _API_DEAD[0] = True
        return None

# ---------- 城市级行 → 真实上下车站（2026-10 实测必要） ----------
# 12306 的 leftTicket/queryG 按「城市」返回：查 北京南→上海虹桥 也会带回
# T109（北京站 20:04 开）这类并不服务北京南的车。行内 fno/tno 是本行实际
# 匹配到的上/下车站序号，配合 queryByTrainNo 的经停表即可还原真实站名与时刻。
_RESOLVE_MAX = 180      # 一次查询里最多为「还原真实站」额外发多少次经停请求（缓存命中不计）

def _stops_cached(T):
    """该车次经停表是否已有新鲜缓存（有缓存就不占还原预算）。"""
    tn = _TRAIN_NO.get(T) or _TRAIN_NO.get(T.split("/")[0])
    if not tn:
        return False
    f = API_CACHE / ("stops_%s.json" % _hash64(tn))
    try:
        return f.exists() and time.time() - f.stat().st_mtime < _STOPS_TTL
    except OSError:
        return False

def _leg_stops(T, budget=None):
    """取车次经停表；缓存命中不占还原预算，未命中才扣一次。"""
    T = (T or "").split("/")[0]
    if not T:
        return None
    if not _stops_cached(T):
        if budget is not None:
            if budget[0] <= 0:
                return None
            budget[0] -= 1
    return api_train_stops(T)

def leg_actual(leg, budget=None):
    """把一条 12306 城市级边还原成 (真实上车站, 真实下车站, 发车分钟, 运行分钟)。

    返回 None 表示「无法确认」（没有 train_no、经停表取不到、站不在经停表里）。
    快速路径：如果列车始发站就是这条边的 frm、终到站就是这条边的 to，
    那它必然服务这两站，直接用码表判断即可，不耗接口。
    没有 fno/tno 的旧缓存 / HTML 边，退化为「按站名或城市在经停表里找上/下车站」：
      - 站名命中 → 用该站；
      - 站名没命中但同城有站 → 城市输入取同城第一个上车站 / 最后一个下车站；
      - 站名输入会因此还原成同城另一个站，随后 fix_routes 的首末站校验会把它剔除。
    """
    if leg.get("mode") == "air":
        return None
    frm, to = leg.get("frm"), leg.get("to")
    of, ot = leg.get("of") or "", leg.get("ot") or ""
    if of and ot and of == tel(frm) and ot == tel(to):
        return frm, to, leg.get("dep_min", 0), leg.get("dur", 0)
    T = leg.get("train") or ""
    st = _leg_stops(T, budget)
    if not st:
        return None
    fno, tno = leg.get("fno") or 0, leg.get("tno") or 0
    if fno and tno:
        if fno > len(st) or tno > len(st) or fno >= tno:
            return None
        i, j = fno - 1, tno - 1
    else:
        names = [x[0] for x in st]
        try:
            i = names.index(frm)
        except ValueError:
            i = next((k for k, x in enumerate(st) if city_of(x[0]) == city_of(frm)), None)
        try:
            j = names.index(to)
        except ValueError:
            j = next((k for k in range(len(st) - 1, -1, -1)
                      if city_of(st[k][0]) == city_of(to)), None)
        if i is None or j is None or i >= j:
            return None
    a, b = st[i], st[j]
    if a[2] is None or b[1] is None:
        return None
    dur = (b[3] - a[3]) * 1440 + b[1] - a[2]
    if dur <= 0:
        return None
    return a[0], b[0], a[2], dur

def api_state():
    """给界面显示：本次查询用了多少次接口、是否已降级"""
    return {"used": _API_USED[0], "max": _API_MAX, "degraded": _API_DEAD[0],
            "cached_train_no": len(_TRAIN_NO), "cooldown": api_cooldown_remain(),
            "backoff": round(_API_BACKOFF[0], 2), "daily": _daily_used(),
            "daily_max": _DAILY_MAX}

# ---------- 票价估算 ----------
# 12306 票价需逐段调 queryTicketPrice（每段 1 次请求），全量路线查询必然触发风控，
# 因此列表按「车型平均旅速 × 单价」估算最低席别票价：误差约 ±15%，实际以 12306 为准。
_PRICE_SPEED = {"G": 265, "D": 200, "C": 185, "Z": 120, "T": 105, "K": 90, "L": 80, "Y": 80}
_PRICE_UNIT = {"G": 0.45, "D": 0.30, "C": 0.34, "Z": 0.14, "T": 0.14, "K": 0.14, "L": 0.12, "Y": 0.12}
PRICE_NOTE = "按车型与运行时长估算(±15%)，实际票价以 12306 为准"

def estimate_leg_price(leg):
    """单段最低席别估算价(元)；航班段返回 None（机票无免登录票价数据）"""
    if leg.get("mode") == "air":
        return None
    t = (leg.get("train") or "")[:1].upper()
    km = max(1.0, float(leg.get("dur", 0) or 0)) / 60.0 * _PRICE_SPEED.get(t, 90)
    return int(round(km * _PRICE_UNIT.get(t, 0.13)))

def estimate_route_price(route):
    """整条路线估算价：(铁路段合计, 是否含航班)"""
    total, has_air = 0, False
    for leg in route:
        p = estimate_leg_price(leg)
        if p is None:
            has_air = True
        else:
            total += p
    return total, has_air

# ---------- 真实票价：12306 queryTicketPrice ----------
# 逐段 1 次请求，只在用户主动「查余票」时顺带获取并落盘缓存（30 天），
# 列表读到缓存就用真实价（¥553），读不到才退回估算（≈¥513）。
_PRICE_F = API_CACHE / "prices.json"
_PRICE_TTL = 30 * 86400
_PRICES = [None]
_SEAT_CODE = {"A": "优选一等座", "9": "商务座", "P": "特等座", "M": "一等座", "O": "二等座",
              "6": "高级软卧", "F": "动卧", "D": "动卧", "4": "软卧", "3": "硬卧",
              "2": "软座", "1": "硬座"}

def _price_val(raw):
    """12306 票价两种格式: '¥661.0'(元) 与 '23150'(角)。返回元或 None。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    has_yuan = s.startswith("¥")
    s = s.lstrip("¥").strip()
    try:
        v = float(s)
    except ValueError:
        return None
    if not has_yuan:
        v = v / 10.0        # 无 ¥ 前缀的数字以角为单位
    return v if v > 0 else None

def _prices():
    if _PRICES[0] is None:
        try:
            _PRICES[0] = json.loads(_PRICE_F.read_text("utf-8"))
        except Exception:
            _PRICES[0] = {}
    return _PRICES[0]

def _price_save():
    try:
        API_CACHE.mkdir(parents=True, exist_ok=True)
        tmp = _PRICE_F.with_name("prices.tmp")
        tmp.write_text(json.dumps(_PRICES[0], ensure_ascii=False), "utf-8")
        tmp.replace(_PRICE_F)          # 原子替换
    except Exception:
        pass

def cached_price(train, frm, to):
    """已缓存的真实最低票价 (元, 席别名)；只读缓存，不发请求"""
    try:
        e = _prices().get("%s|%s|%s" % ((train or "").split("/")[0], frm, to))
        if e and time.time() - float(e.get("ts", 0)) < _PRICE_TTL:
            return e.get("p"), e.get("seat")
    except Exception:
        pass
    return None, None

def fetch_price(train, date, frm, to, q=None):
    """查真实最低票价并缓存（1 次请求）。失败静默返回 (None, None)，不影响余票流程。"""
    T = (train or "").split("/")[0]
    p, seat = cached_price(T, frm, to)
    if p:
        return p, seat
    try:
        q = q if q is not None else lt_query(date, tel(frm), tel(to))
        row = (q or {}).get(T) or (q or {}).get(train)
        if not row:
            return None, None
        tn, fno, tno, st = row.get("tn"), row.get("fno"), row.get("tno"), row.get("st")
        if not (tn and fno and tno):
            return None, None
        j = _api("/leftTicket/queryTicketPrice", {
            "train_no": tn, "from_station_no": fno, "to_station_no": tno,
            "seat_types": st or "OM9", "train_date": date})
        d = (j.get("data") or {}) if isinstance(j, dict) else {}
        vals = []
        for code, price in d.items():
            name = _SEAT_CODE.get(code)
            v = _price_val(price)
            if name and v:
                vals.append((v, name))
        if not vals:
            return None, None
        v, name = min(vals)
        _prices()["%s|%s|%s" % (T, frm, to)] = {
            "p": int(round(v)), "seat": name, "ts": int(time.time())}
        _price_save()
        return int(round(v)), name
    except Cancelled:
        raise
    except Exception:
        return None, None

def route_price(route):
    """整条路线票价：(合计, 是否全部真实价, 是否含航班)
    铁路段优先用真实缓存价，缺失的用估算补齐；全部命中真实价时 exact=True。"""
    total, exact, has_air = 0, True, False
    for leg in route:
        if leg.get("mode") == "air":
            has_air = True
            continue
        p, _ = cached_price(leg.get("train", ""), leg.get("frm", ""), leg.get("to", ""))
        if p:
            total += p
        else:
            exact = False
            total += estimate_leg_price(leg) or 0
    return total, exact, has_air

def fmt_price(route):
    """列表用短文本：真实价 '¥553'；估算 '≈¥513'；含航班加 '+机票'；纯航班 '机票另询'"""
    total, exact, air = route_price(route)
    if total == 0 and air:
        return "机票另询"
    return (("¥%d" if exact else "≈¥%d") % total) + ("+机票" if air else "")

# ---------- 对外统一入口：API 优先；网页数据源默认关闭 ----------
# 火车票网的时刻/经停数据实测陈旧且有误（例：把 G572 标成"黄冈东始发"，
# 实际该车不经过湖北），被当作兜底会产出"能在黄冈上车"这类错误路线。
# 因此默认只信 12306 接口与本地缓存：宁可覆盖面小，也不给错数据。
# 需要更广覆盖时可在设置里打开网页兜底。
_HTML_FALLBACK = [False]

def set_html_fallback(on):
    _HTML_FALLBACK[0] = bool(on)

def html_fallback_on():
    return _HTML_FALLBACK[0]

def sts_query(O, D, req):
    r = api_sts_query(O, D)
    if r is not None:
        return r
    return _html_sts_query(O, D, req) if _HTML_FALLBACK[0] else []

def train_stops(T, req):
    r = api_train_stops(T)
    if r is not None:
        return r
    return _html_train_stops(T, req) if _HTML_FALLBACK[0] else []

def station_trains(S, req):
    """车站全部经停车次：12306 无对应接口，仅网页兜底开启时可用"""
    return _html_station_trains(S, req) if _HTML_FALLBACK[0] else []

_LTED, _LT_INIT = {}, [False]
def _esc(s):
    return "".join(c if ord(c) < 128 else "%%u%04X" % ord(c) for c in s)

_TEL_REV = [None]

def _tel_name(code):
    """电报码 → 站名（首次调用时从码表反向构建，之后复用）"""
    if _TEL_REV[0] is None:
        try:
            _TEL_REV[0] = {v: k for k, v in codes()["tel"].items()}
        except Exception:
            _TEL_REV[0] = {}
    return _TEL_REV[0].get(code, "")

def lt_query(date, ftel, ttel):
    """12306余票: {车次: {seats:{席别:值}, dep,arr,lishi,canWebBuy}}
    走统一 _api 通道（会话/抖动节流/冷却/每日预算全部生效）。
    注意: 返回行里的 f[6]/f[7] 是列车始发/终到站，与查询区间不一定相同；
    queryG 本身已按区间筛过车次，不能再用车站码做二次过滤
    —— 旧实现正是因此恒返回空（中途区间全部被滤掉），余票一直是 "无返回"。"""
    if not (ftel and ttel):
        return {}
    key = (date, ftel, ttel)
    if key in _LTED:
        return _LTED[key]
    EVENT({"phase": "msg", "msg": f"12306余票 {ftel}→{ttel}"})
    out = {}
    # 12306 余票接口带上前端写过的查询上下文 Cookie（_jc_save_*），缺失时更容易被风控
    ck = (f"_jc_save_fromDate={date}; _jc_save_toDate={date}; "
          f"_jc_save_fromStation={urllib.parse.quote(_tel_name(ftel))}%2C{ftel}; "
          f"_jc_save_toStation={urllib.parse.quote(_tel_name(ttel))}%2C{ttel}; _jc_save_wfdc_flag=dc")
    try:
        j = _api("/leftTicket/queryG", {
            "leftTicketDTO.train_date": date,
            "leftTicketDTO.from_station": ftel,
            "leftTicketDTO.to_station": ttel,
            "purpose_codes": "ADULT"}, cookie=ck)
    except Cancelled:
        raise                           # 用户中断必须穿透，不能被当成"无返回"
    except Exception:
        return out                      # 失败不缓存：下次查询重试
    for raw in (j.get("data") or {}).get("result") or []:
        f = urllib.parse.unquote(raw).split("|")
        if len(f) < 30:
            continue
        seats = {}
        # 字段位置按 12306 leftTicket 返回的 "|" 分隔序；2026-10 实测核对：
        # 高铁 G 车 26=无座 / 30=二等座 / 31=一等座 / 32=商务座；普速 Z 车 28=硬卧 / 29=硬座
        for idx, name in ((20, "优选一等座"), (21, "高级软卧"), (23, "软卧/一等卧"), (24, "软座"), (25, "特等座"),
                          (26, "无座"), (28, "硬卧/二等卧"), (29, "硬座"), (30, "二等座"),
                          (31, "一等座"), (32, "商务座"), (33, "动卧")):
            if idx < len(f) and f[idx] not in ("", "--"):
                seats[name] = f[idx]
        out[f[3]] = {"seats": seats, "dep": f[8], "arr": f[9], "lishi": f[10],
                     "canWebBuy": f[11] if len(f) > 11 else "",
                     # 票价接口所需：内部编号 / 上车站序 / 下车站序 / 席别串
                     "tn": f[2] if len(f) > 2 else "",
                     "fno": f[16] if len(f) > 16 else "",
                     "tno": f[17] if len(f) > 17 else "",
                     "st": f[35] if len(f) > 35 else ""}
    if out:                             # 真无车也每次重试，避免把偶发失败缓存成"无票"
        if len(_LTED) >= 500:           # 简单上限: 长时间运行不至于无界增长
            _LTED.clear()
        _LTED[key] = out
    return out

def _avail(v):
    return v == "有" or (v.isdigit() and int(v) > 0)

def _row_seats(q, train):
    for code in [train] + train.split("/"):
        row = q.get(code)
        if row:
            seats = {k: v for k, v in row["seats"].items() if _avail(v)}
            if seats:
                return seats
    return None

def check_leg(date, leg, with_price=False):
    """单段余票回退链: 本段直购 → 买长乘短(前一站→后一站) → 同车分段购票(同一车次拆两张)
    返回结构里 strategy 标记实际采用的策略:
      direct=本段直购 / buy_long=买长乘短 / split=同车分段 / air=航班 / ""=无票
    buy=需要购买的区间，ride=实际乘坐的区间（买长乘短时两者不同，必须明确告诉用户）
    with_price=True 时顺带查询并缓存该段真实票价（用户主动查余票时用，每段 +1 次请求）。"""
    q = lt_query(date, tel(leg["frm"]), tel(leg["to"]))
    if q == {}:
        cd = api_cooldown_remain()
        if cd:
            return {"ok": False, "seats": {}, "buy": "", "strategy": "",
                    "note": f"接口限流冷却中(还剩 {cd} 秒)，冷却结束会自动恢复；可稍后再查这条路线"}
        return {"ok": False, "seats": {}, "buy": "", "strategy": "",
                "note": "余票数据源无返回(可能限流或该区间无车次), 请稍后重查"}
    seats = _row_seats(q, leg["train"])
    if seats:
        if with_price:
            try:
                fetch_price(leg["train"], date, leg["frm"], leg["to"], q)
            except Cancelled:
                raise
            except Exception:
                pass
        return {"ok": True, "seats": seats, "buy": f"{leg['frm']}→{leg['to']}", "strategy": "direct",
                "ride": f"{leg['frm']}→{leg['to']}", "note": ""}
    T = leg["train"].split("/")[0]
    stops = train_stops(T, lambda u, m: fetch(u)) if tel(leg["frm"]) and tel(leg["to"]) else []
    idx = {s[0]: k for k, s in enumerate(stops)}
    i, j = idx.get(leg["frm"]), idx.get(leg["to"])
    if i is not None and j is not None and i < j:
        # ① 买长乘短: 买前一站→后一站
        if i > 0 and j < len(stops) - 1:
            bf, bt = stops[i - 1][0], stops[j + 1][0]
            if tel(bf) and tel(bt):
                s2 = _row_seats(lt_query(date, tel(bf), tel(bt)), leg["train"])
                if s2:
                    return {"ok": True, "seats": s2, "buy": f"{bf}→{bt}", "strategy": "buy_long",
                            "ride": f"{leg['frm']}→{leg['to']}",
                            "note": f"本段无票, 买长乘短: 购买 {bf}→{bt} 票, 乘坐本段"}
        # ② 同车换乘: 同一车次拆成两张票(中途站下车不出站/或原座续乘), 等待0分
        if j - i >= 2:
            for midk in ((i + j) // 2, (i + j + 1) // 2):
                if not (i < midk < j):
                    continue
                mid = stops[midk][0]
                if not tel(mid):
                    continue
                s1 = _row_seats(lt_query(date, tel(leg["frm"]), tel(mid)), leg["train"])
                s2 = _row_seats(lt_query(date, tel(mid), tel(leg["to"])), leg["train"])
                if s1 and s2:
                    return {"ok": True, "seats": s1, "buy": f"{leg['frm']}→{mid} + {mid}→{leg['to']}",
                            "strategy": "split", "ride": f"{leg['frm']}→{leg['to']}",
                            "note": f"本段无票, 同车分段购票: 同乘{T}拆买 {leg['frm']}→{mid} 与 {mid}→{leg['to']} 两张票(共2张)"}
    return {"ok": False, "seats": {}, "buy": "", "strategy": "",
            "note": "无票/未开售(12306列表未含该车, 可尝试候补)"}

def check_route(route, date, with_price=False):
    infos = []
    for k, leg in enumerate(route):
        _ck()
        if leg.get("mode") == "air":
            info = {"ok": True, "seats": {}, "buy": f"{leg['dep_airports']}→{leg['arr_airports']} 当日航班自选",
                    "strategy": "air", "ride": f"{leg['frm']}→{leg['to']}",
                    "note": f"直飞航线存在(每日多班), 飞行约{leg['dur'] // 60}小时{leg['dur'] % 60:02d}分; 当日具体航班/票价请在购票平台确认(免登录数据无座位级余票)"}
        else:
            EVENT({"phase": "msg", "msg": f"查余票: 第{k + 1}段 {leg['train']} {leg['frm']}→{leg['to']}"})
            info = check_leg(date, leg, with_price)
        info["leg"] = leg
        infos.append(info)
        if not info["ok"]:
            break
    return {"ok": all(i["ok"] for i in infos), "legs": infos,
            "fail": None if all(i["ok"] for i in infos) else len(infos) - 1}

# ---------- 地图: 同城跨站换乘的真实通行时间 ----------
_GEOF = DATA / "schedule" / "geo.json"
_GEO = [None]
_GEO_MISS = set()   # 本轮定位失败的车站：同一轮不再反复等 15 秒超时
_UA_MAP = "scrape_min-rail-planner/1.0 (station transfer time check)"

def _geo():
    if _GEO[0] is None:
        try:
            _GEO[0] = json.loads(_GEOF.read_text("utf-8"))
        except Exception:
            _GEO[0] = {}
    return _GEO[0]

def geocode(S):
    """Photon(komoot OSM地理编码, 免登录)定位车站坐标, 结果永久缓存; 失败返回None"""
    if S in _GEO_MISS:      # 本轮已失败过：直接回退，不再逐条等 15 秒
        return None
    g = _geo()
    if S in g:
        return g[S]
    for q in (f"{S}站", S):
        try:
            _pace_lt()
            EVENT({"phase": "msg", "msg": f"地图定位: {q}"})
            u = "https://photon.komoot.io/api/?" + urllib.parse.urlencode({"q": q, "limit": 1})
            j = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": _UA_MAP}), timeout=15).read().decode("utf-8"))
            f = (j.get("features") or [{}])[0]
            co = (f.get("geometry") or {}).get("coordinates")
            if co and len(co) >= 2:
                g[S] = f"{co[1]},{co[0]}"  # 存 lat,lon
                _GEOF.parent.mkdir(parents=True, exist_ok=True)
                tmp = _GEOF.with_name("geo.json.tmp")
                tmp.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
                os.replace(tmp, _GEOF)
                return g[S]
        except Exception:
            pass
    _GEO_MISS.add(S)
    return None

def map_travel_min(A, B):
    """两车站间最快通行时间(分钟); 缺坐标/失败返回None"""
    return map_travel_coord(geocode(A), geocode(B))

_MTC = {}
# OSRM 结果落盘缓存（与 C++ 版的 transit_cache.csv 对等）：
# 站↔机场的通行时间很稳定，没必要每次查询都联网重算
_TRANSIT_F = DATA / "schedule" / "transit.json"
_TRANSIT = [None]

def _transit():
    if _TRANSIT[0] is None:
        try:
            _TRANSIT[0] = json.loads(_TRANSIT_F.read_text("utf-8"))
        except Exception:
            _TRANSIT[0] = {}
    return _TRANSIT[0]

def _coord(pt):
    """坐标统一成 "lat,lon" 字符串：机场经纬度是元组，geocode 返回字符串"""
    if isinstance(pt, (tuple, list)) and len(pt) >= 2:
        return "%s,%s" % (pt[0], pt[1])
    return pt if isinstance(pt, str) and "," in pt else None

def map_travel_coord(pa, pb):
    """坐标对的最快通行时间(分钟, OSRM); 内存+磁盘双缓存; 缺坐标返回None"""
    pa, pb = _coord(pa), _coord(pb)
    if not pa or not pb:
        return None
    key = (pa, pb)
    if key in _MTC:
        return _MTC[key]
    skey = pa + "|" + pb
    disk = _transit()
    if skey in disk:                      # 磁盘命中：直接复用，不再联网
        _MTC[key] = disk[skey]
        return disk[skey]
    out = None
    try:
        _pace_lt()
        EVENT({"phase": "msg", "msg": "地图通行(坐标)"})
        u = (f"https://router.project-osrm.org/route/v1/driving/"
             f"{pa.split(',')[1]},{pa.split(',')[0]};{pb.split(',')[1]},{pb.split(',')[0]}?overview=false")
        j = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": _UA_MAP}), timeout=30).read().decode("utf-8"))
        if j.get("routes"):
            out = max(int(j["routes"][0]["duration"] // 60) + 1, 8)
    except Exception:
        pass
    if out is not None:                   # 只缓存成功结果，失败下次还能重试
        disk[skey] = out
        try:
            _TRANSIT_F.parent.mkdir(parents=True, exist_ok=True)
            _TRANSIT_F.write_text(json.dumps(disk, ensure_ascii=False), "utf-8")
        except OSError:
            pass
    if len(_MTC) >= 500:    # 简单上限: 同上
        _MTC.clear()
    _MTC[key] = out
    return out

def transfer_type(la, lb):
    """相邻两段间换乘类型: same_train(同车分段) / same_station / same_city / air_link(含航段) / other"""
    if la.get("mode") == "air" or lb.get("mode") == "air":
        return "air_link", 0
    if la["train"].split("/")[0] == lb["train"].split("/")[0]:
        return "same_train", 0
    if la["to"] == lb["frm"]:
        return "same_station", station_buf(la.get("train"), lb.get("train"))
    if city_of(la["to"]) == city_of(lb["frm"]):
        return "same_city", FALLBACK_CITY_MIN
    return "other", None

def check_transfer_map(routes, deadline_s=90):
    """列出路线前用地图校验同城跨站换乘: 间隔 < 最快通行+进站余量 的路线剔除
       返回 (保留路线列表, 剔除数, {保留索引: [每处换乘的说明]})
       deadline_s 后不再查询地图，剩余路线原样保留（避免定位服务被墙时卡几分钟）。"""
    kept, dropped, notes = [], 0, {}
    t0 = time.perf_counter()
    for idx, r in enumerate(routes):
        _ck()                       # 地图查询可能很慢，至少要能中断
        if time.perf_counter() - t0 > deadline_s:
            for rr in routes[idx:]:
                kept.append(rr)
                notes[len(kept) - 1] = ["地图校验超时，剩余路线未核对同城换乘"]
            break
        ok, note = True, []
        for k in range(len(r) - 1):
            typ, _ = transfer_type(r[k], r[k + 1])
            gap = r[k + 1]["dep"] - r[k]["arr"]
            if r[k].get("mode") == "air" or r[k + 1].get("mode") == "air":
                note.append(r[k + 1].get("xfer_note") or "空铁联运换乘(已按地图通行时间+安检余量校验)")
                continue
            if typ == "same_train":
                note.append("同车换乘(同车次分段购票, 等待0分)")
            elif typ == "same_station":
                note.append(f"同站换乘 等待{gap // 60}小时{gap % 60:02d}分")
            elif typ == "same_city":
                A, B = r[k]["to"], r[k + 1]["frm"]
                t = map_travel_min(A, B)
                base = t if t is not None else FALLBACK_CITY_MIN
                need = base + STATION_MARGIN
                src = "地图最快" if t is not None else "默认"
                if gap < need:
                    ok = False
                    note.append(f"同城换乘 {A}→{B}: 间隔{gap}分 < {src}通行{base}分+进站余量{STATION_MARGIN}分 ✗ 剔除")
                    break
                note.append(f"同城换乘 {A}→{B}: {src}通行{base}分+进站余量{STATION_MARGIN}分, 间隔{gap // 60}小时{gap % 60:02d}分 ✓")
            else:
                note.append(f"换乘 等待{gap // 60}小时{gap % 60:02d}分")
        if ok:
            kept.append(r)
            notes[len(kept) - 1] = note
        else:
            dropped += 1
    return kept, dropped, notes

# ---------- 飞机航线: 机场参考(AeroView) + 航线库(OpenFlights) ----------
AIRPORT_F = DATA / "schedule" / "airports.json"
ROUTES_F = DATA / "schedule" / "route_pairs.json"
_AIR = [None]

def _haversine_km(a, b):
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (a[0], a[1], b[0], b[1]))
    return 6371 * 2 * asin(sqrt(sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2))

def airports(max_age_days=30):
    """中国主要机场: {code: {name, city, lat, lng}}, 来自 AeroView(翻页拉全), 磁盘缓存

    旧实现只要抓到第一页（20 条）就落盘，之后文件非空就永不刷新，
    机场表只剩 17 个城市，空铁联运覆盖被永久截断。现在：
      - 只有所有页都成功（complete）才覆盖磁盘；
      - 超过 max_age_days 自动重抓；
      - 抓不全时沿用旧数据，不破坏。
    """
    if _AIR[0] is not None:
        return _AIR[0]
    old = {}
    try:
        old = json.loads(AIRPORT_F.read_text("utf-8-sig"))
    except Exception:
        old = {}
    try:
        fresh = (time.time() - AIRPORT_F.stat().st_mtime) < max_age_days * 86400
    except OSError:
        fresh = False
    if old and fresh:
        _AIR[0] = old
        return _AIR[0]
    items, complete, total = {}, True, None
    for page in range(1, 9):
        try:
            _pace_lt()
            u = f"https://aeroview.variflight.com/api/v1/airports?page={page}&pageSize=20"
            j = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers={"Accept": "application/json", "User-Agent": UA}), timeout=30).read().decode("utf-8"))
            its = (j.get("items") or [])
            total = j.get("total") or total
            for a in its:
                if a.get("country") == "中国" and a.get("code"):
                    items[a["code"]] = {"name": a.get("name", ""), "city": a.get("city", ""),
                                        "lat": a.get("lat"), "lng": a.get("lng")}
            print(f"    [airports page{page}] items={len(its)} total={total}")
            if total and page * 20 >= total:
                break
        except Exception as e:
            complete = False
            print(f"    [airports page{page}] FAIL {type(e).__name__} {str(e)[:90]}")
    if items and complete:
        try:
            AIRPORT_F.parent.mkdir(parents=True, exist_ok=True)
            tmp = AIRPORT_F.with_name("airports.json.tmp")
            tmp.write_text(json.dumps(items, ensure_ascii=False), "utf-8")
            os.replace(tmp, AIRPORT_F)
        except OSError:
            pass
        _AIR[0] = items
    else:
        _AIR[0] = old or items      # 抓不全：沿用旧数据（或本次的部分数据，不落盘）
    return _AIR[0]

def airports_of_city(city):
    return {c: v for c, v in airports().items() if v["city"] == city}

def route_pairs():
    """OpenFlights 航线库: {"PEK-SHA", ...} 直飞航线对集合, 磁盘缓存; 多源下载(raw被墙→jsdelivr→github api)"""
    if not ROUTES_F.exists():
        pairs = set()
        raw = b""
        for u in ("https://cdn.jsdelivr.net/gh/jpatokal/openflights@master/data/routes.dat",
                  "https://raw.githubusercontent.com/jpatokal/openflights/master/data/routes.dat"):
            try:
                _pace_lt()
                raw = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=120).read().decode("utf-8", "replace")
                if "AER" in raw[:200]:
                    break
            except Exception:
                raw = b""
        for line in raw.splitlines():
            fs = line.split(",")
            if len(fs) >= 5 and len(fs[2]) == 3 and len(fs[4]) == 3 and fs[2] != "\\N" and fs[4] != "\\N":
                pairs.add(f"{fs[2]}-{fs[4]}")
        if pairs:
            ROUTES_F.parent.mkdir(parents=True, exist_ok=True)
            ROUTES_F.write_text(json.dumps(sorted(pairs)), "utf-8")
        else:
            return set()
    return set(json.loads(ROUTES_F.read_text("utf-8")))

def flight_edges(cityA, cityB, O_station=None, D_station=None):
    """两城市间的可行航段: [{mode:'air', frm, to, dep_airports, arr_airports, dur, km}] (含车站→机场通行时间)"""
    if cityA == cityB:
        return []
    pa, pb = route_pairs(), airports()
    out = []
    for ca, va in airports_of_city(cityA).items():
        for cb, vb in airports_of_city(cityB).items():
            if f"{ca}-{cb}" in pa or f"{cb}-{ca}" in pa:
                km = int(_haversine_km((va["lat"], va["lng"]), (vb["lat"], vb["lng"])))
                dur = 40 + int(km / 13) + 15  # 滑行+巡航≈780km/h+进近
                access_dep, access_arr, xfer_note = 0, 0, ""
                if O_station:
                    t = map_travel_coord(geocode(O_station), (va["lat"], va["lng"]))
                    access_dep = (t or 50) + 90  # 赶飞机: 通行+安检值机余量
                    xfer_note = f"空铁联运: {O_station}→{va['name']} 地图通行{t or 50}分+值机安检余量90分"
                if D_station:
                    t = map_travel_coord((vb["lat"], vb["lng"]), geocode(D_station))
                    access_arr = (t or 50) + 45  # 下机出站→赶火车
                out.append({"mode": "air", "train": f"✈{ca}-{cb}", "frm": f"{cityA}({va['name']})",
                            "to": f"{cityB}({vb['name']})", "dep_airports": ca, "arr_airports": cb,
                            "dur": dur, "km": km, "access_dep": access_dep, "access_arr": access_arr,
                            "xfer_note": xfer_note})
    return out

# ---------- 路线枚举 ----------
# ---------- 换乘点候选池：从数据里找，而不是写死 ----------
_CITY_STS = [None]

def city_stations(city):
    """城市 → 该城市全部车站（反查电报码表，只建一次）"""
    if _CITY_STS[0] is None:
        rev = {}
        for st, c in codes()["city"].items():
            rev.setdefault(c, []).append(st)
        _CITY_STS[0] = rev
    return _CITY_STS[0].get(city, [])

def hub_candidates(O_sts, D_sts, corridor, O_city, D_city):
    """四层候选池 → [(站, 来源)]。只留电报码表里有码的站。
    注意: 目的城市的其它车站不能预排除——它们是"终到异站"的合法换乘点
    (如 苏州→上海西 换 上海虹桥), 预排除会让 L4 永远轮空(死代码)。"""
    seen = set(O_sts) | set(D_sts) | set(city_stations(O_city))
    out = []

    def put(st, tag):
        if st and st not in seen and tel(st):
            seen.add(st)
            out.append((st, tag))

    # L2 大枢纽：跨线换乘的种子，冷启动靠它。
    # 枢纽多于单次预算时按 ring 轮转（偏移记在索引里），几次运行就能全部覆盖并落缓存。
    off = int(_idx().get("hub_off", 0) or 0) % len(HUBS)
    if HUB_L2_MAX < len(HUBS):
        _idx()["hub_off"] = (off + HUB_L2_MAX) % len(HUBS)
        _IDX_DIRTY[0] = True
    for h in (HUBS[off:] + HUBS[:off])[:HUB_L2_MAX]:
        put(h, "枢纽")
    for st in corridor:                      # L1 走廊站：直达车次经停，零额外请求
        put(st, "走廊")
    scored = []                              # L3 学习索引：与出发、目的城市都连通过的站
    for st, cc in _idx()["st"].items():
        if st in seen:
            continue
        a = max(cc.get(O_city, 0), cc.get(city_of(O_sts[0]), 0))
        b = max(cc.get(D_city, 0), cc.get(city_of(D_sts[0]), 0))
        if a and b:
            scored.append((a * b, st))
    scored.sort(reverse=True)
    for _, st in scored[:HUB_L3_MAX]:
        put(st, "索引")
    n4 = 0                                   # L4 目的城市其它车站（终到异站/同城换点），截前6个控请求量
    for st in sorted(city_stations(D_city)):
        if n4 >= 6:
            break
        if st in seen or not tel(st):
            continue
        seen.add(st)
        out.append((st, "同城"))
        n4 += 1
    return out

def probe_transfers(O_cands, D_cands, cands, add, max_cands=80, deadline_s=120):
    """对候选池做 (出发站→H)+(H→目的站) 显式配对。
    先查 H→D：为空说明 H 与目的地不通，直接丢弃，省掉 O→H 那次请求。

    城市输入会展开成多个车站（北京 → 北京/北京南/北京西…）。这里对两端各试前
    两个站：输入"北京"时 set 排序会先取到"北京"站，而多数车次其实在"北京南"，
    只试第一个会误判成"没有首段"。

    max_cands / deadline_s 给候选探测封顶：走廊站可能上百个，不封顶会一次查询
    耗尽接口预算（且 HTML 兜底关闭时 make_req 的 deadline 根本管不到 API 路径）。"""
    ok, stat = [], {}
    t0 = time.perf_counter()
    for H, tag in cands[:max_cands]:
        _ck()
        if time.perf_counter() - t0 > deadline_s:
            stat["·探测截止"] = stat.get("·探测截止", 0) + 1
            break
        B, Dused = [], None
        for d in D_cands:
            B = api_sts_query(H, d) or []
            if B:
                Dused = d
                break
        if not B:
            stat[tag + "·不通"] = stat.get(tag + "·不通", 0) + 1
            continue
        A, Oused = [], None
        for o in O_cands:
            A = api_sts_query(o, H) or []
            if A:
                Oused = o
                break
        if not A:
            stat[tag + "·无首段"] = stat.get(tag + "·无首段", 0) + 1
            continue
        cnt = 0
        for a in A:
            arrA = a["dep_min"] + a["dur"]
            for b in B:
                if a["train"] == b["train"]:
                    continue
                delta = (b["dep_min"] - arrA % 1440 + 1440) % 1440
                buf = station_buf(a["train"], b["train"])   # 同站换乘的最短间隔
                if delta < buf:                 # 间隔不够 → 只能赶次日同车次
                    delta += 1440
                if delta > MAX_WAIT:
                    continue
                dep2 = arrA + delta
                add([dict(a, to=H, dep=a["dep_min"], arr=arrA),
                     dict(b, to=Dused, dep=dep2, arr=dep2 + b["dur"])])
                cnt += 1
                if cnt >= HUB_LEG_MAX:
                    break
            if cnt >= HUB_LEG_MAX:
                break
        if cnt:
            ok.append((H, Oused, A, B))
            stat[tag] = stat.get(tag, 0) + 1
    return ok, stat

def probe_branch_stops(D_cands, hubs, add, tried_sts):
    """经停回溯：把"出发站→H"那几趟车的经停站当成新换乘点。
    O→S 由这趟车自己证明（乘它到 S 下车），只差补一次 S→D 查询。
    这是绕开"接口没有按车站反查车次"的唯一办法：
    支线上没被任何候选池覆盖的地级市站，只要它出现在某趟从出发站开出的车次里，
    就会被抓进来 —— 而那趟车恰恰不会出现在 O→D 的查询结果中。"""
    added, tried = 0, 0
    for H, Oused, A, _B in hubs[:3]:
        for a in A[:2]:
            if tried >= HUB_BRANCH_MAX:
                return added
            if a["train"].split("/")[0] not in _TRAIN_NO:
                continue                        # 没有内部编号就拿不到经停表
            stops = api_train_stops(a["train"]) or []
            if len(stops) < 3:
                continue
            for x in stops[2:]:                 # 前两站离出发地太近，换了没意义
                if tried >= HUB_BRANCH_MAX:
                    return added
                S, arr, dep, day = x[0], x[1], x[2], x[3]
                if not S or S in tried_sts or not tel(S) or dep is None:
                    continue
                tried_sts.add(S)
                tried += 1
                legs, Dused = [], None
                for d in D_cands:           # 目的地是城市时各站都试一遍, "厦门北"不通还有"厦门"
                    legs = api_sts_query(S, d) or []
                    if legs:
                        Dused = d
                        break
                if not legs:
                    continue
                dep_s = (day - 1) * 1440 + dep   # api_train_stops 的天数从 1 起
                arr_s = (day - 1) * 1440 + (arr if arr is not None else dep)
                cnt = 0
                for b in legs:
                    if b["train"] == a["train"]:
                        continue
                    delta = (b["dep_min"] - dep_s % 1440 + 1440) % 1440
                    if delta < station_buf(a["train"], b["train"]):
                        delta += 1440
                    if delta > MAX_WAIT:
                        continue
                    dep2 = dep_s + delta
                    add([dict(a, to=S, dep=a["dep_min"], arr=arr_s),
                         dict(b, to=Dused, dep=dep2, arr=dep2 + b["dur"])])
                    cnt += 1
                    added += 1
                    if cnt >= 2:
                        break
    return added

def _fair_limit(routes, cap=MAX_ROUTES):
    """按换乘段数轮流取样，避免「直达路线太多把换乘路线挤出列表」。

    原来直接 routes[:MAX_ROUTES]，而排序键第一维是换乘段数：只要直达路线
    超过 120 条，用户就算把换乘上限开大也一条换乘方案都看不到。
    """
    groups = {}
    for r in routes:
        groups.setdefault(len(r), []).append(r)
    for k in groups:
        groups[k].sort(key=lambda r: r[-1]["arr"] - r[0]["dep"])
    keys = sorted(groups)
    idx = {k: 0 for k in keys}
    out = []
    while len(out) < cap:
        moved = False
        for k in keys:
            i = idx[k]
            if i < len(groups[k]):
                out.append(groups[k][i])
                idx[k] = i + 1
                moved = True
                if len(out) >= cap:
                    break
        if not moved:
            break
    out.sort(key=lambda r: (len(r), r[-1]["arr"] - r[0]["dep"]))
    return out

def search_routes(O, D, min_x=0, max_x=8, budget=120, on_fetch=None, deadline_s=420):
    """枚举 O→D 路线(换乘次数限制 [min_x, max_x]); O/D 支持车站名或城市名(城市=接受全部车站)"""
    req, n = make_req(budget, on_fetch, deadline_s)
    _HTML_FAIL[0] = 0
    _HTML_DEAD[0] = False   # 每次查询重新给兜底路径一次机会
    _ST_LEGS.clear()
    api_begin_query()       # 本次查询的接口预算/熔断状态，不能带到下一次查询
    O_sts, O_city = resolve(O)
    D_sts, D_city = resolve(D)
    if not O_sts or not D_sts:
        return []
    core = O_city[:-1] if O_city.endswith("市") else O_city
    O_sts = sorted(set(O_sts), key=lambda s: (0 if s.startswith(core) else 1, len(s), s))
    coreD = D_city[:-1] if D_city.endswith("市") else D_city
    D_sts = sorted(set(D_sts), key=lambda s: (0 if s.startswith(coreD) else 1, len(s), s))
    O_expanded = O_sts[:12]  # 城市车站过多(直辖市含远郊)时, 车次展开优先城区主站; 直达/收口仍按城市覆盖全部车站
    O_q, D_q = O_sts[0], D_sts[0]   # 区间查询用主站: 原始输入可能是"北京市"这类带后缀写法, 电报码表里没有
    routes, seen = [], set()
    stops_seen = set(O_sts) | set(D_sts)
    visited_boards = set()

    def add(legs):
        key = tuple((l["train"], l["frm"], l["to"]) for l in legs)
        if key not in seen:
            seen.add(key)
            routes.append(legs)

    def in_time(dep_min, arr_prev, buf):
        """返回最早满足 arr_prev+buf ≤ dep ≤ arr_prev+buf+MAX_WAIT 的绝对出发时刻, 无解None"""
        k = 0
        while True:
            t = dep_min + k * 1440
            if t > arr_prev + buf + MAX_WAIT:
                return None
            if t >= arr_prev + buf:
                return t
            k += 1

    def close_to_D(S, arr_prev, path, used, buf):
        _ck()
        prev_train = path[-1]["train"] if path else None
        legs = sts_query(S, D_q, req)
        _ST_LEGS[S] = legs          # 缓存下来，expand 在站点不可用时复用
        for leg in legs:
            dep = in_time(leg["dep_min"], arr_prev, station_buf(prev_train, leg["train"]))
            if dep is not None and leg["train"].split("/")[0] not in used:
                add(path + [dict(leg, dep=dep, arr=dep + leg["dur"])])

    def expand(S, arr_prev, path, used, depth):
        if depth > max_x:
            return
        _ck()
        close_to_D(S, arr_prev, path, used, SAME_STATION_BUF)
        if depth >= max_x:
            return
        path_sts = {l["frm"] for l in path} | {l["to"] for l in path}
        board = [(S, SAME_STATION_BUF, True)]  # (上车站, 默认间隔, 是否同站)
        for B in sorted({x for x in stops_seen if city_of(x) == city_of(S) and x != S and x not in path_sts})[:2]:
            board.append((B, SAME_CITY_BUF, False))  # 同城跨站换乘(如北京南→北京西)
        prev_train = path[-1]["train"] if path else None
        for B, buf, same in board:
            cands = station_trains(B, req)
            if not cands:
                # 火车票网不可用（限流/熔断）：用 12306 区间车次兜底。
                # 语义差别：这里只有"最终能到目的城市"的车次，不含全部经停车次，
                # 够覆盖"沿目的地方向换乘"，但会漏掉"绕到别的方向再折回"的冷门组合。
                if B not in _ST_LEGS:
                    _ST_LEGS[B] = api_sts_query(B, D_q) or []
                    if on_fetch:
                        on_fetch(_API_USED[0], f"接口:车站展开 {B}")
                cands = [(l["train"], l["dep_min"], l["to"]) for l in _ST_LEGS[B]]
            for T, depB, _ in sorted(cands, key=lambda x: _train_sort(x, D_city)):
                tkey = (B, T.split("/")[0])
                dep_abs = in_time(depB, arr_prev, station_buf(prev_train, T) if same else buf)
                if dep_abs is None or tkey in visited_boards or T.split("/")[0] in used:
                    continue
                visited_boards.add(tkey)
                stops = train_stops(T, req)
                for x in stops:
                    stops_seen.add(x[0])
                i = next((k for k, x in enumerate(stops) if x[0] == B and x[2] is not None), None)
                if i is None:
                    continue
                used2 = used | {T.split("/")[0]}
                for j in range(i + 1, len(stops)):
                    e = mk_edge(T, stops, i, j)
                    if not e:
                        continue
                    dep = in_time(e["dep_min"], arr_prev, buf)
                    if dep is None:
                        continue    # 当天已赶不上、次日又超过最长候车：该站段不可衔接
                    e = dict(e, dep=dep, arr=dep + e["dur"])
                    if city_of(e["to"]) == D_city:
                        add(path + [e])
                    elif depth < max_x and len(path) + 1 <= max_x:
                        expand(e["to"], e["arr"], path + [e], used2, depth + 1)

    def fix_routes(routes):
        """用经停表把「城市级」候选路线还原成真实上下车站，并重算换乘衔接。

        12306 的区间查询按城市返回，一条边可能实际是「北京→上海」而不是
        「北京南→上海虹桥」。这里对即将返回的路线逐段核对：
          - 能还原的：改写 frm/to/dep_min/dur，并按上一段到达时刻重算 dep/arr；
          - 还原不了的（无 fno/tno、经停表取不到、超出本次还原预算）：整条丢弃；
          - 单站输入要求首段/末段精确等于输入站；城市输入只要求落在该城市。
        这样最终给出的路线不会再出现「T109 北京南 20:04 出发」这类错误。
        """
        budget = [_RESOLVE_MAX]
        station_mode = len(O_sts) == 1 and len(D_sts) == 1
        fixed, dropped = [], 0
        for r in routes:
            new, ok, prev = [], True, None
            for leg in r:
                if leg.get("mode") == "air":
                    nl = dict(leg)
                else:
                    real = leg_actual(leg, budget)
                    if real is None:
                        if html_fallback_on():
                            # 用户显式开启了网页兜底：网页边没有 fno/tno，无法核对，
                            # 保持旧行为（该模式的数据本身已知偏旧，设置里已提示）。
                            nl = dict(leg)
                        else:
                            ok = False       # 无法确认真实上下车站：宁可不给，也不给错的
                            break
                    else:
                        frm, to, dep_min, dur = real
                        nl = dict(leg, frm=frm, to=to, dep_min=dep_min, dur=dur)
                        if prev is None:
                            dep = dep_min
                        else:
                            typ, buf = transfer_type(prev, nl)
                            if typ == "other":   # 两段不在同一城市：不是合法换乘
                                ok = False
                                break
                            dep = in_time(dep_min, prev["arr"], buf if isinstance(buf, int) else 0)
                            if dep is None:
                                ok = False
                                break
                        nl["dep"], nl["arr"] = dep, dep + dur
                new.append(nl)
                prev = nl
            if not ok or not new:
                dropped += 1
                continue
            rail = [l for l in new if l.get("mode") != "air"]
            if rail:
                if station_mode:
                    if new[0].get("mode") != "air" and rail[0]["frm"] != O_sts[0]:
                        dropped += 1
                        continue
                    if new[-1].get("mode") != "air" and rail[-1]["to"] != D_sts[0]:
                        dropped += 1
                        continue
                else:
                    if new[0].get("mode") != "air" and city_of(rail[0]["frm"]) != O_city:
                        dropped += 1
                        continue
                    if new[-1].get("mode") != "air" and city_of(rail[-1]["to"]) != D_city:
                        dropped += 1
                        continue
            fixed.append(new)
        if dropped:
            EVENT({"phase": "msg", "msg":
                   f"真实上下车站校验：剔除 {dropped} 条城市级错配/无法确认的路线，保留 {len(fixed)} 条"})
        return fixed

    try:
        for leg in sts_query(O_q, D_q, req):  # 直达(0换乘)
            _ck()
            add([dict(leg, dep=leg["dep_min"], arr=leg["dep_min"] + leg["dur"])])
    except Budget:
        pass

    # 飞机航线: 直飞目的地(纯缓存数据集, 不占网络预算, 永远执行)
    def air_leg(e, dep_abs):
        return dict(e, dep=dep_abs, arr=dep_abs + e["dur"])
    try:
        for e in flight_edges(O_city, D_city, O_sts[0], D_sts[0]):
            add([air_leg(e, e["access_dep"])])
    except Exception:
        pass

    try:  # 铁路展开(出发地为城市时, 合并该城市全部车站的候选车次)
        cands = []
        for s in O_expanded:
            got = station_trains(s, req)
            if not got:
                # 火车票网不可用时用接口兜底：取"该站→目的城市"的区间车次。
                # 这批发车的经停站仍由 train_stops(接口) 展开，所以"买长乘短"照常可用。
                legs = api_sts_query(s, D_q) or []
                got = [(l["train"], l["dep_min"], l["to"]) for l in legs]
                _ST_LEGS.setdefault(s, legs)
            for item in got:
                cands.append((_train_sort(item, D_city), item, s))
        cands.sort(key=lambda x: x[0])
        # 12306 是城市级返回：同一车次会按同城的每个车站各出现一次。
        # 不去重的话，前 25 个名额会被同一两趟车占满（实测 25 次只覆盖 3~4 个车次）。
        seen_t, uniq = set(), []
        for key, (T, depB, term), s in cands:
            t = T.split("/")[0]
            if t in seen_t:
                continue
            seen_t.add(t)
            uniq.append((key, (T, depB, term), s))
        for _, (T, depB, term), s in uniq[:25]:  # 首站展开限25车(按优先级)
            if (s, T.split("/")[0]) in visited_boards:
                continue
            visited_boards.add((s, T.split("/")[0]))
            stops = train_stops(T, req)
            for x in stops:
                stops_seen.add(x[0])
            i = next((k for k, x in enumerate(stops) if x[0] == s and x[2] is not None), None)
            if i is None:
                continue
            for j in range(i + 1, len(stops)):
                e = mk_edge(T, stops, i, j)
                if not e:
                    continue
                e = dict(e, dep=e["dep_min"], arr=e["dep_min"] + e["dur"])
                if city_of(e["to"]) == D_city:
                    add([e])
                elif max_x >= 1:
                    expand(e["to"], e["arr"], [e], {T.split("/")[0]}, 1)
    except Budget:
        pass

    try:  # 直飞枢纽城市再转火车(飞+铁路1换乘; 换乘上限为0时不浪费请求)
        if max_x >= 1:
            hubs = sorted({city_of(x) for x in stops_seen} - {O_city, D_city})[:6]
            for H in hubs:
                if not tel(H):  # 该城市需有以城市名命名的火车站(如郑州/济南)
                    continue
                for e in flight_edges(O_city, H, O_sts[0], H):
                    dep0, arrH = e["access_dep"], e["access_dep"] + e["dur"]
                    for leg in sts_query(H, D_q, req):
                        dep = in_time(leg["dep_min"], arrH + e["access_arr"], 0)
                        if dep is not None:
                            add([air_leg(e, dep0), dict(leg, dep=dep, arr=dep + leg["dur"])])
    except Budget:
        pass
    try:  # 换乘点探测：候选池 = 走廊 ∪ 大枢纽 ∪ 学习索引 ∪ 同城，换乘点不再写死
        if max_x >= 1 and min_x <= 1:
            Oc, Dc = O_sts[:2], D_sts[:2]
            cands = hub_candidates(O_sts, D_sts, stops_seen, O_city, D_city)
            hubs, stat = probe_transfers(Oc, Dc, cands, add, max_cands=60,
                                         deadline_s=min(150, deadline_s))
            n_br = probe_branch_stops(Dc, hubs, add, set(stops_seen))
            if hubs or n_br:
                detail = "，".join(f"{k}:{v}" for k, v in sorted(stat.items()))
                EVENT({"phase": "msg", "msg":
                       f"换乘点探测 候选{len(cands)}个 / 命中{len(hubs)}个 / 经停回溯+{n_br}条"
                       f"（{detail}）"})
    except Budget:
        pass
    idx_save()   # 索引落盘：两版共用，越用越全

    routes = [r for r in routes if min_x <= len(r) - 1 <= max_x]
    routes.sort(key=lambda r: (len(r), r[-1]["arr"] - r[0]["dep"]))
    # 先按段数公平取样到一个候选池（3 倍上限），既控制 fix_routes 的经停请求量，
    # 又保证直达/1换乘/2换乘都有机会进入最终列表。
    routes = _fair_limit(routes, MAX_ROUTES * 3)
    try:
        routes = fix_routes(routes)
    except Exception as e:
        # 还原失败不能让整个查询崩掉：退回原路线（至少还能用），并在日志说明
        EVENT({"phase": "msg", "msg": "真实上下车站校验失败，保留原路线: " + repr(e)})
    routes = _fair_limit(routes, MAX_ROUTES)
    return routes

def circ(k):
    """路线分段的圈号: ①~⑳, 超出后回退为普通数字(换乘上限理论可达8, 但空铁组合更 长)"""
    return "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"[k] if 0 <= k < 20 else str(k + 1)

def fmt_route(route):
    parts = []
    total = route[-1]["arr"] - route[0]["dep"]
    for k, l in enumerate(route):
        d, a = l["dep"] % 1440, l["arr"] % 1440
        if l.get("mode") == "air":
            parts.append(f"{circ(k)} ✈ {l['frm']}→{l['to']} 最早可乘{d // 60:02d}:{d % 60:02d} 飞行约{l['dur'] // 60}小时{l['dur'] % 60:02d}分(当日多班)")
        else:
            parts.append(f"{circ(k)} {l['train'].split('/')[0]:>7} {l['frm']}→{l['to']} {d // 60:02d}:{d % 60:02d}→{a // 60:02d}:{a % 60:02d}")
        if k < len(route) - 1:
            gap = route[k + 1]["dep"] - l["arr"]
            parts.append(f"    └ 换乘 {gap // 60}小时{gap % 60:02d}分")
    return f"换乘{len(route) - 1}段 · 总用时{total // 1440}天{total % 1440 // 60}小时{total % 1440 % 60:02d}分", "\n".join(parts)

def tomorrow():
    return (datetime.date.today() + datetime.timedelta(days=1)).isoformat()

if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 4 and sys.argv[1] == "--search":
        O, D = sys.argv[2], sys.argv[3]
        mn = int(sys.argv[4]) if len(sys.argv) > 4 else 0
        mx = int(sys.argv[5]) if len(sys.argv) > 5 else 8
        rs = search_routes(O, D, mn, mx, budget=60, on_fetch=lambda n, m: print(f"  [{n}] {m}"))
        print(f"\n共 {len(rs)} 条路线:")
        for i, r in enumerate(rs[:15]):
            head, body = fmt_route(r)
            print(f"#{i + 1} {head}\n{body}\n")
    elif len(sys.argv) >= 5 and sys.argv[1] == "--check":
        O, D, date = sys.argv[2], sys.argv[3], sys.argv[4]
        rs = search_routes(O, D, 0, 8, budget=60, on_fetch=None)
        if not rs:
            print("无路线")
        else:
            api_begin_query()          # 余票查询是独立的一次查询，不继承枚举的预算
            res = check_route(rs[0], date)
            for k, info in enumerate(res["legs"]):
                leg = info["leg"]
                dd, aa = leg["dep"] % 1440, leg["arr"] % 1440
                seats = " ".join(f"{s}:{v}" for s, v in info["seats"].items()) or "-"
                print(f"第{k + 1}段 {info['leg']['train']} {leg['frm']} {dd // 60:02d}:{dd % 60:02d}→{leg['to']} {aa // 60:02d}:{aa % 60:02d} | 购买区间 {info['buy']} | {seats} | {info['note']}")
            print("结论:", "全程有票 ✓ 建议按上述区间购票" if res["ok"] else f"✗ 第{res['fail'] + 1}段无票, 整条路线不可行")
