"""把「一整件事」交给子智能体（2026-10-31）。

为什么做成一个**工具**，而不是给 `Step` 加个 `delegate` 字段：
给 Step 加字段意味着 Plan 里要允许"没有 tool 的步骤"，那 `_sanitize`（只保留
工具存在的步骤）、前端步骤卡、重规划全都要跟着改；做成工具则完全落在现有机制里 ——
它就是一个普通工具调用，能进并行批次、能重试、能出现在 trace 和步骤卡上。

真正的干活不在这里：这里只把参数转给 `ctx.spawn`（执行器注入的回调）。
调模型、拼提示词属于 executor 的职责，工具层不该碰 —— 这样自测里塞个假 spawn
就能验完整链路，不用起模型。
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from ..registry import Tool, ToolContext
from ..schemas import ToolResult


class SpawnArgs(BaseModel):
    goal: str = Field(description=(
        "要独立完成的那件事。用自己的话写清目标和验收标准，"
        "例如「统计 data/sales.csv 各品类的销量，给出前三名和各自占比」"))
    hint: str = Field("", description=(
        "可选提示：用哪个文件、要什么输出格式、有什么约束。"
        "**不要**在这里写步骤 —— 步骤由子智能体自己定"))


def _spawn_task(ctx: ToolContext, goal: str, hint: str = "") -> ToolResult:
    spawn = getattr(ctx, "spawn", None)
    if spawn is None:
        return ToolResult(ok=False, error_code="NO_SPAWN",
                          error="当前运行没有装子智能体入口（ctx.spawn 为空），"
                                "改成直接用普通工具做这件事")
    return spawn(goal, hint)


TOOLS = [
    Tool(
        name="spawn_task",
        description=(
            "把**一整件事**交给一个子智能体独立完成：它自己规划步骤、自己调工具、自己总结。"
            "适合任务里有几件彼此独立、每件都要多步才能做完的事 —— "
            "同时派几个 spawn_task 出去会并行执行，比一条条串着做快得多。"
            "**不要**用它做单步就能完成的事；也不要给它写具体步骤，只写目标与验收标准"),
        category="compute",
        args_model=SpawnArgs,
        fn=_spawn_task,
        # 子任务里可能调 make_chart / render_report 等落盘工具：远程无租约时
        # 入口就拒绝，别把整件事派出去再让每个子步骤失败。
        write=True,
    ),
]
