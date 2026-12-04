"""给第三方子进程（Node 插件 / npm / 外部播放器）用的最小环境变量。

为什么需要：`load_dotenv()` 会把 `.env` 里的 `OPENAI_API_KEY`、
`FALLBACK_API_KEY`、`REMOTE_TOKEN`、`SEARCH_API_KEY` 灌进 `os.environ`，
而 `subprocess` 默认原样继承。任何插件、npm 包或外部程序都能直接读走这些凭据。

原则：只给运行必需的路径/临时目录/系统变量；配置和密钥由程序自己按需
通过参数或专用文件传递，绝不再通过环境变量泄露。
"""
from __future__ import annotations

import os

_KEEP = {
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "OS",
    "SYSTEMDRIVE", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    # USERNAME 不是密钥，但 Windows 上 torch/inductor 和 getpass 会读它；
    # 少了会让 Unsloth 的 tqdm 补丁失败，最后在 torchao 导入时报重复注册。
    "USERNAME", "USERDOMAIN", "LOGNAME", "USER",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "LANG", "LC_ALL", "LC_CTYPE",
    "PYTHONIOENCODING", "PYTHONUTF8",
}
# 本地模型/显卡运行时需要，但仍然不含密钥。
_KEEP_PREFIX = ("CUDA", "NVIDIA", "HF_", "HUGGINGFACE", "TORCH", "OLLAMA", "LOCALAI")
# 这些前缀里也可能有令牌（HF_TOKEN / HUGGINGFACEHUB_API_TOKEN / *_API_KEY）。
# 插件/子进程只需要缓存路径和显存配置，不需要用户的凭据。
_SECRET_MARKERS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP}
    for k, v in os.environ.items():
        ku = k.upper()
        if (ku.startswith(_KEEP_PREFIX)
                and not any(marker in ku for marker in _SECRET_MARKERS)):
            env[k] = v
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env
