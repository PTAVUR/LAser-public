# -*- coding: utf-8 -*-
"""失败尝试的产物清理：把"这一步写出去了，但最终没做成"的文件删掉。

## 为什么需要

一步失败时，工具往往已经把文件写出来了（`export_table` 写完 xlsx 才在样式上出错、
`write_file` 写到一半报编码错、`make_chart` 写完图但后面算错）。这些文件：

- 不在 `session.artifacts` 里（那只有成功步骤才登记），所以界面上看不到；
- 但**躺在产物目录里**，磁盘上真实存在，`sanity` / 验收按文件大小判也会被它们骗过去；
- 重规划换一个做法再写同名文件时，还会和它们混在一起，事后分不清哪份是有效的。

这就是"影子工作区"要解决的问题里、我们真正需要的那一半：**不是隔离，而是"丢弃没做成的
那一次"**。不需要内核 CoW —— 记一下这一步前后目录里变了哪些文件，失败就删掉。

## 判据

按 `(文件大小, mtime_ns)` 快照比较：变了的（新增或改动）就算这一步碰过的。
只看产物目录的**第一层文件**（工具箱的产物都是平铺的；子目录如 `_backup/` 不碰）。

## 边界

- 只删"这一步碰过、且没有被当成产物登记"的文件；
- 删除失败（被占用/没权限）只记日志，不抛 —— 清理是补刀，不是主流程；
- 并行批里无法把文件精确归到某一步，所以只删"整批里失败、又没被任何成功步骤认领"的文件。
"""
from __future__ import annotations

import os
from pathlib import Path


def snapshot(folder: Path | str) -> dict[str, tuple[int, int]]:
    """目录下所有文件的指纹：相对路径 → (大小, mtime_ns)。

    以前只扫第一层，`docs/pptx/x.pptx` 这类分类目录里的半成品完全看不到；
    换成递归相对路径后，失败清理才能按完整虚拟路径判断，不再只认 basename。
    """
    out: dict[str, tuple[int, int]] = {}
    root = Path(folder)
    try:
        entries = list(root.rglob("*"))
    except OSError:
        return out
    for p in entries:
        try:
            if not p.is_file():
                continue
            st = p.stat()
            key = p.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        out[key] = (int(st.st_size), int(st.st_mtime_ns))
    return out


def touched(before: dict[str, tuple[int, int]],
            after: dict[str, tuple[int, int]]) -> list[str]:
    """相比 `before`，**新增**的文件名（按名字排序，便于日志与测试）。

    只返回新增的：失败步骤的清理只该删它自己刚写出来的半成品；
    把这里误写成"新增或改动"会让失败清理删掉前面步骤已成功登记的旧产物。
    """
    return sorted(n for n in after if n not in before)


def discard(folder: Path | str, names: list[str]) -> list[str]:
    """删掉这些相对路径文件，返回真正删掉的。删不掉的静默跳过（可能被占用）。"""
    dropped: list[str] = []
    base = Path(folder)
    for name in names or []:
        try:
            p = base / name
            p.unlink()
            dropped.append(name)
        except OSError:
            continue
    return dropped


def basenames(paths) -> set[str]:
    """产物清单（虚拟路径）→ 文件名集合，用来判断"哪些是有人认领的产物"。"""
    return {os.path.basename(str(v).replace("\\", "/")).strip()
            for v in (paths or []) if str(v).strip()}


def _gone(path, gone: set[str]) -> bool:
    norm = str(path or "").replace("\\", "/").lstrip("./")
    return norm in gone or os.path.basename(norm) in gone


def without(paths, dropped) -> list[str]:
    """从产物路径清单里摘掉已删除的文件（相对路径或文件名都能匹配）。"""
    gone = set(dropped or [])
    return [p for p in (paths or []) if not _gone(p, gone)]


def forget(artifacts: list[dict], dropped) -> int:
    """从 `session.artifacts` 里就地摘掉已删除的文件，返回摘了几条。

    为什么必须摘：失败步可能先"上报"了一个产物（`ToolResult.artifacts`），
    我们随后把文件删了 —— 不清单的话，界面上会出现一个打不开的产物链接。
    """
    gone = set(dropped or [])
    if not gone or not artifacts:
        return 0
    keep = [a for a in artifacts
            if not _gone((a or {}).get("path") or "", gone)]
    removed = len(artifacts) - len(keep)
    if removed:
        artifacts[:] = keep
    return removed


def purge(artifacts: list[dict], step_artifacts: dict, dropped) -> int:
    """两处产物清单一起清：`session.artifacts`（界面）+ `ctx.step_artifacts`（底账/作图）。

    后者不清的话，`manifest.json` 会记一个已删除的文件、`render_report` 也会
    为一个不存在的图发一条"找不到图表"的警告。
    """
    gone = set(dropped or [])
    if not gone:
        return 0
    n = forget(artifacts, gone)
    for sid, paths in list((step_artifacts or {}).items()):
        kept = without(paths, gone)
        if len(kept) != len(paths or []):
            step_artifacts[sid] = kept
            n += 1
    return n
