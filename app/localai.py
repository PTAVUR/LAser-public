"""本地小模型（Sub-LAser）：硬件探测、CPU/GPU 比例规划、速度预估与实测拟合、旁挂服务启停。

## 它是什么

Sub-LAser 是另一个仓库里训练出来的 Gemma 4 E2B 特化模型（状态压缩 / 失败归因 /
请求等价判定三个 LoRA）。它**不是**大模型，也**不做逐字生成** —— 每次只跑一遍前向，
取末位 logits 做闭集判断。所以这里的"token 速度"指的是**每秒处理多少 token**
（前向吞吐），不是"每秒吐多少字"。两边用同一个口径，数字才能对上。

## 为什么要有这一层

模型 4bit 权重约 7.6 GB，8 GB 的笔记本显卡装不下全部：unsloth 的 `auto` 会把
33/35 层放到内存里，逐 token 慢到不可用。所以"放多少层在 GPU"必须交给用户调 ——
这就是设置页那根 0~100% 的推拉条。这一层负责：

1. 探测硬件（CPU 线程数、内存、显存）—— 优先用 NVIDIA 独显；**只有核显时**
   才允许把模型放到核显上（用共享内存，选之前会把代价写清楚）；
2. 把"多少层放显存"和"用几个 CPU 线程"换算成具体数字，给出**预计显存 / 内存 / 速度**；
   两个推拉条的最左端都是"自动"（交给推荐值），CPU 线程最多到 `总线程数 - 4`；
3. 起停那个常驻服务（StateService，:8791，/compress /diagnose /equivalent /stats）；
4. **记录实测**：每次跑完把（比例, 实测 tok/s）追加到 `workspace/local_ai_speed.jsonl`，
   用分段插值拟合，下次预估用实测而不是拍脑袋。

## 为什么速度模型是线性的

每生成（这里是"每处理"）一个 token，都要把**全部权重**读一遍。设 GPU 上那部分
耗时 `t_gpu`、CPU 上那部分 `t_cpu`，则 `t = t_gpu + t_cpu`，而两者都正比于
各自持有的权重字节数 —— 对 cpu_frac 是**严格线性**的。所以拟合两个系数就够了，
不需要更复杂的曲线；实测点多了以后误差主要来自内存带宽波动，而不是模型形状。
"""
from __future__ import annotations

import json
import atexit
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import log
from .childenv import clean_env

# ── 常量：本机无独立显卡时的兜底值，别当成"事实"往外报 ──────────────
DEFAULT_GPU_BW = 384.0      # GB/s，RTX 5060 Laptop 实测口径（见 Sub-LAser bench_local.py）
DEFAULT_CPU_BW = 49.0       # GB/s，DDR5-5600 双通道理论 89.6 × 0.55 实际效率
LAYER_OVERHEAD_GB = 0.55    # 4bit 权重之外的开销：KV cache、激活、CUDA context
SERVICE_TIMEOUT = 240.0     # 冷启动要加载 7.6 GB 权重，8 GB 卡上实测 40~120 秒
# 一次前向平均处理多少 token。曲线报的"token/s"都按这个批量折算，
# 否则不同请求（3 句 vs 20 句）的数字没法比。本机实测约 1743，取整 1700。
N_REF = 1700
IGPU_BW = 80.0              # GB/s，DDR5-5600 双通道给核显的实际可用带宽（估算）
MIN_FREE_THREADS = 4        # CPU 上跑模型时，至少给系统和别的程序留这么多线程
AUTO = 0                    # 两个推拉条最左端的"自动挡"取值
# 推理峰值的显存预算。实测这个 2B/4bit 模型连同 CUDA context、KV cache、
# 临时激活在内应该压在这条线以下；推荐值会守住它，用户仍可手动往上拖。
VRAM_TARGET_GB = 3.0
# 显存用量是**易变**的：8 秒内复用上一次采样，超过就重新问 nvidia-smi。
VRAM_TTL = 8.0
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_LOCK = threading.RLock()
# 起服务是"检查 → 算显存 → Popen"一长串，光靠 _STATE["starting"] 检查会
# 让两个并发请求（界面按钮 + 启动自检）同时走到 Popen，塞两个模型进显存。
_START_LOCK = threading.Lock()
# 程序正在退出：启动中的线程若已经走到 Popen，必须自己把刚拉起的进程收掉，
# 否则主进程退出后它就成了占端口/显存的孤儿（实测退出时 7.6 GB 不释放）。
_STOPPING = threading.Event()
# 本进程确实拉起过服务（含被 shutdown 保留的情况）。atexit 只在它成立时才停，
# 避免测试/纯查询进程退出时还去探一次端口。
_MANAGED = threading.Event()
# 停止代际：每次 stop() +1。启动线程在 Popen 前记下代际，Popen 后发现已变
# 就说明中途点过停止，必须把刚拉起的进程收掉，不能“点停止反而启动了”。
_START_GEN = 0


def _atexit_stop() -> None:
    """控制台关窗/SIGTERM/异常退出都会绕过 lifespan，这里补一层兜底。"""
    try:
        if _MANAGED.is_set() or _STATE.get("proc") is not None:
            shutdown()
    except Exception:  # noqa: BLE001 —— 退出路径不能再抛
        pass


atexit.register(_atexit_stop)
_STATE: dict = {
    "hw": None,            # 硬件探测结果（内存缓存 + 落盘）
    "proc": None,          # 服务进程
    "ready": False,        # 服务是否已就绪
    "last_error": "",
    "starting": False,
    # 实测副产物：最近一次测速时的峰值显存（含启动前的整卡基线）
    "vram_peak": None,
    "vram_base": 0,
    "vram_at": 0.0,      # 上次采显存用的时间戳（易变项，8 秒内复用）
    "logfh": None,       # 子进程日志句柄（stdout/stderr 都指到它，失败才看得出原因）
    "started_at": 0.0,   # 本次启动开始的时刻（算"等了多久"用）
    "phase": "",         # 服务自报的阶段：loading / warming / ready
}


# ──────────────────────────────────────────────────────────── 路径与发现

def home() -> Path:
    """Sub-LAser 仓库根目录。找不到就返回第一个候选（调用方据此报"缺什么"）。

    优先读运行中的 `CONFIG.local_ai_home`：设置页保存后会热更新它，只读
    `os.getenv` 的话要重启程序才生效，用户会以为"填了没保存"。
    """
    cands = []
    raw = ""
    try:
        from .config import CONFIG

        raw = str(getattr(CONFIG, "local_ai_home", "") or "").strip()
    except Exception:  # noqa: BLE001 —— 配置没加载时退回环境变量
        raw = ""
    raw = raw or (os.getenv("LOCAL_AI_HOME") or "").strip()
    try:
        from .config import BASE_DIR, _user_path
        if raw:
            cands.append(_user_path(raw))   # 相对路径按程序目录解析，不跟 cwd 走
        cands += [BASE_DIR / "sub-LAser" / "Sub-LAser",
                  BASE_DIR.parent / "sub-LAser" / "Sub-LAser"]
    except Exception:  # noqa: BLE001 —— 配置没加载时只能按环境变量原样找
        if raw:
            cands.append(Path(raw).expanduser())
        cands.append(Path(__file__).resolve().parent.parent / "sub-LAser" / "Sub-LAser")
    for c in cands:
        try:
            if (c / "tools" / "state_service.py").is_file():
                return c
        except OSError:
            continue
    return cands[0]


def python_exe() -> Path:
    """Sub-LAser 自己的虚拟环境。**不能用 LAser 的**：那边没装 torch。"""
    return home() / ".venv" / "Scripts" / "python.exe"


def model_dir() -> Path:
    return home() / "models" / "base" / "gemma-4-E2B-it-bnb4bit"


def readiness() -> dict:
    """能不能跑。返回 {'ok': bool, 'missing': [人话], 'home': str}。"""
    h = home()
    missing = []
    if not (h / "tools" / "state_service.py").is_file():
        missing.append(f"没找到 Sub-LAser 仓库（找不到 {h / 'tools' / 'state_service.py'}）")
    if not python_exe().is_file():
        missing.append(f"没找到它的 Python 环境（{python_exe()}）")
    if not (model_dir() / "config.json").is_file():
        missing.append(f"没找到本地模型权重（{model_dir()}）")
    return {"ok": not missing, "missing": missing, "home": str(h),
            "python": str(python_exe()), "model": str(model_dir())}


_IGPU_CAP: dict = {}


def _igpu_backend_ready() -> bool:
    """Sub-LAser 的 Python 环境里有没有能跑核显的后端（DirectML）。

    没有的话选核显只会等到一个 "device not found"。与其让用户等 30 秒加载再失败，
    不如提前说清楚该装什么。结果缓存，别每次点都起一个子进程。
    """
    if "ok" in _IGPU_CAP:
        return bool(_IGPU_CAP["ok"])
    ok = False
    try:
        code = ("import importlib.util as u,sys;"
                "sys.stdout.write('1' if u.find_spec('torch_directml') else '0')")
        r = subprocess.run([str(python_exe()), "-c", code],
                           capture_output=True, text=True, timeout=25,
                           cwd=str(home()), env=clean_env(),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        ok = (r.stdout or "").strip().endswith("1")
    except (OSError, subprocess.TimeoutExpired, ImportError):
        ok = False
    _IGPU_CAP["ok"] = ok
    return ok


# ──────────────────────────────────────────────────────────── 硬件探测

def _cpu_name() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception:  # noqa: BLE001
        return ""


def _total_ram_gb() -> float:
    try:
        import ctypes

        class _Mem(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        m = _Mem()
        m.dwLength = ctypes.sizeof(_Mem)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return round(m.ullTotalPhys / 1024 ** 3, 1)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _nvidia() -> list[dict]:
    """只认 NVIDIA 独显。用 nvidia-smi 而不是 WMI：WMI 拿不到显存带宽，
    而且会把核显和独显混在一个列表里。"""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,"
                            "driver_version",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, env=clean_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            out.append({"name": parts[0], "vram_mb": int(float(parts[1])),
                        "used_mb": int(float(parts[2])), "free_mb": int(float(parts[3])),
                        "driver": parts[4], "bw_gbps": _gpu_bw(parts[0])})
        except ValueError:
            continue
    return out


def _vram_used_mb() -> int:
    """当前整卡已用显存（MB）。拿不到返回 -1。"""
    g = _nvidia()
    return int(g[0]["used_mb"]) if g else -1


def vram_peak(run, every: float = 0.08) -> dict:
    """在 `run()` 执行期间采样显存，返回 {base_mb, peak_mb, extra_mb}。

    为什么要实测而不是按层数算：4bit 权重的显存占用除了"层数 × 每层大小"，
    还有 CUDA context、KV cache、临时激活、unsloth 的内部 buffer，
    这些加起来能有几百 MB，光靠公式估会偏小 —— 而"够不够"恰恰取决于它。
    （原来这里还有个 `limit_s=30.0` 参数，函数体从未用过、调用方也没传——
    采样本来就该跟 `run()` 同生共死，留着只会让人以为有超时保护，2026-11-22 删。）
    """
    base = _vram_used_mb()
    peak = base
    stop = threading.Event()

    def sampler() -> None:
        nonlocal peak
        while not stop.is_set():
            cur = _vram_used_mb()
            if cur > peak:
                peak = cur
            stop.wait(every)

    th = threading.Thread(target=sampler, daemon=True, name="vram-sampler")
    th.start()
    try:
        run()
    finally:
        stop.set()
        th.join(timeout=2.0)
    if peak < 0 or base < 0:
        return {"base_mb": -1, "peak_mb": -1, "extra_mb": -1}
    return {"base_mb": base, "peak_mb": peak, "extra_mb": max(0, peak - base)}


def _gpu_bw(name: str) -> float:
    """显存带宽（GB/s）。估算里它比 CUDA 核数重要得多 —— 这是**带宽瓶颈**的活，
    不是算力瓶颈的活：每处理一个 token 都要把权重完整读一遍。"""
    n = name.lower()
    table = {
        "4090": 1008.0, "4080": 716.0, "4070": 504.0, "4060": 272.0,
        "3090": 936.0, "3080": 760.0, "3070": 448.0, "3060": 360.0,
        "5090": 1792.0, "5080": 960.0, "5070": 672.0,
        "5060": 448.0, "5050": 224.0,
        "a100": 1555.0, "h100": 3350.0, "l40": 864.0, "a10": 600.0,
    }
    for key, bw in table.items():
        if key in n:
            # 笔记本版带宽普遍低一档（5060 Laptop 实测约 384）
            return round(bw * (0.86 if "laptop" in n else 1.0), 1)
    return DEFAULT_GPU_BW


# 不可能是计算设备的适配器：远程桌面/投屏/虚拟显示器都会出现在同一个注册表类里
_VIRTUAL_HINTS = ("idd", "virtual", "gameviewer", "parsec", "spacedesk", "remote",
                  "basic display", "oray", "microsoft basic")
# 核显常见的命名片段（Intel 的 Arc 独显是 "Arc A770"，所以只认 "Arc(TM) Graphics"）
_IGPU_HINTS = ("radeon(tm)", "radeon graphics", "vega", "uhd graphics", "iris",
               "hd graphics", "arc(tm) graphics", "mali", "adreno")
_AMD_DISCRETE = re.compile(r"\b(rx|pro|w[0-9]{4}|vii)\b", re.I)


def _adapters() -> list[dict]:
    """枚举显示适配器，并判它是独显、核显还是虚拟显卡。

    数据源用注册表的显示适配器类，而不是 `nvidia-smi` 或 WMI：
      · `nvidia-smi` 只认 NVIDIA，拿不到核显；
      · WMI 的 `AdapterRAM` 是 32 位字段（4GB 封顶），核显上还恒为 0；
      · 注册表的 `HardwareInformation.qwMemorySize` 是 64 位真实值。
    """
    out: list[dict] = []
    try:
        import winreg

        base = (r"SYSTEM\CurrentControlSet\Control\Class"
                r"\{4d36e968-e325-11ce-bfc1-08002be10318}")
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except Exception:  # noqa: BLE001 —— 非 Windows / 权限不足时当作"没显卡"
        return out
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            if not sub.isdigit():
                continue
            try:
                k = winreg.OpenKey(root, sub)
            except OSError:
                continue
            with k:
                def q(name: str):
                    try:
                        return winreg.QueryValueEx(k, name)[0]
                    except OSError:
                        return None

                desc = str(q("DriverDesc") or "").strip()
                if not desc:
                    continue
                low = desc.lower()
                if any(h in low for h in _VIRTUAL_HINTS):
                    continue
                vendor = str(q("ProviderName") or "").strip()
                try:
                    mem = int(q("HardwareInformation.qwMemorySize") or 0)
                except (TypeError, ValueError):
                    mem = 0
                integrated = (any(h in low for h in _IGPU_HINTS)
                              and not _AMD_DISCRETE.search(low))
                if not integrated and "nvidia" not in vendor.lower() and mem < (1 << 30):
                    integrated = True          # 显存不到 1GB 的独显不存在，只可能是核显
                out.append({"name": desc, "vendor": vendor,
                            "dedicated_gb": round(mem / 1024 ** 3, 2),
                            "kind": "integrated" if integrated else "discrete"})
    return out


def _igpu_budget_gb(ram_gb: float) -> float:
    """核显能吃多少显存：它没有独立显存，和系统共用内存。

    取"内存的 40%、最多 4 GB"当预算 —— 再往上系统就会开始换页，
    而这一步的收益（几层权重）远不如掉页的代价。
    """
    return round(min(4.0, max(0.0, ram_gb) * 0.4), 2)


# 权重体积与层数都是"文件不变就不会变"的量：整条曲线要算 101 个点，
# 每个点都去 glob+stat 一遍纯属浪费。算一次记住。
_SIZE_CACHE: dict = {"weights": 0.0, "layers": 0}


def _weights_gb() -> float:
    """模型权重占多少 GB（直接量文件，不猜）。"""
    if _SIZE_CACHE["weights"]:
        return _SIZE_CACHE["weights"]
    d = model_dir()
    total = 0
    try:
        for p in d.glob("*.safetensors"):
            total += p.stat().st_size
    except OSError:
        return 0.0
    gb = round(total / 1024 ** 3, 2)
    _SIZE_CACHE["weights"] = gb
    return gb


def _layers_total() -> int:
    """文本塔层数（这决定推拉条的最小刻度）。"""
    if _SIZE_CACHE["layers"]:
        return _SIZE_CACHE["layers"]
    try:
        cfg = json.loads((model_dir() / "config.json").read_text(encoding="utf-8"))
        tc = cfg.get("text_config") or cfg
        n = int(tc.get("num_hidden_layers") or 0)
        if n:
            _SIZE_CACHE["layers"] = n
            return n
    except (OSError, ValueError, TypeError):
        pass
    return 35


def _apply_vram(hw: dict) -> dict:
    """把"已用/空闲显存"刷成此刻的值。

    这两项**不能跟着 7 天缓存走**：用户关掉游戏、退出剪辑软件以后，
    缓存里的"空闲 0.4 GB"还挂着，界面就一直说"显存不够"，而实际早就够了
    （踩过：明明 6 GB 空闲，面板仍按 0.4 GB 推荐"全放内存"）。
    静态信息（型号/总容量/带宽/CPU/内存）仍然走缓存。
    """
    g = hw.get("gpu") or {}
    if not g.get("present"):
        return hw
    smi = {x["name"].strip().lower(): x for x in _nvidia()}
    s = smi.get(str(g.get("name") or "").strip().lower())
    if s:
        g["vram_used_gb"] = round(s["used_mb"] / 1024, 1)
        g["vram_free_gb"] = round(s["free_mb"] / 1024, 1)
    return hw


def _refresh_vram(hw: dict, force: bool = False) -> dict:
    """按需刷新显存读数。8 秒内不重复问 nvidia-smi（整条曲线要算 100 个点）。"""
    now = time.time()
    if not force and now - float(_STATE.get("vram_at") or 0.0) < VRAM_TTL:
        return hw
    with _LOCK:
        _STATE["vram_at"] = now
    return _apply_vram(hw)


def probe(refresh: bool = False) -> dict:
    """探测硬件。静态部分缓存在内存 + `workspace/local_ai_hw.json`（7 天）；
    显存用量每次按 `VRAM_TTL` 重新采（见 `_apply_vram`）。

    探测本身要起一个 nvidia-smi 进程（约 100 ms）+ 读一次注册表，放在启动线程里做，
    不能挡窗口加载。
    """
    with _LOCK:
        hw = _STATE["hw"]
    if hw and not refresh:
        return _refresh_vram(hw)
    cached = _load_hw_cache()
    if cached and not refresh and time.time() - float(cached.get("at") or 0) < 7 * 86400:
        hw = _refresh_vram(cached)
        with _LOCK:
            _STATE["hw"] = hw
        return hw

    ram = _total_ram_gb()
    threads = os.cpu_count() or 0
    smi = {g["name"].strip().lower(): g for g in _nvidia()}

    def pack(a: dict) -> dict:
        """把一个适配器补齐成"能直接算账"的形状。"""
        s = smi.get(a["name"].strip().lower()) or {}
        if a["kind"] == "discrete":
            vram = round(s["vram_mb"] / 1024, 1) if s else a["dedicated_gb"]
            used = round(s["used_mb"] / 1024, 1) if s else 0.0
            free = round(s["free_mb"] / 1024, 1) if s else vram
            bw = _gpu_bw(a["name"])
            backend = "cuda"
        else:
            # 核显没有独立显存：预算按内存的 40%、封顶 4 GB（见 _igpu_budget_gb）
            vram = used = free = _igpu_budget_gb(ram)
            used = 0.0
            bw = IGPU_BW
            backend = "directml"
        return {"present": True, "name": a["name"], "kind": a["kind"],
                "vendor": a["vendor"], "vram_gb": vram,
                "vram_used_gb": used, "vram_free_gb": free,
                "bw_gbps": bw, "backend": backend,
                "shared": a["kind"] == "integrated"}

    dgpu = igpu = {}
    for a in _adapters():
        if a["kind"] == "discrete" and not dgpu:
            dgpu = pack(a)
        elif a["kind"] == "integrated" and not igpu:
            igpu = pack(a)

    if dgpu:
        note = ("有独显时默认不用核显：它和系统抢共享内存，速度掉一个数量级"
                if igpu else "")
    elif igpu:
        note = ("这台机器只有核显：可以选它（会在内存里算预算），"
                "但需要 DirectML / ROCm 版 PyTorch 才跑得起来")
    else:
        note = "没检测到可用显卡，只能全部跑在 CPU 上"

    hw = {
        "at": round(time.time()),
        "cpu": {"name": _cpu_name(), "threads": threads,
                # 至少留 4 个线程给系统和其他程序，这是硬约束
                "max_for_ai": max(0, threads - MIN_FREE_THREADS),
                "cpu_layers_allowed": threads > MIN_FREE_THREADS},
        "ram_gb": ram,
        # 兼容老字段：`gpu` 一直是"独显"，空表示没有
        "gpu": dgpu or {"present": False, "name": "", "vram_gb": 0.0,
                        "vram_used_gb": 0.0, "vram_free_gb": 0.0,
                        "bw_gbps": 0.0, "backend": "cuda", "kind": "discrete"},
        "igpu": igpu or {"present": False, "name": "", "vram_gb": 0.0,
                         "vram_used_gb": 0.0, "vram_free_gb": 0.0,
                         "bw_gbps": 0.0, "backend": "directml", "kind": "integrated"},
        "igpu_note": note,
    }
    with _LOCK:
        _STATE["hw"] = hw
    _save_hw_cache(hw)
    return hw


def _hw_cache_path() -> Path:
    from .config import CONFIG
    return Path(CONFIG.workspace) / "local_ai_hw.json"


def _load_hw_cache() -> dict | None:
    try:
        return json.loads(_hw_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_hw_cache(hw: dict) -> None:
    try:
        p = _hw_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(hw, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


# ──────────────────────────────────────────────────────────── 速度曲线

def _speed_path() -> Path:
    from .config import CONFIG
    return Path(CONFIG.workspace) / "local_ai_speed.jsonl"


# 实测点缓存：`_raw` 会被 `_auto` 调 100 次，每次都去读文件+json 太浪费
_SAMPLES_CACHE: dict = {"key": None, "rows": []}


def samples(limit: int = 200) -> list[dict]:
    """读实测点。只保留最近的 limit 条 —— 换了显卡/驱动以后老数据会拖累拟合。"""
    p = _speed_path()
    try:
        key = (str(p), p.stat().st_mtime_ns, p.stat().st_size)
    except OSError:
        return []
    if _SAMPLES_CACHE["key"] != key:
        out = []
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("tok_s"):
                out.append(rec)
        _SAMPLES_CACHE.update(key=key, rows=out)
    return _SAMPLES_CACHE["rows"][-limit:]


def record(cpu_pct: int, tok_s: float, tokens: int = 0, ms: int = 0,
           source: str = "auto", threads: int = 0, target: str = "",
           vram_peak_mb: int = -1) -> None:
    """记一个实测点。这是"越用越准"的唯一来源，写失败也不该影响对话。

    `threads`/`target` 一并记下来：线程数会影响 CPU 那一半的耗时，
    不记的话换了线程数以后老点会被当成"同条件"混进拟合。
    """
    if not tok_s or tok_s <= 0:
        return
    rec = {"at": round(time.time()), "cpu_pct": int(cpu_pct),
           "tok_s": round(float(tok_s), 1), "tokens": int(tokens),
           "ms": int(ms), "source": source,
           "threads": int(threads or 0), "target": str(target or ""),
           "vram_peak_mb": int(vram_peak_mb)}
    try:
        p = _speed_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    _STATE.pop("curve", None)


def _fit(points: list[dict], prior: tuple[float, float]) -> tuple[float, float, str]:
    """最小二乘拟合 `一次前向的耗时(ms) = a + b·cpu_frac`。

    为什么要按"每次前向"而不是"每个 token"：这个模型是**批量判别** —— 一次前向
    同时处理上千个 token，耗时几乎只取决于权重读一遍的时间，与批量大小近似无关。
    所以吞吐 = 参考批量 / 前向耗时，把耗时对 cpu_frac 拟合才是线性的。

    只有 1 个实测点时解不出两个未知数，但**不能**直接丢掉它：硬件先验会差一个量级
    （实测 782 token/s vs 先验推的 13.8，因为先验按"逐 token 生成"算的）。
    这时用这个点把整条先验曲线**等比缩放**过去，量级立刻对，斜率等第二个点再修。
    """
    xs, ys = [], []
    for p in points:
        x = min(1.0, max(0.0, float(p["cpu_pct"]) / 100.0))
        tf = _forward_ms(p)
        if tf > 0:
            xs.append(x)
            ys.append(tf)
    a0, b0 = prior
    if len(xs) >= 2 and len(set(xs)) >= 2:
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        den = sum((x - mx) ** 2 for x in xs)
        if den > 1e-9:
            b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
            a = my - b * mx
            if a > 0:
                return a, b, f"实测 {n} 点（线性）"
    elif xs:
        base = a0 + b0 * xs[0]
        if base > 1e-6:
            k = ys[-1] / base          # 用最近一次实测做等比校准
            if 0.02 < k < 50:
                return a0 * k, b0 * k, "实测 1 点（等比校准）"
    return a0, b0, "硬件估算"


def _knots(points: list[dict]) -> list[tuple[float, float]]:
    """实测点 → [(cpu_frac, 每次前向耗时 ms)]，按比例排序、同比例取中位数。

    为什么不用"一条直线"：本机实测出现过 cpu_frac 从 0.40 涨到 0.71、耗时反而
    下降的情况（层留得少、显存压力小，GPU 与 CPU 之间的边界也少）。再硬套线性
    会得出"全覆盖 CPU 最快"的荒谬结论。分段插值不需要假设形状：哪里测过就信哪里，
    两端用硬件先验外推，中间自然连成一条能拐弯的曲线。
    """
    buckets: dict[float, list[float]] = {}
    for p in points:
        t = _forward_ms(p)
        if t <= 0:
            continue
        x = round(min(1.0, max(0.0, float(p["cpu_pct"]) / 100.0)), 3)
        buckets.setdefault(x, []).append(t)
    out = []
    for x in sorted(buckets):
        vals = sorted(buckets[x])
        out.append((x, vals[len(vals) // 2]))
    return out


def _t_at(cur: dict, x: float) -> float:
    """在曲线上取 x 处的一次前向耗时（ms）。

    区间内线性插值；两端用硬件先验的斜率延伸（保证 0→100% 的走势是"越靠 CPU 越慢"
    这个长期趋势，而不是被一两个噪声点带跑）。
    """
    x = min(1.0, max(0.0, x))
    # knots 存的是给前端看的 {cpu_pct, t_ms}，这里统一成 (frac, ms)
    knots = [(float(k["cpu_pct"]) / 100.0, float(k["t_ms"]))
             for k in (cur.get("knots") or [])]
    b_prior = max(1e-6, float(cur.get("b_prior") or 0.0))
    if not knots:
        return float(cur["a_ms"]) + float(cur["b_ms"]) * x
    x0, t0 = knots[0]
    if x <= x0:                       # 左端：先验斜率往 0% 外推
        return max(1.0, t0 + b_prior * (x - x0))
    for i in range(len(knots) - 1):
        xa, ta = knots[i]
        xb, tb = knots[i + 1]
        if x <= xb:
            if xb - xa < 1e-9:
                return min(ta, tb)
            return ta + (tb - ta) * (x - xa) / (xb - xa)
    xl, tl = knots[-1]                 # 右端：先验斜率往 100% 外推
    return max(1.0, tl + b_prior * (x - xl))


def _forward_ms(p: dict) -> float:
    """把一个实测点换算成"参考批量下的一次前向耗时"。

    有 tokens/ms 就用它们（bench 记的点），否则用 tok_s 反推（live 记的点）。
    """
    tok = int(p.get("tokens") or 0)
    ms = float(p.get("ms") or 0.0)
    if tok > 0 and ms > 0:
        return ms / tok * N_REF
    tps = float(p.get("tok_s") or 0.0)
    return N_REF / tps * 1000.0 if tps > 0 else 0.0


def curve(cpu_pct: int | None = None) -> dict:
    """返回 {tok_s, a_ms, b_ms, source, points}。给了 cpu_pct 就一并算出该比例的估值。"""
    hw = probe()
    weights = _weights_gb() or 7.6
    gpu_bw = float(hw["gpu"].get("bw_gbps") or DEFAULT_GPU_BW)
    # 每个 token 要读完的字节数 ≈ 权重总量（4bit 已经是实际存储大小）
    t_gpu = weights / gpu_bw * 1000        # ms
    t_cpu = weights / DEFAULT_CPU_BW * 1000
    pts = samples()
    b_prior = max(0.0, t_cpu - t_gpu)
    a, b, src = _fit(pts, (t_gpu, b_prior))
    knots = _knots(pts)
    if len(knots) >= 2:
        # 真正参与预测的是分段插值，_fit 只提供端点的外推斜率，
        # 别在界面上说"线性"，用户会以为是那条直线在算
        src = f"实测 {len(knots)} 点（分段插值）"
    # 最近一次实测用的线程数：换线程数以后的估值要相对它做修正
    threads_ref = int((pts[-1].get("threads") or 0)) if pts else 0
    out = {"a_ms": round(a, 2), "b_ms": round(b, 2), "source": src,
           "points": len(pts), "weights_gb": round(weights, 2),
           "gpu_bw": gpu_bw, "cpu_bw": DEFAULT_CPU_BW, "n_ref": N_REF,
           "b_prior": round(b_prior, 2), "threads_ref": threads_ref,
           "knots": [{"cpu_pct": round(x * 100), "t_ms": round(t, 1)} for x, t in knots]}
    if cpu_pct is not None:
        out["tok_s"] = round(N_REF / max(1e-6, _t_at(out, max(0, min(100, cpu_pct)) / 100.0))
                             * 1000, 1)
    return out


TARGETS = ("auto", "dgpu", "igpu", "cpu")


def _pick_target(target: str | None) -> tuple[str, dict]:
    """把 target 解析成实际要用的那份适配器。"""
    hw = probe()
    t = (target or "").strip().lower() or "auto"
    if t not in TARGETS:
        t = "auto"
    if t == "auto":
        # 有独显就用独显；只有核显时用核显；都没有就纯 CPU
        if hw["gpu"].get("present"):
            t = "dgpu"
        elif hw["igpu"].get("present"):
            t = "igpu"
        else:
            t = "cpu"
    dev = hw["gpu"] if t == "dgpu" else (hw["igpu"] if t == "igpu" else {})
    if t != "cpu" and not dev.get("present"):
        # 明确点名的那块卡不存在（比如 .env 里写着 dgpu 但换了台只有核显的机器）：
        # 退回纯 CPU，而不是悄悄换成另一块卡 —— 用户没同意用核显/共享内存。
        t, dev = "cpu", {}
    return t, (dev or {})


def _threads_auto(hw: dict | None = None) -> int:
    """自动挡的线程数：留出 4 个给系统，再用其中一半左右。

    全给会怎么样：模型线程和 UI/渲染抢核，界面掉帧、模型也快不了多少
    （CPU 侧是访存瓶颈，线程多了收益递减）。
    """
    hw = hw or probe()
    cap = int(hw["cpu"].get("max_for_ai") or 0)
    if cap <= 0:
        return 0
    return max(1, min(8, cap))


def _clip_threads(n: int | None, hw: dict | None = None) -> int:
    """0/None = 自动；显式值夹到 1..(总线程-4)。"""
    hw = hw or probe()
    cap = int(hw["cpu"].get("max_for_ai") or 0)
    if not n:                       # None 或 0 → 自动
        return _threads_auto(hw)
    if cap <= 0:
        return 0
    return max(1, min(cap, int(n)))


def _last_peak_gb() -> float:
    """最近一次测到的"推理峰值显存"。优先用本次进程的结果，其次读实测点。"""
    st = _STATE.get("vram_peak") or {}
    if st.get("own_gb"):
        return round(float(st["own_gb"]), 2)
    for s in reversed(samples(40)):
        mb = int(s.get("vram_peak_mb") or 0)
        if mb > 100:                     # 太小的都是无效记录（早期字段没写）
            return round(mb / 1024, 2)
    return 0.0


def _vram_model() -> tuple[float, float]:
    """(常驻部分 GB, 每多放一层显存多占 GB)。有实测就按实测拟合。

    实测结论（本机）：显存**几乎与层数无关** —— 35 层全在内存时也有 3.99 GB，
    10 层在显卡时 4.21 GB，差不到 0.25 GB。说明这 4 GB 里绝大部分是
    CUDA context / 权重缓存 / KV 池这类"只要走 GPU 路径就有"的固定成本。
    所以模型必须带一个独立常驻项，否则峰值会被估小一半（按权重/层数算只有 2.7 GB）。
    """
    n = max(1, _layers_total())
    per_prior = (_weights_gb() or 7.6) / n
    pts: list[tuple[float, float]] = []
    for s in samples(60):
        mb = int(s.get("vram_peak_mb") or -1)
        if mb <= 0:
            continue
        layers_gpu = round(n * (100 - int(s.get("cpu_pct") or 0)) / 100)
        pts.append((float(layers_gpu), mb / 1024))
    if len(pts) >= 2 and len({p[0] for p in pts}) >= 2:
        m = len(pts)
        mx = sum(p[0] for p in pts) / m
        my = sum(p[1] for p in pts) / m
        den = sum((p[0] - mx) ** 2 for p in pts)
        if den > 1e-9:
            k = sum((p[0] - mx) * (p[1] - my) for p in pts) / den
            b = my - k * mx
            return (max(0.2, b), max(0.0, min(k, per_prior * 1.5)))
    if pts:
        return (max(0.2, pts[-1][1] - per_prior * pts[-1][0]), per_prior)
    return (LAYER_OVERHEAD_GB, per_prior)


def _raw(pct: int, threads: int, tk: str, dev: dict, cur: dict) -> dict:
    """纯计算：给定比例/线程/设备，算出层数、显存内存与速度（不解析 auto）。"""
    hw = probe()
    n = _layers_total()
    allowed = bool(hw["cpu"].get("cpu_layers_allowed", True))
    pct = max(0, min(100, int(pct)))
    # 线程数 ≤ 4 时不允许把层放到 CPU：那会把整机卡死
    if tk == "cpu" and not allowed:
        # 没有显卡可用、又不许用 CPU —— 这台机器跑不了这个模型。如实返回，
        # 不要算一个"能跑"的假账（启动时也会被拦住）。
        return {
            "cpu_pct": pct, "threads": 0, "threads_max": 0,
            "cpu_layers_allowed": False, "blocked": "线程不足 5 个，也没有可用显卡：跑不了",
            "target": tk, "target_name": "CPU",
            "layers_total": n, "layers_cpu": 0, "layers_gpu": 0,
            "vram_gb": 0.0, "ram_gb": round((_weights_gb() or 7.6) + LAYER_OVERHEAD_GB, 2),
            "vram_cap_gb": 0.0, "over_vram": False, "over_ram": False,
            "tok_s": 0.0, "tok_s_source": "无法运行", "fit_points": cur["points"],
        }
    layers_cpu = int(n * pct / 100 + 0.5) if allowed else 0
    if tk == "cpu":
        # 目标是"纯 CPU"时没有显卡可用，必须全部在内存里 ——
        # 否则会算出一个"层在显存"的假账，用户看到显存占用还以为没生效
        layers_cpu = n
    layers_gpu = n - layers_cpu
    weights = _weights_gb() or 7.6
    per_layer = weights / max(1, n)
    # 显存：用**实测拟合**出来的（常驻项 + 每层），没有实测才退回理论值。
    # 内存：按"放了几层的权重"算，再加一点运行时开销。
    fixed, per_meas = _vram_model()
    vram = 0.0 if layers_gpu == 0 else fixed + layers_gpu * per_meas
    ram = LAYER_OVERHEAD_GB + layers_cpu * per_layer
    vram_cap = float(dev.get("vram_gb") or 0.0) if tk != "cpu" else 0.0
    ram_cap = float(hw.get("ram_gb") or 0.0)

    # 速度：先按曲线取"一次前向耗时"，再按线程数修正 CPU 那一半。
    # 修正只作用于 GPU 基线以上的部分（a 是纯 GPU 的地板，与线程无关）。
    t = _t_at(cur, layers_cpu / max(1, n))
    gain = _thread_gain(threads, cur)
    # 纯 CPU 时 layers_cpu == n，x 自然是 1.0，直接吃曲线上"全在内存"那个点；
    # 这里只把 cpu_share 拉满（线程修正作用于全部耗时）。
    cpu_share = 1.0 if tk == "cpu" else layers_cpu / max(1, n)
    # 线程数只影响"在 CPU 上算的那一部分"。按层数占比折算，而不是整体乘一个系数：
    # 全在显存时加线程毫无用处，全在内存时线程数就是主要变量。
    # （实测曲线被噪声压平时 t 是平的，这里仍然要能反映线程变化，否则那根推拉条看着像坏的。）
    if gain != 1.0 and cpu_share > 0:
        t = t * (1.0 - cpu_share + cpu_share / gain)
    # 设备带宽折算：曲线是在独显上测的，换成核显要按带宽比缩水
    ratio = _bw_ratio(dev, hw) if tk != "cpu" else 1.0
    t = t / max(0.05, ratio)
    return {
        "cpu_pct": pct, "threads": threads,
        "threads_max": int(hw["cpu"].get("max_for_ai") or 0),
        "cpu_layers_allowed": allowed,
        "target": tk, "target_name": dev.get("name", "") or "CPU",
        "blocked": "",
        "layers_total": n, "layers_cpu": layers_cpu, "layers_gpu": layers_gpu,
        "vram_gb": round(vram, 2), "ram_gb": round(ram, 2),
        "vram_cap_gb": round(vram_cap, 1),
        "vram_target_gb": VRAM_TARGET_GB,
        # 这个模型**自己**的实测峰值（已扣掉桌面/浏览器占的那部分）
        "vram_peak_gb": _last_peak_gb(),
        "over_vram": bool(vram_cap and vram > vram_cap * 0.95),
        # 超出"算力预算"（默认 3 GB）：不危险，但会占掉别的程序的空间
        "over_target": bool(vram > VRAM_TARGET_GB),
        "over_ram": bool(ram_cap and ram > ram_cap * 0.8),
        "tok_s": round(N_REF / max(1e-6, t) * 1000, 1),
        "tok_s_source": cur["source"],
        "fit_points": cur["points"],
    }


def _thread_gain(threads: int, cur: dict) -> float:
    """线程数对 CPU 那一半的加速比。

    用 `(n/参考)^0.25` 而不是线性：CPU 侧是访存瓶颈，8→16 线程实测只有
    一成多的提升。参考值取"最近一次实测时用的线程数"，没有实测就用自动挡。
    """
    ref = int((cur.get("threads_ref") or 0)) or _threads_auto()
    if not threads or not ref or threads == ref:
        return 1.0
    return max(0.35, min(3.0, (threads / ref) ** 0.25))


def _bw_ratio(dev: dict, hw: dict) -> float:
    """目标设备带宽 / 曲线实测时那块卡（独显）的带宽。核显据此缩水。"""
    base = float(hw["gpu"].get("bw_gbps") or DEFAULT_GPU_BW)
    bw = float(dev.get("bw_gbps") or base)
    return max(0.05, bw / max(1.0, base))


def plan(cpu_pct: int | None = None, cur: dict | None = None,
         *, threads: int | None = None, target: str | None = None) -> dict:
    """把两根推拉条换成"几层在 CPU / 预计占多少显存内存 / 预计多快"。

    `cpu_pct=0`（最左端）和 `threads=0` 都是**自动挡**：走 `recommend()` 的推荐值。
    `cur` 是已算好的 `curve()`，批量算整条曲线时传进来，避免每个点重读一次实测文件。
    """
    c = cur or curve()
    tk, dev = _pick_target(target)
    hw = probe()
    if not cpu_pct:                                   # None / 0 → 自动
        cpu_pct = _auto(c, tk, _clip_threads(threads, hw))["cpu_pct"]
    th = _clip_threads(threads, hw)
    return _raw(cpu_pct, th, tk, dev, c)


def _auto(cur: dict, tk: str, threads: int) -> dict:
    """自动挡：显存装得下 + 实测最快。"""
    hw = probe()
    if tk == "cpu" and not hw["cpu"].get("cpu_layers_allowed", True):
        return {"cpu_pct": 100, "threads": 0,
                "why": "这台机器线程数不超过 4，按规则不允许把模型放到 CPU 上"}
    _, dev = _pick_target(tk)
    total = float(dev.get("vram_gb") or 0.0)
    free = float(dev.get("vram_free_gb") or total)
    # 用**当前空闲**显存算，而不是总容量：桌面和浏览器已经占掉的那部分放不了层。
    cap = round(min(free * 0.95, total * 0.9), 2) if total > 0 else 0.0
    # 3 GB 是"峰值预算"，但只有在**最小可达**的配置都进得去时才有意义：
    # 本机实测这个加载方式光常驻就 4 GB（与层数几乎无关），硬拿 3 GB 去筛
    # 会得到一个空集，然后谎报"显存太小连一层都放不下"。
    fixed, _per = _vram_model()
    can_meet = fixed <= VRAM_TARGET_GB
    if can_meet:
        cap = min(cap, VRAM_TARGET_GB)
    if tk == "cpu" or cap <= 0:
        return {"cpu_pct": 100, "threads": threads,
                "why": "没有可用的显卡，只能全部跑在 CPU 上"}
    cands = [_raw(p, threads, tk, dev, cur) for p in range(1, 101)]
    fit = [pl for pl in cands if pl["vram_gb"] <= cap]
    if not fit:
        return {"cpu_pct": 100, "threads": threads, "why": "显存太小，连一层都放不下"}
    best = max(fit, key=lambda pl: (pl["tok_s"], -pl["cpu_pct"]))
    measured = cur["points"] > 0
    if can_meet:
        budget = f"按峰值 {VRAM_TARGET_GB:.0f} GB 预算"
    elif measured:
        budget = f"这个加载方式的常驻显存约 {fixed:.1f} GB"
    else:
        budget = f"当前空闲 {free:.1f} GB（共 {total:.1f} GB）"
    return {"cpu_pct": best["cpu_pct"], "threads": threads, "tok_s": best["tok_s"],
            "vram_gb": best["vram_gb"],
            "why": (f"{dev.get('name') or '显卡'} {budget}，能放下 {best['layers_gpu']}"
                    f"/{best['layers_total']} 层；"
                    + (f"按 {cur['points']} 个实测点，这个比例最快"
                       if measured else "还没实测过，按硬件估算最快"))}


def whole_curve(step: int = 10, *, threads: int | None = None,
                target: str | None = None) -> list[dict]:
    """整条曲线（给界面画折线/给"推荐值"用）。"""
    cur = curve()
    tk, dev = _pick_target(target)
    th = _clip_threads(threads)
    pcts = list(range(1, 101, max(1, step)))
    if pcts[-1] != 100:
        pcts.append(100)          # 右端必须有点，否则曲线画不到 100%
    out = []
    for pct in pcts:
        pl = _raw(pct, th, tk, dev, cur)
        out.append({"cpu_pct": pct, "tok_s": pl["tok_s"],
                    "vram_gb": pl["vram_gb"], "ram_gb": pl["ram_gb"]})
    return out


def recommend(target: str | None = None) -> dict:
    """推荐值：比例按"装得下 + 实测最快"，线程按"自动挡"。"""
    hw = probe()
    tk, _dev = _pick_target(target)
    th = _threads_auto(hw)
    r = _auto(curve(), tk, th)
    r.update({"threads": th, "threads_max": int(hw["cpu"].get("max_for_ai") or 0),
              "target": tk})
    return r


# ──────────────────────────────────────────────────────────── 服务进程

def _url() -> str:
    from .config import CONFIG
    return f"http://127.0.0.1:{int(getattr(CONFIG, 'local_ai_port', 8791) or 8791)}"


# ── 后端选择：ollama 优先 ────────────────────────────────────
# 为什么优先用 ollama：它常驻、加载是秒级、显存自己调度，不用我们再 spawn 一个
# 7.6 GB 的进程等 40 秒。代价是**接口形态不同** —— ollama 只给生成结果，拿不到
# logits，所以三条功能只能靠提示词要"JSON / 是或否"；判定精度不如内置服务那条
# 按 logit 打分的路（那是训练时的用法）。想还原训练时的行为就把后端切成 service。

def _ollama_url() -> str:
    from .config import CONFIG

    u = str(getattr(CONFIG, "local_ai_ollama_url", "") or "").strip()
    return (u or "http://127.0.0.1:11434").rstrip("/")


_OLLAMA: dict = {"at": 0.0, "models": [], "ver": "", "exe": None}


def _ollama(path: str, payload: dict | None = None,
             timeout: float = 2.0) -> dict | None:
    """调 ollama 的 HTTP 接口。没装/没起来时返回 None（调用方据此回落到内置服务）。"""
    url = f"{_ollama_url()}{path}"
    try:
        if payload is None:
            with _OPENER.open(url, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8") or "{}")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def ollama_exe() -> str:
    """ollama 可执行文件位置（只用于界面提示"装了但没模型"）。"""
    if _OLLAMA["exe"] is not None:
        return str(_OLLAMA["exe"])
    cand = [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                         "Programs", "Ollama", "ollama.exe")]
    which = shutil.which("ollama") if hasattr(shutil, "which") else None
    cand.insert(0, which or "")
    found = next((c for c in cand if c and os.path.isfile(c)), "")
    _OLLAMA["exe"] = found
    return found


def ollama_models(force: bool = False) -> list[str]:
    """ollama 里有哪些模型（`/api/tags`）。缓存 30 秒：面板会被反复刷新。"""
    if not force and time.time() - float(_OLLAMA["at"] or 0) < 30:
        return list(_OLLAMA["models"])
    d = _ollama("/api/tags")
    names = []
    for m in (d or {}).get("models") or []:
        n = str(m.get("name") or m.get("model") or "").strip()
        if n:
            names.append(n)
    _OLLAMA["models"] = names
    _OLLAMA["at"] = time.time()
    return names


def ollama_version() -> str:
    d = _ollama("/api/version")
    return str((d or {}).get("version") or "")


def pick_ollama_model(models: list[str] | None = None) -> str:
    """挑一个模型：指定名 > 名字带 laser > 名字带 gemma > 第一个。

    名字带 laser 的优先，是因为按 README 把适配器烘进去以后建议就叫 `laser`；
    退一步用 gemma 底座也能跑，只是判定会退回"通用模型"的水平。
    """
    from .config import CONFIG

    models = ollama_models() if models is None else models
    want = str(getattr(CONFIG, "local_ai_ollama_model", "") or "").strip()
    if want:
        if want in models:
            return want
        # 允许写成 `laser` 去匹配 `laser:latest`
        for m in models:
            if m.split(":")[0] == want.split(":")[0]:
                return m
        return ""                     # 明确指定了却没有：不要擅自换成别的
    for key in ("laser", "sub-laser", "gemma"):
        for m in models:
            if key in m.lower():
                return m
    return models[0] if models else ""


def backend() -> dict:
    """现在该用哪个后端：ollama / service。

    返回里带 `why`，界面直接显示 —— "为什么没用 ollama" 必须能一眼看到
    （没装 / 没起来 / 一个模型都没有 / 用户强制用内置服务）。
    """
    from .config import CONFIG

    mode = str(getattr(CONFIG, "local_ai_backend", "auto") or "auto").strip().lower()
    up = bool(ollama_version()) if mode != "service" else False
    models = ollama_models(force=True) if up else []
    picked = pick_ollama_model(models) if up else ""
    if mode == "service":
        return {"kind": "service", "model": "", "why": "按设置使用内置服务",
                "ollama_up": bool(ollama_version()), "models": models}
    if not up:
        return {"kind": "service", "model": "",
                "why": ("ollama 没在运行" if ollama_exe() else "没装 ollama"),
                "ollama_up": False, "models": []}
    if not picked:
        want = str(getattr(CONFIG, "local_ai_ollama_model", "") or "").strip()
        return {"kind": "service", "model": "",
                "why": (f"ollama 里没有模型 {want}（ollama pull 一个，或清掉 LOCAL_AI_OLLAMA_MODEL）"
                        if want else "ollama 里一个模型都没有（先 ollama pull）"),
                "ollama_up": True, "models": models}
    return {"kind": "ollama", "model": picked, "why": f"ollama：{picked}",
            "ollama_up": True, "models": models}


def using_ollama() -> bool:
    return backend()["kind"] == "ollama"


def ollama_chat(system: str, user: str, *, json_mode: bool = True,
                timeout: float = 20.0, num_predict: int = 256,
                model: str = "") -> dict:
    """让 ollama 出一次结果。返回 {ok, text, model, error}。

    参数按"判别"来设：温度 0（同一输入尽量同一答案）、限制生成长度（这几件事
    本来就只需要几十个 token）。关掉流式，调用方只等最终结果。
    """
    be = backend()
    if be["kind"] != "ollama":
        return {"ok": False, "text": "", "model": "",
                "error": be.get("why") or "没有可用的 ollama 模型"}
    body = {
        "model": model or be["model"],
        "stream": False,
        "options": {"temperature": 0, "num_predict": int(num_predict), "top_p": 1},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    if json_mode:
        body["format"] = "json"
    t0 = time.time()
    d = _ollama("/api/chat", body, timeout=timeout)
    if not d:
        return {"ok": False, "text": "", "model": body["model"],
                "error": "ollama 没有响应（超时或已退出）"}
    msg = (d.get("message") or {})
    text = str(msg.get("content") or "").strip()
    if not text:
        return {"ok": False, "text": "", "model": body["model"],
                "error": "ollama 返回空内容"}
    return {"ok": True, "text": text, "model": body["model"],
            "ms": round((time.time() - t0) * 1000),
            "eval_count": int(d.get("eval_count") or 0)}


def _get(path: str, timeout: float = 3.0) -> dict | None:
    """打内置服务（Sub-LAser 的 state_service）。"""
    try:
        with _OPENER.open(_url() + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _post(path: str, payload: dict, timeout: float = 60.0) -> dict | None:
    import urllib.request as u

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = u.Request(_url() + path, data=body,
                    headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def transcribe(wav: bytes, timeout: float = 120.0) -> dict:
    """把手机录的 WAV 交给 Sub-LAser 的 Gemma 4 E2B 音频塔转文字。

    这是**唯一**的语音入口；不在这里做问答，也不把音频落盘到工作区。
    """
    if not wav:
        return {"ok": False, "text": "", "error": "没有收到音频"}
    import urllib.request as u

    req = u.Request(_url() + "/transcribe", data=wav, method="POST",
                    headers={"Content-Type": "audio/wav"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            d = json.loads(raw or "{}")
            return {"ok": bool(d.get("ok")), "text": str(d.get("text") or ""),
                    "error": str(d.get("error") or ""), "ms": int(d.get("ms") or 0)}
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8", "replace") or "{}")
        except Exception:
            d = {}
        return {"ok": False, "text": "", "error": str(d.get("error") or f"转写服务返回 {e.code}")}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "text": "", "error": f"转写服务没响应：{e}"}


def _log_path() -> Path:
    from .config import CONFIG
    return Path(CONFIG.workspace) / "local_ai_service.log"


def _log_tail(lines: int = 3, limit: int = 400) -> str:
    """读子进程日志的最后几行（只读文件末尾 8KB，别为了 3 行把整份读进来）。"""
    p = _log_path()
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            f.seek(max(0, size - 8192))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    rows = [x.strip() for x in text.splitlines() if x.strip()]
    return " / ".join(rows[-lines:])[:limit]


def status() -> dict:
    """服务现状：就绪 / 阶段 / 层数 / 实测吞吐 / 上次错误。给设置页和 /health 用。

    注意 `ready` 与"端口通"不是一回事：新版本服务会**先监听再加载**，
    加载期间 `/health` 也能答（`ready=false` + `phase`），界面据此显示进度。
    """
    with _LOCK:
        proc = _STATE["proc"]
        started = float(_STATE.get("started_at") or 0.0)
        last_err = _STATE["last_error"]
        starting = bool(_STATE["starting"])
    be = backend()
    if be["kind"] == "ollama":
        # ollama 常驻：进程、层数、线程都不归我们管，能给的只有"它在跑、用哪个模型"
        with _LOCK:
            _STATE["ready"] = True
            _STATE["phase"] = "ready"
        return {"running": True, "ready": True, "backend": "ollama",
                "model": be["model"], "url": _ollama_url(),
                "pid": 0, "phase": "ready", "elapsed_s": 0,
                "starting": False, "log": "", "log_tail": "",
                "layers_total": 0, "offload_layers": "auto",
                "threads": 0, "device": "ollama", "warm_ms": 0,
                "engine": be["model"], "failure": True, "asr": False,
                "tok_s_avg": 0.0, "last_tok_s": 0.0, "last_ms": 0,
                "count": 0, "error": "", "note": be["why"]}
    h = _get("/health", timeout=1.5)
    if h is None:
        with _LOCK:
            _STATE["ready"] = False
        return {"running": False, "ready": False, "backend": "service",
                "pid": getattr(proc, "pid", 0) if proc else 0,
                "error": last_err, "url": _url(), "starting": starting,
                "log": str(_log_path()),
                "log_tail": _log_tail(2) if starting else "",
                "why_service": be.get("why", "")}
    ready = bool(h.get("ready", True))      # 老版本服务没有这个字段，缺省当已就绪
    phase = str(h.get("phase") or ("ready" if ready else "loading"))
    elapsed = float(h.get("elapsed_s") or 0.0)
    if not elapsed and started and not ready:
        elapsed = round(time.time() - started, 1)
    st = (_get("/stats", timeout=1.5) or {}) if ready else {}
    with _LOCK:
        _STATE["ready"] = ready
        _STATE["phase"] = phase
    out = {"running": True, "ready": ready, "url": _url(), "backend": "service",
           "pid": getattr(proc, "pid", 0) if proc else int(h.get("pid") or 0),
           "phase": phase, "elapsed_s": round(elapsed, 1),
           "starting": starting and not ready,
           "log": str(_log_path()),
           "layers_total": h.get("layers_total", 0),
           "offload_layers": h.get("offload_layers", "auto"),
           "threads": h.get("threads", "auto"),
           "device": h.get("device", ""),
           "warm_ms": h.get("warm_ms", 0),
           "engine": h.get("engine", ""),
           "failure": bool(h.get("failure")),
           "asr": bool(h.get("asr")),
           "tok_s_avg": st.get("tok_s_avg", 0.0),
           "last_tok_s": st.get("last_tok_s", 0.0),
           "last_ms": st.get("last_ms", 0),
           "count": st.get("count", 0), "error": ""}
    if not ready:
        out["log_tail"] = _log_tail(2)
    return out


def _fit_to_free(pl: dict, hw: dict, threads: int | None,
                 target: str | None) -> tuple[dict, str, bool]:
    """按**当前空闲**显存把层往内存挪，直到装得下。返回 (计划, 说明, 是否可行)。

    为什么要自动调：用户拖的比例是按"上次看到的空闲显存"定的，
    真到启动时可能已经被别的程序吃掉一半。与其让他等 40 秒加载、再 OOM 退出，
    不如少放几层先跑起来 —— 说明里写清调了多少，他仍可以手动改回去。

    连"全放内存"都装不下时（这个加载方式光常驻就要 3 GB 上下），
    返回 feasible=False 让调用方**立刻**说清楚，不要空等一轮加载。
    """
    free = float((hw.get("gpu") or {}).get("vram_free_gb") or 0.0)
    cap = free * 0.95
    if target != "cpu":
        fixed, _ = _vram_model()
        if fixed > cap + 0.01:
            return pl, (f"显存只剩 {free:.1f} GB，而这个加载方式光常驻就要 "
                        f"{fixed:.1f} GB（全放内存也一样）"), False
    if cap <= 0 or pl["vram_gb"] <= cap:
        return pl, "", True
    for p in range(max(1, int(pl["cpu_pct"])), 101):
        cand = plan(p, threads=threads, target=target)
        if cand["vram_gb"] <= cap:
            return cand, (f"显存只够 {free:.1f} GB，已把比例从 {pl['cpu_pct']}% "
                          f"调到 {cand['cpu_pct']}%（预计 {cand['vram_gb']:.1f} GB）"), True
    floor = plan(100, threads=threads, target=target)["vram_gb"]
    return pl, (f"显存只剩 {free:.1f} GB，而这个加载方式光常驻就要 {floor:.1f} GB"
                f"（全放内存也一样）"), False


def start(cpu_pct: int | None = None, wait: bool = True, *,
          threads: int | None = None, target: str | None = None) -> dict:
    """起服务。已经就绪就复用；启动中是幂等的。

    `wait=False` 时只把进程拉起来立刻返回（窗口启动时用，避免挡住首屏）。
    `target` 支持 dgpu / igpu / cpu / auto：只有核显的机器可以选核显。
    """
    # 非阻塞占位：第二个并发调用直接返回"正在启动"，不重复 Popen。
    if _STOPPING.is_set():
        return {"ok": False, "error": "程序正在退出，不再启动本地小模型"}
    if not _START_LOCK.acquire(blocking=False):
        return {"ok": True, "starting": True, "url": _url()}
    try:
        with _LOCK:
            gen = _START_GEN
        return _start(cpu_pct, wait, threads=threads, target=target, gen=gen)
    finally:
        _START_LOCK.release()


def _start(cpu_pct: int | None = None, wait: bool = True, *,
           threads: int | None = None, target: str | None = None,
           gen: int | None = None) -> dict:
    # 有 ollama 模型就直接用它：不需要 spawn 进程、不用等 7.6 GB 加载。
    # 这条要在所有"算显存/算层数"之前判断 —— ollama 自己管显存，我们那套账不适用。
    be = backend()
    if be["kind"] == "ollama":
        with _LOCK:
            _STATE.update({"ready": True, "starting": False, "phase": "ready",
                           "last_error": ""})
        log.info("localai/start", f"用 ollama：{be['model']}（不启动内置服务）")
        return {"ok": True, "backend": "ollama", "model": be["model"],
                "already": True, "note": f"用 ollama 的 {be['model']}，不用再起内置服务",
                **status()}

    with _LOCK:
        if _STATE["starting"]:
            return {"ok": True, "starting": True, "url": _url()}

    from .config import CONFIG

    if cpu_pct is None:
        cpu_pct = int(getattr(CONFIG, "local_ai_cpu_pct", 0) or 0)
    if threads is None:
        threads = int(getattr(CONFIG, "local_ai_threads", 0) or 0)
    if target is None:
        target = str(getattr(CONFIG, "local_ai_target", "auto") or "auto")
    # 显存要用**此刻**的读数：`probe()` 的静态部分有 7 天缓存，但空闲显存必须现采
    hw = _refresh_vram(probe(), force=True)
    pl = plan(cpu_pct, threads=threads, target=target)
    tk = pl["target"]
    adjusted = ""
    if tk != "cpu":
        pl, adjusted, feasible = _fit_to_free(pl, hw, threads, target)
        if not feasible:
            msg = f"{adjusted}；先关掉占显存的程序再试"
            with _LOCK:
                _STATE["last_error"] = msg
            return {"ok": False, "error": msg, "plan": pl,
                    "hint": "也可以在「显存 ↔ 内存」里把比例拖到 100% 试试，或换个小一点的底模"}
    if pl.get("blocked"):
        with _LOCK:
            _STATE["last_error"] = pl["blocked"]
        return {"ok": False, "error": pl["blocked"], "plan": pl}
    if tk == "igpu" and not _igpu_backend_ready():
        msg = ("这台机器只有核显，但当前 PyTorch 是 CUDA 版、用不了核显。"
               "改用「全部用 CPU」仍然可以运行；要跑核显需装 DirectML 版 PyTorch")
        with _LOCK:
            _STATE["last_error"] = msg
        return {"ok": False, "error": msg, "plan": pl}

    # status() 会发 HTTP（最长 1.5s），**不能**在持有 _LOCK 时调 —— 否则别的线程
    # 查状态会被它一起卡住
    st = status()
    if st.get("ready"):
        have = st.get("offload_layers")
        want = pl["layers_cpu"]
        have_thr = st.get("threads")
        # 层数对得上才复用。对不上说明端口上是"上一个比例"留下的服务（或上次
        # LAser 崩溃留下的孤儿），必须换掉 —— 否则用户拖了推拉条却什么都没变。
        # 线程数也一起比：只改线程数同样要重启才生效。
        ok_layers = have == "auto" or (isinstance(have, int) and have == want)
        ok_thr = have_thr in (None, "auto", pl["threads"])
        # 设备也要比：层数相同但一块是独显一块是核显时，不重启就会"改了没反应"
        have_dev = st.get("device")
        ok_dev = have_dev in (None, "", "auto") or have_dev == tk
        if ok_layers and ok_thr and ok_dev:
            return {"ok": True, "already": True, **st}
        log.info("localai/start",
                 f"端口上是 {have} 层/{have_thr} 线程/{have_dev}，"
                 f"要 {want} 层/{pl['threads']} 线程/{tk}：重启服务")
        stop()
        with _LOCK:
            gen = _START_GEN      # 这次 stop 是自己触发的重启，不是用户取消

    rd = readiness()
    if not rd["ok"]:
        with _LOCK:
            _STATE["last_error"] = "；".join(rd["missing"])
        return {"ok": False, "error": "；".join(rd["missing"]), "readiness": rd}

    port = int(getattr(CONFIG, "local_ai_port", 8791) or 8791)
    # 端口被别人占着时，子进程会立刻 BindError 退出。以前要等到加载完才发现，
    # 而且还会被当成"显存不够"。这里先探一下。
    if _port_busy(port):
        with _LOCK:
            _STATE["last_error"] = (f"端口 {port} 被别的程序占用了"
                                    f"（我们的服务 /health 没有应答）")
        return {"ok": False, "error": _STATE["last_error"],
                "hint": f"在 .env 里改 LOCAL_AI_PORT，或先关掉占用 {port} 的程序"}

    argv = [str(python_exe()), "tools/state_service.py",
            "--port", str(port),
            "--cpu-layers", str(pl["layers_cpu"]),
            "--cpu-threads", str(pl["threads"]),
            "--device", "cpu" if tk == "cpu" else tk]
    # 起服务之前先记下整卡已用量：之后测峰值时减去它，才是**这个模型自己**占的
    base_mb = _vram_used_mb()
    # 子进程的输出必须留下来：出问题时唯一能看的就是它。
    # 以前接的是 DEVNULL，于是任何失败都只能回一句"多半是显存不够"—— 猜的。
    logfh = None
    try:
        _log_path().parent.mkdir(parents=True, exist_ok=True)
        logfh = _log_path().open("w", encoding="utf-8", errors="replace")
        logfh.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 "
                    f"layers_cpu={pl['layers_cpu']} threads={pl['threads']} device={tk}\n")
        logfh.flush()
    except OSError:
        logfh = None
    env = clean_env()
    env["PYTHONUNBUFFERED"] = "1"     # 否则子进程的 print 会憋在缓冲里，日志一片空白
    env["PYTHONIOENCODING"] = "utf-8"
    # OMP/MKL 在 import torch 那一刻读线程数，从父进程传下去最稳
    if pl.get("threads"):
        for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            env[k] = str(int(pl["threads"]))
    # 权重就在本地目录里，**别让 transformers 去 Hub 探测**：企业网/代理下
    # 那次探测会卡 1~3 秒（甚至等到超时），而且日志里只表现为"加载很慢"。
    env.setdefault("HF_HUB_OFFLINE", "1")
    env.setdefault("TRANSFORMERS_OFFLINE", "1")
    # 分词器的 fork 并行在这里用不上，关掉省一行警告和一小段启动开销
    env.setdefault("TOKENIZERS_PARALLELISM", "false")
    try:
        proc = subprocess.Popen(
            argv, cwd=str(home()), env=env,
            stdout=logfh or subprocess.DEVNULL, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        if logfh:
            logfh.close()
        with _LOCK:
            _STATE["last_error"] = f"起不来：{type(e).__name__}: {e}"
        return {"ok": False, "error": _STATE["last_error"]}
    with _LOCK:
        cancelled = _STOPPING.is_set() or (gen is not None and gen != _START_GEN)
        if not cancelled:
            old = _STATE.get("logfh")
            _MANAGED.set()
            _STATE.update({"vram_base": base_mb, "vram_peak": None, "logfh": logfh,
                           "proc": proc, "ready": False, "starting": True,
                           "last_error": "", "started_at": time.time(),
                           "phase": "loading"})
    if cancelled:
        # stop()/shutdown() 在 Popen 期间发生：这里必须自己收尾，不能登记成
        # “正在启动”，否则退出后会留下占显存/端口的孤儿。
        try:
            _kill_tree(proc.pid)
        except Exception:  # noqa: BLE001
            pass
        if logfh is not None:
            try:
                logfh.close()
            except OSError:
                pass
        return {"ok": False, "error": "启动被停止，已取消本次启动"}
    if old is not None and old is not logfh:
        try:
            old.close()
        except OSError:
            pass

    if not wait:
        threading.Thread(target=_wait_ready, args=(proc,), daemon=True,
                         name="localai-wait").start()
        return {"ok": True, "starting": True, "pid": proc.pid, "url": _url(),
                "layers_cpu": pl["layers_cpu"], "note": adjusted}
    got = _wait_ready(proc)
    if adjusted and got.get("ok"):
        got["note"] = adjusted
    return got


def _port_busy(port: int) -> bool:
    """端口上有没有人在听（只用于区分"自己的服务"和"别的程序"）。"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def _classify_exit(tail: str, code: int) -> tuple[str, str]:
    """把子进程退出变成人话：**只有真 OOM 才说显存**，其余按日志说。"""
    low = (tail or "").lower()
    if ("out of memory" in low or "cuda oom" in low
            or ("cublas" in low and "alloc" in low)):
        return ("显存不够，模型装不下",
                "把「显存 ↔ 内存」往右拖（少放几层到显存）再保存；或先关掉占显存的程序")
    if "no module named" in low or "modulenotfounderror" in low or "importerror" in low:
        m = re.search(r"no module named '?([\w\.]+)'?", low)
        return (f"依赖缺失：{m.group(1) if m else 'Sub-LAser 的 .venv 不完整'}",
                "在 Sub-LAser 目录里跑 pip install -r requirements.txt")
    if "address already in use" in low or "only one usage of each socket" in low:
        return ("端口被占用", "在 .env 里改 LOCAL_AI_PORT")
    if "no such file or directory" in low or "filenotfounderror" in low:
        return ("找不到模型文件", "确认 models/base/... 与 models/lora/... 都在；路径见设置页上的说明")
    if "torch_directml" in low or "directml" in low:
        return ("核显后端缺失", "装 torch-directml，或把设备改成「纯 CPU」")
    head = " | ".join(x for x in (tail or "").split(" / ") if x)[:300]
    return (f"服务退出（exit {code}）",
            f"看日志 {_log_path()}" + (f"：{head}" if head else ""))


def _wait_ready(proc) -> dict:
    """等 `/health` 报 `ready`。

    新版本服务**先监听再加载**，所以连接很快就通，但那时 `ready=false`；
    这里每 0.4 秒看一次，把阶段（loading/warming）回填给界面，用户能看到"在动"。
    """
    t0 = time.time()
    while time.time() - t0 < SERVICE_TIMEOUT:
        if proc.poll() is not None:
            tail = _log_tail(3, limit=600)
            err, hint = _classify_exit(tail, proc.returncode)
            with _LOCK:
                _STATE.update({"starting": False, "ready": False, "last_error": err})
            return {"ok": False, "error": err, "hint": hint, "log": str(_log_path())}
        h = _get("/health", timeout=1.2)
        if h is not None:
            phase = str(h.get("phase") or ("ready" if h.get("ready", True) else "loading"))
            with _LOCK:
                _STATE["phase"] = phase
            if h.get("ready", True):          # 老版本没有 ready 字段，缺省当就绪
                with _LOCK:
                    _STATE.update({"starting": False, "ready": True})
                log.info("localai/start", f"就绪，用了 {time.time() - t0:.0f}s（pid {proc.pid}）")
                return {"ok": True, **status()}
        time.sleep(0.4)
    with _LOCK:
        _STATE.update({"starting": False,
                       "last_error": f"等 {SERVICE_TIMEOUT:.0f}s 还没就绪（看 {_log_path()}）"})
    return {"ok": False, "error": _STATE["last_error"], "log": str(_log_path()),
            "log_tail": _log_tail(3)}


def shutdown() -> None:
    """程序退出时调用：按 `LOCAL_AI_KEEP_ALIVE` 决定留不留。

    留着的价值很直接：这服务加载一次要 30 秒读权重 + 5 秒预热，**下次启动
    重新加载一遍纯属浪费**。留着的话下次 LAser 一起来就能复用它（`start()`
    会比对层数/线程/设备，不一致才重启）。
    代价是它在 LAser 关掉以后仍然占着那 3~4 GB 显存，所以默认**不留**，
    要留得自己去设置里勾。
    """
    from .config import CONFIG

    # 先立“正在退出”的旗；正在启动的线程看到它会把刚拉起的进程收掉。
    _STOPPING.set()
    if bool(getattr(CONFIG, "local_ai_keep_alive", False)) and backend()["kind"] == "service":
        st = status()
        if st.get("running"):
            log.info("localai/shutdown", "按设置保留服务（下次启动直接复用）")
            return
    stop()


def _kill_tree(pid: int) -> bool:
    """终止进程及其子进程。

    Windows 上 venv 的 python.exe 往往只是启动器，真正加载模型的是它再 spawn
    的 uv Python；只 terminate 启动器会留下子进程继续占着端口/显存。
    """
    pid = int(pid or 0)
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return r.returncode == 0
        os.kill(pid, 15)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def stop() -> None:
    """停服务。句柄丢了（上次崩溃留下的孤儿）也能停 —— 靠服务自己报的 pid。

    "只杀自己认识的进程"这条要守住：先问 /health，确认响应里有 `layers_total`
    （那是本服务独有的字段）才动手，避免误杀别的程序占着这个端口。
    """
    global _START_GEN
    with _LOCK:
        # 让正在 Popen 的启动线程看到“代际变了”，它会把刚拉起的进程收掉。
        _START_GEN += 1
        proc = _STATE.get("proc")
        logfh = _STATE.get("logfh")
        _STATE.update({"proc": None, "ready": False, "starting": False,
                       "phase": "", "logfh": None})
    if logfh is not None:
        try:
            logfh.close()          # 子进程已经继承了这个句柄，父进程这份可以放掉
        except OSError:
            pass

    from .config import CONFIG

    be = backend()
    h = _get("/health", timeout=1.5) or {}
    if be["kind"] == "ollama" and proc is None and "layers_total" not in h:
        # ollama 是用户自己的常驻服务，不能替人家停掉；但如果内置服务还活着，
        # 下面照样按 health 里的 pid 停，避免切后端后白留一个占显存的进程。
        log.info("localai/stop", "当前用 ollama，未停止任何进程")
        return

    killed = False
    pids: list[int] = []
    if proc is not None:
        pids.append(int(proc.pid))
        if proc.poll() is None:
            killed = _kill_tree(proc.pid) or killed
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=8)
                    killed = True
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                        killed = True
                    except OSError:
                        pass
    pid = int(h.get("pid") or 0)
    if pid and "layers_total" in h and pid not in pids:
        killed = _kill_tree(pid) or killed

    # 等端口真的释放：前端点完“停止”会立刻刷新状态，不能还显示运行中。
    port = int(getattr(CONFIG, "local_ai_port", 8791) or 8791)
    for _ in range(25):
        if not _port_busy(port):
            break
        time.sleep(0.2)
    if killed:
        log.info("localai/stop", "已停本地小模型服务")


def bench(cpu_pct: int | None = None, rounds: int = 3) -> dict:
    """在当前比例上真跑几次，把实测吞吐记下来。

    用的是服务自己的 /compress（和历史一模一样的那条路径），
    这样测出来的数字就是**对话里真实会发生**的数字，不是另写一套基准。
    """
    st = status()
    if not st.get("ready"):
        return {"ok": False, "error": "服务没在跑，先启用本地小模型"}
    from .config import CONFIG

    pct = int(cpu_pct if cpu_pct is not None else
              (getattr(CONFIG, "local_ai_cpu_pct", 0) or 0))
    # **以服务实际在跑的层数为准**：配置改了但服务还没重启时两者会不一致，
    # 那样记下来的点会把"70% 的实测值"标成 39%，直接把曲线带歪。
    total_l = int(st.get("layers_total") or 0)
    off = st.get("offload_layers")
    if total_l and isinstance(off, int):
        pct = round(off * 100 / total_l)
    # 线程数也一样：以服务报的为准，没报就按配置
    svc_thr = st.get("threads")
    threads = int(svc_thr) if isinstance(svc_thr, int) and svc_thr > 0 else \
        int(getattr(CONFIG, "local_ai_threads", 0) or 0)
    history = ["用户：把上周的销售数据按大区汇总，输出到 output/汇总.xlsx",
               "助手：已生成，共 12 个大区、48 行，文件在 output/汇总.xlsx",
               "用户：只要华东和华南两个区，别的不要",
               "助手：已筛选，现在 2 个大区、9 行",
               "用户：页边距改成两厘米，字号 11",
               "助手：已调整版式",
               "用户：再给我一份同比对比",
               "助手：已补上同比列",
               "用户：先这样，等下再改图表配色",
               "助手：好的，随时说"]
    if using_ollama():
        return _bench_ollama(pct, rounds)

    # 先空跑一次不计入：刚加载完的第一发要编译 kernel、页面缓存也是冷的。
    # 把它算进去会让同一个比例测出相差 1.7 倍的数（实测踩到，直接导致拟合出负斜率）。
    _post("/compress", {"history": history, "max_chars": 400}, timeout=90.0)

    got = 0
    trip: list[tuple[float, int, float]] = []      # (tok_s, tokens, ms)

    def run_rounds() -> None:
        nonlocal got
        for _ in range(max(1, rounds)):
            before = _get("/stats", timeout=2.0) or {}
            r = _post("/compress", {"history": history, "max_chars": 400}, timeout=90.0)
            if not r:
                continue
            after = _get("/stats", timeout=2.0) or {}
            tok = int(after.get("tokens", 0)) - int(before.get("tokens", 0))
            ms = float(after.get("ms", 0.0) or 0) - float(before.get("ms", 0.0) or 0)
            if tok > 0 and ms > 0:
                trip.append((tok / (ms / 1000), tok, ms))
                got += 1

    # 先把 CUDA 峰值清零：不清的话它里面含着加载期的瞬时分配（实测 6.5 GB），
    # 报出来的是"峰值"但不是"**推理**峰值"。清零之后这一段只剩推理本身的占用。
    _get("/stats?reset=1", timeout=2.0)
    # 顺带把**真实峰值显存**量出来：层数换算出来的数字不含 CUDA context、
    # KV cache 和临时激活，而"3 GB 够不够"恰恰取决于它们。
    vp = vram_peak(run_rounds)
    # 以**服务自己报的** CUDA 分配峰值为准（它只算模型，不含桌面和驱动 context）；
    # 拿不到再退回"整卡峰值 - 启动前基线"。
    stats = _get("/stats", timeout=2.0) or {}
    torch_peak = int(stats.get("vram_alloc_mb") or 0)
    base0 = int(_STATE.get("vram_base") or -1)
    own = 0
    if torch_peak > 0:
        own = torch_peak
        vp["source"] = "torch"
    elif vp.get("peak_mb", -1) > 0 and base0 > 0:
        own = vp["peak_mb"] - base0
        vp["source"] = "nvidia-smi"
    if own > 0:
        vp["own_mb"] = int(own)
        vp["own_gb"] = round(vp["own_mb"] / 1024, 2)
        vp["reserved_mb"] = int(stats.get("vram_reserved_mb") or 0)
        with _LOCK:
            _STATE["vram_peak"] = vp
        # 预估模型不用在这里校准：`_vram_model()` 每次直接从实测点拟合，
        # 少一份中间状态就少一处能对不上的地方。
    if not trip:
        return {"ok": False, "error": "测速失败：服务没有返回统计（可能刚重启）"}
    trip.sort(key=lambda x: x[0])
    mid = trip[len(trip) // 2]        # 取中位数那一轮：比 max 稳，比平均抗离群
    tgt = "cpu" if st.get("device") == "cpu" else str(st.get("device") or "")
    record(pct, mid[0], tokens=mid[1], ms=round(mid[2]), source="bench",
           threads=threads, target=tgt, vram_peak_mb=int(vp.get("own_mb", -1)))
    return {"ok": True, "cpu_pct": pct, "threads": threads,
            "tok_s": round(mid[0], 1), "rounds": got, "vram": vp,
            "vram_peak_gb": vp.get("own_gb", 0.0),
            "plan": plan(pct, threads=threads)}


def _bench_ollama(pct: int, rounds: int) -> dict:
    """ollama 上的"测一次"：量**生成**速度。

    口径与内置服务那张曲线不同（那边是批量前向的 token/s），所以**不写进曲线** ——
    把两种口径混进同一个拟合只会让它更不准。这里只回答"现在一次判别要多久"。
    """
    from . import localstate

    body = ("最近对话：\n"
            + "\n".join([f"用户：{x}" for x in
                         ("把上周的销售数据按大区汇总", "只要华东和华南", "顺便按月份拆开")]))
    _ = ollama_chat(localstate._SYS_COMPRESS, body, json_mode=True, timeout=90.0)
    trip: list[tuple[float, int, float]] = []
    for _ in range(max(1, rounds)):
        r = ollama_chat(localstate._SYS_COMPRESS, body, json_mode=True, timeout=90.0)
        if not r.get("ok"):
            continue
        tok = int(r.get("eval_count") or 0) or max(1, len(r["text"]) // 2)
        ms = float(r.get("ms") or 0.0)
        if tok > 0 and ms > 0:
            trip.append((tok / (ms / 1000), tok, ms))
    if not trip:
        return {"ok": False, "error": "ollama 没返回可用统计（模型可能在加载）"}
    trip.sort(key=lambda x: x[0])
    mid = trip[len(trip) // 2]
    return {"ok": True, "backend": "ollama", "cpu_pct": pct, "threads": 0,
            "tok_s": round(mid[0], 1), "rounds": len(trip), "vram_peak_gb": 0.0,
            "note": "ollama 的生成速度；它自己调度显存与线程，不写进层数曲线",
            "plan": plan(pct)}


_LIVE_AT = 0.0      # 上次"顺带记录"的时间


def note_live(pct: int | None = None) -> None:
    """对话中顺带记录一次真实吞吐（不需要额外跑基准）。

    只在服务累计量有明显增长时记，避免每个小请求都往 JSONL 里塞一行。
    另外 60 秒内只查一次：`status()` 是两次 HTTP（/health + /stats），
    而压缩本身就要打一次服务 —— 每压一次再多两个往返不值当。
    """
    global _LIVE_AT
    if using_ollama():
        return                       # ollama 没有 /stats，记不出"这一单"的吞吐
    if time.time() - _LIVE_AT < 60:
        return
    _LIVE_AT = time.time()
    st = status()
    if not st.get("ready"):
        return
    avg = float(st.get("tok_s_avg") or 0)
    if avg <= 0 or int(st.get("count") or 0) < 3:
        return
    from .config import CONFIG

    p = int(pct if pct is not None else (getattr(CONFIG, "local_ai_cpu_pct", 0) or 0))
    total_l = int(st.get("layers_total") or 0)
    off = st.get("offload_layers")
    if total_l and isinstance(off, int):
        p = round(off * 100 / total_l)      # 以服务实际在跑的为准
    last = samples(limit=1)
    # 同一比例上 10 分钟内已经记过就不重复记（服务是累计值，重复记会污染拟合）
    if last and int(last[-1].get("cpu_pct", -1)) == p and \
            time.time() - float(last[-1].get("at") or 0) < 600:
        return
    svc_thr = st.get("threads")
    record(p, avg, source="live",
           threads=int(svc_thr) if isinstance(svc_thr, int) else 0,
           target="cpu" if st.get("device") == "cpu" else str(st.get("device") or ""))
