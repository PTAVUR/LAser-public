"""本地命令执行：给常规 Agent 补上 terminal / PowerShell 能力。

安全边界（必须保留）：
- 每次执行都要用户在确认框里明确同意，不能后台静默跑；
- 默认工作目录是写区（output/），也可以指定读区/程序目录里已存在的目录；
- 清掉带 Key 的环境变量，输出截断，超时强杀；
- 明显的格式化/关机/删盘命令直接拒绝，不给确认框。

它不是操作系统级沙箱：命令仍以当前用户身份运行，所以在说明里必须写清楚，
用户点“允许”前能看到完整命令和工作目录。
"""
from __future__ import annotations

import os
import re
import subprocess
import time

from pydantic import BaseModel, Field

from ..childenv import clean_env
from ..registry import Tool, ToolContext
from ..sandbox import SandboxError
from ..schemas import ToolResult

_MAX_OUTPUT = 20000
_DANGEROUS = re.compile(
    r"(?ix)("
    r"rm\s+-rf\s+[/~]|"
    r"remove-item\s+.*-recurse\s+[a-z]:\\|"
    r"format\s+[a-z]:|"
    r"shutdown\b|reboot\b|bcdedit\b|"
    r"reg\s+delete\s+hklm|"
    r"del\s+/[fsq]\s+[a-z]:\\"
    r")"
)


class ShellArgs(BaseModel):
    command: str = Field(description="要执行的命令；会在本机终端环境里运行")
    workdir: str = Field(default="", description="工作目录，默认 output/；必须是已存在的目录")
    timeout: int = Field(default=60, ge=1, le=120, description="超时秒数，最多 120 秒")
    description: str = Field(default="", description="一句话说明这条命令做什么")


def _run_command(ctx: ToolContext, command: str, workdir: str = "",
                 timeout: int = 60, description: str = "") -> ToolResult:
    command = str(command or "").strip()
    if not command:
        return ToolResult(ok=False, error_code="BAD_ARGS", error="命令不能为空")
    if _DANGEROUS.search(command):
        return ToolResult(
            ok=False, error_code="DANGEROUS_COMMAND",
            error="这条命令会格式化/关机/删除盘符或注册表，已直接拒绝。",
        )
    if bool(getattr(ctx, "remote", False)):
        # 远程任务默认禁用 shell：租约只代表“可以写文件”，不代表可以执行命令。
        # 高风险确认按钮在 API 层也只允许电脑端点，这里直接失败关闭，别让手机
        # 等满 120 秒再被拒。
        try:
            from ..remote_policy import audit

            audit("remote.shell", False, path="run_command",
                  detail=command[:120])
        except Exception:  # noqa: BLE001
            pass
        return ToolResult(
            ok=False, error_code="REMOTE_SHELL_DISABLED",
            error="远程任务不能执行本机命令；请在电脑桌面窗口发起，或让模型改用文件工具。",
        )
    try:
        cwd = (ctx.sandbox.resolve(workdir, must_exist=True)
               if str(workdir or "").strip()
               else ctx.sandbox.write_root)
    except SandboxError as e:
        return ToolResult(ok=False, error_code=e.code, error=str(e))
    if cwd.is_file():
        cwd = cwd.parent
    if not cwd.is_dir():
        return ToolResult(ok=False, error_code="NOT_A_DIR",
                          error=f"工作目录不存在或不是目录：{workdir}")
    rel_cwd = ctx.sandbox.rel(cwd)
    approved = ctx.confirm({
        "kind": "shell",
        "tool": "run_command",
        "target": command[:120],
        "command": command,
        "workdir": rel_cwd,
        "description": str(description or "")[:160],
    })
    if not approved:
        if bool(getattr(ctx, "remote", False)):
            try:
                from ..remote_policy import audit

                audit("remote.shell.confirm", False, path="run_command",
                      detail=command[:120])
            except Exception:  # noqa: BLE001
                pass
        return ToolResult(ok=False, error_code="USER_DENIED",
                          error="用户没有允许这条命令")

    if os.name == "nt":
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                + command]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        argv = ["/bin/sh", "-lc", command]
        flags = 0

    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv, cwd=str(cwd), env=clean_env(), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=max(1, min(int(timeout), 120)), check=False,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as e:
        return ToolResult(
            ok=False, error_code="TIMEOUT",
            error=f"命令超过 {timeout} 秒还没结束，已放弃等待",
            data={"stdout": (e.stdout or "")[-_MAX_OUTPUT:] if isinstance(e.stdout, str) else "",
                  "stderr": (e.stderr or "")[-_MAX_OUTPUT:] if isinstance(e.stderr, str) else ""},
        )
    except OSError as e:
        return ToolResult(ok=False, error_code="EXEC_FAILED",
                          error=f"启动命令失败：{type(e).__name__}: {e}")
    took = int((time.monotonic() - started) * 1000)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    truncated = len(stdout) > _MAX_OUTPUT or len(stderr) > _MAX_OUTPUT
    stdout, stderr = stdout[-_MAX_OUTPUT:], stderr[-_MAX_OUTPUT:]
    ok = proc.returncode == 0
    first = (stdout or stderr or "").strip().splitlines()
    summary = (f"命令{'成功' if ok else '失败'}（exit {proc.returncode}）"
               + (f"：{first[0][:160]}" if first else ""))
    return ToolResult(
        ok=ok,
        data={"exit_code": proc.returncode, "stdout": stdout, "stderr": stderr,
              "duration_ms": took, "workdir": rel_cwd,
              "truncated": truncated},
        summary=summary,
        warnings=["输出过长，只保留最后 20000 字符"] if truncated else [],
    )


TOOLS = [
    Tool(
        name="run_command",
        description=(
            "在本机执行一条命令（PowerShell / sh）。每次都要用户确认；"
            "默认在 output/ 下运行。适合 git、python、测试、批量文件处理；"
            "不要用它启动长期服务或绕过沙箱"),
        category="compute",
        args_model=ShellArgs,
        fn=_run_command,
        interactive=True,
        write=True,
    ),
]
