"""跨版本一致的“目录/文件是不是链接”判定。

`os.path.isjunction` 只在 Python 3.12+ 存在；README 仍支持 3.11，用
`getattr(os.path, "isjunction", lambda _p: False)` 会静默失效，删除/清理就
可能顺着 junction 删到目标目录。这里统一用 symlink + Windows reparse 属性。
"""
from __future__ import annotations

from pathlib import Path

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_link(path: str | Path) -> bool:
    p = Path(path)
    try:
        if p.is_symlink():
            return True
    except OSError:
        return True
    try:
        attrs = int(getattr(p.lstat(), "st_file_attributes", 0))
    except OSError:
        return True
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
