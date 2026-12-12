"""Workspace 生命周期：运行记录、预览缓存、PPT 版本和空目录的保留策略。

原则：
1. 只接受明确的目录根，不碰 data/、hf_publish/ 或用户文件；
2. 用户 run 超期只压缩（保留 meta + manifest），不直接删历史；
3. 测试/实验 run（exp/rep/bench/clean/dbg/selftest/smoke/cli）可直接删；
4. 所有清理都能 dry-run，返回值里写清楚将删/已删什么。
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

USER_RUN_RE = re.compile(r"^\d{8}-\d{6}-")
INTERNAL_PREFIXES = (
    "exp-", "rep-", "bench-", "clean-", "dbg-", "selftest-", "smoke-", "cli-",
)
HEAVY_RUN_FILES = ("trace.jsonl", "plan.json", "board.json", "resume.json", "task.txt")
TEST_OUTPUT_PATTERNS = (
    "docs/pptx/academic-paper.pptx",
    "docs/pptx/swiss-grid.pptx",
    "docs/pptx/dark-tech.pptx",
    "docs/pptx/editorial.pptx",
    "docs/pptx/business-clean.pptx",
    "docs/pptx/teaching-soft.pptx",
    "docs/pptx/academic-paper_*.pptx",
    "docs/pptx/swiss-grid_*.pptx",
    "docs/pptx/dark-tech_*.pptx",
    "docs/pptx/editorial_*.pptx",
    "docs/pptx/business-clean_*.pptx",
    "docs/pptx/teaching-soft_*.pptx",
    "docs/html/report_*.html",
    "images/chart_*.svg",
    "bench_out.xlsx",
    "test.json",
    "test_upper.txt",
    "uppercase.txt",
    "test_video_*",
)


def _age_days(path: Path, now: float | None = None) -> float:
    try:
        return max(0.0, ((now or time.time()) - path.stat().st_mtime) / 86400)
    except OSError:
        return 0.0


def _run_age_days(name: str, path: Path, now: float | None = None) -> float:
    """优先按 run_id 的日期算年龄；目录 mtime 会被清理/测试触碰，不可靠。"""
    m = re.match(r"^(\d{8})-", name)
    if m:
        try:
            created = datetime.strptime(m.group(1), "%Y%m%d")
            now_dt = datetime.fromtimestamp(now or time.time())
            return max(0.0, (now_dt - created).total_seconds() / 86400)
        except ValueError:
            pass
    return _age_days(path, now)


def _is_internal(name: str) -> bool:
    return name.startswith(INTERNAL_PREFIXES)


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_link(path: Path) -> bool:
    """符号链接 / Windows junction 一律不跟进。

    清理是按目录递归删的：如果用户把 `runs` 或 `output` 里的某个目录做成了
    指向别处的 junction，顺着它删就会删到数据目录甚至程序目录。`is_symlink()`
    在旧 Python 上不一定认 junction，这里再看 Windows 的 reparse 属性。
    """
    try:
        if path.is_symlink():
            return True
        attrs = int(getattr(path.lstat(), "st_file_attributes", 0))
    except OSError:
        return True                    # 拿不到状态就不要动它
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def compact_run(run_dir: Path) -> list[str]:
    """删掉旧 run 的重文件，保留 meta/manifest 供历史与对比。"""
    removed: list[str] = []
    for name in HEAVY_RUN_FILES:
        p = run_dir / name
        if p.is_file():
            try:
                p.unlink()
                removed.append(name)
            except OSError:
                pass
    return removed


def prune_runs(cfg, *, apply: bool = False, active: Iterable[str] = (),
               delete_internal: bool = True) -> dict:
    """清理 runs：测试前缀整个删；用户 run 按 30 天 / 100 条压缩。"""
    root = Path(cfg.runs_dir)
    active_set = {str(x) for x in active}
    now = time.time()
    stats = {
        "runs_root": str(root),
        "internal_deleted": 0,
        "user_kept": 0,
        "user_compacted": 0,
        "files_removed": 0,
        "details": [],
    }
    if not root.is_dir():
        return stats

    runs = [d for d in root.iterdir() if d.is_dir() and not _is_link(d)]
    # 测试/实验前缀也必须是“有底账的 run”才删：用户手工建的同名前缀目录、
    # 或上次写到一半没有 meta 的残留，不能仅凭名字就整个删掉。
    internal = [d for d in runs if _is_internal(d.name) and d.name not in active_set
                and (d / "meta.json").is_file()]
    # 只压有底账的 user run：没有 meta.json 的目录可能是用户自己放的资料，
    # 或者上一次写到一半的残留，按“运行记录”去删里面的文件会误伤。
    user = [d for d in runs if USER_RUN_RE.match(d.name)
            and (d / "meta.json").is_file() and d.name not in active_set]
    internal.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    user.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)

    if delete_internal:
        for d in internal:
            if apply:
                _remove(d)
            stats["internal_deleted"] += 1
            stats["details"].append(("delete", d.name))

    keep_days = int(getattr(cfg, "run_keep_days", 30) or 30)
    keep_count = int(getattr(cfg, "run_keep_count", 100) or 100)
    for index, d in enumerate(user):
        old = _run_age_days(d.name, d, now) > keep_days
        beyond = index >= keep_count
        if not (old or beyond):
            stats["user_kept"] += 1
            continue
        if apply:
            removed = compact_run(d)
        else:
            removed = [n for n in HEAVY_RUN_FILES if (d / n).is_file()]
        stats["user_compacted"] += 1
        stats["files_removed"] += len(removed)
        stats["details"].append(("compact", d.name, removed))
    return stats


def _prune_dirs(folder: Path, *, keep_days: int, keep_items: int,
                apply: bool) -> int:
    if not folder.is_dir():
        return 0
    items = [p for p in folder.iterdir() if p.is_dir() and not _is_link(p)]
    items.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    removed = 0
    now = time.time()
    for i, p in enumerate(items):
        if i < keep_items and _age_days(p, now) <= keep_days:
            continue
        if apply:
            _remove(p)
        removed += 1
    return removed


def prune_preview_cache(cfg, *, apply: bool = False) -> dict:
    root = Path(cfg.preview_cache_dir) / "libreoffice"
    keep_days = int(getattr(cfg, "preview_keep_days", 2) or 2)
    keep_items = int(getattr(cfg, "preview_keep_items", 20) or 20)
    removed = 0
    for sub in ("pdf", "pages"):
        removed += _prune_dirs(root / sub, keep_days=keep_days,
                               keep_items=keep_items, apply=apply)
    return {"root": str(root), "dirs_removed": removed,
            "keep_days": keep_days, "keep_items": keep_items}


def _version_age_days(name: str, path: Path, now: float | None = None) -> float:
    """版本文件优先按文件名里的时间戳算年龄，mtime 只作兜底。

    `edit._snapshot` 会 `copy2` 后 `os.utime`，但 utime 可能失败；若只信 mtime，
    源文件很旧时新快照会被 retention 立刻当成过期删掉。文件名是
    `YYYYMMDD-HHMMSS_源文件.pptx`，它比 mtime 可靠。
    """
    m = re.match(r"^(\d{8}-\d{6})", Path(name).name)
    if m:
        try:
            created = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
            now_dt = datetime.fromtimestamp(now or time.time())
            return max(0.0, (now_dt - created).total_seconds() / 86400)
        except ValueError:
            pass
    return _age_days(path, now)


def prune_ppt_versions(cfg, *, apply: bool = False) -> dict:
    root = Path(getattr(cfg, "workspace", Path("workspace"))) / "ppt_versions"
    keep = int(getattr(cfg, "ppt_versions_keep", 10) or 10)
    days = int(getattr(cfg, "ppt_versions_days", 30) or 30)
    removed = 0
    if not root.is_dir():
        return {"root": str(root), "files_removed": 0}
    now = time.time()
    for deck in root.iterdir():
        if not deck.is_dir() or _is_link(deck):
            continue
        files = [p for p in deck.iterdir() if p.is_file() and not _is_link(p)]
        files.sort(key=lambda p: (_version_age_days(p.name, p, now),
                                  p.stat().st_mtime if p.exists() else 0))
        for i, p in enumerate(files):
            if i < keep and _version_age_days(p.name, p, now) <= days:
                continue
            if apply:
                _remove(p)
            removed += 1
        try:
            if not any(deck.iterdir()):
                deck.rmdir()
        except OSError:
            pass
    return {"root": str(root), "files_removed": removed}


def prune_empty_output_dirs(cfg, *, apply: bool = False) -> dict:
    root = Path(getattr(cfg, "write_dir", Path("output")))
    keep_hours = float(getattr(cfg, "empty_dir_keep_hours", 24) or 0)
    removed = 0
    if not root.is_dir():
        return {"root": str(root), "dirs_removed": 0}
    now = time.time()

    def _under_link(path: Path) -> bool:
        rel = path.relative_to(root)
        cur = root
        for part in rel.parts:
            cur = cur / part
            if _is_link(cur):
                return True
        return False

    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        if not p.is_dir() or _is_link(p) or _under_link(p):
            continue
        # 刚生成的空目录可能正被当前一轮写入，别在同一秒里删掉它。
        if keep_hours > 0 and _age_days(p, now) * 24 < keep_hours:
            continue
        try:
            empty = not any(p.iterdir())
        except OSError:
            continue
        if empty:
            if apply:
                _remove(p)
            removed += 1
    return {"root": str(root), "dirs_removed": removed}


def _match_test_output(path: Path, rel: Path) -> bool:
    """按完整相对路径匹配，避免 `Path.match` 的“只从右侧比”误伤同名文件。"""
    posix = rel.as_posix()
    for pattern in TEST_OUTPUT_PATTERNS:
        if not fnmatch.fnmatchcase(posix, pattern):
            continue
        # chart_*.svg / report_*.html 是真实产物也会用的命名：只把明显是
        # 测试桩的小文件（几 KB 以内）当测试成品，真报告/真图表不动。
        if pattern in ("images/chart_*.svg", "docs/html/report_*.html"):
            try:
                return path.stat().st_size <= 4096
            except OSError:
                return False
        return True
    return False


def cleanup_test_outputs(cfg, *, apply: bool = False,
                         backup_dir: Path | None = None) -> dict:
    """把明显的测试产物移出 output；默认 dry-run，不碰用户成品。"""
    root = Path(getattr(cfg, "write_dir", Path("output")))
    if not root.is_dir():
        return {"root": str(root), "matched": 0, "moved": 0}
    from .links import is_link

    matched: list[Path] = []
    # 不能用 rglob：Windows 上它会进入 junction，把写区外的文件也移走。
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not is_link(base / d)]
        for name in filenames:
            p = base / name
            if is_link(p):
                continue
            rel = p.relative_to(root)
            if _match_test_output(p, rel):
                matched.append(p)
    moved = 0
    if apply:
        backup_dir = Path(backup_dir or root.parent / "_backup" / "workspace_cleanup")
        for p in matched:
            rel = p.relative_to(root)
            dest = backup_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            n = 1
            target = dest
            while target.exists():
                target = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
                n += 1
            try:
                shutil.move(str(p), str(target))
                moved += 1
            except OSError:
                pass
    return {"root": str(root), "matched": len(matched), "moved": moved,
            "backup": str(backup_dir or "")}


def startup_prune(cfg, active: Iterable[str] = ()) -> dict:
    """启动时做一次轻量清理；同一天只跑一次，失败完全不影响启动。"""
    marker = Path(getattr(cfg, "workspace", Path("workspace"))) / "cache" / "retention.last"
    today = time.strftime("%Y-%m-%d")
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == today:
            return {"skipped": True}
    except OSError:
        pass
    result = {
        "runs": prune_runs(cfg, apply=True, active=active, delete_internal=False),
        "preview": prune_preview_cache(cfg, apply=True),
        "ppt_versions": prune_ppt_versions(cfg, apply=True),
        "empty_output": prune_empty_output_dirs(cfg, apply=True),
    }
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(today, encoding="utf-8")
    except OSError:
        pass
    return result


def audit_workspace(cfg) -> dict:
    runs_root = Path(cfg.runs_dir)
    preview_root = Path(cfg.preview_cache_dir)
    output_root = Path(getattr(cfg, "write_dir", Path("output")))
    runs = [d for d in runs_root.iterdir() if d.is_dir()] if runs_root.is_dir() else []
    internal = [d for d in runs if _is_internal(d.name)]
    user = [d for d in runs if USER_RUN_RE.match(d.name)]
    output_files = [p for p in output_root.rglob("*") if p.is_file()] if output_root.is_dir() else []
    return {
        "runs": {"total": len(runs), "internal": len(internal), "user": len(user)},
        "preview": {"dirs": sum(1 for p in preview_root.rglob("*") if p.is_dir())
                    if preview_root.is_dir() else 0},
        "output": {"files": len(output_files),
                   "bytes": sum(p.stat().st_size for p in output_files)},
    }
