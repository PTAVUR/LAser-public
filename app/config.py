"""全局配置：只从环境变量 / .env 读取，不散落在业务代码里。

## 打包后（PyInstaller）的两套路径

打成单文件 exe 之后，程序运行时会被解压到一个临时目录（`sys._MEIPASS`），
**这个目录在退出时会被删除**。所以必须把两类路径分开：

| 用途 | 变量 | 打包后 | 源码运行 |
|---|---|---|---|
| 只读静态资源（web/index.html） | `RESOURCE_DIR` | `sys._MEIPASS` | 项目根 |
| 可写数据（.env / workspace / 日志） | `BASE_DIR` | exe 所在目录 | 项目根 |

把 workspace 放进 _MEIPASS 的后果是：用户跑一次，产出的报告跟着临时目录一起没了，
而且下次启动时数据文件也不见了 —— 这是打包 Python GUI 最常见的一个坑。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from dotenv import load_dotenv

from .atomic import atomic_write_json, atomic_write_text

FROZEN = bool(getattr(sys, "frozen", False))


def _resource_dir() -> Path:
    if FROZEN and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def _base_dir() -> Path:
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


RESOURCE_DIR = _resource_dir()
BASE_DIR = _base_dir()
ENV_PATH = BASE_DIR / ".env"
LOG_PATH = BASE_DIR / "laser.log"

# 联网策略与搜索后端的合法取值：`apply_network` 和设置接口共用一份，
# 免得"校验在 A 处、写入在 B 处"各写一遍再漂开。
NET_CONSENT_CHOICES = ("ask", "always", "never")
SEARCH_PROVIDERS = ("bing", "tavily", "bocha")
MAX_DIRS = 8          # 读区/写区各自的上限：再多界面上就成灾难了，也远超真实使用

_DEFAULT_ENV = """\
# LAser 配置文件 —— 改完重启程序生效

# 1) 想用真实大模型：填入你的 Key，并把 MOCK_LLM 改成 0
OPENAI_API_KEY=
# 随包带的备用 Key：自己那把没填时用它（打包分发时写入，个人开发留空）
FALLBACK_API_KEY=
OPENAI_BASE_URL=https://api.deepseek.com/v1
MODEL=deepseek-chat

# 2) 没有 Key 也能用：MOCK_LLM=1 走内置规则规划器，完整跑通"一句话→成品"
MOCK_LLM=1

# 4) 修错助手（出报错时用另一套模型读错误、给方案）：默认 OpenCode Zen 免费模型
#    free = 用下面的免费模型（智谱 GLM-4.7-Flash，Key 已内置、只读）
#    main = 跟随主对话；custom = 自己填地址与模型
FIX_MODE=free
FIX_API_KEY=
FIX_BASE_URL=
FIX_MODEL=

# 3) 联网：ask=每次访问网站前询问（推荐）/ always=不再询问 / never=完全禁止
NET_CONSENT=ask
# 设为 1 允许抓内网地址（校园网/公司内网页面）；本机回环永远禁止
NET_ALLOW_LOCAL=0
# 搜索后端：留空自动选。bing 免费无需 Key；填 tavily / bocha 则用对应付费 API
SEARCH_PROVIDER=
SEARCH_API_KEY=

PORT=8000
TEMPERATURE=0.2
# 复读抑制：只作用于自由文本（收尾总结/联网作答），不影响规划 JSON
FREQUENCY_PENALTY=0.3
PRESENCE_PENALTY=0.2
MAX_STEPS=12
MAX_REPLANS=2
# 规划超过多少秒后提示"可以边听歌边等"；0 = 关掉
WAIT_HINT_S=6

# 路线程序（铁路/空铁联程规划）目录，默认 ext/route；缺了只是少一个工具
# ROUTE_HOME=F:\\LAser\\ext\\route

# 技能（skills/ 目录下每个子目录一个）：留空=用各技能自己的默认值；
# 写成 none 表示全部关闭；否则逗号分隔。界面「设置 → 技能」里勾选后以界面为准
# SKILLS=travel

# 工作区：读区只读、写区可写；界面「设置 → 工作区」改过之后以界面为准
# READ_DIR=F:\\LAser\\workspace\\data
# WRITE_DIR=F:\\LAser\\workspace\\output

# 5) 朗读：把回复念出来（本机的 GPT-SoVITS 克隆服务，就是你给 QQ 机器人搭的那个）
#    服务没起时点「朗读」会提示怎么启动它；声线直接读机器人的配置，不复制
# VOICE=on
# VOICE_HOME=F:\\dsh\\plugins\\napcat
# VOICE_STYLE=缇宝
# VOICE_AUTO=0
# VOICE_MAX_CHARS=300
"""


# 修错助手的默认模型：智谱 **GLM-4.7-Flash** —— 永久免费的 $0/$0 档（不是试用额度），
# OpenAI 兼容、国内直连。选 4.7 而不是 4.5：同样免费，但 200K 上下文（4.5 是 128K）、
# 输出上限 16K（4.5 是 8K），而且专门为代码/agent 调过 —— 读报错、看代码片段更对口。
#
# **免费档的限制（实测资料，写在这里免得以后再查）**：
#   · 并发 1：同时只能有一个请求在飞，第二个会被拒（错误码 1302）
#   · 约 1 次/秒
#   · 另有每日请求上限，具体数字只在 open.bigmodel.cn 控制台里看
#   · 1305 = 服务端过载（与限流不同，退避后重试即可）
#   · 1113 = 该模型不是免费档（填错成付费模型时会出现）
# 这些限制对"单人看报错"完全够；`app/fixer.py` 里用单并发锁 + 退避重试兜住。
FREE_FIX_BASE = "https://open.bigmodel.cn/api/paas/v4"
FREE_FIX_MODEL = "glm-4.7-flash"


def bootstrap_env() -> bool:
    """首次启动时生成一份默认 .env，让程序开箱就能跑（离线模式）。

    返回 True 表示本次新建了配置。
    """
    if ENV_PATH.exists():
        return False
    try:
        ENV_PATH.write_text(_DEFAULT_ENV, encoding="utf-8")
        return True
    except OSError:
        # exe 放在只读目录（如 Program Files）时写不进去，不阻塞启动
        return False


def _env_file_encoding(path: Path) -> str | None:
    """看 BOM 决定 `.env` 的编码；没有 BOM 就交给 python-dotenv 的默认判断。

    Windows 记事本可以存成「UTF-16 LE + BOM」，而 python-dotenv 默认按 UTF-8
    解码时会直接抛 UnicodeDecodeError（或读成一堆乱码），表现为整个 `.env`
    像没生效。这里只认 BOM，不做无 BOM 的猜测 —— 猜错会把 GBK 中文读坏。
    """
    try:
        with path.open("rb") as f:
            head = f.read(2)
    except OSError:
        return None
    if head in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if head == b"\xef\xbb":
        return "utf-8-sig"
    return None


def _load_env_file(path: Path) -> None:
    """按 BOM 选编码加载 `.env`；没有 BOM 时**不要传 encoding=None**。

    python-dotenv 只在参数缺省时用 UTF-8；显式传 None 会退回系统码页（中文
    Windows 是 GBK），一份正常 UTF-8 的 .env 反而读不了。
    """
    enc = _env_file_encoding(path)
    if enc:
        load_dotenv(path, encoding=enc)
    else:
        load_dotenv(path)


_CREATED_ENV = bootstrap_env()
# 打包后 .env 在 exe 旁边；同时兼容把 .env 打进包里的情况
_load_env_file(ENV_PATH)
if not os.getenv("OPENAI_API_KEY"):
    _load_env_file(RESOURCE_DIR / ".env")


def _int(name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    """.env 里的整数，读坏了用默认值；给了 `lo`/`hi` 就顺手夹到范围内。

    为什么需要夹：`PORT=-1`、`MAX_STEPS=0`、`PARALLEL_MAX=999` 这种手滑，
    原样用出去的表现五花八门（起不来、一步不跑、一次开 999 个线程），
    而设置接口那边的 `apply_*` 是做了 clamp 的 —— 同一个配置项两条路径两种语义，
    改一边忘一边就会出"保存后正常、重启后又坏"。
    """
    try:
        v = int(os.getenv(name, "") or default)
    except ValueError:
        v = default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _float(name: str, default: float) -> float:
    """和 _int 一样要容错。

    这里原来是裸的 float(os.getenv(...))：一旦 .env 里写成 `TEMPERATURE=0.2 # 注意`
    或手滑打成 0,2，import 阶段就抛 ValueError，表现是**双击没反应**，
    而原因藏在 laser.log 里几乎没人会去看。配置写错不该让程序起不来。
    """
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _path_override(name: str) -> Path | None:
    """可选的目录覆盖（RUNS_DIR / PREVIEW_CACHE_DIR）。

    自测、benchmark 和实验脚本用它把运行记录/缓存写进临时目录，
    不能污染用户真实的 workspace。相对路径按程序目录解析。
    """
    raw = (os.getenv(name) or "").strip().strip('"')
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (BASE_DIR / p)


def _env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def parse_plugin_env(raw: str, source: dict | None = None) -> dict[str, str]:
    """解析 `PLUGIN_ENV`：给 dsh 插件进程的额外环境变量。

    为什么需要它：插件是**独立子进程**，有些行为只能靠环境变量切
    （例如 dsh-our-free-model 的 `OUR_FREE_MODEL_FREE_TRANSPORT=node`
    换掉要 Bun 的那条传输）。而把这类变量写进 `.env` 会同时影响主进程 ——
    对只给插件用的开关来说，那是没必要的外溢。

    两种写法，逗号分隔：

    - `NAME=VALUE`  直接设成这个值
    - `NAME`        从当前环境**照抄**（`.env` 里的同名值会出现在这里，
                    因为启动时 `load_dotenv` 已经把它们灌进 os.environ）

    名字不合法的项直接跳过：写错了不该让程序起不来，只该让那个变量没生效。
    """
    import re as _re

    table = source if source is not None else os.environ
    out: dict[str, str] = {}
    for piece in str(raw or "").split(","):
        item = piece.strip()
        if not item:
            continue
        if "=" in item:
            name, value = item.split("=", 1)
            name, value = name.strip(), value.strip()
        else:
            name = item
            value = str(table.get(name, "") or "")
            if not value:
                continue          # 只写了名字但环境里没有：忽略，别塞一个空串
        if not _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        out[name] = value
    return out


def _route_home() -> Path:
    """路线程序所在目录（默认 ext/route，可用 ROUTE_HOME 指到别处）。

    为什么不把它打进 exe：路线程序会把自己的 cache/ 和 data/ 写在**自己所在目录**，
    而 PyInstaller 的临时解压目录退出即删 —— 打进去等于每次启动都重新抓一遍数据。
    """
    raw = (os.getenv("ROUTE_HOME") or "").strip()
    return Path(raw).expanduser() if raw else BASE_DIR / "ext" / "route"


def _voice_home() -> Path:
    """语音服务（GPT-SoVITS + QQ 机器人配置）的安装根目录。

    和路线程序一样，**只找不装**：那是用户自己搭的 13.9GB 服务，本程序只调用
    它的 HTTP 接口、只读它的声线配置。定位顺序：

    1. `VOICE_HOME` —— 搬家了就写这个，别的都不用改
    2. `BASE_DIR/voice` —— 便携用法：把 qqbot/tts 两个目录拷到程序旁边
    3. `F:/dsh/plugins/napcat` —— 本机实际的装法（QQ 机器人插件目录）

    三个都不存在时返回第一个候选：界面上会显示"没找到声线配置"，
    比让程序起不来强。
    """
    raw = (os.getenv("VOICE_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    for cand in (BASE_DIR / "voice", Path("F:/dsh/plugins/napcat")):
        if cand.is_dir():
            return cand
    return BASE_DIR / "voice"


def _voice_config_path() -> Path:
    """声线配置：默认读机器人那份（`<VOICE_HOME>/qqbot/config.json`）。

    单独给一个 `VOICE_CONFIG` 是为了"只想换一份声线表、不动机器人"的场景。
    """
    raw = (os.getenv("VOICE_CONFIG") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return _voice_home() / "qqbot" / "config.json"


def _flyingmouse_exe() -> Path:
    """格式转换程序 FlyingMouse Format 的 exe 路径。

    **这个程序不是本项目的一部分**：它是 GitHub 上的开源项目
    （LaoFeng-mouse/flyingmouse-format，作者 牢蜂/LaoFeng，非商用许可），
    本项目只是调用它的命令行。所以这里只做"找到它"，绝不去装它、改它。

    定位顺序（前一个不成立就看下一个，全不成立就返回第一个候选 ——
    由技能在界面上显示"不可用 + 原因"，而不是让程序起不来）：

      1. `FLYINGMOUSE_EXE` 环境变量（要写绝对路径）；
      2. `skills/convert/launcher.json` —— 飞鼠自己在「接入 Agent」里写的
         那份凭证（`{schemaVersion, executable, args}`），照它的约定读，
         用户从别处接过来就能直接用，不用重新配一遍；
      3. 常见安装位置：本机绿色版、LOCALAPPDATA 与 ProgramFiles 下的标准安装目录。

    为什么把"本机绿色版"也写进来：它是这台机器上真实存在的那一份，
    开箱可用比"什么都让用户配"更重要；但**它不是必须的** ——
    换台机器填个环境变量就行，代码不用改。
    """
    raw = (os.getenv("FLYINGMOUSE_EXE") or "").strip().strip('"')
    if raw:
        return Path(raw).expanduser()

    # 飞鼠「接入 Agent」写出来的凭证：只读 executable，别的一概不管
    try:
        cfg_file = _skills_root() / "convert" / "launcher.json"
        if cfg_file.is_file():
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            exe = str(data.get("executable") or "").strip()
            if exe and Path(exe).is_absolute():
                return Path(exe)
    except (OSError, ValueError):
        pass                     # 凭证坏了就当没有，继续往下找

    candidates = [Path(r"D:/有用的/文件转换/FlyingMouse Format（飞鼠格式）最新版/FlyingMouse Format.exe")]
    for env, *rest in (("LOCALAPPDATA", "Programs"), ("PROGRAMFILES",), ("PROGRAMFILES(X86)",)):
        base = (os.getenv(env) or "").strip()
        if base:
            candidates.append(Path(base).joinpath(*rest, "FlyingMouse Format", "FlyingMouse Format.exe"))
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return candidates[0]


def _find_exe(env_name: str, *candidates: str) -> Path:
    """按"环境变量 → 给定候选路径 → PATH"找一个外部程序。

    只做定位，不下载、不安装、不改它 —— 这几个程序都是别人写的（见
    `skills/media/NOTICE.md`），本项目只调用它们的命令行。
    """
    import shutil as _shutil

    raw = (os.getenv(env_name) or "").strip().strip('"')
    if raw:
        return Path(raw).expanduser()

    for c in candidates:
        try:
            path = Path(c)
            if path.is_file():
                return path
        except OSError:
            continue
    # 退一步看 PATH（用户可能把它加进环境变量里了）
    name = Path(candidates[0]).name if candidates else ""
    found = _shutil.which(name) if name else None
    if found:
        return Path(found)
    return Path(candidates[0]) if candidates else Path("")


def _mpv_exe() -> Path:
    """mpv（音视频播放/裁剪/抓帧）。GitHub: mpv-player/mpv，GPL-2.0+。

    为什么用它而不是 ffmpeg：mpv 自带完整的 FFmpeg 库，一个 exe 就能
    探测媒体信息、按区间重编码输出、把每一帧写成图片 —— 少一个依赖。
    它做不到的是"无损流拷贝"，长片段裁剪会重编码（见 skills/media/prompt.md）。
    """
    return _find_exe(
        "MPV_EXE",
        r"D:/有用的/ffmpeg/mpv/mpv.exe",
        r"C:/Program Files/mpv/mpv.exe",
        r"C:/Program Files (x86)/mpv/mpv.exe",
    )


def _foobar_exe() -> Path:
    """foobar2000（音频播放）。官方站点 foobar2000.org，**闭源免费但非自由软件**。

    只用来"把音频交给用户听"：它的命令行是单实例的
    （`/play "文件"` 发给已在运行的实例），不产出文件、不参与任何处理。
    所以它**不是必需依赖** —— 没装时用 mpv 播放音频即可。
    """
    return _find_exe(
        "FOOBAR2000_EXE",
        r"D:/有用的/foobar2000/foobar2000.exe",
        r"C:/Program Files/foobar2000/foobar2000.exe",
        r"C:/Program Files (x86)/foobar2000/foobar2000.exe",
    )


def _skills_root() -> Path:
    """技能目录：默认程序旁边的 skills/（外置，用户可以自己加/删/改）。"""
    raw = (os.getenv("SKILLS_HOME") or "").strip().strip('"')
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (BASE_DIR / p)
    return BASE_DIR / "skills"


def _plugins_enabled() -> frozenset[str]:
    """启用的插件。三态，与 SKILLS 一致：

    - 没配（None）→ 各插件按 `plugin.json` 的 `default` 决定；
    - 写 `none` → 全关；
    - 其余 → 逗号分隔的白名单，只开列出来的。
    """
    raw = os.getenv("PLUGINS")
    if raw is None or not raw.strip():
        return frozenset()          # 空集合 = "没表态"
    text = raw.strip()
    if text.lower() in ("none", "-", "off"):
        return frozenset({"_none_"})
    return frozenset(x.strip() for x in text.split(",") if x.strip())


def _plugin_switch(name: str) -> frozenset[str]:
    """界面上的单插件开关：`PLUGINS_ON` / `PLUGINS_OFF`。

    为什么不复用 `PLUGINS`：那个是**全量语义**的白名单（不在表里就是关）。
    界面上点一下"停用"只该影响那一个插件，写进白名单的话，其它插件的默认状态
    就被一起冻结了 —— 用户只是想关掉一个，结果"以后再装的插件全都不生效"。
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return frozenset()
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _plugins_root() -> Path:
    """插件目录：默认程序旁边的 plugins/（外置，用户可以自己加/删/改）。

    和 `skills/` 并列但职责不同：skills 给模型加工具，plugins 给程序加行为
    （事件钩子、HTTP 接口、提示词片段、斜杠命令）。见 app/plugins.py。
    """
    raw = (os.getenv("PLUGINS_HOME") or "").strip().strip('"')
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (BASE_DIR / p)
    return BASE_DIR / "plugins"


def _opendesign_home() -> Path | None:
    """用户关联的 OpenDesign 安装目录；空 = 未关联。"""
    raw = (os.getenv("OPENDESIGN_HOME") or "").strip().strip('"')
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except OSError:
        return None


def _skills_enabled() -> frozenset[str]:
    """启用的技能（可以细到子项）。

    三态，别混：没配（None）→ 各技能按 skill.json 的 default 决定；
    写 `none` → 全关；其余 → 逗号分隔的白名单，每项是 `技能id` 或 `技能id:子项+子项`
    （例：`travel,teach:cpp` = 路线技能全开、教学只要 C++ 那门）。
    """
    raw = os.getenv("SKILLS")
    if raw is None or not raw.strip():
        return frozenset()          # 空集合 = "没表态"，由技能自身默认值决定
    text = raw.strip()
    if text.lower() in ("none", "-", "off"):
        return frozenset({"_none_"})
    return frozenset(x.strip() for x in text.split(",") if x.strip())


DEFAULT_READ_DIR = BASE_DIR / "workspace" / "data"
DEFAULT_WRITE_DIR = BASE_DIR / "workspace" / "output"
DEFAULT_READ_DIRS = (DEFAULT_READ_DIR,)
DEFAULT_WRITE_DIRS = (DEFAULT_WRITE_DIR,)


def _split_dirs(raw: str) -> list[str]:
    """多目录配置的写法：分号或换行分隔，也接受 JSON 数组。"""
    text = (raw or "").strip().strip('"')
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x) for x in data if str(x).strip()]
        except ValueError:
            pass
    return [x for x in re.split(r"[;\n]", text) if x.strip()]


def _path_list(name: str, legacy: str, default: tuple[Path, ...]) -> tuple[Path, ...]:
    """读一组目录：优先 `name`（多值），退回 `legacy`（单值），再退回默认。

    老配置只写了 `READ_DIR` 的用户不该因为升级而丢设置，所以两条都认。
    """
    for key in (name, legacy):
        items = _split_dirs(os.getenv(key) or "")
        if items:
            out: list[Path] = []
            for it in items:
                p = Path(it.strip().strip('"')).expanduser()
                p = p if p.is_absolute() else (BASE_DIR / p)
                if p not in out:
                    out.append(p)
            if out:
                return tuple(out)
    return default


# ── 个性化提示词 ───────────────────────────────────────────────
# 为什么不塞进 .env：提示词天然是多行的，而 .env 的 _env_value() 会把换行压成
# 空格（否则一个值会把后面的配置项顶掉）。单独放一个 JSON，写入/读取都干净，
# 手机同步接口也能原样取走。
CUSTOM_PROMPT_FILE = "custom_prompt.json"
CUSTOM_PROMPT_MAX = 8000


def custom_prompt_path(workspace: Path) -> Path:
    return Path(workspace) / CUSTOM_PROMPT_FILE


def read_custom_prompt(workspace: Path) -> tuple[str, bool]:
    """返回 (提示词, 是否与手机同步)。文件不存在/坏了就当作空提示词 + 默认同步。"""
    try:
        data = json.loads(custom_prompt_path(workspace).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return "", True
    if not isinstance(data, dict):
        return "", True
    prompt = data.get("prompt")
    if not isinstance(prompt, str):
        prompt = ""
    return prompt[:CUSTOM_PROMPT_MAX], bool(data.get("sync", True))


def write_custom_prompt(workspace: Path, prompt: str, sync: bool) -> None:
    text = str(prompt or "").strip()
    if len(text) > CUSTOM_PROMPT_MAX:
        raise ValueError(f"个性化提示词最多 {CUSTOM_PROMPT_MAX} 个字符")
    atomic_write_json(custom_prompt_path(workspace),
                      {"prompt": text, "sync": bool(sync)})


@dataclass(frozen=True)
class Config:
    api_key: str = (os.getenv("OPENAI_API_KEY") or "").strip()
    # 随包带的备用 Key：`OPENAI_API_KEY` 留空时用它，填了自己的就自动让位。
    # 这个字段存在的唯一理由是"把程序发给同伴，他没配也能直接跑" —— 代价写在
    # `.env.example` 和 `使用说明.txt` 里：它是明文、额度共用、谁都能提取出来。
    fallback_api_key: str = (os.getenv("FALLBACK_API_KEY") or "").strip()
    # 修错助手：默认用一把**长期免费**的模型（智谱 GLM-4.7-Flash），和主对话分开。
    # 为什么默认不用主对话的模型：报错往往就出在主链路上，拿同一个模型去解释它，
    # 思考方式和知识面都一样，容易一起错；分开还能省主模型的额度。
    # fix_mode: free=免费的 GLM-4.7-Flash / main=跟随主对话 / custom=自己填一套
    fix_mode: str = (os.getenv("FIX_MODE") or "free").strip().lower()
    fix_api_key: str = (os.getenv("FIX_API_KEY") or "").strip()
    fix_base_url: str = (os.getenv("FIX_BASE_URL") or "").strip()
    fix_model: str = (os.getenv("FIX_MODEL") or "").strip()
    base_url: str = (os.getenv("OPENAI_BASE_URL") or "https://api.deepseek.com/v1").strip()
    model: str = (os.getenv("MODEL") or "deepseek-chat").strip()
    temperature: float = _float("TEMPERATURE", 0.2)
    # 复读抑制：frequency 管"同一个词/短语反复出现"，presence 管"同一个话题反复绕"。
    # 只作用于自由文本（收尾总结/联网作答），不作用于规划 JSON 和工具参数，
    # 避免把 JSON 键名或工具名压低。设为 0 可完全关闭。
    frequency_penalty: float = _float("FREQUENCY_PENALTY", 0.3)
    presence_penalty: float = _float("PRESENCE_PENALTY", 0.2)

    # 规划阶段的输出预算（tokens）。教案、计划这类长文是写在规划 JSON 里的，
    # 2400 只够一千六七百字 —— 一旦被截断，整份 JSON 得重写一遍，
    # 实测就是这样把一次 70 秒的调用拖成了 280 秒还不返回。
    # 这个模型带推理：实测一次写教案要 9900 字推理 + 4500 字正文，
    # 合起来接近 8000 tokens 的边 —— 卡在边上就会反复重写。
    # 给到 16000（网关实测接受 32000），空间翻倍，代价只是"没用到也不收费"。
    plan_max_tokens: int = _int("PLAN_MAX_TOKENS", 16000, 1024, 32000)
    # 单次请求最多等多久（秒）。带推理的模型写长文实测要 5~6 分钟，
    # 超时必须比它宽，否则好不容易生成的内容会被自己掐断。
    llm_timeout: float = _float("LLM_TIMEOUT", 900.0)
    # 单价（元 / 百万 token），只用于界面上估个花费。默认 0 = 只显示 token 数、
    # 不显示金额 —— 很多网关是包月/校内额度，硬换算成钱反而误导。
    price_in: float = _float("PRICE_IN", 0.0)
    price_out: float = _float("PRICE_OUT", 0.0)
    # 执行模型（SUB_* 那套）的单价。默认 -1 = 沿用上面那一对；显式填 0 表示
    # 这一侧不单独计费（校内额度 / 包月）。为什么要分开：Orchestrator 架构里
    # 规划模型与执行模型可以是两个模型，用一个价套两边算出来的金额必然是错的。
    price_in_sub: float = _float("PRICE_IN_SUB", -1.0)
    price_out_sub: float = _float("PRICE_OUT_SUB", -1.0)
    # 单次规划的**硬**上限（秒）。0 = 不限时（现在的默认）。
    # 为什么默认关掉：教学这类技能的规划天然要几分钟（写整门课的教案），
    # 240 秒会把本来能成的任务掐死。不限时以后由下面的 `plan_check_s` 接手：
    # 到点看模型有没有方向，有就接着做，没有就把选择权交给用户。
    # 想回到"到点就放弃"的老行为，把这里设成正数即可。
    plan_timeout: float = _float("PLAN_TIMEOUT", 0.0)
    # 规划跑到这么久还没结果，就检查一次"它到底有没有方向"（秒）。
    # 0 = 不检查（只保留 60 秒那句"还在想"）。检查结果三选一：
    #   已定方向 → 发一条提示，继续等，下一个间隔再查；
    #   还看不出 → 弹窗让用户选「继续等 / 先给个粗计划 / 停下来」，并可自己写一句。
    plan_check_s: float = _float("PLAN_CHECK_S", 240.0)
    # 规划超过这么久还没结果，就先发一条"还在想"的提示（不是失败）。
    # 规划平均 45 秒、上限 240 秒，中间一声不吭，用户只能盯着转圈。
    plan_hint_s: float = _float("PLAN_HINT_S", 60.0)
    # 计划缓存：同一个任务、同一批数据、同一套工具，第二次直接复用上次的计划。
    # 规划是整轮里最贵的一段（实测 12~35 秒，复杂任务 130~215 秒），
    # 而它对"任务 + 数据 + 工具"是确定的 —— 重复跑没必要重想一遍。
    # 数据文件的 mtime/大小会进缓存键，改了数据自动失效。
    plan_cache: bool = (os.getenv("PLAN_CACHE") or "1").strip() in ("1", "true", "yes")
    # 提示词布局（2026-11-23）：静态内容（工具清单 + 数据环境）放最前，
    # 动态内容（当前时间 / 用户任务 / 会话记忆）放最后。两个理由：
    # ① 前缀缓存按"从头开始逐字相同"命中 —— 一个动态字符放在前面，后面几千字全失效；
    # ② 指令放在结尾的注意力更强（长上下文里中间段最容易被忽略）。
    # 万一某个模型对顺序敏感、计划质量有变化，设为 0 就回到老顺序。
    prompt_cache_first: bool = (os.getenv("PROMPT_CACHE_FIRST") or "1").strip() in (
        "1", "true", "yes")
    # 收尾怎么给：model = 再叫一次模型写总结（默认，最自然）；
    # brief = 直接用最后一步的结论拼一句（省 6~17 秒，但语气更"工具味"）。
    # 网关慢、或任务本身就是"给我个数"的时候，brief 更划算。
    summary_mode: str = (os.getenv("SUMMARY_MODE") or "model").strip().lower()
    # 跑完提醒：任务栏闪 + 一声提示音。声音可关（开会/戴耳机时很吵），
    # 闪任务栏不吵人，所以一直保留。
    notify_sound: bool = (os.getenv("NOTIFY_SOUND") or "1").strip() in ("1", "true", "yes")

    # ── 朗读：把回复交给本机的 GPT-SoVITS 语音克隆服务（2026-11-01）──
    # 那套服务不是本项目的：是用户给 QQ 机器人搭的（见 app/voice.py 开头）。
    # 默认开 —— 装了就是想要；服务没起时点「朗读」会直接说清怎么启动它。
    voice_enabled: bool = (os.getenv("VOICE") or "on").strip().lower() not in (
        "0", "off", "no", "false")
    voice_service: str = (os.getenv("VOICE_SERVICE")
                          or "http://127.0.0.1:9880").strip().rstrip("/")
    # 机器人的安装根目录（下面有 qqbot/config.json 与 tts/refs）。声线配置**不复制**，
    # 直接读它的 —— 换录音、调推理参数两边同时生效。
    voice_home: Path = _voice_home()

    # ── 出网脱敏（2026-11-05）──
    # 默认开：手机号/身份证/银行卡/邮箱先换成 <P1> 再发给模型，回答回来再还原。
    # 映射只在一次请求的内存里，磁盘上没有表。关掉之后请求里就是原文 ——
    # 除非你确定数据完全不敏感，否则别关。
    redact: bool = (os.getenv("REDACT") or "on").strip().lower() not in (
        "0", "off", "no", "false")
    # 额外的敏感词表（客户名、公司名、项目代号…），一行一个，长的优先匹配。
    # 空 = 只用内置的四类规则。
    redact_extra: str = (os.getenv("REDACT_EXTRA") or "").strip()
    voice_config: Path = _voice_config_path()
    # 默认声线：留空 = 用机器人配置里的 clone.default_style
    voice_style: str = (os.getenv("VOICE_STYLE") or "").strip()
    # 新回复自动朗读（默认关：突然出声比点一下烦）
    voice_auto: bool = (os.getenv("VOICE_AUTO") or "0").strip() in ("1", "true", "yes")
    # 一次最多念多少字。整篇报告念出来要好几分钟，前几百字足够听个概要
    voice_max_chars: int = _int("VOICE_MAX_CHARS", 300)
    # 语速：0 = 跟随语音服务配置里的 speed_factor（qqt 那边调好的值），
    # 否则用这个数（0.5~1.5）。**默认 0 是有意的**：那套参数是按参考音频调过的，
    # 我们一上来改成 1.0 就会把音色和节奏一起改掉。
    voice_speed: float = _float("VOICE_SPEED", 0.0)
    # 播放音量 0~100（只影响本机播放，不改合成的音频）
    voice_volume: int = _int("VOICE_VOLUME", 100, 0, 100)
    # 合成失败自动重试几次。只对"临时故障"重试（服务 5xx / 连断 / 超时），
    # 参考音频不合格这种 400 重试一百次也一样，不白等。
    voice_retry: int = _int("VOICE_RETRY", 1)
    # 服务没在跑时，写唤醒文件请 watchdog 拉起它（机器人那边实现了这个握手）
    voice_wake: bool = (os.getenv("VOICE_WAKE") or "1").strip() in ("1", "true", "yes")
    voice_wake_wait: float = _float("VOICE_WAKE_WAIT", 90.0)
    # 合成结果缓存：同一句话重播不再占几秒显存
    voice_cache_dir: Path = BASE_DIR / "data" / "voice"

    # ── edge-tts（微软在线合成，另一条链路）──────────────────────────────
    # 这几项是**调试区的全局覆盖**：留空 = 用每条声线自己的预置值。
    # 填了就对所有 edge 声线生效（音色本身仍按声线选，见 app/edge.py）。
    voice_edge_voice: str = (os.getenv("VOICE_EDGE_VOICE") or "").strip()
    voice_edge_rate: str = (os.getenv("VOICE_EDGE_RATE") or "").strip()
    voice_edge_pitch: str = (os.getenv("VOICE_EDGE_PITCH") or "").strip()
    voice_edge_volume: str = (os.getenv("VOICE_EDGE_VOLUME") or "").strip()
    # 调试区是否展开（只是界面记忆，不影响合成）
    voice_edge_debug: bool = (os.getenv("VOICE_EDGE_DEBUG") or "1").strip() in (
        "1", "true", "yes")

    # 无模型模式：走内置规则规划器，用于离线演示与自测
    mock: bool = (os.getenv("MOCK_LLM") or "0").strip() in ("1", "true", "yes")

    # 调试开关：置 1 后所有模型调用直接失败（不发出请求），用来验证
    # 「调不通时界面怎么提示、降级怎么走」。只在自测/演示时临时打开，正常使用保持 0。
    force_llm_fail: bool = (os.getenv("LLM_FORCE_FAIL") or "0").strip() in ("1", "true", "yes")

    port: int = _int("PORT", 8000, 1, 65535)
    max_steps: int = _int("MAX_STEPS", 12, 1, 60)
    # 单轮的墙钟上限（秒）。0 = 不限。步数上限管不住"一步挂很久"的情况
    # （网关慢、模型空转），所以再加一道时间闸门：到点正常收尾，断点快照还在，
    # 用户说「继续」能接着做 —— 比卡在那儿转圈好（2026-11-23）。
    max_wall_s: float = _float("MAX_WALL_S", 900.0)
    # 单轮的金额上限（元）。0 = 不限。只有填了 PRICE_IN / PRICE_OUT 才生效 ——
    # 没填单价就估不出钱，这时不拦（硬拦只能拍脑袋）。
    max_cost: float = _float("MAX_COST", 0.0)
    # 模型的上下文窗口（token）。只用来算"这段对话占了窗口多少"，
    # 填错只影响那个百分比，不影响任何功能。默认 128k：现在的模型大多在这个量级。
    context_window: int = _int("CONTEXT_WINDOW", 128000)
    max_replans: int = _int("MAX_REPLANS", 2, 0, 10)

    # ── 会话压缩（2026-11-02）──
    # 长期会话不新开：旧上下文换成摘要，接着在原会话里聊。
    # 三档：隔了 COMPACT_AFTER_HOURS 的旧段 → 压缩/丢弃；
    #       占用到 COMPACT_AT → 压前面一大截；
    #       已经压过还到 COMPACT_HARD_AT → 整段总结。
    # 为什么用比例而不是绝对 token：不同模型窗口差 8 倍（8K 本地小模型 / 1M Gemini），
    # 写死一个数在某些模型上等于没压，在另一些上会把上下文削光。
    compact: bool = (os.getenv("COMPACT") or "1").strip() not in ("0", "false", "no")
    compact_after_hours: float = _float("COMPACT_AFTER_HOURS", 6.0)
    compact_at: float = _float("COMPACT_AT", 0.80)
    compact_hard_at: float = _float("COMPACT_HARD_AT", 0.90)

    # ── 多智能体：并行执行（2026-10-31）──
    # 主 AI 规划时给"确实互不依赖"的步骤标 `parallel`，执行器把同一批并行步骤
    # 分给多个"从 AI"同时跑，跑完主 AI 汇总接着做后面的。
    #
    # **默认关闭**，因为收益取决于"工具占总时长的比例"，而我们默认的场景里它很小：
    #   · 实测 6 个 17MB 的 csv 并行读：**工具段墙钟 1.47s → 1.15s（快 22%）**；
    #     注意单步耗时是 236ms → 517ms（争抢资源确实变慢了），但三步重叠起来整体是赚的。
    #   · 可一次任务里模型要占 70s 里的 95%，省下的 0.3s 用户根本感觉不到；
    #   · xlsx 因为 openpyxl 是纯 Python、全程持 GIL，并行比值 1.01~1.06x（基本没收益）；
    #   · 真正能受益的是"等外部 I/O"的工具（联网、外部程序），
    #     而它们因为授权/风控/共享锁被排除在批次之外。
    # 表特别大、或将来接入远程 API 时打开（`PARALLEL=1`）就划算了。
    parallel: bool = (os.getenv("PARALLEL") or "0").strip() in ("1", "true", "yes")
    # 同时最多几个从 AI。默认 3：常见网关对同一把 Key 的并发多在 2~5 之间，
    # 再高容易被 429 打回，反而比串行更慢。
    parallel_max: int = _int("PARALLEL_MAX", 3, 1, 8)
    # 从 AI 的凭据：**留空就逐项继承主 AI**（同一把 Key、同一个地址与模型）。
    # 想用另一把 Key 分摊额度时只填 SUB_API_KEY 即可，地址与模型跟着 Key 的提供方走。
    sub_api_key: str = (os.getenv("SUB_API_KEY") or "").strip()
    sub_base_url: str = (os.getenv("SUB_BASE_URL") or "").strip()
    sub_model: str = (os.getenv("SUB_MODEL") or "").strip()
    # 从 AI 拿到失败结果后，允许它重新决定参数/换工具的次数。0 = 只执行不纠错。
    sub_retries: int = _int("SUB_RETRIES", 1)
    # 子任务最多等多久（秒）。**熔断**，不是"希望它快"：
    # 推理模型有时 5 秒给答案、有时 200 秒还在内部推理（token 预算全烧在推理上），
    # 提示词管不了 —— 实测把任务收窄成"固定三步"反而更慢（88s，5 次里 3 次超 120s）。
    # 所以给它一个上限：到点就放弃这次子任务，主 AI 走普通步骤，用户不至于干等。
    sub_timeout: float = _float("SUB_TIMEOUT", 75.0)
    # 子智能体（spawn_task）要不要启用。**默认关**，原因见下面的实测：
    #   · 机制是通的：主 AI 会自己判断该不该拆（简单任务不拆、多份报告才拆成 3 个），
    #     3 个子任务并行时模型调用确实重叠（实测 3 个并发调用 29.5s → 6.1s）；
    #   · **但延迟不可预测**：同一个子任务可能 5 秒返回，也可能 200 秒还没吐出一个字
    #     （推理模型把 token 预算全用在内部推理上，finish_reason=length、正文为空）；
    #   · 对"点一下就等结果"的桌面程序，这种不确定性比慢更糟。
    # 打开方式：PARALLEL_DELEGATE=1（设置页也有开关），适合"分头做几件重活"的任务。
    # 主 AI 决定要不要拆成多个 spawn_task，拆了就说明它们可以同时做。
    parallel_delegate: bool = (os.getenv("PARALLEL_DELEGATE") or "0").strip() in ("1", "true", "yes")
    # 联网工具要不要也并行（2026-10-31）。
    # 默认 0：联网步骤要先经用户确认，而且 12306 这类站有风控 —— 几条线同时打过去
    # 有被封 IP 的风险，演示时被封就得等几十分钟。实测路线程序本身能并发
    # （两次并发 3.3s vs 串行 5.6s），所以技术上可行，只是风险要用户自己权衡。
    # 打开后语义是"本次运行已授权过联网，之后同批的联网步骤不再逐个问"。
    parallel_net: bool = (os.getenv("PARALLEL_NET") or "0").strip() in ("1", "true", "yes")

    # ── 多机器人（2026-11-22）：Orchestrator 式「规划 / 执行」双模型分工 ──
    # classic      = 原来的「主 AI + 从 AI」多智能体（app/executor.py）
    # orchestrator = 新架构（app/orchestrator.py）：规划/复核走主模型，
    #                执行侧的模型调用（步骤自救、并行批、子任务、收尾汇总）
    #                统一走 SUB_* 那套凭据。接线在 api/runs.py::_run_thread。
    # 注意：这是**架构开关**不是凭据开关 —— 执行模型就是「从 AI 的凭据」那一栏，
    # 不再单独引第三套 Key，避免出现两处配置指哪个都说不清的场面。
    agent_arch: str = (os.getenv("AGENT_ARCH") or "classic").strip().lower() or "classic"
    # 是否启用规划器。关掉后不调用独立规划模型，直接用执行模型完成整个任务
    # （仍然走执行侧的模型/工具循环，只是不再有「规划 → 执行 → 复核」分工）。
    orch_planner: bool = (os.getenv("ORCH_PLANNER") or "1").strip() in ("1", "true", "yes")
    # 跑完之后要不要让规划模型复核一遍结果（Antigravity 的 "planner steps back in"）。
    # 每轮至多多两次规划模型调用（复核一次 + 补步后不再复核）；离线模式自动跳过。
    orch_verify: bool = (os.getenv("ORCH_VERIFY") or "1").strip() in ("1", "true", "yes")
    # 规划 / 执行模型在 models.json 里的 id。空 = 沿用旧行为：
    # 规划用当前主模型，执行用 SUB_*（留空则继承主模型）。
    # 存 id 而不是整套 Key：模型库改一条，这里自动跟着换，不会存两份过期的凭据。
    orch_planner_model: str = (os.getenv("ORCH_PLANNER_MODEL") or "").strip()
    orch_worker_model: str = (os.getenv("ORCH_WORKER_MODEL") or "").strip()

    # ── 远程访问（2026-11-26 M0）：手机 / 局域网浏览器连电脑上的 LAser ──
    # 默认关：开着才绑 0.0.0.0（desktop.py 按 True/False 选 host，需重启生效）。
    # 配对码是会话签名的密钥本身 —— 换一把等于把所有已连接设备踢下线。
    remote_access: bool = (os.getenv("REMOTE_ACCESS") or "0").strip() in ("1", "true", "yes")
    # 远程访问必须加密：默认只允许 HTTPS（直接 TLS 或本机反代）。
    # 没有证书时会退回只绑 127.0.0.1，交给 Tailscale/Caddy/nginx 终止 TLS。
    remote_https_only: bool = (os.getenv("REMOTE_HTTPS_ONLY") or "1").strip() in (
        "1", "true", "yes")
    # 自动 TLS：没有手动证书时，启动时生成本机 CA + leaf。
    # 手动 REMOTE_TLS_CERT/KEY 仍然优先，保留高级用户覆盖能力。
    remote_tls_auto: bool = (os.getenv("REMOTE_TLS_AUTO") or "1").strip() in (
        "1", "true", "yes")
    remote_tls_cert: str = (os.getenv("REMOTE_TLS_CERT") or "").strip()
    remote_tls_key: str = (os.getenv("REMOTE_TLS_KEY") or "").strip()
    # LAN 直连的固定端口。随机端口会让手机保存的地址下次启动失效。
    remote_lan_port: int = _int("REMOTE_LAN_PORT", 8443, 1024, 65535)
    # auto = 同网优先 LAN，跨网切 Tailscale；lan = 只 LAN；tailscale = 只 Tailscale
    remote_mode: str = (os.getenv("REMOTE_MODE") or "auto").strip().lower() or "auto"
    # 程序自动配置的 Tailscale Serve 端口；0 = 还没启用。
    remote_tailscale_port: int = _int("REMOTE_TAILSCALE_PORT", 0, 0, 65535)
    # 启用时指向的内部 HTTP 端口；关闭 Serve 时要用同一个 target。
    remote_tailscale_internal_port: int = _int(
        "REMOTE_TAILSCALE_INTERNAL_PORT", 0, 0, 65535)
    # 留空时第一次「保存/生成」会自动造一把（空密钥的 HMAC 等于没锁门，不允许）。
    remote_token: str = (os.getenv("REMOTE_TOKEN") or "").strip()

    # 规划超过这么多秒还没出结果，就在思考流里插一句"别干等，可以听会儿歌"。
    # 0 表示关掉。默认 6 秒：普通任务 2~3 秒就规划完了，插话反而吵；
    # 真正慢的（查路线、翻大表）通常 10 秒以上，正好卡在"开始怀疑卡死"之前。
    wait_hint_s: float = _float("WAIT_HINT_S", 6.0)
    # 上面那句提醒的总开关。关掉 = 规划再慢也不插话（思考照常流式显示）。
    wait_hint: bool = (os.getenv("WAIT_HINT") or "1").strip() in ("1", "true", "yes")
    # 提醒里要不要推荐"去听音乐"。
    # 和总开关分开是有意的：想知道"它没卡死"和想被安利一个音乐入口，是两件事 ——
    # 关掉这个就只说"还在处理，我这边不会停"，不再提右上角那个图标。
    wait_hint_music: bool = (os.getenv("WAIT_HINT_MUSIC") or "1").strip() in ("1", "true", "yes")

    # ── 本地小模型（Sub-LAser）：三个判别功能的本地化 ──────────────
    # 总开关。关的时候三个功能都走原来的路（云端压缩 / 不归因 / 不做等价判定），
    # 一条命令都不往 8791 发 —— 用户不开就不该有任何后台进程。
    local_ai: bool = (os.getenv("LOCAL_AI") or "0").strip() in ("1", "true", "yes")
    # 各功能的独立开关。为什么分开：这三条的成本和风险完全不同 ——
    # 压缩是每轮都要跑的（省 token 明显），归因只在失败时用（省的是排查时间），
    # 等价判定默认不在主链路（开了会多等 170ms 换一次可能的缓存命中）。
    local_ai_compress: bool = (os.getenv("LOCAL_AI_COMPRESS") or "1").strip() in ("1", "true", "yes")
    local_ai_diagnose: bool = (os.getenv("LOCAL_AI_DIAGNOSE") or "1").strip() in ("1", "true", "yes")
    local_ai_equiv: bool = (os.getenv("LOCAL_AI_EQUIV") or "0").strip() in ("1", "true", "yes")
    # 放到 CPU 上的百分比。**0 = 自动挡**（交给推荐值），1 = 几乎全在显卡，100 = 全在 CPU。
    # 默认给自动：100 是"全在内存"，既慢又占 7.6 GB 内存，不该是第一次打开的样子。
    local_ai_cpu_pct: int = _int("LOCAL_AI_CPU_PCT", 0, 0, 100)
    # CPU 侧线程数。同样 0 = 自动挡；显式值由 localai 夹到 1..(总线程-4)。
    local_ai_threads: int = _int("LOCAL_AI_THREADS", 0, 0, 256)
    # 推理设备：auto（有独显用独显）/ dgpu / igpu / cpu
    local_ai_target: str = (os.getenv("LOCAL_AI_TARGET") or "auto").strip().lower()
    # 后端：auto（有 ollama 模型就用它）/ ollama / service（内置 Sub-LAser 服务）。
    # 默认 auto：ollama 常驻、秒级加载，先用它；没有模型再回落到内置服务。
    local_ai_backend: str = (os.getenv("LOCAL_AI_BACKEND") or "auto").strip().lower()
    # ollama 的 HTTP 地址（默认本机 11434）。
    local_ai_ollama_url: str = (os.getenv("LOCAL_AI_OLLAMA_URL") or "http://127.0.0.1:11434").strip()
    # 指定 ollama 里的模型名（含 tag）。留空 = 自动挑：名字带 laser > 带 gemma > 第一个。
    local_ai_ollama_model: str = (os.getenv("LOCAL_AI_OLLAMA_MODEL") or "").strip()
    # 服务端口。换端口时要和 Sub-LAser 那边一致，这里只存不猜。
    local_ai_port: int = _int("LOCAL_AI_PORT", 8791, 1024, 65535)
    # 启动程序时要不要顺手把服务拉起来（用户没开总开关时无效）。
    local_ai_autostart: bool = (os.getenv("LOCAL_AI_AUTOSTART") or "0").strip() in ("1", "true", "yes")
    # 关程序时保留服务？留着的话下次启动秒级复用（省掉 30 秒读权重），
    # 代价是 LAser 关掉后它仍占着 3~4 GB 显存。默认不留。
    local_ai_keep_alive: bool = (os.getenv("LOCAL_AI_KEEP_ALIVE") or "0").strip() in ("1", "true", "yes")
    # Sub-LAser 仓库位置。留空 = 自动找（程序旁边 → 上级目录 → F:/sub-LAser/Sub-LAser）。
    local_ai_home: str = (os.getenv("LOCAL_AI_HOME") or "").strip()

    # 跨支线跳转的滚动动效（2026-10-30）。关掉就退回"直接跳过去"。
    # 纯界面偏好，但和别的开关一样落在 .env 里：同伴拿到同一个包，默认值一致。
    fx_scroll: bool = (os.getenv("FX_SCROLL") or "1").strip() in ("1", "true", "yes")
    # 减速阶段"滚过头一点再退回来"。关掉是干净地停在目标上（有人会晕这个回弹）。
    fx_overshoot: bool = (os.getenv("FX_OVERSHOOT") or "1").strip() in ("1", "true", "yes")

    # 联网策略：ask（每次问）/ always（记住允许）/ never（禁止）
    net_consent: str = (os.getenv("NET_CONSENT") or "ask").strip().lower() or "ask"
    search_provider: str = (os.getenv("SEARCH_PROVIDER") or "").strip().lower()
    search_key: str = (os.getenv("SEARCH_API_KEY") or "").strip()
    # 允许抓内网地址（校园网/公司内网站点会解析到 10.x、192.168.x）。
    # 默认关闭：本机回环地址无论开关如何都拒绝。
    net_allow_local: bool = (os.getenv("NET_ALLOW_LOCAL") or "0").strip() in ("1", "true", "yes")
    # Clash/Mihomo/sing-box 的 fake-IP（198.18.0.0/15）：开着代理时 DNS 会把
    # 公网域名解析成这个段。允许它只放行“代理哨兵”，回环/RFC1918/云元数据
    # 仍照旧拦截；要彻底关闭可设 NET_ALLOW_PROXY=0。
    net_allow_proxy: bool = (os.getenv("NET_ALLOW_PROXY") or "1").strip() in ("1", "true", "yes")

    root: Path = BASE_DIR
    workspace: Path = BASE_DIR / "workspace"
    # 工作区两半：读区只读、写区可写，各自**可以是多个目录**。
    # 界面「设置 → 工作区」里增删，.env 里写 READ_DIRS / WRITE_DIRS（分号分隔），
    # 老的单值 READ_DIR / WRITE_DIR 仍然认。
    read_dirs: tuple[Path, ...] = _path_list("READ_DIRS", "READ_DIR", DEFAULT_READ_DIRS)
    write_dirs: tuple[Path, ...] = _path_list("WRITE_DIRS", "WRITE_DIR", DEFAULT_WRITE_DIRS)
    # 读区与写区**重叠**时（界面上的「工作区」设置是拒绝这种配置的，只有手改 .env
    # 才会出现）怎么对待"运行前就存在的文件"：
    #   backup（默认）= 改写前先备份到 runs/<run_id>/backup/，收尾列出改动清单
    #   deny         = 直接拒绝改写原件，只允许新建（最严）
    #   allow        = 不加保护（老行为，自己承担后果）
    # 为什么默认是 backup 而不是 deny：deny 会让"就想让它在我的项目里改一份脚本"的
    # 用法直接报错；backup 既能改，又不会让原件真的丢掉。
    source_write: str = (os.getenv("SOURCE_WRITE") or "backup").strip().lower() or "backup"
    web_dir: Path = RESOURCE_DIR / "web"
    env_path: Path = ENV_PATH
    log_path: Path = LOG_PATH
    # 外部程序「路线程序」的所在目录（route_plan 工具会 import 它的 planner.py）
    route_home: Path = _route_home()
    # 外部程序「格式转换」的 exe（FlyingMouse Format，开源非商用，见 skills/convert）
    flyingmouse_exe: Path = _flyingmouse_exe()
    # 单次格式转换最多等多久（秒）。视频转码/大 PDF 慢，给得比普通工具宽。
    convert_timeout: float = _float("CONVERT_TIMEOUT", 900.0)
    # 外部程序「音视频处理」的两个 exe（mpv 必需，foobar2000 只用于试听）
    mpv_exe: Path = _mpv_exe()
    foobar_exe: Path = _foobar_exe()
    # 单次音视频操作最多等多久（秒）。裁剪是重编码，长片段慢。
    media_timeout: float = _float("MEDIA_TIMEOUT", 1200.0)
    # 技能目录与启用列表（技能是外置的独立目录，见 app/skills.py）
    skills_root: Path = _skills_root()
    # 插件目录（外置；插件给程序加行为，见 app/plugins.py）
    plugins_root: Path = _plugins_root()
    plugins_enabled: frozenset[str] = _plugins_enabled()
    # 界面上单个插件的开关（设置 → 插件 → 启用/停用）。优先级高于 plugins_enabled：
    # 这是用户刚点的，比配置文件里的白名单更新。
    plugins_on: frozenset[str] = _plugin_switch("PLUGINS_ON")
    plugins_off: frozenset[str] = _plugin_switch("PLUGINS_OFF")
    # 插件市场：从 dsh 社区目录下载插件（见 app/market.py）。
    # 关掉它不影响已装的插件，只是不联网、不显示"可下载"那一块。
    plugins_market: bool = (os.getenv("PLUGINS_MARKET") or "1").strip() in ("1", "true", "yes")
    # 目录地址。留空用官方；国内镜像/自建索引改这一项即可。
    plugins_market_url: str = (os.getenv("PLUGINS_MARKET_URL") or "").strip()
    # 装一个插件最多等多久（秒）。下载 + 解包，大仓库会慢，但不能无限等。
    plugin_install_timeout: float = _float("PLUGIN_INSTALL_TIMEOUT", 180.0)
    # dsh 插件用哪种宿主：auto = 找到 dsh 包就用真内核，否则兼容层；
    # on = 必须真内核（起不来就报错，不偷偷降级）；off = 只用兼容层（不起 Node 内核）。
    # 为什么给用户这个开关：真内核要拉 300 多个 dsh 包、启动慢几秒，
    # 而只装纯逻辑插件的人根本用不上它 —— 反过来，依赖 dsh 服务的人
    # 又不能接受"悄悄退回兼容层后插件看起来正常、其实全空转"。
    plugin_kernel: str = (os.getenv("PLUGIN_KERNEL") or "auto").strip().lower()
    # 给插件子进程的额外环境变量（见 parse_plugin_env）
    plugin_env: dict = field(default_factory=lambda: parse_plugin_env(os.getenv("PLUGIN_ENV", "")))
    # OpenDesign 桥接：用户选中的安装目录 + 本地 daemon 地址。空目录 = 未关联。
    opendesign_home: Path | None = _opendesign_home()
    opendesign_daemon_url: str = (
        (os.getenv("OPENDESIGN_DAEMON_URL") or "http://127.0.0.1:7456").strip()
    )
    skills_enabled: frozenset[str] = _skills_enabled()
    # 运行/缓存目录覆盖：自测和 benchmark 必须能指向临时目录。
    runs_dir_override: Path | None = _path_override("RUNS_DIR")
    preview_cache_override: Path | None = _path_override("PREVIEW_CACHE_DIR")
    # 保留策略：用户 run 默认 30 天 / 最近 100 条；缓存/版本更短。
    run_keep_days: int = _int("RUN_KEEP_DAYS", 30, 1, 3650)
    run_keep_count: int = _int("RUN_KEEP_COUNT", 100, 1, 10000)
    preview_keep_days: int = _int("PREVIEW_KEEP_DAYS", 2, 1, 365)
    preview_keep_items: int = _int("PREVIEW_KEEP_ITEMS", 20, 1, 1000)
    ppt_versions_keep: int = _int("PPT_VERSIONS_KEEP", 10, 1, 1000)
    ppt_versions_days: int = _int("PPT_VERSIONS_DAYS", 30, 1, 3650)
    # 默认不写 plan.json / board.json / token 级 trace；排错时再打开。
    run_debug: bool = _env_flag("RUN_DEBUG")
    frozen: bool = FROZEN
    created_env: bool = _CREATED_ENV

    @property
    def read_dir(self) -> Path:
        """第一个读区。老代码/老测试还在用它，多目录时只有"主"读区的语义。"""
        return self.read_dirs[0]

    @property
    def write_dir(self) -> Path:
        return self.write_dirs[0]

    @property
    def data_dir(self) -> Path:
        """读区的别名（老代码与自测都还在用这个名字）。"""
        return self.read_dirs[0]

    @property
    def runs_dir(self) -> Path:
        """运行记录固定放在程序目录下，**不跟着读区/写区走** ——
        否则用户把读区指到一个共享盘，trace 就跟着外泄了。

        自测/benchmark 可用 RUNS_DIR 或 runs_dir_override 指向临时目录。
        """
        return self.runs_dir_override or (self.workspace / "runs")

    @property
    def preview_cache_dir(self) -> Path:
        return self.preview_cache_override or (self.workspace / "preview_cache")

    @property
    def custom_prompt(self) -> str:
        """用户长期偏好；附加在系统提示词后面，不替代工具/安全规则。"""
        return read_custom_prompt(self.workspace)[0]

    @property
    def custom_prompt_sync(self) -> bool:
        """默认与手机同步；关掉后手机保留自己的提示词。"""
        return read_custom_prompt(self.workspace)[1]

    @property
    def default_paths(self) -> bool:
        return (self.read_dirs == DEFAULT_READ_DIRS
                and self.write_dirs == DEFAULT_WRITE_DIRS)

    def ensure_dirs(self) -> None:
        for d in (self.workspace, *self.read_dirs, *self.write_dirs, self.runs_dir,
                  self.preview_cache_dir, self.voice_cache_dir):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def own_key(self) -> str:
        """用户**自己填的** Key。模板里的 `sk-xxxx` 占位不算填了。"""
        own = (self.api_key or "").strip()
        return "" if own.startswith("sk-xxxx") else own

    # 插件提供的模型（`kernel://<插件id>`）不发真请求：本程序自己的门面
    # 把 OpenAI 协议翻成 dsh 的适配器调用，中间不过任何网关，所以**不需要 Key**。
    # 但"没有 Key"这件事在上层有好几处判断（ready / key_source / 界面提示），
    # 不给它一个占位值的话，整条链路会在第一道门就被拦下 —— 报的还是一句
    # "还没接入大模型"，看起来像用户没配置。
    PLUGIN_KEY = "laser-kernel"

    @property
    def is_plugin_model(self) -> bool:
        return str(self.base_url or "").startswith("kernel://")

    def key(self) -> str:
        """实际发请求用的 Key：自己的优先，没填就用备用。"""
        own = self.own_key()
        if own:
            return own
        fallback = (self.fallback_api_key or "").strip()
        if fallback:
            return fallback
        return self.PLUGIN_KEY if self.is_plugin_model else ""

    def key_source(self) -> str:
        """Key 是从哪来的 —— 界面上要能说清，别让人以为是自己填的。"""
        if self.own_key():
            return "own"
        if (self.fallback_api_key or "").strip():
            return "fallback"
        return "kernel" if self.is_plugin_model else "none"

    def plugin_id(self) -> str:
        """`kernel://<插件id>` 里的插件 id；不是插件模型就是空串。"""
        if not self.is_plugin_model:
            return ""
        return str(self.base_url or "")[len("kernel://"):].split("/")[0].strip()

    def plugin_running(self) -> bool | None:
        """插件模型的内核现在在不在。

        返回 True/False；`None` 表示宿主还没加载或插件不在当前列表里 —— 这类
        "无法判断"不应把 `ready()` 误杀成不可用（预检会另外给清晰错误码）。
        """
        if not self.is_plugin_model:
            return True
        pid = self.plugin_id()
        if not pid:
            return False
        try:
            from .plugins import HOST

            if not getattr(HOST, "_loaded", False):
                return None
            plugin = next((p for p in HOST.plugins if p.id == pid), None)
            if plugin is None:
                return None
            if not getattr(plugin, "enabled", True) or not getattr(plugin, "available", True):
                return False
            bridge = HOST.bridge(pid)
            return bool(bridge is not None and getattr(bridge, "port", 0))
        except Exception:  # noqa: BLE001 —— 插件层坏了也不能把配置页带崩
            return None

    # ── 从 AI 用的那套 ──
    def sub_credentials(self) -> tuple[str, str, str]:
        """从 AI 实际用的 (key, base_url, model)。哪项留空就继承主 AI 的哪一项。

        逐项继承而不是"填了 Key 就必须填全套"：真实场景里换额度往往只换一把 Key，
        地址和模型还是同一家的；要求三样都填等于逼用户抄一遍。
        """
        return ((self.sub_api_key or "").strip() or self.key(),
                (self.sub_base_url or "").strip() or self.base_url,
                (self.sub_model or "").strip() or self.model)

    def sub_is_separate(self) -> bool:
        """从 AI 是否另配了一套。界面上据此说明"共用主 AI 的额度"还是"独立额度"。"""
        return bool((self.sub_api_key or "").strip()
                    or (self.sub_base_url or "").strip()
                    or (self.sub_model or "").strip())

    # ── 修错助手用的那套 ──
    def fix_mode_name(self) -> str:
        m = (self.fix_mode or "free").strip().lower()
        return m if m in ("free", "main", "custom") else "free"

    def _fix_custom(self) -> tuple[str, str]:
        """自定义修错只认自己填的地址/模型，**不回退主对话**。

        以前这里用 `or self.base_url` / `or self.model` 兜底，结果用户切到
        custom 后只填了 Key，请求就悄悄发到主模型网关 —— 界面显示 custom，
        实际却在用主对话的地址，排查时很难发现。缺了就留给 `fix_error()` 报错。
        """
        return ((self.fix_base_url or "").strip(),
                (self.fix_model or "").strip())

    def fix_sealed_key(self) -> str:
        """程序里封存的那把免费 Key（app/sealed.py，界面上只读）。"""
        try:
            from .sealed import fix_key as _sealed

            return _sealed()
        except Exception:  # noqa: BLE001
            return ""

    def fix_key(self) -> str:
        """免费模式优先用**内置封存**的那把；没有才用自己填的，再没有退回主对话。

        custom 是例外：它必须用自己填的 Key，不能拿主对话的 Key 发到自定义网关。
        """
        mode = self.fix_mode_name()
        if mode == "main":
            return self.key()
        if mode == "free":
            return self.fix_sealed_key() or (self.fix_api_key or "").strip() or self.key()
        return (self.fix_api_key or "").strip()

    def fix_base(self) -> str:
        mode = self.fix_mode_name()
        if mode == "main":
            return self.base_url
        if mode == "custom":
            return self._fix_custom()[0]
        # free：有 Key（内置封存或自己填的）就指向智谱，否则跟着主对话，别指向连不上的地址
        return FREE_FIX_BASE if self.fix_source() == "free" else self.base_url

    def fix_model_name(self) -> str:
        mode = self.fix_mode_name()
        if mode == "main":
            return self.model
        if mode == "custom":
            return self._fix_custom()[1]
        return FREE_FIX_MODEL if self.fix_source() == "free" else self.model

    def fix_source(self) -> str:
        """现在实际在用的那一套：free / custom / main / main-fallback。"""
        mode = self.fix_mode_name()
        if mode == "main":
            return "main"
        if mode == "custom":
            return "custom"
        if self.fix_sealed_key() or (self.fix_api_key or "").strip():
            return "free"
        return "main-fallback"

    def fix_error(self) -> str:
        """修错配置能不能真的发请求；空串 = 能。

        单独抽出来是因为界面、`/api/fix/chat` 和连接测试都要用同一套判断：
        以前三处各写一半，出现"界面显示可用、点发送却 502"的不一致。
        custom 缺地址/模型/Key 都必须明确报错，不能悄悄回退主对话。
        """
        mode = self.fix_mode_name()
        if mode == "custom":
            if not (self.fix_base_url or "").strip():
                return ("自定义修错模式缺少接口地址。请在「设置 → 修错」里填上，"
                        "或把模式切回「跟随主对话」。")
            if not (self.fix_model or "").strip():
                return ("自定义修错模式缺少模型名。请在「设置 → 修错」里填上，"
                        "或把模式切回「跟随主对话」。")
            if not (self.fix_api_key or "").strip():
                return ("自定义修错模式缺少 API Key。请在「设置 → 修错」里填上，"
                        "或把模式切回「跟随主对话」。")
        if not (self.fix_base() or "").strip():
            return "修错模型没有接口地址，请到「设置 → 修错」里配置。"
        if not (self.fix_model_name() or "").strip():
            return "修错模型没有模型名，请到「设置 → 修错」里配置。"
        if not self.fix_key():
            return ("还没有可用的 API Key。修错默认用免费的智谱 GLM-4.7-Flash"
                    "（内置 Key），或跟随主对话；也可以到「设置 → 修错」自己填一个。")
        return ""

    def fix_ready(self) -> bool:
        return not self.fix_error()

    def fix_locked(self) -> bool:
        """免费模式下地址/Key/模型是**内置、只读**的（界面上不让改）。"""
        return self.fix_mode_name() == "free"

    def fix_follows_main(self) -> bool:
        """是否在借用主对话那套（含"免费模式但没填 Key"的情况）。"""
        return self.fix_source() in ("main", "main-fallback")

    def ready(self) -> tuple[bool, str]:
        """返回是否可以直接调用大模型。"""
        if self.mock:
            return True, "离线规则模式（MOCK_LLM=1）"
        if self.is_plugin_model:
            # 插件模型不需要 Key（见 PLUGIN_KEY 的注释）。这里必须放行，
            # 否则选完插件模型一按发送就弹"还没接入大模型"。
            # 但如果插件明确已停用/加载失败/内核没在跑，提前说清楚，
            # 不要等发请求时才由 live_base_url 抛一句笼统的错误。
            running = self.plugin_running()
            if running is False:
                return False, (
                    f"插件模型 {self.model} 现在用不了：插件 {self.plugin_id()} "
                    "没有运行（可能已停用或加载失败），先到「设置 → 插件」处理。")
            return True, f"{self.model} @ 插件 {self.base_url[len('kernel://'):]}"
        if not self.key():
            return False, (
                "还没接入大模型：点右上角「设置」填 API Key，或在 .env 里配置后重启"
            )
        if self.key_source() == "fallback":
            return True, f"{self.model} @ {self.base_url}（用的是随包内置的备用 Key）"
        return True, f"{self.model} @ {self.base_url}"

    def public(self) -> dict:
        """给前端看的配置，**绝不包含完整 Key**。"""
        # ready() 会读 Key/插件状态，不能在一次 public() 里算两遍：
        # 中间若刚好切了插件，会出现 ready=True 但 message 说不可用的矛盾。
        ready, ready_message = self.ready()
        return {
            "mock": self.mock,
            "api_key_masked": mask_key(self.own_key()),
            "has_key": bool(self.own_key()),
            # 插件模型没有"自己的 Key"，界面据此别说"未配置 Key"
            "is_plugin_model": self.is_plugin_model,
            # 界面据此提示"当前用的是内置备用 Key"：masked 只露尾号，够确认是哪一把
            "key_source": self.key_source(),
            "has_fallback": bool((self.fallback_api_key or "").strip()),
            "active_key_masked": mask_key(self.key()),
            "base_url": self.base_url,
            "model": self.model,
            "env_path": str(self.env_path),
            "ready": ready,
            "message": ready_message,
            "net_consent": self.net_consent,
            "wait_hint": self.wait_hint,
            "wait_hint_music": self.wait_hint_music,
            "wait_hint_s": self.wait_hint_s,
            "notify_sound": self.notify_sound,
            "fx_scroll": self.fx_scroll,
            "fx_overshoot": self.fx_overshoot,
            # 多智能体（2026-10-31）：从 AI 的 Key 同样只给打码形式
            "parallel": self.parallel,
            "parallel_max": self.parallel_max,
            "parallel_net": self.parallel_net,
            "parallel_delegate": self.parallel_delegate,
            "sub_retries": self.sub_retries,
            "sub_is_separate": self.sub_is_separate(),
            "sub_api_key_masked": mask_key((self.sub_api_key or "").strip()),
            "sub_base_url": (self.sub_base_url or "").strip(),
            "sub_model": (self.sub_model or "").strip(),
            "sub_effective_model": self.sub_credentials()[2],
            # 多机器人（2026-11-22）：架构开关 + 复核开关。配对里的"执行模型"
            # 就是上面的 sub_effective_model，前端直接拿这两个字段拼说明。
            "agent_arch": self.agent_arch,
            "orch_planner": self.orch_planner,
            "orch_verify": self.orch_verify,
            "orch_planner_model": self.orch_planner_model,
            "orch_worker_model": self.orch_worker_model,
            # 远程访问（2026-11-26 M0）：配对码只给打码形式 —— 明文只在
            # 「生成配对链接」那次（本机来源）短暂返回给设置页。
            "remote_access": self.remote_access,
            "remote_https_only": self.remote_https_only,
            "remote_tls_auto": self.remote_tls_auto,
            "remote_tls_ready": bool(
                self.remote_tls_cert and self.remote_tls_key
                and Path(self.remote_tls_cert).is_file()
                and Path(self.remote_tls_key).is_file()),
            "remote_lan_port": self.remote_lan_port,
            "remote_mode": self.remote_mode,
            "remote_tailscale_port": self.remote_tailscale_port,
            "remote_tailscale_internal_port": self.remote_tailscale_internal_port,
            "remote_token_masked": mask_secret(self.remote_token),
            # 本地小模型：只给开关与比例，硬件/预估由 /api/local-ai 单独算（要起进程）
            "local_ai": self.local_ai,
            "local_ai_compress": self.local_ai_compress,
            "local_ai_diagnose": self.local_ai_diagnose,
            "local_ai_equiv": self.local_ai_equiv,
            "local_ai_cpu_pct": self.local_ai_cpu_pct,
            "local_ai_threads": self.local_ai_threads,
            "local_ai_target": self.local_ai_target,
        "local_ai_backend": self.local_ai_backend,
        "local_ai_ollama_url": self.local_ai_ollama_url,
        "local_ai_ollama_model": self.local_ai_ollama_model,
            "local_ai_port": self.local_ai_port,
        "local_ai_keep_alive": self.local_ai_keep_alive,
            "local_ai_autostart": self.local_ai_autostart,
            "local_ai_home": self.local_ai_home,
            "search_provider": self.search_provider or "auto",
            "has_search_key": bool(self.search_key),
            "read_dir": str(self.read_dir),
            "write_dir": str(self.write_dir),
            "read_dirs": [str(p) for p in self.read_dirs],
            "write_dirs": [str(p) for p in self.write_dirs],
            "default_paths": self.default_paths,
            "read_exists": self.read_dir.is_dir(),
            "write_exists": self.write_dir.is_dir(),
            "skills_root": str(self.skills_root),
            # 朗读：只给开关/地址/声线名这类非敏感项。声线清单要探测服务是否在跑，
            # 走 /api/voice/status（那里还能给出"缺参考音频/没装 edge-tts"的原因）
            "voice_enabled": self.voice_enabled,
            "voice_service": self.voice_service,
            "voice_style": self.voice_style,
            "voice_auto": self.voice_auto,
            "voice_max_chars": self.voice_max_chars,
            "voice_speed": self.voice_speed,
            "voice_volume": self.voice_volume,
            "voice_retry": self.voice_retry,
            "voice_home": str(self.voice_home),
            "voice_edge_voice": self.voice_edge_voice,
            "voice_edge_rate": self.voice_edge_rate,
            "voice_edge_pitch": self.voice_edge_pitch,
            "voice_edge_volume": self.voice_edge_volume,
            "voice_edge_debug": self.voice_edge_debug,
        }


CONFIG = Config()
CONFIG.ensure_dirs()


def apply_custom_prompt(prompt: str, sync: bool | None = None) -> None:
    """保存个性化提示词；sync=None 表示只改文字、不动同步开关。"""
    _, current_sync = read_custom_prompt(CONFIG.workspace)
    write_custom_prompt(CONFIG.workspace, prompt,
                        current_sync if sync is None else bool(sync))


# 注：早先这里会自动把内置示例数据铺到 workspace/data，
# 2026-10-20 按要求去掉——程序不再带任何预置内容，
# 首启时 workspace/data 就是空的，由用户自己放数据。


# ─────────────────────────────────────────────────────────────
# 运行时配置：界面里接入 API（不用改 .env，也不用重启）
# ─────────────────────────────────────────────────────────────
def mask_key(key: str) -> str:
    """只显示头尾，中间打码。日志和接口里都不能出现完整 Key。"""
    if not key:
        return ""
    # 只露后 4 位；短 Key 全遮。以前露前 5 位，11 位的 Key 只藏 2 个字符。
    if len(key) <= 12:
        return "*" * len(key)
    return "*" * (len(key) - 4) + key[-4:]


def mask_secret(key: str) -> str:
    """配对码这类"短了就能被离线爆破"的凭据：一律全掩码，不露头尾。"""
    key = (key or "").strip()
    return "*" * len(key) if key else ""


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _protected_workspace_roots() -> tuple[Path, ...]:
    """工作区不能碰的目录：程序代码、插件、技能、运行时记录。

    允许 `workspace/data`、`workspace/output` 这类正常数据目录；
    但 `F:\\LAser` 本身、`workspace`（含 runs/conversations）、`app/` 都不行。
    """
    return tuple(BASE_DIR / name for name in (
        "app", "web", "skills", "plugins", "mobile", ".plugin-data",
        "workspace/runs", "workspace/conversations", "workspace/formats",
        "workspace/fix_history",
    ))


def _private_workspace_roots() -> tuple[Path, ...]:
    """即使程序目录整体可读，也仍然不对模型开放的内部目录。

    程序代码、技能、插件、文档要能被 AI 读到（修 bug、查规则、读自己的产物）；
    运行记录、聊天记录、格式转换缓存和插件私有数据不同，它们可能包含用户隐私
    或第三方凭据，不能因为"读自己的文件"就一起放行。
    """
    workspace = Path(getattr(CONFIG, "workspace", BASE_DIR / "workspace"))
    return (BASE_DIR / ".plugin-data", workspace / "runs",
            workspace / "conversations", workspace / "formats",
            workspace / "fix_history")


# `.env` 的读改写必须串行：HTTP 线程池（保存设置/工作区/技能）和**运行线程**
# （用户点"以后都允许联网"时 executor 会直接调这里）会同时进来，
# 交错就会互相覆盖 —— 刚存进去的 Key 被另一边带着旧值写回去。
_ENV_LOCK = threading.RLock()
# 插件开关的读-改-写要串起来：`PLUGINS_ON` 是"整行集合"，两个窗口同时点不同插件时，
# 各自读到旧值、算出新集合、再写回去 —— 后写的把先写的那次抹掉，
# 而两个窗口都显示"已启用"。和 models.json 那边是同一类问题。
_PLUGIN_SWITCH_LOCK = threading.Lock()


def update_env_file(updates: dict[str, str]) -> None:
    """按行更新 .env，保留注释、未涉及的配置项，以及文件原有的换行风格。"""
    with _ENV_LOCK:
        _update_env_file(updates)


def _env_hot_update(updates: dict[str, str],
                    attrs: dict[str, object] | None = None) -> None:
    """「写 .env + 热更新内存」的统一出口（2026-11-22）。

    以前各 apply_* 只把**文件写**放进 _ENV_LOCK，内存热更新在锁外裸奔 ——
    两个并发保存（两个窗口、或设置页与模型库切换同时动 api_key/base_url/model）
    交错时会出现"内存停在 A、文件落在 B"的分叉。这里把两步放进同一把锁；
    RLock，update_env_file 内部那层照常可重入。

    `attrs` 的键就是 CONFIG 的字段名，值已经算好（**纯计算在锁外做完**，
    进锁只做写与赋值）。新加的 apply_* 一律走这一个口 —— 照旧手写
    "update_env_file + 一串 __setattr__"就会把锁外热更新的坑原样复制一遍。

    只动文件不动内存的（如启动动画那组改 os.environ 的）不适用，各自拿锁写。
    """
    with _ENV_LOCK:
        if updates:
            _update_env_file(updates)
        for name, val in (attrs or {}).items():
            object.__setattr__(CONFIG, name, val)


def snapshot_config():
    """拿一份原子配置快照：与所有 apply_* 的热更新共用一把锁。

    `dataclasses.replace(CONFIG)` 是逐字段 getattr；如果另一个线程正在
    `apply_settings` 改 Key/地址/模型，直接 replace 可能拿到“新 Key + 旧地址”。
    运行线程必须从这一个入口拿快照。
    """
    with _ENV_LOCK:
        return replace(CONFIG)


def _read_env_text() -> str:
    """读 `.env` 原文。

    **不能直接用 `errors="replace"` 解 UTF-8**：Windows 记事本默认存 GBK，
    那样解出来的中文是一串 U+FFFD，接着整份以 UTF-8 写回 —— 用户手写的注释
    和中文路径就永久损坏了，而且没有任何报错。
    """
    if not ENV_PATH.exists():
        return ""
    data = ENV_PATH.read_bytes()
    encodings = ("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ()
    for enc in encodings + ("utf-8-sig", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _env_value(value) -> str:
    """写进 .env 的值只允许单行，并处理会改变语义的字符。

    `#` 在 dotenv 里会被当行内注释：值写 `abc#def` 时读回来可能只剩 `abc`。
    带 `#`、首尾空白或引号的值统一加双引号（并转义反斜杠/双引号），
    保证「写进去什么，读出来就是什么」。
    """
    text = (str(value).replace("\r", " ").replace("\n", " ")
            .replace("\x00", ""))
    # 反斜杠不是问题（Windows 路径本来就是 `C:\...`），不要为了它给整段
    # 路径加引号；只有 `#`、首尾空白、引号才需要保护。
    if "#" in text or text != text.strip() or '"' in text:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _update_env_file(updates: dict[str, str]) -> None:
    text = _read_env_text()
    # 用 bytes 读写、自己拼接换行：交给 write_text 会把 LF 悄悄改成 CRLF，
    # 在 git 里表现成"整个文件都被改了"，很难看出真实改动。
    newline = "\r\n" if "\r\n" in text else "\n"

    remaining = {k: _env_value(v) for k, v in updates.items()}
    out: list[str] = []
    written: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                written.add(key)
                continue
            # 同名键只保留第一处：python-dotenv 通常以最后一处为准，
            # 只改第一处会让重启后仍旧用旧值。
            if key in written:
                continue
        out.append(line)

    for k, v in remaining.items():
        out.append(f"{k}={v}")

    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 同样走"临时文件 + 原子替换"：写一半崩掉会留下半截 .env，下次启动配置全丢。
    # 编码固定 UTF-8；preserve_mode 让替换后的文件保持原来的权限位。
    atomic_write_text(
        ENV_PATH,
        newline.join(out).rstrip() + newline,
        encoding="utf-8",
        preserve_mode=True,
    )


def apply_settings(api_key: str, base_url: str, model: str, mock: bool,
                   wait_hint: bool | None = None,
                   wait_hint_music: bool | None = None,
                   fx_scroll: bool | None = None,
                   fx_overshoot: bool | None = None,
                   notify_sound: bool | None = None) -> None:
    """写入 .env 并把内存里的配置一并更新 —— 保存后立刻生效，不需要重启。

    两个 `wait_hint*` 参数用 None 表示"这次不改"：旧调用方（自测、命令行）
    只传前四个参数时，不会把用户设的提醒开关顺手重置成默认值。
    """
    api_key = (api_key or "").strip()
    base_url = (base_url or "").strip() or "https://api.deepseek.com/v1"
    model = (model or "").strip() or "deepseek-chat"

    updates = {
        "OPENAI_API_KEY": api_key,
        "OPENAI_BASE_URL": base_url,
        "MODEL": model,
        "MOCK_LLM": "1" if mock else "0",
    }
    if wait_hint is not None:
        updates["WAIT_HINT"] = "1" if wait_hint else "0"
    if wait_hint_music is not None:
        updates["WAIT_HINT_MUSIC"] = "1" if wait_hint_music else "0"
    if fx_scroll is not None:
        updates["FX_SCROLL"] = "1" if fx_scroll else "0"
    if fx_overshoot is not None:
        updates["FX_OVERSHOOT"] = "1" if fx_overshoot else "0"
    if notify_sound is not None:
        updates["NOTIFY_SOUND"] = "1" if notify_sound else "0"

    # Config 是 frozen dataclass，热更新走官方认可的逃逸方式；
    # 文件与内存同锁落账（见 _env_hot_update 的说明）。
    attrs: dict[str, object] = {
        "api_key": api_key, "base_url": base_url, "model": model,
        "mock": bool(mock),
    }
    if wait_hint is not None:
        attrs["wait_hint"] = bool(wait_hint)
    if wait_hint_music is not None:
        attrs["wait_hint_music"] = bool(wait_hint_music)
    if fx_scroll is not None:
        attrs["fx_scroll"] = bool(fx_scroll)
    if fx_overshoot is not None:
        attrs["fx_overshoot"] = bool(fx_overshoot)
    if notify_sound is not None:
        attrs["notify_sound"] = bool(notify_sound)
    _env_hot_update(updates, attrs)


def apply_ui_settings(wait_hint: bool | None = None,
                      wait_hint_music: bool | None = None,
                      fx_scroll: bool | None = None,
                      fx_overshoot: bool | None = None,
                      notify_sound: bool | None = None) -> None:
    """只更新交互开关，不碰 API Key / base_url / 模型。

    给远程普通设置用：这些字段不会改变数据去向，适合默认放行；
    None = 这次不改（与 apply_settings 的约定一致）。
    """
    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}
    for name, key, val in (
        ("wait_hint", "WAIT_HINT", wait_hint),
        ("wait_hint_music", "WAIT_HINT_MUSIC", wait_hint_music),
        ("fx_scroll", "FX_SCROLL", fx_scroll),
        ("fx_overshoot", "FX_OVERSHOOT", fx_overshoot),
        ("notify_sound", "NOTIFY_SOUND", notify_sound),
    ):
        if val is not None:
            updates[key] = "1" if val else "0"
            attrs[name] = bool(val)
    if updates:
        _env_hot_update(updates, attrs)


def apply_voice_settings(enabled: bool | None = None, service: str | None = None,
                         style: str | None = None, auto: bool | None = None,
                         max_chars: int | None = None, speed: float | None = None,
                         volume: int | None = None, retry: int | None = None) -> None:
    """「设置 → 语音」保存：写 .env 并热更新，不用重启。

    每个参数为 None 表示"这次不改" —— 只切开关不该把填好的服务地址抹掉
    （和提醒开关、并行设置同一套约定）。`style` 传空字符串是"清空"，
    也就是回到机器人配置里的默认声线，那不是 None 的意思。
    `speed` 传 0 才是"跟随语音服务配置"。
    """
    updates: dict[str, str] = {}
    if enabled is not None:
        updates["VOICE"] = "on" if enabled else "off"
    if service is not None:
        updates["VOICE_SERVICE"] = (service or "").strip().rstrip("/")
    if style is not None:
        updates["VOICE_STYLE"] = (style or "").strip()
    if auto is not None:
        updates["VOICE_AUTO"] = "1" if auto else "0"
    if max_chars is not None:
        updates["VOICE_MAX_CHARS"] = str(max(20, min(int(max_chars), 4000)))
    if speed is not None:
        updates["VOICE_SPEED"] = f"{max(0.0, min(float(speed), 2.0)):.2f}".rstrip("0").rstrip(".")
    if volume is not None:
        updates["VOICE_VOLUME"] = str(max(0, min(int(volume), 100)))
    if retry is not None:
        updates["VOICE_RETRY"] = str(max(0, min(int(retry), 3)))

    attrs: dict[str, object] = {}
    if enabled is not None:
        attrs["voice_enabled"] = bool(enabled)
    if service is not None:
        attrs["voice_service"] = (service or "").strip().rstrip("/") \
            or "http://127.0.0.1:9880"
    if style is not None:
        attrs["voice_style"] = (style or "").strip()
    if auto is not None:
        attrs["voice_auto"] = bool(auto)
    if max_chars is not None:
        attrs["voice_max_chars"] = max(20, min(int(max_chars), 4000))
    if speed is not None:
        attrs["voice_speed"] = max(0.0, min(float(speed), 2.0))
    if volume is not None:
        attrs["voice_volume"] = max(0, min(int(volume), 100))
    if retry is not None:
        attrs["voice_retry"] = max(0, min(int(retry), 3))
    if updates or attrs:
        _env_hot_update(updates, attrs)


def apply_splash_settings(*, screen: str | None = None,
                          enabled: bool | None = None, mode: str | None = None,
                          theme: str | None = None, speed: float | None = None,
                          voice: bool | None = None, volume: float | None = None,
                          sound: bool | None = None, skip: bool | None = None,
                          confirm: bool | None = None,
                          identity: str | None = None) -> None:
    """「设置 → 启动动画」：写 .env，**同时改进程环境**。

    为什么连 `os.environ` 一起改：启动画面是窗口开出来那一刻现生成的
    （`app/splash.py` 直接读环境变量）。只写文件的话，本次会话里打开 `/splash`
    预览还是旧配置，用户会以为没保存。动画本身只在启动时演，所以界面上
    照旧写"下次启动生效" —— 两件事不矛盾。

    `identity` 传空字符串表示"清空，回到系统用户名"；None 才是"这次不改"。
    """
    updates: dict[str, str] = {}
    if screen is not None:
        # 三档：animation → on / minimal → off（沿用老值）/ none → none
        value = str(screen).strip().lower()
        updates["SPLASH"] = {"animation": "on", "minimal": "off",
                             "none": "none"}.get(value, "on")
    elif enabled is not None:
        # 兼容旧调用：只有开/关两档时，关 = 退回极简图（和以前一样）
        updates["SPLASH"] = "on" if enabled else "off"
    if mode is not None:
        updates["SPLASH_MODE"] = "daily" if str(mode).lower() == "daily" else "always"
    if theme is not None:
        updates["SPLASH_THEME"] = "dark" if str(theme).lower() == "dark" else "light"
    if speed is not None:
        updates["SPLASH_SPEED"] = f"{max(0.5, min(float(speed), 3.0)):.2f}".rstrip("0").rstrip(".")
    if voice is not None:
        updates["SPLASH_VOICE"] = "on" if voice else "off"
    if volume is not None:
        updates["SPLASH_VOLUME"] = f"{max(0.0, min(float(volume), 1.0)):.2f}".rstrip("0").rstrip(".")
    if sound is not None:
        updates["SPLASH_SOUND"] = "on" if sound else "off"
    if skip is not None:
        updates["SPLASH_SKIP"] = "on" if skip else "off"
    if confirm is not None:
        updates["SPLASH_CONFIRM"] = "on" if confirm else "off"
    if identity is not None:
        updates["SPLASH_IDENTITY"] = str(identity).strip()[:24]
    if not updates:
        return
    # 这组不动 CONFIG，动的是 os.environ（启动画面现读环境变量），
    # 但文件写与 environ 同步仍要和别的 apply_* 抢同一把锁。
    with _ENV_LOCK:
        _update_env_file(updates)
        for key, value in updates.items():
            os.environ[key] = value


def apply_edge_settings(*, voice: str | None = None, rate: str | None = None,
                        pitch: str | None = None, volume: str | None = None,
                        debug: bool | None = None) -> None:
    """「设置 → 语音 → Edge 调试」保存：写 .env 并热更新。

    这几个值是**全局覆盖**：留空字符串表示"回到各声线自己的预置值"，那也是一种
    有效设置，所以 None 与 "" 必须区分开（和语音那组同一套约定）。
    """
    updates: dict[str, str] = {}
    if voice is not None:
        updates["VOICE_EDGE_VOICE"] = str(voice).strip()
    if rate is not None:
        updates["VOICE_EDGE_RATE"] = str(rate).strip()
    if pitch is not None:
        updates["VOICE_EDGE_PITCH"] = str(pitch).strip()
    if volume is not None:
        updates["VOICE_EDGE_VOLUME"] = str(volume).strip()
    if debug is not None:
        updates["VOICE_EDGE_DEBUG"] = "1" if debug else "0"
    if not updates:
        return

    attrs: dict[str, object] = {}
    if voice is not None:
        attrs["voice_edge_voice"] = str(voice).strip()
    if rate is not None:
        attrs["voice_edge_rate"] = str(rate).strip()
    if pitch is not None:
        attrs["voice_edge_pitch"] = str(pitch).strip()
    if volume is not None:
        attrs["voice_edge_volume"] = str(volume).strip()
    if debug is not None:
        attrs["voice_edge_debug"] = bool(debug)
    _env_hot_update(updates, attrs)


def apply_plugin_switch(cfg, pid: str, enabled: bool) -> None:
    """界面上的"启用 / 停用"：写 `PLUGINS_ON` / `PLUGINS_OFF` 并热更新。

    两个列表互斥 —— 同一个 id 不会同时出现在两边，这样判定顺序可以简单到
    "先看 off、再看 on"，不用考虑冲突。

    为什么写 .env 而不是只改内存：开关是用户的心智状态，重启程序后还得在。
    改内存那一套只适合"这次运行"的临时设置。
    """
    name = (pid or "").strip()
    if not name:
        raise ValueError("没说是哪个插件")
    with _PLUGIN_SWITCH_LOCK:
        on = set(getattr(cfg, "plugins_on", frozenset()) or frozenset())
        off = set(getattr(cfg, "plugins_off", frozenset()) or frozenset())
        if enabled:
            on.add(name)
            off.discard(name)
        else:
            off.add(name)
            on.discard(name)
        update_env_file({
            "PLUGINS_ON": ",".join(sorted(on)),
            "PLUGINS_OFF": ",".join(sorted(off)),
        })
        object.__setattr__(cfg, "plugins_on", frozenset(on))
        object.__setattr__(cfg, "plugins_off", frozenset(off))


def apply_opendesign(home: str) -> None:
    """保存 OpenDesign 安装目录；空字符串表示解除关联。"""
    text = str(home or "").strip().strip('"')
    path = Path(text).expanduser() if text else None
    _env_hot_update({"OPENDESIGN_HOME": text}, {"opendesign_home": path})


def apply_kernel_mode(cfg, mode: str) -> None:
    """切换 dsh 插件的宿主：auto / on / off，写进 .env 并立即改内存。

    为什么要落盘：这是用户对"插件该多真"的决定，重启后还得在。
    为什么允许 on 失败：选了"必须真内核"却没装 dsh 时，宁可让插件显示不可用，
    也不要偷偷退回兼容层 —— 那会让人对着一个"已启用、功能全空转"的插件查半天。
    """
    mode = (mode or "").strip().lower()
    if mode not in ("auto", "on", "off"):
        raise ValueError("宿主模式只能是 auto / on / off")
    with _ENV_LOCK:
        _update_env_file({"PLUGIN_KERNEL": mode})
        object.__setattr__(cfg, "plugin_kernel", mode)


def apply_parallel_settings(parallel: bool | None = None,
                            parallel_max: int | None = None,
                            sub_api_key: str | None = None,
                            sub_base_url: str | None = None,
                            sub_model: str | None = None,
                            sub_retries: int | None = None,
                            parallel_net: bool | None = None,
                            parallel_delegate: bool | None = None) -> None:
    """写入「多智能体并行」的配置，并热更新内存里的值。

    参数用 None 表示"这次不改"：只切换开关时不该把用户填的从 AI 凭据抹掉。
    从 AI 的三个凭据传**空字符串**才是"清空"（回到继承主 AI），这点和开关不同，
    因为界面上那三个输入框留空就是用户明确表示"跟主 AI 一样"。
    """
    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}

    if parallel is not None:
        updates["PARALLEL"] = "1" if parallel else "0"
        attrs["parallel"] = bool(parallel)
    if parallel_net is not None:
        updates["PARALLEL_NET"] = "1" if parallel_net else "0"
        attrs["parallel_net"] = bool(parallel_net)
    if parallel_delegate is not None:
        updates["PARALLEL_DELEGATE"] = "1" if parallel_delegate else "0"
        attrs["parallel_delegate"] = bool(parallel_delegate)
    if parallel_max is not None:
        n = max(1, min(8, int(parallel_max)))
        updates["PARALLEL_MAX"] = str(n)
        attrs["parallel_max"] = n
    if sub_retries is not None:
        n = max(0, min(3, int(sub_retries)))
        updates["SUB_RETRIES"] = str(n)
        attrs["sub_retries"] = n
    if sub_api_key is not None:
        updates["SUB_API_KEY"] = (sub_api_key or "").strip()
        attrs["sub_api_key"] = updates["SUB_API_KEY"]
    if sub_base_url is not None:
        updates["SUB_BASE_URL"] = (sub_base_url or "").strip()
        attrs["sub_base_url"] = updates["SUB_BASE_URL"]
    if sub_model is not None:
        updates["SUB_MODEL"] = (sub_model or "").strip()
        attrs["sub_model"] = updates["SUB_MODEL"]

    if not updates:
        return
    _env_hot_update(updates, attrs)


def apply_orch_settings(agent_arch: str | None = None,
                        orch_planner: bool | None = None,
                        orch_verify: bool | None = None,
                        orch_planner_model: str | None = None,
                        orch_worker_model: str | None = None) -> None:
    """写入「多机器人（Orchestrator）」的配置并热更新内存里的值。

    参数 None = 这次不改（与 apply_parallel_settings 同一套约定）。
    `agent_arch` 只认 classic / orchestrator，别的值当场抛 —— 走错架构名的
    那一轮会在接口层就被拦下，而不是默默跑回老路径让人以为切换生效了。
    模型字段存 models.json 的 id；空串表示清除，回到旧的继承规则。
    """
    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}
    if agent_arch is not None:
        arch = (str(agent_arch) or "").strip().lower()
        if arch not in ("classic", "orchestrator"):
            raise ValueError("AGENT_ARCH 只能是 classic 或 orchestrator")
        updates["AGENT_ARCH"] = arch
        attrs["agent_arch"] = arch
    if orch_planner is not None:
        updates["ORCH_PLANNER"] = "1" if orch_planner else "0"
        attrs["orch_planner"] = bool(orch_planner)
    if orch_verify is not None:
        updates["ORCH_VERIFY"] = "1" if orch_verify else "0"
        attrs["orch_verify"] = bool(orch_verify)
    if orch_planner_model is not None:
        mid = str(orch_planner_model or "").strip()
        updates["ORCH_PLANNER_MODEL"] = mid
        attrs["orch_planner_model"] = mid
    if orch_worker_model is not None:
        mid = str(orch_worker_model or "").strip()
        updates["ORCH_WORKER_MODEL"] = mid
        attrs["orch_worker_model"] = mid
    if not updates:
        return
    _env_hot_update(updates, attrs)


def apply_remote_settings(enabled: bool | None = None,
                         token: str | None = None,
                         regenerate: bool = False,
                         mode: str | None = None,
                         tailscale_port: int | None = None,
                         tailscale_internal_port: int | None = None,
                         lan_port: int | None = None) -> None:
    """写入「远程访问」的配置并热更新内存里的值（2026-11-26 M0）。

    与其它 apply_* 同一套约定：None = 这次不改。两个特殊语义：
      · `regenerate=True` 生成新配对码（等于把所有已连接设备踢下线）；
      · **开关打开而配对码是空的 → 自动生成一把**。会话 Cookie 的 HMAC
        密钥就是这个码，空密钥等于把门锁焊死在开的状态，必须挡住。
    注意：`remote_access` 的**绑定**部分（127.0.0.1 ↔ 0.0.0.0）要重启才生效，
    这一点写进设置页文案，不在这里悄悄假装热生效。
    """
    import secrets

    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}
    if enabled is not None:
        updates["REMOTE_ACCESS"] = "1" if enabled else "0"
        attrs["remote_access"] = bool(enabled)
    if mode is not None:
        m = str(mode).strip().lower()
        if m not in ("auto", "lan", "tailscale"):
            raise ValueError("远程模式只能是 auto / lan / tailscale")
        updates["REMOTE_MODE"] = m
        attrs["remote_mode"] = m
    if tailscale_port is not None:
        port = max(0, min(int(tailscale_port), 65535))
        updates["REMOTE_TAILSCALE_PORT"] = str(port)
        attrs["remote_tailscale_port"] = port
    if tailscale_internal_port is not None:
        port = max(0, min(int(tailscale_internal_port), 65535))
        updates["REMOTE_TAILSCALE_INTERNAL_PORT"] = str(port)
        attrs["remote_tailscale_internal_port"] = port
    if lan_port is not None:
        port = max(1024, min(int(lan_port), 65535))
        updates["REMOTE_LAN_PORT"] = str(port)
        attrs["remote_lan_port"] = port

    eff_enabled = (attrs.get("remote_access") if "remote_access" in attrs
                   else CONFIG.remote_access)
    # None = 这次不改；空串 = 明确清空（开启远程时会立刻补一把新码）。
    if regenerate:
        new_token = secrets.token_hex(16)
    elif token is not None:
        new_token = str(token).strip()
    else:
        new_token = None
    current = (new_token if new_token is not None
               else (CONFIG.remote_token or "").strip())
    if eff_enabled and not current:
        new_token = secrets.token_hex(16)          # 开着却没锁 → 自动配锁
    if new_token is not None:
        updates["REMOTE_TOKEN"] = new_token
        attrs["remote_token"] = new_token

    if not updates:
        return
    _env_hot_update(updates, attrs)


def apply_local_ai(enabled: bool | None = None,
                   compress: bool | None = None,
                   diagnose: bool | None = None,
                   equiv: bool | None = None,
                   cpu_pct: int | None = None,
                   threads: int | None = None,
                   target: str | None = None,
                   backend: str | None = None,
                   ollama_model: str | None = None,
                   port: int | None = None,
                   autostart: bool | None = None,
                   keep_alive: bool | None = None,
                   home: str | None = None) -> None:
    """写入「本地小模型」的配置并热更新。

    参数为 None = 这次不改。关掉总开关时**不清空**三个功能开关和比例 ——
    用户下次打开还是原来那套，而不是全被打回默认。

    先把 updates/attrs 算完再同锁落账（2026-11-22）：校验失败（比如
    target 写错）时不再出现"前几项已经改进内存、文件一条没写"的半截状态。
    """
    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}
    for name, key, val in (("local_ai", "LOCAL_AI", enabled),
                           ("local_ai_compress", "LOCAL_AI_COMPRESS", compress),
                           ("local_ai_diagnose", "LOCAL_AI_DIAGNOSE", diagnose),
                           ("local_ai_equiv", "LOCAL_AI_EQUIV", equiv),
                           ("local_ai_autostart", "LOCAL_AI_AUTOSTART", autostart),
                           ("local_ai_keep_alive", "LOCAL_AI_KEEP_ALIVE", keep_alive)):
        if val is not None:
            updates[key] = "1" if val else "0"
            attrs[name] = bool(val)
    if cpu_pct is not None:
        pct = max(0, min(100, int(cpu_pct)))
        updates["LOCAL_AI_CPU_PCT"] = str(pct)
        attrs["local_ai_cpu_pct"] = pct
    if threads is not None:
        th = max(0, int(threads))
        updates["LOCAL_AI_THREADS"] = str(th)
        attrs["local_ai_threads"] = th
    if target is not None:
        t = str(target).strip().lower()
        if t not in ("auto", "dgpu", "igpu", "cpu"):
            raise ValueError(f"推理设备只能是 auto/dgpu/igpu/cpu，收到 {target!r}")
        updates["LOCAL_AI_TARGET"] = t
        attrs["local_ai_target"] = t
    if backend is not None:
        b = str(backend).strip().lower()
        if b not in ("auto", "ollama", "service"):
            raise ValueError(f"后端只能是 auto/ollama/service，收到 {backend!r}")
        updates["LOCAL_AI_BACKEND"] = b
        attrs["local_ai_backend"] = b
    if ollama_model is not None:
        updates["LOCAL_AI_OLLAMA_MODEL"] = str(ollama_model).strip()
        attrs["local_ai_ollama_model"] = updates["LOCAL_AI_OLLAMA_MODEL"]
    if port is not None:
        n = max(1024, min(65535, int(port)))
        updates["LOCAL_AI_PORT"] = str(n)
        attrs["local_ai_port"] = n
    if home is not None:
        updates["LOCAL_AI_HOME"] = str(home).strip()
        attrs["local_ai_home"] = updates["LOCAL_AI_HOME"]

    if not updates:
        return
    _env_hot_update(updates, attrs)


def apply_fix_settings(api_key: str, base_url: str, model: str,
                       mode: str = "free") -> None:
    """写入「修错助手」的独立配置。和主模型完全分开，互不覆盖。

    Key 留空 = 清空（退回"未配置"），因为修错这套没有备用 Key 可退 ——
    留空时界面就该提示"去配一个"，而不是悄悄沿用主模型的 Key。
    """
    # 留空的含义随模式而定：free → 空 Key 时退回主对话；
    # custom → 空地址/模型/Key 就是"没配好"，由 fix_error() 明确报错，绝不回退主配置。
    api_key = (api_key or "").strip()
    base_url = (base_url or "").strip()
    model = (model or "").strip()

    mode = (mode or "free").strip().lower()
    if mode not in ("free", "main", "custom"):
        mode = "free"

    _env_hot_update(
        {
            "FIX_MODE": mode,
            "FIX_API_KEY": api_key,
            "FIX_BASE_URL": base_url,
            "FIX_MODEL": model,
        },
        {"fix_mode": mode, "fix_api_key": api_key,
         "fix_base_url": base_url, "fix_model": model},
    )


class WorkspaceError(ValueError):
    """工作区路径不合法（给接口层转成 400 用）。"""


def _is_inside(child: Path, parent: Path) -> bool:
    c, p = os.path.normcase(str(child)), os.path.normcase(str(parent))
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def apply_workspace(read_raws, write_raws) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """改「读区 / 写区」：校验 → 建目录 → 写 .env → 热更新。

    两半都接受**多个目录**（列表，或单个字符串），返回最终的绝对路径元组。

    三条规则，都是"读区只读"这个承诺的前提：

    1. **任意读区与任意写区不能相同、也不能互相包含**。否则写区里能摸到用户的原数据，
       或者写出去的文件"出现在读区"——模型就分不清哪份是原始数据了。
       （读区之间、写区之间允许嵌套：D://数据 和 D://数据//2024 同时挂着是合理的。）
    2. 目录不存在就建出来（用户手输路径时最常见的情况）。
    3. 先校验后落盘：任何一步失败都抛 WorkspaceError，不留下"改了一半"的状态。
    """
    reads = _clean_dir_list(read_raws, CONFIG.read_dirs, "读区")
    writes = _clean_dir_list(write_raws, CONFIG.write_dirs, "写区")
    if not reads:
        raise WorkspaceError("至少要有一个读区目录")
    if not writes:
        raise WorkspaceError("至少要有一个写区目录")
    if len(reads) > MAX_DIRS:
        raise WorkspaceError(f"读区最多 {MAX_DIRS} 个目录（现在是 {len(reads)} 个）")
    if len(writes) > MAX_DIRS:
        raise WorkspaceError(f"写区最多 {MAX_DIRS} 个目录（现在是 {len(writes)} 个）")

    for r in reads:
        for w in writes:
            if _same_dir(r, w):
                raise WorkspaceError(f"读区和写区不能是同一个目录：{r}")
            if _is_inside(r, w) or _is_inside(w, r):
                raise WorkspaceError(f"读区与写区不能互相包含：{r} ↔ {w}")

    protected = _protected_workspace_roots()
    for path, label in ((p, "读区") for p in reads):
        for bad in protected:
            if _same_dir(path, bad) or _is_under(path, bad) or _is_under(bad, path):
                raise WorkspaceError(
                    f"{label}不能指向程序/配置/运行时目录：{path}（受保护：{bad}）")
    for path, label in ((p, "写区") for p in writes):
        for bad in protected:
            if _same_dir(path, bad) or _is_under(path, bad) or _is_under(bad, path):
                raise WorkspaceError(
                    f"{label}不能指向程序/配置/运行时目录：{path}（受保护：{bad}）")

    for path, label in ((p, "读区") for p in reads):
        _ensure_dir(path, label)
    for path, label in ((p, "写区") for p in writes):
        _ensure_dir(path, label)

    with _ENV_LOCK:
        _update_env_file({
            # 单个值写第一个（老客户端/老脚本读得懂），多值写全量
            "READ_DIR": str(reads[0]),
            "WRITE_DIR": str(writes[0]),
            "READ_DIRS": ";".join(str(p) for p in reads),
            "WRITE_DIRS": ";".join(str(p) for p in writes),
        })
        object.__setattr__(CONFIG, "read_dirs", tuple(reads))
        object.__setattr__(CONFIG, "write_dirs", tuple(writes))
    return tuple(reads), tuple(writes)


def _same_dir(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _clean_dir_list(raw, fallback: tuple[Path, ...], label: str) -> list[Path]:
    """把用户提交的目录列表规整成去重后的绝对路径（保持顺序）。"""
    if raw is None:
        return list(fallback)
    if isinstance(raw, (str, os.PathLike)):
        items = [str(raw)]
    else:
        items = [str(x) for x in raw]
    out: list[Path] = []
    for item in items:
        text = (item or "").strip().strip('"')
        if not text:
            continue
        if "\r" in text or "\n" in text or "\x00" in text:
            raise WorkspaceError(f"{label}路径不能包含换行或空字符")
        # UNC / 设备路径：Path.resolve() 就会去连 SMB，可能在拒绝前先泄露 NTLM。
        # 需要网络盘的话先映射成本地盘符，别把 \\server\share 直接填进来。
        if text.startswith(("\\\\", "//", "\\?\\", "\\\\.\\")):
            raise WorkspaceError(f"{label}不支持 UNC/设备路径：{text}")
        p = Path(text).expanduser()
        if not p.is_absolute():
            p = BASE_DIR / p
        try:
            p = p.resolve()
        except OSError as e:  # noqa: BLE001
            raise WorkspaceError(f"{label}路径无法解析：{text} —— {e}") from e
        if not any(_same_dir(p, x) for x in out):
            out.append(p)
    return out


def _ensure_dir(path: Path, label: str) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise WorkspaceError(f"{label}目录建不出来（无权限或路径非法）：{path} —— {e}") from e
    if not path.is_dir():
        raise WorkspaceError(f"{label}不是目录：{path}")


def apply_network(consent: str | None = None, provider: str | None = None,
                  key: str | None = None) -> None:
    """更新联网策略（询问 / 总是允许 / 禁止）与搜索后端，写完立即生效。

    None 表示"这项不动"，空字符串表示"清空"。这个区分很重要：
    前端切换开关时不该顺手把已保存的搜索 Key 抹掉。
    """
    updates: dict[str, str] = {}
    attrs: dict[str, object] = {}
    if consent is not None:
        # 非法值直接报错：静默忽略的话接口照样返回 ok，用户以为存上了，
        # 下次启动又变回旧值，只会被当成"设置怎么自己变了"。
        if consent not in NET_CONSENT_CHOICES:
            raise ValueError(f"联网策略只能是 {'/'.join(NET_CONSENT_CHOICES)}，收到 {consent!r}")
        updates["NET_CONSENT"] = consent
        attrs["net_consent"] = consent
    if provider is not None:
        provider = provider.strip().lower()
        if provider not in ("", *SEARCH_PROVIDERS):
            raise ValueError(f"搜索后端只能是 {'/'.join(SEARCH_PROVIDERS)} 或留空，收到 {provider!r}")
        updates["SEARCH_PROVIDER"] = provider
        attrs["search_provider"] = provider
    if key is not None:
        key = key.strip()
        updates["SEARCH_API_KEY"] = key
        attrs["search_key"] = key

    if updates or attrs:
        _env_hot_update(updates, attrs)



def apply_skills(specs: list[str]) -> tuple[list[str], list[str]]:
    """改「启用哪些技能 / 其中哪几个子项」：校验 → 补依赖 → 写 .env → 热更新。

    每条 spec 是 `travel`（整个技能）或 `teach:cpp+python`（只要教学里的这两门）。

    返回 (最终的启用列表, 被自动带上的 id)。被自动带上的那些要告诉用户 ——
    比如他只勾了"旅行计划"，实际"路线规划"也会一起开，界面上得能看见。

    一个都勾不上时写 `none`：不能留空，留空会被理解成"没表过态"，从而回到默认全开。
    """
    from .skills import normalize      # 延迟导入，避免 config ← skills 循环

    final, added = normalize(CONFIG, [str(i) for i in specs])
    with _ENV_LOCK:
        _update_env_file({"SKILLS": ",".join(final) if final else "none"})
        object.__setattr__(CONFIG, "skills_enabled",
                           frozenset(final) if final else frozenset({"_none_"}))
    return final, added
