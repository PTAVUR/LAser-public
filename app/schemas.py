"""数据契约层。

整个项目最重要的一点：Plan 是**可序列化的数据结构**，不是提示词里的一段文字。
前端画步骤条、单步重跑、失败重规划、trace 落盘，全部依赖这里的结构。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

StepStatus = Literal["pending", "running", "done", "failed", "skipped"]


class Step(BaseModel):
    id: str = Field(description="步骤唯一标识，如 s1、s2")
    # title 允许缺省：真实模型重规划时经常只给 tool+args，
    # 为了少一个字段就整条重规划作废，代价太大，这里补一个占位标题。
    title: str = Field(default="", description="给人看的一句话，中文")
    tool: str = Field(description="要调用的工具名，必须来自工具清单")
    args: dict[str, Any] = Field(default_factory=dict, description="工具入参")
    depends_on: list[str] = Field(default_factory=list, description="依赖的步骤 id")
    # 能不能和**同批**的其它步骤同时跑（2026-10-31 多智能体）。
    # 缺省 False = 串行，这是刻意的：模型不主动标就绝不会并行 ——
    # 规划错了顶多慢一点，并行错了会拿不到数据、产出错的东西。
    # 只有"这一步不依赖前面任何一步的结果，也没有别人在读它的数据"时才该为 True，
    # 例如"分别查三个城市的天气""分别统计三张不相干的表"。
    parallel: bool = Field(
        default=False,
        description="是否可以与同批其它步骤同时执行（仅当完全不依赖其他步骤时为 true）",
    )
    # 运行时状态：这一步在并行批里失败过，重跑必须单步走。
    # 不能只清 `parallel`：`spawn_task` **不看** parallel 标记（拆出来就是要并行），
    # 只清它的话失败批会被反复重新成批，一直烧到 MAX_STEPS（2026-10-31 实测 4 批 × 3 步）。
    retry_solo: bool = Field(default=False, exclude=True)
    status: StepStatus = "pending"
    note: str = ""

    def model_post_init(self, __context: Any) -> None:
        if not self.title.strip():
            self.title = f"{self.tool} 步骤" if self.tool else self.id


class Plan(BaseModel):
    # goal 给默认值：模型回闲聊时通常只给 kind+reply，不该因为少一个字段就整条作废
    goal: str = Field(default="", description="对用户任务的一句话复述")
    steps: list[Step] = Field(default_factory=list)
    # chat = 只是聊天，不该动工具；task = 真的要干活
    kind: Literal["task", "chat"] = Field(default="task", description="task 或 chat")
    reply: str = Field(default="", description="kind=chat 时直接回给用户的话")
    # 「假设账本」（2026-11-23）：用户说法有歧义、但按现有数据能定下来的取舍，
    # 规划时写在这里，收尾时原样告诉用户。以前歧义只有两条路 —— 猜（不声明，
    # 用户不知道结论建立在什么前提上）或追问（打断节奏）。技术性歧义按数据定、
    # 业务性歧义才问，是"歧义分级"最便宜的落地。
    assumptions: list[str] = Field(
        default_factory=list,
        description="做了哪些理解上的取舍（每条一句话，没有就空数组）",
    )

    def public(self) -> dict:
        return self.model_dump()


class ToolResult(BaseModel):
    """所有工具的统一返回。ok/warnings 是触发重规划的判据。"""

    ok: bool = True
    data: Any = None
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    # 纯信息：值得告诉用户，但**不代表结果不可靠**，因此不参与 `needs_replan`
    # 的判断。2026-10-31 加：路线规划命中 2 分钟缓存时原本写进 warnings，
    # 结果每查一条线就触发一次重规划（每次白烧 20~40 秒的模型调用），
    # 而重规划根本解决不了 —— 重查还是命中同一份缓存。
    notes: list[str] = Field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    artifacts: list[str] = Field(default_factory=list)

    # DataFrame 不走 JSON，只在本进程内存里传递，避免把上万行塞进 trace 和前端
    frame: Any = Field(default=None, exclude=True)

    def trace_dict(self) -> dict:
        return self.model_dump(exclude={"frame"})

    @property
    def needs_replan(self) -> bool:
        return (not self.ok) or bool(self.warnings)


# 产物后缀 → 前端用来选图标/预览方式的 kind。
# 唯一正本放这里（2026-11-22 起两份合一）：executor 的 KIND_MAP 与
# api/data 的 _OUT_KIND 原来各抄一份且已漂移（executor 多了 .htm/.markdown/.ico，
# api/data 没跟上 —— 同一个文件在两处显示的 kind 会不一样）。
# schemas 是契约层，executor / orchestrator / api 三方本来就都 import 它。
KIND_MAP = {
    ".html": "html", ".htm": "html", ".svg": "svg", ".pdf": "pdf",
    ".docx": "docx", ".pptx": "pptx", ".xlsx": "xlsx", ".xlsm": "xlsx", ".csv": "csv",
    ".md": "md", ".markdown": "md", ".txt": "txt", ".json": "json",
    # 图片单独归一类，前端据此显示"图片"标签，预览时走 <img>
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image", ".ico": "image",
    # 音频/视频：前端用原生 <audio>/<video> 或 ffmpeg 转码预览。
    ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".aac": "audio",
    ".flac": "audio", ".ogg": "audio", ".oga": "audio", ".opus": "audio",
    ".wma": "audio", ".ape": "audio", ".amr": "audio", ".aiff": "audio",
    ".aif": "audio", ".mka": "audio", ".ac3": "audio", ".dts": "audio",
    ".mid": "audio", ".midi": "audio", ".weba": "audio", ".ncm": "audio",
    ".mp4": "video", ".m4v": "video", ".webm": "video", ".ogv": "video",
    ".mov": "video", ".mkv": "video", ".avi": "video", ".flv": "video",
    ".wmv": "video", ".ts": "video", ".mts": "video", ".m2ts": "video",
    ".3gp": "video", ".rmvb": "video", ".rm": "video", ".mpg": "video",
    ".mpeg": "video", ".vob": "video", ".asf": "video", ".f4v": "video",
}
