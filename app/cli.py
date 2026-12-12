"""命令行入口（内核）。前端只是它的可视化外壳。

    python -m app.cli "分析这批销售数据，出一份报告"
    python -m app.cli --mock "..."      # 强制离线规则模式
"""
from __future__ import annotations

import sys
import time
import uuid

from .config import BASE_DIR, CONFIG, RESOURCE_DIR
from .executor_loop import run_agent
from .runtime import RunSession
from .sandbox import Sandbox
from .skills import build_registry, seed_default_skills


def _fmt_duration(ms) -> str:
    """耗时统一显示成秒 / 分 / 时，命令行和界面同一套口径。"""
    try:
        raw = float(ms)
    except (TypeError, ValueError):
        return ""
    if raw < 0:
        return ""
    sec = raw / 1000
    total = int(round(sec))
    if total < 60:
        return f"{sec:.1f} 秒" if sec < 10 else f"{total} 秒"
    hours = total // 3600
    minutes = (total % 3600) // 60
    seconds = total % 60
    if hours:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    return f"{minutes} 分 {seconds} 秒" if seconds else f"{minutes} 分"


class _NullLoop:
    def call_soon_threadsafe(self, *a, **k):  # noqa: D401
        pass


class CLISession(RunSession):
    def __init__(self, run_id: str, task: str):
        super().__init__(run_id, _NullLoop(), task, CONFIG.mock, CONFIG.model)

    def emit(self, ev: dict) -> None:
        self.history.append(ev)
        t = ev.get("type")
        if t == "run_started":
            print(f"\n[run {self.run_id}] 模式={ev['model']}  工具={len(ev['tools'])} 个")
        elif t == "plan":
            src = {"llm": "大模型规划", "mock": "规则规划", "replan": "重规划"}.get(
                ev.get("source", ""), ev.get("source", "")
            )
            print(f"\n计划（{src}）：{ev['plan']['goal']}")
            for i, s in enumerate(ev["plan"]["steps"], 1):
                # 标了可并行的步骤在这里就能看出来，不然命令行上只能看到"一个接一个"，
                # 分不清是真串行还是并行批次（2026-10-31 多智能体）
                tag = "  〔可与同批并行〕" if s.get("parallel") else ""
                print(f"  {i}. [{s['id']}] {s['title']}  ->  {s['tool']}{tag}")
        elif t == "step_start":
            who = f"  <{ev['agent']}>" if ev.get("agent") else ""
            par = " · 并行" if ev.get("parallel") else ""
            print(f"\n[{ev['index'] + 1}/{ev['total']}] {ev['title']}  ({ev['tool']}){par}{who}")
        elif t == "step_end":
            mark = "OK  " if ev["status"] == "done" else "FAIL"
            print(f"      {mark} {_fmt_duration(ev['duration_ms'])}  {ev['summary']}")
            for w in ev["result"].get("warnings", []):
                print(f"      ! {w}")
            if ev["result"].get("error"):
                print(f"      x {ev['result']['error']}")
        elif t == "notice":
            print(f"  · {ev['message']}")
        elif t == "wait_hint":
            # 带推理的模型写长文要好几分钟。命令行不打这句的话，
            # 终端会安静得像卡死，用户就直接 Ctrl+C 了。
            print(f"  ⏳ {ev.get('text', '')}")
        elif t == "assistant_reply":
            # 收尾结论也是"输出"，命令行不打印的话，跑完只能看到一句"任务完成"
            print(f"\n{ev.get('text', '')}")
        elif t == "replan":
            print(f"  ↻ 重规划：{ev['reason']}（新增 {ev['added']} 步）")
        elif t == "confirm_request":
            if ev.get("kind") == "ask_user":
                print(f"  ? 需要你选择：{ev.get('question', '')}，命令行自动跳过")
                self.answer("deny")
            else:
                print(f"  ? 需要确认覆盖 {ev.get('path')}，命令行自动拒绝")
                self.answer(False)
        elif t == "run_finished":
            # 错误路径的 run_finished 没有 steps/replans/artifacts（规划就失败了），
            # 一律 .get —— 否则"模型出错"会变成"CLI 自己 KeyError 崩掉"，
            # 用户看到的是另一种更莫名其妙的报错（2026-10-31 实测踩到）。
            print(f"\n=== {ev.get('status', '?')} · {_fmt_duration(ev.get('duration_ms', 0))} "
                  f"· {ev.get('steps', 0)} 步 · {ev.get('replans', 0)} 次重规划 ===")
            for a in ev.get("artifacts") or []:
                print(f"  成品: {a['path']}  ({a['bytes']} 字节)")
            if ev.get("message"):
                print(f"  {ev['message']}")


def main() -> int:
    from . import log

    log.install()          # 命令行跑也要落盘：出了异常不能只留在滚动的终端里
    # 和桌面入口一致：首次运行时把内置技能释放到程序旁边
    try:
        seed_default_skills(CONFIG)
    except Exception:  # noqa: BLE001  释放失败不该拦住命令行
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args:
        print(__doc__)
        return 2
    if "--mock" in flags:
        object.__setattr__(CONFIG, "mock", True)

    ok, msg = CONFIG.ready()
    if not ok:
        print(f"[配置问题] {msg}")
        return 1

    task = " ".join(args)
    # 和界面 run 同一套 id，历史/保留策略都能识别；不再产生隐藏的 cli-* 目录。
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    session = CLISession(run_id, task)
    sandbox = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir,
                      own_roots=(BASE_DIR, RESOURCE_DIR))
    # 多机器人（2026-11-22）：与 api/runs.py 同一条分流规则 —— 命令行自测
    # 也得能跑新架构（AGENT_ARCH=orchestrator），否则 README 里的验证命令是假的。
    if getattr(CONFIG, "agent_arch", "classic") == "orchestrator":
        from .orchestrator_loop import run_agent as run_agent_orch

        run_agent_orch(session, task, CONFIG, build_registry(CONFIG), sandbox)
    else:
        run_agent(session, task, CONFIG, build_registry(CONFIG), sandbox)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
