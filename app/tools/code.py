"""文件编辑、文件名匹配、正文正则搜索。

对齐 OpenCode / WorkBuddy / Antigravity 的 `edit` / `glob` / `grep`：
- `edit_file`：精确替换已有文本，改一处或全部；
- `glob_files`：按文件名模式找文件，不读内容；
- `grep_text`：按正则搜正文，返回文件、行号和上下文。

这三个工具都走 `ToolContext.sandbox`，不会碰读区/写区之外的路径，也不会
把 `.env`、运行记录等敏感文件列出来。
"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from ..atomic import atomic_write_text
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult
from .fs import MAX_TEXT_BYTES, TEXT_SUFFIX, _read_text_file


class EditFileArgs(BaseModel):
    path: str = Field(description="要修改的文本文件，如 output/report.md")
    old: str = Field(description="原文中要替换的精确文字；必须能在文件里找到")
    new: str = Field(description="替换后的文字，不能和 old 完全相同")
    replace_all: bool = Field(default=False, description="原文出现多次时是否全部替换")


def _edit_file(ctx: ToolContext, path: str, old: str, new: str,
               replace_all: bool = False) -> ToolResult:
    if not old:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="old 不能为空")
    if old == new:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="new 不能和 old 完全相同")
    try:
        target = ctx.sandbox.resolve(path, must_exist=True, mode="write")
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    if not target.is_file():
        return ToolResult(ok=False, error_code="NOT_A_FILE", error=f"不是文件：{path}")
    try:
        if target.stat().st_size > MAX_TEXT_BYTES:
            return ToolResult(ok=False, error_code="TOO_BIG",
                              error=f"{target.name} 超过 {MAX_TEXT_BYTES // 1024}KB，"
                                    "先用 read_text 分段处理")
        text, enc = _read_text_file(target)
    except OSError as e:
        return ToolResult(ok=False, error_code="READ_FAILED",
                          error=f"读不到 {path}：{e}")
    count = text.count(old)
    if count == 0:
        return ToolResult(ok=False, error_code="NOT_FOUND",
                          error=f"在 {path} 里找不到要替换的原文；先 read_text 看一眼")
    if count > 1 and not replace_all:
        return ToolResult(
            ok=False, error_code="AMBIGUOUS",
            error=f"原文在 {path} 里出现了 {count} 次；给更长的上下文，"
                  "或者 replace_all=true 全部替换")
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    try:
        # 保留源文件编码：GBK 文件被无条件写成 UTF-8 会破坏原文件。
        atomic_write_text(target, updated, encoding=enc or "utf-8")
    except (OSError, UnicodeError) as e:
        return ToolResult(ok=False, error_code="WRITE_FAILED",
                          error=f"写不回去 {path}：{e}")
    rel = ctx.sandbox.rel(target)
    return ToolResult(
        ok=True,
        data={"path": rel, "replacements": count if replace_all else 1,
              "bytes": len(updated.encode(enc or "utf-8"))},
        summary=f"已修改 {rel}（替换 {count if replace_all else 1} 处）",
        artifacts=[rel],
    )


class GlobArgs(BaseModel):
    pattern: str = Field(default="**/*", description="文件名模式，如 **/*.md、*.csv")
    path: str = Field(default=".", description="从哪个目录开始找，默认当前读区")
    limit: int = Field(default=100, ge=1, le=500, description="最多返回多少个")
    hidden: bool = Field(default=False, description="是否包含隐藏文件/目录")


def _match_path(rel: str, name: str, pattern: str) -> bool:
    p = pattern.lower()
    rel_l, name_l = rel.lower(), name.lower()
    if fnmatch.fnmatch(rel_l, p) or fnmatch.fnmatch(name_l, p):
        return True
    # fnmatch 的 **/* 要求至少一层目录；顶层文件也要能匹配。
    return p.startswith("**/") and fnmatch.fnmatch(rel_l, p[3:])


def _glob_files(ctx: ToolContext, pattern: str = "**/*",
                path: str = ".", limit: int = 100,
                hidden: bool = False) -> ToolResult:
    sb = ctx.sandbox
    try:
        root = sb.resolve(path or ".", must_exist=True)
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    if root.is_file():
        root = root.parent
    if not root.is_dir():
        return ToolResult(ok=False, error_code="NOT_A_DIR", error=f"不是目录：{path}")
    pattern = (pattern or "**/*").strip()
    limit = max(1, min(int(limit), 500))
    hits: list[Path] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if len(Path(dirpath).relative_to(root).parts) >= 8:
            dirnames[:] = []
        is_junction = getattr(os.path, "isjunction", lambda _p: False)
        dirnames[:] = [
            d for d in dirnames
            if (hidden or not d.startswith("."))
            and d != "__pycache__"
            and not os.path.islink(os.path.join(dirpath, d))
            and not is_junction(os.path.join(dirpath, d))
            and not sb.sensitive_reason(Path(dirpath) / d)
        ]
        for name in filenames:
            if not hidden and name.startswith("."):
                continue
            p = Path(dirpath) / name
            if sb.sensitive_reason(p):
                continue
            rel = p.relative_to(root).as_posix()
            if not _match_path(rel, name, pattern):
                continue
            hits.append(p)
            scanned += 1
            if scanned >= 5000:
                break
        if scanned >= 5000:
            break
    hits.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    truncated = len(hits) > limit
    files = [{"path": sb.rel(p), "size": p.stat().st_size,
              "mtime": int(p.stat().st_mtime)} for p in hits[:limit]]
    return ToolResult(
        ok=True,
        data={"root": sb.rel(root), "pattern": pattern, "files": files,
              "truncated": truncated},
        summary=f"在 {sb.rel(root)} 下按 {pattern} 找到 {len(hits)} 个文件"
                + (f"，这里列前 {limit} 个" if truncated else ""),
        warnings=[] if hits else ["没有匹配到文件；检查 pattern 或目录"],
    )


class GrepArgs(BaseModel):
    pattern: str = Field(description="正则表达式；不确定时把 literal 设为 true")
    path: str = Field(default=".", description="搜索目录，默认当前读区")
    include: str = Field(default="*", description="只搜匹配的文件名，如 *.py、*.md")
    context: int = Field(default=0, ge=0, le=3, description="每条命中前后各带几行")
    limit: int = Field(default=80, ge=1, le=200, description="最多返回多少条命中")
    case_sensitive: bool = Field(default=False, description="是否区分大小写")
    literal: bool = Field(default=False, description="把 pattern 当普通文字而不是正则")


def _grep_text(ctx: ToolContext, pattern: str, path: str = ".",
               include: str = "*", context: int = 0, limit: int = 80,
               case_sensitive: bool = False, literal: bool = False) -> ToolResult:
    sb = ctx.sandbox
    if not str(pattern or "").strip():
        return ToolResult(ok=False, error_code="BAD_ARGS", error="pattern 不能为空")
    try:
        root = sb.resolve(path or ".", must_exist=True)
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    if root.is_file():
        files = [root]
        root = root.parent
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).relative_to(root).parts) >= 8:
                dirnames[:] = []
            is_junction = getattr(os.path, "isjunction", lambda _p: False)
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".") and d != "__pycache__"
                and not os.path.islink(os.path.join(dirpath, d))
                and not is_junction(os.path.join(dirpath, d))
                and not sb.sensitive_reason(Path(dirpath) / d)
            ]
            for name in filenames:
                p = Path(dirpath) / name
                if name.startswith(".") or sb.sensitive_reason(p):
                    continue
                if not fnmatch.fnmatch(name.lower(), (include or "*").lower()):
                    continue
                if p.suffix.lower() not in TEXT_SUFFIX:
                    continue
                try:
                    if p.stat().st_size <= MAX_TEXT_BYTES:
                        files.append(p)
                except OSError:
                    continue
                if len(files) >= 3000:
                    break
            if len(files) >= 3000:
                break
    try:
        rx = re.compile(re.escape(pattern) if literal else pattern,
                        0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        return ToolResult(ok=False, error_code="BAD_ARGS", error=f"正则不合法：{e}")

    limit = max(1, min(int(limit), 200))
    matches: list[dict] = []
    read_budget = 64 * 1024 * 1024
    used = 0
    for p in files:
        if ctx.cancelled():
            return ToolResult(ok=False, error_code="USER_CANCELLED",
                              error="你点了停止，搜索已中断")
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if used + size > read_budget:
            break
        used += size
        try:
            text, _ = _read_text_file(p)
        except OSError:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if not rx.search(line):
                continue
            item = {"path": sb.rel(p), "line": i + 1, "text": line[:300]}
            if context:
                item["before"] = lines[max(0, i - context):i]
                item["after"] = lines[i + 1:i + 1 + context]
            matches.append(item)
            if len(matches) >= limit:
                break
        if len(matches) >= limit:
            break
    return ToolResult(
        ok=True,
        data={"root": sb.rel(root), "pattern": pattern,
              "matches": matches, "truncated": len(matches) >= limit},
        summary=f"在 {sb.rel(root)} 下搜到 {len(matches)} 条匹配"
                + ("（已截断）" if len(matches) >= limit else ""),
        warnings=[] if matches else ["没有匹配；换个 pattern 或目录试试"],
    )


TOOLS = [
    Tool(
        name="edit_file",
        description="精确替换已有文本文件里的一段内容；改一两行用这个，不要整文件重写",
        category="render",
        args_model=EditFileArgs,
        fn=_edit_file,
        write=True,
    ),
    Tool(
        name="glob_files",
        description="按文件名模式找文件，如 **/*.md、*.csv；只列路径，不读内容",
        category="read",
        args_model=GlobArgs,
        fn=_glob_files,
    ),
    Tool(
        name="grep_text",
        description="在文本文件里按正则搜内容，返回文件、行号和上下文；找代码/配置用",
        category="read",
        args_model=GrepArgs,
        fn=_grep_text,
    ),
]
