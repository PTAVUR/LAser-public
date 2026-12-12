# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：生成单文件 LAser.exe。

    python -m PyInstaller laser.spec --noconfirm

关键点：
1. `datas` 把 web/ 整目录塞进包里，运行时从 sys._MEIPASS 读；
2. `.env` **不打包**（可能含你的 API Key），只带 `.env.example` 模板，
   首次启动在 exe 旁边自动生成默认 .env；
3. uvicorn / webview / clr_loader 都是运行时动态导入，必须显式收集子模块，
   否则打出来的 exe 一启动就 ModuleNotFoundError。
"""
import os
import time
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# ── 打包时间写进 app/_build.py ──
# 为什么要这么干：exe 是单文件，运行时解压到 %TEMP%\_MEIxxxx，目录里 web/index.html 的
# mtime 变成"解压时间"，界面上"关于 → 界面版本"每次启动都不一样，用户没法判断
# 自己跑的是哪一版（踩过：换了包还以为没生效）。这里在打包时把时间写死进程序里。
_BUILD_STAMP = time.strftime("%Y-%m-%d %H:%M")
Path(SPECPATH, "app", "_build.py").write_text(
    f'"""打包时间（由 laser.spec 在打包时写入，别手改）。"""\nBUILD = "{_BUILD_STAMP}"\n',
    encoding="utf-8",
)

hiddenimports = []
hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("webview")
hiddenimports += collect_submodules("clr_loader")
hiddenimports += collect_submodules("anyio")
# edge-tts 是 `app/edge.py` 里**函数内**才 import 的（没装就不该拖垮启动）。
# 静态分析能看到这句 import，但它的子模块（drm / communicate）里有按需加载，
# 不显式收集的话打包后一点「晓晓」就 ModuleNotFoundError。
hiddenimports += collect_submodules("edge_tts")
hiddenimports += collect_submodules("aiohttp")
# 生成工具（toolsmith）允许 import PIL；那类代码是运行时从 skills/ 加载的，
# 静态分析看不到，不收集的话打包版一用图片工具就 ModuleNotFoundError。
hiddenimports += collect_submodules("PIL")
# 生成工具允许 import pptx（python-pptx）；打包后按需从 skills/ 加载，
# 静态分析看不到。它自带默认模板，数据文件也要一起收。
hiddenimports += collect_submodules("pptx")
# 文档预览：LibreOffice 是外部程序，但 PDF 逐页渲染是进程内的 pypdfium2。
# 这两个 import 在函数里/运行时才走到，静态分析容易漏；漏了打包版预览会直接空白。
hiddenimports += collect_submodules("pypdfium2")
hiddenimports += collect_submodules("pypdfium2_raw")
hiddenimports += ["app.libreoffice", "app.slide_render"]
hiddenimports += [
    # 技能模块是运行时从 skills/ 里动态加载的，它 `from app import toolsmith` 这一句
    # PyInstaller 静态分析看不见 —— 不写进来，打包后工具箱子技能会整块"模块加载失败"。
    "app.toolsmith",
    # `app/api/plugins.py` 里是函数内 `from ..dsh_web import launch`：
    # 那个 import 只在用户点"打开 dsh 界面"时才走到，静态分析容易漏。
    "app.dsh_web",
    # 同理：`skills/media/tools/media.py` 里是 `from app import model_caps`，
    # 那句只在该技能被调用时才走到，静态分析看不见 —— 不写进来，打包后
    # 一调音视频工具就 ImportError（技能本身加载正常，错误要等用到才炸）。
    "app.model_caps",
    # 同一个坑（2026-11-17）：`skills/convert/tools/format.py` 里的
    # `from app import formats` 也是运行时才走到。不写进来，打包后
    # 私有格式那四个工具一调就 ImportError，而技能本身加载完全正常。
    "app.formats",
    # 多机器人（2026-11-22）：`app/api/runs.py` / `app/cli.py` 里是函数内
    # `from ..orchestrator import run_agent`——只有切到新架构那一轮才走到。
    # 不写进来，打包版一切「多机器人」就 ModuleNotFoundError。
    "app.orchestrator",
    # 技能模块 research.py 里的运行时 import，静态分析看不见
    "app.identify",
    "app.semantics",
    # 技能模块里 `from app import prst`，同样是运行时 import
    "app.prst",
    # 通用 TLV 与格式档案（技能模块运行时 import）
    "app.tlv",
    # 技能模块里 `from app import offline`（离线体检），运行时才走到
    "app.offline",
    "app.format_kb",
    # NCM 的 AES 是函数内 import：静态分析容易漏，漏了打包后一解 .ncm 就 ImportError
    "app.ncm",
    "Crypto.Cipher.AES",
    "docx",
    "pptx",
    "fpdf",
    "openpyxl",
    "xlrd",
    "lxml",
    "lxml.etree",
    "clr",
    "pythonnet",
    "app.server",
    "app.desktop",
    "app.security.tls",
    "app.remote_confirm",
    "cryptography",
    "pydantic_core",
    "encodings.idna",
]

def _web_datas() -> list[tuple[str, str]]:
    """web/ 逐文件收集，排除权利不清晰的启动音频和 .bak 备份。"""
    out: list[tuple[str, str]] = []
    root = os.path.join(SPECPATH, "web")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if ".bak-" in name.lower() or rel.startswith("splash/audio/"):
                continue
            out.append((full, os.path.join("web", os.path.dirname(rel))
                        if os.path.dirname(rel) else "web"))
    return out


datas = [
    *_web_datas(),
    (".env.example", "."),
    ("THIRD_PARTY_NOTICES.md", "."),
]
# 多机器人/远程访问/尾随网络的完整说明：设置页会引用，缺了用户点“文档”就是死链。
for _doc in ("ORCHESTRATOR.md", "REMOTE.md", "TAILSCALE.md"):
    _doc_path = os.path.join(SPECPATH, "docs", _doc)
    if os.path.isfile(_doc_path):
        datas.append((_doc_path, "docs"))
if os.path.isfile(os.path.join(SPECPATH, "LICENSE")):
    datas.append(("LICENSE", "."))


def _sensitive(name: str) -> bool:
    low = name.lower()
    return low.startswith(".") or low.endswith((".env", ".key", ".pem", ".p12", ".pfx"))

# 随包预置的工具箱子项：文档写明它们开箱可用（纯提示词/固化的小工具），
# 因此要随 exe 一起带；`skills/tools/` 下其它生成物是用户/测试造的工具，不能带。
_BUNDLED_TOOL_SKILLS = (
    "merge_tables", "split_table", "files_by_date",
    "docx_tables_to_xlsx", "xlsx_sheets_to_csv",
)

# 技能目录：**带上**，但不整目录直塞 —— 只取技能本体，
# 跳过回收站（.trash）、草稿（_开头）和 __pycache__。
# 带着它的意义：别人只拿到一个 exe 时，首次启动会自动落到 exe 旁边
# （app.skills.seed_default_skills），否则"教学"这类能力等于不存在。
_skills_dir = os.path.join(SPECPATH, "skills")
if os.path.isdir(_skills_dir):
    for _name in sorted(os.listdir(_skills_dir)):
        _child = os.path.join(_skills_dir, _name)
        if not os.path.isdir(_child) or _name.startswith((".", "_")):
            continue
        for _root, _dirs, _files in os.walk(_child):
            _dirs[:] = [d for d in _dirs if d != "__pycache__"]
            # teach/ 下是用户生成的课程，tools/ 下是用户造的工具：技能本体
            # （skill.json/prompt.md/tools/*.py）要带，用户数据不能塞进 exe。
            # tools 的预置子项（见 _BUNDLED_TOOL_SKILLS）例外，要随包。
            if _name == "teach" and os.path.normpath(_root) == os.path.normpath(_child):
                _dirs[:] = [d for d in _dirs if d == "tools"]
            elif _name == "tools" and os.path.normpath(_root) == os.path.normpath(_child):
                _dirs[:] = [d for d in _dirs
                            if d == "tools" or d in _BUNDLED_TOOL_SKILLS]
            for _f in _files:
                if _f.endswith(".pyc") or _sensitive(_f):
                    continue
                _src = os.path.join(_root, _f)
                _dst = os.path.relpath(_root, SPECPATH)
                datas.append((_src, _dst))
    _readme = os.path.join(_skills_dir, "README.md")
    if os.path.isfile(_readme):
        datas.append((_readme, "skills"))

# 路线引擎：技能代码依赖 ext/route/planner.py。只带代码和说明，
# 不带 cache/data（第三方抓取数据，按数据源条款不随包分发）。
# `cache/web/station_name.js` 虽然能让首次查询离线可用，但 NOTICE.md 明确写了
# 该车站字典不得再分发；缺字典时 planner 会按需联网获取，失败会明确报错。
_route_dir = os.path.join(SPECPATH, "ext", "route")
if os.path.isdir(_route_dir):
    for _name in ("planner.py", "app.py", "scrape.py", "README.md", "NOTICE.md"):
        _p = os.path.join(_route_dir, _name)
        if os.path.isfile(_p):
            datas.append((_p, "ext/route"))

# 插件目录：同样带上（首启不自动释放 —— 插件是给**程序**加行为的，
# 静默启用别人写的代码不合适；用户把 exe 发给别人时，plugins/ 可以不带）。
# 这里带它的意义是"exe 自带一份可以照抄的示例"：plugins/example-hello 与 dsh-example。
# **只带两个示例**，不带用户自己装的插件：插件目录是用户的（他可能装了
# 一个带 node_modules 的大插件，实测 123 MB 全被塞进 exe 了）。示例的作用是
# "照着写一个"，不是"把别人的插件随程序分发"。
_EXAMPLE_PLUGINS = ("example-hello", "dsh-example")
_plugins_dir = os.path.join(SPECPATH, "plugins")
if os.path.isdir(_plugins_dir):
    for _name in _EXAMPLE_PLUGINS:
        _child = os.path.join(_plugins_dir, _name)
        if not os.path.isdir(_child) or _name.startswith((".", "_")):
            continue
        for _root, _dirs, _files in os.walk(_child):
            _dirs[:] = [d for d in _dirs if d not in ("__pycache__", "node_modules")]
            for _f in _files:
                if _f.endswith(".pyc") or _sensitive(_f):
                    continue
                datas.append((os.path.join(_root, _f),
                              os.path.relpath(_root, SPECPATH)))
    _p_readme = os.path.join(_plugins_dir, "README.md")
    if os.path.isfile(_p_readme):
        datas.append((_p_readme, "plugins"))

# dsh 宿主脚本是 Node 文件，PyInstaller 不会因为"Python 代码引用过"就带上它 ——
# 它只认数据文件。漏了它的表现是：dsh 插件全部报"宿主脚本丢了"。
_dsh_host = os.path.join(SPECPATH, "app", "dsh_host.mjs")
if os.path.isfile(_dsh_host):
    datas.append((_dsh_host, "app"))
# 真内核宿主：把本机 dsh 的服务装进一个 cordis Context，插件在里面跑。
# 和上面那个一样是 Node 文件，漏了它 dsh 插件就退回兼容模式（不会崩，但功能少）。
_dsh_kernel = os.path.join(SPECPATH, "app", "dsh_kernel.mjs")
if os.path.isfile(_dsh_kernel):
    datas.append((_dsh_kernel, "app"))
# 修错助手的"程序记忆"：exe 里没有 .py 源码，现扫扫不到东西，
# 所以**打包时**用同一套逻辑生成一份摘要快照塞进去（app/fixer.py 扫不到源码就退回它）。
# 想连源码片段一起带（修错能引用具体行号，但 exe 里可被提取出源码）：
#   set LASER_FIX_SRC=1 && python -m PyInstaller laser.spec
import sys as _sys

_sys.path.insert(0, SPECPATH)
try:
    from pathlib import Path as _Path

    from app.fixer import build_digest as _build_digest

    _digest_file = _Path(SPECPATH) / "fix_digest.txt"
    _digest_file.write_text(_build_digest(_Path(SPECPATH)), encoding="utf-8")
    datas.append((str(_digest_file), "."))
    print(f"[spec] 修错摘要已生成：{_digest_file.name}（{_digest_file.stat().st_size} 字节）")
except Exception as _e:  # noqa: BLE001
    print(f"[spec] 修错摘要生成失败（不影响主功能）：{_e}")

if os.getenv("LASER_FIX_SRC") == "1":
    datas.append(("app", "app"))          # 带源码：片段检索可用，但源码会进包
    print("[spec] 已按 LASER_FIX_SRC=1 带上 app/ 源码")

# python-docx 自带一个 default.docx 模板，不收集就会在 add_paragraph 时炸
datas += collect_data_files("docx")
# python-pptx 自带默认 .pptx 模板；不收集的话打包版生成 PPT 会缺模板。
datas += collect_data_files("pptx")

# 图标：由 scripts/make_icon.py 生成的多尺寸 ico
ICON = os.path.join(SPECPATH, "assets", "icon.ico")

# 这些库体积大且本项目完全没用到，剔掉能显著减小体积
excludes = [
    "matplotlib",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "IPython",
    "notebook",
    "jupyter",
    "pytest",
    "scipy",
    "sphinx",
    "pyi_splash",   # 本项目不用原生 splash，排掉免得它在日志里刷 KeyError
]

block_cipher = None

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

# 注：PyInstaller 的原生启动画面（Splash）依赖 tkinter，本构建环境没有 tkinter，
# 所以改用「窗口内启动页」：app/desktop.py 的 SPLASH_HTML。
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="LAser",
    icon=ICON,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # 桌面程序：不弹黑框
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# 构建产物顺手清一下：每打一次包，build/ 就留 85 MB，`_backup/build_prev*`
# 会一直往上堆（实测攒到 1.9 GB / 29 份，真要回滚反而找不到是哪一份）。
# 只保留最近 2 份，且**永远不要因为清理失败而让构建失败**。
try:
    import sys as _s

    _s.path.insert(0, str(_Path(SPECPATH) / "scripts"))   # SPECPATH 是字符串，不是 Path
    from prune_backups import prune as _prune

    _gone = _prune(keep=2)
    if _gone:
        print(f"[spec] 清理旧备份 {len(_gone)} 个，"
              f"约 {sum(n for _, n in _gone) / 1024 ** 3:.2f} GB")
except Exception as _e:  # noqa: BLE001
    print(f"[spec] 旧备份清理跳过（不影响主功能）：{_e}")
