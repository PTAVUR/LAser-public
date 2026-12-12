"""工具注册层：统一 schema、统一错误语义、统一调用入口。

设计上的两个关键取舍：
1. 工具是**参数化**的，不让模型直接写 Python 代码执行 —— 安全、可控、可调试。
2. 每个工具都返回 ToolResult(ok, data, warnings)，warnings 非空就是“结果不可信”，
   这是 Replanner 判断要不要重规划的输入，而不是靠再问一次大模型。
"""
from __future__ import annotations

import json
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from pydantic import BaseModel, ValidationError

from .output_layout import OutputNameError, output_path
from .sandbox import Sandbox, SandboxError
from .schemas import ToolResult


def where_from(e: BaseException, root: Path | None = None) -> str:
    """把异常发生的**文件名:行号**摘成一行，给用户和修错助手用。

    为什么必须留：工具内部的意外异常（`zip(strict=True)` 长度不一致、
    取列取空、索引越界）都是**程序自己的 bug**，用户改不了数据也绕不过去 ——
    他唯一能做的是点「需要帮助」把报错交给修错助手，而修错助手要定位，
    报错里就必须有位置。以前这里只留 `ValueError: …`，traceback 被就地丢掉，
    助手只能凭关键词猜文件（2026-11-01 代码体检时补上）。

    只留最后 3 帧：真正出错的那一帧在最后，上面的调用栈对修错没有帮助，
    太长还会把界面上的错误条撑爆。
    """
    tb = traceback.extract_tb(e.__traceback__)
    if not tb:
        return ""
    # 去掉"调度器自己那一层"：`registry.call` 只是 `try/except` 把异常接住的地方，
    # 它不是出错点。不去掉的话，工具里抛的错会被记成"registry.py:372 in call"，
    # 修错助手会去改调度器 —— 那是南辕北辙。
    frames = [
        f for f in tb
        if not (Path(f.filename).name == "registry.py" and f.name in ("call", "where_from"))
    ] or tb
    frames = frames[-3:]
    return " ← ".join(
        f'File "{_short_path(f.filename, root)}", line {f.lineno}, in {f.name}'
        for f in frames
    )


def _short_path(filename: str, root: Path | None) -> str:
    """尽量给相对路径：`app/tools/chart.py` 比 `F:\\LAser\\app\\tools\\chart.py` 好读，
    换台机器装到别的目录也还认得出来。"""
    if not filename:
        return "?"
    p = Path(filename)
    for base in ((root,) if root else ()) + (Path.cwd(),):
        try:
            return p.relative_to(base).as_posix()
        except (ValueError, OSError):
            continue
    return p.as_posix()


def internal_error_text(e: BaseException) -> str:
    """工具内部异常的**对外说法**：一句话讲清"这是程序的 bug、不是你的数据有问题"，
    后面紧跟位置，最后给用户一条明确的出路。"""
    where = where_from(e)
    head = f"{type(e).__name__}: {e}"
    # zip 的原始报错是英文且很抽象（"argument 2 is longer than argument 1"），
    # 补一句人话，否则用户完全不知道发生了什么。
    if isinstance(e, ValueError) and "zip()" in str(e):
        head += "（程序内部的两个列表长度不一致）"
    text = f"{head}\n位置：{where}" if where else head
    return text + "\n这是程序自身的问题，不是你的数据或操作有问题；改不了就点「需要帮助」交给修错助手。"


def read_csv_smart(path: Path) -> pd.DataFrame:
    """Windows 上 CSV 编码是必踩的坑：UTF-8 带 BOM / GBK / UTF-16 各占一半。

    `latin-1` **不参与猜测**：它把任意字节都当合法字符、永不抛
    `UnicodeDecodeError`，放在轮询里会把一份 Big5/UTF-16 文件静默读成乱码 ——
    分析结果全错，界面上却看不出来。宁可明确报一句"认不出编码"。

    分隔符按后缀定：`.tsv` 用 Tab，其余用逗号（原来循环里不传 `sep`，
    tsv 会被整份读成一列，还不报错）。
    """
    sep = "\t" if path.suffix.lower() == ".tsv" else ","
    encodings = ["utf-8-sig", "gbk", "utf-8"]
    try:
        with path.open("rb") as f:
            head = f.read(2)
        if head in (b"\xff\xfe", b"\xfe\xff"):      # UTF-16 的 BOM
            encodings.insert(0, "utf-16")
    except OSError:
        pass

    last: Exception | None = None
    for enc in encodings:
        try:
            return pd.read_csv(path, sep=sep, encoding=enc)
        except UnicodeDecodeError as e:
            last = e
    raise ValueError(
        f"认不出这个文件的编码（试过 {'、'.join(encodings)}）。"
        f"用 Excel 另存为 UTF-8 或 GBK 再试：{path.name}"
    ) from last


@dataclass
class ToolContext:
    """一次运行内的共享状态。工具只能通过它访问文件和数据。"""

    sandbox: Sandbox
    artifacts_dir: Path
    run_id: str = ""
    # 这一段属于哪次对话。插件工具调过去时要带上它 —— 插件常拿会话 id 做
    # 压缩/缓存的键，传 run_id 或者一个固定值会让两段对话共用同一份状态。
    conv_id: str = ""
    task: str = ""
    data_store: dict[str, pd.DataFrame] = field(default_factory=dict)
    # 每个步骤产出了哪些文件（2026-10-31）。必须有这张表：模型很爱用**步骤 id**
    # 去引用前面画好的图（`render_report(charts=["s3"])`），而 charts 原本只认文件名，
    # 于是图被静默跳过、报告里没图。有了它，`s3` 也能解析到那一步产出的 svg。
    step_artifacts: dict[str, list[str]] = field(default_factory=dict)
    # 每个步骤的完整结果（ToolResult）。`write_file` 需要它：模型在规划时**还不知道**
    # 聚合出来是什么数，没法把正文写死；有了这张表就能说"用 s2 的结果生成正文"。
    step_results: dict[str, Any] = field(default_factory=dict)
    emit: Callable[[dict], None] = lambda ev: None
    confirm: Callable[[dict], bool] = lambda req: False
    # 模型主动问用户时的通道：request 里有 question/header/options，
    # choices 是 [{value,label}]；返回 optN / custom:... / deny。
    ask_choice: Callable[[dict, list[dict]], str] = lambda req, choices: "deny"

    # 联网开关：只有用户在同一次运行里点过"允许"，执行器才会把它置 True。
    # 工具自己会再查一次，避免绕开确认直接调用 —— 这是权限模型的最后一道门。
    network_allowed: bool = False
    # 子智能体入口（2026-10-31）：`spawn_task` 工具通过它把"一整件事"交出去，
    # 由执行器注入。工具层不该知道提示词怎么拼、模型怎么调 —— 那些属于 executor；
    # 这里只留一个 `(goal, hint) -> ToolResult` 的洞，测试时也能塞假实现。
    spawn: Any = None
    # 用户是否点了"停止"。长耗时的工具（比如要联网查几十次接口的路线规划）
    # 靠它把取消信号桥给自己 —— 否则停止只能等它自然跑完。
    cancelled: Callable[[], bool] = lambda: False
    # 本轮检索到的网页文字，供最后汇总答案时使用
    web_notes: list[str] = field(default_factory=list)
    # 搜索结果里的候选网址：首轮摘要不够时，自动打开原文补一次
    web_urls: list[str] = field(default_factory=list)
    # 配置（搜索后端需要读 provider / key），由执行器注入
    cfg: Any = None
    # 主模型句柄：少数需要“二次生成”的工具（如 PPT 详细化）用它再问一轮；
    # 普通工具不依赖它，测试/离线构造 ctx 时保持 None。
    llm: Any = None
    # 远程运行且没有写入租约时为 False：write_file 这类直接落盘工具必须拒绝。
    allow_write: bool = True
    # 这次运行是否来自远程会话：写工具调用前要动态查租约，不能只信布尔快照。
    remote: bool = False
    # 运行期进度护栏（2026-12-04）：同一 tool+args 反复调用 / 连续无新结果时拦截。
    # None = 不启用；老调用方与单元测试不受影响。
    progress: Any = None
    # 本轮运行里由 `output_path()` 新建的文件。步骤失败时据此清理半成品，
    # 不再依赖“扫描输出目录第一层文件”的旧办法（分类目录会有多层）。
    written: list[Path] = field(default_factory=list)

    def out_path(self, name: str) -> Path:
        """成品路径：把"文件名"落到写区（output/）里，返回绝对路径。

        为什么需要这个小方法：工具箱里生成的工具要写 xlsx 时得靠 openpyxl / pandas 自己的
        保存，它们内部用的是**自己模块里**的 open，绕不过我们给生成代码装的闸门 ——
        于是相对路径会落到进程工作目录（程序根目录），成品既不在 output 里、也不会被
        当成产物。给一条明确的"写区路径"API，比让模型去拼 sandbox 内部结构靠谱。
        """
        if not getattr(self, "allow_write", True):
            raise PermissionError(
                "远程写入租约已过期；请让电脑端重新开启 30 分钟临时写入后再试。")
        raw = str(name).strip() or "result.txt"
        # 统一走沙箱写路径，并按扩展名落到 output/docs/pptx、output/data/excel
        # 等分类目录；output2/ 仍写第二个写区。绝对路径保留原行为。
        try:
            return output_path(self, raw)
        except OutputNameError as e:
            raise ValueError(str(e)) from e

    def step_artifact(self, step_id: str) -> str | None:
        """上一步产出的第一个文件路径；没有就返回 None。

        文件类工具的参数（file/files/path/paths/images/pdfs）可以直接写 `s2`，
        由 `ToolRegistry.call()` 在执行前换成本路径 —— 规划时模型还不知道
        解包/转换会生成什么文件名，不应该让它在这一点上反复猜。
        """
        sid = str(step_id or "").strip()
        for prefix in ("step:", "file:"):
            if sid.startswith(prefix):
                sid = sid[len(prefix):].strip()
        if not sid:
            return None
        arts = [str(a) for a in (self.step_artifacts.get(sid) or []) if str(a).strip()]
        if arts:
            return arts[0]
        res = self.step_results.get(sid)
        if res is None:
            return None
        arts = [str(a) for a in (getattr(res, "artifacts", []) or []) if str(a).strip()]
        if arts:
            return arts[0]
        data = getattr(res, "data", None) or {}
        if isinstance(data, dict):
            output = data.get("output")
            if isinstance(output, dict):
                for key in ("path", "file"):
                    if output.get(key):
                        return str(output[key])
            for key in ("path", "file"):
                if isinstance(data.get(key), str) and data[key].strip():
                    return data[key]
        return None

    def load_frame(self, source: str) -> pd.DataFrame:
        """source 可以是上一步的 id（如 s1），也可以是 workspace 内的文件路径。"""
        src = (source or "").strip()
        if src.startswith("step:"):
            src = src[5:]
        if src.startswith("file:"):
            src = src[5:]
        if src in self.data_store:
            return self.data_store[src]

        path = self.sandbox.resolve(src, must_exist=True)
        try:
            size = path.stat().st_size
        except OSError as e:
            raise ValueError(f"读不到文件：{src}") from e
        if size > 256 * 1024 * 1024:
            raise ValueError(f"文件 {path.name} 有 {size / 1048576:.0f}MB，"
                             "超过 256MB 上限；先抽样或拆分再分析")
        suffix = path.suffix.lower()
        if suffix in (".csv", ".txt"):
            return read_csv_smart(path)
        if suffix == ".tsv":
            return pd.read_csv(path, sep="\t", encoding="utf-8-sig")
        if suffix in (".xlsx", ".xls"):
            return pd.read_excel(path)
        raise ValueError(f"不支持的数据格式：{suffix}（支持 csv/tsv/xlsx）")


@dataclass
class Tool:
    name: str
    description: str
    category: str  # read | compute | render | net
    args_model: type[BaseModel]
    fn: Callable[..., ToolResult]
    # 需要联网的工具：执行前必须先拿到用户的明确同意
    network: bool = False
    # 会**停下来等用户点确认**的工具（覆盖写文件、造工具落盘）。
    # 这类工具绝不能并行：`RunSession.confirm` 只有一个确认槽位（一个 Event +
    # 一个 pending），两个线程同时等确认会互相覆盖，后到的那个会拿到前一个的答复。
    # 2026-10-31 多智能体接入时发现，见 `pick_parallel_batch` 的排除规则。
    interactive: bool = False
    # 会往磁盘落文件的工具。远程运行没有写入租约时，`ToolRegistry.call`
    # 统一在这里拒绝，不依赖每个工具自己记得检查 `ctx.allow_write`。
    write: bool = False
    # 只能在电脑本机运行：远程会话即使有写入租约也不能触发（命令执行、
    # 启动本机程序、写 skills/ 等高风险能力）。
    local_only: bool = False


_FILE_REF_KEYS = {
    "file", "files", "path", "paths", "src",
    "image", "images", "pdf", "pdfs", "input", "samples", "target_samples",
    "left", "right", "convert",
}


def _resolve_file_refs(args: dict[str, Any], ctx: ToolContext,
                       tool_name: str = "") -> dict[str, Any]:
    """把文件类参数里"整值等于步骤 id"的写法换成本步产物路径。

    只碰文件名明显的键，不碰 `source`：数据工具的 source 本来就是步骤 id，
    换成路径会让 aggregate 读不到 DataFrame。模型写 `file:"s2"` 或
    `images:["s3","s4"]` 时，这里负责让工具拿到真实路径。

    `format_convert` 是例外：它的 `source` 明确表示源文件路径，允许写 s2。
    """
    out = dict(args)
    keys = set(_FILE_REF_KEYS)
    if tool_name == "format_convert":
        keys.add("source")
    for key, value in list(out.items()):
        if key not in keys:
            continue
        if isinstance(value, str):
            got = ctx.step_artifact(value)
            if got:
                out[key] = got
        elif isinstance(value, (list, tuple)):
            out[key] = [ctx.step_artifact(x) or x if isinstance(x, str) else x
                        for x in value]
    return out


# 模型常见的参数别名。只在“旧名不是该工具字段、新名是字段”时替换，
# 避免把 edit_pptx 的 output（真实字段）误当成 path。
_ARG_ALIASES = (
    # 先试 filename 是字段的情况（create_pptx / export_*），否则 file/path/output
    # 会被改成并不存在的 path，模型写的文件名被静默丢掉。
    ("file", "filename"),
    ("path", "filename"),
    ("output", "filename"),
    ("file", "path"),
    ("filename", "path"),
    ("output", "path"),
    ("from_step", "source"),
    ("source", "from_step"),
    ("sheet_name", "sheet"),
    ("sheet", "sheet_name"),
)

# 导出工具的“格式”不是一个叫 docx/xlsx 的字段，而是 `format: Literal[...]`。
# 模型常写成 {"word": true} / {"excel": true}；按字段名别名校准永远命中不了。
_VALUE_ALIASES = {
    "word": "docx", "docx": "docx",
    "excel": "xlsx", "xlsx": "xlsx",
    "ppt": "pptx", "pptx": "pptx",
    "pdf": "pdf", "csv": "csv",
}


def _apply_arg_aliases(tool: Any, args: dict[str, Any]) -> dict[str, Any]:
    fields = set(getattr(tool.args_model, "model_fields", {}) or {})
    out = dict(args or {})
    for old, new in _ARG_ALIASES:
        if old in out and old not in fields and new in fields and new not in out:
            out[new] = out.pop(old)
    # 值为 True 的 word/excel/ppt 之类的写法 → 填 format。
    if "format" in fields and not str(out.get("format") or "").strip():
        for key in list(out):
            if key in _VALUE_ALIASES and out.get(key):
                out["format"] = _VALUE_ALIASES[key]
                out.pop(key, None)
                break
    return out


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        # 已启用的技能（app.skills.Skill）。注册表顺手当"本轮能力清单"用：
        # 规划器靠它拼提示词，界面靠它显示有哪些技能、各自贡献了哪些工具。
        self.skills: list = []

    def skill_prompt_text(self, task: str = "", compact: bool = False) -> str:
        """技能规则提示词。

        `compact=False` 保留完整规则（兼容老调用/自测）；
        `compact=True` 只常驻一个很短的技能索引，再按任务加载 1~2 个技能的完整
        规则。这样普通数据任务不必为 kb/convert/teach 的几千字规则付 token。
        """
        visible = [s for s in self.skills
                   if not getattr(s, "hidden", False)]
        enabled = [s for s in visible
                   if getattr(s, "enabled", False)
                   and getattr(s, "available", False)]
        off: list[str] = []
        for s in visible:
            if s in enabled:
                continue
            why = "已停用" if not getattr(s, "enabled", False) \
                else f"不可用：{getattr(s, 'reason', '未知原因')}"
            off.append(f"- {s.name}（{getattr(s, 'id', '')}）：{why}")

        selected: list = []
        if compact and task:
            low = "".join(str(task).lower().split())
            scored: list[tuple[float, int, int, Any]] = []
            for order, s in enumerate(enabled):
                triggers = ["".join(str(x).lower().split())
                            for x in (getattr(s, "triggers", []) or [])
                            if str(x).strip()]
                hits = [x for x in triggers if x in low]
                # 用户自己造的技能可能没写 triggers：退回 name/hint/examples 的短句。
                if not triggers:
                    raw = " ".join([s.name, s.hint, s.route_hint] + list(s.examples or []))
                    for x in raw.replace("，", " ").replace("、", " ").replace("。", " ").split():
                        x = "".join(x.lower().split())
                        if len(x) >= 2 and x in low:
                            hits.append(x)
                for tool in (s.tools or []):
                    if tool.lower() in low:
                        hits.append(tool.lower())
                if hits:
                    score = sum(min(len(x), 6) for x in dict.fromkeys(hits))
                    scored.append((score, -order, len(s.prompt or ""), s))
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            selected = [x[3] for x in scored[:2] if x[0] > 0]

        index: list[str] = []
        for s in sorted(enabled, key=lambda x: (x.order, x.id)):
            hint = s.route_hint or s.hint or s.summary or ""
            hint = " ".join(hint.split())
            if len(hint) > 90:
                hint = hint[:88] + "…"
            tools = "、".join(f"`{n}`" for n in (s.tools or [])[:8])
            index.append(f"- `{s.id}`｜{s.name}：{hint}" + (f"｜工具：{tools}" if tools else ""))

        blocks: list[str] = []
        for s in selected:
            if not s.prompt:
                continue
            tools = "、".join(f"`{n}`" for n in (s.tools or []))
            head = f"### 技能：{s.name}" + (f"（工具：{tools}）" if tools else "")
            blocks.append(f"{head}\n\n{s.prompt}".strip())

        text = "\n\n【技能索引】任务匹配某个技能时，优先用它提供的工具；工具参数看【工具清单】。"
        text += "\n" + ("\n".join(index) if index else "（当前没有启用任何技能。）")
        if not compact:
            # 兼容老行为：需要完整规则时仍可一次拿到全部。
            blocks = []
            for s in enabled:
                if not s.prompt:
                    continue
                tools = "、".join(f"`{n}`" for n in (s.tools or []))
                head = f"### 技能：{s.name}" + (f"（工具：{tools}）" if tools else "")
                blocks.append(f"{head}\n\n{s.prompt}".strip())
        if blocks:
            text += "\n\n【本次任务加载的技能规则】\n\n" + "\n\n---\n\n".join(blocks)
        if off:
            text += (
                "\n\n【用不了的技能】下面这些能力现在调不到。用户的需求落在这里时，"
                "**先一句话说明「这个能力没启用，可以在设置 → 技能里打开」**，"
                "再用你手上的工具给力所能及的替代（比如联网查公开信息）。"
                "不要假装自己能查；也不要编造车次、票价、班次这类只有对应工具才能给出的数据。\n"
                + "\n".join(off)
            )
        return text

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def is_network(self, name: str) -> bool:
        tool = self._tools.get(name)
        return bool(tool and tool.network)

    def is_local_only(self, name: str) -> bool:
        """远程会话是否不能用（命令执行/本机程序/插件代理等）。"""
        tool = self._tools.get(name)
        return bool(tool and tool.local_only)

    def is_interactive(self, name: str) -> bool:
        """这一步会不会停下来等用户点确认（并行调度器据此把它排除）。"""
        tool = self._tools.get(name)
        return bool(tool and tool.interactive)

    def is_write(self, name: str) -> bool:
        """这一步会不会落盘/改文件；并行排程与计划校验共用这一份元数据。"""
        tool = self._tools.get(name)
        return bool(tool and tool.write)

    def categories(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for t in self._tools.values():
            out.setdefault(t.category, []).append(t.name)
        return out

    def spec_text(self, only: set[str] | None = None, style: str = "compact") -> str:
        """交给模型的工具清单。

        `style="compact"`（默认）用**函数签名**风格，一工具一行：
            read_table(path:string, nrows:int?, sheet:string?) — 读取表格文件…
        以前是 `json.dumps(indent=1)`，19 个工具占 6367 字符（212 行）、system prompt 的 75%，
        而每次规划都要重发一遍。压成签名后 2000 字符出头，**省 68%**（2026-10-31 实测）。
        参数描述一律不进清单 —— 目录约定、`source` 语义这些在提示词的通用规则里已经讲过一遍，
        每个工具再抄一次纯属重复。

        `style="json"` 保留完整 schema，排查"模型选错工具 / 参数填错"时用。

        `only` 给了就只描述那几个工具：子智能体不该看到 `spawn_task`（会递归派活）、
        也不该看到联网/要确认的工具（会卡在主流程的确认槽位上）。
        """
        if style == "json":
            return self._spec_json(only)
        lines: list[str] = []
        for name, t in self._tools.items():
            if only is not None and name not in only:
                continue
            schema = t.args_model.model_json_schema()
            props = schema.get("properties", {})
            required = set(schema.get("required", []))
            sig: list[str] = []
            for k, v in props.items():
                typ = v.get("type") or ("enum" if "enum" in v else "any")
                if "enum" in v:
                    typ = "|".join(map(str, list(v["enum"])[:4]))
                elif typ == "array":
                    item = (v.get("items") or {}).get("type", "any")
                    typ = f"array<{item}>"
                sig.append(f"{k}:{typ}" + ("" if k in required else "?"))
            desc = " ".join((t.description or "").split())
            if len(desc) > 70:
                # 只留第一句：模型选工具靠的是"这是干什么的"，后面那些补充说明是给人看的
                cut = max(desc.find("，"), desc.find("。"), desc.find("；"))
                desc = desc[:cut] if 20 < cut <= 70 else desc[:70]
            lines.append(f"{t.name}({', '.join(sig)}) — {desc}")
        return "\n".join(lines)

    def _spec_json(self, only: set[str] | None = None) -> str:
        """完整 schema（缩进 JSON）。只在排查问题时用，别放进常规提示词。"""
        docs = []
        for name, t in self._tools.items():
            if only is not None and name not in only:
                continue
            schema = t.args_model.model_json_schema()
            props = schema.get("properties", {})
            required = set(schema.get("required", []))
            params = {}
            for k, v in props.items():
                desc = v.get("description", "")
                typ = v.get("type") or ("enum" if "enum" in v else "any")
                if "enum" in v:
                    typ = "enum(" + "|".join(map(str, v["enum"])) + ")"
                params[k] = f"{typ}{'' if k in required else '?'} {desc}".strip()
            docs.append({"name": t.name, "category": t.category,
                         "desc": t.description, "params": params})
        return json.dumps(docs, ensure_ascii=False, indent=1)

    def openai_tools(self, only: set[str] | None = None) -> list[dict]:
        """导出成 OpenAI `tools=[...]` 的格式（function calling）。

        为什么要有这条路：让模型"手写一段 JSON 计划"要它先想清楚结构和内容，
        推理模型会因此长推理、延迟从 8 秒飙到 60 秒还会被截断；
        而 function calling 只需"选函数 + 填参数"，实测 **7.6~8.7 秒且几乎不抖**
        （2026-10-31 实测对比）。
        """
        docs: list[dict] = []
        for name, t in self._tools.items():
            if only is not None and name not in only:
                continue
            schema = t.args_model.model_json_schema()
            # pydantic 会在顶层塞 title / $defs，有些网关对多余字段挑剔，这里清干净
            params = {
                "type": "object",
                "properties": schema.get("properties", {}),
                "required": schema.get("required", []),
            }
            for prop in params["properties"].values():
                prop.pop("title", None)
            docs.append({
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": params,
                },
            })
        return docs

    def call(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """统一入口：先过进度护栏，再走原来的参数校验/执行。"""
        ledger = getattr(ctx, "progress", None)
        if ledger is not None:
            blocked = ledger.before(name, args)
            if blocked:
                return ToolResult(
                    ok=False, error_code="REPEATED_CALL", error=blocked,
                    notes=["这是运行期护栏，不是工具参数错误；请换做法或重规划。"],
                )
        result = self._call_impl(name, args, ctx)
        if ledger is not None:
            ledger.after(name, args, result)
        # 未识别参数不阻断执行，但必须在结果里说明，避免“写了一个字段却没生效”。
        tool = self._tools.get(name)
        if tool is not None and result.ok:
            applied = _apply_arg_aliases(tool, args)
            unknown = [k for k in applied
                       if k not in getattr(tool.args_model, "model_fields", {})]
            if unknown:
                note = "已忽略未识别参数：" + "、".join(sorted(unknown))
                try:
                    result.notes = [*list(result.notes or []), note]
                except Exception:  # noqa: BLE001
                    pass
        return result
    def _call_impl(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                ok=False,
                error_code="UNKNOWN_TOOL",
                error=f"没有名为 {name} 的工具。可用工具：{', '.join(self.names())}",
            )
        args = _apply_arg_aliases(tool, args)
        if tool.local_only and bool(getattr(ctx, "remote", False)):
            return ToolResult(
                ok=False, error_code="LOCAL_ONLY",
                error=f"{name} 只能在电脑本机运行，远程会话不能触发。",
            )
        # 写权限的最后一道门：不管工具自己有没有检查，远程无租约时统一拒绝。
        if tool.write:
            allowed = bool(getattr(ctx, "allow_write", True))
            if getattr(ctx, "remote", False):
                try:
                    from .remote_policy import LEASE
                    allowed = LEASE.active()
                    ctx.allow_write = allowed
                except Exception:  # noqa: BLE001
                    allowed = False
            if not allowed:
                return ToolResult(
                    ok=False, error_code="REMOTE_WRITE_DENIED",
                    error=("远程任务没有写入租约，不能生成文件。"
                           "请到电脑「设置 → 远程」开启 30 分钟临时写入后再试。"),
                )
        args = _resolve_file_refs(args, ctx, tool.name)
        try:
            parsed = tool.args_model(**args)
        except ValidationError as e:
            detail = "; ".join(
                f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()
            )
            # 「该填的没填」和「填了但不对」要分开：
            # 前者可能是**用户没说过**（该追问），后者一定是**模型自己写错**（该重规划）。
            # 现在两者都报 BAD_ARGS，执行器只能一律重规划 —— 用户没说的事，
            # 重规划一遍也只能编一个值出来。
            missing = [str(err["loc"][0]) for err in e.errors()
                       if err.get("type") == "missing" and err.get("loc")]
            return ToolResult(
                ok=False,
                error_code="MISSING_ARGS" if missing else "BAD_ARGS",
                error=(f"工具 {name} 缺少必填参数：{'、'.join(missing)}" if missing
                       else f"工具 {name} 参数不合法 -> {detail}"),
                notes=missing,
            )
        except TypeError as e:
            return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))

        try:
            return tool.fn(ctx, **parsed.model_dump())
        except SandboxError as e:
            return ToolResult(ok=False, error_code=e.code, error=str(e))
        except FileNotFoundError as e:
            return ToolResult(ok=False, error_code="NOT_FOUND", error=str(e))
        except Exception as e:  # 工具内部任何异常都不能把主循环带崩
            return ToolResult(
                ok=False, error_code="TOOL_ERROR", error=internal_error_text(e)
            )
