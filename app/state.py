"""运行期的共享状态：沙箱、会话存储、工具注册表、在跑的会话。

为什么单独一个模块：这些东西是**可变的**，而且会被多个路由模块读写
（改技能要重建 REGISTRY，开新任务要往 RUNS 里塞）。如果各自
`from ..server import REGISTRY`，from-import 拿到的是**当时的对象**，
重建之后就各看各的了 —— 这正是拆文件时最容易埋的坑。
统一放这里、一律写 `state.REGISTRY`，读到的永远是当下那个。
"""
from __future__ import annotations

import contextvars
import secrets
import threading
import time

from .config import BASE_DIR, CONFIG, RESOURCE_DIR
from .conversation import ConversationStore
from .runtime import RunSession
from .sandbox import Sandbox
from .skills import build_registry

# 会话淘汰策略：RunSession 里存着本次运行的全部事件（真实模型一次规划就有 130 个
# 思考增量块，实测量到约 107 KB/次）。不淘汰的话，用得越久内存越涨。
RUN_KEEP_SECONDS = 600      # 结束后留 10 分钟，够页面刷新后重连补发
MAX_SESSIONS = 64           # 硬上限，超出时淘汰最早结束的

# 服务的主事件循环。运行会话要拿它把事件送回 SSE 流；定时任务是从普通线程
# 起的，没有自己的 loop，只能借用这一个。
MAIN_LOOP = None

# 桌面/无界面启动时实际选择的内部 HTTP 端口；Tailscale Serve 要指向它，
# 不能用调用方所在页面的端口（LAN 8443 是 HTTPS，不是后端）。
SERVER_PORT = 0

# 桌面窗口的本地凭据：本机回环代理（nginx 默认不写转发头）不能让远程请求
# 冒充桌面。桌面首次加载 /__desktop?t=... 后种 HttpOnly Cookie。
DESKTOP_TOKEN = secrets.token_urlsafe(32)          # 一次性入口 token
DESKTOP_COOKIE = "laser_desktop"
DESKTOP_COOKIE_VALUE = secrets.token_urlsafe(32)   # Cookie 里的长期值（与入口 token 分离）

# 独立预览窗：它可能是新的 WebView 会话，不一定带主窗口的 HttpOnly Cookie。
# 主窗口用桌面 Cookie 换一个一次性、短时的预览 token，预览窗先访问
# `/__desktop?t=...&next=...` 拿到自己的 Cookie，再跳转到预览页。
_PREVIEW_TOKENS: dict[str, tuple[str, float]] = {}
_PREVIEW_LOCK = threading.Lock()
PREVIEW_TOKEN_TTL = 300.0


def issue_preview_token(next_url: str) -> str:
    if not next_url.startswith("/") or next_url.startswith("//"):
        raise ValueError("预览跳转只能走本机相对路径")
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _PREVIEW_LOCK:
        for key, (_url, exp) in list(_PREVIEW_TOKENS.items()):
            if exp <= now:
                _PREVIEW_TOKENS.pop(key, None)
        _PREVIEW_TOKENS[token] = (next_url, now + PREVIEW_TOKEN_TTL)
    return token


def take_preview_token(token: str) -> str:
    token = (token or "").strip()
    if not token:
        return ""
    with _PREVIEW_LOCK:
        item = _PREVIEW_TOKENS.pop(token, None)
    if not item or item[1] <= time.time():
        return ""
    return item[0]

# 当前 HTTP 请求是不是“远程来源”。中间件在每个请求进入时设置；同步端点
# 在线程池里运行时 anyio 会复制 contextvars，定时任务/启动运行据此决定
# 这一轮能不能沿用桌面权限（不能只信 TCP 回环）。
REQUEST_REMOTE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "laser_request_remote", default=False)


def build_sandbox() -> Sandbox:
    """读区/写区可能在运行中被改过，所以沙箱不写死，按当前配置重建。"""
    return Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir,
                   own_roots=(BASE_DIR, RESOURCE_DIR))


def live_run(cid: str) -> dict | None:
    """这段对话此刻有没有一轮在跑（没跑返回 None）。

    给两处用：左侧列表画"运行中"点，以及 `GET /api/conversation/{cid}` ——
    界面切回来时要靠它决定"要不要接上那条流"。**看内存里的 RUNS，不看磁盘**：
    轮次是跑完才落盘的，磁盘上根本查不到"正在跑"这件事。

    遍历时复制一份 values：运行线程随时会往 RUNS 里塞新会话，
    直接迭代正在被修改的 dict 会抛 RuntimeError。
    """
    if not cid:
        return None
    for s in list(RUNS.values()):
        if s.conv_id == cid and not s.finished:
            return {
                "run_id": s.run_id,
                "task": s.task[:200],
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                            time.localtime(s.created)),
                # 这一轮是不是卡在"等你确认"上（联网授权 / 覆盖 / 造工具）。
                # 左侧列表据此在那段对话上挂一条黑底白字的"待确认"。
                "pending": s.pending,
                # 它从哪个节点出发的（分支树的 node id）。分支树在跑的时候也能用，
                # 界面据此判断"切过去还有没有进度可看"，而不是一律拦住。
                "node": getattr(s, "home_node", ""),
            }
    return None


def rebuild_registry():
    """按当前启用列表重建注册表（改技能后立即生效，不用重启）。"""
    global REGISTRY
    REGISTRY = build_registry(CONFIG)
    return REGISTRY


def _sweep_runs() -> None:
    """回收已结束的会话。运行记录本身在磁盘上，不依赖内存里的 session。"""
    now = time.time()
    for rid, s in list(RUNS.items()):
        if s.finished and s.finished_at and now - s.finished_at > RUN_KEEP_SECONDS:
            RUNS.pop(rid, None)
    overflow = len(RUNS) - MAX_SESSIONS
    if overflow > 0:
        # 生成器迭代 RUNS.items() 的同时，别的请求线程正往里塞新会话 ——
        # 同函数第一段的 list() 就是为这个，这里先前漏了（2026-11-22 审查补上）。
        done = sorted(
            (s.finished_at or 0.0, rid) for rid, s in list(RUNS.items()) if s.finished
        )
        for _, rid in done[:overflow]:
            RUNS.pop(rid, None)

SANDBOX = build_sandbox()
# 会话记忆：同一个 conversation_id 的每一轮都往同一个文件里追加
CONVS = ConversationStore(CONFIG.workspace / "conversations")
# 注册表 = 基础工具 + 已启用技能的工具。技能在勾选/取消后要重建它，所以不写死。
REGISTRY = build_registry(CONFIG)
# 正在跑的会话：run_id -> RunSession
RUNS: dict[str, RunSession] = {}
