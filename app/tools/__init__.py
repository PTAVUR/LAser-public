from __future__ import annotations

from ..registry import ToolRegistry
from . import ask, chart, code, export, fs, pptx, report, shell, spawn, stats, web

# 基础工具：不依赖外部程序，任何场景都在。技能（skills/ 下各目录）在
# app/skills.py 里另外加载，见 build_registry 的说明。
BASE_MODULES = (fs, stats, chart, report, export, pptx, code, web, spawn, ask, shell)


def build_registry() -> ToolRegistry:
    """只装基础工具。

    要"基础 + 已启用技能"的完整注册表，用 `app.skills.build_registry(cfg)`。
    分成两层是因为技能可以被用户关掉：停用的技能不能只是界面不显示，
    它的工具必须真的不在注册表里，否则模型照样能调到。
    """
    reg = ToolRegistry()
    for mod in BASE_MODULES:
        for tool in mod.TOOLS:
            reg.register(tool)
    return reg


__all__ = ["build_registry", "BASE_MODULES"]
