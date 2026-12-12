"""让助手**自己造工具**（工具箱技能的后端）。

## 为什么要有这个模块

真实任务里总有一部分是"手上工具干不了、但写十行代码就能办"的事：把 Word 里的表格
抽成 Excel、按拍摄日期重命名一批照片、把 CSV 拆成每 500 行一个文件…… 每次都靠
主程序预置工具，等于把这类需求永远挡在门外。

所以给助手一条路：**查 → 造 → 用 → 留着**。造出来的工具落在
`skills/tools/<名字>/` 下，是一个正常的技能子目录（`skill.json` + `prompt.md` +
`tool.py`），下次任务 `tool_list` 就能看见它。

## 三条底线（"不能损害用户的电脑"）

1. **代码先过静态检查**（`check_code`）：只允许白名单里的库；`os.system`、`subprocess`、
   `ctypes`、`winreg`、`socket`、`eval/exec` 这类东西连出现都不许出现。
2. **运行时把 `open()` 换成带闸门的版本**：读随便读，**写只能落在成品目录**
   （沙箱的写区）里，相对路径按成品目录解析。想改 `C:\\Windows\\...` 会被直接拒绝。
3. **写之前必须问过用户**（`tool_make` 里走 `ctx.confirm`），同意才落盘；
   不同意就返回 `USER_DENIED`，让规划器换别的办法 —— 不能因为造不出工具就罢工。

## 为什么生成物是"技能子目录"而不是一个工具清单文件

用户要在设置页里看得见、能卸载。做成子目录就白拿了一整套现成的东西：列表、勾选、
卸载进回收站、坏了只显示"不可用+原因"而不拖垮主流程。为此**子目录里不能写
`module` 字段** —— 那会让技能加载器去 `tools/<module>.py` 找模块，而生成的代码
放在子目录自己的 `tool.py` 里，由本模块按需加载。
"""
from __future__ import annotations

import ast
import builtins
import contextlib
import io
import importlib.util
import json
import os
import re
import sys
import sysconfig
import threading
import time
import traceback
from pathlib import Path
from typing import Any

SKILL_ID = "tools"           # 新技能在 skills/ 下的目录名，也是技能 id
META_FILE = "skill.json"
PROMPT_FILE = "prompt.md"
CODE_FILE = "tool.py"
MAX_CODE = 4000              # 确认框展示的也是前 4000 字；再长用户根本看不完

# ── 生成工具的运行时闸门 ─────────────────────────────────────────────
# 只把模块里的 `open` 换掉挡不住 pandas.to_csv / pathlib.write_text /
# `from io import open`。这里用 Python 审计钩子按线程兜底：
#   · 写文件：只能在成品/写区（以及 TEMP）；
#   · 读文件：只能在读区/写区/Python 运行时目录；
#   · 子进程、网络、ctypes：一律拒绝。
# 钩子只对正在跑生成工具的线程生效（thread-local），不影响主程序。
_TOOL_TLS = threading.local()
_AUDIT_INSTALLED = False


def _tool_guard_roots(ctx) -> dict[str, list[Path]]:
    sb = getattr(ctx, "sandbox", None)
    read_roots = list(getattr(sb, "read_roots", []) or [])
    write_roots = list(getattr(sb, "write_roots", []) or [])
    if not write_roots:
        write_roots = [Path(getattr(ctx, "artifacts_dir", "."))]
    read_roots += write_roots
    # 程序自己的目录默认只读开放：生成的工具也要能读 program/ 里的模板/数据。
    read_roots += list(getattr(sb, "own_roots", []) or [])
    temp = Path(os.environ.get("TEMP", os.environ.get("TMP", ".")))
    # 临时文件是 pandas/openpyxl 正常需要的；允许写 TEMP，但不允许写程序目录。
    write_roots.append(temp)
    read_roots.append(temp)
    runtime = [Path(sys.prefix), Path(sys.base_prefix),
               Path(sysconfig.get_paths().get("purelib", sys.prefix)),
               Path(sysconfig.get_paths().get("platlib", sys.prefix)),
               Path(sysconfig.get_paths().get("stdlib", sys.prefix)),
               Path(os.environ.get("TEMP", os.environ.get("TMP", "."))),
               Path(os.environ.get("WINDIR", "C:/Windows"))]
    base = Path(__file__).resolve().parent.parent
    for p in sys.path:
        try:
            q = Path(p or ".").resolve()
            if q != base:
                runtime.append(q)
        except OSError:
            pass
    # 虚拟挂载名 -> 真实目录：生成工具常直接写 data/xxx；audit hook 只看到相对路径，
    # 不映射的话会被判成“读沙箱外”。映射只用于解析，最终仍要过 _under_any。
    path_map: dict[str, Path] = {}
    try:
        for m in (sb.mounts() if sb is not None else []):
            name = str(m.get("name") or "").strip()
            path = str(m.get("path") or "").strip()
            if name and path:
                path_map[name] = Path(path)
    except Exception:  # noqa: BLE001
        path_map = {}
    return {"read": read_roots + runtime, "write": write_roots, "map": path_map,
            "deny": getattr(sb, "sensitive_reason", None)}


def _under_any(path, roots: list[Path]) -> bool:
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    for r in roots:
        try:
            p.relative_to(Path(r).resolve())
            return True
        except (OSError, ValueError):
            continue
    return False


def _install_tool_audit() -> None:
    global _AUDIT_INSTALLED
    if _AUDIT_INSTALLED:
        return
    _AUDIT_INSTALLED = True

    def _write_target(raw) -> Path:
        """写操作必须是绝对路径；相对路径只由模块级 open 负责落到成品目录。

        库内部（python-pptx / openpyxl / docx）用的是 builtins.open，不会经过
        我们注入的模块级 open。如果在这里把相对路径“当成”成品目录放行，实际
        写入仍会落到进程 cwd，既不是成品目录，也绕过了沙箱。这里直接拒绝，
        并给出可照抄的修法。
        """
        p = Path(raw)
        if not p.is_absolute():
            raise PermissionError(
                f"写文件请用绝对路径：out = ctx.out_path(\"{p.name}\")，"
                f"再传给 save()/write_text()；相对路径只支持直接 open()。收到：{raw}"
            )
        return p

    def hook(event: str, args: tuple) -> None:
        guard = getattr(_TOOL_TLS, "guard", None)
        if not guard:
            return
        if event in ("subprocess.Popen", "os.system", "os.exec", "os.spawn",
                     "ctypes.dlopen", "socket.connect", "socket.sendto",
                     "socket.send"):
            raise PermissionError("生成的工具不允许启动子进程或联网")
        if event.startswith("socket."):
            raise PermissionError("生成的工具不允许联网")
        if event in ("os.truncate", "os.startfile", "os.chmod", "os.chown",
                     "os.utime", "os.link", "os.symlink", "os.setxattr"):
            raise PermissionError("生成的工具不能修改文件元数据/截断文件")
        if event in ("os.remove", "os.rename", "os.replace", "os.mkdir",
                     "os.rmdir", "shutil.rmtree"):
            targets = [args[0]] if args else []
            if event in ("os.rename", "os.replace") and len(args) > 1:
                targets.append(args[1])
            for raw in targets:
                if not isinstance(raw, (str, os.PathLike)):
                    continue
                if not _under_any(_write_target(raw), guard["write"]):
                    raise PermissionError(f"生成的工具不能修改成品区外的路径：{raw}")
            return
        if event not in ("open", "os.open", "os.listdir", "os.scandir"):
            return
        path = args[0] if args else ""
        if isinstance(path, int) or not isinstance(path, (str, os.PathLike)):
            return
        if event == "os.open":
            # 审计参数是 (path, mode=None, flags)：写标志在 args[2]，不是 mode。
            flags = args[2] if len(args) > 2 else 0
            writing = bool(isinstance(flags, int) and flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        else:
            mode = args[1] if len(args) > 1 else "r"
            if isinstance(mode, int):
                writing = bool(mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT
                                       | os.O_TRUNC | os.O_APPEND))
            else:
                writing = any(ch in str(mode) for ch in "wax+")
        roots = guard["write"] if writing else guard["read"]
        if writing:
            p = Path(path)
            if not p.is_absolute():
                parts = p.parts
                base = guard.get("map", {}).get(parts[0]) if parts else None
                target = (base.joinpath(*parts[1:]) if base is not None
                          else _write_target(path))
            else:
                target = p
        else:
            target = Path(path)
            if not target.is_absolute():
                parts = target.parts
                base = guard.get("map", {}).get(parts[0]) if parts else None
                if base is not None:
                    target = base.joinpath(*parts[1:])
                elif guard.get("read"):
                    target = Path(guard["read"][0]) / target
        deny = guard.get("deny")
        if callable(deny):
            try:
                reason = deny(target)
            except Exception:  # noqa: BLE001 — 校验失败就失败关闭
                reason = "路径安全校验失败"
            if reason:
                raise PermissionError(
                    f"生成的工具不能访问敏感路径：{reason}")
        if not _under_any(target, roots):
            raise PermissionError(
                f"生成的工具{'写' if writing else '读'}不了沙箱外的路径：{path}")

    sys.addaudithook(hook)


_install_tool_audit()

# ── 静态检查：允许哪些库 ───────────────────────────────────────────
# 只放"纯计算 / 读写本机文件 / 常见办公格式"的库。联网、起进程、动注册表的一律不在列。
_ALLOWED_IMPORTS = {
    "json", "re", "math", "statistics", "datetime", "time", "calendar",
    "collections", "itertools", "functools", "operator", "string", "textwrap",
    "csv", "io", "base64", "hashlib", "uuid", "random", "decimal", "fractions",
    "html", "unicodedata", "difflib", "copy", "glob", "typing", "dataclasses",
    "enum", "zipfile", "xml", "locale", "os", "pathlib", "tempfile",
    "pandas", "numpy", "openpyxl", "docx", "docx.shared", "pptx", "pptx.util", "PIL",
}
_BANNED_OS_SYMBOLS = {
    "environ", "getenv", "putenv", "unsetenv", "system", "popen", "startfile",
    "remove", "unlink", "rmdir", "removedirs", "rename", "renames", "replace",
    "chmod", "chown", "kill", "killpg", "abort", "_exit", "execv", "execve",
    "execl", "spawnl", "spawnv", "fork", "truncate", "open", "write", "fdopen",
    "mkdir", "makedirs", "link", "symlink", "utime",
}
# 生成工具只拿到 args 和受限 ctx；这些宿主属性会泄漏 Key/沙箱/确认回调。
_BANNED_CTX_ATTRS = {"cfg", "llm", "confirm", "ask_choice", "emit", "cancelled",
                     "run_id", "step_results", "step_artifacts", "written",
                     "web_notes", "spawn", "artifacts_dir"}

# 允许 import 但个别函数绝不能碰的（模块名, 属性名）
_BANNED_ATTR = {
    ("os", "system"), ("os", "popen"), ("os", "startfile"), ("os", "remove"),
    ("os", "unlink"), ("os", "rmdir"), ("os", "removedirs"), ("os", "rename"),
    ("os", "renames"), ("os", "replace"), ("os", "chmod"), ("os", "chown"),
    ("os", "kill"), ("os", "killpg"), ("os", "abort"), ("os", "_exit"),
    ("os", "execv"), ("os", "execve"), ("os", "execl"), ("os", "spawnl"),
    ("os", "spawnv"), ("os", "fork"), ("os", "putenv"), ("os", "truncate"),
    ("os", "environ"), ("os", "getenv"),
    ("os", "system"),
    # 这些不是"起进程"，但能绕过 open() 闸门直接写盘
    ("os", "open"), ("os", "write"), ("os", "fdopen"), ("os", "mkdir"),
    ("os", "makedirs"), ("os", "link"), ("os", "symlink"), ("os", "utime"),
    ("io", "open"),
}
# 按方法名拦（不依赖变量名/别名）：DataFrame.to_pickle 这类能执行任意代码。
# 注意不要拦 str.replace / DataFrame.replace 这类正常计算；文件删除/改名由
# 运行时 audit hook 按目标路径兜底。
_BANNED_METHODS = {"to_pickle", "read_pickle", "read_hdf", "to_hdf"}
# 连名字都不许出现的调用（内置函数层面）。getattr/vars 可以绕过 ctx 的静态检查。
_BANNED_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "exit", "quit",
                 "getattr", "setattr", "delattr", "vars", "globals", "locals"}
# 运行时 import 兜底：动态拼出来的名字绕不过这张黑名单，子线程/联网/注册表
# 这类“静态看是字符串”的入口也一并挡掉。
_DENY_IMPORTS = {
    "socket", "subprocess", "ctypes", "winreg", "_winapi", "multiprocessing",
    "threading", "concurrent", "importlib", "pickle", "marshal", "pty",
    "msvcrt", "ftplib", "smtplib", "telnetlib", "urllib", "http",
}
# 名字里出现这些词就已经很可疑：宁可误拒，也不让"写文件顺手把人家目录搬走"过去
_SUSPICIOUS = re.compile(r"(?i)(rmtree|shutil|subprocess|ctypes|winreg|socket|requests|urllib|ftplib|telnet|smtplib|pickle|marshal|自启|注册表)")


class ToolCodeError(ValueError):
    """生成的工具代码没过检查。message 直接给模型看，要说清改哪儿。"""


def skill_dir(cfg) -> Path:
    """`skills/tools/`（技能根本身由配置决定，跟着用户改的目录走）。"""
    root = Path(getattr(cfg, "skills_root", Path("skills")))
    return root / SKILL_ID


def _slug(name: str) -> str:
    """工具名 → 目录名。中文名保留但换成拼音不现实，这里只要求"是个干净的标识符"。"""
    raw = (name or "").strip()
    slug = re.sub(r"[^0-9a-zA-Z_\-]+", "_", raw).strip("_").lower()
    return slug[:40]


def _inside(child: Path, parent: Path) -> bool:
    # 与 sandbox 同一口径：盘符根 D:\ 不能拼成 D:\\ 前缀，D:\data 也不能
    # 误匹配 D:\data2。失败关闭。
    try:
        c = os.path.normcase(os.path.realpath(os.fspath(child)))
        p = os.path.normcase(os.path.realpath(os.fspath(parent)))
        return os.path.commonpath([c, p]) == p
    except (OSError, ValueError, TypeError):
        return False


# ── 静态检查 ────────────────────────────────────────────────────────
def check_code(code: str) -> list[str]:
    """返回一串"不能接受"的理由；空列表 = 可以落盘。

    为什么用 AST 而不是正则：模型会把 `__import__("os").system(...)` 写得很花，
    正则挡不住；AST 能看见"调用了谁"。
    """
    problems: list[str] = []
    src = (code or "").strip()
    if not src:
        return ["代码是空的"]
    if len(src) > MAX_CODE:
        return [f"代码太长（{len(src)} 字符，上限 {MAX_CODE}）"]
    hit = _SUSPICIOUS.search(src)
    if hit:
        problems.append(f"出现了不该有的东西：{hit.group(0)}（工具不允许起进程/联网/删东西）")
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [f"语法错误：第 {e.lineno} 行 {e.msg}"]

    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                if root not in _ALLOWED_IMPORTS:
                    problems.append(f"不能 import {a.name}（只允许纯计算/办公格式的库）")
                aliases[a.asname or root] = a.name
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in _ALLOWED_IMPORTS:
                problems.append(f"不能 from {node.module} import …（只允许纯计算/办公格式的库）")
            for a in node.names:
                if a.name == "*":
                    problems.append("不能使用 import *（会绕过模块白名单）")
                if root == "operator" and a.name in (
                        "attrgetter", "methodcaller", "call", "getitem"):
                    problems.append("不能用 operator 的间接取属性/调用入口")
                if root == "io" and a.name == "open":
                    problems.append("不能 from io import open（会绕过文件写入闸门）")
                if root == "os" and a.name.split(".")[0] in _BANNED_OS_SYMBOLS:
                    problems.append(f"不能 from os import {a.name}（会绕过沙箱/读取环境）")
                aliases[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _BANNED_CALLS:
                problems.append(f"不能调用 {node.func.id}()")
            func = node.func
            # from numpy import load as ld / from pandas import eval as e：
            # 别名调用也要按原函数判，不能只盯 ast.Attribute。
            if isinstance(func, ast.Name):
                full = aliases.get(func.id, func.id)
                if full in ("numpy.load", "numpy.fromfile"):
                    for i, arg in enumerate(node.args):
                        if i == 2 and not (isinstance(arg, ast.Constant)
                                          and arg.value in (False, 0, None)):
                            problems.append(
                                "numpy.load 不能开 allow_pickle=True（会执行任意 pickle）")
                if full == "pandas.eval":
                    problems.append("不能用 pandas.eval（表达式可被拼成任意代码）")
            if isinstance(func, ast.Attribute):
                base = ""
                if isinstance(func.value, ast.Name):
                    base = aliases.get(func.value.id, func.value.id)
                root = base.split(".")[0]
                if func.attr in ("load", "fromfile") and root in ("numpy", "np"):
                    for kw in node.keywords:
                        if kw.arg != "allow_pickle":
                            continue
                        safe = (isinstance(kw.value, ast.Constant)
                                and kw.value.value is False)
                        if not safe:
                            problems.append(
                                "numpy.load 不能开 allow_pickle=True（会执行任意 pickle）")
                    # 位置参数第三位就是 allow_pickle：np.load(path, None, True)
                    for i, arg in enumerate(node.args):
                        if i == 2 and not (isinstance(arg, ast.Constant)
                                          and arg.value in (False, 0, None)):
                            problems.append(
                                "numpy.load 不能开 allow_pickle=True（会执行任意 pickle）")
                if func.attr == "eval" and root in ("pandas", "pd"):
                    problems.append("不能用 pandas.eval（表达式可被拼成任意代码）")
                if func.attr in ("attrgetter", "methodcaller") and root == "operator":
                    problems.append("不能用 operator.attrgetter/methodcaller 间接取属性")
        elif isinstance(node, ast.Name):
            # 危险内置名**出现在任何位置**都拒：`e = exec`、`list(map(exec, …))`、
            # `functools.partial(exec, …)` 都能绕过“只看调用点”的旧检查。
            if node.id in _BANNED_CALLS and isinstance(node.ctx, ast.Load):
                problems.append(f"不能引用 {node.id}（会被用来绕过沙箱/读环境变量）")
            if node.id in ("__builtins__", "__loader__", "__spec__"):
                problems.append(f"不能使用 {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr in _BANNED_METHODS:
                problems.append(f"不能调用 {node.attr}()")
            if (node.attr.startswith("__") and node.attr.endswith("__")
                    and node.attr != "__name__"):
                problems.append(f"不能访问内部属性 {node.attr}")
            if isinstance(node.value, ast.Name):
                base = aliases.get(node.value.id, node.value.id)
                if (base.split(".")[0], node.attr) in _BANNED_ATTR:
                    problems.append(f"不能调用 {base}.{node.attr}()")
                if node.value.id == "ctx" and node.attr in _BANNED_CTX_ATTRS:
                    problems.append(f"生成工具不能访问 ctx.{node.attr}")
    # 必须有一个 run(args, ctx) 入口 —— 否则存下来也只是个摆设
    has_run = any(isinstance(n, ast.FunctionDef) and n.name == "run" for n in tree.body)
    if not has_run:
        problems.append("缺少入口函数：需要 `def run(args, ctx):`")
    return problems


# ── 运行时闸门 ──────────────────────────────────────────────────────
def _guard_open(write_roots: list[Path], read_map: dict[str, Path] | None = None,
                read_roots: list[Path] | None = None):
    """把模块里的 `open` 换成带闸门的版本：读不限，写只能在成品目录里。

    生成工具常直接写相对路径（`open("data/sales.csv")`）。这些名字是沙箱的
    虚拟挂载名，不是当前工作目录下的真实路径；不先映射就会“文件明明在却读不到”。
    读仍然不限，映射只是把它指到用户真正挂进来的目录。

    为什么拦 `open` 而不是沙箱化整个进程：拦得住九成实际会出事的写法
    （`open("C:/Windows/...","w")`），又不需要用户装任何东西；真要绕过当然有办法，
    但那需要模型主动作恶 —— 而落盘前用户已经看过用途并点过同意了。
    """
    read_map = read_map or {}
    read_roots = list(read_roots or [])

    def _mapped(file, writing: bool) -> Path:
        p = Path(file)
        if p.is_absolute():
            return p
        parts = p.parts
        if parts and parts[0] in read_map:
            return read_map[parts[0]].joinpath(*parts[1:])
        base = write_roots[0] if writing or not read_roots else read_roots[0]
        return base / p

    def _open(file, mode="r", *a, **k):
        writing = any(ch in str(mode) for ch in "wax+")
        if not writing:
            target = _mapped(file, writing=False)
            return builtins.open(target, mode, *a, **k)
        target = _mapped(file, writing=True)
        try:
            target = target.resolve()
        except OSError:
            pass
        if not any(_inside(target, r) for r in write_roots):
            raise PermissionError(
                f"工具只能往成品目录写，不能写 {target}（成品目录：{write_roots[0]}）")
        target.parent.mkdir(parents=True, exist_ok=True)
        return builtins.open(target, mode, *a, **k)
    return _open


def tool_dirs(cfg) -> list[Path]:
    """所有已生成工具的目录（只认有 `tool.py` 的子目录）。"""
    root = skill_dir(cfg)
    if not root.is_dir():
        return []
    out = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith((".", "_")):
            if (child / CODE_FILE).is_file():
                out.append(child)
    return out


def read_meta(folder: Path) -> dict:
    try:
        data = json.loads((folder / META_FILE).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_module(folder: Path, write_roots: list[Path],
                read_map: dict[str, Path] | None = None,
                read_roots: list[Path] | None = None) -> Any:
    """按路径加载生成的工具模块，并装上 `open` 闸门。"""
    name = f"laser_gen_tool_{folder.name}"
    spec = importlib.util.spec_from_file_location(name, folder / CODE_FILE)
    if spec is None or spec.loader is None:
        raise ImportError(f"加载不了：{folder / CODE_FILE}")
    mod = importlib.util.module_from_spec(spec)
    # 必须先装闸门再 exec：模块顶层的代码也可能写文件
    mod.__dict__["open"] = _guard_open(write_roots, read_map, read_roots)
    mod.__dict__["OUT_DIR"] = str(write_roots[0])
    spec.loader.exec_module(mod)
    return mod


def list_tools(cfg) -> list[dict]:
    out: list[dict] = []
    for folder in tool_dirs(cfg):
        meta = read_meta(folder)
        out.append({
            "name": folder.name,
            "title": str(meta.get("name") or folder.name),
            "summary": str(meta.get("summary") or ""),
            "params": meta.get("params") or {},
            "created_at": str(meta.get("created_at") or ""),
            "runs": int(meta.get("runs") or 0),
        })
    return out


def save_tool(cfg, name: str, purpose: str, params: dict, code: str,
              replace: bool = False) -> Path:
    """落盘：一个工具 = 一个子目录（skill.json + prompt.md + tool.py）。"""
    slug = _slug(name)
    if not slug:
        raise ToolCodeError("工具名只能用英文字母、数字、下划线（给个能当文件名的名字）")
    folder = skill_dir(cfg) / slug
    if folder.exists() and not replace:
        raise ToolCodeError(f"已经有叫 {slug} 的工具了；要改它就把 replace 设成 true")
    problems = check_code(code)
    if problems:
        raise ToolCodeError("；".join(problems))

    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M")
    meta = {
        "id": slug,
        "name": name.strip() or slug,
        "summary": (purpose or "").strip()[:120],
        "params": params or {},
        "created_at": stamp,
        "generated": True,
        # **不要写 module**：写了技能加载器会去 tools/<module>.py 找它，
        # 而代码在子目录自己的 tool.py 里，由 toolsmith 按需加载。
    }
    (folder / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    # 这段会进规划器提示词，所以只放"什么时候用、怎么调"，别把实现贴进去
    lines = [f"# {meta['name']}", "", meta["summary"] or "（生成时没写用途）", ""]
    if params:
        lines.append("参数：")
        for k, v in params.items():
            desc = v.get("desc", "") if isinstance(v, dict) else str(v)
            need = "必填" if (isinstance(v, dict) and v.get("required")) else "可选"
            lines.append(f"- `{k}`（{need}）：{desc}")
    lines += ["", f"调用方式：`tool_run`，name 填 `{slug}`。",
              f"生成时间：{stamp}。"]
    (folder / PROMPT_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / CODE_FILE).write_text(code.rstrip() + "\n", encoding="utf-8")
    return folder


class _SandboxView:
    """生成工具能用的沙箱入口：只保留 resolve/rel 这类正常方法。

    根目录列表不暴露，避免生成代码据此拼出程序目录；即使能拼，open 闸门
    和 audit hook 仍会按实际路径再拦一次。
    """

    def __init__(self, sandbox):
        object.__setattr__(self, "_sb", sandbox)

    def __getattr__(self, name):
        if name.startswith("_") or name in {"read_roots", "write_roots", "runs_root"}:
            raise AttributeError(f"生成工具不能访问 sandbox.{name}")
        return getattr(object.__getattribute__(self, "_sb"), name)


class _GeneratedCtx:
    """给生成工具的窄上下文：保留 out_path/sandbox.resolve，挡住宿主字段。

    静态检查只认 `ctx.cfg` 这种直写；`getattr(ctx, "cfg")` 能绕过它，所以
    运行时再包一层。cfg 里有 API Key，confirm 能跳过用户确认，emit 能伪造
    进度事件 —— 这些都不该让一段模型生成的代码拿到。
    """

    def __init__(self, ctx):
        object.__setattr__(self, "_ctx", ctx)
        object.__setattr__(self, "_sandbox", _SandboxView(getattr(ctx, "sandbox", None)))

    def __getattribute__(self, name):
        if name.startswith("_") or name in _BANNED_CTX_ATTRS:
            raise AttributeError(f"生成工具不能访问 ctx.{name}")
        if name == "sandbox":
            return object.__getattribute__(self, "_sandbox")
        return getattr(object.__getattribute__(self, "_ctx"), name)

    def __setattr__(self, name, value):
        raise AttributeError("生成工具不能修改宿主上下文")


def jsonable(value):
    """把生成工具返回的 Path / tuple / numpy 标量等转成可写进 resume 的 JSON 值。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


_READ_PATH_KEYS = {
    "path", "paths", "file", "files", "folder", "dir", "src", "input", "inputs",
    "pdf", "pdfs", "image", "images", "docx", "xlsx", "audio", "video",
}

# 模型经常把参数名写成近义词（path 写成 input/file/source，output 写成
# filename/out）。生成工具已经按自己的 run(args) 写死了键名，这里在调用前
# 做一次**只补缺、不覆盖**的归一化，免得一个 KeyError 让整轮任务重规划。
_PARAM_ALIASES = {
    "path": ("input", "inputs", "file", "files", "source", "src", "filepath",
             "file_path", "txt", "text_file", "document", "doc"),
    "output": ("out", "dest", "destination", "output_path", "out_path",
               "filename", "save_as"),
}


def normalize_args(meta: dict, args: dict) -> dict:
    """把常见同义参数名映射到生成工具声明的参数名。

    只在目标参数缺失、且工具确实声明了这个目标参数、没有声明这个别名时
    才搬。工具自己声明了 input 就不要替它改成 path。
    """
    out = dict(args or {})
    params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
    for target, aliases in _PARAM_ALIASES.items():
        if target in out:
            continue
        if params and target not in params:
            continue
        for alias in aliases:
            if alias in out and alias not in params:
                value = out.pop(alias)
                if value is not None and str(value).strip():
                    out[target] = value
                break
    return out


def _real_input_paths(args: dict, ctx, portable: bool = False) -> dict:
    """把生成工具参数里的沙箱虚拟路径/步骤 id 换成可用路径。

    两种模式：
    - 普通生成工具：换成真实绝对路径。pandas 等库不走模块级 `open`，
      相对路径会按进程 cwd 找，文件明明在却报 FileNotFoundError。
    - 工具代码自己用了 `ctx.sandbox.resolve/rel`：保持 `data/...`、`output/...`
      这类虚拟相对路径，运行时由沙箱解析。这样生成工具源码/对话里不会出现
      `F:\\LAser\\...`，别人从 GitHub 拉下来也能用。
    """
    sb = getattr(ctx, "sandbox", None)
    if sb is None:
        return args

    def one(value):
        if not isinstance(value, str) or not value.strip():
            return value
        # 模型在生成工具参数里也会写步骤 id（`{"input":"s2"}`）。先让步
        # 产物解析器把它换成路径，再走沙箱；否则会被当成 data/s2。
        try:
            step_art = getattr(ctx, "step_artifact", None)
            got = step_art(value) if callable(step_art) else None
        except Exception:  # noqa: BLE001
            got = None
        if got:
            if portable:
                try:
                    return str(sb.rel(sb.resolve(got, must_exist=False)))
                except Exception:  # noqa: BLE001
                    return got
            try:
                return str(sb.resolve(got, must_exist=False))
            except Exception:  # noqa: BLE001
                return got
        if portable:
            try:
                # 先让沙箱按 data/、output/ 解析成真实路径，再 rel 回虚拟路径。
                # 直接 sb.rel(Path("data/x")) 会按进程 CWD 解析，生成工具拿到的
                # 就是 F:\LAser\data\x，与沙箱根不一致。
                return str(sb.rel(sb.resolve(value, must_exist=False)))
            except Exception:  # noqa: BLE001
                return value
        p = Path(value)
        if p.is_absolute():
            return value
        try:
            return str(sb.resolve(value, must_exist=False))
        except Exception:  # noqa: BLE001 —— 映射失败就保持原样，让工具自己报错
            return value

    out = dict(args or {})
    for key, value in list(out.items()):
        if key not in _READ_PATH_KEYS:
            continue
        if isinstance(value, (list, tuple)):
            out[key] = [one(v) for v in value]
        else:
            out[key] = one(value)
    return out


def run_tool(cfg, name: str, args: dict, ctx, timeout: int = 120) -> dict:
    """跑一次生成的工具，返回 {ok, summary, data, error}。

    超时保护：生成的代码有可能死循环。跑在守护线程里、超时就放弃等待 ——
    否则一次卡死会让整个运行停在"执行中"，用户只能杀进程。
    """
    slug = _slug(name)
    folder = skill_dir(cfg) / slug
    if not (folder / CODE_FILE).is_file():
        raise ToolCodeError(f"没有叫 {slug} 的工具。先用 tool_list 看看有哪些")
    # 调用前按工具声明的参数名补同义词：模型把 path 写成 input/file 很常见，
    # 不该让生成工具里的 args["path"] 直接 KeyError。
    args = normalize_args(read_meta(folder), dict(args or {}))
    write_roots = list(getattr(ctx.sandbox, "write_roots", []) or [ctx.artifacts_dir])
    try:
        code_text = (folder / CODE_FILE).read_text(encoding="utf-8")
    except OSError:
        code_text = ""
    # 代码自己会走沙箱解析时，传虚拟相对路径，避免把本机绝对路径带进
    # 工具源码/对话；用 pandas 直读的旧工具仍传绝对路径保持兼容。
    portable = ("sandbox.resolve" in code_text or "sandbox.rel" in code_text)
    box: dict[str, Any] = {}

    def _work():
        # 把 print 收进缓冲：生成的工具常常用 print 打中间结果，出错时那几行往往是
        # 最有用的"现场记录"。不收的话它们会跑到服务端控制台，用户和修错助手都看不到。
        buf = io.StringIO()
        guard = _tool_guard_roots(ctx)
        guard["read"].append(folder)
        _TOOL_TLS.guard = guard
        try:
            mod = load_module(folder, write_roots, guard.get("map"),
                              guard.get("read"))
            fn = getattr(mod, "run", None)
            if not callable(fn):
                box["error"] = "这个工具没有 run(args, ctx) 入口"
                return
            with contextlib.redirect_stdout(buf):
                box["value"] = fn(
                    _real_input_paths(dict(args or {}), ctx, portable=portable),
                    _GeneratedCtx(ctx))
        except Exception as e:  # noqa: BLE001  生成代码抛什么都得兜住
            # 报错文本里必须留**标准 traceback 形式**的 `File "...", line N`：
            # 修错助手（app/fixer.py）就是靠这个正则找到"第一现场"再贴代码片段的。
            # 只给 "TypeError: xxx" 的话，它知道是什么错，却不知道该看哪个文件。
            frames = traceback.extract_tb(e.__traceback__)[-2:]
            loc = "".join(f'\n  File "{f.filename}", line {f.lineno}, in {f.name}'
                          for f in frames)
            said = buf.getvalue().strip()
            if said:
                said = "\n工具刚才打印的内容：\n" + said[-600:]
            box["error"] = f"{type(e).__name__}: {e}{loc}{said}"
            box["trace"] = traceback.format_exc()[-1200:]
        finally:
            _TOOL_TLS.guard = None

    th = threading.Thread(target=_work, name=f"gen-tool-{slug}", daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return {"ok": False, "error": f"工具 {slug} 超过 {timeout} 秒还没跑完，已放弃等待",
                "error_code": "TOOL_TIMEOUT"}
    if "error" in box:
        return {"ok": False, "error": box["error"], "trace": box.get("trace", ""),
                "error_code": "TOOL_FAILED"}
    return {"ok": True, "value": box.get("value")}


def touch_run(cfg, name: str) -> None:
    """记一次调用次数：列表里能看出"这个工具真用得上"。"""
    folder = skill_dir(cfg) / _slug(name)
    meta = read_meta(folder)
    if not meta:
        return
    meta["runs"] = int(meta.get("runs") or 0) + 1
    meta["last_used"] = time.strftime("%Y-%m-%d %H:%M")
    try:
        (folder / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                        encoding="utf-8")
    except OSError:
        pass
