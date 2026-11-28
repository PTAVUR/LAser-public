"""桌面提醒：任务栏闪一下 +（可选）一声提示音。

为什么要自己做：pywebview 没有跨平台的"发系统通知"接口，装 win10toast 之类
又要在打包时带一堆依赖。这里只用 `ctypes` 调 user32 和 `winsound`，
零依赖、零后台线程，失败也只是"没提醒到"，不该影响任何主流程。

**声音是可关的**（`NOTIFY_SOUND=0` 或设置里的开关）：有人用耳机开会，
突然"叮"一声比不提醒更糟。闪任务栏不吵人，所以一直保留。
"""
from __future__ import annotations

import ctypes
import os
import sys

FLASHW_ALL = 0x00000003
FLASHW_TIMERNOFG = 0x0000000C


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("hwnd", ctypes.c_void_p),
        ("dwFlags", ctypes.c_uint),
        ("uCount", ctypes.c_uint),
        ("dwTimeout", ctypes.c_uint),
    ]


def _our_windows() -> list[tuple[int, str]]:
    """枚举**本进程**里可见的顶层窗口，返回 [(hwnd, 标题)]。

    为什么不 FindWindowW(标题)：它要求标题精确匹配，而窗口标题是
    `"LAser · 本地智能体"`、调用方传的又是人话（"定时任务没达标"），
    对不上的时候它安静地返回 0 —— 整个提醒功能就这么静默失效了。
    按进程号找窗口既不用维护标题常量，也不会闪到别人的窗口。
    """
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    out: list[tuple[int, str]] = []
    pid = os.getpid()
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def visit(hwnd, _param):
        owner = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            out.append((int(hwnd or 0), buf.value))
        return True

    user32.EnumWindows(proc(visit), 0)
    return out


def _our_window(title: str = "") -> int | None:
    """找主窗口。`title` 只用来优先匹配，对不上就退回本进程第一个可见窗口。"""
    try:
        wins = _our_windows()
    except Exception:  # noqa: BLE001
        return None
    want = str(title or "").strip().lower()
    for hwnd, text in wins:
        if want and want in text.lower():
            return hwnd
    for hwnd, text in wins:
        if text.lower().startswith("laser"):
            return hwnd
    return wins[0][0] if wins else None


def flash(title: str = "") -> bool:
    """任务栏图标闪到用户切回来为止（FLASHW_TIMERNOFG）。"""
    hwnd = _our_window(title)
    if not hwnd:
        return False
    try:
        info = _FLASHWINFO(ctypes.sizeof(_FLASHWINFO), hwnd,
                           FLASHW_ALL | FLASHW_TIMERNOFG, 0, 0)
        user32 = ctypes.windll.user32
        user32.FlashWindowEx.restype = ctypes.c_bool
        return bool(user32.FlashWindowEx(ctypes.byref(info)))
    except Exception:  # noqa: BLE001
        return False


def beep() -> bool:
    """一声轻提示音。用系统提示音而不是正弦波，音量跟随用户的系统设置。"""
    if sys.platform != "win32":
        return False
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONASTERISK)
        return True
    except Exception:  # noqa: BLE001
        return False


def notify(title: str = "LAser", body: str = "", sound: bool = True) -> dict:
    """返回做了什么，方便自测断言、也方便前端在日志里看一眼。

    `title` 只用来挑窗口（优先匹配标题里含这几个字的），`body` 是给日志/自测看的文案。
    原来这里调的是 `flash()`（不带 title），调用方传什么都影响不到闪窗。
    """
    return {"flashed": flash(title), "beeped": beep() if sound else False,
            "sound_enabled": bool(sound), "title": title, "body": body}
