"""HTTP 路由：按功能分组，server.py 只做装配。"""
from __future__ import annotations


def as_bool(value) -> bool:
    """把前端/脚本可能传来的 "false" 字符串按布尔语义解析。

    `bool("false")` 是 True —— 统一放在这里，设置、会话等接口共用同一套口径。
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)
