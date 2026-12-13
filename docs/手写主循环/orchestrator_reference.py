# -*- coding: utf-8 -*-
r"""最新架构的完整可运行参考入口（不是教学假实现）。

真正的完整参考实现是生产代码：

    <LAser 仓库>\app\orchestrator.py

它包含 2166 行：规划模型 + 执行模型 + 自救 + 并行 + 复核 + 续跑 + 收尾。
这个文件只做两件事：

    1. 把 app 目录放进 sys.path，方便从 docs 目录直接 import；
    2. 原样导出 `Orchestrator` 和 `run_agent`，证明入口签名与
       `app/executor.py::run_agent` 完全一致。

为什么不在 docs 里复制一份 2166 行：
    复制会漂移。生产实现只有一份，手写外壳（orchestrator_shell.py）逐方法对照它；
    这个 reference 只做“可运行入口/兼容性验证”。

用法：
    cd <LAser 仓库>
    python -c "from docs.手写主循环.orchestrator_reference import run_agent; print(run_agent)"

切换最新架构：
    在 .env 写 `AGENT_ARCH=orchestrator`。
    `app/api/runs.py::_run_thread` 会走 `app/orchestrator.py::run_agent`，
    这就是本文件导出的同一个函数。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 本文件在 <LAser 仓库>\docs\手写主循环\ 下；parents[2] = <LAser 仓库>
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 生产级完整实现（2166 行）；这里不复制，只导出。
from app.orchestrator import Orchestrator, run_agent  # noqa: E402

__all__ = ["Orchestrator", "run_agent"]


if __name__ == "__main__":
    print("完整参考实现：", ROOT / "app" / "orchestrator.py")
    print("入口：run_agent", run_agent)
    print("类：Orchestrator", Orchestrator)
    print("切换：在 .env 写 AGENT_ARCH=orchestrator")
