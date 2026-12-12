"""规划器：环境探测 → 生成 Plan → 失败时重规划。

关键工程决策：**规划前先探测数据**（读列名/类型/取值数），再把结果写进提示词。
否则模型只能瞎猜列名，第一步 aggregate 就会因为字段不存在而失败 —— 这是很多
同类作业现场翻车的真实原因。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd

from .config import Config
from .llm import TIMEOUT, LLM, LLMAbort, LLMError, _collapse_repeats, call_with_timeout
from .registry import ToolContext, ToolRegistry, read_csv_smart
from .schemas import Plan, Step, ToolResult


class RunCancelled(LLMAbort):
    """用户在规划/重规划途中点了"停止"。

    单独立一个类型、不复用 PlanFailed：这两件事对用户的意思完全不同 ——
    前者是"没做成"（写 error、记一条失败节点），后者是"你让我停的"，
    应该是 cancelled，绝不能显示成红色错误（那会让用户以为程序坏了）。
    """


class PlanFailed(RuntimeError):
    """规划没成功。**故意不降级**：不给预置方案、不产出任何结果。

    早先这里会退到内置规则规划器，界面照样跑出一份报表，只在中间飘一条红条。
    问题是那份报表是"凑"出来的 —— 用它冒充模型的工作，比直接失败更糟：
    用户会拿它当结论，事后又查不出"这到底是谁做的"。
    """

    def __init__(self, detail: str):
        self.detail = (detail or "").strip()
        super().__init__(self._human())

    def _human(self) -> str:
        # 压成一行再看：底层错误本身可能已经带了"…｜原始错误：…"的嵌套说明，
        # 原样贴出来读着绕。这里只留"该做什么" + 一行详情。
        d = " ".join((self.detail or "").split())[:240]
        low = d.lower()
        if any(k in low for k in ("401", "unauthorized", "invalid api key", "令牌", "auth")):
            tail = "Key 没通过校验。到「设置 → 通用」检查 API Key（注意别把别家的 Key 填进来）。"
        elif any(k in low for k in ("429", "rate limit", "quota", "额度", "insufficient")):
            tail = "模型服务限流或额度用完了。等一会儿再试，或换一个模型/Key。"
        elif any(k in low for k in ("timeout", "timed out", "超时")):
            tail = "模型迟迟没返回。稍等重试一次；反复超时就换响应更快的模型。"
        elif any(k in low for k in ("connection", "connect", "proxy", "ssl", "handshake",
                                    "getaddrinfo", "name or service")):
            tail = ("连不上模型服务。检查「设置」里的接口地址、本机代理与网络；"
                    "校内/公司内网关通常要走直连。")
        else:
            tail = "这次没有产出任何结果。可以重试一次；反复失败请把下面的原始信息发出来。"
        return f"{tail}\n详情：{d}"


class PlanRedirected(LLMAbort):
    """规划途中用户改了主意（「先给个粗计划」或自己写了一段说明）。

    和 RunCancelled 分开：那个是"别做了"，这个是"换个走法，重来一次"。
    执行器收到它之后会带着 `guide` 重新规划，**不**算失败、也不算取消。
    """

    def __init__(self, guide: str = ""):
        self.guide = (guide or "").strip()
        super().__init__(self.guide or "按用户的新要求重新规划")


class PlanAbort:
    """一次规划调用的"中途改道"开关。

    为什么不是直接在 planner 里问用户：规划是**一整段同步调用**，能插针的地方
    只有流式回调（`_guard_cancel` 已经在那儿了）。执行器在另一个线程里判断
    "该不该问"，把结论写进这里；下一次收到 token 时抛 `PlanRedirected`，
    这次调用才算真的停下来 —— 不用等模型自己写完。
    """

    def __init__(self) -> None:
        self.event = threading.Event()
        self.guide = ""

    def set(self, guide: str = "") -> None:
        self.guide = (guide or "").strip()
        self.event.set()

    def is_set(self) -> bool:
        return self.event.is_set()


class PlanProgress:
    """规划途中"模型有没有方向"的判断依据：把流式增量攒起来，供看门狗随时查。

    只记两类文本：正文（content，真正的 JSON 在这）和思考（reason，推理模型才有）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._content: list[str] = []
        self._reason: list[str] = []

    def feed(self, kind: str, text: str) -> None:
        with self._lock:
            (self._reason if kind == "reason" else self._content).append(text)

    def content_len(self) -> int:
        with self._lock:
            return sum(len(x) for x in self._content)

    def direction(self) -> str:
        """当前能不能看出"它已经定了方向"。'' 表示还看不出来。"""
        with self._lock:
            content = "".join(self._content)
            reason = "".join(self._reason)
        return plan_direction(content, reason)

    def snippet(self, limit: int = 160) -> str:
        """取最后一小段已生成的内容：给用户看"它到底写到哪儿了"。"""
        with self._lock:
            content = "".join(self._content)
            reason = "".join(self._reason)
        text = content.strip() or reason.strip()
        text = " ".join(text.split())
        return text[-limit:] if len(text) > limit else text


# 计划 JSON 里那几个"结构已经开始出现"的键。按顺序看，先出现的更可信：
# steps = 已经在拆步骤（方向最明确）；goal/kind = 至少定了要干什么、是聊天还是干活。
_PLAN_KEYS = ('"steps"', '"goal"', '"kind"')


def plan_direction(content: str, reason: str = "") -> str:
    """判断模型是不是**已经定了方向**；返回 '' = 还看不出来。

    只看硬证据，不数它想了多久：
    1. 正文里已经出现 `"steps"` / `"goal"` / `"kind"` —— 结构化输出在成型了；
    2. 只有思考文本的推理模型（DeepSeek 系）正文要等思考结束才开始写，此时看它
       是不是已经在排具体动作（出现"第几步"或工具名）—— 有就说明方向有了。

    判错的代价不对称：**误判成"有方向"只是多等一轮**（下一个检查点还会问），
    误判成"没方向"却会打断一段本来正常的推理。所以宁可放宽。
    """
    text = re.sub(r"\s+", "", content or "")
    if text:
        for key in _PLAN_KEYS:
            if key in text:
                return key.strip('"')
    low = reason or ""
    if len(low) >= 600:
        if low.count("步骤") >= 2 or re.search(r"(第[一二三四五六七八1-8]步|firststep|step\s*[1-3])",
                                               low, re.I):
            return "reason"
        # 已经在点名具体工具：说明它不是在空转，是在排动作
        if len(re.findall(r"\b(web_search|fetch_url|read_table|aggregate|write_file|"
                          r"render_report|export_document|export_table|make_chart|"
                          r"create_lesson|spawn_task)\b", low)) >= 2:
            return "tools"
    return ""


PLAN_SYSTEM = """你是 LAser 的规划器。你把用户的一句话任务拆成可执行的步骤，交给执行器逐步调用工具。

**不要复读**：如果发现自己在重复同一句话或同一段，立刻停止重复，继续下一步或直接输出结果；不要用重复内容凑长度。

**第一步永远是判断这句话要不要"干活"。**
- 打招呼、闲聊、问你是谁 / 能做什么、说谢谢、随口吐槽 —— 这些都不需要动工具。
  直接返回：{"kind":"chat","reply":"用中文自然回答，1-3 句，可以顺带说明你能拿现有数据做什么"}
  这种时候 **steps 必须是空数组**，不要为了凑步骤去分析数据。
- 【数据环境】为空**不是**拒绝工作的理由。按请求类型分流，别一律回"我只能分析本地数据"：
  · 要查外部信息（新闻、政策、行情、价格、参数、别家资料、陌生产品、最新动态）
    → kind=task，用 web_search（必要时 fetch_url 打开原文核对）。这类任务**不需要** render_report，
    检索完程序会自己整理出回答。
    例外：**车次、航班时刻、票价、余票**这类数据不在"外部信息"之列 —— 搜索结果里的
    时刻表大多过期，只有专门的工具能给准。这种需求落到【用不了的技能】里时，直说
    "这个能力没启用，可以去设置里打开"，不要拿 web_search 硬凑一份时刻表。
  · 任务落在某个**已启用技能**的范围内 → 按该技能的规则处理（见末尾【技能索引】）。
    技能里写清了什么时候触发、用哪个工具、参数怎么填；这里是通用规则，不重复。
    没有对应技能时不要硬凑：比如用户要查路线但"路线规划"技能没开，
    就直说这个能力没启用，别自己编车次。
  · 纯知识问答（"什么是复购率""pandas 怎么做透视表"）→ kind=chat，直接用你自己的知识回答，
    不要提"没有数据"这种话。
  · 明确要分析"我的 / 这份 / 这批"数据，而 data 目录里确实没有文件 → kind=chat：
    说明没找到数据文件，告诉他可以放进来，或者让我联网找公开数据。
- 本地有数据也不代表必须只用本地数据：用户问的是外部事实时，该联网就联网。
- 凡是"要用工具才能完成的事"（分析数据、做计算、查资料、整理信息、生成文件……）
  都走下面的拆解规则 —— 你是一个做事的 agent，不是只会出报表的工具。

硬性规则（仅当 kind=task 时适用）：
1. 只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。
2. **步骤按任务需要来定，1-8 步，不要凑数**。交付物按用户点名选：
   - 网页报告 → `render_report`；结论引用上游步骤 id 用 `conclusion_from`，不要写死数字。
   - Word/docx/PDF → `export_document`；正文要引用真实结果时只给 `from_step`，
     **content 可以留空**；不要在 content/from_step 之间反复比较。
   - Excel/表格文件 → `export_table`，source 指向上游步骤。
   - md/txt/说明 → `write_file` + `from_step`，不要自己写数字。
   - 只是算数/查资料/比对 → 直接完成，不必导出；没文件不算失败。
   - 任何参数都不要写死尚未算出的数字：用 `source` / `from_step` / `conclusion_from`。
   - `aggregate.top` 默认只取 10 组；按日期画趋势或分组多时设 30~50。
   - 数据质量/重复检查用 `profile_data`，不要用 aggregate 把全部列当 group_by。
3. tool 必须严格取自工具清单里的 name，不能自创工具。
   做 PPT 用 create_pptx。数据类先 aggregate/profile_data，再 create_pptx(tables=[聚合步骤])；
   不要把 read_table/read_text/搜索词条当 from_step 正文。介绍/景点/机构/历史类先 web_search
    获取具体事实与来源，再 fetch_url 1 个官网/权威页面，然后写每页判断句标题+3-5 条事实/数据（正文至少 6 页）；正式 deck 用
   spec(scenario/design_system+slides)，版式 cover/agenda/section/kpi/chart/comparison/
   timeline/matrix/process/cards/conclusion/table；8 页以上加 2 个 section，数字用
   kpi/chart，明细放 table。design_system 不确定就留空，程序会按主题自动选。改旧 PPT：
   read_text 看内容后用 edit_pptx 按 page 改 title/bullets/notes；不要
   create_pptx(from_step=旧PPT文本)。参考稿/OpenDesign 给 reference_deck/opendesign_uri。
4. args 必须严格匹配该工具的参数名。列名必须来自【数据环境】里给出的真实列名，严禁编造。
5. 步骤 id 用 s1、s2、s3……。需要使用上游结果时，把 source 写成上游步骤 id（如 "source":"s2"）。
6. source 可指 read_table / profile_data / aggregate / make_chart / 媒体步骤的 id；
   文件类参数（file/files/path/paths/images/pdfs/samples/target_samples）也可写 "s2"，
   执行器会换成上一步产物路径；不要猜解包/转换后的文件名。
7. title 用中文写一句人话，让用户看得懂这一步在干什么。
8. 【日期】要传日期时用 `YYYY-MM-DD`，并按【当前时间】换算「今天 / 明天 / 下周三」这类说法；
   算不准就**留空**（留空=今天），不要凭感觉编一个日子 —— 编错的日期会让整条计划对不上。
9. 【目录】data/ 只读，output/ 可写；program*/ 是程序自己的只读目录
   （源码 / 技能 / 文档 / workspace），也可以读；多读区/写区依次是 data2/、output2/。
   产物按类型落在 output/ 下：output/docs/word、output/docs/pptx、output/docs/pdf、
   output/docs/html、output/docs/text、output/data/excel、output/data/csv、
   output/code、output/images、output/media/audio、output/media/video、output/other。
   写 filename 时给裸文件名即可自动分类，也可以写 `docs/pptx/季度汇报/主稿.pptx`
   这种 output 下的相对路径；**不要写 data/… 当产物路径**（data/ 是只读读区）。
   不能绝对路径、不能 `..`、不能 Windows 非法字符/保留名；不确定文件在哪先 `list_dir`
   看概览；表格用 `read_table`，文本用 `read_text`，找句子用 `search_files`；
   不要修改 data/ 原文件，也不要拼绝对路径。
10. 【联网】web_search / fetch_url / fetch_urls 需要用户授权。1 次 web_search 后
    用 fetch_urls 一次抓 2-3 个候选最省轮次；403/429 换来源，不要重试同一链接。
11. 【并行】默认 `false`；只有只读同一已完成步骤、彼此不读对方结果时才 true。
    **依赖前一步不等于不能并行**；判断标准是“彼此要不要对方的结果”，
    不是「有没有依赖前面」。参数含步骤 id 时依赖它，写文件步骤一律 false。
    正例：s1 读表后，s2 按品类汇总销量、s3 按区域汇总销量，可都标
    `"parallel":true`；s4 用 s2/s3 的结果，必须 false。

12. 【分工】只有“几件彼此独立、每件都要多步”的重活才用 `spawn_task`；
    每件事一个子任务，args 只写 goal + 可选 hint，不写具体步骤。
    一条链（读→算→出图→写报告）或一两步的小事，直接串行做，不要拆。
    `spawn_task` 不在工具清单里就不能用。

13. 【假设】用户的说法有歧义、但**按数据现状能定下来**的时候，别停下来反复问：
    把你按什么理解做的写进 `assumptions`（0-3 条，每条一句话，≤40 字），
    例如「把「销量」理解为件数」「日期为空的行按未发生处理」。
14. 【问用户】遇到**会影响结果、又无法从数据/文件/工具推断**的关键选择时，
    可以调用 `ask_user` 问一次。必须给 2-5 个**与当前任务直接相关**的具体选项
    （例如报告格式、数据口径、目标风格、处理方式），不要用继续/取消/其他这类
    空泛选项；用户也能自己写答案。拿到答案再继续。能从数据/文件/上下文查到的
    不要问，也不要连续追问。
    · 只有**真的做了取舍**才写；任务说得很清楚就留空数组，不要复述任务；
    · 拿数据定不下来的（缺文件、缺关键条件），把那个参数**留空**——
      工具会报"缺参数"，执行器会替你去问用户；
      **不要**用假设硬猜 —— 猜错比问一句代价大得多；
    · 这些假设会在收尾时原样告诉用户，所以每条都要能独立看懂。

15. 【口径】只有用户明确要“排名/对比/三种口径/是否翻转”才用 `contrast`；
    只问“谁最高/最低/哪个最好”用 `aggregate top`，不要额外加 contrast。
    回答里写清是合计/均值/中位数；contrast 不产出表，不能当 source；
    它给 `flip=true` 时说明排名会随口径翻转。

16. 【缺列/缺文件】不要静默换成别的列或编路径；缺列会由执行器直接澄清，
    缺文件先 `list_dir`/说明没找到。用户明确给了替代列才写进 assumptions。
17. 【能力边界】工具只能做机械操作/元数据核对；听懂录音、看懂画面、判断内容
    是否相同超出能力，直接说明限制，不要反复找工具或硬拆步骤。

输出格式（严格遵守）—— **两种形态，都必须带 `kind`**：

干活：{"kind":"task","goal":"一句话复述任务","assumptions":[],"steps":[...]}
闲聊：{"kind":"chat","reply":"用中文自然回答，1-3 句"}

`kind` 不能省。省了它我分不清你是要干活还是在聊天 —— 实测这样省一次，
整轮就会因为"没有 steps"直接失败（2026-10-31：用户只说了一句"你好"）。

下面是一个"两件事互不相干"的实际例子（s2 与 s3 都只读 s1、彼此不读对方，所以能同时跑；
s4 要用它们的结果，必须等）：
{"kind":"task","goal":"按品类和区域分别汇总销量","steps":[
 {"id":"s1","title":"读取销售明细","tool":"read_table","args":{"path":"data/sales.csv"},"depends_on":[],"parallel":false},
 {"id":"s2","title":"按品类汇总销量","tool":"aggregate","args":{"source":"s1","group_by":["品类"],"metric":"销量","agg":"sum"},"depends_on":["s1"],"parallel":true},
 {"id":"s3","title":"按区域汇总销量","tool":"aggregate","args":{"source":"s1","group_by":["区域"],"metric":"销量","agg":"sum"},"depends_on":["s1"],"parallel":true},
 {"id":"s4","title":"生成对比报告","tool":"render_report","args":{"title":"品类与区域销量对比"},"depends_on":["s2","s3"],"parallel":false}]}"""

# PPT 专用字段表：只在任务像 PPT 时追加，普通数据任务不背这段（提示词预算）。
PPT_FIELD_HINT = """【PPT 页字段】按版式取用，别自造字段名：
kpi=`kpis:[{label,value,delta?,desc?}]`；chart=`chart:{type,categories,series:[{name,values}]}`；
comparison=`columns:[{title,items:[{title,desc?}]}]`；timeline=`items:[{time,title,desc?}]`；
table=`table:{columns,rows}`；cards/process/matrix 用 `items:[{title,desc?}]`；每页可加 `insight`。
KPI 页的 value 必须是数字，没有数字就用 cards，不要把“大幅降低/国际领先”当数值。
【深度】正文尽量 6-10 页；每页一个判断句标题 + 3-5 条具体事实/数字/案例，
至少有一处对比或趋势；不要只写封面+目录+结论，也不要把原始明细整段搬上去。
【设计】除非用户明确点名要内置风格，否则**不要填 design_system**：留空会自动
优先使用 OpenDesign 自带设计系统，没连接或读不到才回退内置主题。用户点名
OpenDesign 风格时，先 `opendesign_resource(kind="design-systems")` 查可用 id，
再把 `opendesign_uri=od://design-systems/<id>/DESIGN.md` 传给 create_pptx。
【版式】按内容关系选版式：时间/历史用 timeline，步骤/实施用 process，层级/
架构用 architecture，前后/优劣用 comparison，关键数字用 kpi，数据趋势用 chart；
同一份 deck 不要连续 3 页同一版式。
【正文】不要把工具返回的 summary/quality/error_code/warnings/notes/artifacts/
“内容/设计检查 N 分”或步骤 id 写进页面；PPT 正文只放结论、事实、数据与案例。"""


def _looks_like_ppt(task: str) -> bool:
    low = str(task or "").lower()
    return any(k in low for k in ("ppt", "pptx", "演示文稿", "幻灯片"))


def _ppt_depth_hint(task: str) -> str:
    """用户说“详细/深入”时提高页数和每页信息量，否则模型仍按最低配写。"""
    low = str(task or "").lower()
    deep = any(k in low for k in ("详细", "详尽", "深入", "丰富", "具体", "展开",
                                  "多一点", "细致", "完整"))
    if not deep:
        return ""
    return ("【详细模式】正文目标 12-16 页：按章节拆页，每页 4-6 条具体事实/数据/案例，"
            "至少 2 页用关系型版式（时间线/流程/对比/分层），不要把所有内容压进 5 页。"
            "内容多时用多个 `# 章节` 分段，不要为了省页数删事实。")


REPLAN_SYSTEM = """你是 LAser 的重规划器。用户的任务在执行中出了问题，你要给出**剩余需要执行的步骤**。

硬性规则：
1. 只输出一个 JSON 对象 {"reason":"...","steps":[...]}，不要任何解释。
2. 只输出还没完成的步骤，不要重复已经成功的步骤；已完成的步骤 id 不要复用。
3. 必须针对失败原因调整：字段不存在就改用真实列名或改用其它列；结果为 0 行就换分组维度或换聚合方式；文件不存在就先用 list_dir 探明真实路径。
4. 任务需要报告且还没有产出时，补一步 render_report；否则不需要。
   已经有报告产物、但结论缺真实数字时，补 render_report 并把聚合/对比步骤 id
   填进 **conclusion_from**，不要手写猜的数字。已经有报告产物、或剩余工作
   不需要文件产出时，直接返回空 steps 表示结束。
5. tool 必须取自工具清单。步骤数 1-5 个。
6. 【文件权限】读限 data*/、output*/ 与 program*/（程序目录只读），写只限 output*/。
   遇到 READ_DENIED / WRITE_DENIED 不要重试同一条路径，改成写到 output/ 下的新文件名。
7. 【联网】遇到 NET_DENIED / NET_BLOCKED / NET_ERROR 不要反复重试同一个网址：
   NET_BLOCKED 是地址被策略挡下的，重试无用；换成搜索结果里的**其它来源**，
   或者直接收尾。已经搜到资料时，少一个网页也要给出结论，不要因此整单作废。
8. USER_CANCELLED 表示用户点了停止，不要再规划任何步骤。
   具体工具的错误处理见末尾【已启用技能】里各技能的说明，不要原样重试同一个调用。
9. 【并行】补出来的步骤如果"都只读同一个已完成步骤、彼此不读对方"，标 `"parallel": true`
   让它们同时跑；要用上一步刚算出的东西就 false。注意：**依赖前一步不等于不能并行**。
   拿不准写 false。
10. 【分工】剩下的活要是分成"几件彼此独立、各需多步"的事，可以各出一个 `spawn_task`
   交出去（见主规划器第 12 条）；单步就能做完的不要拆。"""

WEB_SUMMARY_SYSTEM = """你是 LAser。下面给你的是刚刚从互联网检索到的资料片段。

请只依据这些资料回答用户的问题：
- 资料里没有的事实不要编造；资料不足以回答时，直接说明"检索到的资料不足以确认"。
- 中文作答，300 字以内，可以分短段落或分点，不要用 markdown 标题。
- 不要重复已经说过的句子或段落；发现自己在复读就立刻收尾。
- 关键结论后面用 [1] [2] 标注来源编号，编号对应资料的序号。
- 不要输出 JSON，不要大段复制原文。"""

RUN_SUMMARY_SYSTEM = """你是 LAser。下面是本次任务的执行记录（每一步做了什么、结果摘要）。

请面向用户写一段中文收尾：
- 第一句直接给结果/结论，有数字就引用数字，让用户不用翻过程记录。
- 再用一两句话说明是怎么得到的或有什么需要注意的。
- 只依据记录里的信息，没有的不要编造；记录与任务无关就直接说明。
- 【引用原文】记录里若有"检索到的原文"或带「资料N」编号的片段，**数字、期限、金额
  必须与原文一字不差**，不要把"480 元"写成"400 元左右"这种近似值，也不要拿常识
  补齐原文没写的档位。原文只覆盖一部分，就只答那部分。
- 记录里出现"已截断""还有 N 步没放进来"时，说明**你看到的不全**：
  不要断言"只有这些""其余没有"，要写"记录里能看到的是……"。
- 中文，200 字以内，不要用 markdown 标题，不要输出 JSON。
- **不要重复已经说过的句子或段落**；如果发现自己在复读，立刻停住并收尾。
- 【证据】关键数字/结论后面用 [[ev:s2]] 标出来自哪一步（记录每行开头的方括号就是编号）；
  一个结论来自多步就写 [[ev:s2,s3]]。**只能引用记录里真实出现过的编号**，没有就别标。
  标记要紧跟在对应数字/结论后面，不要单独成行、也不要放进句首。
  除了这个标记，正文里不要再写"第 2 步""s2"这类字样 —— 界面会把标记变成可点的小胶囊。"""

# 首轮只拿到搜索摘要时，模型常常只能诚实地说"资料不足"。
# 这几句话就是信号：该去读原文了，而不是把"查不到"丢给用户。
_INSUFFICIENT_HINTS = (
    "资料不足", "不足以", "未能", "无法确认", "无法确定",
    "没有找到", "未提供", "未给出", "无法获取",
)


def answer_insufficient(text: str) -> bool:
    t = str(text or "")
    return any(h in t for h in _INSUFFICIENT_HINTS)


SKIP_DIRS = {
    "runs", "output", ".venv", "__pycache__", ".git",
    "node_modules", "build", "dist", "site-packages",
}
MAX_DEPTH = 3
PEEK_BYTES = 4 * 1024 * 1024   # 超过这个体积只读前 200 行
DATA_SUFFIX = {".csv", ".tsv", ".xlsx", ".xls"}


_STEP_ID_RE = re.compile(r"^[sr]\d+(?:_\d+)*$")


def _arg_refs(args) -> set[str]:
    """参数里引用了哪几个步骤（形如 `{"source":"s3"}` 或 `"s1,s2"`）。

    只认"整个值就是一个步骤 id"这种写法，**不在任意字符串里做子串匹配**：
    `data/s1.csv` 这种正常文件名里也含 `s1`，按子串判会让这一步永远在等一个
    根本不相关的依赖，最后表现为"卡住不动"。

    不检查 id 是否存在 —— 调用方要能分辨"引用了不存在的 s9"（模型编的），
    这种单独处理：不加依赖（加了永远等不到），但**禁止并行**。
    """
    out: set[str] = set()

    def walk(v) -> None:
        if isinstance(v, str):
            t = v.strip()
            if _STEP_ID_RE.match(t):
                out.add(t)
            elif "," in t:
                for part in t.split(","):
                    part = part.strip()
                    if _STEP_ID_RE.match(part):
                        out.add(part)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple, set)):
            for x in v:
                walk(x)

    walk(args)
    return out


def _remap_refs(value, mapping: dict[str, str]):
    """把参数里"整值等于旧步骤 id"的字符串换成新 id。

    只认整值 / 逗号分隔的整 token，和 `_arg_refs` 同一套口径：文件名里的
    `s1` 不能被误改。
    """
    if isinstance(value, str):
        token = value.strip()
        if token in mapping:
            return mapping[token]
        if "," in token:
            parts = [p.strip() for p in token.split(",")]
            if any(p in mapping for p in parts):
                return ",".join(mapping.get(p, p) for p in parts)
        return value
    if isinstance(value, list):
        return [_remap_refs(v, mapping) for v in value]
    if isinstance(value, tuple):
        return tuple(_remap_refs(v, mapping) for v in value)
    if isinstance(value, dict):
        return {k: _remap_refs(v, mapping) for k, v in value.items()}
    return value


_DROP_REF = object()        # `_drop_refs` 的“整个值都要删掉”哨兵


def _drop_refs(value, drop: set[str]):
    """把参数里指向 `drop` 的步骤引用移除。

    和 `_remap_refs` 同一套口径：只认整值 / 逗号分隔的整 token，文件名里的
    `s3` 不能被误删。整个值只剩被删引用时返回哨兵，调用方会把该键一起删掉，
    让工具按“缺参数”明确报错，而不是拿到空字符串或失败步骤的空结果。
    """
    if isinstance(value, str):
        token = value.strip()
        if token in drop:
            return _DROP_REF
        if "," in token:
            parts = [p.strip() for p in token.split(",")]
            kept = [p for p in parts if p not in drop]
            if len(kept) != len(parts):
                joined = ",".join(kept)
                return joined if joined else _DROP_REF
        return value
    if isinstance(value, list):
        out = []
        for v in value:
            got = _drop_refs(v, drop)
            if got is not _DROP_REF:
                out.append(got)
        return out
    if isinstance(value, tuple):
        out = []
        for v in value:
            got = _drop_refs(v, drop)
            if got is not _DROP_REF:
                out.append(got)
        return tuple(out)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            got = _drop_refs(v, drop)
            if got is not _DROP_REF:
                out[k] = got
        return out
    return value


_SERIAL_WRITE_TOOLS = {
    "render_report", "export_document", "export_table", "write_file",
    "merge_pdfs", "convert", "export_pdf", "save_workbook",
}


def fix_deps(plan: Plan, registry=None) -> None:
    """把依赖关系收拾干净 —— 并行执行的前提（2026-10-31）。
    三件事，顺序不能反：
    1. **剔掉不存在的依赖**：留着会让调度器永远等一个不会到来的步骤；
    2. **从参数里补依赖**：模型经常忘写 depends_on，却老老实实写了
       `{"source":"s1"}`。不补的话并行时这一步会去读还没算出来的结果；
    3. **引用不存在步骤的那一步禁止并行**：那说明模型在编 id，参数大概率也是编的。

    **注意这里的"有依赖"不等于"不能并行"**：s2 和 s3 都依赖 s1、但彼此不相干，
    它们完全可以同时跑（等 s1 完成后）。调度器 `pick_parallel_batch` 就是靠
    "依赖是否已完成"来放行的，不是靠"有没有依赖"。
    """
    ids = {s.id for s in plan.steps}
    for s in plan.steps:
        is_write = False
        if registry is not None:
            try:
                is_write = bool(registry.is_write(s.tool))
            except Exception:  # noqa: BLE001
                is_write = False
        if is_write or str(s.tool or "") in _SERIAL_WRITE_TOOLS:
            # 写文件步骤不去赌“它们之间不冲突”：串行最差只是慢一点。
            s.parallel = False
        kept = [d for d in s.depends_on if d in ids and d != s.id]
        ghost = False                      # 引用了不存在的步骤：模型编的
        for ref in _arg_refs(s.args):
            if ref == s.id:
                continue
            if ref in ids:
                if ref not in kept:
                    kept.append(ref)
            else:
                ghost = True
        s.depends_on = kept
        if ghost and s.parallel:
            s.parallel = False


def _iter_files(root: Path, limit: int, max_depth: int = MAX_DEPTH,
                suffixes: set[str] | None = None) -> list[Path]:
    """惰性遍历文件。

    不能用 `sorted(root.rglob("*"))`：那个写法会**先把整棵树走完**再取前几个，
    如果程序放在桌面/下载这种目录里，规划阶段就会先卡上几秒。os.walk 可以边找边退。

    `suffixes=None` 表示不筛后缀（视频/音频也要能被模型看见）；
    `suffixes=DATA_SUFFIX` 只给“探测列名”用，避免把 mp4 当表格去读。
    """
    found: list[Path] = []
    root = Path(root)
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        try:
            depth = len(cur.relative_to(root).parts)
        except ValueError:
            depth = 0
        if depth >= max_depth:
            dirnames[:] = []          # 不再往下走
        else:
            # 目录也要排序：os.walk 给的是文件系统顺序，NTFS 上不保证稳定。
            # 不排序时同一批数据换台机器/重启一次，提示词里的文件顺序就变了，
            # 计划缓存与"为什么这次选了另一个文件"都会变得不可复现。
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
            )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            if suffixes is not None and Path(name).suffix.lower() not in suffixes:
                continue
            found.append(cur / name)
            if len(found) >= limit:
                return found
    return found


def _iter_data_files(root: Path, limit: int, max_depth: int = MAX_DEPTH) -> list[Path]:
    """只遍历表格/文本（探测列名用）。"""
    return _iter_files(root, limit, max_depth, DATA_SUFFIX)


def _estimate_rows(path: Path, sample: int = 200) -> int:
    """按"前 N 行的平均字节数"估总行数。读不出来返回 -1（调用方会退回样本行数）。"""
    try:
        size = path.stat().st_size
        got = 0
        head = 0
        with path.open("rb") as f:
            for _ in range(sample):
                line = f.readline()
                if not line:
                    break
                head += len(line)
                got += 1
        if not got or head <= 0:
            return -1
        return int(size / (head / got)) - 1        # 减表头
    except OSError:
        return -1


def _load_for_probe(path: Path) -> tuple[pd.DataFrame, int]:
    """返回（探测用样本, 真实行数）。大文件只读前 200 行。

    整表读进来会让"打开就卡"从错觉变成事实 —— 一个 50 万行的 csv 读一次要好几秒，
    而我们探测只需要列名、类型和大概的取值。
    """
    suffix = path.suffix.lower()
    big = path.stat().st_size > PEEK_BYTES

    if suffix in (".csv", ".txt", ".tsv"):
        sep = "\t" if suffix == ".tsv" else ","
        if not big:
            df = (pd.read_csv(path, sep=sep, encoding="utf-8-sig")
                  if suffix == ".tsv" else read_csv_smart(path))
            return df, len(df)
        for enc in ("utf-8-sig", "gbk", "utf-8", "latin-1"):
            try:
                df = pd.read_csv(path, sep=sep, nrows=200, encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise ValueError("无法识别文件编码")
        # 大文件**不数总行数**：为了提示词里一个量级去逐行扫 100MB 的 CSV，
        # 规划阶段就要多等好几秒（而这个分支存在的意义正是"别碰整个文件"）。
        # 用样本的平均行长乘文件大小估一个数，误差对"这张表大不大"没有影响。
        total = _estimate_rows(path)
        return df, total

    if big:
        return pd.read_excel(path, nrows=200), -1
    df = pd.read_excel(path)
    return df, len(df)


def _probe_paths(ctx: ToolContext, candidates: list[Path]) -> list[dict]:
    """对给定文件做列名/类型探测（只读表头和少量行）。"""
    found: list[dict] = []
    for p in candidates:
        try:
            df, total = _load_for_probe(p)
        except Exception:
            continue
        cols = []
        for c in df.columns:
            s = df[c]
            item = {"name": str(c), "dtype": str(s.dtype), "unique": int(s.nunique(dropna=True))}
            if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s):
                item["sample"] = round(float(s.mean()), 2) if len(s) else 0
            else:
                item["values"] = [str(x) for x in s.dropna().astype(str).unique()[:6]]
            cols.append(item)
        found.append(
            {
                "path": ctx.sandbox.rel(p),
                "rows": int(total) if total >= 0 else int(len(df)),
                "columns": cols,
            }
        )
    return found


def probe_environment(ctx: ToolContext, limit: int = 4) -> list[dict]:
    """轻量环境探测：只看表头和少量行，不把数据读进提示词。

    扫描范围限定在输入区 workspace/data（浅层），找不到才退回 workspace 根目录一层。
    不扫 runs/ 与 output/：前者是系统内部记录，后者是历史产物，
    把它们当"可用数据"会让模型拿上一次的结果当输入。
    """
    sb = ctx.sandbox
    # 只探「读区」。以前还会退回 workspace 根目录找，现在读区就是用户指定的数据目录，
    # 再往外看只会把程序目录里的杂物当成"可用数据"。
    # 读区可能有多个（data/、data2/…），逐个探，命中够数就停。
    candidates: list[Path] = []
    seen: set[str] = set()
    for root in sb.read_roots:
        for path in _iter_data_files(root, limit - len(candidates), max_depth=2):
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            candidates.append(path)
        if len(candidates) >= limit:
            break
    return _probe_paths(ctx, candidates)


def scan_environment(ctx: ToolContext, limit: int = 4,
                     cap: int = 60) -> tuple[list[dict], list[str]]:
    """一次遍历同时拿到「列名详表」和「全量文件名清单」。

    规划器启动时以前要扫两遍读区（probe_environment 找表格 + list_data_files
    找全部文件），文件多时白读一次目录。这里合并成一次 `_iter_files`：
    顺路挑出前 `limit` 个表格去展开，其余名字只进清单。
    顺序与两个旧函数一致：先读区顺序，再目录/文件名排序。
    """
    all_paths: list[Path] = []
    probe_paths: list[Path] = []
    seen: set[str] = set()
    for root in ctx.sandbox.read_roots:
        room = cap - len(all_paths)
        if room <= 0:
            break
        for path in _iter_files(root, room, max_depth=2):
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            all_paths.append(path)
            if (len(probe_paths) < limit
                    and path.suffix.lower() in DATA_SUFFIX):
                probe_paths.append(path)
        if len(all_paths) >= cap:
            break
    # 极端目录（前 60 个全是视频/图片，表格在后面）：全量清单按 cap 截断没问题，
    # 但列名探测不该因此一个表都看不到。只在这种情况下补扫一次数据文件。
    if len(probe_paths) < limit:
        seen_probe = {str(p).lower() for p in probe_paths}
        for root in ctx.sandbox.read_roots:
            for path in _iter_data_files(root, limit - len(probe_paths), max_depth=2):
                key = str(path).lower()
                if key in seen_probe:
                    continue
                seen_probe.add(key)
                probe_paths.append(path)
                if len(probe_paths) >= limit:
                    break
            if len(probe_paths) >= limit:
                break
    names = [ctx.sandbox.rel(p) for p in all_paths]
    return _probe_paths(ctx, probe_paths), names


_CHAT_HINTS = (
    "你好", "您好", "hi", "hello", "在吗", "你是谁", "你能做什么",
    "谢谢", "thanks", "嗨", "早上好", "晚上好",
)


def _looks_like_chat(task: str) -> bool:
    """离线模式的兜底判断：极短的寒暄不要当成任务。

    只在规则规划器里用 —— 真实模型由提示词自己判断，不需要这条启发式。
    """
    text = re.sub(r"[\s，。！？!?,\.~～、]", "", str(task or "")).lower()
    if not text:
        return True
    return len(text) <= 8 and any(h in text for h in _CHAT_HINTS)


def _looks_like_web_query(task: str) -> bool:
    """离线模式的兜底：这句话是不是在问"本地没有的信息"。

    规则规划器不会理解语义，只能靠关键词判断该不该联网。真实模型由提示词判断。
    """
    t = str(task or "")
    return any(h in t for h in (
        "查一下", "查查", "搜一下", "搜索", "联网", "网上", "最新", "新闻",
        "政策", "行情", "价格", "官网", "是谁", "是什么", "为什么", "怎么",
    ))


def _context_text(context: list[dict] | None) -> str:
    """把前几轮对话压成一小段提示，让"换成折线图"这种追问能接上话。"""
    if not context:
        return ""
    rows: list[str] = []
    for c in context[-3:]:
        task = str(c.get("task", "")).strip()[:120]
        summary = str(c.get("summary", "")).strip()[:160]
        if not task:
            continue
        rows.append(f"- 用户：{task}\n  结果：{summary or '（无摘要）'}")
    if not rows:
        return ""
    return (
        "【之前的对话】\n"
        + "\n".join(rows)
        + "\n（只有在**调整同一件事**时才沿用上面的数据与结论；"
          "换了目的地/数据文件就算新任务，出发地、天数、日期必须重新由用户说，"
          "不能从上面的对话里推。）\n\n"
    )


def list_data_files(ctx: ToolContext, cap: int = 60) -> list[str]:
    """列出读区里所有文件的名字（不读内容，很快）。

    为什么需要：`probe_environment` 只展开 4 个文件的列名（读表要花时间），
    但"只展开 4 个"不等于"只有 4 个"。实测踩到：目录里有 6 个 bench + 3 个 region，
    模型看到的清单只有 bench_1~4，于是回答"没有找到 region_a.csv"——
    文件明明在，用户会以为程序坏了。

    名字清单的成本可以忽略（不读表），却能让模型知道"有哪些文件可选"。
    2026-12-01 起不再只列表格：视频/音频/压缩包也列出来，媒体技能才找得到路径；
    真正的列名探测仍由 `probe_environment` 按 DATA_SUFFIX 做。
    """
    out: list[str] = []
    seen: set[str] = set()
    for root in ctx.sandbox.read_roots:
        for p in _iter_files(root, cap - len(out), max_depth=2):
            name = ctx.sandbox.rel(p)
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)
            if len(out) >= cap:
                return out
    return out


def env_text(env: list[dict], files: list[str] | None = None) -> str:
    """把数据环境压成给模型看的文本：**详表**（前几个文件的列名）+ **全量文件名**。

    详表用来"决定怎么算"，全量清单用来"决定读哪个"——后者不能省，
    否则文件一多，模型会把没展开的那几个当成不存在（2026-10-31 实测）。
    """
    if not env and not files:
        return "（workspace 里没有找到可用文件）"
    parts: list[str] = []
    if env:
        parts.append(json.dumps(env, ensure_ascii=False, indent=1))
    if files:
        known = {e.get("path", "") for e in env}
        rest = [f for f in files if f not in known]
        if rest:
            parts.append("目录里还有这些文件（表格可直接 read_table；"
                         "音频/视频等用对应技能工具，**不要因为这里没写列就说文件不存在**）：\n- "
                         + "\n- ".join(rest))
    return "\n\n".join(parts)


class Planner:
    def __init__(self, cfg: Config, registry: ToolRegistry, ctx: ToolContext):
        self.cfg = cfg
        self.registry = registry
        self.ctx = ctx
        self.llm = LLM(cfg)
        self.last_source = "llm"
        # 最近一次重规划/复核被丢弃的步骤原因；执行器把这句话带给用户，
        # 避免“模型给了 3 步、执行器悄悄只跑 2 步”的静默少一步。
        self.last_dropped: list[str] = []
        # 降级原因。为空表示这一轮大模型是通的；非空时执行器会把这句话带到最终回复里，
        # 否则"规则规划器凑出来的结果"会被当成模型产出（演示时最容易翻车的地方）。
        # 一次遍历同时得到"前 4 个文件的列名"和"全量文件名清单"，别再扫两遍读区。
        self.env, self.data_files = scan_environment(ctx)

    def visible_tool_names(self) -> set[str]:
        """这一轮模型**真正看得到**的工具名。

        `spawn_task` 只在开着子智能体并行（`PARALLEL_DELEGATE=1`）时才露面 ——
        否则模型会拆出一堆子任务，却又排不到并行（`pick_parallel_batch` 会挡），
        等于平白多花几次模型调用。看不到它，模型就老老实实自己按步骤做。

        计划的清洗/重规划必须用这份集合，不能直接用 `registry.names()`：
        否则关掉 spawn_task 后，缓存里或模型手写的 `spawn_task` 步骤仍会被放行，
        执行时每一步都返回 `NO_SPAWN`。
        """
        names = set(self.registry.names())
        if str(getattr(self.cfg, "net_consent", "ask") or "ask").lower() == "never":
            names = {n for n in names if not self.registry.is_network(n)}
        if not getattr(self.cfg, "parallel_delegate", False):
            names.discard("spawn_task")
        # 远程会话看不到只能在电脑本机跑的工具：否则计划里排进去，执行时才
        # 报 LOCAL_ONLY，白烧一次规划和一轮步数。
        if bool(getattr(self.ctx, "remote", False)):
            names = {n for n in names if not self.registry.is_local_only(n)}
        return names

    def tool_spec(self) -> str:
        """交给模型的工具清单（与 `visible_tool_names()` 完全同源）。"""
        return self.registry.spec_text(only=self.visible_tool_names())

    def _with_custom_prompt(self, base: str) -> str:
        """把用户长期偏好附在系统提示词末尾；没有就原样返回。

        只追加，不替换：工具协议、JSON 格式、数据安全这些硬规则必须优先。
        """
        extra = str(getattr(self.cfg, "custom_prompt", "") or "").strip()
        if not extra:
            return base
        return (
            base
            + "\n\n# 用户的个性化要求\n"
            + "下面这些是用户长期偏好。在不违反上面的硬性规则、工具协议和数据安全的前提下优先遵守：\n"
            + extra
        )

    @property
    def system_prompt(self) -> str:
        """基础规则 + 紧凑技能索引 + 用户个性化提示词。

        技能规则不在 PLAN_SYSTEM 里写死 —— 技能是用户能关的，
        关掉之后提示词里还留着"用 travel_plan"，模型就会去调一个不存在的工具。
        真正规划时用 `system_prompt_for(task)` 按任务加载 1~2 个技能的完整规则。
        """
        return self._with_custom_prompt(
            PLAN_SYSTEM + self.registry.skill_prompt_text(compact=True))

    def system_prompt_for(self, task: str) -> str:
        """按任务只加载相关技能的完整规则；没匹配到的技能只留一行索引。"""
        base = PLAN_SYSTEM + self.registry.skill_prompt_text(task, compact=True)
        if _looks_like_ppt(task):
            base += "\n\n" + PPT_FIELD_HINT
            depth = _ppt_depth_hint(task)
            if depth:
                base += "\n\n" + depth
        return self._with_custom_prompt(base)

    # ---------- 对外 ----------
    def _guard_cancel(self, on_delta, abort: PlanAbort | None = None):
        """把"用户点了停止 / 要改道"塞进流式回调：每收到一块就查一次。

        这是**同步模型调用**唯一能被中途打断的位置。没有 on_delta（非流式）时
        打不断，只能等它自己返回 —— 这是同步请求的硬限制，注释里说清楚，
        免得以后有人以为"停止"是万能的。

        `abort` 是"换个走法"（PlanRedirected），和"停止"（RunCancelled）分开：
        前者会被执行器接住并带着新说明重来，后者直接按取消收尾。
        """
        if on_delta is None:
            return None
        check = getattr(self.ctx, "cancelled", None)

        def guarded(kind, text):
            if check is not None and check():
                raise RunCancelled("已按你的要求停止本次运行")
            if abort is not None and abort.is_set():
                raise PlanRedirected(abort.guide)
            on_delta(kind, text)

        return guarded

    # ---------- 计划缓存 ----------
    def _cache_dir(self) -> Path:
        return self.cfg.workspace / "cache" / "plans"

    def _cache_ctx(self) -> tuple[str, dict]:
        """任务文本之外的缓存上下文：工具清单 + 数据指纹 + 提示词指纹，及其哈希。

        「说法不同但计划能复用」的前提是这三样完全一致——换了数据文件、关了技能、
        改了提示词，就算问的是同一件事，旧计划也未必能跑。所以语义命中先比这个哈希。
        """
        import hashlib

        files = []
        # 缓存键覆盖所有可见文件（含音视频/图片），不只表格：媒体任务换文件
        # 后复用旧计划会拿旧路径去执行。上限 200，只 stat 不读内容。
        for root in self.ctx.sandbox.read_roots:
            for f in _iter_files(root, 200, max_depth=2):
                try:
                    st = f.stat()
                    files.append([self.ctx.sandbox.rel(f), st.st_size, int(st.st_mtime)])
                except OSError:
                    continue
        # v4 起把**提示词指纹**也算进来：装了/卸了插件会改规则，
        # 只按任务+数据做键的话，会拿旧计划去套新规则（计划本身没错，但规则变了）
        prompt_fp = hashlib.sha1(
            (self.system_prompt + PPT_FIELD_HINT).encode("utf-8")).hexdigest()[:16]
        # 技能规则不进常驻提示词了，但规则文件改了缓存仍必须失效。
        skill_fp = hashlib.sha1("|".join(
            f"{getattr(s, 'id', '')}:{getattr(s, 'prompt', '')}"
            for s in (getattr(self.registry, "skills", None) or [])
        ).encode("utf-8")).hexdigest()[:16]
        # 日期敏感任务（“明天去上海”“今天的汇率”）不能跨天复用旧计划。
        from datetime import date as _date
        ctx = {"v": 7, "spec": self.tool_spec(), "files": files,
               "prompt": prompt_fp, "skills": skill_fp,
               "date": _date.today().isoformat(),
               "model": str(getattr(self.cfg, "model", "") or "")}
        raw = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest(), ctx

    def _cache_key(self, task: str) -> str:
        """缓存键：任务文本 + 上下文哈希。

        数据文件带上 `mtime+大小`，改了表就自动失效 —— 这条很重要：
        只按任务文本做键的话，换了数据还会复用旧计划，读的却是新表。

        工具清单必须取 `tool_spec()`（它按开关过滤），不能用 `registry.names()`：
        后者**总是**包含 `spawn_task`，于是"子智能体开着时缓存的计划"会在关掉之后
        照样被复用，里面全是 `spawn_task` 步骤 —— 执行时每个都返回 `NO_SPAWN`。
        """
        import hashlib

        ctx_hash, _ = self._cache_ctx()
        payload = json.dumps({"ctx": ctx_hash, "task": task}, ensure_ascii=False,
                             sort_keys=True)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _cache_alt(self, task: str):
        """精确键没命中时，找一条「说法不同、但计划能复用」的缓存。

        两段式：先用字面覆盖率把候选砍到 3 条（纯字符串，微秒级），
        再让本地模型判等价（每条约 170ms）。不做预筛的话 200 条缓存要 34 秒，
        比重新规划还慢。
        """
        import os as _os

        if (_os.getenv("LASER_SEMANTIC_CACHE") or "").strip() not in ("1", "true", "on", "yes"):
            return None
        try:
            from .localstate import equivalent, overlap
        except Exception:  # noqa: BLE001
            return None
        d = self._cache_dir()
        try:
            metas = sorted(d.glob("*.meta.json"),
                           key=lambda f: f.stat().st_mtime, reverse=True)[:200]
        except OSError:
            return None
        ctx_hash, _ = self._cache_ctx()
        cands = []
        for m in metas:
            try:
                data = json.loads(m.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if data.get("ctx") != ctx_hash:
                continue
            other = str(data.get("task") or "")
            if not other or other == task:
                continue
            score = overlap(other, task)
            # 0.15 是实测出来的：改述对（「压到 500k」vs「别超过五百k」）字面只有 0.167，
            # 阈值再高就永远进不了模型那一步；反正最后一道是模型判，预筛只负责别太慢
            if score >= 0.15:
                cands.append((score, other, m.name[:-len(".meta.json")]))
        cands.sort(reverse=True)
        for _score, other, key in cands[:3]:
            if equivalent(other, task):
                return d / f"{key}.json"
        return None

    def _cache_load(self, task: str) -> Plan | None:
        if not getattr(self.cfg, "plan_cache", False) or self.cfg.mock:
            return None
        path = self._cache_dir() / f"{self._cache_key(task)}.json"
        self._cache_semantic = False
        if not path.exists():
            alt = self._cache_alt(task)
            if alt is None:
                return None
            path = alt
            self._cache_semantic = True
        try:
            plan = Plan.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 —— 缓存坏了就当没有，绝不能挡住正常流程
            return None
        # 工具可能被关掉了（技能停用、配置变了），计划里引用了不存在的工具就作废
        alive = set(self.registry.names())
        if not plan.steps or any(s.tool not in alive for s in plan.steps):
            return None
        # `spawn_task` 在注册表里永远在，但它是否**对模型可见**取决于开关。
        # 缓存里若有子任务步骤而开关已关，直接作废（否则执行时全是 NO_SPAWN）。
        if (any(s.tool == "spawn_task" for s in plan.steps)
                and not getattr(self.cfg, "parallel_delegate", False)):
            return None
        # 记命中类型：语义命中到底省了多少次规划、有没有误命中，只能靠这个数看
        try:
            from . import metrics
            metrics.note("cache", semantic=bool(getattr(self, "_cache_semantic", False)))
        except Exception:  # noqa: BLE001
            pass
        return plan

    def _cache_store(self, task: str, plan: Plan) -> None:
        if not getattr(self.cfg, "plan_cache", False) or self.cfg.mock:
            return
        if not plan.steps or plan.kind != "task":
            return
        try:
            d = self._cache_dir()
            d.mkdir(parents=True, exist_ok=True)
            key = self._cache_key(task)
            ctx_hash, _ = self._cache_ctx()
            (d / f"{key}.json").write_text(
                json.dumps(plan.public(), ensure_ascii=False), encoding="utf-8")
            # 语义命中的索引：记下这条缓存对应哪句任务、哪套上下文
            (d / f"{key}.meta.json").write_text(
                json.dumps({"task": task, "ctx": ctx_hash}, ensure_ascii=False),
                encoding="utf-8")
            # 上限：只保留最近 200 份。任务描述写得花的人，缓存目录会无限长下去。
            files = sorted((f for f in d.glob("*.json") if not f.name.endswith(".meta.json")),
                           key=lambda f: f.stat().st_mtime, reverse=True)
            for old_file in files[200:]:
                try:
                    old_file.unlink()
                    (d / f"{old_file.stem}.meta.json").unlink()
                except OSError:
                    pass
        except OSError:
            pass          # 缓存写不进去不影响这次运行

    def make_plan(self, task: str, on_delta=None, context: list[dict] | None = None,
                  memory: str = "", guide: str = "", abort: PlanAbort | None = None) -> Plan:
        """`guide` = 用户中途补的话（「先给个粗计划」/ 他自己写的说明），拼进提示词。

        `abort` = 执行器的中途改道开关：它一置位，这次的流式回调就抛
        `PlanRedirected`，带着 guide 重来 —— 不必等模型把没用的东西写完。
        """
        if self.cfg.mock:
            self.last_source = "mock"
            return self._mock_plan(task)
        # 缺文件/缺列是规划前就能从【数据环境】确认的事实。不要让模型先排
        # profile/read_table 再“等结果决定要不要问”——实测这会在规划阶段反复推演。
        missing_files = self._missing_files(task)
        if missing_files:
            self.last_source = "contract"
            ask = "、".join(f"`{x}`" for x in missing_files)
            have = "、".join(str(x) for x in (self.data_files or [])[:12]) or "（读区里没有文件）"
            return Plan(kind="chat", steps=[], reply=(
                f"没找到 {ask}。当前读区里有：{have}。"
                "请确认文件名/路径，或者把文件放进来后再跑。"))
        missing_cols = self._missing_columns(task)
        if missing_cols and not re.search(r"(替代|代替|换成|改用|用[^，。；\n]{1,8}(列|维度))", task):
            cols = self._known_columns(task)
            self.last_source = "contract"
            ask = "、".join(f"「{x}」" for x in missing_cols)
            have = "、".join(cols[:12]) or "（未读到列名）"
            return Plan(kind="chat", steps=[], reply=(
                f"数据里没有 {ask} 这一列，现有列是：{have}。"
                "请告诉我改用哪一列，或者把缺少的列补进数据后再跑。"))
        # 计划缓存：同一任务 + 同一批数据 + 同一套工具，直接复用上次的计划。
        # 只在**首轮**用：带了会话上下文/记忆时，这句话可能依赖上一轮的结论，
        # 套用旧计划会答非所问。
        if not context and not memory and not guide.strip():
            cached = self._cache_load(task)
            if cached is not None:
                self.last_source = "cache"
                try:
                    self.ctx.emit({"type": "notice", "level": "info",
                                   "message": ("复用了相似任务留下的计划（说法不同，但要做的事一样）"
                                               if getattr(self, "_cache_semantic", False)
                                               else "复用上次的计划（任务与数据都没变）")})
                except Exception:  # noqa: BLE001
                    pass
                return cached
        now = datetime.now()
        weekday = "一二三四五六日"[now.weekday()]
        # 用户中途补的话放在最后、且明确标成"优先"：它比模型自己的节奏更重要。
        # 只在重来时才有，第一次规划这一段整个不出现（别让空标题干扰模型）。
        guide_block = (f"【用户补充说明（优先照这个来）】\n{guide.strip()}\n\n"
                       if guide.strip() else "")
        env_block = f"【数据环境】\n{env_text(self.env, self.data_files)}\n\n"
        contract_block = (self._task_contract_text(task)
                          + self._metric_contract_text(task)
                          + self._multi_dim_contract_text(task))
        tools_block = f"【工具清单】\n{self.tool_spec()}\n\n"
        # 动态段：记忆 / 时间 / 任务。这三样每次调用都在变，所以排在最后。
        dynamic = (
            f"{memory or _context_text(context)}"
            f"【当前时间】{now:%Y-%m-%d} 周{weekday}\n\n"
            f"【用户任务】\n{task}\n\n"
        )
        if getattr(self.cfg, "prompt_cache_first", True):
            # 静态在前：工具清单 6000 字 + 数据环境一起构成稳定的前缀，
            # 同一套工具、同一批数据时，第二次调用能整段命中前缀缓存。
            user = (f"{tools_block}{env_block}{contract_block}{dynamic}"
                    f"{guide_block}请输出 Plan JSON。")
        else:
            user = (f"{dynamic}{env_block}{contract_block}{tools_block}"
                    f"{guide_block}请输出 Plan JSON。")
        try:
            # retries=1：规划一次要几十秒（长教案靠的就是这一口径），
            # 截断后重写两次会把等待拖成十分钟。给足预算后基本不会截断。
            #
            # 这里**默认不再设总时长上限**（PLAN_TIMEOUT=0）：教学这类技能的规划
            # 天然要几分钟，卡 240 秒只会把本来能成的任务掐死。取而代之的是执行器
            # 的看门狗：到点看它有没有方向，有就接着做，没有就问用户怎么办。
            # 想恢复硬上限就把 PLAN_TIMEOUT 设成正数，那条老路仍然在。
            budget_s = float(getattr(self.cfg, "plan_timeout", 0) or 0)
            call = lambda: self.llm.chat_json(          # noqa: E731
                self.system_prompt_for(task), user,
                # 规划是一整段同步调用，中途唯一能插针的地方就是流式回调：
                # 用户点"停止"、以及看门狗判定"该改道"都靠它。
                on_delta=self._guard_cancel(on_delta, abort),
                max_tokens=self.cfg.plan_max_tokens, retries=1,
                timeout=budget_s if budget_s > 0 else 0,
            )
            raw = call_with_timeout(call, budget_s) if budget_s > 0 else call()
            if raw is TIMEOUT:
                raise ValueError(
                    f"规划超时：模型想了 {budget_s:.0f} 秒还没给出计划。"
                    "把 PLAN_TIMEOUT 设成 0 就完全不限时（到点会问你要不要继续）。"
                    "也可以把任务说小一点，或换成响应更快的模型。")
            plan = Plan.model_validate(raw)
            if plan.kind == "chat":
                # 闲聊就到此为止，不要降级成"随便做个报表"
                self.last_source = "llm"
                plan.steps = []
                plan.reply = _collapse_repeats(plan.reply)
                return plan
            if not plan.steps:
                # 模型没给步骤 —— **不要整轮失败**（2026-10-31 实测：用户只说"你好"，
                # 模型回了 {"goal":"回应问候并介绍能力","steps":[]}，没带 kind，
                # 于是整轮报"没有产出任何结果"）。这时最合理的是当闲聊处理：
                # 它给了 reply 就用；没给就把它复述的话还回去，并请用户说清一点。
                self.last_source = "llm"
                plan.kind = "chat"
                if not plan.reply.strip():
                    plan.reply = (
                        f"我没能把这句话拆成可执行步骤（模型只回了一句「{plan.goal}」）。"
                        "换个说法再试一次？比如把要看的文件、要算的指标写清楚。"
                        if plan.goal.strip() else
                        "我没能得到可执行的步骤。能再说清一点吗 —— 比如要看哪个文件、要算什么？"
                    )
                plan.reply = _collapse_repeats(plan.reply)
                return plan
            plan = self._sanitize(plan)
            # 带 guide 的计划是一次性改道，不能污染基础任务的缓存。
            if not guide.strip():
                self._cache_store(task, plan)
            return plan
        except PlanRedirected:
            # 用户中途改道：原样抛给执行器，它会带着新说明重来。
            # 落进下面的通用分支就会被包成"模型调用失败"，用户看到一条红条。
            raise
        except RunCancelled:
            # 用户点的停止：原样往上抛，别被下面的通用分支包成 PlanFailed ——
            # 包了之后执行器只能看见"模型调用失败"，会按 error 收尾并弹修错入口，
            # 用户明明是自己停的，却收到一条"没做成"的红条（实测）。
            raise
        except Exception as e:  # noqa: BLE001
            # **不降级**：规划失败就是失败，抛上去让执行器把原因说清楚。
            # 用户明确要求过：报错时不要拿一份预置结果充数。
            detail = str(e) if isinstance(e, LLMError) else f"{type(e).__name__}: {e}"
            self.last_source = f"failed({type(e).__name__})"
            try:
                self.ctx.emit({
                    "type": "notice", "level": "err", "detail": detail,
                    "message": f"这一轮没能开始：模型调用失败（{detail[:200]}）",
                })
            except Exception:  # noqa: BLE001
                pass
            raise PlanFailed(detail) from e

    def _prepare_replan_steps(self, raw_steps, done: list[Step],
                              failed: Step,
                              existing: list[Step] | None = None) -> list[Step]:
        """重规划结果也走一遍清洗：工具名、id、依赖、并行标记。

        初始计划会经过 `_sanitize` + `fix_deps`，重规划以前**没有** —— 模型在
        重规划里编一个工具名，执行时才会 UNKNOWN_TOOL；编一个不存在的依赖，
        并行调度又会拿不到上游数据。这里补齐，规则与初始计划一致。
        """
        valid = self.visible_tool_names()
        # 保留名要覆盖**计划里现存的所有步骤**（含此前失败/跳过、不在 done 里的），
        # 否则模型按现场清单又用一次旧 id，就会出现两个 s4 互相覆盖。
        reserved = {s.id for s in (existing or done)} | {failed.id}
        out: list[Step] = []
        self.last_dropped = []
        for i, raw in enumerate(raw_steps or [], 1):
            try:
                st = Step.model_validate(raw)
            except Exception:  # noqa: BLE001 —— 一条坏步骤不该让整次重规划作废
                self.last_dropped.append(f"第 {i} 条新步骤无法解析，已跳过")
                continue
            if st.tool not in valid:
                self.last_dropped.append(
                    f"第 {i} 条新步骤使用了不可用工具 {st.tool!r}，已跳过")
                continue
            old = st.id.strip()
            if not old or old in reserved or any(x.id == old for x in out):
                new = f"r{i}"
                n = 2
                while new in reserved or any(x.id == new for x in out):
                    new = f"r{i}_{n}"
                    n += 1
                # 不建立 old→new 映射：old 要么指向已完成/失败步骤（引用应保留），
                # 要么已有同 id 的新步骤（引用应指第一条），都不能改指改名后的副本。
                st.id = new
            reserved.add(st.id)
            st.status = "pending"
            out.append(st)
        # 失败步骤没有结果可引用：模型重规划时可能偷懒把 source/from_step
        # 继续写成失败步骤的 id。不清掉的话新步骤会读到一份空结果（或永远等
        # 一个不会完成的依赖），最后只表现成“跑完了但内容不对”。这里显式
        # 移除引用 + 禁并行，并在 note 里写清楚，下一次重规划能看到原因。
        failed_id = str(getattr(failed, "id", "") or "").strip()
        if failed_id:
            for st in out:
                refs = _arg_refs(st.args)
                if failed_id not in refs and failed_id not in st.depends_on:
                    continue
                st.args = _drop_refs(st.args, {failed_id})
                st.depends_on = [d for d in st.depends_on if d != failed_id]
                st.parallel = False
                why = f"引用了失败步骤 {failed_id}，已移除该引用"
                st.note = f"{st.note}；{why}" if st.note else why
        # 把已完成步骤一起放进去算依赖：新步骤引用 s1/s2 是合法的，
        # 只拿新步骤单独 fix_deps 会把它们全当成"不存在的依赖"剔掉。
        # 重规划/复核补出来的报告/文档也要走同一套“引用真实结果”的兜底。
        combined = [*done, *out]
        wire = getattr(self, "_auto_wire_deliverables", None)
        if wire is not None:
            wire(combined)
        fix_deps(Plan(goal="", steps=combined), self.registry)
        return out

    def prepare_extra_steps(self, raw_steps, existing: list[Step],
                            anchor: Step | None = None) -> list[Step]:
        """对外入口：把"模型给的一批新步骤"清洗成能直接追加进计划的步骤。

        谁在用：
          · `Orchestrator._verify_phase` —— 复核阶段是**追加**计划（不是替换），
            要把**全部现存步骤**当保留名单传进 `existing`，否则补一个与"被跳过/
            失败"步骤同名的 id（如 s4）就会撞车：前端按 id 画卡片、data_store 按 id
            存表，两个 s4 会互相覆盖（2026-11-22 自查发现）。

        为什么包一层而不是让调用方直接用 `_prepare_replan_steps`：那是私有方法，
        签名一改调用方就静默拿到错误结果（同名 id 不再改名），而这种错在界面上
        只表现为"两张卡片串了"，很难往这里想。
        """
        if anchor is None:
            # `_prepare_replan_steps` 只用 anchor 的 id 当保留名，随便给一个不会撞的
            anchor = Step(id="__extra__", title="追加步骤", tool="", args={})
        return self._prepare_replan_steps(raw_steps, existing, anchor)

    def replan(self, task: str, done: list[Step], failed: Step,
               result: ToolResult, on_delta=None,
               board: str = "",
               existing: list[Step] | None = None) -> tuple[list[Step], str]:
        """修计划。`board`（可选）= 调用方压好的现场投影（见 `app/board.py`）。

        为什么要有这个参数：Orchestrator 里两侧不共享对话，交回去的必须是**现场**
        而不是全部摘要。老写法只列"已完成"的 id/标题，失败步、产物、表结构一概没有，
        而条数还没有上限。传了 `board` 就用它（自带上限与"已省略"标记），
        不传时行为与原来完全一致 —— classic 路径一行不用改。
        """
        if self.cfg.mock:
            return [], "规则模式：不重规划"
        done_txt = "\n".join(
            f"- {s.id} {s.title}（tool={s.tool}）" for s in done if s.status == "done"
        ) or "（无）"
        ctx_block = board.strip() or f"【已完成步骤】\n{done_txt}"
        contract = (self._task_contract_text(task)
                    + self._metric_contract_text(task)
                    + self._multi_dim_contract_text(task))
        user = (
            f"【用户任务】\n{task}\n\n"
            f"{ctx_block}\n\n"
            f"【出问题的步骤】\n{failed.id} {failed.title} tool={failed.tool} "
            f"args={json.dumps(failed.args, ensure_ascii=False)}\n"
            f"【返回】ok={result.ok} error_code={result.error_code} "
            f"error={result.error} warnings={result.warnings}\n"
            f"【该步骤的返回摘要】{result.summary}\n\n"
            f"{contract}"
            f"【数据环境】\n{env_text(self.env, self.data_files)}\n\n"
            f"【工具清单】\n{self.tool_spec()}\n\n"
            "请输出剩余步骤的 JSON。"
        )
        system = REPLAN_SYSTEM + self.registry.skill_prompt_text(task, compact=True)
        if _looks_like_ppt(task):
            system += "\n\n" + PPT_FIELD_HINT
            depth = _ppt_depth_hint(task)
            if depth:
                system += "\n\n" + depth
        # 重规划原来既没有超时也没有取消检查：一次挂住能拖到 SDK 的 900 秒。
        # 现在跟规划同一口径：PLAN_TIMEOUT=0（默认）= 不限时，靠流式回调里的
        # 取消检查兜底；设成正数就仍然按那个上限放弃。
        budget_s = float(getattr(self.cfg, "plan_timeout", 0) or 0)
        call = lambda: self.llm.chat_json(          # noqa: E731
            system, user, on_delta=self._guard_cancel(on_delta),
            max_tokens=self.cfg.plan_max_tokens, retries=1,
            timeout=budget_s if budget_s > 0 else 0,
        )
        raw = call_with_timeout(call, budget_s) if budget_s > 0 else call()
        if raw is TIMEOUT:
            return [], f"重规划超时：模型想了 {budget_s:.0f} 秒还没给出方案"
        steps = self._prepare_replan_steps(raw.get("steps", []), done, failed,
                                           existing=existing)
        reason = str(raw.get("reason", "调整剩余步骤"))
        if self.last_dropped:
            reason += "；" + "；".join(self.last_dropped[:3])
        return steps, reason

    def synthesize_web(self, task: str, notes: list[str], max_chars: int = 6000) -> str:
        """把本轮检索到的网页片段汇总成一段能直接读的回答。

        为什么需要这一步：Plan 是**执行前**就定好的，模型在写报告时还没看到搜索结果，
        让它凭空写等于鼓励编造。所以联网跑完之后单独做一次"基于资料作答"。
        """
        if self.cfg.mock or not notes:
            return ""
        buf: list[str] = []
        total = 0
        for i, n in enumerate(notes, 1):
            block = f"[{i}] {str(n).strip()[:1500]}"
            if total + len(block) > max_chars:
                break
            buf.append(block)
            total += len(block)
        user = (
            f"【用户问题】\n{task}\n\n"
            f"【检索资料】\n" + "\n\n".join(buf) + "\n\n"
            "请基于以上资料回答。"
        )
        try:
            # 900 只够三五百字，回答复杂问题会被硬切断。这类"基于资料的作答"
            # 正是长回答的主场，给到 2400（约 1500 字）比较合理。
            # 60 秒硬上限：用户点停止时不能在这个同步调用上无限等。
            raw = call_with_timeout(
                lambda: self.llm.chat(self._with_custom_prompt(WEB_SUMMARY_SYSTEM), user,
                                      max_tokens=2400),
                60.0)
            return "" if raw is TIMEOUT else (raw or "").strip()
        except Exception:
            return ""

    def summarize_run(self, task: str, briefs: list[str], max_chars: int = 4000,
                      sanity: str = "", llm: "LLM | None" = None) -> str:
        """任务没有文件产出时，把执行记录汇总成一段面向用户的收尾。

        `llm`：**换一把嗓子说话**（2026-11-22 多机器人）。Orchestrator 架构里
        收尾汇总是"执行侧的活"，传执行模型的实例进来即可；不传就用规划模型，
        与原行为完全一致 —— 老调用方一行不用改。
        收尾是"把已经算出来的数字串成话"，不是推理，用快模型不吃亏。
        （这个文件顶部没 import LLM 是刻意的轻依赖；注解走字符串，运行时不取。）

        这是"agent ≠ 报表生成器"的另一半：报告由任务决定出不出，
        但无论出不出，用户都该拿到一段能直接读的结论，而不是一句"任务完成"。

        **截断必须写在文本里**（2026-10-31 真实任务）：原来每条例子上限 300 字、
        超了就静默砍掉，`tool_list` 返回 5 个工具时模型只看到前 2 个，
        于是自信地回答"其余 3 个在记录里没有列出" —— 用户会以为是工具坏了。
        现在超长会留一句"…（已截断）"，模型就知道"还有内容，别下结论"。
        """
        if self.cfg.mock or not briefs:
            return ""
        per = 800
        rows: list[str] = []
        for b in briefs:
            t = str(b).strip()
            if not t:
                continue
            rows.append(t if len(t) <= per else t[:per].rstrip() + "…（原文过长，此处已截断）")
        buf: list[str] = []
        total = 0
        for r in rows:
            if total + len(r) > max_chars:
                buf.append(f"（后面还有 {len(rows) - len(buf)} 步没放进来，别替它们下结论）")
                break
            buf.append("- " + r)
            total += len(r)
        user = (
            f"【用户任务】\n{task}\n\n"
            f"【执行记录】\n" + "\n".join(buf) + "\n\n"
        )
        if sanity:
            # 自检存疑必须进回答：不告诉模型，它就会照常写"任务完成"，
            # 而用户看到卡片上的警告会以为模型在装傻。
            user += ("【自检结果】（warn 项必须在回答里点明，说明可能受影响的结论；"
                     "ok 项不用提）\n" + sanity + "\n\n")
        user += "请写面向用户的收尾总结。"
        try:
            caller = llm or self.llm
            raw = call_with_timeout(
                lambda: caller.chat(self._with_custom_prompt(RUN_SUMMARY_SYSTEM), user,
                                    max_tokens=900, thinking=False),
                60.0)
            return "" if raw is TIMEOUT else (raw or "").strip()
        except Exception:
            return ""

    # ---------- 内部 ----------
    @staticmethod
    def _numeric_claim(text: str) -> bool:
        """正文里是否写了“还没算出来的数字结论”。

        不是见数字就拦（2026、Top 10 这类常量很常见），而是
        “数字 + 结论词”同时出现才算。用于自动补 conclusion_from/from_step。
        """
        t = str(text or "")
        if not re.search(r"\d[\d,]*(?:\.\d+)?", t):
            return False
        return any(k in t for k in (
            "最高", "最低", "合计", "总计", "金额", "销售额", "销量", "均价",
            "平均", "增长", "占比", "排名", "利润", "成本", "单价", "第一",
        ))

    def _known_columns(self, task: str = "") -> list[str]:
        """数据环境里非空表的列名（空表/坏表不参与缺列判断）。

        任务点名了具体文件时只看那个文件：多文件挂载下不能拿会员表的列
        去满足销售表的任务。
        """
        low = "".join(str(task or "").lower().split())
        selected: set[str] = set()
        if low:
            for f in self.data_files or []:
                name = str(f).replace("\\", "/")
                base = name.rsplit("/", 1)[-1]
                if name.lower() in low or (base and base.lower() in low):
                    selected.add(name)
        cols: list[str] = []
        for e in self.env or []:
            if e.get("rows") == 0:
                continue
            path = str(e.get("path") or "").replace("\\", "/")
            if selected and path not in selected:
                continue
            for c in e.get("columns") or []:
                name = str(c.get("name") or "") if isinstance(c, dict) else str(c)
                if name and name not in cols:
                    cols.append(name)
        return cols

    def _missing_files(self, task: str) -> list[str]:
        """任务显式点名 dataN/ 下、但当前读区里不存在的文件。"""
        text = str(task or "")
        paths = re.findall(
            r"(?:data\d*/)[^\s，。；,;）)\]]+\.[A-Za-z0-9]{1,8}", text)
        if not paths:
            return []
        known = {str(x).replace("\\", "/") for x in (self.data_files or [])}
        known_names = {x.rsplit("/", 1)[-1] for x in known}
        out: list[str] = []
        for raw in paths:
            p = raw.replace("\\", "/")
            if p in known or p.rsplit("/", 1)[-1] in known_names:
                continue
            # 文件名清单只展示前 60 个；存在性必须按沙箱真实判断，
            # 否则第 61 个文件会被误报“没找到”。
            try:
                self.ctx.sandbox.resolve(p, must_exist=True)
                continue
            except Exception:  # noqa: BLE001
                pass
            if p not in out:
                out.append(p)
        return out

    def _missing_columns(self, task: str) -> list[str]:
        """任务点名、但数据环境里没有的列名（引号词 + “按 X 汇总”里的 X）。"""
        cols = set(self._known_columns(task))
        if not cols:
            return []
        # 只有任务明确在说“列/字段/维度”时，引号里的短词才可能是列名；
        # 否则“分析「华东」”里的华东是值，不是列。
        quoted = (re.findall(r"[「『\"“]([^」』\"”]{2,4})[」』\"”]", task or "")
                  if re.search(r"列|字段|维度", task or "") else [])
        named: list[str] = []
        for m in re.finditer(
                r"(?:按|每个|各个|分)\s*([\u4e00-\u9fffA-Za-z0-9_]{2,12}?)\s*"
                r"(?:汇总|统计|分组|拆分|分析|对比)", task or ""):
            for part in re.split(r"和|与|、|及", m.group(1)):
                part = part.strip()
                if 2 <= len(part) <= 4:
                    named.append(part)
        stop = {"报告", "文档", "表格", "文件", "数据", "结论", "分析", "汇总",
                "图表", "最高", "最低", "排名", "网页", "结果", "明细",
                "合计", "均值", "中位数", "统计", "分组", "对比", "占比"}
        return [q for q in dict.fromkeys([*quoted, *named])
                if q not in cols and q not in stop]

    def _multi_dim_contract_text(self, task: str) -> str:
        """“按 A 和 B 汇总，同时要最高 A/最高 B”时，默认分别汇总。"""
        t = str(task or "")
        if ("最高" in t and "汇总" in t
                and re.search(r"按[^，。；]{0,12}(和|与|、)[^，。；]{0,12}汇总", t)):
            return (
                "【汇总口径提醒】任务同时要按两个维度汇总和各自最高项：报告结论分别"
                "按两个维度各 aggregate 一次；Excel/表格明细用一次 aggregate、"
                "`group_by:[A,B]` 生成交叉明细，交给 export_table 导成**一个**文件。"
                "不要在“交叉表还是分别汇总 / 一张表还是两张表”上反复权衡。\n\n"
            )
        return ""

    def _metric_contract_text(self, task: str) -> str:
        """常见“平均单笔/客单价”口径：直接给默认，避免模型在规划阶段反复权衡。"""
        t = str(task or "")
        if any(k in t for k in ("平均单笔", "客单价")):
            return (
                "【口径提醒】“平均单笔销售额 / 客单价”默认按每行一笔，直接对 `销售额` "
                "取 `mean`；把“平均单笔销售额=按行对销售额取均值”写进 assumptions。"
                "不要为“除以销量/订单数”反复推演，也不要为此加 profile/read_table 试探。\n\n"
            )
        if "平均单价" in t:
            return (
                "【口径提醒】“平均单价”直接对 `单价` 列取 `mean`，写进 assumptions；"
                "不要反复推演口径。\n\n"
            )
        return ""

    def _task_contract_text(self, task: str) -> str:
        """任务点名了数据里没有的短列名时，给规划器一条明确的契约提醒。

        例：用户说「按渠道汇总」，但数据只有 区域/品类/日期 —— 模型容易静默换成
        区域，既不问也不声明。这里只在**带引号的 2~4 字短词**上做检查，避免把
        “报告/文档/平均单笔销售额”这类普通短语误判成列名。
        """
        missing = self._missing_columns(task)
        if not missing:
            return ""
        return (
            "【契约提醒】任务点名了「" + "、".join(missing) + "」，但【数据环境】里没有"
            "这个列/维度。缺列在规划前就能确认：直接 `kind=chat` 问用户，"
            "不要先排 profile/read_table 再等结果决定；用户明确给了替代列时，"
            "才在 assumptions 里写明“用 X 列替代”。\n\n"
        )

    def _auto_wire_deliverables(self, steps: list[Step]) -> None:
        """给报告/文档/写文件补上“真实结果引用”。

        为什么在 sanitize 里做：规划时模型不知道数字，最容易在
        “conclusion 留空 / 写死数字 / 改用别的导出工具”之间反复推演。
        这里用结构事实兜底：前面已有 aggregate/contrast，就把它们的 id 填进
        conclusion_from / from_step；模型即使忘了写，也不会把数字编出来。
        """
        prior: list[str] = []
        for s in steps:
            args = dict(s.args or {})
            tool = str(s.tool or "")
            if tool in ("aggregate", "contrast"):
                # 只排除失败/跳过的聚合结果；初始计划里聚合步骤还是 pending，
                # 但它是之前要执行的步骤，接线是合法的。
                if str(getattr(s, "status", "") or "") not in ("failed", "skipped"):
                    prior.append(s.id)
                continue
            if str(getattr(s, "status", "") or "") not in ("", "pending"):
                # 已执行过的步骤参数不能再改：断点/界面显示会与实际执行不一致。
                continue
            if not prior:
                continue
            if tool == "render_report":
                if not args.get("conclusion_from"):
                    con = str(args.get("conclusion") or "")
                    tables = args.get("tables")
                    want = (not con.strip()) or self._numeric_claim(con)
                    if want:
                        use = [str(x) for x in tables] if isinstance(tables, list) and tables \
                            else prior[-3:]
                        args["conclusion_from"] = list(dict.fromkeys(use))
                        s.note = (s.note + "；" if s.note else "") + \
                            "自动引用步骤真实结果生成结论"
            elif tool in ("export_document", "write_file"):
                if not args.get("from_step"):
                    content = str(args.get("content") or "")
                    want = (not content.strip()) or self._numeric_claim(content)
                    if want:
                        args["from_step"] = ",".join(prior[-3:])
                        s.note = (s.note + "；" if s.note else "") + \
                            "自动引用步骤真实结果生成正文"
            elif tool == "create_pptx":
                # 数据类 PPT 模型经常只写标题/观点，忘了把 aggregate 接进来；
                # 结果产出一份“没有数字”的空壳。前面已有聚合结果时自动补 tables。
                if (not args.get("tables") and not args.get("from_step")
                        and not args.get("slides") and not args.get("spec")):
                    args["tables"] = prior[-3:]
                    s.note = (s.note + "；" if s.note else "") + \
                        "自动引用聚合结果生成 KPI/图表页"
            s.args = args

    def _sanitize(self, plan: Plan) -> Plan:
        """模型偶尔会给出越界的 step id 或不存在的工具，这里统一兜住。"""
        valid_tools = self.visible_tool_names()
        seen: set[str] = set()
        cleaned: list[Step] = []
        dropped: list[str] = []
        for i, s in enumerate(plan.steps, 1):
            sid = s.id.strip() or f"s{i}"
            while sid in seen:
                sid = f"{sid}_{i}"
            seen.add(sid)
            s.id = sid
            if s.tool not in valid_tools:
                dropped.append(f"{sid}:{s.tool}")
                continue
            s.status = "pending"
            cleaned.append(s)
        plan.steps = cleaned
        if dropped:
            # 不再静默少一步：把被丢弃的工具名写进 assumptions，收尾时告诉用户。
            plan.assumptions.append(
                "已跳过无法识别的工具：" + "、".join(dict.fromkeys(dropped))[:120])
        if not plan.steps:
            raise ValueError("模型给出的工具全部不存在")
        self._auto_wire_deliverables(plan.steps)
        fix_deps(plan, self.registry)
        # 【已删除】这里原来会强行追加一步 render_report —— 那是把 agent 当报表生成器用。
        # 是否出报告由模型按任务判断；没有文件产出时执行器会汇总结果作答。
        return plan

    def _mock_plan(self, task: str) -> Plan:
        """离线规则规划器：看数据决定分组列和指标列，产出与 LLM 同构的 Plan。"""
        if _looks_like_chat(task):
            # 离线模式也不能把"你好"变成报表
            return Plan(
                goal="闲聊",
                steps=[],
                kind="chat",
                reply="你好，我是 LAser。把表格放进 workspace/data，或者直接告诉我要做什么，"
                      "我来拆步骤完成。",
            )
        if not self.env:
            # 没有本地数据 ≠ 不能干活：能在网上查就去查，否则把可选路径说清楚
            if _looks_like_web_query(task):
                # 规则模式拿不到"搜索词改写"能力，但至少把口语前缀剥掉，
                # 否则会拿"联网查一下 今天汇率"整句去搜，结果全是垃圾
                q = re.sub(
                    r"^\s*(帮我|请|麻烦)?\s*(联网|上网|网上)?\s*(查一下|查查|查|搜一下|搜搜|搜索|找一下)\s*[:：,，]?\s*",
                    "", task,
                ).strip() or task
                return Plan(
                    goal=f"联网查：{q}",
                    steps=[
                        Step(
                            id="s1",
                            title=f"联网搜索：{q[:24]}",
                            tool="web_search",
                            args={"query": q[:120], "max_results": 5},
                        )
                    ],
                )
            return Plan(
                goal="缺少数据",
                steps=[],
                kind="chat",
                reply="workspace/data 里还没有数据文件。三个办法都行：\n"
                      "1. 把 csv / xlsx 放进工作区的 data 目录，我来分析出报告；\n"
                      "2. 让我联网去查 —— 说一句「联网查一下 …」；\n"
                      "3. 直接问别的，知识类问题我也能答。",
            )

        target = self.env[0]
        cols = target["columns"]
        text_cols = [c for c in cols if "values" in c]
        num_cols = [c for c in cols if "sample" in c]

        def mentioned(c: dict) -> bool:
            """规则模式也读一下任务文本：列名或取值被提到就优先用。"""
            if c["name"] in task:
                return True
            return any(v in task for v in c.get("values", []) if len(v) >= 2)

        pick = [c for c in text_cols if mentioned(c)]
        pool = pick or sorted(text_cols, key=lambda x: x["unique"])
        group = None
        for c in pool:
            if 2 <= c["unique"] <= 20:
                group = c
                break
        if group is None and text_cols:
            group = text_cols[0]

        metric = None
        prefer = ("销量", "金额", "收入", "消费", "销售", "amount", "sales", "revenue", "qty")
        for key in prefer:
            for c in num_cols:
                if key.lower() in c["name"].lower():
                    metric = c
                    break
            if metric:
                break
        if metric is None and num_cols:
            metric = num_cols[0]

        gname = group["name"] if group else None
        mname = metric["name"] if metric else None
        chart_type = "pie" if group and group["unique"] <= 4 else "bar"

        steps = [
            Step(id="s1", title=f"读取数据文件 {target['path']}", tool="read_table",
                 args={"path": target["path"]}),
            # s2 与 s3 都只读 s1 的结果、彼此不关心对方 —— 天然的并行对，
            # 离线演示（MOCK_LLM=1）时能看到两个从 AI 同时开跑。
            Step(id="s2", title="检查数据质量与可用字段", tool="profile_data",
                 args={"source": "s1"}, depends_on=["s1"], parallel=True),
        ]
        if gname and mname:
            steps.append(
                Step(id="s3", title=f"按{gname}汇总{mname}", tool="aggregate",
                     args={"source": "s1", "group_by": [gname], "metric": mname,
                           "agg": "sum", "top": 10},
                     depends_on=["s1"], parallel=True)
            )
            steps.append(
                Step(id="s4", title=f"绘制{mname}分布图", tool="make_chart",
                     args={"source": "s3", "chart_type": chart_type,
                           "x": gname, "y": "value", "title": f"各{gname}的{mname}对比"},
                     depends_on=["s3"])
            )
        steps.append(
            Step(
                id="s5",
                title="生成分析报告",
                tool="render_report",
                args={
                    "title": f"{gname or '数据'}维度分析报告" if gname else "数据分析报告",
                    "summary": f"本次分析基于 {target['path']}，共 {target['rows']} 条记录，"
                    f"按 {gname} 汇总 {mname}。" if gname and mname else
                    f"本次分析基于 {target['path']}，共 {target['rows']} 条记录。",
                    "charts": ["s4"] if gname and mname else [],
                    "tables": ["s3"] if gname and mname else [],
                    "table_title": f"{gname}汇总" if gname else "数据概览",
                    "conclusion": "以上结果由工具直接计算得出，可结合业务背景判断异常值。",
                },
                depends_on=["s4"] if gname and mname else ["s2"],
            )
        )
        return Plan(goal=task, steps=steps)
