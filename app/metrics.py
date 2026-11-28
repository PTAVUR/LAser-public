# -*- coding: utf-8 -*-
"""运行指标：一行一个事件，落在 `workspace/metrics.jsonl`。

为什么要它
----------
「澄清判定该不该多问」「失败归因准不准」这些问题，靠 60 条手写样本回答不了 ——
得看真实会话里的分布：用户到底哪类请求会缺参数、追问之后用户是不是马上就补齐了、
归因判 perm 的那次到底是不是真权限问题。没有这些记录，调阈值只能靠猜。

约束
----
- **绝不能影响主流程**：任何异常都吞掉，不抛、不重试、不打印。
- 只记事实，不记用户内容原文（任务文本只留长度和哈希）。
- 单文件 2 MB 就轮转一次，避免长年累月堆成一个删不掉的大文件。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

_MAX_BYTES = 2 * 1024 * 1024


def path() -> Path:
    """指标文件位置。可用 LASER_METRICS 覆盖（测试时指到临时目录）。"""
    env = (os.getenv("LASER_METRICS") or "").strip()
    if env:
        return Path(env)
    try:
        from .config import CONFIG
        # 跟 workspace 走：用户把工作区搬到别的盘时，指标不该还留在安装目录
        return Path(CONFIG.workspace) / "metrics.jsonl"
    except Exception:  # noqa: BLE001
        return Path.cwd() / "workspace" / "metrics.jsonl"


def note(event: str, **fields) -> None:
    """记一条。字段名用英文短词，值只用数字/短字符串/布尔。"""
    try:
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            if p.stat().st_size > _MAX_BYTES:
                p.replace(p.with_suffix(".jsonl.1"))
        except OSError:
            pass
        rec = {"ts": round(time.time(), 2), "event": event}
        rec.update(fields)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def digest(text: str) -> tuple:
    """任务文本只留「多长 + 指纹」，不留原文。"""
    import hashlib
    t = (text or "").strip()
    return len(t), hashlib.sha1(t.encode("utf-8")).hexdigest()[:12]


def _bump(bucket: dict, key, n: int = 1) -> None:
    if key in (None, ""):
        return
    bucket[str(key)] = bucket.get(str(key), 0) + n


def summary(days: float = 30) -> dict:
    """把最近 N 天的记录汇成几个数，给「该不该调阈值」当依据。

    `by_event` 只是总量；真正要看的是每一类事件**自己的维度**：

    | 事件 | 看的维度 | 它能回答的问题 |
    |---|---|---|
    | `diag` | 归因分类 | 判成"权限/依赖"的占多少（判错就会白重规划一遍） |
    | `missing` | 缺的字段名 | 哪个参数最常被模型漏掉（该改描述还是该加默认值） |
    | `cache` | 语义命中 / 文本命中 | 计划缓存到底省下了多少 |
    | `compress` | 成功/失败、耗时 | 本地压缩是不是真的在跑、跑一次多久 |

    返回里带 `path`/`exists`/`size`：面板要能告诉用户"记录在哪、多大、能不能删"。
    """
    p = path()
    out: dict = {"total": 0, "by_event": {}, "detail": {},
                 "since": time.time() - days * 86400,
                 "path": str(p), "exists": p.is_file(), "size": 0}
    try:
        out["size"] = p.stat().st_size
    except OSError:
        pass
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines[-20000:]:
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if rec.get("ts", 0) < out["since"]:
            continue
        out["total"] += 1
        ev = rec.get("event", "?")
        _bump(out["by_event"], ev)
        if ev == "diag":
            _bump(out["detail"].setdefault("diag", {}), rec.get("cat") or "?")
        elif ev == "missing":
            for f in str(rec.get("field") or "").split(","):
                _bump(out["detail"].setdefault("missing", {}), f.strip())
        elif ev == "cache":
            _bump(out["detail"].setdefault("cache", {}),
                  "语义命中" if rec.get("semantic") else "文本命中")
        elif ev == "compress":
            d = out["detail"].setdefault("compress", {})
            _bump(d, "成功" if rec.get("ok") else "失败")
            if rec.get("ms"):
                d["_ms"] = round(float(d.get("_ms") or 0) + float(rec["ms"]), 1)
                d["_n"] = int(d.get("_n") or 0) + 1
    # 把累计耗时折成平均值，前端不用自己算
    comp = out["detail"].get("compress") or {}
    if comp.get("_n"):
        comp["平均耗时ms"] = round(float(comp.pop("_ms", 0)) / max(1, int(comp.pop("_n"))), 1)
    return out
