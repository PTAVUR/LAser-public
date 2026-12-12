"""并行收益实测：同一任务在开关打开/关闭下各跑几次，比较真实墙钟。

为什么单独有这个脚本：并行这块前后推翻过两次结论，根因都是**指标选错**——
拿 `sum(duration_ms)` 当成绩，等于用串行思维看并发（并发时每步的耗时里
混着"等别人"的时间）。所以这里统一只认两样东西：

  · `wall`：整轮墙钟（run_finished.duration_ms）
  · `tool_seg`：第一个 step_start 到最后一个 step_end 的时间戳跨度

用法（跑完自己会打印对照表）：

    python scripts/bench_parallel.py --scenario tools --runs 2
    python scripts/bench_parallel.py --scenario delegate --runs 1

数据由 `--gen` 现场生成，跑完加 `--clean` 删掉。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))      # 脚本在 scripts/ 下，直接跑要能 import app.*
# 基准测试不写用户 workspace：run/output/cache 全进临时目录。
BENCH_ROOT = Path(tempfile.mkdtemp(prefix="laser_bench_"))
RUNS = BENCH_ROOT / "runs"
BENCH_OUT = BENCH_ROOT / "output"
BENCH_CACHE = BENCH_ROOT / "preview_cache"
for _d in (RUNS, BENCH_OUT, BENCH_CACHE):
    _d.mkdir(parents=True, exist_ok=True)
# 基准数据只放临时目录：以前写 workspace/data 并复制/删除 region_*.csv，
# 用户本来就有同名文件时会被 --clean 一起删掉（真实数据丢失）。
DATA = BENCH_ROOT / "data"

TOOL_TASK = "分别统计 data/bench_1.csv 到 data/bench_6.csv 这六个文件各有多少行"
DELEGATE_TASK = "分别分析 data/region_a.csv、data/region_b.csv、data/region_c.csv 三个数据集，各给一份小结"


def gen_data(rows: int = 400_000, files: int = 6) -> None:
    """造 N 个 ~15MB 的 csv：足够让"读表"这一步慢到能看出差别。"""
    random.seed(13)
    DATA.mkdir(parents=True, exist_ok=True)
    for i in range(1, files + 1):
        p = DATA / f"bench_{i}.csv"
        if p.exists() and p.stat().st_size > 1_000_000:
            continue
        with p.open("w", newline="", encoding="utf-8") as f:
            import csv as _csv
            w = _csv.writer(f)
            w.writerow(["订单号", "品类", "区域", "销量", "单价"])
            for n in range(rows):
                w.writerow([f"B{i}-{n}", random.choice(["配件", "耗材", "主机", "外设"]),
                            random.choice(["华东", "华北", "华南", "西南"]),
                            random.randint(1, 50), round(random.uniform(10, 500), 2)])
        print(f"  生成 {p.name}  {p.stat().st_size / 1e6:.1f} MB")
    # 子智能体场景：三份小数据就够（它慢在模型，不在读表）。
    # 自己造，不复制/不碰用户的 workspace/data/sales.csv。
    for tag in "abc":
        dst = DATA / f"region_{tag}.csv"
        if dst.exists():
            continue
        with dst.open("w", newline="", encoding="utf-8") as f:
            import csv as _csv
            w = _csv.writer(f)
            w.writerow(["订单号", "品类", "区域", "销量", "单价"])
            for n in range(400):
                w.writerow([f"R{tag}-{n}", random.choice(["配件", "耗材", "主机", "外设"]),
                            f"区域{tag}", random.randint(1, 50),
                            round(random.uniform(10, 500), 2)])


def clean(rows: int = 400_000) -> None:
    # 只删本次临时目录（BENCH_ROOT 是 mkdtemp 造的），绝不碰 workspace/data。
    shutil.rmtree(BENCH_ROOT, ignore_errors=True)
    print("  测试数据已清理（临时目录）")


def _new_run(before: set[str], t0: float) -> Path | None:
    """跑完之后找这次新建的 run 目录（CLI 用 cli-HHMMSS 命名，靠新增项识别）。"""
    for _ in range(30):
        now = {p.name for p in RUNS.glob("*") if p.is_dir()}
        added = now - before
        if added:
            cand = max(added, key=lambda n: (RUNS / n).stat().st_mtime)
            return RUNS / cand
        time.sleep(0.2)
    return None


def parse_trace(run_dir: Path) -> dict:
    """从 trace 里取墙钟、工具段跨度、并行批次。**不看 sum(duration_ms)**。"""
    wall_ms, steps, replans = 0, 0, 0
    batches: list[list[str]] = []
    t_first = t_last = None
    ts = lambda e: datetime.fromisoformat(e["ts_iso"]).timestamp()  # noqa: E731
    for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = ev.get("type")
        if kind == "step_start":
            t_first = ts(ev) if t_first is None else min(t_first, ts(ev))
        elif kind == "step_end":
            t_last = ts(ev) if t_last is None else max(t_last, ts(ev))
        elif kind == "parallel_start":
            batches.append(list(ev.get("steps") or []))
        elif kind == "run_finished":
            wall_ms = int(ev.get("duration_ms") or 0)
            steps = int(ev.get("steps") or 0)
            replans = int(ev.get("replans") or 0)
    tool_seg = round(t_last - t_first, 3) if (t_first and t_last) else 0.0
    meta_p = run_dir / "meta.json"
    status = ""
    if meta_p.exists():
        try:
            status = json.loads(meta_p.read_text(encoding="utf-8")).get("status", "")
        except json.JSONDecodeError:
            pass
    return {"wall_s": round(wall_ms / 1000, 1), "tool_seg_s": tool_seg,
            "steps": steps, "replans": replans, "batches": batches, "status": status}


def run_once(task: str, env_extra: dict[str, str]) -> dict:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "RUNS_DIR": str(RUNS), "WRITE_DIR": str(BENCH_OUT),
           "READ_DIR": str(DATA), "READ_DIRS": str(DATA),
           "WRITE_DIRS": str(BENCH_OUT),
           "PREVIEW_CACHE_DIR": str(BENCH_CACHE), **env_extra}
    before = {p.name for p in RUNS.glob("*") if p.is_dir()}
    t0 = time.time()
    proc = subprocess.run([sys.executable, "-m", "app.cli", task], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.time() - t0
    if proc.returncode != 0:
        print(f"    运行失败（{proc.returncode}）：{(proc.stderr or '')[-300:]}")
    run_dir = _new_run(before, t0)
    stats = parse_trace(run_dir) if run_dir else {
        "wall_s": round(elapsed, 1), "tool_seg_s": 0.0, "steps": 0,
        "replans": 0, "batches": [], "status": "no-trace"}
    stats["returncode"] = proc.returncode
    return stats


def bench_direct(runs: int = 4) -> dict:
    """只测**调度层**：固定 6 个并行 read_table 步骤，跳过模型规划与总结。

    为什么要有这一档：端到端对比里模型时间占 90% 以上，而且同一任务两次能差
    40 秒（实测 79.3s vs 49.9s），并行那 0.4 秒的差别完全被噪声盖住。
    把模型摘掉，才能看清"批调度"本身到底省了多少 —— 这也是并行唯一的收益来源。
    """
    import asyncio
    from dataclasses import replace

    from app.config import CONFIG
    from app.executor_loop import run_agent
    from app.planner import Planner
    from app.runtime import RunSession
    from app.sandbox import Sandbox
    from app.schemas import Plan, Step
    from app.skills import build_registry

    cfg = replace(CONFIG, mock=True, runs_dir_override=RUNS,
                  read_dirs=(DATA,), write_dirs=(BENCH_OUT,),
                  preview_cache_override=BENCH_CACHE)
    files = [f"data/bench_{i}.csv" for i in range(1, 7)]

    def make_plan() -> Plan:
        """每次都新建 Plan：执行器会把 step.status 改成 done/failed，
        复用同一个对象的话，第二轮起就没有"待执行"的步骤了（实测踩到）。"""
        return Plan(goal="分别统计 6 个文件的行数", steps=[
            Step(id=f"s{i}", title=f"读取 bench_{i}", tool="read_table",
                 args={"path": f}, parallel=True, depends_on=[])
            for i, f in enumerate(files, 1)
        ])

    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=cfg.read_dirs, write_dirs=cfg.write_dirs)
    loop = asyncio.new_event_loop()

    def once(parallel: bool) -> dict:
        run_cfg = replace(cfg, parallel=parallel, parallel_max=3)
        run_id = f"bench-{'p1' if parallel else 'p0'}-{time.strftime('%H%M%S')}"
        plan = make_plan()
        session = RunSession(run_id, loop, plan.goal, True, "bench")
        # 只替换规划这一步，其余（调度、并发、事件）都是真的
        Planner.make_plan = lambda self, *a, **kw: plan
        t0 = time.time()
        run_agent(session, plan.goal, run_cfg, reg, sb)
        wall = time.time() - t0
        return parse_trace(run_cfg.runs_dir / run_id) | {"wall_s": round(wall, 2)}

    out: dict[str, list[dict]] = {"并行关": [], "并行开": []}
    for label, flag in (("并行关", False), ("并行开", True)):
        for i in range(runs):
            r = once(flag)
            out[label].append(r)
            print(f"  [{label}] 第 {i + 1}/{runs} 次：墙钟 {r['wall_s']}s | "
                  f"工具段 {r['tool_seg_s']}s | 批次 {len(r['batches'])}", flush=True)
    loop.close()
    return out


def bench_subagent(runs: int = 1) -> dict:
    """只测**子智能体**：3 个子任务串行 vs 3 个并发，绕开主 AI 规划。

    端到端对比里主 AI 规划能吃掉 200 秒、还会抖动（同一任务实测 21s~200s），
    完全盖住子智能体的差别。这一档把主 AI 摘掉，只量"子任务之间能不能重叠"。
    """
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from app.config import CONFIG
    from app.llm import LLM
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.skills import build_registry
    from app.subagent import run_sub_task

    cfg = replace(CONFIG, runs_dir_override=RUNS, read_dirs=(DATA,),
                  write_dirs=(BENCH_OUT,), preview_cache_override=BENCH_CACHE)
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=cfg.read_dirs, write_dirs=cfg.write_dirs)
    goals = [f"统计 data/region_{t}.csv 各品类的销量总和，给出前三名" for t in "abc"]

    def one(i: int) -> dict:
        ctx = ToolContext(sandbox=sb, artifacts_dir=cfg.write_dir, cfg=cfg,
                          cancelled=lambda: False)
        t0 = time.time()
        r = run_sub_task(goals[i], "", ctx, reg, LLM(cfg), cfg, f"b{i}")
        return {"ok": r.ok, "cost_s": round(time.time() - t0, 1),
                "steps": len((r.data or {}).get("steps") or [])}

    out: dict[str, list[dict]] = {"串行": [], "并发": []}
    for label in ("串行", "并发"):
        for _ in range(runs):
            t0 = time.time()
            if label == "串行":
                res = [one(i) for i in range(3)]
            else:
                with ThreadPoolExecutor(3) as pool:
                    res = list(pool.map(one, range(3)))
            wall = round(time.time() - t0, 1)
            out[label].append({"wall_s": wall, "tasks": res})
            print(f"  [{label}] 墙钟 {wall}s | 各子任务 {[r['cost_s'] for r in res]} "
                  f"| 全成功 {all(r['ok'] for r in res)}", flush=True)
    return out


def bench_overall(runs: int = 2) -> dict:
    """端到端 A/B：同一批真实任务，全关 vs 全开，各跑 `runs` 次。

    这是"整体能快多少"的唯一诚实答案：把两个开关当成一个产品特性，
    看它在真实任务上到底交付了什么 —— 而不是把各段收益加起来。

    同时记录 `model_s`（墙钟 − 工具段）= 模型调用占的那部分。并行只能压缩
    工具段/子任务段，**压不动模型段**；这张表能直接看出"省的时间来自哪"。
    """
    tasks = [
        ("六个大表统计行数", TOOL_TASK),
        ("三个数据集各出小结", DELEGATE_TASK),
    ]
    configs = [
        ("全关", {"PARALLEL": "0", "PARALLEL_DELEGATE": "0"}),
        ("全开", {"PARALLEL": "1", "PARALLEL_MAX": "3", "PARALLEL_DELEGATE": "1"}),
    ]
    out: dict[str, dict[str, list[dict]]] = {}
    for task_name, task in tasks:
        out[task_name] = {}
        for label, env in configs:
            out[task_name][label] = []
            for i in range(runs):
                print(f"  [{task_name} / {label}] 第 {i + 1}/{runs} 次…", flush=True)
                st = run_once(task, env)
                st["model_s"] = round(max(0.0, st["wall_s"] - st["tool_seg_s"]), 1)
                out[task_name][label].append(st)
                print(f"      墙钟 {st['wall_s']}s | 工具段 {st['tool_seg_s']}s | "
                      f"模型≈{st['model_s']}s | 批次 {len(st['batches'])} | "
                      f"步数 {st['steps']} | {st['status']}", flush=True)
    return out


def summarize_overall(res: dict) -> None:
    def med(vals):
        vals = sorted(v for v in vals if v is not None)
        if not vals:
            return 0.0
        n = len(vals)
        return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    print("\n" + "=" * 74)
    print(f"{'任务':22}{'全关':>14}{'全开':>14}{'变化':>14}")
    for task_name, groups in res.items():
        a, b = groups.get("全关") or [], groups.get("全开") or []
        ma, mb = med([x["wall_s"] for x in a]), med([x["wall_s"] for x in b])
        delta = f"{(mb / ma - 1) * 100:+.1f}%" if ma and mb else "—"
        print(f"{task_name:22}{ma:>12.1f}s{mb:>13.1f}s{delta:>14}")
        for label, items in (("全关", a), ("全开", b)):
            if not items:
                continue
            print(f"    {label}：工具段 {med([x['tool_seg_s'] for x in items]):.1f}s | "
                  f"模型≈{med([x['model_s'] for x in items]):.1f}s | "
                  f"批次 {sum(len(x['batches']) for x in items)} | "
                  f"原始 {[x['wall_s'] for x in items]} | 状态 {[x['status'] for x in items]}")


def bench(scenario: str, runs: int) -> dict:
    if scenario == "tools":
        task = TOOL_TASK
        configs = [("并行关", {"PARALLEL": "0"}),
                   ("并行开", {"PARALLEL": "1", "PARALLEL_MAX": "3"})]
    else:
        task = DELEGATE_TASK
        configs = [("子智能体关", {"PARALLEL_DELEGATE": "0"}),
                   ("子智能体开", {"PARALLEL_DELEGATE": "1", "PARALLEL": "1"})]

    out: dict[str, list[dict]] = {}
    for label, env in configs:
        out[label] = []
        for i in range(runs):
            print(f"  [{label}] 第 {i + 1}/{runs} 次…", flush=True)
            stats = run_once(task, env)
            out[label].append(stats)
            print(f"      墙钟 {stats['wall_s']}s | 工具段 {stats['tool_seg_s']}s | "
                  f"批次 {len(stats['batches'])} | 步数 {stats['steps']} | "
                  f"重规划 {stats['replans']} | {stats['status']}", flush=True)
    return out


def summarize(res: dict) -> None:
    labels = list(res)
    if len(labels) != 2:
        return
    a, b = labels
    def avg(items, key):
        # 不同场景的字段不一样（子智能体那档没有 tool_seg_s），统一用 .get
        vals = [x.get(key) for x in items if x.get(key)]
        return sum(vals) / len(vals) if vals else 0.0

    print("\n" + "=" * 66)
    print(f"{'':14}{a:>12}{b:>12}{'变化':>14}")
    rows = [("wall_s", "整轮墙钟", "s")]
    if any(x.get("tool_seg_s") for x in res[a] + res[b]):
        rows.append(("tool_seg_s", "工具段墙钟", "s"))
    for key, name, unit in rows:
        va, vb = avg(res[a], key), avg(res[b], key)
        ratio = (vb / va) if va else 0
        delta = f"{(ratio - 1) * 100:+.1f}%" if va and vb else "—"
        print(f"{name:14}{va:>11.1f}{unit}{vb:>11.1f}{unit}{delta:>14}")
    ba = sum(len(x.get("batches") or []) for x in res[a])
    bb = sum(len(x.get("batches") or []) for x in res[b])
    print(f"{'并行批次':12}{ba:>13}{bb:>12}")
    for label in labels:
        for x in res[label]:
            if x.get("batches"):
                print(f"  {label} 批次：{[len(g) for g in x['batches']]} 步/批  {x['batches']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=["tools", "delegate", "direct", "subagent", "overall"], default="tools")
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--gen", action="store_true", help="先生成测试数据")
    ap.add_argument("--clean", action="store_true", help="跑完清理测试数据")
    ap.add_argument("--json", default="", help="把结果写到指定 json")
    args = ap.parse_args()

    if args.gen:
        print("生成测试数据…")
        gen_data()
    try:
        if args.scenario == "overall":
            res = bench_overall(args.runs)
            summarize_overall(res)
        else:
            res = (bench_direct(args.runs) if args.scenario == "direct"
                   else bench_subagent(args.runs) if args.scenario == "subagent"
                   else bench(args.scenario, args.runs))
            summarize(res)
        if args.json:
            Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
            print(f"\n结果已写入 {args.json}")
    finally:
        if args.clean:
            clean()


if __name__ == "__main__":
    main()
