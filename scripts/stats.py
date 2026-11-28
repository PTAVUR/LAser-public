"""看真实运行的时间都花在哪：规划 / 工具 / 收尾三段，逐轮或汇总。

为什么单独成脚本：这个数字被问过很多次（"并行有多少收益""还能怎么提速"），
每次都在控制台里现写一段 pandas 式的一次性代码，结论各写各的、口径也不一致。
统一到这里，一条命令出表，答辩时也能直接演示。

用法：
    python scripts/stats.py                 # 汇总最近 50 次
    python scripts/stats.py --last 20 --table   # 连每一次的明细一起打
    python scripts/stats.py --only-done     # 只统计成功的

口径（重要）：
    规划 = run_started → plan 事件
    工具 = plan 事件 → 最后一个 step_end（含并行批次的重叠时间，是**墙钟**不是求和）
    收尾 = 最后一个 step_end → run_finished
    墙钟 = run_finished.duration_ms
三段加起来不等于墙钟的部分，是"步骤之间"的开销（重规划、确认等待等）。
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "workspace" / "runs"


def _ts(ev: dict) -> float:
    return datetime.fromisoformat(ev["ts_iso"]).timestamp()


def load(run_dir: Path) -> dict | None:
    trace = run_dir / "trace.jsonl"
    if not trace.is_file():
        return None
    try:
        evs = [json.loads(ln) for ln in trace.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, json.JSONDecodeError):
        return None
    if not evs or evs[0].get("type") != "run_started":
        return None
    plan_ev = next((e for e in evs if e.get("type") == "plan"), None)
    fin = next((e for e in evs if e.get("type") == "run_finished"), None)
    if not plan_ev or not fin:
        return None

    t0 = _ts(evs[0])
    t_plan = _ts(plan_ev) - t0
    ends = [_ts(e) for e in evs if e.get("type") == "step_end"]
    t_tool = (max(ends) - _ts(plan_ev)) if ends else 0.0
    t_end = (min(_ts(fin), max(ends) + 0) if ends else t0)
    total = (fin.get("duration_ms") or 0) / 1000 or (t_end - t0)
    t_sum = max(0.0, total - t_plan - t_tool)

    steps = (plan_ev.get("plan") or {}).get("steps") or []
    batches = [e for e in evs if e.get("type") == "parallel_start"]
    replans = fin.get("replans") or 0
    return {
        "run": run_dir.name,
        "status": fin.get("status"),
        "kind": plan_ev.get("plan", {}).get("kind") or fin.get("kind") or "?",
        "source": plan_ev.get("source") or "?",
        "plan": round(t_plan, 1),
        "tool": round(t_tool, 1),
        "sum": round(t_sum, 1),
        "total": round(total, 1),
        "steps": len(steps),
        "batches": len(batches),
        "replans": replans,
        "artifacts": len(fin.get("artifacts") or []),
    }


def collect(last: int, only_done: bool, include_bench: bool = False) -> list[dict]:
    dirs = sorted((p for p in RUNS.iterdir() if p.is_dir()),
                  key=lambda p: p.stat().st_mtime)
    if not include_bench:
        # 自测和基准脚本造的 run（bench-*）会拉低均值，默认排除
        dirs = [d for d in dirs if not d.name.startswith("bench")]
    rows = [r for r in (load(d) for d in dirs) if r]
    if only_done:
        rows = [r for r in rows if r["status"] == "done"]
    return rows[-last:] if last > 0 else rows


def summarize(rows: list[dict]) -> None:
    n = len(rows)
    if not n:
        print("没有可统计的运行记录")
        return

    def avg(key: str) -> float:
        return sum(r[key] for r in rows) / n

    total_all = sum(r["total"] for r in rows)
    print(f"样本 {n} 次（累计墙钟 {total_all / 60:.0f} 分钟）\n")
    print(f"  {'规划':6}{avg('plan'):7.1f}s  {sum(r['plan'] for r in rows) / total_all * 100:4.0f}%")
    print(f"  {'工具':6}{avg('tool'):7.1f}s  {sum(r['tool'] for r in rows) / total_all * 100:4.0f}%")
    print(f"  {'收尾':6}{avg('sum'):7.1f}s  {sum(r['sum'] for r in rows) / total_all * 100:4.0f}%")
    print(f"  {'墙钟':6}{avg('total'):7.1f}s")
    print()
    print(f"  平均步数 {avg('steps'):.1f} | 并行批次 {sum(r['batches'] for r in rows)} "
          f"| 重规划 {sum(r['replans'] for r in rows)} | 平均成品 {avg('artifacts'):.1f} 个")

    kinds: dict[str, int] = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    print(f"  类型分布 {kinds}")
    fresh = sum(1 for r in rows if r["source"] == "cache")
    print(f"  计划缓存命中 {fresh}/{n}（{fresh / n * 100:.0f}%）")

    slow = sorted(rows, key=lambda r: -r["total"])[:3]
    print("\n  最慢的三次：")
    for r in slow:
        print(f"    {r['run']:22} {r['total']:6.1f}s  规划 {r['plan']:5.1f}s  "
              f"{r['steps']} 步  {r['status']}")


def table(rows: list[dict]) -> None:
    print(f"\n{'run':24}{'类型':6}{'规划':>7}{'工具':>7}{'收尾':>7}{'墙钟':>8}"
          f"{'步':>4}{'批':>4}  状态")
    for r in rows:
        print(f"{r['run']:24}{r['kind']:6}{r['plan']:>7.1f}{r['tool']:>7.1f}"
              f"{r['sum']:>7.1f}{r['total']:>8.1f}{r['steps']:>4}{r['batches']:>4}  {r['status']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="统计真实运行的时间分布")
    ap.add_argument("--last", type=int, default=50, help="最近多少次（0=全部）")
    ap.add_argument("--only-done", action="store_true", help="只统计成功的")
    ap.add_argument("--table", action="store_true", help="打印每一次的明细")
    ap.add_argument("--include-bench", action="store_true", help="连自测/基准造的 run 一起统计")
    args = ap.parse_args()

    rows = collect(args.last, args.only_done, args.include_bench)
    summarize(rows)
    if args.table:
        table(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
