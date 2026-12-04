"""启动画面：把 dsh-startup-screen 那段动画接到本程序的窗口上。

## 它是什么

`web/splash/` 下的 `splash.css` + `splash.js` 来自 dsh 插件 `dsh-startup-screen`
（MIT，作者 6shenhonghong9）。它是一段**独立运行时**：给一个
`<div id="dsh-startup-root">`，再给一份配置，它就从"黑幕标识"一路演到
"色散揭幕"，结束时会置 `window.__DSH_STARTUP_FINISHED__ = true` 并移除自己。

## 为什么内联

窗口是先开出来、再起后端的（否则用户盯着黑屏等 pandas 导入）。
那时候本地服务还没监听，页面里的 `<link>` / `<script src>` **一个都取不到**。
所以这里把 CSS 和 JS 直接读成字符串塞进 HTML —— 113 KB，换来"窗口一出现就有画面"。

## 品牌

动画里所有出现的名字都由下面这份 `config` 驱动（`brand*` / `org*` / `footer` /
`logoLabel` / `welcomeLabel`），运行时不认死任何一家。标识本身也在 `splash.js`
里换成了本程序的「开口 A + 橘点」（`MARK_A` / `MARK_DOT`，顶点从 `assets/icon_source.png`
量出来，和 exe 图标同一个形）。

## 旁白

原插件带 6 段真人台词，那批 mp3 没有随本程序分发（版权没写明）。
现在用本机的语音克隆**预合成**了一份：`scripts/make_splash_audio.py` 生成
`web/splash/audio/line-1..6.mp3`，这里把它们 base64 内联进 `config.assets`，
运行时经 `fetch(data:…)` 解码播放 —— 和后端起没起、有没有网络都无关。
前五段对应五步的旁白，`line-6` 是终幕那句（名字是运行时才定的，所以不带名字）。

## 揭幕之后

运行时结束时只是**把自己摘掉**，露出底下原来就有的东西。可这时候底下是**空白**：
真正的界面还在后端那边等着。所以补一小段：

1. 监听 `__DSH_STARTUP_FINISHED__`（动画演完）
2. 等 Python 那边调 `evaluate_js("window.__LASER_READY__=true")`（后端就绪）
3. 两个都到齐 → `location.replace(target)`

再加一条硬兜底：20 秒还没进去就无条件跳（动画脚本万一没跑起来，
用户不能一直卡在启动画面上）。

## 设置项（对齐原插件，`.env` 里同名变量）

| 变量 | 默认 | 作用 |
|---|---|---|
| `SPLASH` | `on` | 总开关；`off` 回到极简启动图 |
| `SPLASH_MODE` | `always` | `always` 每次演 / `daily` 每天只演一次 |
| `SPLASH_THEME` | `light` | `light` / `dark`（dark 才有黑幕开场） |
| `SPLASH_SPEED` | `0.85` | 播放速度；1 = 原速，越小越慢 |
| `SPLASH_VOICE` | `on` | 旁白；关掉就是纯画面 |
| `SPLASH_VOLUME` | `0.9` | 旁白音量 0~1 |
| `SPLASH_SOUND` | `on` | 界面音效（转场提示音，WebAudio 合成） |
| `SPLASH_SKIP` | `on` | 右上角 SKIP / Esc 能不能跳过 |
| `SPLASH_CONFIRM` | `off` | `on` 时前两步停下来等你点「授予访问权限」 |
| `SPLASH_IDENTITY` | 空 | 终幕「欢迎 xxx 访问」的名字；空 = 系统用户名 |

原插件还有一组**浏览器 TTS 专属**的旋钮（`voiceName` / `voiceRate` / `voicePitch` /
`voiceLang` / `sfx` / `voiceSource`）：我们的旁白是固定素材，那几个改了不起作用，
所以没有暴露到界面，只在这里说明一句。
"""
from __future__ import annotations

import base64
import getpass
import json
import os
from pathlib import Path

from .config import CONFIG

# 整页的硬兜底（毫秒）：动画脚本彻底没跑起来、连 FAILED 都没置时才用到。
# 带旁白 + 0.85 倍速整段约 20 秒，20 秒的旧值会在第 4 拍把动画掐断。
_BAILOUT_MS = 40000


def _web_dir() -> Path:
    return Path(getattr(CONFIG, "web_dir", Path("web")))


def _read(name: str) -> str:
    path = _web_dir() / "splash" / name
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "off", "no", "false")


# 启动画面三档：
#   animation  演那段动画（默认）
#   minimal    极简静态图（只显示标识 + 进度条）
#   none       什么都不显示，直接等后端就绪再进界面
def screen() -> str:
    """当前要显示哪一种启动画面。

    兼容老值：`SPLASH=off` 一直是"退回极简图"，别让升级后行为突变；
    新加的 `SPLASH=none` 才是"真的不要启动画面"。
    """
    raw = (os.getenv("SPLASH") or "on").strip().lower()
    if raw in ("none", "skip", "blank"):
        return "none"
    if raw in ("0", "off", "no", "false"):
        return "minimal"
    return "animation"


def enabled() -> bool:
    """要不要用这套启动动画。默认开 —— 用户装了就是想要。"""
    return screen() == "animation"


def _mode() -> str:
    return "daily" if (os.getenv("SPLASH_MODE") or "").strip().lower() == "daily" else "always"


def _state_path() -> Path:
    """状态文件放在 workspace（不是安装目录）：装在 Program Files 时后者只读，
    写不进去的话 `SPLASH_MODE=daily` 会变成"每次都演"，而且没有任何提示。
    和窗口位置（window.json）、定时任务（schedules.json）保持同一个位置。"""
    return Path(CONFIG.workspace) / "splash.json"


def shown_today() -> bool:
    """今天是不是已经演过了（只有 `SPLASH_MODE=daily` 才看它）。"""
    try:
        import datetime

        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data.get("day") == datetime.date.today().isoformat()
    except (OSError, ValueError, AttributeError):
        return False


def mark_shown() -> None:
    """记一笔"今天演过了"。只在 daily 模式下写 —— 默认模式不该留下状态文件。"""
    if _mode() != "daily":
        return
    try:
        import datetime

        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"day": datetime.date.today().isoformat()}),
                        encoding="utf-8")
    except OSError:
        pass


def _has(name: str) -> bool:
    """资源文件在且不是空壳。用 stat 而不是读全文 —— 启动路径上少读 110 KB。"""
    try:
        return (_web_dir() / "splash" / name).stat().st_size > 0
    except OSError:
        return False


def assets_ok() -> bool:
    """动画资源（CSS + JS）在且不是空壳。

    和 `available()` 分开：后者还包含“开关开着、今天还没演过”。
    设置面板必须用这个判“包是不是缺资源”——2026-12-03 的实际故障是
    `SPLASH_MODE=daily` 当天已演过，`available()` 为假，被状态栏误报成
    “web/splash 不在包里”。
    """
    return _has("splash.css") and _has("splash.js")


def available() -> bool:
    """资源在、开关开着、今天还没演过 —— 都满足才用动画版。"""
    if not (enabled() and assets_ok()):
        return False
    return not (_mode() == "daily" and shown_today())


def _speed() -> float:
    """播放速度。**默认 1.0**（原速）—— 旁白已经按自然语速合成过，
    再叠一层倍速只会和音频抢拍子。"""
    try:
        value = float(os.getenv("SPLASH_SPEED", "") or 1.0)
    except ValueError:
        value = 1.0
    return max(0.5, min(value, 3.0))


def _volume() -> float:
    try:
        value = float(os.getenv("SPLASH_VOLUME", "") or 0.9)
    except ValueError:
        value = 0.9
    return max(0.0, min(value, 1.0))


def _theme() -> str:
    value = (os.getenv("SPLASH_THEME") or "light").strip().lower()
    return "dark" if value == "dark" else "light"


def _identity() -> tuple[str, str]:
    """终幕「欢迎 xxx 访问」里的那个名字：默认用系统用户名，不编一个假身份。

    设置里填了 `SPLASH_IDENTITY` 就用填的（想让它念自己起的名字）。
    """
    name = (os.getenv("SPLASH_IDENTITY") or "").strip()
    if not name:
        try:
            name = getpass.getuser() or "USER"
        except Exception:  # noqa: BLE001 —— 取不到就用默认，不值得让启动失败
            name = "USER"
    return name.upper()[:24], "0001"


# 旁白只有**英文一套**（用户 2026-11-01 晚定的：只要英文，不要中/日）。
# 素材放在 `web/splash/audio/en/line-N.mp3`，页面只内联这一套。
# 为什么还留着 `en/` 这层目录：生成脚本按语言输出，想换回多语只要把别的目录放回来，
# 代码不用动 —— 少一层硬编码，比拍平更省事。
_AUDIO_LANG = "en"
_AUDIO_MIME = {".mp3": "audio/mpeg", ".wav": "audio/wav"}


def _clip_paths() -> list[tuple[str, Path, str]]:
    """旁白文件清单 → [(名字, 路径, mime)]。**只列不读**。

    分成"列"和"读"两步：设置面板只要问"齐不齐"，真读文件是渲染时才做的事。
    """
    folder = _web_dir() / "splash" / "audio" / _AUDIO_LANG
    if not folder.is_dir():
        folder = _web_dir() / "splash" / "audio"      # 老布局：扁平放的素材
    out: list[tuple[str, Path, str]] = []
    if not folder.is_dir():
        return out
    for path in sorted(folder.iterdir()):
        mime = _AUDIO_MIME.get(path.suffix.lower())
        if not mime:
            continue
        try:
            if path.stat().st_size < 512:    # 空文件/写坏的半截别塞进页面
                continue
        except OSError:
            continue
        out.append((path.stem, path, mime))
    return out


def _audio_files() -> list[tuple[str, str, bytes]]:
    """旁白 → [(名字, mime, 字节)]。读不到就是空列表。"""
    out: list[tuple[str, str, bytes]] = []
    for name, path, mime in _clip_paths():
        try:
            data = path.read_bytes()
        except OSError:
            continue
        out.append((name, mime, data))
    return out


def ready_count() -> int:
    """现有几段旁白（0~6），设置面板用它显示"齐不齐"。"""
    return len(_clip_paths())


def assets() -> dict[str, str]:
    """旁白 → data URI。运行时用 `fetch(data:…)` 取，不需要服务器。"""
    return {name: f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            for name, mime, data in _audio_files()}


def settings() -> dict:
    """给「设置 → 启动动画」看的一份当前值。"""
    name, _ = _identity()
    count = ready_count()
    return {
        "enabled": enabled(),
        # 启动画面三档：动画 / 静态图 / 关闭（enabled 只表示"是不是动画"）
        "screen": screen(),
        # 资源在不在（只查 css/js）。和 available 分开：daily 当天已演过时
        # available 也是 False，不能拿它判断“包缺资源”。
        "assets_ok": assets_ok(),
        "mode": _mode(),
        "theme": _theme(),
        "speed": _speed(),
        "voice": _flag("SPLASH_VOICE", True),
        "volume": _volume(),
        "sound": _flag("SPLASH_SOUND", True),
        "skip": _flag("SPLASH_SKIP", True),
        "confirm": _flag("SPLASH_CONFIRM", False),
        "identity": name,
        # 旁白素材有几段（英文那一套）：没合成过时界面要提示去跑脚本
        "audio": count,
        "shown_today": shown_today(),
    }


def render(target: str, *, preview: bool = False) -> str:
    """整页 HTML。`target` 是揭幕之后要去的地址。"""
    css = _read("splash.css")
    js = _read("splash.js")
    if not css or not js:
        return ""            # 资源缺失（被裁掉了）→ 调用方退回极简启动图

    who, uid = _identity()
    voice_on = _flag("SPLASH_VOICE", True)
    # 旁白关掉时**不内联**这六段（约 120 KB base64）：运行时那句 `voice.line`
    # 本来就不会去取素材，塞进去只是白让启动页变大。
    sounds = assets() if voice_on else {}
    config = {
        "enabled": True,
        # 时机在 Python 侧判（daily 当天已演过就压根不注入动画），
        # 所以交给运行时的一律是 always —— 它那份 mode 只负责往 localStorage 记账。
        "mode": "always",
        "theme": _theme(),
        "speed": _speed(),
        # 前两步停不停下来等你点「授予访问权限」。默认不停：每次启动点两下很烦。
        "requireInteraction": _flag("SPLASH_CONFIRM", False),
        "allowSkip": _flag("SPLASH_SKIP", True),
        # 界面音效（转场那几声，WebAudio 合成，没有音频文件）
        "sound": _flag("SPLASH_SOUND", True),
        "soundVolume": 0.5,
        # 旁白：素材由 scripts/make_splash_audio.py 预合成，见文件头的「旁白」。
        # 拿不到素材时运行时会回落浏览器 TTS（zh），再不行就静音 —— 都不会卡住时间线。
        "voice": voice_on,
        "voiceVolume": _volume(),
        # 浏览器 TTS 兜底（素材缺失时才走）用的语言：得跟选的那套一致，
        # 否则英文模式下万一回落，会用中文腔去念英文句子。
        "voiceLang": _AUDIO_LANG,
        "voiceSource": "asset",
        "assets": sounds,
        "identity": who,
        "identityId": uid,
        # 权限等级：∞ 而不是数字 —— 本机自己跑的 runtime，没有外部授予的等级上限
        "accessLevel": "∞",
        "brand1": "LASER",
        "brand2": "LOCAL AGENT RUNTIME",
        "brand3a": "LAser",
        "brand3b": "AGENT",
        "orgZh": "本地智能体",
        "orgEn": "LASER",
        "orgSub": "LAser AGENT",
        "welcomeBox": "LAser AGENT",
        # 标识下面那两行等宽小字。原片是 DEEPSEEK / DEEPSEEK · HARNESS，
        # 换成品牌名后字距不变 —— 字间空格是原片的一贯写法，别改成连写。
        "logoLabel": "L A S E R",
        "welcomeLabel": "L A S E R  ·  A G E N T",
        "footer": "POWERED BY LAser",
        # 和界面的主色一致（浅橘），色散用一对冷色做对比
        "accent": "#ff7500",
        "glitchA": "#ff3b30",
        "glitchB": "#2971b8",
    }

    ready_expr = "true" if preview else "false"
    # json.dumps 不会转义 `</script>`：SPLASH_IDENTITY 里放一个闭合标签
    # 就能从 script 上下文里跳出来。把所有 `</` 变成 `<\/`（JSON 仍合法）。
    startup_json = json.dumps(config, ensure_ascii=False).replace("</", "<\\/")
    target_json = json.dumps(target).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LAser</title>
<style>{css}</style>
<style>
  /* 启动画面期间整页锁死，别让人拖出滚动条 */
  html,body{{margin:0;height:100%;overflow:hidden;background:#f4f2ee}}
  @media (prefers-color-scheme:dark){{html,body{{background:#0b0c10}}}}
</style>
</head>
<body>
<div id="dsh-startup-root" class="dsu-root dsu-boot"></div>
<script>window.__DSH_STARTUP__ = {startup_json};</script>
<script>{js}</script>
<script>
(function () {{
  var target = {target_json};
  var navigated = false;
  var ready = {ready_expr};
  var done = false;

  function go() {{
    if (navigated || !ready || !done) return;
    navigated = true;
    try {{ location.replace(target); }} catch (e) {{
      document.documentElement.innerHTML =
        '<p style="font:14px sans-serif;padding:24px">界面没能加载，请手动打开 ' + target + '</p>';
    }}
  }}

  // 动画结束：运行时会把 __DSH_STARTUP_FINISHED__ 置真，并把挂载点摘掉。
  // __DSH_STARTUP_FAILED__ 是运行时自己的"我没跑起来"信号（9 秒自检），
  // 见到它就别等硬兜底了 —— 那段时间对用户就是干瞪眼。
  setInterval(function () {{
    if (window.__DSH_STARTUP_FINISHED__ === true) done = true;
    if (window.__DSH_STARTUP_FAILED__ === true) done = true;
    if (window.__LASER_READY__ === true) ready = true;
    go();
  }}, 120);

  // 硬兜底：脚本彻底没跑起来、而且连 FAILED 都没置（被拦/语法错）时才用到。
  // 40 秒是给"六段旁白都念完"留的余量：带旁白 + 0.85 倍速整段约 20 秒，
  // 20 秒的旧值会把动画从中途掐断（实测到第 4 拍就跳走了）。
  setTimeout(function () {{
    if (navigated) return;
    navigated = true;
    try {{ location.replace(target); }} catch (e) {{}}
  }}, {_BAILOUT_MS});
}})();
</script>
</body>
</html>"""
