"""统一错误记录：任何逃到顶层的异常，都在 laser.log 里留一行带栈的记录。

## 为什么需要这一层

之前的日志只有"启动到哪一步了"这类 print。异常能不能进日志，全看它恰好有没有被
某个 `except` 打印出来 —— 于是最常见的情况是：界面报了一句话，日志里什么都没有，
只能靠猜（大模型调用失败那次就是这样，事后完全追不到原因）。

这里把四个逃逸口一次性堵上：

1. **主线程未捕获**（`sys.excepthook`）
2. **任何子线程未捕获**（`threading.excepthook`，Python 3.8+；线程池里的 worker 也算）
3. **析构期异常**（`sys.unraisablehook`，`__del__` 里抛的那种）
4. **HTTP 500 与前端 JS 报错**（见 server.py 的处理器与 `/api/client-error`）

## 记录长什么样

一行一条，栈跟在后面缩进，方便直接 grep：

    2026-10-29 15:20:31.123 [ERR] thread=agent-2026... NameError: name 'x' is not defined
        Traceback (most recent call last):
          File "app/executor_loop.py", line 210, in run_agent
        ...

## 两条自我约束

- **只在逃逸处记，不在每个 `except` 里记**。预期内的失败（工具返回 ok=False、
  缓存读不到、网页打不开）走的是正常错误分支，不是日志关注的"意外"。
  把它们全记下来，日志会被噪音淹掉，真出问题时反而找不到。
- **日志自己出问题绝不影响主流程**。写盘失败、轮转失败、句柄被占用，一律吞掉。
"""
from __future__ import annotations

import sys
import re
import threading
import time
import traceback
from pathlib import Path

# 错误信息里可能带完整 Key / Bearer token（模型的 401 常把 Key 回显出来）。
# 日志会长期留在磁盘上，写之前统一抹掉；只影响日志，不影响界面/工具输出。
_SECRET_RE = re.compile(
    r"(sk-[^\s,;'\"）)]{4,}"
    r"|Bearer\s+[A-Za-z0-9._\-]{12,}"
    r"|(?i:(?:REMOTE_TOKEN|(?:[A-Z0-9]+_)?API_KEY|(?:[A-Z0-9]+_)?TOKEN|SECRET|PASSWORD)\s*=\s*\S+)"
    r"|(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9]))"
)

_LOCK = threading.Lock()
_MAX_BYTES = 5 * 1024 * 1024      # 超过 5MB 转 .old（失败就算了，下次启动还能转）
_INDENT = "    "

_state: dict = {
    "path": None,
    "fh": None,
    "enabled": True,
    "installed": False,
    "stderr_is_ours": False,
    "rotate_warned": False,
    "retry_at": 0.0,
}
_prev_excepthook = sys.excepthook
_prev_thread_hook = getattr(threading, "excepthook", None)
_prev_unraisable = getattr(sys, "unraisablehook", None)


def _ts() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"


def _default_path() -> Path:
    from .config import CONFIG          # 延迟导入：log 被 config 的调用方导入时不打转

    return CONFIG.log_path


def _open_locked() -> None:
    """打开日志句柄。失败就降级为"只写 stderr"，绝不让调用方感知。"""
    path = _state["path"] or _default_path()
    _state["path"] = path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _state["fh"] = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:
        _state["fh"] = None

    # 桌面模式会把 sys.stderr 重定向到同一份日志；那种情况下再写 stderr 就会重复两行
    try:
        name = getattr(sys.stderr, "name", "")
        _state["stderr_is_ours"] = bool(name) and Path(name).resolve() == path.resolve()
    except Exception:  # noqa: BLE001
        _state["stderr_is_ours"] = False


def _rotate_locked() -> None:
    """超过上限就把当前日志挪成 .old。Windows 上文件被其它句柄占着会失败 —— 吞掉。

    **只在真的关了句柄时才重开**：早退（文件没到上限）不该有副作用，否则每写一行
    日志都多 open 一次文件，几千行下来句柄全靠引用计数回收。
    """
    path = _state["path"]
    fh = _state["fh"]
    closed = False
    # 之前打开失败过（目录只读、文件被独占）：隔 30 秒再试一次。
    # 不重试的话一次瞬时失败就让本次会话的日志永久消失；每行都试又太浪费。
    if fh is None and time.monotonic() >= float(_state.get("retry_at") or 0.0):
        _state["retry_at"] = time.monotonic() + 30.0
        _open_locked()
        fh = _state["fh"]
    try:
        if not path or not path.exists() or path.stat().st_size < _MAX_BYTES:
            return
        if fh is not None:
            fh.close()
            _state["fh"] = None
            closed = True
        old = path.with_name(path.name + ".old")
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
        path.rename(old)
    except OSError as e:
        # 轮转失败（多半是桌面端另一个句柄占着）只提示一次，避免刷屏
        if not _state.get("rotate_warned"):
            _state["rotate_warned"] = True
            try:
                stream = sys.__stderr__
                if stream is not None:
                    stream.write(f"[log] 日志轮转失败（{e}），本次会话继续追加写\n")
            except Exception:  # noqa: BLE001
                pass
    finally:
        if closed:
            _open_locked()


def _emit(level: str, where: str, message: str, tb_text: str = "") -> None:
    """写一行。`where` 用 `模块/对象` 形式，例如 `run_agent/<run_id>`、`http GET /api/run`。"""
    if not _state["enabled"]:
        return
    head = f"{_ts()} [{level}] {where} {message}".rstrip()
    block = head
    if tb_text:
        block += "\n" + "\n".join(
            _INDENT + ln for ln in tb_text.rstrip().splitlines()
        )
    block = _SECRET_RE.sub("<已隐藏>", block)
    with _LOCK:
        _rotate_locked()
        fh = _state["fh"]
        if fh is not None:
            try:
                fh.write(block + "\n")
                fh.flush()
            except Exception:  # noqa: BLE001
                _state["fh"] = None
        if not _state["stderr_is_ours"]:
            try:
                stream = sys.__stderr__
                if stream is not None:
                    stream.write(block + "\n")
                    stream.flush()
            except Exception:  # noqa: BLE001
                pass


def _tb_of(e: BaseException, tb) -> str:
    try:
        return "".join(traceback.format_exception(type(e), e, tb or e.__traceback__))
    except Exception:  # noqa: BLE001
        return ""


# ─────────────────────────────────────────────────────────────
# 对外：三个级别的记录函数
# ─────────────────────────────────────────────────────────────
def exc(where: str, e: BaseException, tb=None, note: str = "") -> None:
    """记一条异常，带完整栈。这是最常用的入口。"""
    msg = f"{type(e).__name__}: {e}"
    if note:
        msg = f"{note}｜{msg}"
    _emit("ERR", where, msg, _tb_of(e, tb))


def warn(where: str, message: str) -> None:
    _emit("WARN", where, message)


def info(where: str, message: str) -> None:
    _emit("INFO", where, message)


# ─────────────────────────────────────────────────────────────
# 全局钩子
# ─────────────────────────────────────────────────────────────
def _on_uncaught(exc_type, exc_value, exc_tb) -> None:
    exc("uncaught", exc_value, exc_tb)
    try:
        _prev_excepthook(exc_type, exc_value, exc_tb)
    except Exception:  # noqa: BLE001
        pass


def _on_thread(args) -> None:
    name = getattr(getattr(args, "thread", None), "name", "?")
    exc(f"thread={name}", args.exc_value, args.exc_traceback,
        note="子线程未捕获")
    if _prev_thread_hook is not None:
        try:
            _prev_thread_hook(args)
        except Exception:  # noqa: BLE001
            pass


def _on_unraisable(args) -> None:
    obj = getattr(args, "object", None)
    exc(f"unraisable={type(obj).__name__ if obj is not None else '?'}",
        args.exc_value, args.exc_traceback, note="析构期异常")
    if _prev_unraisable is not None:
        try:
            _prev_unraisable(args)
        except Exception:  # noqa: BLE001
            pass


def install(path: Path | str | None = None, enabled: bool = True) -> None:
    """装好日志文件与三个钩子。重复调用是空操作（进程内只装一次）。

    `path` 只在自测里用，正常启动留空 —— 走 `.env` 同级目录下的 laser.log。
    """
    if _state["installed"]:
        return
    _state["installed"] = True
    _state["enabled"] = enabled
    _state["path"] = Path(path) if path else _default_path()
    if enabled:
        _open_locked()
    sys.excepthook = _on_uncaught
    if hasattr(threading, "excepthook"):
        threading.excepthook = _on_thread
    if hasattr(sys, "unraisablehook"):
        sys.unraisablehook = _on_unraisable


def stream():
    """当前日志文件句柄（桌面端把 stdout/stderr 指到它上面，避免另开一份）。

    没装日志、或装的时候写不了文件，返回 None。
    """
    return _state["fh"]


def reset_for_test(path: Path | str) -> None:
    """自测专用：换一个日志文件并清空状态。生产代码不要调用。"""
    with _LOCK:
        fh = _state["fh"]
        if fh is not None:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass
        _state.update({"path": Path(path), "fh": None, "enabled": True,
                       "installed": False, "stderr_is_ours": False})
        _open_locked()
