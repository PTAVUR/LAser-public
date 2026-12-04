"""修错助手：出问题时，用**另一套模型**帮你读报错、给方案。

## 为什么要单独一套模型

主模型在跑任务，报错恰恰说明主链路（网络 / Key / 参数 / 解析）有问题。
拿同一套配置去解释同一个故障，很容易变成"用坏掉的工具修自己" ——
所以这里有独立的地址、Key、模型，默认指向 OpenCode Zen 的免费模型。

## 三条边界（写进提示词，也在代码层面兜底）

1. **只谈 bug 与报错**。写代码、查资料、闲聊一律拉回，回一句固定话术就走。
2. **只给方案，不动手**。本模块没有任何工具、没有文件写入、没有执行能力 ——
   它能做的只有"说话"。提示词里也写明不许假装执行。
3. **它始终"读过"这个程序**。每次请求都带一份由源码**现算**的摘要
   （文件职责 + 关键函数签名 + 与本次报错相关的片段）。不依赖模型记住上下文：
   换模型、换会话、隔一天再来，摘要都还在。

## 为什么不把整个代码库塞进去

`app/` 加界面一共两万多行，塞满会挤掉真正相关的部分，又贵又慢。
所以分两层：**固定摘要**（谁负责什么，约 3~4 千字）+ **按报错检索的片段**
（命中的文件取窗口，约 6 千字）。修错这件事，定位靠结构、判断靠片段。
"""
from __future__ import annotations

import ast
import random
import re
import threading
import time
from pathlib import Path
from typing import Any

# 默认模型来自 config.FREE_FIX_BASE / FREE_FIX_MODEL（智谱 GLM-4.7-Flash，长期免费）。
# 这里保留两个别名，方便界面文案与旧调用点引用。
from .config import FREE_FIX_BASE, FREE_FIX_MODEL  # noqa: E402

DEFAULT_BASE_URL = FREE_FIX_BASE
DEFAULT_MODEL = FREE_FIX_MODEL

# 摘要 / 片段 / 历史 的字数上限：留足余量给模型，又别把上下文撑爆。
# 4200 → 4800（2026-11-01）：app/ 下又多了 models.py / api/models.py 两个文件，
# 4200 的量会把「工具实现在 app/tools/」那段整个挤掉。多 600 字 ≈ 150 token，
# 换来的是"报错点名 chart.py 时摘要里真有这一行"。
# 4800 → 5300（2026-11-01 晚）：加了 app/voice.py（朗读），4800 又一次把
# tools/skills/scripts 三段挤没了 —— 定位信息的价值远大于这 120 token。
# 5300 → 5700（2026-11-01 深夜）：加了 app/scheduler.py（定时任务）+ api/schedules.py，
# 5300 又一次把「app/tools/」和「skills/」挤没了 —— 就是上面那条一直提醒的事。
# 5700 → 6100（2026-11-02）：加了 app/context_window.py（窗口解析）和
# app/compaction.py（会话压缩）—— 又一次把「app/tools/」挤掉了。
# 再加新模块时先看这条：**「app/tools/」和「skills/」必须还在**。
_DIGEST_LIMIT = 7900
# 这两行是"报错点名某文件"时的定位依据，**永远不能被预算挤掉**。
# 以前按"先到先得"裁剪，每加一个模块就可能把 `app/tools/` 挤出去 ——
# 2026-11-01、11-02、11-17、11-18 各踩一次（每次都是靠自测才发现摘要里没工具实现了）。
# 现在先给它们预留下空间，剩下的行再抢预算。
_DIGEST_MUST = ("- app/tools/", "- skills/")
_SNIPPET_LIMIT = 6000
_HISTORY_KEEP = 8          # 只带最近 8 条，再往前对定位故障没用

_DIGEST_CACHE: dict[str, str] = {}
_LOCK = threading.Lock()

# 免费档只给 **1 个并发**：同时发两个必被拒（错误码 1302）。
# 单用户桌面程序没必要排队等待，直接挡住第二个、并说清楚 —— 比让它卡 90 秒友好。
_ASK_LOCK = threading.Lock()

# 被限流/过载时的退避秒数（1302 限流、1305 过载都用这套）
_RATE_BACKOFF = (1.5, 3.5, 7.0)

# 不回答时的固定话术。写死在代码里，不花 token 也不给模型自由发挥的机会。
OFF_TOPIC_REPLY = (
    "我只负责这次的报错和 bug：把错误信息、复现步骤、或者你觉得不对的现象贴给我，我直接给方案。\n"
    "其它的事（写功能、查资料、改代码）请回到主对话里做 —— 我这边只看不动手。"
)


def _root() -> Path:
    """源码根目录。打包后优先找BASE_DIR（用户那份），其次 _MEIPASS（包内）。"""
    from .config import BASE_DIR, RESOURCE_DIR

    # 优先挑"真的有 .py 源码"的那个根：打包版 BASE_DIR 下没有 app/，
    # 但如果用 LASER_FIX_SRC=1 带了源码，源码在 RESOURCE_DIR 里。
    for base in (BASE_DIR, RESOURCE_DIR):
        if (base / "app" / "llm.py").is_file() or (base / "app").is_dir() and any(
                (base / "app").glob("*.py")):
            return base
    for base in (BASE_DIR, RESOURCE_DIR):
        if (base / "app").is_dir():
            return base
    return BASE_DIR


# ───────────────────────── 程序自述（"记忆"） ─────────────────────────

def _py_outline(path: Path) -> list[str]:
    """一个 .py 文件：模块首行说明 + 顶层函数/类名。"""
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines: list[str] = []
    try:
        tree = ast.parse(src)
        doc = (ast.get_docstring(tree) or "").strip().splitlines()
        if doc:
            lines.append("    " + doc[0].strip()[:90])
        names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        names = [n for n in names if not n.startswith("_")]
        if names:
            lines.append("    符号：" + "、".join(names[:14]) + ("…" if len(names) > 14 else ""))
    except SyntaxError:
        lines.append("    （这个文件解析失败，可能正在被编辑）")
    return lines


def _toolbox_lines(root: Path) -> str:
    """工具箱现状：修错助手得先知道"这是助手自己造的工具"，才提得出对口建议。

    读不到（打包版没有 skills/、或者还没造过）就明说 —— 空白会让人以为摘要不全。
    """
    from types import SimpleNamespace

    from . import toolsmith

    try:
        items = toolsmith.list_tools(SimpleNamespace(skills_root=root / "skills"))
    except Exception:  # noqa: BLE001  摘要不该因为这里失败整段没有
        return "现有工具：读不到（skills/ 不在这个根目录下）。"
    if not items:
        return "现有工具：（还没有 —— 第一个工具是在用户同意之后才写进来的）"
    bits = [f"{x['name']}（{x['summary'] or '没写用途'}，用过 {x['runs']} 次）" for x in items[:12]]
    return "现有工具：" + "；".join(bits) + ("…" if len(items) > 12 else "")


def _splice_toolbox(text: str, root: Path) -> str:
    """把"现在有哪些工具"接到摘要里，**每次调用现拼**。

    为什么不做进缓存：工具箱是运行期一直在变的（用户随时可能让助手造一个），
    缓存下来就成了"造了新工具，修错助手还以为工具箱是空的"。
    接在 `## 文件职责` 前面，紧跟着工具箱那段规则读，不割裂。
    """
    line = _toolbox_lines(root)
    lines = text.splitlines()
    # 打包版那条 `现有工具：…` 是**打包时**写进 fix_digest.txt 的，早就过时了 ——
    # 优先"就地替换"它，别在旁边再插一条，否则摘要里会并排出现新旧两份工具清单。
    for i, ln in enumerate(lines):
        if ln.startswith("现有工具："):
            lines[i] = line
            return "\n".join(lines)
    marker = "## 文件职责"
    if marker in text:
        return text.replace(marker, line + "\n\n" + marker, 1)
    return text.rstrip() + "\n" + line


def build_digest(root: Path | None = None) -> str:
    """生成"这个程序长什么样"的固定摘要。结果按根目录缓存一次。

    内容刻意压到 4 千字以内：**结构**用于定位，细节交给片段检索。

    **打包版要特别注意**：exe 里只有编译后的字节码，没有 `.py` 源文件，
    现扫会一个文件都扫不到。所以打包时用 `scripts/` 里同一套逻辑生成
    `fix_digest.txt` 塞进包内，这里扫不到源码就退回它（见文件末尾的 fallback）。
    """
    root = root or _root()
    key = str(root)
    with _LOCK:
        cached = _DIGEST_CACHE.get(key)
    if cached:
        return _splice_toolbox(cached, root)

    out: list[str] = [
        "## 程序概况",
        "LAser：本地桌面版 AI 助手。Python 后端（FastAPI + uvicorn）+ 单文件前端（web/index.html），"
        "由 pywebview 套成原生窗口（Windows 走 Edge WebView2）。"
        "主流程：用户一句话 → 规划器拆步骤(JSON) → 执行器按步骤调工具 → 汇总成回答或产物。"
        "配置与数据都在 exe 旁边：.env（Key/地址/模型）、workspace/（data 只读、output 可写）、laser.log。",
        "",
        "## 关键约定（改代码时不能破的）",
        "- 模型返回的 JSON 一律走 llm.parse_json 容错，不要直接 json.loads。",
        "- 工具参数用 pydantic 模型校验，错误码（如 ROUTE_MISSING / WRITE_DENIED）是给模型看的。",
        "- 技能在 skills/<id>/ 下，prompt.md 是规则、tools/*.py 导出 TOOLS；停用的技能工具与提示词一起撤掉。",
        "- 前端只有一个 web/index.html：样式、DOM、脚本都在里面，改界面要连 scripts/selftest.py 的断言一起改。",
        "- .env 与 workspace/ 永不进包；Key 有 OPENAI_API_KEY（自己的）与 FALLBACK_API_KEY（随包备用）。",
        "",
        "## 工具箱（skills/tools/）",
        "助手能按用户要求现写小工具来补上缺的能力，每个工具一个子目录："
        "skills/tools/<名字>/{skill.json, prompt.md, tool.py}，入口是 def run(args, ctx)。"
        "落盘前会过静态检查（不许 subprocess / socket / ctypes / winreg / eval，必须有 run），"
        "运行时 open() 被换成『只能往成品目录写』的版本。"
        "**这类工具报错时，报错文本里带 File \"...tool.py\", line N，第一现场就是那个文件**，"
        "改它就行 —— 不要去改 app/ 里的框架代码，也不要把整个工具箱当成坏掉的东西。",
        "",
        "## 文件职责",
    ]

    app_dir = root / "app"
    if app_dir.is_dir():
        for py in sorted(app_dir.glob("*.py")):
            if py.name == "sealed.py":
                continue                      # 里面是凭据，不进摘要、不进片段
            out.append(f"- app/{py.name}")
            out.extend(_py_outline(py))

    # 工具实现都在 app/tools/ 里，**必须点名**：打包版没有源码、片段检索是空的，
    # 助手只能靠这份摘要定位。不写这一行，它会以为"出图/聚合"是 app/ 顶层的函数，
    # 于是把文件名猜错（2026-11-01 实测：报错点名 chart.py，摘要里却没有它）。
    tools_dir = root / "app" / "tools"
    if tools_dir.is_dir():
        _TOOL_ROLES = {
            "fs.py": "读写文件与表格、列目录",
            "stats.py": "聚合、透视、数据画像",
            "chart.py": "绘制 SVG 图：柱/折线/饼/条形，自绘、无图表库",
            "report.py": "渲染 HTML 报告，嵌图嵌表",
            "export.py": "导出 Excel / Word / PDF",
            "web.py": "联网检索与抓取网页",
            "spawn.py": "把子任务交给从 AI，工具名 spawn_task",
            "_columns.py": "列名映射，内部名 value → 人话表头",
        }
        lines = [
            f"{p.name}（{_TOOL_ROLES.get(p.name, '工具实现')}）"
            for p in sorted(tools_dir.glob("*.py"))
            if p.name != "__init__.py"
        ]
        if lines:
            out.append("- app/tools/：" + "、".join(lines))

    web = root / "web" / "index.html"
    if web.is_file():
        try:
            html = web.read_text(encoding="utf-8", errors="replace")
            fns = re.findall(r"^function\s+([A-Za-z_]\w*)", html, re.M)
            ids = len(re.findall(r'\bid="[A-Za-z0-9_-]+"', html))
            out.append(f"- web/index.html（单文件界面，约 {len(html) // 1024} KB，{ids} 个 id）")
            if fns:
                out.append("    主要函数：" + "、".join(fns[:18]) + ("…" if len(fns) > 18 else ""))
        except OSError:
            pass

    sk = root / "skills"
    if sk.is_dir():
        names = [p.name for p in sorted(sk.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))]
        if names:
            out.append("- skills/：" + "、".join(names) + "（每个目录一个能力，含 prompt.md 与 tools/）")

    scripts = root / "scripts"
    if scripts.is_dir():
        names = sorted(p.stem for p in scripts.glob("*.py"))
        if names:
            out.append("- scripts/：" + "、".join(names) + "（selftest.py 是自测，make_release/make_dev_kit 是打包）")

    req = root / "requirements.txt"
    if req.is_file():
        try:
            pkgs = [ln.split(">")[0].split("=")[0].strip()
                    for ln in req.read_text(encoding="utf-8").splitlines()
                    if ln.strip() and not ln.strip().startswith("#")]
            out.append("- 依赖：" + "、".join(pkgs[:14]))
        except OSError:
            pass

    # 按**行**截断，不是按字符。`[:LIMIT]` 会切在任意位置，留下一句残话；
    # 而残话往往正好是"工具实现在 app/tools/：_columns.py（列名映射…"这种最要紧的
    # 定位信息 —— 半句比没有更误导（2026-11-01：加了 app/models.py 之后，
    # 整段 tools 说明被切掉，chart.py 从摘要里消失了）。
    # 先给"必须保留"的行扣出预算，其余按顺序抢剩下的。
    # 跳过放不下的行而**不是 break**：`out` 是按"源码文件 → 工具实现 → skills/scripts"
    # 的顺序拼的，一 break 就把后面最关键的定位信息整段丢掉。
    must_chars = sum(len(x) + 1 for x in out if x.startswith(_DIGEST_MUST))
    budget = max(0, _DIGEST_LIMIT - must_chars)
    lines: list[str] = []
    used = 0
    for line in out:
        if line.startswith(_DIGEST_MUST) or used + len(line) + 1 <= budget:
            lines.append(line)
            used += len(line) + 1
    text = "\n".join(lines)
    if text.count("- app/") < 5:                 # 扫不到源码（打包版）→ 用快照
        packed = _packed_digest()
        if packed:
            text = packed[:_DIGEST_LIMIT]
    with _LOCK:
        _DIGEST_CACHE[key] = text
    return _splice_toolbox(text, root)


def _packed_digest() -> str:
    """读打包时生成的摘要快照（`fix_digest.txt`，放在包的根目录）。"""
    from .config import BASE_DIR, RESOURCE_DIR

    for base in (RESOURCE_DIR, BASE_DIR):
        f = base / "fix_digest.txt"
        if f.is_file():
            try:
                return f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return ""


# ───────────────────────── 按报错找相关代码 ─────────────────────────

# 从 traceback 里认出"点名了哪个文件"
_FILE_HINT = re.compile(r"([A-Za-z0-9_]+\.[a-z]{1,4})", re.I)
_FILE_LINE = re.compile(r'File "([^"]+)", line (\d+)')

_STOP = {
    "error", "exception", "traceback", "the", "and", "for", "with", "this", "that",
    "错误", "失败", "问题", "可以", "怎么", "什么", "为什么", "这个", "那个",
}


def _tokens(text: str) -> list[str]:
    """从报错里挑出"像文件名/函数名/错误码"的片段。

    不做什么花哨的分词：报错里真正有用的是 `app/planner.py`、`SSLError`、
    `ROUTE_MISSING`、`read_table` 这种**带下划线、点、大写驼峰**的东西。
    """
    raw = re.findall(r"[A-Za-z_][A-Za-z0-9_.]{2,}|[\u4e00-\u9fa5]{2,8}", text or "")
    out: list[str] = []
    for tok in raw:
        low = tok.lower()
        if low in _STOP or len(tok) < 3:
            continue
        out.append(tok)
    # 去重但保留顺序，最多 40 个（再多就等于没有重点）
    seen: set[str] = set()
    uniq = []
    for t in out:
        if t.lower() not in seen:
            seen.add(t.lower())
            uniq.append(t)
    return uniq[:40]


def _windows(text: str, token: str, span: int = 12, cap: int = 30) -> list[tuple[int, int]]:
    """token 在文件里出现的位置，每处取上下 span 行，合并重叠区间。"""
    lines = text.splitlines()
    hits: list[tuple[int, int]] = []
    low_token = token.lower()
    for i, line in enumerate(lines):
        if low_token in line.lower():
            hits.append((max(0, i - span), min(len(lines), i + span + 1)))
            if len(hits) >= 3:
                break
    merged: list[tuple[int, int]] = []
    for s, e in sorted(hits):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged[:cap]


def pick_snippets(error_text: str, root: Path | None = None, limit: int = _SNIPPET_LIMIT) -> str:
    """在 app/*.py 与 web/index.html 里找与报错相关的片段，带行号返回。"""
    root = root or _root()
    toks = _tokens(error_text)
    if not toks:
        return ""

    cands: list[Path] = []
    app_dir = root / "app"
    if app_dir.is_dir():
        # **递归**扫 app/：工具实现都在 app/tools/*.py 里，
        # 只 glob 顶层的话，"make_chart 出错了"这种报错根本翻不到 chart.py，
        # 助手只能拿着 index.html 的 CSS 去猜（实测踩到：报错点名 app/tools/chart.py:114，
        # 贴上来的第一段却是界面样式表）。sealed.py 里封着 Key，继续排除。
        for p in sorted(app_dir.rglob("*.py")):
            if "__pycache__" in p.parts or p.name == "sealed.py":
                continue
            cands.append(p)
    web = root / "web" / "index.html"
    if web.is_file():
        cands.append(web)
    # 技能里的工具（尤其**工具箱里现写的那种** `skills/tools/<名字>/tool.py`）：
    # 报错经常就落在这些文件里。不带上它们，修错助手只能看到"工具执行失败"几个字，
    # 然后去猜 app/ 里哪个文件有问题 —— 猜错比不答更糟。
    skills_dir = root / "skills"
    if skills_dir.is_dir():
        for p in sorted(skills_dir.rglob("*.py")):
            if ".trash" in p.parts or "__pycache__" in p.parts:
                continue
            cands.append(p)

    # 报错里点名了某个文件（`File "app/llm.py", line 214`）—— 那就是第一现场，
    # 直接把它顶到最前面。不给这个加权的话，通用词（proxy/error）在
    # 界面那个大文件里出现几百次，会把真正出错的文件挤掉（实测踩到）。
    named = {v.lower() for v in _FILE_HINT.findall(error_text or "")}
    # traceback 里最值钱的两样东西：哪个文件、第几行。行号能直接定位到出错那条语句，
    # 比"这个文件里所有提到 client 的地方"准得多。
    hit_lines: dict[str, list[int]] = {}
    for fname, lineno in _FILE_LINE.findall(error_text or ""):
        hit_lines.setdefault(Path(fname).name.lower(), []).append(int(lineno))

    # (点名 1/0, 分数, 路径, 正文)。**点名优先**：光靠加分挡不住界面那个大文件 ——
    # 它里 `error`/`proxy` 这类词出现几百次，分数能压过 app/llm.py（实测踩到：
    # 报错点名 llm.py，贴出来的第一段却是 index.html）。所以排序先看点名。
    scored: list[tuple[int, int, Path, str]] = []
    for path in cands:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        low = text.lower()
        # 越长的 token 越有辨识度：`ProxyError` 比 `error` 值钱
        score = sum(low.count(t.lower()) * (1 + min(len(t), 20) / 8) for t in toks)
        # 点名分两档：**整条相对路径**出现在报错里（就是这份文件出的错）> 只对上了文件名。
        # 只按文件名认的话会翻车：生成的工具全叫 tool.py，`skills/tools/merge_tables/tool.py`
        # 和出错的 `boom_tool/tool.py` 文件名一模一样，谁字数多谁分数高（实测就是这么翻的）。
        try:
            rel = path.relative_to(root).as_posix().lower()
        except ValueError:
            rel = path.name.lower()
        err_low = (error_text or "").replace("\\", "/").lower()
        exact = rel in err_low
        hit = exact or path.name.lower() in named or str(path.name).lower() in err_low
        if hit:
            score += 400
        if score >= 8:                      # 只蹭到一两个通用词的文件不值得贴
            scored.append((2 if exact else (1 if hit else 0), int(score), path, text))

    scored.sort(key=lambda x: (-x[0], -x[1]))
    parts: list[str] = []
    used = 0
    for _hit, score, path, text in scored[:3]:
        lines = text.splitlines()
        chunks: list[tuple[int, int]] = []
        # 先放"报错点名的那几行"，再按关键词补窗口
        for lineno in hit_lines.get(path.name.lower(), [])[:2]:
            lo = max(0, lineno - 12)
            chunks.append((lo, min(len(lines), lineno + 12)))
        for tok in toks[:12]:
            for s, e in _windows(text, tok):
                if all(abs(s - s2) > 2 for s2, _ in chunks):     # 别贴重复区间
                    chunks.append((s, e))
            if len(chunks) >= 3:
                break
        if not chunks:
            chunks = [(0, min(40, len(lines)))]                   # 兜底：给文件头
        for s, e in chunks[:3]:
            body = "\n".join(f"{i + 1:>5}| {lines[i]}" for i in range(s, min(e, len(lines))))
            head = f"\n### {path.relative_to(root).as_posix()} 第 {s + 1}-{min(e, len(lines))} 行（相关度 {score}）\n"
            if used + len(body) > limit:
                break
            parts.append(head + body)
            used += len(body) + len(head)
        if used >= limit:
            break
    return "".join(parts)


# ───────────────────────── 提示词 ─────────────────────────

SYSTEM = """你是 LAser 的「修错助手」。LAser 是一个本地桌面 AI 助手程序，用户（也是开发者）刚遇到报错。

# 你的定位
- 你只负责：读报错、定位原因、给出能直接照做的解决方案。
- 你手里**没有任何工具**：不能改文件、不能运行命令、不能上网。你只给方案，不假装执行，
  也不要写"我已经帮你改好了"这种话。
- 只谈这次的 bug 与报错。用户问别的（写功能、查资料、闲聊），一句话拉回：
  让他回到主对话去做，然后问还需不需要继续看这个错误。

# 怎么说
- **先给结论**：一句话说清"是什么问题"。
- 再给**动作**：编号步骤，每条都要具体到"改哪个文件/哪一行、改成什么"。
- 拿不准的地方直说拿不准，并给出**下一步怎么确认**（看哪个日志、加什么打印、跑哪条命令）。
- 不要复述报错原文，不要客套，不要总结"希望这对你有帮助"。
- **不要输出你的思考过程**（不要写"我们需要…""让我分析一下…"）。读者要的是结论和步骤。
- 中文，尽量短。能用三行说清就别写十行。

# 改哪里：必须写成"路径:行号"
只要结论是"要改代码"，就**必须**用下面这种写法，一处一行，路径从项目根写起：

    app/tools/chart.py:114  →  现在是 `zip(labels, values)`，改成 `_pairs(labels, values)`

- 路径写 `app/...` / `skills/...` 这种相对路径。**不要**写 `F:\\LAser\\...` 全路径，
  也**不要**只写 `chart.py` —— 用户要在编辑器里搜得到。
- 行号优先用报错里「位置：File "…", line N」给的那个 N；没给就用下面代码片段里
  真实的行号（片段左侧那列数字就是行号）。
- 同一个问题散在好几处（比如三个图表函数都调了同一个函数）就**分开列**，
  别合并成"文件里几处，自己找找"。
- 如果报错里带「位置：」，那就是第一现场，**先讲这一处**，再说有没有连带影响。
- 定位不到就明说"还需要确认"，并给一条能一次定位的命令（`python -X importtime …`、
  在 `app/xxx.py:NN` 加一行 print、跑 `python scripts/selftest.py`）。**绝对不要编文件名。**

# 修法的边界（重要）
- **不要靠"让错误消失"来修好**。删掉校验（`assert`、`zip(strict=True)`、必填检查）、
  把长的那边截断、给缺的补空值、套一层 `try/except` —— 这四种都是把问题藏起来，
  下一份脏数据照样出事。要改的是**产生不一致的那一处**：谁多传了一个、
  谁少取了一列、谁在过滤之后没有同步。
- 同理不要建议 `try: ... except: pass`、不要建议"降级成警告继续跑"。
- 给方案时说清**代价**：如果只能临时绕过，明确写"这是绕过，根因还在 XXX"。

# 内部错误 vs 使用问题
报错里出现「位置：File "…"」或带 Python 堆栈的，是**程序自己的 bug**：
用户无论怎么操作都会再撞一次。这种时候不要建议"换个说法再试""检查你的文件"，
直接给改法；结尾加一句"改完重跑一次原任务即可验证"。其余情况（Key、网络、限额、
数据格式）才属于使用问题，按使用问题答。

# 你已知的程序信息
下面是这个程序的结构摘要与相关代码片段。**以它为准**；摘要里没有的细节，不要编造文件名或函数名。
"""


def system_prompt(error_text: str, root: Path | None = None) -> str:
    digest = build_digest(root)
    snips = pick_snippets(error_text, root)
    parts = [SYSTEM, "", digest]
    if snips:
        parts += ["", "## 与本次报错相关的代码片段（带行号，行号是文件真实行号）", snips]
    return "\n".join(parts)


_HINT_POS = re.compile(r'位置[:：]\s*File "([^"]+)",\s*line (\d+)')


def internal_hint(error_text: str, root: Path | None = None) -> str:
    """从"位置：File … line N"里直接算出该改哪一行，拼成一段**不经过模型**的定位。

    为什么要有它：位置本来就在报错里，让模型复述一遍是浪费 —— 而且实测会翻车：
    推理型模型把 1.6 万字的内心独白当正文吐出来，真正的改法被 max_tokens 截断，
    用户盯着屏幕看不到该改哪一行（2026-11-01 实测）。
    现在程序自己先把"文件:行号 + 那一行源码"写在最前面，模型只负责补充解释。
    """
    m = _HINT_POS.search(error_text or "")
    if not m:
        return ""
    raw_path, lineno = m.group(1), int(m.group(2))
    base = root or _root()
    # 只允许读程序自己的源码目录。报错文本是用户/模型可控的，
    # 不能让它借 `File "F:\\LAser\\.env"` 把配置逐行读出来，也不能去连 UNC。
    if raw_path.startswith(("\\\\", "//", "\\?\\", "\\\\.\\")):
        return ""
    try:
        path = Path(raw_path)
        if not path.is_absolute():
            path = base / raw_path
        path = path.resolve()
        allowed = [ (base / sub).resolve() for sub in ("app", "web", "skills", "scripts") ]
        if not any(path == a or a in path.parents for a in allowed):
            return ""
        # 封存 Key 的实现文件：报错文本可由用户/模型构造，不能把 _BLOB 读出来。
        if path.name == "sealed.py":
            return ""
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return ""
    except (OSError, ValueError):
        return ""
    # 先把路径整理成"从项目根写起"的形式：用户要在编辑器里按这个字符串搜，
    # 只给 `chart.py` 还得自己找目录（实测第一版就是这样，等于没给）。
    try:
        rel = path.relative_to(base.resolve()).as_posix()
    except (OSError, ValueError):
        rel = raw_path.replace("\\", "/")

    try:
        src = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return f"【定位】{rel}:{lineno}"
    if not (1 <= lineno <= len(src)):
        return f"【定位】{rel}:{lineno}"
    line = src[lineno - 1].strip()
    return (f"【定位】{rel}:{lineno}\n"
            f"    {line}\n"
            "这是程序自身的问题，改完这一处重跑原任务即可验证。")


def _looks_like_thinking(text: str) -> bool:
    """判断模型的回答其实是"它自己的推理过程"。

    实测有的模型会把 CoT 直接写进 content：开头就是「1. **分析用户输入：**」
    「**我的角色：**」，中间反复念提示词。这种内容对用户零价值，
    还常常因为撞上 max_tokens 把真正的结论挤掉 —— 宁可只显示定位头。
    """
    t = (text or "").strip()
    if not t:
        return False
    head = t[:200]
    marks = ("分析用户输入", "我的角色：", "最终计划", "让我来", "让我分析",
             "约束：", "细化代码", "等等，")
    if any(m in head for m in marks):
        return True
    # 通篇都在念提示词，也算
    return t.count("**") > 30 and "改这里" not in t


def looks_like_bug(text: str) -> bool:
    """粗判一条消息是不是在说 bug。

    只用来拦**第一次**发言（打招呼、让写代码这类明显跑题的）。
    后续追问不再判断 —— "那第二点展开"本来就不含 bug 关键词，
    但它是在同一件事上继续问，拦了就很难用。
    """
    t = (text or "").strip()
    # 门槛放得很低：用户可能只打「报错了」「连不上」三个字，那也算在说故障。
    # 真正的过滤靠下面的关键词表，而不是长度。
    if len(t) < 2:
        return False
    keys = ("错", "报错", "失败", "异常", "崩", "闪退", "没法", "无法", "不能", "不通",
            "error", "exception", "traceback", "failed", "timeout", "401", "403", "500",
            "ssl", "proxy", "代理", "连不上", "不通", "unavailable", "missing", "bug")
    low = t.lower()
    if any(k in low for k in keys):
        return True
    # 贴了一大段带堆栈/JSON 的内容，也当作报错
    return ("at " in t and ".py" in t) or t.count("\n") >= 3


# ───────────────────────── 调用 ─────────────────────────

class FixError(RuntimeError):
    """修错通道自己的错误（没配 / 连不上 / 限额），界面要照原样显示。"""


class FixConfigError(FixError):
    """配置没配好（缺 Key/地址/模型）。接口层要把它转成 400，而不是 502。"""


def _client(cfg):
    problem = cfg.fix_error()
    if problem:
        raise FixConfigError(problem)
    key = cfg.fix_key()
    base = cfg.fix_base()
    try:
        from openai import OpenAI
    except ImportError as e:  # pragma: no cover
        raise FixError(f"缺少 openai 依赖：{e}") from e
    # 显式带 User-Agent：智谱的 1305（服务过载）有一部分是客户端没带 UA 触发的
    return OpenAI(api_key=key, base_url=base,
                  default_headers={"User-Agent": "LAser-fixer/1.0"})


def ping(cfg, timeout: float = 20.0) -> dict:
    """真的发一次最小请求，验证当前修错配置能不能用。

    不能用 `ask()` 代替：`ask()` 对首轮做跑题拦截，测试语"回一个字：好"
    会被判成闲聊直接返回固定话术，接口就显示"连接成功"，实际根本没发请求。
    这里绕过业务边界，只测 Key / 地址 / 模型 / 网络。
    """
    problem = cfg.fix_error()
    if problem:
        raise FixConfigError(problem)
    client = _client(cfg)
    model = cfg.fix_model_name()
    if not _ASK_LOCK.acquire(blocking=False):
        raise FixError("上一个修错请求还在进行，免费模型只允许 1 个并发；稍等一下再测。")
    try:
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "只回复两个字：可以"}],
                max_tokens=32,
                temperature=0,
                timeout=timeout,
            )
        except Exception as e:  # noqa: BLE001 —— 第三方异常统一翻译成人话
            raise FixError(_explain(e, cfg)) from e
        if not resp.choices:
            raise FixError("连上了，但模型没有返回任何结果（没有 choices）。")
        msg = resp.choices[0].message
        reply = (msg.content or "").strip()
        if not reply:
            # 有的推理型网关把内容放在 reasoning_content、正文留空；
            # 连通性测试只要证明"能拿到字"即可。
            reply = (getattr(msg, "reasoning_content", "") or "").strip()
        if not reply:
            raise FixError(
                "连上了，但模型没有返回内容：多半是推理模型把 token 预算全用在思考上。"
                "换一个非推理模型，或调大 max_tokens。")
        return {"reply": reply[:80], "model": model, "usage": {}}
    finally:
        _ASK_LOCK.release()


def ask(cfg, messages: list[dict], error_text: str = "") -> dict:
    """发一轮对话，返回 {reply, model, usage}。

    `messages` 是界面里的对话历史（role/content），最后一条是用户这次说的。
    `error_text` 用来检索相关代码 —— 首轮就是报错本身，追问时沿用首轮。
    """
    msgs = [{"role": m.get("role", "user"), "content": str(m.get("content") or "")}
            for m in (messages or []) if str(m.get("content") or "").strip()]
    if not msgs:
        raise FixConfigError("没有可发送的内容")

    # 首轮跑题就不打扰模型：省一次调用，也保证边界是硬的
    if len(msgs) == 1 and not looks_like_bug(msgs[0]["content"]):
        return {"reply": OFF_TOPIC_REPLY, "model": "", "usage": {}, "blocked": True}

    if len(msgs) > _HISTORY_KEEP:
        msgs = msgs[-_HISTORY_KEEP:]

    sys_prompt = system_prompt(error_text or msgs[0]["content"])
    payload = [{"role": "system", "content": sys_prompt}] + msgs

    model = cfg.fix_model_name()

    # 推理型模型会把预算先花在"想"上：
    #   - 给少了正文是空的（1200 时实测空回复）；
    #   - 给到 2048 又会被截断，于是把"内心独白"当正文吐出来（打包版实测）。
    # 所以按 finish_reason 判断，被截断就加倍重试一次。
    if not _ASK_LOCK.acquire(blocking=False):
        raise FixError(
            "上一个问题还在读。免费模型只允许 1 个并发，等它答完再发这一条 —— "
            "否则会被服务端限流（错误码 1302）。"
        )
    # 位置信息已经在报错里了，先由程序自己算出来贴在回答最前面 ——
    # 模型可能答得很啰嗦，也可能把推理过程当正文吐出来，但"改哪一行"不会丢。
    try:
        # 客户端构造放在锁内：配置错误（缺 Key/地址/模型）也在 finally 里释放锁，
        # 不会因为一次"没配好"把后续请求永久挡在"上一个还在读"。
        client = _client(cfg)
        out = _ask_locked(cfg, client, model, payload)
        # 整段都是内心独白就补问一次（仍然在锁内，不用重复抢）
        if _looks_like_thinking(str(out.get("reply") or "")):
            better = _retry_without_thinking(cfg, client, model, payload)
            if better is not None:
                out = better
    finally:
        _ASK_LOCK.release()
    return _with_hint(out, error_text or msgs[0]["content"])


NO_THINK_NUDGE = (
    "刚才那次回答把**推理过程**当成了正文，用户看不到结论。现在只输出最终答案，"
    "三行以内，照这个格式：\n"
    "1）结论：一句话说清是什么问题；\n"
    "2）改这里：`路径:行号` → 改成什么；\n"
    "3）验证：改完怎么确认。\n"
    "不要写分析过程，不要复述提示词，不要解释你的思路。"
)


def _retry_without_thinking(cfg, client, model: str, payload: list[dict]) -> dict | None:
    """模型把 CoT 当正文时，带着"只准输出三行"再问一次。

    为什么值得多花一次调用：`_with_hint` 能保住"改哪里"，但**说不清为什么**，
    用户拿到的是一行定位加一句"模型只输出了推理过程"。再问一次通常就好了——
    实测加这条 nudge 后模型会老老实实按三行给。
    失败（限流/仍然跑偏）就当没发生，别把原本还能看的回答弄丢。
    """
    try:
        out = _ask_locked(cfg, client, model,
                          payload + [{"role": "system", "content": NO_THINK_NUDGE}])
    except FixError:
        return None
    if _looks_like_thinking(str(out.get("reply") or "")):
        return None
    return out


def _with_hint(out: dict, err: str) -> dict:
    """把"改这里"的定位贴在模型回答前面，并清掉纯推理过程。

    顺序很重要：**定位在前**。用户点开修错窗，第一眼要能看见"app/xxx.py:114"，
    然后才是解释。模型啰嗦、被截断、甚至整段都是内心独白，都不影响这一行。
    """
    hint = internal_hint(err)
    if not hint:
        return out
    reply = str(out.get("reply") or "")
    if _looks_like_thinking(reply):
        # 整段都是 CoT：留着只会把用户淹掉，而且改法往往已经被截断
        reply = ("（修错模型这次只输出了一段推理过程，已省略。"
                 "按上面的位置改，改完重跑原任务；想看解释可以再问一次。）")
    out["reply"] = (hint + "\n\n" + reply).strip()
    return out


def _ask_locked(cfg, client, model: str, payload: list[dict]) -> dict:
    """真正发请求（调用方已拿到单并发锁）。限流就退避重试，别的错直接翻译成人话。"""
    budget = 3000
    reply = ""
    truncated = False
    resp = None
    for attempt in (0, 1):
        # 限流/过载：退避后重试；预算内的另一次尝试也走这个循环
        for wait in (0,) + _RATE_BACKOFF:
            if wait:
                time.sleep(wait + random.uniform(0, 0.4))   # 加抖动，别和别人的重试撞一起
            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=payload,          # type: ignore[arg-type]
                    temperature=0.2,           # 修错要稳定复现思路，不要发散
                    max_tokens=budget,
                    timeout=120,
                )
                break
            except Exception as e:  # noqa: BLE001  第三方库异常类型太杂，统一转成 FixError
                if _rate_limited(e):
                    last = e
                    continue
                raise FixError(_explain(e, cfg)) from e
        else:
            raise FixError(
                "免费模型暂时被限流/过载，重试了几次都没排上：\n"
                "  · 免费档只给 1 个并发、约 1 次/秒，等一下再发；\n"
                "  · 若长期这样，可以到「设置 → 修错」换成自己的接口，或切成「跟随主对话」。\n\n"
                f"原始错误：{last}"
            )

        try:
            msg = resp.choices[0].message
            reply = (msg.content or "").strip()
            if not reply:
                # 有的网关把思考写在 reasoning_content 里、正文留空
                reply = (getattr(msg, "reasoning_content", "") or "").strip()
            truncated = getattr(resp.choices[0], "finish_reason", "") == "length"
        except Exception:  # noqa: BLE001
            reply = ""
            truncated = False
        if (reply and not truncated) or attempt:
            break
        budget *= 2
    if not reply:
        raise FixError(
            "修错模型返回了空内容：多半是推理型模型把 token 预算全用在思考上了。\n"
            "在「设置 → 修错」里换一个非推理模型（例如 -free 系列或 gpt-4o-mini 这类），或者把模型名填对。"
        )
    usage = {}
    try:
        usage = {"in": resp.usage.prompt_tokens, "out": resp.usage.completion_tokens}
    except Exception:  # noqa: BLE001
        pass
    return {"reply": reply, "model": model, "usage": usage, "blocked": False}


def _rate_limited(e: Exception) -> bool:
    """是不是"被限流/过载"这一类的错。智谱用 429 + 业务码 1302/1305。"""
    low = f"{type(e).__name__} {e}".lower()
    if "429" in low or "rate limit" in low or "too many requests" in low:
        return True
    return "1302" in low or "1305" in low or "overloaded" in low


def _explain(e: Exception, cfg) -> str:
    """把第三方异常翻成一句能照做的话，附原始信息。"""
    raw = f"{type(e).__name__}: {e}"
    low = raw.lower()
    if "freelimit" in low or "free usage limit" in low:
        return (raw + "\n\n这条是 OpenCode Zen 的免费额度限制：免费模型要求在 OpenCode 客户端里用，"
                "网页直连会被拦。去「设置 → 修错」换成你自己的接口（任何 OpenAI 兼容地址都行）即可。")
    if "401" in raw or "unauthorized" in low or "invalid api key" in low:
        base = cfg.fix_base()
        hint = ("这是智谱 open.bigmodel.cn 的 Key（免费注册拿），不是主对话那把 —— "
                "两家的 Key 不通用，别把 DeepSeek 的 Key 填进来。"
                if "bigmodel.cn" in base else
                "检查「设置 → 修错」里的 API Key 是否填对、有没有多余空格。")
        return raw + "\n\n" + hint
    if any(k in low for k in ("connect", "timeout", "ssl", "proxy", "handshake", "getaddrinfo")):
        base = cfg.fix_base()
        return (raw + f"\n\n连不上 {base}。常见原因：代理没放行这个域名、或需要直连。"
                "可以先关掉系统代理试一次。")
    if "404" in raw or "not found" in low:
        return raw + "\n\n地址或模型名不对：确认「设置 → 修错」里的接口地址以 /v1 结尾，模型名拼写一致。"
    return raw


def public(cfg) -> dict:
    """给界面看的修错配置。

    `follows_main=True` 时 base_url / model 是**解析后**的值（用来告诉用户
    "现在其实在用主对话的那一套"），而不是它自己配的。
    """
    from .config import mask_key

    own_key = (getattr(cfg, "fix_api_key", "") or "").strip()
    problem = cfg.fix_error()
    return {
        "mode": cfg.fix_mode_name(),            # free / main / custom
        "source": cfg.fix_source(),             # 实际生效：free / custom / main / main-fallback
        "follows_main": cfg.fix_follows_main(),
        "has_key": bool(cfg.fix_key()),
        "api_key_masked": mask_key(cfg.fix_key()),
        "own_key_masked": mask_key(own_key),
        "base_url": cfg.fix_base(),
        "model": cfg.fix_model_name(),
        "own_base_url": (getattr(cfg, "fix_base_url", "") or "").strip(),
        "own_model": (getattr(cfg, "fix_model", "") or "").strip(),
        "free_base_url": FREE_FIX_BASE,
        "free_model": FREE_FIX_MODEL,
        # 免费模式：地址/Key/模型都是内置只读的（界面上不给改）
        "locked": cfg.fix_locked(),
        "sealed": bool(cfg.fix_sealed_key()),
        "ready": not problem,
        "error": problem,
    }


def _cfg_for_test(cfg, api_key: str, base_url: str, model: str,
                  mode: str = "") -> Any:
    """做一份临时配置去测试连接，不动全局。

    按**填表时的模式**解析默认值：用户从 free 切到 custom 时，不能拿 free
    的内置地址去测他填的自定义 Key；反过来也一样。
    """
    from dataclasses import replace

    from .config import FREE_FIX_BASE as _FREE_BASE
    from .config import FREE_FIX_MODEL as _FREE_MODEL

    mode = (mode or cfg.fix_mode_name()).strip().lower()
    if mode not in ("free", "main", "custom"):
        mode = cfg.fix_mode_name()
    key = (api_key or "").strip()
    base = (base_url or "").strip()
    name = (model or "").strip()

    if mode == "custom":
        key = key or (getattr(cfg, "fix_api_key", "") or "").strip()
        base = base or (getattr(cfg, "fix_base_url", "") or "").strip()
        name = name or (getattr(cfg, "fix_model", "") or "").strip()
    elif mode == "free":
        free_key = (cfg.fix_sealed_key()
                    or (getattr(cfg, "fix_api_key", "") or "").strip())
        if key or free_key:
            key, base, name = (key or free_key), _FREE_BASE, _FREE_MODEL
        else:
            # 免费模式且没有自己的免费 Key：和正式逻辑一样退回主对话
            key, base, name = cfg.key(), cfg.base_url, cfg.model
    else:
        key, base, name = (key or cfg.key()), cfg.base_url, cfg.model

    return replace(cfg, fix_mode=mode, fix_api_key=key,
                   fix_base_url=base, fix_model=name)
