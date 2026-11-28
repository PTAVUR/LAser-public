"""把启动动画的旁白合成好、存成音频文件（`web/splash/audio/line-*.mp3`）。

## 为什么预合成，而不是启动时现念

两个硬约束：

1. **启动画面出现时后端还没监听**（窗口先开、再起服务，否则用户盯着黑屏等 pandas）。
   所以页面里任何 `<link>` / `<script src>` 都取不到 —— 音频只能**内联进 HTML**。
2. **现合成一句要 1~3 秒**（冷启动十几秒）。动画每一拍都要等这句念完才推进，
   当场合成就是把开场变成幻灯片。

所以：平时用这个脚本合成一次，产物跟着程序走，开机直接播。
换声线 / 换录音 / 改台词之后重跑一次即可。

## 台词

取动画里那行**中文大字**，六段：五步旁白 + 落幕词。落幕词不带名字 ——
名字是运行时才定的（系统用户名），固定素材念不出来。

**注意：`LINES` 里的英文不等于素材里念的内容。** 它只是 TTS 回落用的文案，
照抄上游 `STEPS[].say`（2026-11-01 核对上游 `AUDIO-FIELDS.md` 才知道：那六段
素材其实是上游从一段第三方视频里剪的真人声，念的词与 `say` 并不逐字一致 ——
比如 line-2 素材说的是 "ID confirmed"、`say` 写的是 "Identity verification."）。
所以**不要**拿 `LINES` 反推素材对不对，要听/转写素材本身。

## 语言

程序**只带英文那一套**（`web/splash/audio/en/`）。脚本仍支持三种：

    python scripts/make_splash_audio.py --lang en ...       # 默认，就是仓库里这套
    python scripts/make_splash_audio.py --lang all ...      # 中/英/日 各六段（备用）

台词表在下面的 `LINES`（只影响 TTS 回落，见上一节）；中文与原动画一致；
日文按同样语义翻译。要换回多语，把对应目录放进 `web/splash/audio/` 并改
`app/splash.py::_AUDIO_LANG` 即可。

## 两种嗓子

    python scripts/make_splash_audio.py                    # 用默认声线（缇宝）
    python scripts/make_splash_audio.py --style 缇宝_温柔
    python scripts/make_splash_audio.py --list             # 看有哪些声线

    # 用"原版那把嗓子"念中文：参考音频是从原片里截的 3.45 秒（英文）
    python scripts/make_splash_audio.py \
        --ref data/splash/ref-original.wav \
        --prompt "Access permission required. Identity verification." \
        --prompt-lang en

为什么 `--ref` 单独一条路：那条嗓子不该混进 QQ 机器人的声线表（`tts/refs/` 是
人家自己的资产目录）。所以它只作为一次性的参考音频传进来，不落进声线列表。

## 校时值：为什么合成完还要再动时间轴

跨语种零样本（英文参考 + 中文台词）的韵律不稳：同一句话，模型有时念 1.9 秒、
有时拖到 7.4 秒（复读/拖腔）。这不是参数没调对，是这套权重的老毛病。

所以编码前先按**字数**估一个目标时长（`0.30 秒/字 + 0.45 秒` 余量），
偏离超过 10% 就用 ffmpeg 的 `atempo` 拉到目标（`atempo` 改节奏**不改音高**，
所以音色还是同一个人）。同时统一响度到 -16 LUFS，免得一句响一句轻。

## 换素材之后

`--takes <目录>`：不合成，直接把已有 wav（`line-1.wav` …）编码进存储。
原件留在 `data/splash/takes/`。语音服务没开也能跑这一条。

**编码原声素材时必须加 `--native`**（原声模式，两件事一起变）：

1. **不校速**。下面的校速是给"跨语种克隆拖腔"用的，套在真人录音上会把正常的句子
   拉歪（实测 line-3~5 被拉慢到 0.85 倍、一句 `Welcome.` 被拉快到 1.5 倍）。
2. **不用 loudnorm，改成按 LUFS 对齐**。单遍 loudnorm 在 1~2 秒的短句上会退化成
   "按峰值归一"：同一段录音剪出来的六句（原本 −23.0~−24.0，只差 1 dB）被它拉成
   −17.0~−20.8，差 3.8 dB，听着忽大忽小。改成"量出积分响度 → 乘一个定值增益"
   之后极差 0.08 dB。

现在英文那套就是这么来的：

    python scripts/make_splash_audio.py --takes data/splash/takes --lang en \
        --only line-1,line-2,line-3,line-4,line-5,line-6 --native
`--lang all` 时按 `<目录>/<lang>/line-N.wav` 找，单语言时也认扁平目录。

前置（合成时）：语音服务得在跑（`tts\\启动语音服务.bat`，或设置页的「启动语音服务」）。
产物：`web/splash/audio/<zh|en|ja>/line-1..6.mp3`（48 kbps 单声道，每套约 60~90 KB）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT_ROOT = ROOT / "web" / "splash" / "audio"

# 台词：与 web/splash/splash.js 里 STEPS 的 `zh` 一一对应。
# 英文这一段**只给 TTS 回落用**，照抄上游 STEPS 的 `say`。它与真声素材念的
# 并不逐字一致（上游素材是从第三方视频剪的真人声），别拿它当"素材该说什么"的准绳。
# 日文按同样语义翻译。line-6 是终幕那句。
LINES: dict[str, list[tuple[str, str]]] = {
    "zh": [
        ("line-1", "需要访问许可。"),
        ("line-2", "身份资料确认。"),
        ("line-3", "接收访问需求。"),
        ("line-4", "开始读取权限。"),
        ("line-5", "读取完毕，核验通过。"),
        ("line-6", "欢迎访问。"),
    ],
    "en": [
        ("line-1", "Access permission required."),
        ("line-2", "Identity verification."),
        ("line-3", "Access request received."),
        ("line-4", "Beginning permission read."),
        ("line-5", "Read complete. Verification passed."),
        # **`laser` 必须全小写**：写成 `LAser` / `LAser AGENT` 时克隆腔会逐字母念成
        # "L-A-S-E-R"，或者把 "laser agent" 念成 "Lay's Aragent"（试了 6 个种子
        # 全糊）。全小写它才会当成一个词读成 /ˈleɪzə/。
        ("line-6", "Welcome to laser."),
    ],
    "ja": [
        ("line-1", "アクセス許可が必要です。"),
        ("line-2", "本人確認を行います。"),
        ("line-3", "アクセス要求を受け付けました。"),
        ("line-4", "権限の読み取りを開始します。"),
        ("line-5", "読み取り完了、検証に合格しました。"),
        ("line-6", "ようこそお越しくださいました。"),
    ],
}
LANGS = tuple(LINES)


def _ffmpeg() -> str | None:
    """找一个能用的 ffmpeg。找不到就退回 wav（大 6 倍，但还能用）。"""
    import shutil

    for cand in (shutil.which("ffmpeg"),
                 r"F:\dsh\plugins\napcat\tts\app\GPT-SoVITS-v2pro-20250604-nvidia50\runtime\ffmpeg.exe"):
        if cand and Path(cand).is_file():
            return cand
    return None


def _duration(wav: bytes) -> float:
    """wav 有多长（秒）。读不出来就当 0 —— 调用方会退回"不改节奏"。"""
    import io
    import wave

    try:
        with wave.open(io.BytesIO(wav)) as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, OSError, EOFError):
        return 0.0


# 每种语言的"一个字占多久"差得很远，别用同一个系数：
#   中文 一个字 ≈ 一个音节（0.30 秒）
#   日文 一个假名 ≈ 一モーラ（0.17 秒）
#   英文 一个字母远不到一个音节（0.062 秒，约 150 词/分）
# 系数是拿"念得正常"的那几句反推的，换台词后如果觉得整体偏快/偏慢，调这里。
SEC_PER_CHAR = {"zh": 0.30, "en": 0.062, "ja": 0.17}
# 原声模式的统一响度目标。取 -20（而不是合成音的 -16）：真人录音峰值本来就高，
# 顶到 -16 会把 line-2 / line-5 推到 0 dBFS 附近。
NATIVE_LUFS = -20.0
TAIL_PAD = 0.45
# 偏离不超过 10% 就不动 —— 轻微差别听不出来，动了反而多一次重采样
TEMPO_TOLERANCE = 0.10
# 上限给到 1.5：跨语种偶尔拖到 1.7 倍，卡在 1.35 会留下明显偏慢的句子。
# atempo 到 1.5 仍然听不出"变声"，只是语速紧一点。
TEMPO_RANGE = (0.85, 1.5)
# 句中有停顿（逗号/句号）时，真实时长天生多一截，别拿单句的系数去压它
BREAK_PAD = 0.25


def _target_seconds(text: str, lang: str = "zh") -> float:
    """这句话"应该"念多久。

    只数**发音的字**：标点本身不占时间，把「。」也算进去会让短句被误判成
    "念快了"，然后被莫名其妙地拉慢（终幕那句就这么被拖长过 15%）；
    但句中的逗号/句号确实要停顿，按 `BREAK_PAD` 单独补。
    """
    spoken = re.sub(r"[，。、！？,.!?;；:：\s]", "", text)
    if not spoken:
        return 0.0
    breaks = len(re.findall(r"[，。、！？,.!?;；]", text)) - 1
    return (SEC_PER_CHAR.get(lang, SEC_PER_CHAR["zh"]) * len(spoken) + TAIL_PAD
            + BREAK_PAD * max(0, breaks))


def _tempo(wav: bytes, text: str, lang: str = "zh") -> float:
    """算出要把这段音频拉快/拉慢多少倍才回到自然语速。1.0 = 不动。"""
    target = _target_seconds(text, lang)
    dur = _duration(wav)
    if target <= 0 or dur <= 0:
        return 1.0
    ratio = dur / target
    # 不对称：念慢了要拉快（拖腔最毁节奏），念得略快就随它去 ——
    # 硬把一句 1.2 秒的短句拉成 1.5 秒，听起来像在拖长音。
    if ratio <= 1.0:
        return 1.0 if ratio >= 0.70 else max(TEMPO_RANGE[0], ratio)
    if ratio <= TEMPO_TOLERANCE + 1.0:
        return 1.0
    return min(TEMPO_RANGE[1], ratio)


def _trim(wav: bytes, pad: float = 0.04) -> bytes:
    """剪掉首尾静音。

    为什么必须剪：合成的 wav 尾巴上常挂着 0.3~0.5 秒静音，校时值会把这段
    也算进"这句话有多长"，于是把一句本来正常的话又拉快 35%（实测踩到：
    `Identity verification.` 被拉成 1.36 秒，听着像赶场）。
    只处理 16 位单声道 PCM —— 别的格式原样返回，不猜。
    """
    import array
    import io
    import wave

    try:
        with wave.open(io.BytesIO(wav)) as w:
            ch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
    except (wave.Error, OSError, EOFError):
        return wav
    if sw != 2 or ch != 1 or not raw:
        return wav
    a = array.array("h")
    a.frombytes(raw)
    loud = [i for i, v in enumerate(a) if abs(v) > 500]    # ≈ 满量程的 1.5%
    if not loud:
        return wav
    edge = int(pad * sr)
    start = max(0, loud[0] - edge)
    end = min(len(a), loud[-1] + edge)
    if end - start >= len(a) * 0.97:      # 基本没剪掉什么，别多一次重写
        return wav
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sr)
        out.writeframes(a[start:end].tobytes())
    return buf.getvalue()


def _lufs(wav: bytes, ffmpeg: str) -> float | None:
    """这段音频的积分响度（LUFS）。量不出来返回 None。

    借 `loudnorm` 的 `print_format=json` 读 `input_i` —— 它只测量、不处理，
    比另找一带 ebur128 解析文本稳。**注意别拿它的输出当结论**：单遍 loudnorm
    在短句上会退化成"按峰值归一"，那就是我们踩过的坑。
    """
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="laser-lufs-") as tmp:
            src = Path(tmp) / "in.wav"
            src.write_bytes(wav)
            r = subprocess.run(
                [ffmpeg, "-hide_banner", "-nostats", "-i", str(src),
                 "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                 "-f", "null", "-"],
                capture_output=True, text=True, timeout=120)
        m = re.search(r'\{[^{}]*"input_i"[^{}]*\}', r.stderr, re.S)
        return float(json.loads(m.group(0))["input_i"]) if m else None
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        return None


def _to_mp3(wav: bytes, dst: Path, ffmpeg: str, tempo: float = 1.0,
            gain_db: float | None = None) -> bool:
    """wav → mp3，顺手校时值、统一响度。

    `atempo` 只改节奏不改音高：拖腔的那句被拉回正常语速，音色不变。
    超过 2 倍或低于 0.5 倍 FFmpeg 不接受 `atempo` 单值，这里的分支已经夹在
    0.85~1.35，够用了。
    """
    with tempfile.TemporaryDirectory(prefix="laser-splash-") as tmp:
        src = Path(tmp) / "in.wav"
        src.write_bytes(wav)
        filters = []
        if abs(tempo - 1.0) > 0.001:
            filters.append(f"atempo={tempo:.4f}")
        if gain_db is not None:
            # 原声模式：一个定值增益，不动动态。峰值上限在调用方算好（-20 LUFS
            # 时实测最热的 line-5 也只到 -1.1 dBFS，够不着削波）。
            filters.append(f"volume={gain_db:.2f}dB")
        else:
            # 单遍响度归一化：够用，不必跑两遍拿到精确增益
            filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
               "-af", ",".join(filters),
               "-ac", "1", "-ar", "24000", "-b:a", "48k", str(dst)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=120)
            return dst.is_file() and dst.stat().st_size > 1024
        except (OSError, subprocess.SubprocessError):
            return False


def main() -> int:
    ap = argparse.ArgumentParser(description="合成启动动画旁白")
    ap.add_argument("--style", default="", help="声线名；留空用设置里的默认声线")
    ap.add_argument("--ref", default="",
                    help="用一段指定参考音频（表外嗓子），配上 --prompt 一起用")
    ap.add_argument("--prompt", default="", help="参考音频里说的那句话（--ref 时必填）")
    ap.add_argument("--prompt-lang", default="", help="参考音频的语言：zh / en")
    ap.add_argument("--infer", default="",
                    help='推理参数（JSON），如 {"temperature":0.8,"repetition_penalty":1.5}。'
                         '不给时用温度 0.8 / 重复惩罚 1.5 —— 拖腔少一些')
    ap.add_argument("--tries", type=int, default=1,
                    help="每句合成几次、挑最接近目标时长的（默认 1；跨语种建议 3）")
    ap.add_argument("--save-takes", default="",
                    help="把挑中的原始 wav 另存到这个目录（<目录>/<lang>/line-N.wav）")
    ap.add_argument("--list", action="store_true", help="列出可用声线就退出")
    ap.add_argument("--lang", default="en", choices=(*LANGS, "all"),
                    help="配音语言：en / zh / ja / all（默认 en —— 程序只带英文那一套）")
    ap.add_argument("--only", default="",
                    help="只做这几句（逗号分隔，如 line-5,line-6）—— 重录单句时用，"
                         "别的句子一个字节都不动")
    ap.add_argument("--takes", default="",
                    help="不合成，直接编码这个目录里已有的 line-N.wav（服务没开也能跑）")
    ap.add_argument("--native", "--keep-speed", dest="native", action="store_true",
                    help="原声模式（真人录音）：① 不做语速校准；② 响度按 LUFS 对齐，"
                         "不用 loudnorm —— 它在 1~2 秒的短句上实际是按**峰值**归一的，"
                         "会把同一段录音剪出来的六句拉出 3.8 dB 的差（实测）")
    args = ap.parse_args()

    from app import voice

    if args.list:
        for s in voice.styles():
            print(("  " if s["usable"] else "  x ") + s["name"]
                  + (f"  —— {s['problem']}" if s["problem"] else ""))
        return 0

    try:
        infer = json.loads(args.infer) if args.infer.strip() else {}
    except json.JSONDecodeError:
        print(f"--infer 不是合法 JSON：{args.infer}")
        return 2
    if not infer and args.ref:
        # 跨语种零样本最怕默认那套高温高随机：先给一组稳一点的
        infer = {"temperature": 0.8, "repetition_penalty": 1.5}

    takes = Path(args.takes) if args.takes else None
    if takes:
        if not takes.is_dir():
            print(f"素材目录不在：{takes}")
            return 2
        label = f"直接编码已有素材：{takes}"
        render = None
    elif args.ref:
        if not voice.online():
            print(f"语音服务没在跑（{voice.service_url()}）。")
            print("先双击 tts\\启动语音服务.bat，再跑这个脚本。")
            return 2
        ref = Path(args.ref)
        if not ref.is_file():
            print(f"参考音频不在：{ref}")
            return 2
        label = f"原版参考音频 {ref.name}"
        if not args.prompt:
            print("  ! 没给 --prompt：音色相似度会明显下降（prompt_text 必须与录音一致）")
        def render(text, inf=None):
            return voice.synth_with_ref(text, ref=str(ref),
                                        prompt_text=args.prompt,
                                        prompt_lang=args.prompt_lang,
                                        name="原版", infer=inf or infer)
    else:
        if not voice.online():
            print(f"语音服务没在跑（{voice.service_url()}）。")
            print("先双击 tts\\启动语音服务.bat，再跑这个脚本。")
            return 2
        entry = voice.pick_style(args.style or None)
        label = f"声线：{entry['name']}（参考音频 {entry['ref_name']}）"
        def render(text, inf=None):
            return voice.synth_with_ref(text, ref=entry["ref"],
                                        prompt_text=entry["prompt_text"],
                                        prompt_lang=entry["prompt_lang"],
                                        name=entry["name"],
                                        infer={**(entry.get("infer") or {}), **(inf or infer)})

    print(label)
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        print("  ! 没找到 ffmpeg，退回 wav（内联后页面会大 6 倍）")

    langs = list(LANGS) if args.lang == "all" else [args.lang]
    grand = 0
    want = {x.strip() for x in (args.only or "").split(",") if x.strip()}
    if want and not any(n in want for n, _ in LINES[langs[0]]):
        print(f"  x --only 里没有一句是这台机器上的台词：{sorted(want)}")
        return 2
    for lg in langs:
        lines = [x for x in LINES[lg] if not want or x[0] in want]
        out_dir = OUT_ROOT / lg
        out_dir.mkdir(parents=True, exist_ok=True)
        print(f"[{lg}] → {out_dir}")
        total = 0
        for name, text in lines:
            info = {}
            if takes:
                # --lang all 时按语言分目录；只跑一种语言时也认扁平目录
                cand = takes / lg / f"{name}.wav"
                src = cand if cand.is_file() else takes / f"{name}.wav"
                if not src.is_file():
                    print(f"  x {name} 没有素材：{cand}")
                    return 1
                wav = _trim(src.read_bytes())
            else:
                wav = info = None
                best = None
                target = _target_seconds(text, lg)
                tries = max(1, args.tries)
                for k in range(tries):
                    inf = dict(infer)
                    if tries > 1:
                        # 换种子而不是换参数：同样的音色，只是别每次都撞上同一次拖腔
                        inf["seed"] = 4242 + 137 * k
                    try:
                        cand, cand_info = render(text, inf)
                    except voice.VoiceError as exc:
                        print(f"  x {name} 合成失败：{exc.message}")
                        return 1
                    cand = _trim(cand)
                    dur = _duration(cand)
                    score = abs(math.log(dur / target)) if dur > 0 else 9.9
                    if best is None or score < best[0]:
                        best = (score, cand, cand_info)
                    if score <= 0.10:      # 已经够准，不用再试
                        break
                _, wav, info = best
                if args.save_takes:
                    keep = Path(args.save_takes) / lg / f"{name}.wav"
                    keep.parent.mkdir(parents=True, exist_ok=True)
                    keep.write_bytes(wav)
            dst = out_dir / f"{name}.mp3"
            if args.native:
                # 原声：语速不动，响度**按 LUFS 对齐**（不是按峰值）。
                # 这几句本来就剪自同一段录音，彼此只差 1 dB；逐条 loudnorm 之后
                # 反而变成 3.8 dB（它把每条都顶到峰值上限），听起来忽大忽小。
                tempo = 1.0
                got = _lufs(wav, ffmpeg) if ffmpeg else None
                gain = (NATIVE_LUFS - got) if got else 0.0
            else:
                tempo = _tempo(wav, text, lg)
                gain = None
            ok = bool(ffmpeg) and _to_mp3(wav, dst, ffmpeg, tempo, gain_db=gain)
            if not ok:
                dst = out_dir / f"{name}.wav"
                dst.write_bytes(wav)
            size = dst.stat().st_size
            total += size
            grand += size
            hit = "（缓存）" if info.get("cached") else ""
            pace = "" if abs(tempo - 1.0) < 0.001 else f"  校速 ×{tempo:.2f}"
            print(f"  {dst.name:14s} {size / 1024:6.1f} KB  {_duration(wav):5.2f}s  "
                  f"{text}{hit}{pace}")

        # 换过格式/换过声线时把对不上的旧文件清掉，免得内联时两份都进页面。
        # **必须按这一语言的全部台词判**，不能按本次要做的 `lines`：
        # `--only line-5,line-6` 只做两句时，按 lines 判会把另外四句当"旧文件"删掉
        # （2026-11-01 实测踩到，line-1~4 被清空，页面只剩两段旁白）。
        keep_names = {n for n, _ in LINES[lg]}
        for stale in out_dir.iterdir():
            if stale.suffix in (".mp3", ".wav") and stale.stem not in keep_names:
                stale.unlink()
        print(f"  小计 {total / 1024:.1f} KB")

    # 老布局（中文素材直接躺在 audio/ 下）留下的文件必须清掉：
    # 它们和 zh/ 里的那份同名，留着会让"到底哪份在内联"变成谜
    for stale in OUT_ROOT.iterdir():
        if stale.is_file() and stale.suffix in (".mp3", ".wav"):
            stale.unlink()

    print(f"合计 {grand / 1024:.1f} KB → {OUT_ROOT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
