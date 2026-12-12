"""工具箱技能的工具：查 → 造 → 用。

三个工具各管一件事，故意不多给：

    tool_list   看工具箱里有什么（**每次动手前先调它**）
    tool_make   写一个新工具（先弹确认框，用户同意才落盘）
    tool_run    跑一个已有的工具

为什么"造"和"用"要分开：造的时候用户在等一个解释和一次确认，跑的时候用户只想要结果。
合成一个工具会让"点了同意就立刻跑"变成默认行为 —— 用户还没看清用途，代码已经执行了。
`tool_make` 里的 `sample` 是唯一允许"造完顺手跑一次"的口子，而且那一次也在同意范围内。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app import toolsmith
from app.registry import Tool, ToolContext
from app.schemas import ToolResult


def _cfg(ctx: ToolContext):
    if getattr(ctx, "cfg", None) is not None:
        return ctx.cfg
    from app.config import CONFIG     # 自测里没有跑完整运行时，退回全局配置
    return CONFIG


# ── 参数模型 ────────────────────────────────────────────────────────
class ListArgs(BaseModel):
    keyword: str = Field("", description="按名字或用途过滤，留空就列全部")


class MakeArgs(BaseModel):
    name: str = Field(..., description="工具名，英文小写加下划线，例如 docx_tables_to_xlsx")
    purpose: str = Field(..., description="一句话用途，会显示给用户、也存进工具箱")
    code: str = Field(..., description=(
        "完整的 Python 代码。必须有 `def run(args, ctx):`，返回 "
        "{\"ok\": True, \"summary\": \"...\", \"data\": {...}}。"
        "写文件用相对路径即可（落在成品目录）；不许起进程/联网/删改系统文件"))
    params: dict[str, Any] = Field(default_factory=dict, description=(
        "参数表，例如 {\"path\": {\"type\": \"str\", \"desc\": \"Word 文件路径\", \"required\": true}}"))
    sample: dict[str, Any] | None = Field(None, description=(
        "可选：落盘后立刻用这组参数试跑一次，把结果一起返回（省一步 tool_run）"))
    replace: bool = Field(False, description="已经有同名工具时是否覆盖它")


class RunArgs(BaseModel):
    name: str = Field(..., description="工具名（tool_list 里看到的那个）")
    args: dict[str, Any] = Field(default_factory=dict, description="传给工具的参数对象")


# ── 实现 ────────────────────────────────────────────────────────────
# 注意签名：注册表的调用约定是 `tool.fn(ctx, **参数)` —— ctx 是**第一个位置参数**，
# 其余字段按 schema 展开成关键字参数。这里三个函数原先写成了 `(args, ctx)`，
# 与约定相反，结果一调就 `TypeError: _tool_list() got an unexpected keyword argument`，
# 三个工具箱工具**从来没成功执行过**（2026-10-31 并行测试时才发现）。
def _tool_list(ctx: ToolContext, keyword: str = "") -> ToolResult:
    items = toolsmith.list_tools(_cfg(ctx))
    kw = (keyword or "").strip().lower()
    if kw:
        items = [x for x in items if kw in x["name"].lower()
                 or kw in x["summary"].lower() or kw in x["title"].lower()]
    if not items:
        return ToolResult(
            ok=True, data=[],
            summary="工具箱里没有现成的工具，需要的话用 tool_make 写一个")
    lines = []
    for x in items:
        parts = []
        for key, spec in (x["params"] or {}).items():
            spec = spec if isinstance(spec, dict) else {}
            typ = str(spec.get("type") or "str")
            need = "必填" if spec.get("required") else "可选"
            desc = str(spec.get("description") or spec.get("desc") or "").strip()
            if len(desc) > 36:
                desc = desc[:34] + "…"
            parts.append(f"{key}:{typ}({need})" + (f" {desc}" if desc else ""))
        ps = "；".join(parts) or "无参数"
        lines.append(f"- {x['name']}：{x['summary']}"
                     f"（参数：{ps}；用过 {x['runs']} 次）")
    return ToolResult(ok=True, data=items,
                      summary=f"工具箱里有 {len(items)} 个工具：\n" + "\n".join(lines))


def _tool_make(ctx: ToolContext, name: str, purpose: str, code: str,
               params: dict[str, Any] | None = None,
               sample: dict[str, Any] | None = None,
               replace: bool = False) -> ToolResult:
    cfg = _cfg(ctx)
    slug = toolsmith._slug(name)
    params = params or {}

    # 先做静态检查：代码本身不合规就别去打扰用户了（问了也是白问）
    problems = toolsmith.check_code(code)
    if problems:
        return ToolResult(
            ok=False, error_code="TOOL_CODE_REJECTED",
            error="这份工具代码不能接受：" + "；".join(problems)
                  + "。改掉这些再提交一次（不要绕过检查，也不要换个名字重试）")

    folder = toolsmith.skill_dir(cfg) / slug
    # 用户点头之前不落盘 —— 这是"不能损害用户电脑"里最关键的一条
    approved = ctx.confirm({
        "kind": "make_tool",
        "name": slug,
        "title": name,
        "purpose": purpose,
        "params": params,
        "path": str(folder),
        "code": (code or "")[:4000],
        "sample": bool(sample),
    })
    if not approved:
        return ToolResult(
            ok=False, error_code="USER_DENIED",
            error=("用户没有同意生成这个工具。不要再申请同一个工具、也不要换个名字再来一次；"
                   "改用手上已有的工具尽量做完，做不到的部分直接说清差在哪儿、"
                   "用户自己一步怎么搞定。不能因为造不了工具就交白卷。"))

    try:
        folder = toolsmith.save_tool(cfg, name, purpose, params,
                                     code, replace=replace)
    except toolsmith.ToolCodeError as e:
        return ToolResult(ok=False, error_code="TOOL_CODE_REJECTED", error=str(e))

    out = f"已保存工具 `{slug}` → {folder}"
    data: dict[str, Any] = {"name": slug, "path": str(folder)}

    if sample is not None:
        res = toolsmith.run_tool(cfg, slug, sample, ctx)
        data["sample"] = toolsmith.jsonable(res)
        val = res.get("value")
        sample_ok = bool(res.get("ok")) and not (
            isinstance(val, ToolResult) and not val.ok) and not (
            isinstance(val, dict) and val.get("ok") is False)
        if sample_ok:
            out += f"\n用样例参数试跑了一次，成功：{_brief(val)}"
        else:
            reason = (getattr(val, "error", "") if isinstance(val, ToolResult)
                      else val.get("error") if isinstance(val, dict) else "")
            out += (f"\n用样例参数试跑失败：{reason or res.get('error')}"
                    "。改代码后用 replace=true 重写同一个工具。")
    else:
        out += "。下一步用 tool_run 跑一次验证，再拿结果回答用户。"
    return ToolResult(ok=True, summary=out, data=data)


def _tool_run(ctx: ToolContext, name: str, args: dict[str, Any] | None = None) -> ToolResult:
    cfg = _cfg(ctx)
    raw = dict(args or {})
    folder = toolsmith.skill_dir(cfg) / toolsmith._slug(name)
    meta = toolsmith.read_meta(folder) if folder.is_dir() else {}
    raw = toolsmith.normalize_args(meta, raw)
    params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
    missing = []
    for key, spec in params.items():
        spec = spec if isinstance(spec, dict) else {}
        if not spec.get("required"):
            continue
        value = raw.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(key)
    if missing:
        detail = []
        example = {}
        for key, spec in params.items():
            spec = spec if isinstance(spec, dict) else {}
            typ = str(spec.get("type") or "str")
            need = "必填" if spec.get("required") else "可选"
            desc = str(spec.get("description") or spec.get("desc") or "").strip()
            detail.append(f"{key}（{need}，{typ}）" + (f"：{desc}" if desc else ""))
            example[key] = "..." if spec.get("required") else ""
        return ToolResult(
            ok=False, error_code="BAD_ARGS",
            error=(f"工具 {name} 缺少必填参数：{', '.join(missing)}。"
                   f"它需要：{'；'.join(detail)}。"
                   f"调用示例：tool_run(name=\"{name}\", "
                   f"args={json.dumps(example, ensure_ascii=False)})"),
        )
    try:
        res = toolsmith.run_tool(cfg, name, raw, ctx)
    except toolsmith.ToolCodeError as e:
        return ToolResult(ok=False, error_code="NO_SUCH_TOOL", error=str(e))
    if not res.get("ok"):
        return ToolResult(ok=False, error_code=res.get("error_code") or "TOOL_FAILED",
                          error=res.get("error", "工具执行失败"))
    val = res.get("value")
    # 生成工具自己返回 ok:false 时，tool_run 不能把它包装成成功。
    if isinstance(val, ToolResult) and not val.ok:
        return val
    if isinstance(val, dict) and val.get("ok") is False:
        return ToolResult(
            ok=False, error_code=str(val.get("error_code") or "TOOL_FAILED"),
            error=str(val.get("error") or val.get("summary") or "生成工具执行失败"),
        )
    toolsmith.touch_run(cfg, name)
    summary, data = _unpack(val)
    data = toolsmith.jsonable(data)
    # 生成的工具会把成品路径放在 artifacts 里（ctx.sandbox.rel(...) 那种虚拟路径），
    # 往上带一层：不带的话界面上只有一句话，用户还得自己去 output 目录里翻。
    arts: list[str] = []
    if isinstance(val, dict):
        raw = val.get("artifacts") or []
        if isinstance(raw, (str, Path)):
            raw = [raw]
        arts = [str(x) for x in raw if str(x).strip()][:8]
        if not arts:
            payload = val.get("data") if isinstance(val.get("data"), dict) else val
            for key in ("output", "path", "file", "out"):
                cand = payload.get(key) if isinstance(payload, dict) else None
                if isinstance(cand, (str, Path)) and str(cand).strip():
                    arts.append(str(ctx.sandbox.rel(Path(cand))))
                    break
    return ToolResult(ok=True, summary=summary or f"`{name}` 执行完成",
                      data=data, artifacts=arts)


def _brief(val: Any, limit: int = 200) -> str:
    text = _unpack(val)[0] or str(val)
    return text if len(text) <= limit else text[:limit] + "…"


def _unpack(val: Any) -> tuple[str, Any]:
    """生成的工具可以返回 dict / ToolResult / 字符串，这里统一成 (summary, data)。"""
    if isinstance(val, ToolResult):
        return val.summary, val.data
    if isinstance(val, dict):
        if val.get("ok") is False:
            return str(val.get("summary") or val.get("error") or "工具报告失败"), val
        return str(val.get("summary") or ""), val.get("data", val)
    if val is None:
        return "", None
    return str(val), val


TOOLS = [
    Tool(
        name="tool_list",
        description=("查工具箱：已经有哪些现成的小工具、各自的参数与用过几次。"
                     "**每次想造工具之前先调它**，避免重复造同一个东西"),
        category="read",
        args_model=ListArgs,
        fn=_tool_list,
    ),
    Tool(
        name="tool_make",
        description=("写一个新的小工具并存进工具箱（会先让用户看用途和代码、点头才落盘）。"
                     "适合现有工具做不到的机械活：批量改名、抽文档里的表格、转换格式、按规则拆表"),
        category="compute",
        args_model=MakeArgs,
        fn=_tool_make,
        # 落盘前要让用户看代码、点头才写，属于"会停下来等人"的工具：
        # 并行时两个从 AI 会抢同一个确认槽位，所以调度器会把它排除在批次之外。
        interactive=True,
        write=True,
        local_only=True,
    ),
    Tool(
        name="tool_run",
        description="运行工具箱里已有的工具（tool_list 里看到的那些），传 name 与 args",
        category="compute",
        args_model=RunArgs,
        fn=_tool_run,
        # 生成的工具经常写成品文件，远程无租约时入口统一拦下。
        write=True,
    ),
]
