"""OpenDesign MCP 工具入口。

模型不直接看到 OpenDesign 的十几个动态工具，而是通过 `opendesign_call`
调用：`list_skills` / `create_project` / `start_run` / `get_run` /
`get_artifact` 等。这样 OpenDesign 升级工具列表时，LAser 不用重建注册表。
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from .. import opendesign
from ..registry import Tool, ToolContext
from ..schemas import ToolResult


class _StatusArgs(BaseModel):
    pass


class _CallArgs(BaseModel):
    tool: str = Field(description="OpenDesign MCP 工具名，例如 list_skills / create_project / start_run / get_run")
    arguments: dict = Field(default_factory=dict, description="传给该 MCP 工具的参数对象")
    timeout: int = Field(default=120, ge=1, le=600, description="最长等待秒数")


class _ResourceArgs(BaseModel):
    uri: str = Field(default="", description="资源 URI；留空则列出资源")
    kind: str = Field(default="", description="列出时过滤：design-systems / skills / all")
    max_chars: int = Field(default=20000, ge=1000, le=200000,
                           description="读取时最多返回多少字符")


def _status(ctx: ToolContext) -> ToolResult:
    data = opendesign.status()
    if data.get("mcp_connected"):
        summary = f"OpenDesign 已连接：{data.get('install', {}).get('program', '')}；{len(data.get('tools') or [])} 个工具"
    elif data.get("installed"):
        summary = "OpenDesign 已找到，但 MCP 还没连接；到设置 → 插件点「测试 MCP」"
    elif data.get("configured"):
        summary = f"OpenDesign 目录已配置，但未连接：{data.get('error') or '请打开 OpenDesign'}"
    else:
        summary = "还没有关联 OpenDesign；到设置 → 插件选择安装目录"
    return ToolResult(ok=True, data=data, summary=summary)


def _call(ctx: ToolContext, tool: str, arguments: dict | None = None,
          timeout: int = 120) -> ToolResult:
    try:
        result = opendesign.call(tool, arguments or {}, timeout=float(timeout))
    except opendesign.OpenDesignError as e:
        return ToolResult(ok=False, error_code="OPENDESIGN_ERROR", error=str(e))
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="OPENDESIGN_ERROR",
                          error=f"{type(e).__name__}: {e}")
    if result.get("isError"):
        text = ""
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text += str(item.get("text") or "")
        return ToolResult(ok=False, error_code="OPENDESIGN_TOOL_ERROR",
                          error=text or f"OpenDesign 工具 {tool} 返回错误")
    texts = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(str(item.get("text") or ""))
    summary = ("\n".join(texts))[:1200]
    return ToolResult(
        ok=True,
        data={"tool": tool, "result": result},
        summary=summary or f"OpenDesign 工具 {tool} 已返回",
    )


def _resource(ctx: ToolContext, uri: str = "", kind: str = "",
              max_chars: int = 20000) -> ToolResult:
    """列出/读取 OpenDesign 的 MCP resources（设计系统、skills、active context）。"""
    try:
        if str(uri or "").strip():
            data = opendesign.read_resource(uri, max_chars=max_chars)
            return ToolResult(
                ok=True, data=data,
                summary=(f"已读取 {uri}（{data['chars']} 字符"
                         + ("，已截断" if data["truncated"] else "") + "）"),
            )
        items = opendesign.resources(kind)
        design = [x for x in items if "design-systems" in str(x.get("uri") or "")]
        skills = [x for x in items if "/skills/" in str(x.get("uri") or "")]
        return ToolResult(
            ok=True,
            data={"resources": items, "count": len(items),
                  "design_systems": len(design), "skills": len(skills)},
            summary=(f"OpenDesign 资源 {len(items)} 个："
                     f"设计系统 {len(design)}、skills {len(skills)}"),
        )
    except opendesign.OpenDesignError as e:
        return ToolResult(ok=False, error_code="OPENDESIGN_ERROR", error=str(e))
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="OPENDESIGN_ERROR",
                          error=f"{type(e).__name__}: {e}")


TOOLS = [
    Tool(
        name="opendesign_status",
        description=("查看 OpenDesign 是否已关联、安装目录、daemon 与 MCP 连接状态。"
                     "需要先让用户在「设置 → 插件」关联 OpenDesign。"),
        category="compute",
        args_model=_StatusArgs,
        fn=_status,
        local_only=True,
    ),
    Tool(
        name="opendesign_call",
        description=("调用用户本机 OpenDesign 的 MCP 工具。常用：list_skills、"
                     "list_plugins、create_project、start_run、get_run、get_artifact、"
                     "get_project、get_file。先用 opendesign_status 确认已连接。"),
        category="render",
        args_model=_CallArgs,
        fn=_call,
        write=True,
        local_only=True,
    ),
    Tool(
        name="opendesign_resource",
        description=("列出或读取 OpenDesign MCP 资源：设计系统 DESIGN.md、skills 等。"
                     "uri 留空列出；给 uri 读取内容。用它查看/选用 OpenDesign 的审美资源。"),
        category="compute",
        args_model=_ResourceArgs,
        fn=_resource,
        local_only=True,
    ),
]
