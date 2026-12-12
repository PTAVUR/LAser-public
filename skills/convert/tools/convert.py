"""格式转换：把文件交给 FlyingMouse Format 的本地命令行去转。

## 这个工具不"实现"转换，它只"接线"

转换由第三方程序完成 —— **FlyingMouse Format（飞鼠格式）**，作者牢蜂（LaoFeng），
仓库 `LaoFeng-mouse/flyingmouse-format`，**非商用许可**（见 `../NOTICE.md`）。
本文件里没有一行做格式解析或转码，只有三件事：定位它、按它的命令行约定调用、
把结果落进沙箱的成品目录。

署名不是客套：那份许可把"保留作者署名、不得套壳换皮"写成了硬条件。
所以 `_credit()` 会跟着每一次成功转换回到对话里。

## 接入方式照搬它自己的约定

飞鼠在「接入 Agent」里会装一个 skill 目录：wrapper + `launcher.json`
（`{schemaVersion, executable, args}`），wrapper 执行 `exe [args] --cli <命令> --json`。
这里照搬这个约定，所以用户在飞鼠里点过「接入 Agent」，本技能就能直接读到那份凭证，
不用再配一遍；没点过也能靠 `FLYINGMOUSE_EXE` 环境变量或默认安装位置找到。

## 两个必须处理的坑

**1. `ELECTRON_RUN_AS_NODE` 会让它"看起来不支持命令行"。**
它是 Electron 应用。调用方环境里只要带着这个变量（很多 Agent 运行时都设着，
用来跑 node 脚本），exe 就会以 node 模式启动，然后对 `--cli` 报
`bad option: --cli` —— 现象和"这程序没有 CLI"一模一样，实际只是环境没清。
`NODE_OPTIONS` 同理（可能注入别人家的 `--require` 钩子，直接让它启动失败）。
两个都在 `_clean_env()` 里清掉，这是本机实测踩出来的，不是防御性编程。

**2. 不给 `--output` 就会落在进程工作目录。**
也就是程序根目录 —— 那里是只读区、也不该出成品。所以路径一律由沙箱算好再传绝对路径。

## 顺带说明为什么不用 `--output` 转多个文件

CLI 的 `--output` 只允许单结果（多个会直接报错）。所以多文件统一走 `--output-dir`
一次调用：既省掉 N 次 Electron 启动（每次 1~2 秒），又保留原文件名、只换后缀 ——
批量转图片时这正是用户想要的。重名它会自己加 `(1)`，我们不去覆盖任何已有文件。
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field

from app.registry import Tool, ToolContext
from app.schemas import ToolResult

# 出处：回答、报错、NOTICE 都从这里取，避免三处写成三个样
CREDIT = {
    "name": "FlyingMouse Format（飞鼠格式）",
    "author": "牢蜂（LaoFeng）",
    "repo": "https://github.com/LaoFeng-mouse/flyingmouse-format",
    "license": "非商用许可",
}

# 这两个变量必须从子进程环境里摘掉，理由见文件头第 1 条
_STRIP_ENV = {"ELECTRON_RUN_AS_NODE", "NODE_OPTIONS"}

# 口语叫法 → 真实扩展名。**只映射明显不是格式名的词**：
# `doc` / `xls` / `ppt` 本身就是真格式（Office 97-2003），映射成 docx 会改变用户原意。
_ALIASES = {
    "word": "docx", "excel": "xlsx", "powerpoint": "pptx",
    "jpeg": "jpg", "tif": "tiff", "markdown": "md", "htm": "html", "text": "txt",
}

_SAFE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


class _CliError(Exception):
    """调用失败。`code` 给程序看（判 NEED_INPUT / INTERNAL），`message` 给用户看。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _exe(ctx: ToolContext) -> Path:
    cfg = getattr(ctx, "cfg", None)
    raw = getattr(cfg, "flyingmouse_exe", None) if cfg else None
    if not raw:
        raise _CliError("NO_ENGINE", "没有配置格式转换程序的位置")
    path = Path(raw)
    if not path.is_file():
        raise _CliError(
            "NO_ENGINE",
            f"没找到格式转换程序：{path}。"
            "装好 FlyingMouse Format 后，把它的 exe 路径填进 .env 的 FLYINGMOUSE_EXE，"
            "或者放进默认安装位置，然后重开程序。",
        )
    return path


def _clean_env() -> dict[str, str]:
    """给子进程的环境：摘掉会让 Electron 变 node 的那两个变量。"""
    from app.childenv import clean_env
    return clean_env()


def _run_cli(ctx: ToolContext, argv: list[str], timeout: float = 0.0) -> dict:
    """跑一次 `exe --cli <argv> --json`，返回解析后的 JSON。

    自己轮询而不是 `subprocess.run(timeout=)`：只有轮询才能在长任务里
    响应「停止」（大视频转码几分钟很正常，`timeout` 只能等到点再杀）。
    """
    exe = _exe(ctx)
    cfg = getattr(ctx, "cfg", None)
    budget = float(timeout or getattr(cfg, "convert_timeout", 900.0) or 900.0)
    cmd = [str(exe), "--cli", *argv, "--json"]
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_clean_env(), creationflags=flags,
            text=True, encoding="utf-8", errors="replace",
        )
    except OSError as e:
        raise _CliError("NO_ENGINE", f"格式转换程序启动不了：{e}") from e

    deadline = time.monotonic() + budget
    while True:
        try:
            out, err = proc.communicate(timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            check = getattr(ctx, "cancelled", None)
            if check is not None and check():
                proc.kill()
                raise _CliError("CANCELLED", "已按你的要求停止本次转换") from None
            if time.monotonic() > deadline:
                proc.kill()
                raise _CliError(
                    "TIMEOUT",
                    f"转换超过 {budget:.0f} 秒还没结束，已中止。"
                    "大视频或扫描版 PDF 会慢，可以拆小一点再试（比如先转前半段）。",
                ) from None

    payload = _parse(out) or _parse(err)
    if proc.returncode == 0 and payload and payload.get("ok") is not False:
        return payload or {}

    # 失败：CLI 把结构化错误写在 stderr（`{"ok":false,"error":...,"errorCode":...}`）
    raw = (err or "").strip() or (out or "").strip()
    message = str((payload or {}).get("error") or "").strip()
    code = str((payload or {}).get("errorCode") or "").strip()

    if "bad option" in raw.lower() and "--cli" in raw:
        # 已经清过环境还这样：多半是调用方在更外层又设了一遍，或者拿到的不是飞鼠的 exe
        raise _CliError(
            "NO_ENGINE",
            f"这个程序不接受 --cli 参数（{raw[:120]}）。"
            "请确认 FLYINGMOUSE_EXE 指向的是 FlyingMouse Format 主程序，"
            "而不是别的 Electron 应用。",
        )
    if not message:
        message = raw[-400:] if raw else f"转换失败（退出码 {proc.returncode}）"
    raise _CliError(code or "CONVERT_FAILED", message)


def _parse(text: str) -> dict | None:
    """CLI 的 stdout 前面会有一个空行，末尾也可能有空行 —— 找到第一段 JSON。"""
    body = (text or "").strip()
    if not body:
        return None
    start = body.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(body[start:])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _norm_format(value: str) -> str:
    """把用户/模型写的格式归一：去点、小写、口语别名换成扩展名。"""
    raw = str(value or "").strip().lower().lstrip(".")
    return _ALIASES.get(raw, raw)


def _safe_name(value: str, fallback: str) -> str:
    name = _SAFE.sub("_", str(value or "").strip()).strip(" .")
    return name or fallback


def _unique(path: Path) -> Path:
    """已存在就加 -2、-3。**绝不覆盖**用户已有的成品。"""
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    for i in range(2, 100):
        candidate = parent / f"{stem}-{i}{suffix}"
        if not candidate.exists():
            return candidate
    return parent / f"{stem}-{int(time.time())}{suffix}"


def _src(ctx: ToolContext, raw: str, what: str = "文件") -> Path:
    path = ctx.sandbox.resolve(str(raw), must_exist=True)
    if not Path(path).is_file():
        raise _CliError("NOT_A_FILE", f"{what}不存在或不是文件：{raw}")
    return Path(path)


def _out_dir(ctx: ToolContext, sub: str) -> Path:
    """成品目录：落在写区里，不存在就建。"""
    name = _safe_name(sub, "转换结果")
    target = Path(ctx.out_path(name))
    target.mkdir(parents=True, exist_ok=True)
    return target


def _rel(ctx: ToolContext, path: str) -> str:
    try:
        return ctx.sandbox.rel(Path(path))
    except Exception:  # noqa: BLE001 —— 万一不在任何区里，至少把文件名给出去
        return Path(path).name


def _display(rel: str) -> str:
    """给人看的成品路径：去掉 `output/` 前缀。

    `sandbox.rel()` 返回虚拟路径（`output/转换结果/a.pdf`），而对话里"成品目录"
    就等于 output —— 直接拼会变成"成品目录（output/转换结果/a.pdf）"，前缀重复。

    **入参必须是已经转好的虚拟路径**（`_collect` 里转的），不能再丢给
    `sandbox.rel()` 一次：相对路径进 `Path.resolve()` 会按**进程工作目录**解析，
    `output/x.pdf` 会变成 `F://LAser//output//x.pdf` —— 看起来像"少了 workspace"，
    实际是多算了一次（2026-11-01 实测踩到）。
    """
    text = str(rel).replace("\\", "/")
    prefix = "output/"
    return text[len(prefix):] if text.startswith(prefix) else text


def _human_size(n: int) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _credit() -> str:
    return f"{CREDIT['name']} · {CREDIT['license']}"


def _engine_tag() -> str:
    """进 summary 的短标注。每次转换都带 —— 署名是那份许可的硬条件，
    而且用户问"用什么转的"时，模型只读得到 summary。"""
    return "引擎：FlyingMouse Format"


def _fail(e: _CliError, password: str = "") -> ToolResult:
    message = e.message
    # 密码绝不能回到对话里；CLI 自己会脱敏，这里再兜一层
    if password:
        message = message.replace(password, "[已隐藏]")
    return ToolResult(ok=False, error_code=e.code, error=message)


# 复用记录放成品目录的隐藏子目录：键是"源文件绝对路径 + 目标格式"，
# 不靠文件名猜 —— `2025/report.docx` 与 `2024/report.pdf` 同 stem 时会串。
_CONVERT_CACHE = ".convert-cache"


def _cache_key(src: Path, target: str) -> str:
    raw = f"{src.resolve()}|{target}".encode("utf-8", "replace")
    return hashlib.sha1(raw).hexdigest()[:16]


def _cache_file(dest_dir: Path, src: Path, target: str) -> Path:
    return dest_dir / _CONVERT_CACHE / f"{_cache_key(src, target)}.json"


def _fresh_output(src: Path, dest_dir: Path, target: str) -> Path | None:
    """同一份源文件上次已经转好、且目标比源文件新 → 直接复用，不再转一遍。

    为什么值得判断：CLI 对已存在的目标会加 `(1)`，用户连点两次「重跑」
    就得到 `a.pdf`、`a (1).pdf`、`a (2).pdf` —— 而转换是幂等的，
    同样的输入没必要再跑一次（每次还要多花 1~2 秒启动 Electron）。

    复用键**必须带上源文件身份**（绝对路径/大小/mtime），不能只看 stem：
    `2025/report.docx` 和 `2024/report.pdf` 都会得到 `report.<target>`，
    只按 stem 命中就会把去年的成品当今年的交付。记录写在
    `<成品目录>/.convert-cache/`，没记录一律重转。
    """
    sidecar = _cache_file(dest_dir, src, target)
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        st = src.stat()
        if (str(data.get("src") or "") != str(src.resolve())
                or int(data.get("size") or -1) != st.st_size
                or int(data.get("mtime_ns") or -1) != st.st_mtime_ns):
            return None
        name = Path(str(data.get("output") or "")).name
        if not name:
            return None
        candidate = dest_dir / name
        if candidate.is_file() and candidate.stat().st_mtime >= st.st_mtime:
            return candidate
    except (OSError, ValueError, TypeError):
        return None
    return None


def _remember_output(dest_dir: Path, src: Path, target: str, name: str) -> None:
    """转换成功后记下"这份源文件 → 这个成品"，下次同源同目标才允许复用。"""
    try:
        st = src.stat()
        sidecar = _cache_file(dest_dir, src, target)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps({
            "src": str(src.resolve()),
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "output": Path(str(name)).name,
        }, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _collect(ctx: ToolContext, payload: dict) -> list[dict]:
    """把 CLI 的 outputs 整理成成品清单（相对路径 + 体积）。"""
    out: list[dict] = []
    for item in payload.get("outputs") or []:
        raw = str(item.get("path") or "")
        if not raw:
            continue
        p = Path(raw)
        out.append({
            "path": _rel(ctx, raw),
            "name": p.name,
            "bytes": p.stat().st_size if p.is_file() else 0,
            "warnings": [str(w) for w in (item.get("warnings") or []) if str(w).strip()],
        })
    return out


# ── 工具 ────────────────────────────────────────────────────────

class ConvertArgs(BaseModel):
    files: list[str] = Field(description="要转换的文件，读区里的相对路径，如 data/合同.docx；可以一次给多个")
    to: str = Field(description="目标格式，不带点：pdf / docx / xlsx / png / jpg / mp3 / txt")
    output_dir: str = Field(default="", description="成品放哪个子目录，默认「转换结果」")
    compression_level: int | None = Field(
        default=None, ge=0, le=9, description="打成 zip 时的压缩级别 0-9，其它格式不用填")
    video_codec: str = Field(default="", description="视频编码：h264 / h265 / av1，不填用默认")
    pdf_action: str = Field(default="", description="PDF 加解密：encrypt 或 decrypt")
    password: str = Field(default="", description="PDF 密码；给了也不要复述给用户")


def _convert_file(ctx: ToolContext, files: list[str], to: str, output_dir: str = "",
                  compression_level: int | None = None, video_codec: str = "",
                  pdf_action: str = "", password: str = "") -> ToolResult:
    if not files:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="没有要转换的文件")
    target = _norm_format(to)
    if not target:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="没说转成什么格式（to 是空的）")

    try:
        sources = [_src(ctx, f) for f in files]
        dest = _out_dir(ctx, output_dir)
    except _CliError as e:
        return _fail(e, password)
    except Exception as e:  # noqa: BLE001 —— 沙箱拒绝也走这里，原话给用户
        return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))

    # 单文件时先看能不能复用上次的结果（理由见 _fresh_output）
    if len(sources) == 1:
        reused = _fresh_output(sources[0], dest, target)
        if reused is not None:
            rel = _rel(ctx, str(reused))
            return ToolResult(
                ok=True,
                data={"target": target, "outputs": [{"path": rel, "name": reused.name,
                                                     "bytes": reused.stat().st_size,
                                                     "warnings": []}],
                      "dir": _rel(ctx, str(dest)), "reused": True},
                summary=(f"{sources[0].name} 上次已经转成 {target}，源文件没动过，"
                         f"直接复用 → 成品目录/{_display(rel)}｜{_engine_tag()}"),
                notes=[f"转换引擎：{_credit()} · {CREDIT['repo']}"],
                artifacts=[rel],
            )

    argv = ["convert", *[str(p) for p in sources], "--to", target,
            "--output-dir", str(dest)]
    if compression_level is not None:
        argv += ["--compression-level", str(int(compression_level))]
    if video_codec:
        argv += ["--video-codec", str(video_codec)]
    if pdf_action:
        argv += ["--pdf-action", str(pdf_action)]
    if password:
        argv += ["--password", str(password)]

    if len(sources) > 2:
        # 大文件/多文件先打一招呼：视频转码能跑到几分钟，界面不能一直静默
        try:
            ctx.emit({"type": "notice", "level": "info",
                      "message": f"正在把 {len(sources)} 个文件转成 {target}，大文件要等一会儿…"})
        except Exception:  # noqa: BLE001
            pass

    try:
        payload = _run_cli(ctx, argv)
    except _CliError as e:
        # "这个格式转不了"是最常见的失败，光说不能转没用 —— 顺手告出它能转成什么，
        # 用户（和模型）下一步才知道往哪走。多花一次 Electron 启动，只在失败时发生。
        if e.code == "TARGET_UNAVAILABLE_FOR_SOURCE" and len(sources) == 1:
            listed = _targets_brief(ctx, sources[0].name)
            if listed:
                return ToolResult(
                    ok=False, error_code=e.code,
                    error=f"{sources[0].name} 转不了 {target}。它能转成：{listed}",
                )
        return _fail(e, password)

    outs = _collect(ctx, payload)
    if not outs:
        return ToolResult(ok=False, error_code="NO_OUTPUT",
                          error="转换程序没有报错，但也没产出文件。换个目标格式再试，"
                                "或先查一下这个文件支持转成什么（format_targets）")

    # 只记"单源 → 单成品"：PPT 转图这类一次出多张，记下来反而会让下次只认一张。
    if len(sources) == 1 and len(outs) == 1:
        _remember_output(dest, sources[0], target, outs[0]["name"])

    warnings = sorted({w for o in outs for w in o["warnings"]})
    head = (f"把 {sources[0].name} 转成 {target}" if len(sources) == 1
            else f"把 {len(sources)} 个文件转成 {target}")
    total = sum(o["bytes"] for o in outs)
    tail = (f"成品目录/{_display(outs[0]['path'])}"
            if len(outs) == 1
            else f"成品目录/{dest.name}/ 共 {len(outs)} 个、{_human_size(total)}")
    return ToolResult(
        ok=True,
        data={"target": target, "outputs": outs, "dir": _rel(ctx, str(dest))},
        summary=f"{head} → {tail}｜{_engine_tag()}",
        warnings=warnings,
        notes=[f"转换引擎：{_credit()} · {CREDIT['repo']}"],
        artifacts=[o["path"] for o in outs],
    )


def _targets_brief(ctx: ToolContext, name: str) -> str:
    """查一下能转成什么，拼成一行给人看。查不到就返回空串（不要因此再报一个错）。"""
    try:
        data = _run_cli(ctx, ["targets", name], timeout=120)
    except _CliError:
        return ""
    opts = [str(t) for t in (data.get("targets") or []) if str(t).strip() and t != "zip"]
    return "、".join(opts)


class TargetsArgs(BaseModel):
    file: str = Field(description="文件名或扩展名，如 report.docx 或 docx")


def _format_targets(ctx: ToolContext, file: str) -> ToolResult:
    name = str(file or "").strip()
    if not name:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="给一个文件名或扩展名")
    try:
        data = _run_cli(ctx, ["targets", name], timeout=120)
    except _CliError as e:
        return _fail(e)

    ext = str(data.get("extension") or "").strip()
    category = str(data.get("category") or "").strip()
    targets = [str(t) for t in (data.get("targets") or []) if str(t).strip()]
    if not ext:
        return ToolResult(ok=False, error_code="BAD_ARGS", error=f"没认出这是什么格式：{name}")

    # `zip` 任何文件都能转，放在列表里会稀释重点，单独提一句
    real = [t for t in targets if t != "zip"]
    listed = "、".join(real) if real else "（没有可转的格式）"
    extra = "；也能直接打包成 zip" if "zip" in targets else ""
    exp = "（这类格式标为实验性，复杂的可能还原不到位）" if data.get("experimental") else ""
    return ToolResult(
        ok=True,
        data={"extension": ext, "category": category,
              "targets": targets, "experimental": bool(data.get("experimental"))},
        summary=f"{ext} 属于 {category or '未知'} 类，可转成：{listed}{extra}{exp}",
        notes=[f"查询由 {_credit()} 提供"],
    )


class ImagesToPdfArgs(BaseModel):
    images: list[str] = Field(description="图片路径，按希望的页序排")
    output: str = Field(default="", description="成品文件名，默认「合并图片.pdf」")


def _images_to_pdf(ctx: ToolContext, images: list[str], output: str = "") -> ToolResult:
    if len(images) < 1:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="至少要给一张图片")
    try:
        sources = [_src(ctx, f, "图片") for f in images]
        dest = _unique(Path(ctx.out_path(_safe_name(output, "合并图片") + ("" if str(output).lower().endswith(".pdf") else ".pdf"))))
    except _CliError as e:
        return _fail(e)
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))

    try:
        payload = _run_cli(ctx, ["images-to-pdf", *[str(p) for p in sources],
                                 "--output", str(dest)])
    except _CliError as e:
        return _fail(e)

    outs = _collect(ctx, payload)
    if not outs:
        return ToolResult(ok=False, error_code="NO_OUTPUT", error="没有生成 PDF")
    size = outs[0]["bytes"]
    return ToolResult(
        ok=True,
        data={"outputs": outs},
        summary=(f"把 {len(sources)} 张图合成一份 PDF → 成品目录/"
                 f"{_display(outs[0]['path'])}（{_human_size(size)}）｜{_engine_tag()}"),
        notes=[f"转换引擎：{_credit()} · {CREDIT['repo']}"],
        artifacts=[o["path"] for o in outs],
    )


class MergePdfsArgs(BaseModel):
    pdfs: list[str] = Field(description="PDF 路径，按希望的先后顺序排")
    output: str = Field(default="", description="成品文件名，默认「合并文档.pdf」")


def _merge_pdfs(ctx: ToolContext, pdfs: list[str], output: str = "") -> ToolResult:
    if len(pdfs) < 2:
        return ToolResult(ok=False, error_code="BAD_ARGS",
                          error="合并 PDF 至少要两份；只有一份的话直接给用户就好")
    try:
        sources = [_src(ctx, f, "PDF") for f in pdfs]
        name = _safe_name(output, "合并文档")
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        dest = _unique(Path(ctx.out_path(name)))
    except _CliError as e:
        return _fail(e)
    except Exception as e:  # noqa: BLE001
        return ToolResult(ok=False, error_code="BAD_ARGS", error=str(e))

    try:
        payload = _run_cli(ctx, ["merge-pdfs", *[str(p) for p in sources],
                                 "--output", str(dest)])
    except _CliError as e:
        return _fail(e)

    outs = _collect(ctx, payload)
    if not outs:
        return ToolResult(ok=False, error_code="NO_OUTPUT", error="没有生成 PDF")
    return ToolResult(
        ok=True,
        data={"outputs": outs, "merged": len(sources)},
        summary=(f"把 {len(sources)} 份 PDF 合成一份 → 成品目录/"
                 f"{_display(outs[0]['path'])}（{_human_size(outs[0]['bytes'])}）"
                 f"｜{_engine_tag()}"),
        notes=[f"转换引擎：{_credit()} · {CREDIT['repo']}"],
        artifacts=[o["path"] for o in outs],
    )


TOOLS = [
    Tool(
        name="convert_file",
        description=(
            "把文件从一种格式转成另一种（docx/wps→pdf、pdf→docx 或 xlsx、heic/RAW→jpg、"
            "xlsx↔csv/ods、pptx→png/jpg、视频→gif 或抽音频、epub/mobi→txt 等）。"
            "可一次传多个文件批量转，成品落在成品目录，原件不动。"
        ),
        category="compute",
        args_model=ConvertArgs,
        fn=_convert_file,
        write=True,
    ),
    Tool(
        name="format_targets",
        description=(
            "查一个文件（或扩展名）能转成哪些格式。不确定某个转换做不做得到时先问它，"
            "别直接试 —— 转不成的目标格式会白跑一趟。"
        ),
        category="read",
        args_model=TargetsArgs,
        fn=_format_targets,
    ),
    Tool(
        name="images_to_pdf",
        description="把多张图片按给定顺序合成一份 PDF（扫描件、聊天记录长图、相册都可以）",
        category="compute",
        args_model=ImagesToPdfArgs,
        fn=_images_to_pdf,
        write=True,
    ),
    Tool(
        name="merge_pdfs",
        description="把多份 PDF 按给定顺序合成一份（合同附件、拆分过的报告、多张发票）",
        category="compute",
        args_model=MergePdfsArgs,
        fn=_merge_pdfs,
        write=True,
    ),
]
