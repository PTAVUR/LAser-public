"""每次运行的底账：用了哪份数据、跑了哪些步、出了哪些文件。

为什么要单独一份：
- `trace.jsonl` 是给程序排错看的（每一帧事件）；
- `meta.json` 是给列表看的（状态、耗时、产物路径）；
- `manifest.json` 是给**人**看的，也是"重跑一次差在哪"的唯一依据 ——
  输入文件的指纹、每个产物的哈希、每步的状态。没有它，两次运行之间只能
  凭记忆对比，等于没有可复算性。

三条刻意的取舍：
1. **输入只认读区**（`data/`、`data2/`…）。写区里的东西是产物，不是证据；
2. 大文件不算哈希（>64MB）：算一次要几秒，而那些通常是附件/视频，大小和修改时间
   已经足够判断"变没变"；
3. 这个文件写失败**绝不能**把一轮任务搞挂 —— 底账是附加价值，不是运行的一部分。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

SCHEMA = 1
HASH_LIMIT = 64 * 1024 * 1024      # 超过这个体积只记 size/mtime
# 只把读区里的路径当"输入"。写区的是产物，混进来会让 diff 全是噪音。
_READ_VPATH = re.compile(r"^data\d*/[^/].*", re.I)


def _sha1(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fingerprint(path: Path, virtual: str) -> dict:
    st = path.stat()
    item = {"path": virtual, "size": int(st.st_size), "mtime": int(st.st_mtime)}
    if st.st_size <= HASH_LIMIT:
        try:
            item["sha1"] = _sha1(path)
        except OSError:
            pass
    return item


def _walk_paths(value, out: list[str]) -> None:
    """把参数里像虚拟路径的字符串挑出来（可能是 str，也可能是 list[str]）。"""
    if isinstance(value, str):
        if _READ_VPATH.match(value.strip()):
            out.append(value.strip())
    elif isinstance(value, (list, tuple)):
        for x in value:
            _walk_paths(x, out)
    elif isinstance(value, dict):
        for x in value.values():
            _walk_paths(x, out)


def build(executor) -> dict:
    """从执行器当前状态生成底账。只读，不改任何东西。"""
    from . import evidence

    inputs: dict[str, Path] = {}
    steps: list[dict] = []
    for st in executor.steps:
        vpaths: list[str] = []
        _walk_paths(st.args, vpaths)
        for v in vpaths:
            if v in inputs:
                continue
            try:
                p = executor.sandbox.resolve(v)
            except Exception:  # noqa: BLE001 —— 路径没了/越界：不记，别让底账失败
                continue
            if p.is_file():
                inputs[v] = p
        steps.append({
            "id": st.id,
            "title": st.title,
            "tool": st.tool,
            "args": st.args,
            "status": st.status,
            "artifacts": list(executor.ctx.step_artifacts.get(st.id) or []),
        })

    artifacts: list[dict] = []
    for a in executor.session.artifacts:
        try:
            p = executor.sandbox.real(a["path"])
        except Exception:  # noqa: BLE001
            continue
        if not p.is_file():
            continue
        item = _fingerprint(p, str(a["path"]))
        item["step"] = str(a.get("step") or "")
        item["name"] = p.name
        artifacts.append(item)

    cfg = getattr(executor, "cfg", None)
    planner_cfg = getattr(executor, "planner_cfg", None) or cfg
    worker_cfg = getattr(executor, "exec_cfg", None)
    if worker_cfg is not None:
        worker_model = str(getattr(worker_cfg, "model", "") or "")
    elif cfg is not None and (getattr(cfg, "parallel", False)
                              or getattr(cfg, "parallel_delegate", False)):
        # classic 路径没有 planner_cfg/exec_cfg：并行时执行侧走 SUB_* 凭据，
        # 底账应记真实执行模型，而不是主模型。
        try:
            worker_model = str(cfg.sub_credentials()[2] or "")
        except Exception:  # noqa: BLE001
            worker_model = str(getattr(cfg, "model", "") or "")
    else:
        worker_model = str(getattr(cfg, "model", "") or "")
    planner_model = str(getattr(planner_cfg, "model", "") or
                        (getattr(cfg, "model", "") if cfg is not None else ""))

    return {
        "schema": SCHEMA,
        "run_id": executor.run_id,
        "task": executor.task,
        "kind": getattr(executor.plan, "kind", "task") if executor.plan else "task",
        "status": executor.status,
        "model": executor.cfg.model,
        # 双模型架构的底账：只记实际解析后的模型名 + 设置里选的库 id，
        # 事后看"这一轮到底是谁在规划、谁在执行"不用去翻 .env。
        "planner_model": planner_model,
        "worker_model": worker_model,
        "planner_model_id": str(getattr(cfg, "orch_planner_model", "") or ""),
        "worker_model_id": str(getattr(cfg, "orch_worker_model", "") or ""),
        "mock": bool(executor.cfg.mock),
        "started_at": executor.started_at,
        "finished_at": time_now(),
        "inputs": sorted(
            (_fingerprint(p, v) for v, p in inputs.items()),
            key=lambda x: x["path"]),
        "artifacts": sorted(artifacts, key=lambda x: x["path"]),
        "steps": steps,
        "answer": evidence.strip(executor.answer_text or ""),
    }


def time_now() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%S")


def write(run_dir: Path, data: dict) -> bool:
    try:
        (Path(run_dir) / "manifest.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return True
    except OSError:
        return False


def load(run_dir: Path) -> dict:
    try:
        raw = (Path(run_dir) / "manifest.json").read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _same(a: dict, b: dict) -> bool:
    """两个文件算不算"没变"。

    有哈希就比哈希（内容相同才算没变）；没有哈希（大文件）退化成大小 + 修改时间 ——
    宁可把"改回原样"误报成变了，也别漏掉真的改动。
    """
    if a.get("sha1") and b.get("sha1"):
        return a["sha1"] == b["sha1"]
    return a.get("size") == b.get("size") and a.get("mtime") == b.get("mtime")


def compare(old: dict, new: dict) -> dict:
    """两份底账的差异。返回结构化结果 + 一句能直接显示的中文。"""
    oi = {x.get("path"): x for x in (old.get("inputs") or [])}
    ni = {x.get("path"): x for x in (new.get("inputs") or [])}
    changed_in = sorted(k for k in oi.keys() & ni.keys() if not _same(oi[k], ni[k]))
    added_in = sorted(ni.keys() - oi.keys())
    gone_in = sorted(oi.keys() - ni.keys())

    oa = {x.get("path"): x for x in (old.get("artifacts") or [])}
    na = {x.get("path"): x for x in (new.get("artifacts") or [])}
    changed_out = sorted(k for k in oa.keys() & na.keys() if not _same(oa[k], na[k]))
    added_out = sorted(na.keys() - oa.keys())
    gone_out = sorted(oa.keys() - na.keys())

    old_bad = [s for s in (old.get("steps") or []) if s.get("status") == "failed"]
    new_bad = [s for s in (new.get("steps") or []) if s.get("status") == "failed"]

    # 一句话讲清"变了什么"。只报**真正值得看一眼**的，别把"没变"也说一遍。
    bits: list[str] = []
    if changed_in:
        bits.append(f"{len(changed_in)} 个输入文件内容变了（{_names(changed_in)}）")
    if added_in:
        bits.append(f"多了 {len(added_in)} 个输入（{_names(added_in)}）")
    if gone_in:
        bits.append(f"{len(gone_in)} 个输入不在了（{_names(gone_in)}）")
    if changed_out:
        bits.append(f"{len(changed_out)} 个成品内容变了")
    if added_out:
        bits.append(f"新增 {len(added_out)} 个成品")
    if gone_out:
        bits.append(f"{len(gone_out)} 个成品这次没产出")
    if new_bad and not old_bad:
        bits.append(f"这次有 {len(new_bad)} 步失败（上次没有）")
    elif len(new_bad) < len(old_bad) and old_bad:
        bits.append("失败的步骤比上次少")

    if not bits:
        text = "重跑对比：输入和成品都没有变化，结果可复现。"
    else:
        text = "重跑对比：" + "；".join(bits) + "。"
        if new_bad:
            text += f"（{_names([s.get('id', '') for s in new_bad])} 步失败）"
    return {
        "text": text,
        "inputs": {"changed": changed_in, "added": added_in, "missing": gone_in},
        "artifacts": {"changed": changed_out, "added": added_out, "missing": gone_out},
        "steps": {"failed_before": len(old_bad), "failed_now": len(new_bad)},
        "same": not bits,
    }


def _names(items: list[str], limit: int = 3) -> str:
    names = [Path(x).name or x for x in items]
    head = "、".join(names[:limit])
    return head if len(names) <= limit else head + f" 等 {len(names)} 个"
