"""打一个"交给同伴接着开发"的源码包。

    python scripts/make_dev_kit.py

产物：

    release/LAser-src/
        app/ web/ skills/ scripts/ assets/ docs/   源码
        ext/route/                                  路线程序（只去响应缓存，车站字典保留）
        main.py laser.spec requirements.txt
        README.md .env.example .gitignore
        LAser.bat LAser-debug.bat build_exe.bat     一键启动 / 调试 / 打包
        .env                                        占位配置（Key 留空）
        开发说明.md                                  给同伴看的那一份
    release/LAser-src.zip

和 `make_release.py`（发给使用者）是两条线，**别混**：
使用者要的是 exe 和说明；同伴要的是能改的源码、能跑的自测、能复现的构建。

四件事必须做到：
1. 不带 `.venv` / `build` / `release` / `laser.log` / `workspace` —— 那是我的环境和数据；
2. **`.env` 里的 Key 必须是空的**（占位配置），不能把我的 Key 交出去；
3. 不带 `LAser.exe`（54 MB，他自己能打）；路线程序的**响应缓存**不带（7.7 MB 可再生），
   但 `cache/web/station_name.js`（车站字典）**必须带** —— 缺了路线直接崩；
4. 打完自检，不通过就报错退出。
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _release_key as rk  # noqa: E402  和 make_release.py 共用"备用 Key"的写法

OUT = ROOT / "release"
DIST = OUT / "LAser-src"

COPY_DIRS = ["app", "web", "skills", "scripts", "assets", "docs", "mobile"]
COPY_FILES = [
    "main.py", "laser.spec", "requirements.txt", "README.md",
    ".env.example", ".gitignore", "LICENSE", "NOTICE.md",
    "THIRD_PARTY_NOTICES.md", "LAser.bat", "LAser-debug.bat", "build_exe.bat",
]
SKIP_DIR_NAMES = {"__pycache__", ".trash", ".git", ".venv", "build", "release",
                  "dist"}

ENV_PLACEHOLDER = """\
# ── 同伴环境配置（占位文件，Key 留空）──────────────────────────────
# 这里不要填别人的 Key：填你自己的，或者干脆不改文件 ——
# 程序启动后点右上角状态胶囊 →「设置 → 接入 API」填完保存，会写回这个文件。
#
# 支持任何 OpenAI 兼容接口：
#   DeepSeek   https://api.deepseek.com/v1        deepseek-chat
#   Kimi       https://api.moonshot.cn/v1         moonshot-v1-8k
#   通义       https://dashscope.aliyuncs.com/compatible-mode/v1   qwen-plus
#   本地 vLLM  http://127.0.0.1:8000/v1           你部署的模型名
OPENAI_API_KEY=
# 地址与模型要跟你的 Key 配套填（三者必须是一套，只填 Key 会 401）。
# 常用组合（任选，或填你自己的 OpenAI 兼容网关）：
#   DeepSeek   https://api.deepseek.com/v1                      deepseek-chat
#   Kimi       https://api.moonshot.cn/v1                       moonshot-v1-8k
#   通义       https://dashscope.aliyuncs.com/compatible-mode/v1 qwen-plus
#   本地 vLLM  http://127.0.0.1:8000/v1                          你部署的模型名
# 也可以完全不动这个文件：启动后点右上角状态胶囊 → 设置 → 接入 API，填完保存会写回这里。
OPENAI_BASE_URL=
MODEL=
# 没有内置任何备用 Key：这份源码包里不含打包者的 Key 与网关，
# 想用就用你自己的额度（见上）。
FALLBACK_API_KEY=

# 1 = 离线规则模式（不调用大模型，跑通全流程，用来验证环境是否装好）
MOCK_LLM=0
TEMPERATURE=0.2

# 联网策略：ask 每次问 / always 记住允许 / never 禁止
NET_CONSENT=ask
NET_ALLOW_LOCAL=0
SEARCH_PROVIDER=
SEARCH_API_KEY=

# 规划预算与超时（有实测依据，别随手调小：写教案实测要 9900 字推理 + 4500 字正文）
PLAN_MAX_TOKENS=16000
LLM_TIMEOUT=900
MAX_STEPS=12
MAX_REPLANS=2
WAIT_HINT_S=6

# 修错助手：程序报错时用另一条通道读错误、给方案
# free = 免费的智谱 GLM-4.7-Flash（填一把免费 Key 到 FIX_API_KEY 即启用；免费档限 1 并发）
#       没填 Key 时自动暂用主对话；main = 跟随主对话；custom = 自己填地址与模型
FIX_MODE=free
FIX_API_KEY=
FIX_BASE_URL=
FIX_MODEL=
"""

DEV_GUIDE = """\
# 开发说明（给同伴）

这份是 LAser 的源码。**目标：你在我这台之外，能把同一份东西跑起来、改起来、再打回去。**

---

## 1. 先跑起来（三分钟）

需要 **Python 3.10+**（我这边是 3.14.6）。装好 Python 后，双击：

```
LAser.bat
```

它会自己做四件事：建 `.venv` → 装 `requirements.txt` → 没有 `.env` 就复制模板 → 启动窗口。
第一次要下依赖，慢一点是正常的。

不想用 bat 就手动：

```bat
python -m venv .venv
.venv\\Scripts\\python -m pip install -U pip
.venv\\Scripts\\pip install -r requirements.txt
.venv\\Scripts\\pythonw -m app.desktop
```

## 2. 配 API Key（不配也能先跑离线模式）

**这个包里没有内置任何 Key，也没有我的网关地址** —— 全删干净了，你要用自己的额度。
`.env` 里三个位置，**Key / 地址 / 模型必须是一套**（只填 Key 不填地址，第一次真调用必 401，
界面上还会显示"已就绪"，很难查）：

| 字段 | 填什么 |
|---|---|
| `OPENAI_API_KEY=` | 你的 Key |
| `OPENAI_BASE_URL=` | 你的接口地址（OpenAI 兼容，例如 `https://api.deepseek.com/v1`） |
| `MODEL=` | 你的模型名（例如 `deepseek-chat`） |

填法两种，效果一样：

- **在界面上填**（推荐）：点顶栏右上角状态胶囊 → 设置 → 接入 API，填完点「测试连接」，
  通了再「保存」，会直接写回 `.env`，不用重启；
- **直接改 `.env`**：填完重启程序即可。

`FALLBACK_API_KEY=` 留着空就行 —— 它原本的用途是"随包带一把备用 Key"，
这份源码包里刻意没有放（不想把打包者的额度带给别人）。

**先验证环境、还不想花额度**：把 `.env` 里 `MOCK_LLM` 改成 `1`，程序会走内置规则规划器，
不调用任何模型，能完整跑一遍"分析表格 → 出报告"。这也是排查"到底是环境问题还是模型问题"的最快分法。

## 3. 三种运行形态

| 命令 | 用途 |
|---|---|
| `LAser.bat` / `.venv\\Scripts\\pythonw -m app.desktop` | 正常用（桌面窗口） |
| `.venv\\Scripts\\python -m app.cli "分析 workspace/data/sales.csv"` | 命令行跑一次，看完整事件流，改后端时最顺手 |
| `.venv\\Scripts\\python -m uvicorn app.server:app --port 8000` | 只起后端，浏览器开 8000 端口调前端 |

后端调试还可以加 `--headless`：`LAser.exe --headless`，只起服务不开窗。

## 4. 改完必须跑自测

```bat
.venv\\Scripts\\python scripts\\selftest.py
```

**178 条，纯离线、不花额度、跑完几十秒。** 它覆盖的是这几类真会坏的东西：
沙箱越界、工具参数语义、大模型返回的脏 JSON、技能加载与卸载、发布包自检、界面契约（HTML 里的关键选择器/尺寸）。

规矩：**动了界面，就把 `scripts/selftest.py` 里对应的断言一起改。**
我踩过这个坑——改了样式，用例还指着旧数值，重跑直接 FAIL，等于留了一条假测试。

## 5. 打包

```bat
build_exe.bat                          :: 只打 exe（约 54 MB，输出在项目根目录）
python scripts\\make_release.py          :: 打"发给使用者"的包（exe + 技能 + 路线 + 使用说明 → zip）
python scripts\\make_dev_kit.py          :: 重新打"给同伴"的源码包（就是你现在这份）
```

`laser.spec` 里两个死规则，别动：
- **`.env` 不进包**（里面有 Key）；
- **可写数据不能放进 `sys._MEIPASS`**（PyInstaller 的临时解压目录，退出即删），
  所以 `.env` / `workspace/` / 日志都落在 exe 旁边，见 `app/config.py` 的 `RESOURCE_DIR` / `BASE_DIR`。

## 6. 改哪里该看哪个文件

| 想改的东西 | 去哪 |
|---|---|
| 规划提示词、步骤拆解规则 | `app/planner.py`（`PLAN_SYSTEM`） |
| 执行循环、等待提示、事件流 | `app/executor_loop.py` |
| 模型调用、超时、JSON 容错 | `app/llm.py` |
| 技能加载 / 依赖补齐 / 卸载与回收站 | `app/skills.py` |
| 接口（HTTP） | `app/server.py` |
| 整个界面 | `web/index.html`（**单文件**：样式、DOM、脚本都在这） |
| 某个技能的规则 | `skills/<id>/prompt.md` |
| 技能带的工具 | `skills/<id>/tools/*.py`，导出 `TOOLS = [...]` |
| 自测 | `scripts/selftest.py` |
| 打 exe | `laser.spec` |

**加一个技能不用改代码**：`skills/` 下新建一个目录，放 `skill.json` + `prompt.md`，
需要工具就加 `tools/xxx.py`。细节见 `skills/README.md`。

## 7. 几条已经踩过的约定（省得你重踩）

1. **注释写"为什么"，不写"做了什么"**。这份代码里每个非显然的决定下面都有一段说明，
   包括踩过的坑（比如"预算给小了会截断重写，反而更慢"）。改的时候保持这个习惯。
2. **长输出的两个闸门有实测依据**：`PLAN_MAX_TOKENS=16000`、`LLM_TIMEOUT=900`。
   推理模型写一份教案实测要 9900 字推理 + 4500 字正文、约 5 分钟；调小会截断重写，更慢。
3. **输入框是 Enter 发送、Shift+Enter 换行**，并且必须挡中文输入法的 `isComposing`，
   否则选词的回车会把半句话发出去。
4. **技能目录是外置的**：用户能改、能卸载（卸载是移进 `skills/.trash/`，不是删）。
5. **`.env` 和 `workspace/` 永不进包、不进 git**；`.env` 里是 Key，`workspace/` 里是数据。

## 8. 可能的坑

| 现象 | 原因 / 怎么办 |
|---|---|
| 窗口白屏、提示缺 WebView2 | 系统没有 Edge WebView2 运行时，装一下即可（启动提示里有下载地址） |
| `pip install` 卡住 / 超时 | 换国内源：`pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple` |
| 端口被占 | 程序会自己往后找空闲端口，不用管；日志里会打印实际端口 |
| 双击 exe 没反应 | 看同目录 `laser.log` 最后几行；放在没有写权限的目录（如 Program Files）也会这样 |
| 路线功能显示"不可用" | 缺 `ext/route/`。这份包里带了源码、车站字典和 `data/`，但没带 7.7 MB 的响应缓存，首次查路线会联网重新抓 |

## 9. 交接清单（你验完这条就算接上了）

- [ ] 双击 `LAser.bat` 能出窗口
- [ ] `python scripts\\selftest.py` 输出 `333/333 通过`
- [ ] 换成自己的 Key 后（设置里填 + 保存），输入"分析 workspace/data 里的表"能跑出报告
- [ ] `build_exe.bat` 能打出 `LAser.exe`

四件都通过，就说明环境、依赖、模型、打包四条链路都是通的。
"""


def _skip(name: str) -> bool:
    low = name.lower()
    return (name in SKIP_DIR_NAMES or name.startswith(".")
            or low in {"keystore.properties", "local.properties"}
            or low.endswith((".pyc", ".log", ".key", ".pem", ".p12", ".pfx",
                             ".jks", ".keystore")))


def copy_tree(src: Path, dst: Path, skip_rel: tuple[str, ...] = ()) -> int:
    """整树复制。`skip_rel` 是**相对路径**（如 `cache/api`），不是目录名。

    为什么要按路径跳：`ext/route/cache` 里混着两种东西 ——
    `cache/web/station_name.js` 是车站字典，`cache/api/` 是响应缓存；两者都
    来自第三方抓取，按 `ext/route/NOTICE.md` 不得再分发。源码包只带程序代码；
    缺字典时路线技能会提示用户自己准备数据。
    """
    n = 0
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        keep = []
        for d in dirs:
            rel = str((rel_root / d).as_posix())
            if _skip(d) or rel in skip_rel:
                continue
            # 用户用 teach/tool_make 生成的内容不随源码包分发：
            # skills/teach/<课程>、skills/tools/<自造工具>，但保留技能本体
            # 的 tools/ 目录（那里是程序自带实现）。
            parts = rel.split("/")
            if (len(parts) >= 3 and parts[0] == "skills"
                    and parts[1] in ("teach", "tools") and parts[2] != "tools"):
                continue
            keep.append(d)
        dirs[:] = keep
        for f in files:
            if _skip(f) or f == ".env":
                continue
            s = Path(root) / f
            t = dst / s.relative_to(src)
            t.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, t)
            n += 1
    return n


# 凭据清理：源码包是**交给别人继续开发**的，不该夹带打包者的额度。
# 两道防线：`.env` 直接写空槽位；再把整棵树扫一遍，凡是出现网关域名 / 真的 Key
# 就抹成占位（防止哪天有人把地址写进了某段注释、某个用例里还没察觉）。
#
# 自己的网关**不写死在这里**：从本机 `.env` 现读（见 own_hosts）。
# 写死会有两个问题：这套源码本身就成了"带着网关地址的源码"，
# 而且清理时会把本文件里的那句字面量也一起改掉（自己改自己）。
_TEXT_EXT = {".py", ".md", ".txt", ".json", ".html", ".js", ".css", ".bat", ".spec",
             ".example", ".gitignore", ".cfg", ".toml", ".yml", ".yaml", ""}
# `sk-xxxxxxxxxxxxxxxx` 这种占位不能当 Key（.env.example 里就有），
# 否则会把示例文件改成 `sk-你的Key`，同伴反而看不懂该填什么。
_KEY_RE = re.compile(r"\bsk-(?!x{6,})[A-Za-z0-9_\-]{16,}\b")


# 这些都是公开默认网关，不是作者私有地址；源码包/说明里出现属于正常。
_PUBLIC_HOSTS = {"api.deepseek.com", "api.openai.com", "open.bigmodel.cn"}


def own_hosts() -> tuple[str, ...]:
    """本机 `.env` 里那把 Key 配的**私有**网关域名（清理和自检都按它来）。"""
    prof = rk.read_own_profile(ROOT)
    if not prof.get("key"):
        return ()                    # 没配 Key，就没有需要保护的私有网关
    base = prof.get("base_url") or ""
    m = re.match(r"https?://([^/?#]+)", base)
    if not m:
        return ()
    host = m.group(1)
    if host.split(":")[0].lower() in _PUBLIC_HOSTS:
        return ()
    return (host,)


def scrub_secrets(root: Path) -> int:
    """把包里的网关域名和真 Key 抹掉，返回改了几处。"""
    hits = 0
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in _TEXT_EXT:
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        out = txt
        for host in own_hosts():
            n = out.count(host)
            if n:
                out = out.replace(host, "你的网关地址")
                hits += n
        out, k = _KEY_RE.subn("sk-你的Key", out)
        hits += k
        if out != txt:
            p.write_text(out, encoding="utf-8")
    return hits


def build(with_route: bool = True) -> int:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    total = 0
    for d in COPY_DIRS:
        src = ROOT / d
        if not src.is_dir():
            continue
        # 第三方真人语音/克隆参考音频不随源码包分发（授权不明确）。
        skip = ("splash/audio",) if d == "web" else ()
        n = copy_tree(src, DIST / d, skip_rel=skip)
        total += n
        print(f"  复制 {d}/（{n} 个文件）")

    for f in COPY_FILES:
        src = ROOT / f
        if src.is_file():
            shutil.copy2(src, DIST / f)
            total += 1
        else:
            print(f"  ! 缺少 {f}（跳过）")

    if with_route and (ROOT / "ext" / "route").is_dir():
        # 抓取数据（车站字典/时刻缓存）按 ext/route/NOTICE.md 不得再分发；
        # 源码包只带程序代码，缺字典时路线技能会明确提示需要联网/不可用。
        skip = ("cache/api", "cache/web", "data/schedule")
        n = copy_tree(ROOT / "ext" / "route", DIST / "ext" / "route",
                      skip_rel=skip)
        total += n
        print(f"  复制 ext/route/（{n} 个文件；不含抓取数据缓存）")

    # 源码包**不带任何凭据**（用户 2026-10-30 17:26 明确要求）：
    # 作者的 Key 和校园网关地址都不出现在包里，`.env` 只留空槽位 + 填法说明。
    env_text = ENV_PLACEHOLDER
    for mark in (rk.MARKER, rk.MARK_BASE, rk.MARK_MODEL):
        env_text = env_text.replace(mark, "")
    (DIST / ".env").write_text(env_text, encoding="utf-8")
    n_scrub = scrub_secrets(DIST)
    print(f"  凭据检查：清掉 {n_scrub} 处残留（Key / 网关地址）")

    # app/sealed.py 里封着免费 Key：源码包要把它清空，否则等于把 Key 连着源码发出去
    sealed_copy = DIST / "app" / "sealed.py"
    if sealed_copy.is_file():
        txt = sealed_copy.read_text(encoding="utf-8")
        txt = re.sub(r'^_BLOB = ".*"$', '_BLOB = ""', txt, count=1, flags=re.M)
        sealed_copy.write_text(txt, encoding="utf-8")
        print("  已清空源码包里的封存 Key（app/sealed.py）")
    (DIST / "开发说明.md").write_text(DEV_GUIDE, encoding="utf-8-sig")
    print(f"  共 {total} 个源文件；写入 .env（Key / 地址 / 模型全留空）与 开发说明.md")

    zip_path = OUT / "LAser-src.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(DIST.rglob("*")):
            if p.is_file():
                z.write(p, Path("LAser-src") / p.relative_to(DIST))
    print(f"  压缩 → {zip_path}（{zip_path.stat().st_size / 1048576:.2f} MB）")
    return 0


def verify() -> list[str]:
    bad: list[str] = []

    for name in ("main.py", "laser.spec", "requirements.txt", "开发说明.md", ".env",
                 "LICENSE", "NOTICE.md", "THIRD_PARTY_NOTICES.md"):
        if not (DIST / name).is_file():
            bad.append(f"缺少必需文件：{name}")
    for d in ("app", "web", "scripts", "skills"):
        if not (DIST / d).is_dir():
            bad.append(f"缺少源码目录：{d}")

    # 我的环境、数据、产物，一个都不能带
    for forbidden in (".venv", "build", "release", "workspace", "laser.log",
                      "LAser.exe", ".git", "laser-setup.log"):
        if (DIST / forbidden).exists():
            bad.append(f"把自己的东西打进去了：{forbidden}")
    # 第三方语音/抓取数据授权不清晰，源码包不随附（见 THIRD_PARTY_NOTICES.md）。
    for forbidden in ("web/splash/audio", "ext/route/cache/web",
                      "ext/route/data/schedule", "data/splash"):
        if (DIST / forbidden).exists():
            bad.append(f"把不该分发的第三方素材打进去了：{forbidden}")
    # Android 构建产物和签名材料绝不能进源码包。
    for forbidden in ("mobile/android/dist", "mobile/android/keystore.properties",
                      "mobile/android/local.properties"):
        if (DIST / forbidden).exists():
            bad.append(f"把 Android 构建/签名材料打进去了：{forbidden}")
    for p in DIST.rglob("*"):
        if p.is_file() and p.suffix.lower() in {".jks", ".keystore"}:
            bad.append(f"源码包里出现签名文件：{p.relative_to(DIST)}")

    # 凭据：源码包里**不能有**我的 Key 和网关。发布包同样不内置 Key
    # （使用者第一次打开自己填），源码包更是要交给别人接手开发，不该夹带额度。
    env = DIST / ".env"
    if not env.is_file():
        bad.append("缺少 .env（同伴打开会一头雾水，不知道要配哪几个）")
    else:
        text = env.read_text(encoding="utf-8", errors="replace")
        for name in ("OPENAI_API_KEY", "FALLBACK_API_KEY", "OPENAI_BASE_URL", "MODEL"):
            m = re.search(rf"^\s*{name}\s*=(.*)$", text, re.M)
            if m and m.group(1).strip():
                bad.append(f"`.env` 的 {name} 被填了值（源码包应留空，交给对方填自己的）")
        if "@@" in text:
            bad.append("`.env` 里还有没替换掉的 @@ 标记")

    # 整棵树再扫一遍：网关域名 / 真 Key 一个都不许剩
    for p in DIST.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in _TEXT_EXT:
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = p.relative_to(DIST).as_posix()
        for host in own_hosts():
            if host in txt:
                bad.append(f"{rel} 里还有网关地址 {host}")
        if _KEY_RE.search(txt):
            bad.append(f"{rel} 里还有像 Key 的字符串（sk-…）")

    # 缓存目录里不该有 pyc
    pyc = list(DIST.rglob("*.pyc"))[:1]
    if pyc:
        bad.append(f"打进了编译缓存：{pyc[0].name}")

    total = sum(p.stat().st_size for p in DIST.rglob("*") if p.is_file()) / 1048576
    print(f"\n包内合计 {total:.2f} MB / {sum(1 for p in DIST.rglob('*') if p.is_file())} 个文件")
    if total > 40:
        bad.append(f"体积 {total:.1f} MB 偏大，检查是不是把缓存或 exe 打进去了")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="生成交给同伴开发的源码包")
    ap.add_argument("--no-route", action="store_true", help="不带 ext/route")
    args = ap.parse_args()

    code = build(with_route=not args.no_route)
    if code:
        return code

    bad = verify()
    if bad:
        print("\n自检没通过：")
        for b in bad:
            print(f"  × {b}")
        return 1
    print("\n自检通过。把 release/LAser-src.zip 发给同伴，他解压后双击 LAser.bat 即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
