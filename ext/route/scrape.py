# scrape.py — 免登录数据源巡检(Python抓取调度 + C++解析统计), 可独立CLI运行, 也可被 app.py 调用
# 用法: python -X utf8 scrape.py --full | --inc | --stale    (站点间间隔0.5秒)
# 存储: data\full\<时间戳>\ 全量 | data\inc\<时间戳>\ 增量 | data\stale\<时间戳>\ 停运核对
#       data\latest\ 最新基准 | data\state.json 运行时间 | data\timing.json 各站平均用时(估时用)
#
# 站点取舍: 只保留真正产出数据的两个源。
#   huochepiao — 路线枚举的时刻数据源(站站查询/车次经停/车站经停), planner 全靠它
#   aeroview   — 机场列表(机场名/城市/经纬度), 供空铁联运与地图校验
# 历史版本里的 qunar / ctrip 只是抓首页喂给 stat.exe 数标签打日志, 既不解析也不被 planner
# 使用, 属空转请求, 已移除。
#
# 外部来源与许可: 本文件只用标准库, 无第三方代码. 抓取的两个站点(火车票网 huochepiao /
#   飞常准 aeroview)均为非授权页面数据, 仅个人研究用途, 不可再分发抓取结果;
#   完整清单与条款说明见 planner.py 文件头的「外部来源与许可」第 4/6 条.
import subprocess, time, urllib.request, urllib.parse, pathlib, json, re, sys, os, shutil, hashlib
import planner  # 复用其挑战客户端: 火车票网全站现已启用'执行JS设Cookie'门, 普通请求会被断连

HERE = pathlib.Path(sys.executable).parent if getattr(sys, "frozen", False) else pathlib.Path(__file__).parent
DATA = HERE / "data"

# pythonw / 计划任务下 sys.stdout/stderr 为 None, print 会抛 "lost sys.stdout" 直接崩掉任务
# (实测 exit 1, state.json 不更新)。兜底: 重定向到覆盖式日志文件, 有控制台时不受影响。
if sys.stdout is None or sys.stderr is None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        _LOGF = open(DATA / "schedule_last_run.log", "w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or _LOGF
        sys.stderr = sys.stderr or _LOGF
    except OSError:
        _null = open(os.devnull, "w", encoding="utf-8")
        sys.stdout = sys.stdout or _null
        sys.stderr = sys.stderr or _null

UA = planner.UA
Q = lambda s: urllib.parse.quote(s.encode("gbk"))
SITES = {"huochepiao": (f"http://search.huochepiao.com/chaxun/result.asp?txtChuFa={Q('北京')}&txtDaoDa={Q('上海')}&Submit={Q('站站查询')}", "gbk"),
         "aeroview": ("https://aeroview.variflight.com/api/v1/home", "utf-8")}
STOP_URL = "http://www.huochepiao.com/tingyun/"
EVENT = lambda e: None  # 进度回调, app.py 会注入: {"site","phase","sec"}

def _timing():
    return _load_json(DATA / "timing.json", {})

def _load_json(path, default):
    """读状态 JSON：缺失/损坏/带 BOM 都返回 default，不让状态文件毁掉界面。"""
    try:
        obj = json.loads(pathlib.Path(path).read_text("utf-8-sig"))
    except Exception:
        return default
    return obj if isinstance(obj, type(default)) else default

def _atomic_write_json(path, obj):
    """同盘临时文件 + 替换：进程被杀/断电不会留下半截 JSON。"""
    path = pathlib.Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, path)
    except OSError:
        pass

# ---------- 用户设置(持久化 data\config.json): 抓取间隔等 ----------
CFG_F = DATA / "config.json"
_CFG = [None]
_CFG_DEFAULT = {"full_days": 180, "inc_days": 90, "auto_check": True,
                "api_interval": 0.3, "log_keep": 60, "verify_ticket": True,
                "html_fallback": False,
                "last_o": "", "last_d": "", "last_min": 0, "last_max": 2, "last_date": ""}

def cfg():
    """读用户设置; 未知键忽略, 缺的键补默认值。app.py 与本模块共用这一份。"""
    if _CFG[0] is None:
        d = dict(_CFG_DEFAULT)
        try:
            raw = json.loads(CFG_F.read_text("utf-8-sig"))
            if isinstance(raw, dict):
                d.update({k: v for k, v in raw.items() if k in d})
        except Exception:
            pass
        _CFG[0] = d
    return _CFG[0]

def cfg_save():
    _atomic_write_json(CFG_F, cfg())

def due_mode():
    st = _load_json(DATA / "state.json", {})
    def age(k):
        try:
            return time.time() - time.mktime(time.strptime(st[k], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            return None
    c = cfg()
    a_full, a_inc = age("last_full"), age("last_inc")
    if a_full is None or a_full >= c["full_days"] * 86400:
        return "full"
    if a_inc is None or a_inc >= c["inc_days"] * 86400:
        return "inc"
    return None

def _mirror_cache(url, body):
    """把现场抓到的页面同步写进 planner 的页面缓存(按 url 的 md5)。
    快照目录(data/full|inc|latest)只是存档; 路线枚举真正读取的是 schedule/cache。
    两边打通后, 抓过的任意 URL 在枚举时都能直接命中缓存, 不再重复联网。"""
    try:
        c = planner.CACHE / (hashlib.md5(url.encode("utf-8")).hexdigest() + ".html")
        if c.exists():
            return
        c.parent.mkdir(parents=True, exist_ok=True)
        c.write_bytes(body)
    except OSError:
        pass

def _stat_bin():
    """定位 C++ 统计器: 打包目录(_MEIPASS) > exe 目录 > 源码目录; 都没有则用 g++ 现场编译一次。
    Windows 文件名 stat.exe; 其他系统 stat_helper(避免与 coreutils 的 /usr/bin/stat 撞名)。
    返回 None = 不可用, 调用方走纯 Python 兜底(_stat_text), 任何平台都能独立运行。"""
    exe = "stat.exe" if os.name == "nt" else "stat_helper"
    dirs = []
    if getattr(sys, "frozen", False):
        me = getattr(sys, "_MEIPASS", None)
        if me:
            dirs.append(pathlib.Path(me))
        dirs.append(pathlib.Path(sys.executable).parent)
    dirs.append(pathlib.Path(__file__).parent)
    for d in dirs:
        p = d / exe
        if p.exists():
            return p
    src = pathlib.Path(__file__).parent / "stat.cpp"   # 源码/绿色版首跑: 有编译器就现场编一个
    if src.exists() and shutil.which("g++"):
        out = dirs[-1] / exe
        try:
            subprocess.run(["g++", "-O2", "-std=c++17", "-o", str(out), str(src)],
                           check=True, capture_output=True, timeout=180)
            return out
        except Exception:
            pass
    return None

def _stat_text(body, enc):
    """stat.cpp 的纯 Python 等价实现(输出格式一致), 无编译器/无二进制时兜底。"""
    h = body.decode(enc, "replace")
    a, b = h.find("<title>"), h.find("</title>")
    raw_t = h[a + 7:b][:120] if 0 <= a < b else h[:48]
    t = re.sub(r"[\x00-\x1f]", " ", raw_t)
    trainlike = len(re.findall(r"\b[GDCZTK][0-9]{1,4}\b", h))
    return (f"{t} | tr={h.count('<tr')} | a={h.count('<a ')} | "
            f"trainlike={trainlike} | bytes={len(body)}")

def _stat_report(body, enc):
    sb = _stat_bin()
    if sb is not None:
        try:
            return subprocess.run([str(sb)], input=body, capture_output=True, timeout=60
                                  ).stdout.decode(enc, "replace").strip() or _stat_text(body, enc)
        except Exception:
            pass
    return _stat_text(body, enc)

def fetch(url, enc, dest):
    planner._ck()       # 用户中断：每个站点抓取前响应
    EVENT({"site": dest.stem, "phase": "start"})
    t = time.perf_counter()
    body = b""
    for i in range(3):  # 限流/断连退避重试: 2s → 5s → 8s（固定 2s 重试容易在风控窗口内硬撞）
        body = planner.smart_get(url)
        if len(body) > 1200:
            break
        time.sleep(2 + i * 3)
    if len(body) <= 1000:
        raise RuntimeError(f"站点连接失败(已重试, 可能触发限流, 请稍后再试): {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    _mirror_cache(url, body)
    dt = time.perf_counter() - t
    DATA.mkdir(parents=True, exist_ok=True)
    tm = _timing()
    prev = tm.get(dest.stem)
    tm[dest.stem] = round(dt if prev is None else prev * 0.7 + dt * 0.3, 3)
    _atomic_write_json(DATA / "timing.json", tm)
    stat = _stat_report(body, enc)
    print(f"  {dest.stem:11s} {dt:5.2f}s  {stat}")
    EVENT({"site": dest.stem, "phase": "done", "sec": dt})
    return body

def grab(names, sub, key):
    # 跨进程互斥: GUI 自动抓取 / 计划任务 / 初版数据脚本同时跑会叠加请求频率, 徒增限流风险
    if not planner.fetch_lock_acquire("scrape:" + sub):
        print("  另一实例正在抓取, 跳过本轮", flush=True)
        return False
    try:
        folder = DATA / sub / time.strftime("%Y%m%d_%H%M%S")
        (DATA / "latest").mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        for i, n in enumerate(names):
            planner._ck()
            if i:
                time.sleep(0.5)  # 请求间隔0.5秒
            url, enc = SITES[n]
            body = fetch(url, enc, folder / f"{n}.{'json' if 'api' in url else 'html'}")
            (DATA / "latest" / f"{n}.{'json' if 'api' in url else 'html'}").write_bytes(body)
        st = _load_json(DATA / "state.json", {})
        st[key] = time.strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(DATA / "state.json", st)
        print(f"[{sub}] {len(names)}站 总计 {time.perf_counter() - t0:.2f}s -> {folder}")
        return True
    finally:
        planner.fetch_lock_release()

def tkey(s):
    return (s[0], int(s[1:]))

def stale():
    planner._ck()
    if not planner.fetch_lock_acquire("scrape:stale"):
        print("  另一实例正在抓取, 跳过本轮", flush=True)
        return False
    try:
        folder = DATA / "stale" / time.strftime("%Y%m%d_%H%M%S")
        base = DATA / "latest" / "huochepiao.html"
        if not base.exists():
            print("无基准数据, 请先运行 --full 或 --inc")
            return False
        old = set(re.findall(r">([GDCZTK]\d{1,4})<", base.read_bytes().decode("gbk", "replace")))
        body = fetch(*SITES["huochepiao"], folder / "huochepiao.html")
        new = set(re.findall(r">([GDCZTK]\d{1,4})<", body.decode("gbk", "replace")))
        gone, add = sorted(old - new, key=tkey), sorted(new - old, key=tkey)
        print(f"  疑似停运/调离(基准有现无 {len(gone)}趟, 样本区间北京-上海): {' '.join(gone) or '无'}")
        print(f"  新增/恢复(基准无现有 {len(add)}趟): {' '.join(add) or '无'}")
        time.sleep(0.5)
        try:  # 停运公告页为尽力而为: 被反爬/限流时不中断整个核对任务
            ty = fetch(STOP_URL, "gbk", folder / "tingyun.html")
        except Exception as e:
            ty = b""
            print(f"  停运公告页获取失败({str(e)[:60]}), 跳过")
        if len(ty) < 2000:
            print("  停运公告页有JS反爬, 本次跳过(浏览器可开 http://www.huochepiao.com/tingyun/)")
        else:
            print("  停运公告:", re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", ty.decode("gbk", "replace")))[:400])
        return True
    finally:
        planner.fetch_lock_release()

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--full"
    if mode == "--full":
        grab(list(SITES), "full", "last_full")
    elif mode == "--inc":
        grab(["huochepiao", "aeroview"], "inc", "last_inc")
    elif mode == "--stale":
        stale()
    else:
        print("用法: scrape.py --full 全量 | --inc 增量 | --stale 停运/调整核对")

if __name__ == "__main__":
    main()
