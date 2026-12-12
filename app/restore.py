# -*- coding: utf-8 -*-
"""把「读区与写区重叠」时备份的原件还原回去。

## 背景

`sandbox.begin_run()` 会在改写"运行前就存在的文件"之前，把原件复制到
`runs/<run_id>/backup/<虚拟路径>`，并把清单写进 `meta.json` 的
`modified_originals`。但**有备份 ≠ 能还原**：用户手里没有"复制回原位"的按钮，
真出事还得自己找目录、对着虚拟路径猜真实位置。这个模块就是那个按钮的后端。

## 为什么不用 meta 里记的 backup 路径直接拷

那是**相对虚拟路径**（`runs/<id>/backup/data/x.py`），而还原要的是磁盘上的真实文件。
这里按"运行目录 + backup + 目标虚拟路径"自己拼：比信 meta 里的字符串更稳
（meta 可能是旧版本写的、也可能被人手改过）。

## 安全边界

- 只还原清单里列过的文件，**不扫目录、不猜**；
- 目标路径一律过 `sandbox.resolve(..., mode="write")`：写区之外一律拒绝
  （用户后来把工作区改回"读写分离"时，这份备份本来就不该再写回去）；
- 备份不在了就跳过并说明原因，不拿别的东西顶替；
- 还原前把**当前内容**再备份一份到 `backup/_before_restore_<时间戳>/`：
  用户这轮之后又手改过的话，这一步还能反悔；
- 只在用户明确调用时执行（API 是 POST，前端有二次确认）。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from .atomic import atomic_write_json
from .sandbox import SandboxError

RESTORE_FILE = "restore.json"


def _meta(run_dir: Path) -> dict:
    try:
        return json.loads((run_dir / "meta.json").read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _restored_set(run_dir: Path) -> set[str]:
    """已经还原过哪些文件（重复还原要能看出来，别让人以为没生效）。"""
    try:
        data = json.loads((run_dir / RESTORE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    return {str(x) for x in (data.get("restored") or [])}


def _backup_of(run_dir: Path, vpath: str) -> Path:
    """备份的真实位置：运行目录 / backup / 虚拟路径。

    vpath 来自 meta.json（可能被手改成盘符/绝对路径），必须校验解析后仍在
    `runs/<id>/backup` 下，否则“还原”会去读任意本机文件。
    """
    base = (run_dir / "backup").resolve()
    p = base / vpath
    try:
        p.resolve().relative_to(base)
    except (OSError, ValueError):
        return base / "__invalid_backup_path__"
    return p


def list_targets(run_dir: Path) -> list[dict]:
    """这条运行改过哪些原件、备份还在不在、有没有还原过。

    返回给前端做确认弹窗用：`path` 是虚拟路径（用户看得懂的那种）。
    """
    done = _restored_set(run_dir)
    out: list[dict] = []
    for item in _meta(run_dir).get("modified_originals") or []:
        vpath = str((item or {}).get("path") or "").replace("\\", "/").lstrip("/")
        if not vpath or ".." in Path(vpath).parts:
            continue
        out.append({
            "path": vpath,
            "bytes": int((item or {}).get("bytes") or 0),
            "backup_ok": _backup_of(run_dir, vpath).is_file(),
            "restored": vpath in done,
        })
    return out


def restore(run_dir: Path, sandbox) -> dict:
    """按清单把备份覆盖回原件。返回 `{restored, skipped, safety}`。"""
    targets = list_targets(run_dir)
    if not targets:
        return {"restored": [], "skipped": [], "safety": "",
                "reason": "这条运行没有改过原有文件"}
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    safety = run_dir / "backup" / f"_before_restore_{stamp}"
    restored: list[str] = []
    skipped: list[dict] = []
    for t in targets:
        vpath = t["path"]
        bak = _backup_of(run_dir, vpath)
        if not bak.is_file():
            skipped.append({"path": vpath, "reason": "备份文件不在了"})
            continue
        try:
            # 写权限这一关不能省：用户可能已经把工作区改回"读写分离"。
            # 但"还原"本身就是覆盖原件，所以顺手关掉"再备份一次"的保护 ——
            # 否则这次还原会被记进正在跑的那一轮的 modified_originals，造成误导。
            with sandbox.unguarded():
                target = sandbox.resolve(vpath, mode="write")
        except SandboxError as e:
            skipped.append({"path": vpath, "reason": f"{e.code}：{e}"})
            continue
        except Exception as e:  # noqa: BLE001
            skipped.append({"path": vpath, "reason": f"{type(e).__name__}: {e}"})
            continue
        try:
            if target.exists():
                snap = safety / vpath
                snap.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, snap)
            target.parent.mkdir(parents=True, exist_ok=True)
            # 先写同目录临时文件再原子替换：还原是“覆盖原件”，中途断电不能
            # 留下一个写坏的原文件。
            tmp = target.with_name(f".{target.name}.restore-{stamp}.tmp")
            try:
                shutil.copy2(bak, tmp)
                os.replace(tmp, target)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            restored.append(vpath)
        except OSError as e:
            skipped.append({"path": vpath, "reason": f"{type(e).__name__}: {e}"})

    # 记一笔：重复点「还原」时前端能看出哪些已经还原过
    done = _restored_set(run_dir) | set(restored)
    try:
        atomic_write_json(run_dir / RESTORE_FILE, {
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "restored": sorted(done),
            "last": restored,
            "skipped": skipped,
        }, indent=1)
    except OSError:
        pass

    return {"restored": restored, "skipped": skipped,
            "safety": sandbox.rel(safety) if restored else ""}
