"""清理 workspace 的测试/过期文件。默认 dry-run，加 --apply 才动。

    python scripts/workspace_prune.py                 # 只报告
    python scripts/workspace_prune.py --apply         # 清理全部
    python scripts/workspace_prune.py --apply --runs  # 只清 runs

安全边界：只处理 CONFIG.runs_dir / preview_cache / output / ppt_versions；
不碰 data/、hf_publish/、conversations/。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CONFIG  # noqa: E402
from app.retention import (  # noqa: E402
    cleanup_test_outputs,
    prune_empty_output_dirs,
    prune_ppt_versions,
    prune_preview_cache,
    prune_runs,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行；默认只报告")
    ap.add_argument("--runs", action="store_true", help="清理测试/过期 run")
    ap.add_argument("--preview", action="store_true", help="清理预览缓存")
    ap.add_argument("--versions", action="store_true", help="清理 PPT 版本快照")
    ap.add_argument("--empty", action="store_true", help="删除空 output 目录")
    ap.add_argument("--output-test", action="store_true", help="移走测试成品")
    ap.add_argument("--keep-test-runs", action="store_true",
                    help="保留 exp/rep/bench/clean/dbg/selftest/cli run")
    ap.add_argument("--backup-dir", default="",
                    help="测试成品移到这里（默认 _backup/workspace_cleanup_时间）")
    args = ap.parse_args()

    selected = any((args.runs, args.preview, args.versions,
                    args.empty, args.output_test))
    if not selected:
        args.runs = args.preview = args.versions = args.empty = args.output_test = True

    out: dict = {"apply": args.apply, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    if args.runs:
        out["runs"] = prune_runs(
            CONFIG, apply=args.apply, delete_internal=not args.keep_test_runs)
    if args.preview:
        out["preview"] = prune_preview_cache(CONFIG, apply=args.apply)
    if args.versions:
        out["ppt_versions"] = prune_ppt_versions(CONFIG, apply=args.apply)
    if args.empty:
        out["empty_output"] = prune_empty_output_dirs(CONFIG, apply=args.apply)
    if args.output_test:
        backup = Path(args.backup_dir) if args.backup_dir else (
            ROOT / "_backup" / f"workspace_cleanup_{time.strftime('%Y%m%d-%H%M%S')}")
        out["output_test"] = cleanup_test_outputs(
            CONFIG, apply=args.apply, backup_dir=backup)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
