"""让模型在不确定时停下来问用户（2026-12-05）。

为什么做成工具：规划/执行里有很多“用户没明说”的选择（报告叫什么、图表用哪种、
要不要覆盖原文件）。模型猜错一次，后面全白做；让用户点一下，比反复重规划便宜。

工具只负责把问题转成 `confirm_request` 事件（kind=ask_user），前端用底部选择条
渲染。答案通过现有的 `RunSession.ask_choice` 回传，和危险操作确认共用一条通道，
所以超时/取消/并发保护都不用另写一套。
"""
from __future__ import annotations

import re

from pydantic import BaseModel, Field

from ..registry import Tool, ToolContext
from ..schemas import ToolResult

# 这些词单独成选项等于没问：用户还是不知道具体选什么。自定义输入框
# 已经承担了“其他”的角色，所以选项本身必须落在当前任务上。
_GENERIC_OPTIONS = {
    "继续", "取消", "确定", "确认", "好的", "好", "可以", "是", "否",
    "其他", "其它", "跳过", "稍后", "随便", "默认", "按默认", "先这样",
    "停止", "下一步", "continue", "cancel", "ok", "yes", "no", "other",
    "skip", "default",
}


def _plain(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?:：；;]+", "", str(text or "")).lower()


class AskUserArgs(BaseModel):
    question: str = Field(description="要问用户的问题，一句话说清楚，不要把整段背景塞进来")
    header: str = Field(default="", description="短标题，最多 30 字，例如「报告格式」")
    options: list[str] = Field(default_factory=list, description=(
        "必须给 2-5 个与当前任务直接相关的具体选项，每个选项一句话。"
        "不要用“继续/取消/其他”这类空泛选项；用户还可以自己写答案"))
    allow_custom: bool = Field(default=True, description="是否允许用户自己写答案，默认允许")


def _ask_user(ctx: ToolContext, question: str, header: str = "",
              options: list[str] | None = None,
              allow_custom: bool = True) -> ToolResult:
    question = " ".join(str(question or "").split()).strip()
    if not question:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="问题不能为空")

    opts: list[str] = []
    for raw in options or []:
        label = " ".join(str(raw or "").split()).strip()
        if label and label not in opts:
            opts.append(label[:120])
        if len(opts) >= 5:
            break
    if len(opts) < 2:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error="ask_user 至少要给 2 个与当前任务相关的选项；"
                  "请补充具体选项后重试（自定义输入不能替代选项）",
        )
    generic = [x for x in opts if _plain(x) in _GENERIC_OPTIONS]
    if generic:
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error=f"选项太泛：{'、'.join(generic)}。"
                  "请改成与当前任务直接相关的具体选择，例如具体格式、数据口径、"
                  "目标风格或处理方式；不要用继续/取消/其他这类词",
        )

    request = {
        "kind": "ask_user",
        "tool": "ask_user",
        "target": question[:120],
        "question": question,
        "header": " ".join(str(header or "").split()).strip()[:30] or "需要你决定",
        "allow_custom": bool(allow_custom),
        "task": str(getattr(ctx, "task", "") or "")[:180],
    }
    choices = [{"value": f"opt{i}", "label": label}
               for i, label in enumerate(opts, 1)]
    try:
        value = str(ctx.ask_choice(request, choices) or "").strip()
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="ASK_FAILED",
                          error=f"提问失败：{type(e).__name__}: {e}")

    if not value or value in {"deny", "cancel", "stop"}:
        # 用户点“跳过/关闭”不等于停掉整轮任务：让这一步正常结束，
        # 模型看到 declined=True 后按已有信息继续，别反复追问。
        return ToolResult(
            ok=True,
            data={"question": question, "answer": "", "declined": True},
            summary="用户跳过了这个问题",
            notes=["用户没有回答。不要重复追问；按已有信息继续，或停下来等用户。"],
        )
    if value.startswith("custom:"):
        answer = value.split(":", 1)[1].strip()
        if not answer:
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="用户提交了空的自定义回答")
        return ToolResult(
            ok=True,
            data={"question": question, "answer": answer, "custom": True},
            summary=f"用户回答：{answer[:500]}",
        )
    for i, label in enumerate(opts, 1):
        if value == f"opt{i}":
            return ToolResult(
                ok=True,
                data={"question": question, "answer": label,
                      "value": value, "custom": False},
                summary=f"用户选择：{label}",
            )
    # 兼容前端/老调用直接回传选项文本
    return ToolResult(
        ok=True,
        data={"question": question, "answer": value, "custom": True},
        summary=f"用户回答：{value[:500]}",
    )


TOOLS = [
    Tool(
        name="ask_user",
        description=(
            "当你需要用户做决定、信息不足、存在多个合理方向、或不确定用户偏好时，"
            "停下来问用户。必须给出 2-5 个**与当前任务直接相关**的具体选项，"
            "用户也可以自己写答案；不要用继续/取消/其他这类空泛选项。"
            "**不要**用它问能从文件、工具或上下文查到的事；也不要连续追问。"
            "问完拿到答案就继续做，不要重复问同一个问题"),
        category="compute",
        args_model=AskUserArgs,
        fn=_ask_user,
        # 和危险操作确认共用 confirm 通道；并行调度器会把它排除，避免多个
        # 子任务同时抢同一个确认槽位。
        interactive=True,
    ),
]
