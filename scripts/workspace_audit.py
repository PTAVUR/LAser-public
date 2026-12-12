"""只读盘点 workspace：runs / preview / output 的文件数与体积。

    python scripts/workspace_audit.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CONFIG  # noqa: E402
from app.retention import audit_workspace  # noqa: E402


def main() -> int:
    data = audit_workspace(CONFIG)
    data["runs_root"] = str(CONFIG.runs_dir)
    data["preview_root"] = str(CONFIG.preview_cache_dir)
    data["output_root"] = str(CONFIG.write_dir)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
