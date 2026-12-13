"""音视频处理：探测信息、按区间裁剪、提取音轨、抓画面、交给用户试听。

## 能力全部来自两个第三方程序，本文件只做"接线"

| 程序 | 这里用它干什么 | 许可（详见 ../NOTICE.md） |
|---|---|---|
| **mpv**（mpv-player/mpv） | 读媒体信息、按区间重编码输出、把帧写成图片、开窗播放 | GPL-2.0-or-later |
| **foobar2000** | 把音频交给用户听（`/play "文件"`） | 闭源免费，非自由软件 |

本文件里没有任何一行做解码、编码、封装 —— 都是拼命令行 + 读它的输出。
之所以只用 mpv 不用 ffmpeg：mpv 自带完整 FFmpeg 库，一个 exe 就能覆盖
"探测 / 裁剪 / 抓帧 / 播放"四件事，少一个依赖就少一处要声明的东西。

## 三个坑（都是实测撞出来的，不是防御性编程）

**1. `--no-terminal` 会让探测拿不到任何信息。**
mpv 的媒体信息（`● Video --vid=1 (h264 640x360 25 fps 169 kbps)`）和
`--term-playing-msg` 都走终端输出，加了 `--no-terminal` 就全没了。
所以探测**不加**它，裁剪/抓帧才加（那些不需要看输出）。

**2. mpv 不支持无损流拷贝。**
`--ovc=copy --oac=copy` 会报 `[encode] codec 'copy' not found`。
它只能重编码 —— 好处是任何格式都能出，坏处是**长片段慢**。
这一点必须让用户知道（见 prompt.md 的"先问清多长"）。

**3. `--vn` 不存在，要写 `--vid=no`。**
写错的话 mpv 直接 `Error parsing option vn (option not found)` 然后退出，
而且加 `--no-terminal` 时这行错误看不到 —— 表现就是"什么都没发生"。

## 另外：模型能不能"听/看"要单独判断

裁剪、抓帧是**工具在干活**，任何模型都能指挥。
但"这段录音说了什么"要靠模型真的收到音频 —— 那取决于模型本身。
所以每次进这个技能都会过一遍 `app.model_caps`（每个模型只测一次，结果落盘），
不能处理时把话说在前面，而不是让模型硬猜。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field

from app.registry import Tool, ToolContext
from app.schemas import ToolResult

# 出处：代码注释、报错、summary 都从这里取，避免三处写三个样
CREDIT = {
    "mpv": "mpv（mpv-player/mpv，GPL-2.0-or-later）",
    "foobar": "foobar2000（foobar2000.org，闭源免费）",
}

_MARK = "LAMEDIA"

# 输出格式 → mpv 的容器名 + 编码器。
# 只列常用的；遇到表里没有的格式，让 mpv 用默认值试，失败时把它的原话给用户。
_CONTAINER = {
    "mp3": "mp3", "m4a": "mp4", "aac": "adts", "ogg": "ogg", "opus": "ogg",
    "flac": "flac", "wav": "wav", "mp4": "mp4", "m4v": "mp4", "mov": "mp4",
    "mkv": "matroska", "webm": "webm", "avi": "avi",
}
_AUDIO_CODEC = {
    "mp3": "libmp3lame", "m4a": "aac", "aac": "aac", "ogg": "libvorbis",
    "opus": "libopus", "flac": "flac", "wav": "pcm_s16le",
}
_VIDEO_EXT = {"mp4", "m4v", "mov", "mkv", "webm", "avi", "flv", "wmv", "ts", "3gp"}

_TIME_RE = re.compile(r"^\s*(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)\s*$")


class _MediaError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ── 基础助手 ───────────────────────────────────────────────────

def _mpv(ctx: ToolContext) -> Path:
    cfg = getattr(ctx, "cfg", None)
    raw = getattr(cfg, "mpv_exe", None) if cfg else None
    path = Path(raw) if raw else Path("")
    if not path.is_file():
        # 只有用户明确配置了目录才显示路径；未配置时只给安装/配置提示，
        # 不能把开发者机器上的候选目录当成"本机路径"报出来。
        if str(path.parent) not in ("", "."):
            msg = (f"没找到 mpv：{path}。检查 .env 的 MPV_EXE 是否指向真实存在的 exe。")
        else:
            msg = ("没找到 mpv。装好 mpv 后把 exe 路径填进 .env 的 MPV_EXE"
                   "（或加进 PATH），然后重开程序。")
        raise _MediaError("NO_ENGINE", msg)
    return path


def _foobar(ctx: ToolContext) -> Path | None:
    cfg = getattr(ctx, "cfg", None)
    raw = getattr(cfg, "foobar_exe", None) if cfg else None
    return Path(raw) if raw and Path(raw).is_file() else None


def _clean_env() -> dict[str, str]:
    """子进程环境：摘掉会让 Electron 类程序变 node 模式的两个变量。

    mpv 不是 Electron 应用，这里本可以不处理；但同一个运行环境里可能还有别的
    被调用的程序（比如前面接的飞鼠），统一清掉更省心，且对 mpv 无副作用。
    """
    from app.childenv import clean_env
    return clean_env()


def _run(ctx: ToolContext, argv: list[str], timeout: float = 0.0) -> tuple[int, str]:
    """跑一次 mpv 并等它结束。返回（退出码，合并后的输出）。

    自己轮询而不是 `subprocess.run(timeout=)`：长片段裁剪要几分钟，
    只有轮询才能在用户点「停止」时真的停下来。
    """
    exe = _mpv(ctx)
    cfg = getattr(ctx, "cfg", None)
    budget = float(timeout or getattr(cfg, "media_timeout", 1200.0) or 1200.0)
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

    try:
        proc = subprocess.Popen(
            [str(exe), *argv], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=_clean_env(), creationflags=flags,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as e:
        raise _MediaError("NO_ENGINE", f"mpv 启动不了：{e}") from e

    deadline = time.monotonic() + budget
    while True:
        try:
            out, _ = proc.communicate(timeout=0.3)
            return proc.returncode, out or ""
        except subprocess.TimeoutExpired:
            check = getattr(ctx, "cancelled", None)
            if check is not None and check():
                proc.kill()
                raise _MediaError("CANCELLED", "已按你的要求停止本次处理") from None
            if time.monotonic() > deadline:
                proc.kill()
                raise _MediaError(
                    "TIMEOUT",
                    f"处理超过 {budget:.0f} 秒还没结束，已中止。"
                    "mpv 裁剪是重编码，长片段很慢 —— 可以只裁需要的那一段再试。",
                ) from None


def _parse_time(text: str) -> float | None:
    """把 `90` / `1:30` / `00:01:30` / `1:30.5` 统一成秒。认不出返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    m = _TIME_RE.match(raw)
    if not m:
        return None
    head, mid, tail = m.groups()
    seconds = float(tail) + int(mid) * 60
    if head:
        seconds += int(head) * 3600
    return seconds


def _fmt_time(seconds: float) -> str:
    total = max(0.0, float(seconds))
    h, rest = divmod(int(total), 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _human_size(n: int) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _src(ctx: ToolContext, raw: str) -> Path:
    path = Path(ctx.sandbox.resolve(str(raw), must_exist=True))
    if not path.is_file():
        raise _MediaError("NOT_A_FILE", f"文件不存在：{raw}")
    return path


def _step_artifact(ctx: ToolContext, step_id: str) -> str:
    """把上一步 id（如 s2）换成它产出的文件路径。

    为什么需要：解包/转换这类步骤在规划时还不知道输出文件名，模型只能猜；
    猜不出来就会在"用哪个路径"上反复打转。规划器支持在 args 里写
    `{"source":"s2"}`，执行时由这里取那一步登记的第一个产物。
    """
    sid = str(step_id or "").strip()
    for prefix in ("step:", "file:"):
        if sid.startswith(prefix):
            sid = sid[len(prefix):].strip()
    results = getattr(ctx, "step_results", {}) or {}
    res = results.get(sid)
    if res is None:
        raise _MediaError("SOURCE_NOT_FOUND", f"找不到上一步 {sid} 的结果")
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
    raise _MediaError("SOURCE_NO_FILE",
                      f"上一步 {sid} 没有产出文件；先让它生成文件再引用")


def _media_path(ctx: ToolContext, file: str, source: str = "") -> Path:
    """file 可以是具体路径，也可以直接写步骤 id；source 优先。"""
    raw = str(source or "").strip() or str(file or "").strip()
    if not raw:
        raise _MediaError("BAD_ARGS", "缺少文件：填 file 路径，或用 source 指向上一步产物")
    if raw in (getattr(ctx, "step_results", {}) or {}):
        raw = _step_artifact(ctx, raw)
    return _src(ctx, raw)


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 100):
        cand = path.parent / f"{path.stem}-{i}{path.suffix}"
        if not cand.exists():
            return cand
    return path.parent / f"{path.stem}-{int(time.time())}{path.suffix}"


def _display(rel: str) -> str:
    """成品显示路径：去掉 `output/` 前缀（和 convert 技能同一套约定）。"""
    text = str(rel).replace("\\", "/")
    prefix = "output/"
    return text[len(prefix):] if text.startswith(prefix) else text


def _caps_note(ctx: ToolContext) -> tuple[str, str, list[dict]]:
    """查一次"当前模型能不能听/看"，返回（短提醒，长说明，原始结果）。

    **只在第一次**（缓存里没有这个模型）时提醒 —— 之后用户已经知道了，
    每次都说一句"你这个模型不行"只会烦人。

    **结果不进 `warnings`**：`ToolResult.needs_replan` 是
    `(not ok) or bool(warnings)` —— 写进 warnings 会被当成"结果不可信"，
    白触发一次重规划（实测：一次 20~40 秒的模型调用，而且重规划也解决不了
    "这个模型没有听觉"这件事）。短句进 summary（模型看得见、会转告用户），
    长句进 notes（写文件时带上，也留个痕）。
    """
    cfg = getattr(ctx, "cfg", None)
    if cfg is None:
        return "", "", []
    try:
        from app import model_caps as mc

        known = mc.load(cfg) is not None
        caps = mc.detect(cfg)
    except Exception as e:  # noqa: BLE001 —— 检测失败绝不能挡住处理
        return "", "", [{"error": f"{type(e).__name__}: {e}"}]

    if known:
        return "", "", [caps]      # 早就测过：不再打扰
    return mc.brief(caps), mc.describe(caps), [caps]


# ── 探测 ───────────────────────────────────────────────────────

_VIDEO_LINE = re.compile(r"●\s*Video\s+--vid=\d+\s+\(([^)]*)\)")
_AUDIO_LINE = re.compile(r"●\s*Audio\s+--aid=\d+\s+\(([^)]*)\)")


def _parse_probe(out: str) -> dict:
    """从 mpv 的输出里抠出媒体信息。

    单独抽出来是为了能离线测：自测不该为了验证解析逻辑去启动一个播放器。

    mpv 的两种信息来源：
      · `--term-playing-msg` 打的那一行（带 `LAMEDIA|` 前缀）—— 时长、宽高、帧率
      · `● Video --vid=1 (h264 640x360 25 fps 169 kbps)` —— 编码细节更全
    这两种都要，前者给数值，后者给"到底是什么编码"。
    """
    info: dict = {}
    marker = next((ln for ln in (out or "").splitlines() if ln.startswith(_MARK + "|")), "")
    if marker:
        parts = marker.split("|")
        # parts[0] 是标记本身；后面依次是 duration..file-size
        if len(parts) >= 7:
            duration = _parse_time(parts[1])
            if duration is not None:
                info["duration"] = duration
            for key, idx, cast in (("width", 2, int), ("height", 3, int)):
                raw = parts[idx]
                if raw.isdigit():
                    info[key] = cast(raw)
            fps = parts[4]
            try:
                info["fps"] = float(fps)
            except ValueError:
                pass
            if parts[5] and not parts[5].startswith("("):
                info["video_codec"] = parts[5]
            if parts[6] and not parts[6].startswith("("):
                info["audio_codec"] = parts[6]

    vline = _VIDEO_LINE.search(out)
    if vline:
        detail = vline.group(1).strip()
        info["video_detail"] = detail
        m = re.search(r"(\d+)x(\d+)", detail)
        if m:
            info.setdefault("width", int(m.group(1)))
            info.setdefault("height", int(m.group(2)))
        m = re.search(r"([\d.]+)\s*fps", detail)
        if m:
            info.setdefault("fps", float(m.group(1)))
        m = re.search(r"(\d+)\s*kbps", detail)
        if m:
            info["video_kbps"] = int(m.group(1))
    aline = _AUDIO_LINE.search(out)
    if aline:
        detail = aline.group(1).strip()
        info["audio_detail"] = detail
        m = re.search(r"(\d+)\s*ch", detail)
        if m:
            info["channels"] = int(m.group(1))
        m = re.search(r"(\d+)\s*Hz", detail)
        if m:
            info["sample_rate"] = int(m.group(1))
        m = re.search(r"(\d+)\s*kbps", detail)
        if m:
            info["audio_kbps"] = int(m.group(1))

    info["has_video"] = bool(info.get("width") or vline)
    info["has_audio"] = bool(info.get("audio_codec") or aline)
    info["_matched"] = bool(marker)
    return info


def _probe(ctx: ToolContext, path: Path, timeout: float = 120.0) -> dict:
    """读媒体信息。

    用 `--term-playing-msg` 打一行标记 + 属性，再从 `● Video/Audio` 行取编码细节。
    `--terminal=yes` 是必须的：加 `--no-terminal` 连这些行一起没了（实测）。
    """
    msg = (_MARK
           + "|${duration}|${width}|${height}|${container-fps}"
           + "|${video-codec}|${audio-codec}|${file-size}")
    argv = [str(path), "--no-config", "--terminal=yes",
            "--vo=null", "--ao=null", "--frames=1",
            f"--term-playing-msg={msg}"]
    code, out = _run(ctx, argv, timeout=timeout)

    info = _parse_probe(out)
    info["path"] = str(path)
    info["name"] = path.name
    info["bytes"] = path.stat().st_size if path.is_file() else 0
    if not info.get("_matched") and code != 0:
        tail = "\n".join((out or "").strip().splitlines()[-3:])
        raise _MediaError("PROBE_FAILED",
                          f"读不出这个文件的信息（mpv 退出码 {code}）：{tail[:300]}")
    info.pop("_matched", None)
    return info


def _describe(info: dict) -> str:
    """一行话总结。给用户看的，不是给程序解析的。"""
    bits: list[str] = []
    if info.get("duration") is not None:
        bits.append(_fmt_time(info["duration"]))
    if info.get("width") and info.get("height"):
        fps = f" {info['fps']:g}fps" if info.get("fps") else ""
        bits.append(f"{info['width']}×{info['height']}{fps}")
    if info.get("video_codec"):
        bits.append(str(info["video_codec"]).split("/")[0].strip())
    if info.get("audio_codec"):
        audio = str(info["audio_codec"]).split("(")[0].strip()
        if info.get("channels"):
            audio += f" {info['channels']}ch"
        bits.append(audio)
    if info.get("bytes"):
        bits.append(_human_size(info["bytes"]))
    kind = "视频" if info.get("has_video") else ("音频" if info.get("has_audio") else "文件")
    return f"{kind}：{' · '.join(bits)}" if bits else kind


# ── 工具 ────────────────────────────────────────────────────────

class InfoArgs(BaseModel):
    file: str = Field(default="", description=(
        "音视频文件路径（读区里的相对路径，如 data/会议录音.mp3）。"
        "如果文件是上一步刚产出的，可留空，改用 source 指向上一步 id。"))
    source: str = Field(default="", description=(
        "上一步的 id（如 s2）。填了它就不用猜 file 路径；"
        "工具会自动取那一步产出的第一个文件。"))


def _media_info(ctx: ToolContext, file: str, source: str = "") -> ToolResult:
    try:
        path = _media_path(ctx, file, source)
        info = _probe(ctx, path)
    except _MediaError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)

    tip, detail, caps = _caps_note(ctx)
    return ToolResult(
        ok=True,
        data={"info": info, "model_caps": caps[:1]},
        summary=f"{path.name} — {_describe(info)}" + (f"　｜{tip}" if tip else ""),
        notes=[n for n in (f"探测：{CREDIT['mpv']}", detail) if n],
    )


class TrimArgs(BaseModel):
    file: str = Field(default="", description=(
        "要裁剪的音视频文件路径。如果来自上一步产物，可留空，改用 source。"))
    source: str = Field(default="", description=(
        "上一步的 id（如 s2）；填了就不用猜 file 路径，自动取该步产出的文件。"))
    start: str = Field(description="起点，`90`（秒）或 `1:30` / `00:01:30` 都行；不填从头开始",
                       default="")
    end: str = Field(description="终点，写法同 start；不填就到结尾", default="")
    output: str = Field(description="成品文件名（不带扩展名也行），默认「<原名>_裁剪」", default="")
    format: str = Field(description="输出格式，如 mp3 / m4a / mp4；不填跟源文件一样", default="")
    audio_only: bool = Field(description="只要声音（从视频里扒音轨、或把视频裁剪成纯音频）",
                             default=False)


def _trim(ctx: ToolContext, file: str, source: str, start: str, end: str, output: str,
          format: str, audio_only: bool) -> ToolResult:
    try:
        path = _media_path(ctx, file, source)
        info = _probe(ctx, path)
    except _MediaError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)

    total = info.get("duration") or 0.0
    t0 = _parse_time(start) if str(start).strip() else 0.0
    t1 = _parse_time(end) if str(end).strip() else total
    if t0 is None:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"起点时间看不懂：{start!r}。写成 90、1:30 或 00:01:30 都行")
    if t1 is None:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"终点时间看不懂：{end!r}。写成 90、1:30 或 00:01:30 都行")
    if total and t0 >= total:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"起点 {_fmt_time(t0)} 超过了文件总长 {_fmt_time(total)}")
    if t1 <= t0:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"终点（{_fmt_time(t1)}）必须晚于起点（{_fmt_time(t0)}）")
    if total and t1 > total + 1:
        t1 = total

    src_ext = path.suffix.lower().lstrip(".")
    fmt = str(format or "").strip().lower().lstrip(".") or (
        "mp3" if audio_only and src_ext in _VIDEO_EXT else src_ext)
    if audio_only and fmt in _VIDEO_EXT:
        fmt = "mp3"                     # 要"只要声音"却给了视频格式，按 mp3 出

    name = str(output or "").strip() or f"{path.stem}_裁剪"
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    if not name.lower().endswith("." + fmt):
        name = f"{name}.{fmt}"
    dest = _unique(Path(ctx.out_path(name)))

    argv = [str(path), "--no-config", "--no-terminal"]
    if t0 > 0:
        argv.append(f"--start={t0:.3f}")
    if t1:
        argv.append(f"--end={t1:.3f}")
    if audio_only:
        argv.append("--vid=no")         # 不是 --vn，那个选项不存在
    argv += [f"--o={dest}", f"--of={_CONTAINER.get(fmt, fmt)}"]
    if fmt in _AUDIO_CODEC:
        argv.append(f"--oac={_AUDIO_CODEC[fmt]}")

    span = max(0.0, t1 - t0)
    if span >= 120:
        try:
            ctx.emit({"type": "notice", "level": "info",
                      "message": f"正在裁剪 {_fmt_time(span)} 的片段（要重编码，等一会儿）…"})
        except Exception:  # noqa: BLE001
            pass

    try:
        code, out = _run(ctx, argv)
    except _MediaError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)

    if not dest.is_file() or dest.stat().st_size == 0:
        tail = "\n".join(out.strip().splitlines()[-3:])
        return ToolResult(
            ok=False, error_code="TRIM_FAILED",
            error=(f"没生成文件（mpv 退出码 {code}）。{tail[:300]}"
                   + ("　mpv 不支持无损流拷贝，只能重编码；目标格式也可能不被支持。"
                      if fmt not in _CONTAINER else "")))

    rel = ctx.sandbox.rel(dest)
    tip, detail, caps = _caps_note(ctx)
    what = "音轨" if audio_only else ("音频" if fmt not in _VIDEO_EXT else "视频")
    return ToolResult(
        ok=True,
        data={"output": {"path": rel, "name": dest.name, "bytes": dest.stat().st_size},
              "from": {"start": t0, "end": t1, "span": span}, "model_caps": caps[:1]},
        summary=(f"裁出 {what} {_fmt_time(t0)}–{_fmt_time(t1)}（{_fmt_time(span)}）"
                 f" → 成品目录/{_display(rel)}（{_human_size(dest.stat().st_size)}）"
                 f"｜引擎：mpv" + (f"　｜{tip}" if tip else "")),
        notes=[n for n in (f"裁剪由 {CREDIT['mpv']} 执行（重编码，非无损拷贝）", detail) if n],
        artifacts=[rel],
    )


class FramesArgs(BaseModel):
    file: str = Field(default="", description="视频文件路径；上一步产物可留空，改用 source")
    source: str = Field(default="", description="上一步的 id（如 s2）；自动取该步产出的视频")
    times: list[str] = Field(default_factory=list,
                             description="抓哪些时间点，如 [\"3\", \"1:20\"]；按顺序出图")
    every: float = Field(default=0.0, description="每隔多少秒抓一张（没给 times 时用）")
    count: int = Field(default=0, description="配合 every：最多抓几张，默认 6")
    output_dir: str = Field(default="", description="成品子目录，默认「截图」")


def _grab_frames(ctx: ToolContext, file: str, source: str, times: list[str], every: float,
                 count: int, output_dir: str) -> ToolResult:
    try:
        path = _media_path(ctx, file, source)
        info = _probe(ctx, path)
    except _MediaError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)

    if not info.get("has_video"):
        return ToolResult(ok=False, error_code="NOT_A_VIDEO",
                          error=f"{path.name} 里没有画面（是纯音频），抓不了帧")

    total = info.get("duration") or 0.0
    points: list[float] = []
    for t in times or []:
        parsed = _parse_time(t)
        if parsed is None:
            return ToolResult(ok=False, error_code="BAD_ARGS",
                              error=f"时间点看不懂：{t!r}。写成 3、1:20 或 00:01:20 都行")
        points.append(parsed)
    if not points and every and every > 0:
        limit = int(count or 6)
        step = float(every)
        t = 0.0
        while len(points) < limit and (not total or t < total):
            points.append(round(t, 3))
            t += step
    if not points:
        points = [0.0]

    sub = re.sub(r'[\\/:*?"<>|]+', "_", str(output_dir or "").strip() or "截图")
    dest_dir = Path(ctx.out_path(sub))
    dest_dir.mkdir(parents=True, exist_ok=True)

    made: list[str] = []
    misses: list[str] = []
    for point in points:
        if total and point > total:
            misses.append(f"{_fmt_time(point)}（超出总长）")
            continue
        # 每帧一次调用：mpv 的 vo=image 从 --start 开始连续写，想抓不连续的时间点
        # 只能一次一张。单次约 1 秒，抓十几张也就十几秒。
        argv = [str(path), "--no-config", "--no-terminal", "--audio=no",
                "--vo=image", f"--vo-image-outdir={dest_dir}",
                "--vo-image-format=png", f"--start={point:.3f}", "--frames=1"]
        # 记下"调之前有哪些"，只认这次新增的 —— 否则目录里早有同名图时会认错
        before = set(dest_dir.glob("*.png"))
        try:
            _run(ctx, argv, timeout=180)
        except _MediaError as e:
            if e.code == "CANCELLED":
                return ToolResult(ok=False, error_code=e.code, error=e.message)
            continue
        fresh = sorted(set(dest_dir.glob("*.png")) - before)
        if not fresh:
            misses.append(_fmt_time(point))
            continue
        # mpv 写的是 00000001.png 这种序号名，改成"时间点"才有意义
        newest = fresh[0]
        target = dest_dir / f"{path.stem}_{_fmt_time(point).replace(':', '-')}.png"
        try:
            if target.exists():
                target = _unique(target)
            newest.rename(target)
            made.append(ctx.sandbox.rel(target))
        except OSError:
            made.append(ctx.sandbox.rel(newest))

    if not made:
        return ToolResult(ok=False, error_code="NO_FRAME",
                          error="一张都没抓到。时间点可能超出视频长度，或者这个文件 mpv 解不开")

    tip, detail, caps = _caps_note(ctx)
    # 失败的那几个点拼进 summary：用户要看到"少了哪几张"，但这不是"结果不可信"，
    # 不该进 warnings（那会白触发一次重规划，而重规划也变不出画面来）
    miss_note = f"，{len(misses)} 个时间点没抓到（{'、'.join(misses)}）" if misses else ""
    return ToolResult(
        ok=True,
        data={"frames": made, "dir": ctx.sandbox.rel(dest_dir), "model_caps": caps[:1]},
        summary=(f"从 {path.name} 抓了 {len(made)} 张图{miss_note} → "
                 f"成品目录/{_display(ctx.sandbox.rel(dest_dir))}/（{_fmt_time(points[0])} 起）"
                 f"｜引擎：mpv" + (f"　｜{tip}" if tip else "")),
        notes=[n for n in (f"抓帧由 {CREDIT['mpv']} 执行（vo=image，逐帧写 PNG）",
                           detail) if n],
        artifacts=made,
    )


class PlayArgs(BaseModel):
    file: str = Field(default="", description="要播放的音视频路径；上一步产物可留空，改用 source")
    source: str = Field(default="", description="上一步的 id（如 s2）；自动取该步产出的音视频")
    player: str = Field(default="auto",
                        description="auto / mpv / foobar：音频默认交给 foobar2000，视频用 mpv")


def _play(ctx: ToolContext, file: str, source: str, player: str) -> ToolResult:
    # 播放会在电脑上弹窗、出声；远程会话/手机端不能借这个口子操作本机播放器。
    if getattr(ctx, "remote", False):
        return ToolResult(
            ok=False, error_code="LOCAL_ONLY",
            error="play_media 只能在电脑本机运行，远程会话不能触发本机播放器。",
        )
    try:
        path = _media_path(ctx, file, source)
        info = _probe(ctx, path, timeout=120)
    except _MediaError as e:
        return ToolResult(ok=False, error_code=e.code, error=e.message)

    choice = str(player or "auto").strip().lower()
    if choice not in ("auto", "mpv", "foobar"):
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error=f"player 只能是 auto / mpv / foobar，收到 {player!r}")
    if choice == "auto":
        # 有画面就用 mpv（foobar 只放声音），纯音频优先交给 foobar2000
        choice = "mpv" if info.get("has_video") else "foobar"

    foobar = _foobar(ctx)
    if choice == "foobar" and foobar is None:
        choice = "mpv"        # 没装 foobar 就退回 mpv，别因此报错

    try:
        if choice == "foobar":
            # 单实例应用：把 /play 发给已在运行的窗口，它自己会响应
            subprocess.Popen([str(foobar), "/play", str(path)],
                             env=_clean_env(), creationflags=subprocess.CREATE_NO_WINDOW)
            used = CREDIT["foobar"]
        else:
            # 不加 --no-terminal 会带一个控制台窗口；播放本身要开窗，所以用 force-window
            subprocess.Popen([str(_mpv(ctx)), str(path), "--no-config", "--force-window=yes",
                              "--title=LAser 预览"],
                             env=_clean_env(), creationflags=subprocess.CREATE_NO_WINDOW)
            used = CREDIT["mpv"]
    except OSError as e:
        return ToolResult(ok=False, error_code="PLAY_FAILED", error=f"播放器起不来：{e}")

    return ToolResult(
        ok=True,
        data={"player": choice, "file": ctx.sandbox.rel(path)},
        summary=f"已在 {choice} 里打开 {path.name}（{_describe(info)}）",
        notes=[f"播放由 {used} 执行，不产出文件、不改原文件"],
    )


TOOLS = [
    Tool(
        name="media_info",
        description=(
            "读音频/视频的基本信息：时长、分辨率、帧率、编码、声道、体积。"
            "裁剪或抓帧之前先调它，才知道能裁到哪儿、该抓哪些时间点。"
            "文件来自上一步产物时用 source:\"s2\"，不要猜路径。"
        ),
        category="read",
        args_model=InfoArgs,
        fn=_media_info,
    ),
    Tool(
        name="trim_media",
        description=(
            "按时间区间裁剪音频或视频，也可只留声音（从视频扒音轨）。"
            "时长写法：90 / 1:30 / 00:01:30。注意是重编码，长片段会慢。"
            "源文件来自上一步产物时用 source:\"s2\"，不要猜 file 路径。"
        ),
        category="compute",
        args_model=TrimArgs,
        fn=_trim,
        write=True,
    ),
    Tool(
        name="grab_frames",
        description=(
            "从视频里抓画面存成 PNG（指定几个时间点，或每隔 N 秒一张）。"
            "抓出来的图可以嵌进报告，也可以直接问模型画面里是什么。"
            "视频来自上一步产物时用 source:\"s2\"，不要猜路径。"
        ),
        category="render",
        args_model=FramesArgs,
        fn=_grab_frames,
        write=True,
    ),
    Tool(
        name="play_media",
        description="在本机播放器里打开这个音视频（音频用 foobar2000，视频用 mpv），让用户亲耳听/亲眼看",
        category="compute",
        args_model=PlayArgs,
        fn=_play,
        # 远程会话在电脑上弹播放器/出声不合适；注册表也会再拦一次。
        local_only=True,
    ),
]
