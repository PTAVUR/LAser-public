"""教学生成器：把「我想学 X」落成一个标准子技能目录。

这个工具是教学技能的**自举口**。它写出来的东西就是和手写的 cpp / python 完全一样的
子技能（`skills/teach/<id>/skill.json` + `prompt.md`），下次在输入栏的 ＋ 里勾上就能用，
加载路径、提示词拼接、界面勾选全都走现成那套，不需要任何特殊处理。

它只做两件模型做不了的事：

1. **写进 `skills/`**：模型的文件权限只在写区（workspace），碰不到技能目录；
2. **保证骨架合规**：字段齐全、按「计划式 / 交互式」补上必备条款（学习计划的验收标准、
   正确性纪律、改计划与自测的处理方式）—— 这些条款漏一条，生成出来的课就会跑偏。

教案内容本身由模型给（`prompt_md`），工具不替它写内容 —— **内容好坏是模型的事，
格式与纪律是工具的事**。
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from pydantic import BaseModel, Field

from app.registry import Tool, ToolContext
from app.schemas import ToolResult

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")

MODE_LABEL = {"plan": "计划式", "interactive": "交互式", "both": "计划 + 互动"}

# ── 两套必备条款 ────────────────────────────────────────────────
# 为什么写死在工具里而不是让模型每次现编：这些是"踩过的坑"——计划排得做不完、
# 资源写一堆编出来的链接、示例跑不通还硬讲。让模型自己记得写，十次里总有两三次漏。
PLAN_RULES = """## 计划式：排一份真能执行的学习计划

**开始前先确认三件事**（只问缺的，一轮问完，别做问卷）：
1. 现在的基础：完全没接触 / 学过别的类似的东西 / 有一定经验
2. 每天能投入多久（分钟）、每周几天
3. 目标与期限：想做出来什么东西、有没有 deadline

**计划里每一条都要能落地**：
- 分阶段（每阶段 1~2 周），每阶段写清「学什么 → 练什么 → 怎么算过关」
- 每日任务给**具体动作与时长**，不要写"学习第 3 章"这种没有验收标准的条目
- 资源写具体的名目：书名 + 章节、官方文档的页面标题、课程名；
  要引 B 站就说「B 站搜索：关键词」（**不确定的链接不要编 URL**，编出来的链接点开是 404）
- 总时长要和"每天多少分钟 × 多少天"对得上，别排一份根本做不完的表

**输出成文件**（用户要能存下来、随时改）：
- 默认 `render_report` 出一份 HTML：阶段表 + 每日任务 + 资源清单 + 进度列
- 要 Excel 用 `export_table`（日历式：日期 / 任务 / 时长 / 状态）
- 要 Word 用 `export_document`
- 文件落在写区，回复里给出文件名（不要只说"已生成"）

**改计划**：用户说"每天只有半小时了""下周要考试"时，按新约束重排**剩下的部分**，
已经完成的不要重排、也不要清掉进度；回复里说明这次改了什么。

**测一测**：用户说"考考我"时，出 3~5 道题（覆盖已学内容，由易到难）；
他答完再批改：错在哪、对应哪个知识点、要不要回去补哪一段。"""

INTERACTIVE_RULES = """## 交互式：现场写教案，边讲边练

**正确性优先**——这门课唯一不能妥协的地方：
- API、语法、命令按**当前稳定版本**讲；拿不准就直说"我记不准，以文档为准"，必要时联网核实
- 示例必须能跑：给完整代码，标出运行环境与版本。跑不通的示例比没有示例更糟
- **不确定的就不要编**。可以查、可以让用户贴报错、可以说不知道 —— 但不能给一个"看起来对"的答案

**一次只讲一个点**：
1. 用两三句说清"这是什么、解决什么问题"
2. 给一个最小可运行示例，逐行讲关键处
3. 给 1~2 道小题（或让他改一处代码），等他做完再往下
4. 他说"懂了"就进下一个点；说"没懂"就换个角度重讲，别把同一段话再说一遍

**跟着反馈走**：卡住就拆更细，太简单就跳；随时可以问"我学到哪了"，
用一两句总结已经覆盖的点。"""


class CreateLessonArgs(BaseModel):
    topic: str = Field(min_length=1, max_length=60,
                       description="要学的主题，照用户原话写，如「Rust」「高中数学·导数」「Blender 建模」")
    lesson_id: str = Field(default="",
                           description="子技能目录名：小写英文开头，可含数字与连字符，如 rust、math-derivative。"
                                       "主题是中文时必须给一个英文短名")
    name: str = Field(default="", description="界面上显示的名字，默认「<主题> 教学」")
    mode: str = Field(default="both", description="plan（计划式）/ interactive（交互式）/ both")
    level: str = Field(default="", description="学习者当前基础，用一两句话概括（用户怎么说就怎么记）")
    daily_minutes: int = Field(default=0, ge=0, le=600, description="每天可投入分钟数，0 表示没说")
    summary: str = Field(default="", description="一句话说明这门课教什么（显示在勾选列表里）")
    examples: list[str] = Field(default_factory=list,
                                description="2~4 条用户真会说的话，作输入框示例（带上主题关键词）")
    prompt_md: str = Field(min_length=1,
                           description="这门课的正文，**1200~2500 字**，五段："
                                       "「## 范围」从哪讲到哪、不包含什么；"
                                       "「## 顺序」按依赖排的单元清单（学什么 → 为什么在这 → 时长）；"
                                       "「## 坑」这门课特有的易错点；"
                                       "「## 验收」每阶段怎么算过关；"
                                       "「## 资源」具体书名+章节 / 课程名。"
                                       "每句都要是这门课专属的，不要「要多动手」这类放哪都对的话；"
                                       "通用教学规矩不用写（工具会自动补）")
    references: list[str] = Field(
        default_factory=list,
        description="检索到的关键来源：书名+章节、官方文档页标题、课程名（**不要编 URL**）。"
                    "用户在学的时候可以对照；没有可靠来源就留空，不要凑")
    estimated_hours: int = Field(
        default=0, ge=0, le=2000,
        description="这门课大致需要的总学时（小时），来自检索到的普遍估计。"
                    "**不要按用户每天学多久去缩水** —— 排期由工具用它与每日时间换算。0 表示没估")
    overwrite: bool = Field(default=False, description="同名课程已存在时是否覆盖")


def _quality_notes(prompt_md: str) -> list[str]:
    """给教案做一次粗检，只提醒、不拦截。

    为什么不在工具里拒绝过短的教案：模型这一次可能确实查不到资料，
    硬拦会让用户什么都拿不到。但"写了多少、缺了哪节"要摆到明面上 ——
    用户看到「教案 620 字」，就知道该让它补，而不是以为生成完了。
    """
    body = (prompt_md or "").strip()
    notes: list[str] = []
    if len(body) < 900:
        notes.append(f"教案偏短（{len(body)} 字，标准是 1200~2500 字）")
    missing = [name for name in ("范围", "顺序", "坑", "验收") if f"## {name}" not in body]
    if missing:
        notes.append("缺小节：" + "、".join(f"## {m}" for m in missing))
    # 放哪门课都对的话：出现越多，说明这段是"写满"而不是"写实"
    filler = sum(body.count(w) for w in ("循序渐进", "打好基础", "多做练习", "注意理解",
                                         "多加练习", "贵在坚持", "理论联系实际"))
    if filler >= 3:
        notes.append(f"含 {filler} 处通用套话")
    return notes


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:30]


def _create_lesson(ctx: ToolContext, topic: str, lesson_id: str = "", name: str = "",
                   mode: str = "both", level: str = "", daily_minutes: int = 0,
                   summary: str = "", examples: list[str] | None = None,
                   prompt_md: str = "", references: list[str] | None = None,
                   estimated_hours: int = 0, overwrite: bool = False) -> ToolResult:
    cfg = getattr(ctx, "cfg", None)
    if cfg is None:
        return ToolResult(ok=False, error_code="NO_CONFIG", error="拿不到配置，无法定位技能目录")

    topic = (topic or "").strip()
    mode = (mode or "both").strip().lower()
    if mode not in MODE_LABEL:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="mode 只能是 plan / interactive / both")
    if not (prompt_md or "").strip():
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="prompt_md 不能为空：这门课讲什么、按什么顺序讲，必须由你写出来")

    lid = (lesson_id or "").strip().lower() or _slug(topic)
    if not lid or not _ID_RE.match(lid):
        return ToolResult(
            ok=False, error_code="BAD_ID",
            error="需要一个英文短名当目录名（小写字母开头，可含数字和连字符，如 rust、math-derivative）。"
                  "中文主题请另外给 lesson_id，比如「高中数学」→ math",
        )

    label = (name or "").strip() or f"{topic} 教学"
    one_line = (summary or "").strip() or f"{topic}：按你的基础和每天的时间安排，边学边练。"

    # 骨架：主题信息 → 模式条款 → 模型写的具体内容
    blocks = [f"# {label}", f"> 由教学技能生成，主题「{topic}」。"]
    if level.strip():
        blocks.append(f"**学习者基础**：{level.strip()}")
    if daily_minutes:
        blocks.append(f"**每天可投入**：约 {daily_minutes} 分钟")
    if mode in ("plan", "both"):
        blocks.append(PLAN_RULES)
    if mode in ("interactive", "both"):
        blocks.append(INTERACTIVE_RULES)

    # 学时与来源：这两样是"教案不像拍脑袋"的证据。
    # 学时是"掌握这门课大致要投入多少小时"（来自检索，与用户每天学多久无关）；
    # 排期才是拿它和用户的每日时间换算 —— 别把两者搞混，否则会出现
    # "40 小时 / 每天 45 分钟 = 54 周"这种把天当周的离谱结果。
    refs = [str(r).strip() for r in (references or []) if str(r).strip()][:8]
    seg: list[str] = []
    if estimated_hours:
        weeks = ""
        if daily_minutes:
            days = math.ceil(estimated_hours * 60 / daily_minutes)
            weeks = (f"（按每天 {daily_minutes} 分钟、每周 5 天算，"
                     f"约 {days} 个学习日 / {math.ceil(days / 5)} 周）")
        seg.append(f"**预估总学时**：约 **{estimated_hours} 小时**{weeks}")
    if refs:
        seg.append("**参考来源**（排内容与时长时的依据，不是背书单）：\n"
                   + "\n".join(f"- {r}" for r in refs))
    if seg:
        blocks.append("## 参考资料与学时估计\n\n" + "\n\n".join(seg))

    blocks.append("## 这门课的具体内容\n\n" + prompt_md.strip())
    text = "\n\n".join(blocks) + "\n"

    manifest = {
        "id": lid,
        "name": label,
        "hint": one_line,
        "summary": one_line,
        "order": 200,
        "default": False,          # 新生成的课默认不勾，避免悄悄改掉用户的现状
        "need": "",
        "requires": [],
        "mode": mode,              # 自定义字段，加载器会忽略，留着方便人和模型识别
        "topic": topic,
        "level": level.strip(),
        "daily_minutes": daily_minutes,
        "estimated_hours": int(estimated_hours or 0),
        "references": refs,
        "examples": [str(x).strip() for x in (examples or []) if str(x).strip()][:4],
    }

    if getattr(ctx, "remote", False):
        return ToolResult(
            ok=False, error_code="REMOTE_WRITE_DENIED",
            error="新建课程会写程序目录 skills/teach，只能在电脑本机操作。",
        )
    root = Path(getattr(cfg, "skills_root", Path("skills"))) / "teach"
    target = root / lid
    if target.exists() and not overwrite:
        return ToolResult(
            ok=False, error_code="EXISTS",
            error=f"「{label}」已经存在（skills/teach/{lid}）。要重写就带 overwrite=true，"
                  f"或者换个主题名 —— 直接覆盖会把用户在这门课上的既有约定冲掉",
        )

    try:
        target.mkdir(parents=True, exist_ok=True)
        (target / "skill.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (target / "prompt.md").write_text(text, encoding="utf-8")
    except OSError as e:
        return ToolResult(ok=False, error_code="WRITE_FAILED",
                          error=f"写不进技能目录（{target}）：{e}")

    notes = _quality_notes(prompt_md)
    extra = ("。" + "；".join(notes)) if notes else ""
    return ToolResult(
        ok=True,
        data={"id": lid, "name": label, "path": str(target), "mode": mode,
              "spec": f"teach:{lid}", "prompt_chars": len(text),
              "quality_notes": notes},
        summary=(f"已生成子技能「{label}」（{lid} · {MODE_LABEL[mode]}，教案 {len(text)} 字）{extra}。"
                 f"到输入栏左下角 ＋ 展开「教学」，勾上这一门就生效 —— **本轮不受影响**，"
                 f"所以这一轮不要接着讲课，先告诉用户去勾选"),
        notes=notes,
    )


TOOLS = [
    Tool(
        name="create_lesson",
        description=(
            "为教学技能新增一门课：把学习主题写成新的子技能（skills/teach/<id>/），"
            "用户勾选后即可用它学习。**调用前必须先做两件事**："
            "① 问清「计划式 / 交互式 / 都要」、学习者基础、每天时间；"
            "② 用 web_search 查清这门课该学什么、普遍要学多久、新手常踩哪些坑 —— "
            "学时和内容顺序都要有检索依据，不要凭感觉估。"
            "教案内容由你用 prompt_md 写出来，来源填进 references"
        ),
        category="render",
        args_model=CreateLessonArgs,
        fn=_create_lesson,
        write=True,
        local_only=True,
    ),
]
