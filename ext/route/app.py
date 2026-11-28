# app.py — 独立桌面程序(tkinter, 内置前端, 无浏览器/无端口): 双击 启动抓取器.bat 运行
# 打开时自动检查日期: 距上次全量≥180天→自动全量, 距上次增量≥90天→自动增量; 也可手动触发
# "路线规划"标签页: 输入出发/到达+换乘次数上下限 → 买长乘短枚举全部路线(铁路+飞机) → 选中路线查余票
#
# 外部来源与许可: 界面用标准库 tkinter 手写(未使用 ttkbootstrap / customtkinter 等模板),
#   配色是本项目自定的浅橘主题. 数据来源与条款见 planner.py 与 scrape.py 的「外部来源与许可」.
import json, os, shutil, subprocess, sys, threading, time, traceback, tkinter as tk, datetime
from pathlib import Path
from tkinter import ttk, font as tkfont, messagebox
import scrape, planner

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
DATA = HERE / "data"
S = {"running": False, "auto": False, "mode": None, "total": 1, "i": 0, "t0": 0.0, "est": 0.0, "log": [], "pending": None}
MODE_TXT = {"full": "全量抓取", "inc": "增量抓取", "stale": "停运/调整核对", "route": "路线枚举", "check": "余票查询"}
# ---------- 视觉主题：柔和简约 · 浅橘主色 ----------
# 只有色块、留白与字重层级，不使用任何贴图/纹理。
C = {
    "bg":         "#FDF8F4",  # 页面底色（暖白）
    "surface":    "#FFFFFF",  # 卡片
    "surface2":   "#FFF3EA",  # 次级块（浅橘底）
    "well":       "#FBF4EE",  # 输入框 / 日志凹槽
    "border":     "#F0E2D6",  # 细描边
    "fg":         "#3A2F2A",  # 正文（暖深灰）
    "muted":      "#9A867A",  # 次要文字
    "accent":     "#EE8B5C",  # 主色 · 浅橘
    "accent_h":   "#F5A377",  # 主色悬停
    "accent_d":   "#D2703F",  # 主色加深（文字/强调）
    "accent_soft":"#FFE8DA",  # 主色淡底
    "btn_soft":   "#FFF0E6",  # 次级按钮底
    "btn_soft_fg":"#B85C3C",  # 次级按钮字
    "green":      "#6FA98A",  # 运行中
    "red":        "#C4695C",  # 危险操作
    "warn":       "#D9A03C",  # 提醒
    "chip":       "#F6EDE6",
    "zebra":      "#FDF6F0",
    "disabled":   "#C9B8AC",
    "log_fg":     "#6B5A50",  # 日志文字
}
# 字体: Windows 用雅黑; Linux 用 Noto CJK(缺失时 Tk 经 fontconfig 自动回退到系统默认)
F = "Microsoft YaHei UI" if os.name == "nt" else "Noto Sans CJK SC"
LOG_LOCK = threading.Lock()  # 日志被工作线程写、界面线程读，必须串行化

def log(msg):
    with LOG_LOCK:
        S["log"].append(time.strftime("[%H:%M:%S] ") + msg)
        keep = scrape.cfg().get("log_keep", 60)
        if len(S["log"]) > keep:          # 原地截断：整体重绑定会让界面线程读到半截列表
            del S["log"][:-keep]

def est_total(mode):
    tm = scrape._timing()
    names = {"full": list(scrape.SITES), "inc": ["huochepiao", "aeroview"], "stale": ["huochepiao", "tingyun"]}[mode]
    steps = [{"name": n, "est": tm.get(n, 1.2)} for n in names]
    return round(sum(s["est"] for s in steps) + 0.5 * (len(steps) - 1), 2)

def worker(key, auto, fn, total, est):
    S.update(running=True, auto=auto, mode=key, total=max(total, 1), i=0, t0=time.perf_counter(), est=est)
    log(("自动检查到期 → " if auto else "手动启动 → ") + MODE_TXT[key] + f", 预计用时 {est:.1f}s")
    def ev(e):
        if e.get("phase") == "done":
            S["i"] += 1
            log(f"  {e['site']} 完成 {e['sec']:.2f}s")
        elif e.get("phase") in ("msg", "leg"):
            log("  " + e.get("msg", ""))
    old1, old2, scrape.EVENT, planner.EVENT = scrape.EVENT, planner.EVENT, ev, ev
    try:
        res = fn()
        if res is False:            # 抓取被另一实例的锁挡住 / 缺基准：不能假装"运行结束"
            log("本轮未执行：另一实例正在抓取，或缺少可对比的基准数据（详见日志）")
        else:
            log("运行结束 ✓")
    except planner.Cancelled:
        log("任务已中断（已完成的部分已落盘/保留）")
        S["pending"] = ("cancelled", None)
    except Exception as e:
        log("出错: " + repr(e))
        S["pending"] = ("error", (key, repr(e)))   # 失败也要在结论区可见，不能只写日志
    finally:
        scrape.EVENT, planner.EVENT = old1, old2
        S["running"] = False

def start_custom(key, auto, fn, total, est):
    with LOCK:
        if S["running"]:
            return False
        S["running"] = True            # 先在锁内置位，避免快速双击起两个 worker
        planner.set_cancel(False)      # 新任务开始前清掉上一次的中断标志
        threading.Thread(target=worker, args=(key, auto, fn, total, est), daemon=True).start()
        return True

LOCK = threading.Lock()

def start(mode, auto=False):
    total = {"full": len(scrape.SITES), "inc": 2, "stale": 2}[mode]
    return start_custom(mode, auto, lambda: _scrape_fn(mode), total, est_total(mode))

def _scrape_fn(mode):
    if mode == "full":
        return scrape.grab(list(scrape.SITES), "full", "last_full")
    if mode == "inc":
        return scrape.grab(["huochepiao", "aeroview"], "inc", "last_inc")
    return scrape.stale()

def _safe_date(base, days):
    try:
        return time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(base, "%Y-%m-%d %H:%M:%S")) + days * 86400))
    except Exception:
        return "待首次运行"

def fmt(s):
    return f"{s:.1f} 秒"

def date_problem(date):
    """乘车日期可用性: None=可正常查当日余票; 否则返回原因"""
    try:
        d = datetime.date.fromisoformat(date)
    except ValueError:
        return "日期格式无效(应为 YYYY-MM-DD)"
    today = datetime.date.today()
    if d < today:
        return "该日期已过去"
    if d > today + datetime.timedelta(days=14):
        return "超出12306预售期(约15天)"
    return None

def route_kind(route):
    """路线类型：air=全程航空(直飞) / rail=全程铁路 / mixed=空铁联运"""
    air = sum(1 for l in route if l.get("mode") == "air")
    if air == 0:
        return "rail"
    return "air" if air == len(route) else "mixed"

# 车型等级：G 高铁 < D 动车 < C 城际 < Z 直达 < T 特快 < K 快速 < 其他
_TRAIN_ORDER = {"G": 0, "D": 1, "C": 2, "Z": 3, "T": 4, "K": 5, "L": 6, "Y": 7, "S": 8}

def priority_key(route, kind):
    """车型优先排序键：全段车型都好的排前面，混合线路先按最差段、再按平均等级。
    kind='G' 高铁优先(G>D>C>Z>T>K…)，kind='D' 动车优先(D>G>C>Z>T>K…)；
    航班段视为最低等级（要看航班请用「路线类型」筛选）。"""
    order = dict(_TRAIN_ORDER)
    if kind == "D":                     # 动车提到最前，高铁次之
        order = {"D": 0, "G": 1, "C": 2, "Z": 3, "T": 4, "K": 5, "L": 6, "Y": 7, "S": 8}
    sc = [9 if leg.get("mode") == "air"
          else order.get((leg.get("train") or "")[:1].upper(), 9) for leg in route]
    return (max(sc), sum(sc) / len(sc), len(route) - 1, route[0].get("dep", 0))

def verify_routes(routes, notes, date, check_fn=None, limit=20):
    """枚举后校验余票：剔除含无票段的路线（只校验前 limit 条，控制请求量与风控风险）。
    接口不可靠时（限流/冷却/无返回）保留路线并计入 unknown——不能把"查不到"当成"没票"。
    一旦进入冷却立即停止校验，剩余全部保留。
    同时收集各路线实际采用的购票策略（买长乘短 / 同车分段），供列表与详情提示。
    返回 (kept_routes, kept_notes, dropped, unknown_limit, unknown_cooldown, strategies)。
    unknown_limit=超出校验条数未查；unknown_cooldown=接口冷却/无返回未查，两者不要混为一谈。"""
    check = check_fn or planner.check_route
    kept, kept_notes, dropped = [], {}, 0
    unknown_limit, unknown_cooldown = 0, 0
    strategies = {}
    for i, r in enumerate(routes):
        if i >= limit:
            unknown_limit += 1
            kept_notes[len(kept)] = notes.get(i)
            kept.append(r)
            continue
        if planner.api_cooldown_remain():
            unknown_cooldown += 1
            kept_notes[len(kept)] = notes.get(i)
            kept.append(r)
            continue
        try:
            res = check(r, date)
        except planner.Cancelled:
            raise                   # 用户中断要穿透校验循环
        except Exception:
            res = {"ok": True, "legs": [], "fail": None}   # 查询异常一律保留
        if res.get("ok"):
            k = len(kept)
            kept_notes[k] = notes.get(i)
            st = [(n, info["leg"].get("train", ""), info.get("buy", ""),
                   info.get("ride", ""), info.get("strategy", ""))
                  for n, info in enumerate(res.get("legs") or [])
                  if info.get("strategy") in ("buy_long", "split")]
            if st:
                strategies[k] = st
            kept.append(r)
            continue
        legs = res.get("legs") or []
        note = (legs[-1].get("note") if legs else "") or ""
        if ("无返回" in note) or ("冷却" in note) or ("限流" in note):
            unknown_cooldown += 1
            kept_notes[len(kept)] = notes.get(i)
            kept.append(r)
        else:
            dropped += 1
    return kept, kept_notes, dropped, unknown_limit, unknown_cooldown, strategies

def filter_indices(routes, x=None, kind=None):
    """按换乘次数与路线类型筛选下标（直达 = 0 次换乘）。
    x 支持三种形态：None/空集合=不限；int=单档；集合=多档多选（如 {0,1} = 直达+1次换乘）。
    kind 为 None 表示不限。枚举一次后切换浏览范围只重绘列表，不再联网查询。"""
    if x is None:
        xs = None
    elif isinstance(x, (set, frozenset, list, tuple)):
        xs = set(x) or None
    else:
        xs = {x}
    out = []
    for i, r in enumerate(routes):
        if kind is not None and route_kind(r) != kind:
            continue
        if xs is not None and len(r) - 1 not in xs:
            continue
        out.append(i)
    return out

class RBtn(tk.Canvas):
    """圆角按钮: Canvas绘制, 悬停变色, 可禁用"""
    def __init__(self, parent, text, cmd=None, bg=C["accent"], fg="#ffffff", font=(F, 10, "bold"), padx=20, pady=10, radius=999):  # 999 = 胶囊形
        fk = tkfont.Font(font=font)
        w, h = fk.measure(text) + padx * 2, fk.metrics("linespace") + pady * 2
        super().__init__(parent, width=w, height=h, bg=parent["bg"], highlightthickness=0, cursor="hand2")
        self.text, self.cmd, self.fk = text, cmd, fk
        self.bg, self.fg, self.radius, self.enabled = bg, fg, radius, True
        self.hbg = self._hoverize(bg)
        self._draw(bg)
        self.bind("<Enter>", lambda e: self.enabled and self._draw(self.hbg))
        self.bind("<Leave>", lambda e: self.enabled and self._draw(bg))
        self.bind("<Button-1>", lambda e: self.enabled and self.cmd and self.cmd())
    @staticmethod
    def _lum(c):
        a = [int(c[i:i + 2], 16) for i in (1, 3, 5)]
        return (0.299 * a[0] + 0.587 * a[1] + 0.114 * a[2]) / 255

    def _hoverize(self, bg):
        """浅底往深走、深底往浅走，悬停反馈才不会在浅色主题里发白"""
        return self._mix(bg, "#2A1F1A", 0.10) if self._lum(bg) > 0.72 else self._mix(bg, "#FFFFFF", 0.18)

    @staticmethod
    def _mix(c1, c2, t):
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))
    def _rr(self, x1, y1, x2, y2, r, **kw):
        pts = [x1+r,y1, x2-r,y1, x2,y1, x2,y1+r, x2,y2-r, x2,y2, x2-r,y2, x1+r,y2, x1,y2, x1,y2-r, x1,y1+r, x1,y1]
        return self.create_polygon(pts, smooth=True, **kw)
    def _draw(self, bg):
        self.delete("all")
        w, h = int(self["width"]), int(self["height"])
        r = min(self.radius, max(4, (h - 2) // 2))   # 胶囊形：radius 钳到半高
        self._rr(1, 1, w - 2, h - 2, r, fill=bg if self.enabled else C["chip"], outline=bg if self.enabled else C["border"])
        self.create_text(w / 2, h / 2, text=self.text, fill=self.fg if self.enabled else C["disabled"], font=self.fk)
    def set_enabled(self, on):
        self.enabled = bool(on)
        self.config(cursor="hand2" if on else "arrow")
        self._draw(self.bg if on else C["chip"])

def card(parent, **kw):
    """mdui/M3 的分层靠色调不靠描边：白卡片直接浮在暖白页面上，不加边框线"""
    kw.setdefault("bg", C["surface"]); kw.setdefault("highlightthickness", 0)
    return tk.Frame(parent, **kw)

def lbl(parent, text, fg=C["fg"], size=10, bold=False, bg=None):
    return tk.Label(parent, text=text, bg=bg or parent["bg"], fg=fg,
                    font=(F, size, "bold" if bold else "normal"))

def section(parent, title, desc=None, padx=18, pady=(14, 0)):
    """区块标题：title-medium（加粗 12 号）+ 可选说明，靠字重与色调分层，不用装饰条"""
    wrap = tk.Frame(parent, bg=parent["bg"])
    wrap.pack(fill="x", padx=padx, pady=pady)
    lbl(wrap, title, C["fg"], 12, True, parent["bg"]).pack(anchor="w")
    if desc:
        lbl(wrap, desc, C["muted"], 9, bg=parent["bg"]).pack(anchor="w", pady=(2, 0))
    return wrap

def soft_btn(parent, text, cmd, font_size=9):
    """次级按钮：浅橘底 + 深橘字，与主按钮形成主次层级"""
    return RBtn(parent, text, cmd, bg=C["btn_soft"], fg=C["btn_soft_fg"], font=(F, font_size, "bold"))

class App:
    def __init__(self, root):
        self.root, self.overlay, self._log_n, self.routes = root, None, 0, []
        self.overlay_hidden, self.route_notes, self.b_show_list = False, {}, []
        self.logbox, self.set_win = None, None      # 运行日志移入设置窗口, 关闭后置 None
        planner.set_api_interval(scrape.cfg().get("api_interval", 0.3))
        planner.set_html_fallback(scrape.cfg().get("html_fallback", False))
        # 码表在后台预载：避免清过 cache\web 后第一次点「枚举路线」在 UI 线程下载卡死
        def _preload_codes():
            try:
                planner.codes()
            except Exception:
                pass
        threading.Thread(target=_preload_codes, daemon=True).start()
        root.title("铁路航班出行规划台")
        root.geometry("980x860+60+30")   # 高度按"路线列表为主区"的内容量放宽
        root.minsize(920, 830)           # 低于该高度路线列表会被裁切；宽度低于此两卡并排会挤压
        root.bind("<F11>", self.toggle_fullscreen)      # 全屏切换
        root.bind("<Escape>", self.exit_fullscreen)     # 全屏中按 Esc 退出
        root.protocol("WM_DELETE_WINDOW", self._on_close)   # 关窗确认 + 释放抓取锁
        root.configure(bg=C["bg"])
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TNotebook", background=C["bg"], borderwidth=0, tabmargins=[16, 12, 16, 0],
                        bordercolor=C["bg"], lightcolor=C["bg"], darkcolor=C["bg"])
        style.configure("TNotebook.Tab", background=C["bg"], foreground=C["muted"], padding=[24, 10],
                        font=(F, 10, "bold"), borderwidth=0, bordercolor=C["bg"],
                        lightcolor=C["bg"], darkcolor=C["bg"])
        style.map("TNotebook.Tab", background=[("selected", C["accent_soft"]), ("!selected", C["bg"])],
                  foreground=[("selected", C["accent_d"]), ("!selected", C["muted"])],
                  expand=[("selected", [1, 1, 1, 0])])
        style.configure("Treeview", background=C["surface"], fieldbackground=C["surface"], foreground=C["fg"],
                        rowheight=30, borderwidth=0, font=(F, 9))
        style.configure("Treeview.Heading", background=C["surface2"], foreground=C["accent_d"], borderwidth=0,
                        font=(F, 9, "bold"), padding=[10, 8])
        style.map("Treeview.Heading", background=[("active", C["accent_soft"])])
        style.map("Treeview", background=[("selected", C["accent_soft"])],
                  foreground=[("selected", C["accent_d"])])
        style.configure("p.Horizontal.TProgressbar", troughcolor=C["chip"], background=C["accent"],
                        lightcolor=C["accent"], darkcolor=C["accent"], thickness=10, borderwidth=0)
        for o in ("Vertical", "Horizontal"):
            style.configure(f"{o}.TScrollbar", background=C["chip"], troughcolor=C["bg"],
                            bordercolor=C["bg"], arrowcolor=C["muted"],
                            lightcolor=C["chip"], darkcolor=C["chip"])

        # ---------- 顶栏: 标题 + 运行状态灯 ----------
        top = tk.Frame(root, bg=C["bg"]); top.pack(fill="x", padx=22, pady=(18, 4))
        left = tk.Frame(top, bg=C["bg"]); left.pack(side="left")
        mark = tk.Canvas(left, width=34, height=34, bg=C["bg"], highlightthickness=0)
        mark.pack(side="left", padx=(0, 12))
        rr = lambda c, x1, y1, x2, y2, r, **kw: c.create_polygon(
            [x1+r,y1, x2-r,y1, x2,y1, x2,y1+r, x2,y2-r, x2,y2, x2-r,y2, x1+r,y2, x1,y2, x1,y2-r, x1,y1+r, x1,y1],
            smooth=True, **kw)
        rr(mark, 1, 1, 33, 33, 10, fill=C["accent"], outline="")
        # 矢量"路线"符号：一条折线连接两个端点（不使用任何贴图）
        mark.create_line(10, 24, 24, 10, fill="#FFFFFF", width=2, capstyle="round", joinstyle="round", smooth=True)
        mark.create_oval(6.5, 20.5, 13.5, 27.5, fill="#FFFFFF", outline="")
        mark.create_oval(20.5, 6.5, 27.5, 13.5, fill="#FFFFFF", outline="")
        tt = tk.Frame(left, bg=C["bg"]); tt.pack(side="left")
        lbl(tt, "铁路航班出行规划台", C["fg"], 19, True, C["bg"]).pack(anchor="w")
        lbl(tt, "免登录数据源 · 火车票网 + 12306 + AeroView · F11 全屏", C["muted"], 9, bg=C["bg"]).pack(anchor="w", pady=(2, 0))
        pill = tk.Frame(top, bg=C["accent_soft"]); pill.pack(side="right", pady=4)
        inner = tk.Frame(pill, bg=C["accent_soft"]); inner.pack(padx=14, pady=7)
        self.dot = tk.Canvas(inner, width=10, height=10, bg=C["accent_soft"], highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 7))
        self.dot_circle = self.dot.create_oval(1, 1, 9, 9, fill=C["green"], outline="")
        self.status_lbl = lbl(inner, "空闲", C["accent_d"], 9, True, C["accent_soft"]); self.status_lbl.pack(side="left")
        self.b_set = soft_btn(top, "设置", self.open_settings, font_size=10)
        self.b_set.pack(side="right", padx=(0, 12), pady=4)

        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=16, pady=(8, 14))
        tab1, tab2 = tk.Frame(self.nb, bg=C["bg"]), tk.Frame(self.nb, bg=C["bg"])
        self.nb.add(tab1, text="  数据抓取  "); self.nb.add(tab2, text="  路线规划  ")
        self._build_tab1(tab1)
        self._build_tab2(tab2)
        c = scrape.cfg()   # 回填上次的查询参数
        if c.get("last_o") and c.get("last_d"):
            self.e_o.delete(0, "end"); self.e_o.insert(0, str(c["last_o"]))
            self.e_d.delete(0, "end"); self.e_d.insert(0, str(c["last_d"]))
            self.e_min.delete(0, "end"); self.e_min.insert(0, str(c.get("last_min", 0)))
            self.e_max.delete(0, "end"); self.e_max.insert(0, str(c.get("last_max", 2)))
            if c.get("last_date") and not date_problem(str(c["last_date"])):
                self.e_date.delete(0, "end"); self.e_date.insert(0, str(c["last_date"]))

        mode = scrape.due_mode()
        if mode:
            name = "全量" if mode == "full" else "增量"
            days = scrape.cfg()["full_days"] if mode == "full" else scrape.cfg()["inc_days"]
            if not (DATA / "state.json").exists():
                # 首次使用(从无抓取记录)不自动开跑: 全量是数小时级任务, 打开就静默开跑
                # 并自动弹进度窗, 正是"一打开就乱弹窗"的来源; 周期性维护仍自动执行。
                log(f"自动检查: {name}抓取已到期(首次使用, 暂无抓取记录)。"
                    f"准备好后请手动开始; 之后的周期性维护到期会自动执行")
            elif scrape.cfg().get("auto_check", True):
                log(f"自动检查: {name}抓取已到期(距上次≥{days}天) → 打开后自动执行")
                threading.Timer(0.8, start, args=(mode, True)).start()
            else:
                log(f"自动检查: {name}抓取已到期(距上次≥{days}天), 自动执行已在设置中关闭")
        else:
            log("自动检查: 暂无到期任务, 可手动触发")
        root.after(200, self.poll)

    # ---------- 组件工厂 ----------
    def entry(self, parent, w, v):
        e = tk.Entry(parent, width=w, bg=C["well"], fg=C["fg"], insertbackground=C["fg"], relief="flat",
                     highlightthickness=1, highlightbackground=C["border"], highlightcolor=C["accent"],
                     font=(F, 10))
        e.insert(0, v)
        return e

    def spin(self, parent, v):
        s = tk.Spinbox(parent, from_=0, to=8, width=3, bg=C["well"], fg=C["fg"], buttonbackground=C["surface2"],
                       relief="flat", highlightthickness=1, highlightbackground=C["border"],
                       highlightcolor=C["accent"], insertbackground=C["fg"], font=(F, 10))
        s.delete(0, "end"); s.insert(0, v)
        return s

    # ---------- 标签1: 数据抓取 ----------
    def _build_tab1(self, tab):
        head = card(tab); head.pack(fill="x", padx=16, pady=(14, 10))
        section(head, "快照抓取", "全量 / 增量间隔与自动执行可在右上角「设置」中调整 · 打开程序时自动判断到期")
        lbl(head, "抓取用于数据源巡检与快照存档；路线枚举会按需抓取并落盘缓存，二者共用同一份页面缓存",
            C["muted"], 9).pack(anchor="w", padx=20, pady=(5, 14))
        row = tk.Frame(head, bg=C["surface"]); row.pack(fill="x", padx=18, pady=(0, 12))
        self.buttons = {}
        b = RBtn(row, MODE_TXT["full"], lambda: start("full"), bg=C["accent"], padx=26)
        b.pack(side="left", padx=(0, 8)); self.buttons["full"] = b
        for key in ("inc", "stale"):
            b = soft_btn(row, MODE_TXT[key], lambda m=key: start(m), font_size=10)
            b.pack(side="left", padx=(0, 8)); self.buttons[key] = b
        self.b_show1 = soft_btn(row, "显示进度窗口", self._show_overlay)
        self.b_show1.pack(side="left"); self.b_show_list.append(self.b_show1)
        self.due_lbl = lbl(head, "", C["muted"], 9); self.due_lbl.pack(anchor="w", padx=18, pady=(0, 12))

        # 两张矮卡并排：纵向省下一半高度，日志区随之变高
        pair = tk.Frame(tab, bg=C["bg"]); pair.pack(fill="x", padx=16, pady=8)
        info = card(pair); info.pack(side="left", fill="both", expand=True, padx=(0, 8))
        section(info, "数据新鲜度", "抓取完成后自动更新；到期提醒以此为准")
        self.info = {}
        grid = tk.Frame(info, bg=C["surface"]); grid.pack(fill="x", padx=16, pady=(8, 14))
        for r, (k1, t1, k2, t2) in enumerate((("lf", "上次全量", "nf", "下次全量到期"), ("li", "上次增量", "ni", "下次增量到期"))):
            lbl(grid, t1, C["muted"], 9).grid(row=r, column=0, sticky="w", pady=5, padx=(0, 8))
            self.info[k1] = lbl(grid, "", C["fg"], 10, True); self.info[k1].grid(row=r, column=1, sticky="w", padx=(0, 18))
            lbl(grid, t2, C["muted"], 9).grid(row=r, column=2, sticky="w", pady=5, padx=(0, 8))
            self.info[k2] = lbl(grid, "", C["accent_d"], 10, True); self.info[k2].grid(row=r, column=3, sticky="w")
        self.avg_lbl = lbl(grid, "", C["muted"], 9); self.avg_lbl.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))

        mgmt = card(pair); mgmt.pack(side="right", fill="both", expand=True)
        section(mgmt, "数据管理", "缓存随时可清；清除后下次枚举会重新联网抓取")
        self.size_lbl = lbl(mgmt, "", C["muted"], 9); self.size_lbl.pack(anchor="w", padx=18, pady=(5, 12))
        mrow = tk.Frame(mgmt, bg=C["surface"]); mrow.pack(fill="x", padx=16, pady=(0, 14))
        self.b_cache = soft_btn(mrow, "清除页面缓存", self.clear_cache, font_size=9)
        self.b_cache.pack(side="left", padx=(0, 6))
        self.b_hist = RBtn(mrow, "清除历史快照", self.clear_history, bg=C["red"], font=(F, 9, "bold"), padx=14)
        self.b_hist.pack(side="left", padx=(0, 6))
        self.b_open = soft_btn(mrow, "打开数据文件夹", self.open_data_dir, font_size=9)
        self.b_open.pack(side="left")
        self.mgmt_btns = [self.b_cache, self.b_hist, self.b_open]
        self._tick = 0
        self._st_cache = self._read_state()
        self.refresh_sizes()       # 启动时先算一次，之后每 30 秒刷新

    # ---------- 标签2: 路线规划 ----------
    def _build_tab2(self, tab):
        sch = card(tab); sch.pack(fill="x", padx=16, pady=(14, 10))
        section(sch, "出行路线搜索", "买长乘短 · 同车 / 同站 / 同城换乘 · 空铁联运 · 出发与到达可填城市或车站")
        form = tk.Frame(sch, bg=C["surface"]); form.pack(fill="x", padx=18, pady=(10, 12))
        lbl(form, "出发地", C["muted"], 9).grid(row=0, column=0, sticky="w", pady=(0, 5))
        self.e_o = self.entry(form, 11, "北京南"); self.e_o.grid(row=1, column=0, sticky="w", padx=(0, 26))
        lbl(form, "目的地", C["muted"], 9).grid(row=0, column=1, sticky="w", pady=(0, 5))
        self.e_d = self.entry(form, 11, "上海虹桥"); self.e_d.grid(row=1, column=1, sticky="w", padx=(0, 26))
        lbl(form, "换乘次数", C["muted"], 9).grid(row=0, column=2, sticky="w", pady=(0, 5))
        tw = tk.Frame(form, bg=C["surface"]); tw.grid(row=1, column=2, sticky="w", padx=(0, 26))
        self.e_min = self.spin(tw, "0"); self.e_min.pack(side="left")
        lbl(tw, "至", C["muted"], 9).pack(side="left", padx=6)
        self.e_max = self.spin(tw, "2"); self.e_max.pack(side="left")
        lbl(form, "乘车日期", C["muted"], 9).grid(row=0, column=3, sticky="w", pady=(0, 5))
        self.e_date = self.entry(form, 12, planner.tomorrow()); self.e_date.grid(row=1, column=3, sticky="w")
        self.b_st = soft_btn(form, "查车站", self.open_station_search, font_size=10)
        self.b_st.grid(row=1, column=4, sticky="s", padx=(22, 0))
        self._last_target = "o"   # 搜索窗双击/回车时填入最近使用的输入框
        self.e_o.bind("<FocusIn>", lambda e: setattr(self, "_last_target", "o"))
        self.e_d.bind("<FocusIn>", lambda e: setattr(self, "_last_target", "d"))
        row2 = tk.Frame(sch, bg=C["surface"]); row2.pack(fill="x", padx=18, pady=(0, 14))
        lbl(row2, "搜索预算随换乘范围自适应 · 页面全程落盘缓存", C["muted"], 9).pack(side="left", pady=8)
        self.b_search = RBtn(row2, "枚举路线", self.on_search, bg=C["accent"], padx=30)
        self.b_search.pack(side="right")

        res = card(tab); res.pack(fill="both", expand=True, padx=16, pady=8)
        rh = tk.Frame(res, bg=C["surface"]); rh.pack(fill="x", padx=18, pady=(14, 0))
        lbl(rh, "可选路线", C["fg"], 12, True).pack(side="left")
        self.route_cnt = lbl(rh, "", C["accent_d"], 9, True); self.route_cnt.pack(side="left", padx=10)
        lbl(rh, "价格：查过余票的为实际票价，其余为估算(±15%)", C["muted"], 9).pack(side="right")
        # 浏览范围：枚举一次后按路线类型 / 换乘次数即时切换浏览，不重新查询、不再耗接口
        fbar = tk.Frame(res, bg=C["surface"]); fbar.pack(fill="x", padx=18, pady=(8, 0))
        lbl(fbar, "路线类型", C["muted"], 9).pack(side="left", padx=(0, 8))
        self.kind_bar = tk.Frame(fbar, bg=C["surface"]); self.kind_bar.pack(side="left")
        fbar2 = tk.Frame(res, bg=C["surface"]); fbar2.pack(fill="x", padx=18, pady=(6, 0))
        lbl(fbar2, "浏览范围", C["muted"], 9).pack(side="left", padx=(0, 8))
        self.filter_bar = tk.Frame(fbar2, bg=C["surface"]); self.filter_bar.pack(side="left")
        lbl(fbar2, "车型优先", C["muted"], 9).pack(side="left", padx=(18, 8))
        self.sort_bar = tk.Frame(fbar2, bg=C["surface"]); self.sort_bar.pack(side="left")
        self._all_routes, self._all_notes = [], {}
        self._fill_map_dropped, self._fill_ticket_dropped = 0, 0
        self._all_strategies, self.route_strategies = {}, {}
        self.filter_x, self.filter_kind, self.sort_kind = set(), None, None
        mid = tk.Frame(res, bg=C["surface"]); mid.pack(fill="both", expand=True, padx=18, pady=(10, 14))
        cols = ("x", "t", "ts", "sum", "pr", "op")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=10)
        for c, w, t, anc in (("x", 52, "换乘", "center"), ("t", 132, "总用时", "w"),
                             ("ts", 170, "车次序列", "w"), ("sum", 206, "路线摘要", "w"),
                             ("pr", 82, "预计价", "center"), ("op", 72, "操作", "center")):
            self.tree.heading(c, text=t); self.tree.column(c, width=w, anchor=anc)
        vs = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.tag_configure("odd", background=C["zebra"])
        self.tree.pack(side="left", fill="both", expand=True); vs.pack(side="left", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._show_route_detail)   # 选中即看完整行程
        self.tree.bind("<Button-1>", self._on_row_click)               # 点行尾「查余票」直接查该行
        self.tree.bind("<Double-1>", lambda e: self.on_check())         # 双击直接查余票

        # 余票结论是"选中后才有内容"的次级区：固定高度，不与路线列表抢纵向空间
        chk = card(tab); chk.pack(fill="x", padx=16, pady=(8, 16))
        ch = tk.Frame(chk, bg=C["surface"]); ch.pack(fill="x", padx=18, pady=(14, 0))
        lbl(ch, "余票结论", C["fg"], 12, True).pack(side="left")
        self.b_check = RBtn(ch, "查询选中路线余票", self.on_check, bg=C["accent"], padx=22)
        self.b_check.pack(side="right")
        self.b_show2 = soft_btn(ch, "显示进度窗口", self._show_overlay)
        self.b_show2.pack(side="right", padx=(0, 8)); self.b_show_list.append(self.b_show2)
        self.verdict = tk.Text(chk, height=9, bg=C["well"], fg=C["log_fg"], relief="flat",
                               font=("Consolas", 9), state="disabled", padx=12, pady=8,
                               selectbackground=C["accent_soft"], selectforeground=C["accent_d"],
                               spacing1=1, spacing3=2)
        self.verdict.pack(fill="x", padx=18, pady=(10, 16))

    # ---------- 城市 / 车站搜索 ----------
    def open_station_search(self):
        if getattr(self, "_st_win", None) is not None and self._st_win.winfo_exists():
            self._st_win.lift(); self._st_win.focus_force()
            return
        w = tk.Toplevel(self.root)
        w.title("城市 / 车站搜索 — 汉字 · 全拼 · 拼音首字母 · 城市")
        w.geometry("560x520+%d+%d" % (self.root.winfo_x() + 130, self.root.winfo_y() + 50))
        w.configure(bg=C["surface"])
        w.transient(self.root)
        self._st_win = w

        top = tk.Frame(w, bg=C["surface"]); top.pack(fill="x", padx=18, pady=(16, 8))
        lbl(top, "关键词", C["muted"], 9).pack(side="left", padx=(0, 8))
        q = tk.Entry(top, width=20, bg=C["well"], fg=C["fg"], insertbackground=C["fg"],
                     relief="flat", highlightthickness=1, highlightbackground=C["border"],
                     highlightcolor=C["accent"], font=(F, 10))
        q.pack(side="left")
        lbl(top, "例：北京南 / bjn / hongqiao / 合肥", C["muted"], 9).pack(side="left", padx=(10, 0))

        mid = tk.Frame(w, bg=C["surface"]); mid.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        cols = ("name", "city", "tel", "py")
        tree = ttk.Treeview(mid, columns=cols, show="headings", height=14)
        for c, wd, t, a in (("name", 130, "站名", "w"), ("city", 100, "城市", "w"),
                            ("tel", 74, "电报码", "center"), ("py", 150, "全拼", "w")):
            tree.heading(c, text=t); tree.column(c, width=wd, anchor=a)
        vs = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vs.set)
        tree.pack(side="left", fill="both", expand=True); vs.pack(side="left", fill="y")

        btns = tk.Frame(w, bg=C["surface"]); btns.pack(fill="x", padx=18, pady=(0, 16))
        info = lbl(btns, "", C["muted"], 9); info.pack(side="left")

        def refill(*_):
            rs = planner.search_stations(q.get(), limit=200)
            tree.delete(*tree.get_children())
            for i, (name, city, tel, py) in enumerate(rs):
                tree.insert("", "end", iid=str(i), values=(name, city or "—", tel, py))
            info.config(text=f"{len(rs)} 条" + ("（最多显示 200 条，请继续输入缩小范围）" if len(rs) >= 200 else ""))

        def apply(which):
            sel = tree.selection()
            if not sel:
                return log("车站搜索：请先在列表中选中一个车站")
            name = tree.item(sel[0], "values")[0]
            e = self.e_o if which == "o" else self.e_d
            e.delete(0, "end"); e.insert(0, name)
            log(f"车站搜索：已填入{'出发地' if which == 'o' else '目的地'} → {name}")

        RBtn(btns, "设为出发地", lambda: apply("o"), bg=C["accent"], padx=22).pack(side="right")
        soft_btn(btns, "设为目的地", lambda: apply("d"), font_size=10).pack(side="right", padx=(0, 8))
        q.bind("<KeyRelease>", refill)
        q.bind("<Return>", lambda e: apply(self._last_target))
        tree.bind("<Double-1>", lambda e: apply(self._last_target))
        q.focus_set()
        refill()

    # ---------- 设置窗口（含运行日志） ----------
    def open_settings(self):
        if self.set_win is not None and self.set_win.winfo_exists():
            self.set_win.lift(); self.set_win.focus_force()
            return
        w = tk.Toplevel(self.root)
        w.title("设置 — 抓取间隔 · 限速 · 运行日志")
        w.geometry("640x600+%d+%d" % (self.root.winfo_x() + 100, self.root.winfo_y() + 30))
        w.configure(bg=C["bg"])
        w.transient(self.root)
        self.set_win = w

        c1 = card(w); c1.pack(fill="x", padx=16, pady=(14, 8))
        section(c1, "自动抓取", "间隔用于打开程序时的到期判断; 改动立即生效")
        grid = tk.Frame(c1, bg=C["surface"]); grid.pack(fill="x", padx=18, pady=(6, 12))
        lbl(grid, "全量间隔(天)", C["muted"], 9).grid(row=0, column=0, sticky="w", pady=4, padx=(0, 6))
        e_full = self.entry(grid, 7, str(scrape.cfg()["full_days"])); e_full.grid(row=0, column=1, padx=(0, 26))
        lbl(grid, "增量间隔(天)", C["muted"], 9).grid(row=0, column=2, sticky="w", pady=4, padx=(0, 6))
        e_inc = self.entry(grid, 7, str(scrape.cfg()["inc_days"])); e_inc.grid(row=0, column=3)
        self.cb_auto = tk.BooleanVar(value=bool(scrape.cfg().get("auto_check", True)))
        tk.Checkbutton(grid, text="打开程序时自动执行到期抓取", variable=self.cb_auto,
                       bg=C["surface"], fg=C["fg"], activebackground=C["surface"],
                       selectcolor=C["well"], font=(F, 9)).grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.cb_verify = tk.BooleanVar(value=bool(scrape.cfg().get("verify_ticket", True)))
        tk.Checkbutton(grid, text="枚举后校验前 20 条路线的余票（剔除含无票段的路线, 会多查几十次接口）", variable=self.cb_verify,
                       bg=C["surface"], fg=C["fg"], activebackground=C["surface"],
                       selectcolor=C["well"], font=(F, 9)).grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self.cb_html = tk.BooleanVar(value=bool(scrape.cfg().get("html_fallback", False)))
        tk.Checkbutton(grid, text="允许网页数据源兜底（火车票网数据陈旧，可能给出错误车站，默认关闭）", variable=self.cb_html,
                       bg=C["surface"], fg=C["fg"], activebackground=C["surface"],
                       selectcolor=C["well"], font=(F, 9)).grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

        c2 = card(w); c2.pack(fill="x", padx=16, pady=8)
        section(c2, "网络与日志", "接口间隔 0.3 秒为实测稳定值, 调小更容易触发 12306 限流(允许 0.2~2.0)")
        grid2 = tk.Frame(c2, bg=C["surface"]); grid2.pack(fill="x", padx=18, pady=(6, 12))
        lbl(grid2, "12306接口间隔(秒)", C["muted"], 9).grid(row=0, column=0, sticky="w", pady=4, padx=(0, 6))
        e_api = self.entry(grid2, 7, str(scrape.cfg()["api_interval"])); e_api.grid(row=0, column=1, padx=(0, 26))
        lbl(grid2, "日志保留条数", C["muted"], 9).grid(row=0, column=2, sticky="w", pady=4, padx=(0, 6))
        e_log = self.entry(grid2, 7, str(scrape.cfg()["log_keep"])); e_log.grid(row=0, column=3)

        c3 = card(w); c3.pack(fill="both", expand=True, padx=16, pady=8)
        section(c3, "运行日志", "自动滚动到底部 · 关闭本窗口日志仍在后台记录, 重开即回显")
        self.logbox = tk.Text(c3, height=10, bg=C["well"], fg=C["log_fg"], relief="flat",
                              font=("Consolas", 9), state="disabled", padx=12, pady=8,
                              selectbackground=C["accent_soft"], selectforeground=C["accent_d"],
                              insertbackground=C["fg"], spacing1=1, spacing3=2)
        self.logbox.pack(fill="both", expand=True, padx=18, pady=(8, 12))
        self._log_n = 0    # 重开窗口时整体回显

        btns = tk.Frame(w, bg=C["bg"]); btns.pack(fill="x", padx=16, pady=(0, 14))
        RBtn(btns, "保存", lambda: self._save_settings(e_full, e_inc, e_api, e_log), bg=C["accent"], padx=30).pack(side="right")
        soft_btn(btns, "关闭", w.destroy, font_size=10).pack(side="right", padx=(0, 8))

    def _save_settings(self, e_full, e_inc, e_api, e_log):
        try:
            fd = max(1, min(3650, int(e_full.get().strip())))
            inc = max(1, min(3650, int(e_inc.get().strip())))
            api = max(0.2, min(2.0, float(e_api.get().strip())))
            lk = max(10, min(500, int(e_log.get().strip())))
        except ValueError:
            return log("设置: 请填写有效数字(间隔为整数天数, 接口间隔可为小数)")
        scrape.cfg().update(full_days=fd, inc_days=inc, auto_check=bool(self.cb_auto.get()),
                            verify_ticket=bool(self.cb_verify.get()),
                            html_fallback=bool(self.cb_html.get()),
                            api_interval=api, log_keep=lk)
        scrape.cfg_save()
        planner.set_api_interval(api)
        planner.set_html_fallback(bool(self.cb_html.get()))
        self._st_cache = self._read_state()   # 到期判断立即按新间隔刷新
        log(f"设置已保存: 全量{fd}天 / 增量{inc}天 / 自动执行{'开' if self.cb_auto.get() else '关'}"
            f" / 接口间隔{api}s / 日志保留{lk}条")

    def on_search(self):
        O, D = self.e_o.get().strip(), self.e_d.get().strip()
        try:
            mn = max(0, min(8, int(self.e_min.get()))); mx = max(0, min(8, int(self.e_max.get())))
        except ValueError:
            return log("请输入换乘次数上下限(0-8)")
        mx = max(mn, mx)
        if not O or not D:
            return log("请输入出发地与目的地")
        date = self.e_date.get().strip() or planner.tomorrow()
        prob = date_problem(date)
        if prob:  # 无法查看当日路线情况 → 弹窗提醒(枚举按时刻表继续, 余票查询需有效日期)
            messagebox.showwarning("无法查看当日路线情况",
                                   f"乘车日期 {date}: {prob}。\n本次仍按时刻表枚举路线;\n查余票请选择今天起15天内的日期。")
        try:
            o_sts, _ = planner.resolve(O)
            d_sts, _ = planner.resolve(D)
        except Exception as e:
            self._set_verdict(f"车站/城市码表不可用，无法解析 {O} / {D}。\n"
                              f"请检查网络，或删除 cache\\web\\station_name.js 后重试。\n{repr(e)}")
            return log(f"解析车站失败: {repr(e)}")
        if not o_sts or not d_sts:
            self._set_verdict(f"无法识别出发地或目的地: {O} / {D}\n支持车站名或城市名, 例如: 北京南 / 北京 / 上海虹桥 / 上海。")
            return log(f"无法识别出发地/目的地: {O} / {D}")
        budget = 60 + (mx - mn) * 30  # 搜索预算(页数), 随换乘范围放大
        est = round(budget * 1.5, 1)  # 估时按优化后均速; 等待界面会在3步后切换为实测外推
        def fn():
            routes = planner.search_routes(O, D, mn, mx, budget=budget, on_fetch=lambda n, m: (S.__setitem__("i", n), log(f"  [{n}] {m}")))
            map_dropped, notes = 0, {}
            if routes:  # 列出前用地图校验同城换乘: 间隔小于两站最快通行时间+进站余量的路线剔除
                try:
                    routes, map_dropped, notes = planner.check_transfer_map(routes)
                    log(f"地图校验: 同城换乘间隔不足, 剔除{map_dropped}条" if map_dropped else "地图校验: 全部路线换乘间隔可行")
                except Exception as e:
                    log("地图校验失败(按默认规则保留全部路线): " + repr(e))
            tinfo, strategies, ticket_dropped = None, {}, 0
            if routes and scrape.cfg().get("verify_ticket", True):
                log(f"余票校验: 逐条查询前 {min(len(routes), 20)} 条路线的余票, 无票段路线将被剔除…")
                t0 = time.perf_counter()
                routes, notes, no_ticket, un_limit, un_cool, strategies = verify_routes(routes, notes, date)
                ticket_dropped = no_ticket
                tinfo = (no_ticket, un_cool, un_limit, round(time.perf_counter() - t0, 1))
                log(f"余票校验: 剔除 {no_ticket} 条含无票段"
                    + (f"; {un_cool} 条因接口限流/无返回未校验(已保留)" if un_cool else "")
                    + (f"; {un_limit} 条超出校验上限未查(已保留)" if un_limit else "")
                    + (f"; {len(strategies)} 条需买长乘短/同车分段" if strategies else ""))
            S["pending"] = ("routes", (routes, notes, map_dropped, ticket_dropped, tinfo, strategies))
            scrape.cfg().update(last_o=O, last_d=D, last_min=mn, last_max=mx, last_date=date)
            scrape.cfg_save()   # 记住本次查询, 下次启动自动回填
        if start_custom("route", False, fn, budget, est):
            log(f"路线枚举: {O}({len(o_sts)}站)→{D}({len(d_sts)}站) 换乘{mn}~{mx} 预算{budget}页")
        else:
            log("已有任务在运行, 请等待完成")

    def _on_row_click(self, e):
        """点每行末尾的『查余票』：选中该行并直接查它的余票，不必再点下方按钮"""
        if self.tree.identify("region", e.x, e.y) != "cell":
            return
        if self.tree.identify_column(e.x) != "#6":      # 第 6 列 = 操作列
            return
        row = self.tree.identify_row(e.y)
        if not row:
            return
        self.tree.selection_set(row)                    # 触发选中 → 同时刷新行程详情
        self.on_check()
        return "break"

    def on_check(self):
        if S["running"]:                                # 连点/双击操作列时避免重复起任务
            return log("已有任务在运行, 请等待完成")
        sel = self.tree.selection()
        if not sel:
            return log("请先在列表中选中一条路线")
        date = self.e_date.get().strip() or planner.tomorrow()
        prob = date_problem(date)
        if prob:  # 无法查看当日余票 → 弹窗提醒并中止
            messagebox.showwarning("无法查看当日路线情况",
                                   f"{date}: {prob}。\n请选择今天起15天内的日期后再查询余票。")
            return log(f"余票查询取消: {date} {prob}")
        route = self.routes[int(sel[0])]
        self._set_verdict(f"正在查询余票…\n{date}  {planner.fmt_route(route)[0]}\n"
                          f"结果会显示在此处，并自动弹出结果窗口。")
        def fn():
            planner.api_begin_query()        # 本次余票查询的接口预算，不继承上一次枚举
            res = planner.check_route(route, date, with_price=True)   # 顺带取真实票价并缓存
            S["pending"] = ("check", (route, res, date))
        if start_custom("check", False, fn, len(route), round(len(route) * 1.5 + 1, 1)):
            log(f"余票查询: {planner.fmt_route(route)[0]} @ {date}")
        else:
            log("已有任务在运行, 请等待完成")

    # ---------- 数据管理 ----------
    @staticmethod
    def _dir_size_mb(p):
        total = 0
        try:
            for f in Path(p).rglob("*"):
                try:
                    if f.is_file():
                        total += f.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
        return total / 1048576

    def refresh_sizes(self):
        web = HERE / "cache" / "web"
        api = HERE / "cache" / "api"
        hist = sum(self._dir_size_mb(HERE / "data" / s) for s in ("full", "inc", "stale", "latest"))
        self.size_lbl.config(
            text=f"网页缓存 {self._dir_size_mb(web):.1f} MB · 接口缓存 {self._dir_size_mb(api):.1f} MB"
                 f" · 历史快照 {hist:.1f} MB")

    def clear_cache(self):
        r = messagebox.askyesnocancel(
            "清除缓存",
            "是   = 清除全部缓存(网页 + 接口缓存 + 学习索引)\n"
            "       下次枚举需重新联网; 换乘候选的学习积累会清零\n"
            "否   = 只清除网页缓存(接口缓存与学习索引保留, 推荐)\n"
            "取消 = 不清除")
        if r is None:
            return
        shutil.rmtree(HERE / "cache" / "web", ignore_errors=True)
        if r:
            shutil.rmtree(HERE / "cache" / "api", ignore_errors=True)
            log("已清除全部缓存(含接口缓存与学习索引)")
        else:
            log("已清除网页缓存(接口缓存与学习索引保留)")
        self.refresh_sizes()

    def clear_history(self):
        if messagebox.askyesno("清除历史快照",
                               "将删除全部历史快照(full/inc/stale/latest)。\n停运对比基准会一并清除, 下次抓取自动重建。确定清除?"):
            for sub in ("full", "inc", "stale", "latest"):
                shutil.rmtree(HERE / "data" / sub, ignore_errors=True)
            log("已清除全部历史快照")
            self.refresh_sizes()

    def open_data_dir(self):
        try:
            if os.name == "nt":
                os.startfile(str(DATA))
            else:   # Linux: xdg-open; macOS: open
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                if shutil.which(opener):
                    subprocess.Popen([opener, str(DATA)])
                    log("已用 " + opener + " 打开数据目录")
                else:
                    log("桌面环境未提供 " + opener + "，数据目录: " + str(DATA))
        except Exception as e:
            log("无法打开文件夹: " + repr(e))

    def _show_route_detail(self, _e=None):
        """选中即显示完整行程(含每处换乘说明), 不必先查余票"""
        sel = self.tree.selection()
        if not sel or not self.routes:
            return
        try:
            i = int(sel[0])
            r = self.routes[i]
        except (ValueError, IndexError):
            return
        head, body = planner.fmt_route(r)
        notes = self.route_notes.get(i) if isinstance(self.route_notes, dict) else None
        sts = (self.route_strategies.get(i) if isinstance(self.route_strategies, dict) else None) or []
        extra = ""
        if sts:
            rows = []
            for n, t, buy, ride, kind in sts:
                if kind == "buy_long":
                    rows.append(f"· 第{n + 1}段 {t}：购买「{buy}」，实际乘坐「{ride}」（买长乘短，勿坐过站）")
                else:
                    rows.append(f"· 第{n + 1}段 {t}：分两段购票「{buy}」（同一车次续乘）")
            extra = "\n\n购票要点：\n" + "\n".join(rows)
        price = planner.fmt_price(r)
        price_line = ("\n\n预计价格：" + price +
                      (f"（{planner.PRICE_NOTE}）" if price != "机票另询" else "（免登录数据无机票价格）"))
        self._set_verdict(f"{head}\n{body}" + (("\n\n" + "\n".join(notes)) if notes else "") + extra + price_line)

    def _fill_routes(self, routes, notes, map_dropped=0, ticket_dropped=0, tinfo=None, strategies=None):
        self._all_routes, self._all_notes = routes, notes
        self._fill_map_dropped, self._fill_ticket_dropped = map_dropped, ticket_dropped
        self._all_strategies = strategies or {}
        self._ticket_info = tinfo
        self.filter_x, self.filter_kind, self.sort_kind = set(), None, None
        self._build_filters()
        if not routes:
            self.routes, self.route_notes = [], {}
            self.tree.delete(*self.tree.get_children())
            self.route_cnt.config(text="")
            if tinfo and tinfo[0]:
                self._set_verdict(f"已校验余票：{tinfo[0]} 条路线的某一段当前无票，已全部剔除。"
                                  f"可换个日期、放宽换乘范围或提高搜索预算再试。")
            else:
                self._set_verdict("未找到符合条件的路线(可提高搜索预算或放宽换乘上限; 换乘间隔不足地图最快通行时间者已被剔除)。")
            return
        self._apply_filter()

    def _pill(self, bar, text, active, cmd):
        """筛选胶囊：选中=实底白字，未选中=淡橘底深橘字"""
        b = RBtn(bar, text, cmd,
                 bg=C["accent"] if active else C["accent_soft"],
                 fg="#ffffff" if active else C["accent_d"],
                 font=(F, 9, "bold"), padx=12, pady=4)
        b.pack(side="left", padx=(0, 6))
        return b

    def _build_filters(self):
        """按结果实际包含的类型与换乘次数生成胶囊：直飞/铁路/空铁联运 × 直达/N次换乘"""
        kinds = {route_kind(r) for r in self._all_routes}
        for w in self.kind_bar.winfo_children():
            w.destroy()
        self._pill(self.kind_bar, "全部", self.filter_kind is None, lambda: self._set_kind(None))
        for k, name in (("air", "直飞"), ("rail", "铁路"), ("mixed", "空铁联运")):
            if k in kinds:
                self._pill(self.kind_bar, name, self.filter_kind == k, (lambda v=k: self._set_kind(v)))
        for w in self.filter_bar.winfo_children():
            w.destroy()
        self._pill(self.filter_bar, "全部", not self.filter_x, lambda: self._toggle_filter(None))
        for k in sorted({len(r) - 1 for r in self._all_routes}):
            self._pill(self.filter_bar, "直达" if k == 0 else f"{k} 次换乘",
                       k in self.filter_x, (lambda v=k: self._toggle_filter(v)))
        for w in self.sort_bar.winfo_children():
            w.destroy()
        for k, name in ((None, "默认"), ("G", "高铁优先"), ("D", "动车优先")):
            self._pill(self.sort_bar, name, self.sort_kind == k, (lambda v=k: self._set_sort(v)))

    def _set_sort(self, k):
        """车型优先排序：默认(原顺序) / 高铁优先 / 动车优先。排序在本地完成，不联网"""
        if k == self.sort_kind:
            return
        self.sort_kind = k
        self._build_filters()
        self._apply_filter()

    def _set_kind(self, k):
        """切换路线类型（直飞/铁路/空铁联运）：只重绘列表，不重新枚举"""
        if k == self.filter_kind:
            return
        self.filter_kind = k
        self._build_filters()
        self._apply_filter()

    def _toggle_filter(self, x):
        """换乘次数多选：点一下加入/移出已选档位；点『全部』清空（= 不限）。
        例如同时选中『直达』与『1 次换乘』即可只看这两档。只重绘列表，不重新枚举。"""
        if x is None:
            self.filter_x = set()
        elif x in self.filter_x:
            self.filter_x.discard(x)
        else:
            self.filter_x.add(x)
        self._build_filters()
        self._apply_filter()

    def _apply_filter(self):
        idx = filter_indices(self._all_routes, self.filter_x, self.filter_kind)
        if self.sort_kind:      # 车型优先：本地重排（稳定排序，同分保持枚举原序）
            idx = sorted(idx, key=lambda i: priority_key(self._all_routes[i], self.sort_kind))
        self.routes = [self._all_routes[i] for i in idx]
        self.route_notes = {j: self._all_notes.get(i) for j, i in enumerate(idx)}
        self.route_strategies = {j: self._all_strategies.get(i) for j, i in enumerate(idx)}
        self.tree.delete(*self.tree.get_children())
        for j, i in enumerate(idx):
            r = self._all_routes[i]
            head, _body = planner.fmt_route(r)
            trains = "→".join(l["train"].split("/")[0] for l in r)
            d = r[0]["dep"] % 1440
            day = r[0]["dep"] // 1440 + 1
            sts = self._all_strategies.get(i) or []
            tag = " · 买长乘短" if any(x[4] == "buy_long" for x in sts) else (" · 同车分段" if sts else "")
            self.tree.insert("", "end", iid=str(j), tags=("odd",) if j % 2 else (),
                             values=(len(r) - 1, head.split("·")[-1].strip(), trains,
                                     f"{r[0]['frm']} 第{day}天 {d // 60:02d}:{d % 60:02d} 出发{tag}",
                                     planner.fmt_price(r), "查余票"))
        total, shown = len(self._all_routes), len(self.routes)
        kd = {"air": 0, "rail": 0, "mixed": 0}
        xd = {}
        for r in self._all_routes:
            kd[route_kind(r)] += 1
            k = len(r) - 1
            xd[k] = xd.get(k, 0) + 1
        kparts = " · ".join(f"{name} {kd[k]}" for k, name in
                            (("air", "直飞"), ("rail", "铁路"), ("mixed", "空铁联运")) if kd[k])
        xparts = " · ".join(f"{'直达' if k == 0 else str(k) + '次换乘'} {v}" for k, v in sorted(xd.items()))
        picked = "、".join("直达" if k == 0 else f"{k}次换乘" for k in sorted(self.filter_x))
        active = bool(self.filter_x) or self.filter_kind is not None
        cur = f"，当前显示 {shown} 条" if active else ""
        if picked:
            cur += f"（已选 {picked}）"
        drop_parts = []
        if self._fill_map_dropped:
            drop_parts.append(f"{self._fill_map_dropped} 条因换乘间隔不足被剔除")
        if self._fill_ticket_dropped:
            drop_parts.append(f"{self._fill_ticket_dropped} 条因某段无票被剔除")
        drop = ("，另有 " + "、".join(drop_parts)) if drop_parts else ""
        srt = "" if not self.sort_kind else f"，已按{'高铁' if self.sort_kind == 'G' else '动车'}优先排序"
        ticket = ""
        ti = getattr(self, "_ticket_info", None)
        if ti:
            ticket = f"，余票校验剔除 {ti[0]} 条无票段路线({ti[3]}s)"
            if ti[1]:
                ticket += f"、{ti[1]} 条因限流/无返回未校验"
            if ti[2]:
                ticket += f"、{ti[2]} 条超出校验上限未查"
        self.route_cnt.config(text=f"{shown} 条" if active else f"{total} 条")
        self._set_verdict(f"共 {total} 条路线（{kparts}｜{xparts}）{cur}{drop}{srt}{ticket}。"
                          f"点上方胶囊可按类型、换乘范围组合筛选，并可选择车型优先排序；"
                          f"点行尾『查余票』查看各车次席位与票量。")

    def _check_lines(self, route, res, date):
        """余票结果的文本行（结论区与独立窗口共用同一份内容）"""
        lines = [f"查询日期 {date}  |  " + planner.fmt_route(route)[0], ""]
        for k, info in enumerate(res["legs"]):
            leg = info["leg"]; d, a = leg["dep"] % 1440, leg["arr"] % 1440
            if leg.get("mode") == "air":
                lines.append(f"{planner.circ(k)} ✈ {leg['frm']}→{leg['to']}  最早可乘{d // 60:02d}:{d % 60:02d}")
                lines.append(f"    购买区间: {info['buy']}   {info['note']}")
            else:
                lines.append(f"{planner.circ(k)} {leg['train']:9s} {leg['frm']}→{leg['to']}  {d // 60:02d}:{d % 60:02d}→{a // 60:02d}:{a % 60:02d}")
                seats = "  ".join(f"{s}:{v}" for s, v in info["seats"].items())
                lines.append(f"    购买区间: {info['buy'] or '-'}   可购席别: {seats or '-'}   {info['note']}")
                pe = planner.estimate_leg_price(leg)
                p, seat = planner.cached_price(leg["train"], leg["frm"], leg["to"])
                if p:
                    lines.append(f"    实际票价: {seat} ¥{p}")
                elif pe:
                    lines.append(f"    预计票价: 约 ¥{pe}（估算）")
                st = info.get("strategy")
                ride = info.get("ride") or f"{leg['frm']}→{leg['to']}"
                if st == "buy_long":
                    lines.append(f"    ⚠ 买长乘短：{leg['train']} 购买「{info.get('buy')}」，"
                                 f"实际乘坐「{ride}」——两头多买的站不要坐过/坐错")
                elif st == "split":
                    lines.append(f"    ⚠ 同车分段：{leg['train']} 需购买「{info.get('buy')}」共 2 张票，"
                                 f"同一车次中途站换票续乘")
            if k < len(route) - 1:
                gap = route[k + 1]["dep"] - leg["arr"]
                typ, _ = planner.transfer_type(leg, route[k + 1])
                tname = {"same_train": "同车换乘(同车次分段购票, 等待0分)", "same_station": "同站换乘",
                         "same_city": "同城换乘(已按地图通行时间校验)", "air_link": "空铁联运(已按地图通行时间+安检余量校验)",
                         "other": "换乘"}[typ]
                lines.append(f"    └ {tname} 等待{gap // 60}小时{gap % 60:02d}分")
        lines.append("")
        tot, exact, air = planner.route_price(route)
        if tot:
            lines.append((f"实际总价: ¥{tot}" if exact else f"预计总价: 约 ¥{tot}")
                         + ("+机票" if air else "")
                         + ("" if exact else f"（{planner.PRICE_NOTE}）"))
        elif air:
            lines.append("预计总价: 机票价格请以购票平台为准")
        if res["ok"]:
            lines.append(f"✅ 全程有票 — 共 {len(route)} 张车票, 按上面'购买区间'下单即可")
        else:
            lines.append(f"❌ 第{res['fail'] + 1}段无票 → 整条路线当前不可行(可试其他路线/候补/换日期)")
        return lines

    def _fill_check(self, route, res, date):
        lines = self._check_lines(route, res, date)
        self._set_verdict("\n".join(lines))
        self._show_check_window(route, res, date, lines)

    def _show_check_window(self, route, res, date, lines):
        """余票结果独立窗口：查询完成后自动弹出，可滚动、可选中复制"""
        w = getattr(self, "_chk_win", None)
        if w is not None:
            try:
                if w.winfo_exists():
                    w.destroy()          # 旧结果窗直接替换，避免窗口越开越多
            except tk.TclError:
                pass
        w = tk.Toplevel(self.root)
        w.title("余票查询结果 — " + planner.fmt_route(route)[0])
        w.geometry("700x540+%d+%d" % (self.root.winfo_x() + 80, self.root.winfo_y() + 50))
        w.minsize(520, 380)
        w.configure(bg=C["surface"])
        head = tk.Frame(w, bg=C["surface"]); head.pack(fill="x", padx=18, pady=(16, 0))
        ok = res["ok"]
        lbl(head, "✅ 全程有票" if ok else "❌ 有段无票", C["accent_d"] if ok else C["red"], 12, True).pack(side="left")
        lbl(head, "  %s  |  %s" % (date, planner.fmt_route(route)[0]), C["muted"], 9).pack(side="left")
        txt = tk.Text(w, bg=C["well"], fg=C["log_fg"], relief="flat", font=("Consolas", 10),
                      state="normal", padx=14, pady=12, wrap="word",
                      selectbackground=C["accent_soft"], selectforeground=C["accent_d"],
                      spacing1=2, spacing3=3)
        sp = ttk.Scrollbar(w, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sp.set)
        sp.pack(side="right", fill="y", padx=(0, 12), pady=12)
        txt.pack(fill="both", expand=True, padx=(18, 4), pady=(10, 10))
        txt.insert("end", "\n".join(lines))
        txt.config(state="disabled")
        bf = tk.Frame(w, bg=C["surface"]); bf.pack(fill="x", padx=18, pady=(0, 14))
        soft_btn(bf, "关闭", w.destroy).pack(side="right")
        self._chk_win = w

    def _set_verdict(self, text):
        self.verdict.config(state="normal")
        self.verdict.delete("1.0", "end")
        self.verdict.insert("end", text)
        self.verdict.config(state="disabled")

    def _sync_log(self):
        lb = self.logbox
        if lb is None:
            return
        try:
            if not lb.winfo_exists():
                self.logbox = None     # 设置窗口被关闭: 日志继续在后台记录, 重开时整体回显
                return
        except tk.TclError:
            self.logbox = None
            return
        with LOG_LOCK:
            if len(S["log"]) == self._log_n:
                return
            lines = list(S["log"])
        lb.config(state="normal")
        lb.delete("1.0", "end")
        lb.insert("end", "\n".join(lines))
        lb.see("end")
        lb.config(state="disabled")
        self._log_n = len(lines)

    # ---------- 窗口：全屏切换（F11 / Esc） ----------
    def toggle_fullscreen(self, event=None):
        self._fs = not getattr(self, "_fs", False)
        try:
            self.root.attributes("-fullscreen", self._fs)
        except tk.TclError:
            self._fs = False
        return "break"

    def exit_fullscreen(self, event=None):
        if getattr(self, "_fs", False):
            self._fs = False
            try:
                self.root.attributes("-fullscreen", False)
            except tk.TclError:
                pass
        return "break"

    def _read_state(self):
        """state.json / timing.json / 到期判断 —— 文件损坏时回退默认值，绝不能让界面起不来"""
        st = scrape._load_json(DATA / "state.json", {})
        tm = scrape._load_json(DATA / "timing.json", {})
        try:
            due = scrape.due_mode()
        except Exception:
            due = None
        return st, tm, due

    def poll(self):
        # 任何一轮刷新出错都不能终止 after 链，否则整个界面会假死
        try:
            self._poll_once()
        except Exception as e:
            log("界面刷新出错: " + repr(e))
        finally:
            self.root.after(200, self.poll)

    def _poll_once(self):
        self._tick += 1
        if self._tick % 25 == 0:   # 状态文件每 5 秒读一次
            self._st_cache = self._read_state()
        if self._tick % 150 == 0:  # 目录容量每 30 秒统计一次（2100+ 文件约 60ms，别每 5 秒扫）
            self.refresh_sizes()
        st, tm, due = self._st_cache
        c = scrape.cfg()
        self.info["lf"].config(text=st.get("last_full", "无"))
        self.info["li"].config(text=st.get("last_inc", "无"))
        self.info["nf"].config(text=_safe_date(st.get("last_full"), c["full_days"]))
        self.info["ni"].config(text=_safe_date(st.get("last_inc"), c["inc_days"]))
        self.avg_lbl.config(text="各站平均用时(用于估时): " + (" · ".join(f"{k} {v}s" for k, v in tm.items()) if tm else "首次运行后自动学习"))
        if S["running"]:
            txt = ("自动(到期触发)" if S["auto"] else "手动") + " · " + MODE_TXT[S["mode"]]
        elif due:
            auto = "将自动执行" if scrape.cfg().get("auto_check", True) else "自动执行已关闭(设置)"
            txt = "⚠ " + {"full": "全量", "inc": "增量"}[due] + "抓取已到期, " + auto
        else:
            c = scrape.cfg()
            txt = f"自动检查: 无到期任务(全量每{c['full_days']}天 / 增量每{c['inc_days']}天, 间隔见设置)"
        self.due_lbl.config(text=txt)
        self.dot.itemconfig(self.dot_circle, fill=C["green"] if S["running"] else C["disabled"])
        self.status_lbl.config(text=(MODE_TXT[S["mode"]] + " 运行中") if S["running"] else "空闲",
                               fg=C["green"] if S["running"] else C["muted"])
        for b in self.buttons.values():
            b.set_enabled(not S["running"])
        self.b_search.set_enabled(not S["running"])
        self.b_check.set_enabled(not S["running"] and bool(self.routes))
        show_ok = S["running"] and self.overlay_hidden
        for b in self.b_show_list:
            b.set_enabled(show_ok)
        for b in self.mgmt_btns:
            b.set_enabled(not S["running"])
        self._sync_log()
        if S.get("pending"):
            kind, payload = S.pop("pending")
            try:
                if kind == "routes":
                    self._fill_routes(*payload)
                elif kind == "check":
                    self._fill_check(*payload)
                elif kind == "error":
                    self._set_verdict(f"任务失败（{payload[0]}）: {payload[1]}\n"
                                      f"可稍后重试；运行日志在设置窗口中查看。")
                elif kind == "cancelled":
                    self._set_verdict("任务已中断。已获取的数据会保留（缓存/快照不会丢），"
                                      "可调整参数后重新开始。")
            except Exception as e:
                log("界面刷新出错: " + repr(e))
        if S["running"]:
            if self.overlay is None or not self.overlay.winfo_exists():
                self._open_overlay()
            self._upd_overlay()
        elif self.overlay is not None:
            self._close_overlay()

    # ---------- 进度窗口(独立/可移动/可关闭) ----------
    def _open_overlay(self):
        w = tk.Toplevel(self.root)
        w.title("任务进度 — " + MODE_TXT.get(S["mode"], ""))
        w.geometry("540x360+%d+%d" % ((self.root.winfo_screenwidth() - 540) // 2, (self.root.winfo_screenheight() - 380) // 2))
        w.resizable(True, True)
        w.minsize(460, 320)
        w.configure(bg=C["surface"])
        w.protocol("WM_DELETE_WINDOW", self._hide_overlay)  # 点X=隐藏窗口, 任务继续
        w.pct = tk.Label(w, text="0%", bg=C["surface"], fg=C["accent_d"], font=("Segoe UI", 34, "bold"))
        w.pct.pack(pady=(22, 0))
        w.eta_lbl = tk.Label(w, text="", bg=C["surface"], fg=C["fg"], font=(F, 10, "bold"))
        w.eta_lbl.pack(pady=(2, 10))
        w.bar = ttk.Progressbar(w, style="p.Horizontal.TProgressbar", maximum=100, value=0, length=452)
        w.bar.pack()
        w.cur_lbl = tk.Label(w, text="", bg=C["surface"], fg=C["muted"], font=(F, 9))
        w.cur_lbl.pack(pady=(10, 0))
        w.minilog = tk.Text(w, height=5, bg=C["well"], fg=C["log_fg"], relief="flat",
                            font=("Consolas", 8), state="disabled", padx=12, pady=8,
                            spacing1=1, spacing3=2)
        w.minilog.pack(padx=44, pady=(12, 8), fill="x")
        bf = tk.Frame(w, bg=C["surface"]); bf.pack(pady=(2, 6))
        self.b_cancel = RBtn(bf, "中断任务", self.on_cancel, bg=C["red"], padx=26, pady=8)
        self.b_cancel.pack()
        tk.Label(w, text="中断会在当前请求结束后生效；关闭本窗口不会中止任务，可在主界面点「显示进度窗口」找回",
                 bg=C["surface"], fg=C["muted"], font=(F, 8)).pack(pady=(0, 12))
        self.overlay, self.overlay_hidden = w, False

    def on_cancel(self):
        """中断抓取 / 枚举 / 余票查询等后台任务"""
        if not S["running"]:
            return
        planner.set_cancel(True)
        log("已请求中断，正在停止…")
        try:
            self.b_cancel.set_enabled(False)
        except Exception:
            pass

    def _upd_overlay(self):
        w = self.overlay
        elapsed = time.perf_counter() - S["t0"]
        done = min(S["i"], S["total"])
        if done >= 3:  # 已完成3步以上: 按实际逐步均速外推, 限流/提速都会自我校准
            eta = max(0.0, elapsed / done * (S["total"] - done))
        else:
            eta = max(0.0, S["est"] - elapsed)
        pct = max(0, min(100, int(done / S["total"] * 100))) if S["total"] else 0
        w.pct.config(text=f"{pct}%")
        w.eta_lbl.config(text=f"预计剩余 {fmt(eta)}　·　预计总用时 {fmt(S['est'])}")
        w.bar.config(value=pct)
        api = planner.api_state()
        if api.get("cooldown"):
            src = f" · 接口限流冷却 {api['cooldown']}s（本轮用缓存）"
        else:
            src = f" · 12306接口 {api['used']} 次" + ("（已降级）" if api["degraded"] else "")
        w.cur_lbl.config(text=f"已完成 {done}/{S['total']} 步 · 已用时 {fmt(elapsed)} · {planner.current_interval()}s/请求(自适应)" + src)
        with LOG_LOCK:
            tail = list(S["log"][-4:])
        w.minilog.config(state="normal")
        w.minilog.delete("1.0", "end")
        w.minilog.insert("end", "\n".join(tail))
        w.minilog.config(state="disabled")

    def _hide_overlay(self):
        if self.overlay is not None and self.overlay.winfo_exists():
            self.overlay.withdraw()
        self.overlay_hidden = True

    def _show_overlay(self):
        if self.overlay is not None and self.overlay.winfo_exists():
            self.overlay.deiconify()
            self.overlay.lift()
            self.overlay_hidden = False

    def _on_close(self):
        """关窗：有任务先确认；退出前释放抓取锁，避免下次启动被 30 分钟残留锁挡住。"""
        if S["running"]:
            if not messagebox.askyesno("任务进行中",
                                       "当前任务还在运行。\n退出会中断任务，且可能留下未写完的数据。\n确定退出?"):
                return
            planner.set_cancel(True)
        try:
            planner.fetch_lock_release()
        except Exception:
            pass
        self.root.destroy()

    def _close_overlay(self):
        try:
            self.overlay.destroy()
        except Exception:
            pass
        self.overlay, self.overlay_hidden = None, False
        self.b_cancel = None

def main():
    DATA.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    try:
        App(root)
    except Exception:
        DATA.mkdir(parents=True, exist_ok=True)
        (DATA / "app.log").write_text(traceback.format_exc(), "utf-8")
        try:      # 窗口式 exe 看不到 stdout，必须弹窗，否则用户只会看到"双击没反应"
            messagebox.showerror("路线程序启动失败",
                                 "启动时出错，已写入 data\\app.log。\n"
                                 "常见原因：data\\state.json / timing.json 损坏，"
                                 "删除这两个文件后重试。")
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
        return
    root.mainloop()

def _selftest():
    """无界面自检(--selftest): 验证运行环境是否自洽——tkinter 可导入、码表可读、
    车站搜索可用、C++ 统计器可用或纯 Python 兜底可用。全程不联网也能跑
    (码表已随包附带 cache/web/station_name.js)。结果打印并同时写 selftest.txt
    (Windows 窗口式 exe 看不到 stdout, 以文件为准)。"""
    lines, say = [], (lambda s: (lines.append(s), print(s)))
    say("platform=%s frozen=%s" % (sys.platform, getattr(sys, "frozen", False)))
    ok = True
    try:
        import tkinter
        say("tkinter=%s" % tkinter.TkVersion)
    except Exception as e:
        say("tkinter FAIL: %r" % e); ok = False
    try:
        import planner
        c = planner.codes()
        say("codes=%d 站" % len(c["tel"]))
        hits = planner.search_stations("bjn", limit=3)
        say("search bjn -> %s" % "、".join(h[0] for h in hits))
        ok = ok and len(c["tel"]) > 1000 and bool(hits)
    except Exception as e:
        say("planner FAIL: %r" % e); ok = False
    try:
        import scrape
        say("stat_bin=%s" % (scrape._stat_bin() or "(无, 纯Python兜底)"))
        say("stat_out=%s" % scrape._stat_text(
            b"<html><title>t</title><tr><a href=#>G101</a></tr></html>", "utf-8"))
    except Exception as e:
        say("scrape FAIL: %r" % e); ok = False
    say("SELFTEST %s" % ("PASS" if ok else "FAIL"))
    try:
        (HERE / "selftest.txt").write_text("\n".join(lines) + "\n", "utf-8")
    except OSError:
        pass
    return 0 if ok else 1

if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    try:
        main()
    except Exception:
        DATA.mkdir(parents=True, exist_ok=True)
        (DATA / "app.log").write_text(traceback.format_exc(), "utf-8")
