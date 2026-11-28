"""清理 `_backup/`：每个家族只留最近 N 份，避免磁盘被构建产物慢慢吃掉。

为什么需要它：每打一次 exe，`build/` 就留下约 85 MB。以前靠手工
`mv build _backup/build_prevN`，N 一直往上加 —— 实测攒到 1.9 GB、29 个旧目录，
真要回滚时反而不知道该看哪一份。

用法：
    python scripts/prune_backups.py                # 每个家族留 2 份
    python scripts/prune_backups.py --keep 3
    python scripts/prune_backups.py --dry-run      # 只打印，不删

家族 = 名字前缀 + 数字后缀（`build_prev` / `build_prev10` 算同一族）。
不带数字的（`build_prev`）算第 1 代。非该模式的条目（源码快照、图标、exe 备份）
一律不碰 —— 那些是取证用的，不是构建产物。
"""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "_backup"

# 只清理这三个家族：它们才是"每次构建都多一份"的东西
FAMILIES = ("build_prev", "release_win64_prev", "release_src_prev")


def _gen(name: str, fam: str) -> int:
    """家族里的代数：`build_prev` → 1，`build_prev12` → 12。"""
    tail = name[len(fam):]
    if not tail:
        return 1
    return int(tail) if tail.isdigit() else -1


def prune(keep: int = 2, dry_run: bool = False) -> list[tuple[str, int]]:
    """删掉每个家族里较旧的几份，返回 [(名字, 字节数)]。"""
    if not BACKUP.is_dir():
        return []
    removed: list[tuple[str, int]] = []
    for fam in FAMILIES:
        items = [p for p in BACKUP.iterdir() if p.is_dir() and p.name.startswith(fam)]
        items = [p for p in items if _gen(p.name, fam) > 0]
        items.sort(key=lambda p: _gen(p.name, fam))
        for p in items[:-keep] if keep > 0 else items:
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            removed.append((p.name, size))
            if not dry_run:
                shutil.rmtree(p, ignore_errors=True)
    return removed


def main() -> int:
    ap = argparse.ArgumentParser(description="清理 _backup 里的旧构建产物")
    ap.add_argument("--keep", type=int, default=2, help="每个家族保留几份（默认 2）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不删除")
    args = ap.parse_args()

    removed = prune(args.keep, args.dry_run)
    if not removed:
        print(f"_backup 已经很干净（每个家族 ≤{args.keep} 份）")
        return 0
    total = sum(s for _, s in removed)
    verb = "将删除" if args.dry_run else "已删除"
    print(f"{verb} {len(removed)} 个旧目录，约 {total / 1024 ** 3:.2f} GB：")
    for name, size in removed:
        print(f"  - {name:26} {size / 1024 ** 2:6.0f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
