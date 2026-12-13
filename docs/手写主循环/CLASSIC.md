# 经典主循环（普通版）手写指南

> 状态：已实现并接入 `app/executor_loop.py`，默认架构 `AGENT_ARCH=classic` 走这份。
> 本指南保留为维护与二次重写参考。

> 目标：手写 `app/executor_loop.py`，最终直接替代 `app/executor.py`。
> 默认架构 `AGENT_ARCH=classic` 走的就是这一套；它是用户最常走的路径。

## 文件

| 文件 | 用途 |
|---|---|
| `app/executor.py` | **完整参考实现**（2144 行，`_Run` 29 个方法） |
| `app/executor_loop.py` | **你手写的目标**（已生成，27 个 TODO） |
| `docs/手写主循环/executor_shell.py` | 生产级外壳模板（29 方法 + 6 常量） |
| `docs/手写主循环/check_executor_shell.py` | 外壳与生产对齐检查 |
| `docs/主循环契约.md` | 事件、错误码、9 个执行分支、收尾清单 |
| `app/orchestrator.py` | 另一套架构；不要和经典版混用 |

辅助函数一律从 `app.executor` import，不复制：
`_now` / `memory_for_prompt` / `_sanity_block` / `_fact_line` / `_remember_turn` /
`_diagnose` / `pick_parallel_batch` / `_ensure_network` / `ThinkPump` / `WaitHint`。

## 流程

```text
run_agent(session, task, cfg, registry, sandbox, context, conversation, home_node)
  └─ _Run(...).__init__()
       ├─ 建 runs/<id> / write/<id> / task.txt / meta
       ├─ sandbox.begin_run(...)
       ├─ ToolContext + Planner
       └─ write_meta(status="running")

     execute()
       ├─ _try_resume() 或 _plan_phase()
       ├─ _init_state()
       ├─ _run_steps()
       │    ├─ 串行 / 并行批
       │    ├─ 失败 → replan / 问用户 / 跳过
       │    └─ 每步 _save_resume()
       └─ _finish() / _finish_fallback()
            ├─ plan.json / meta.json
            ├─ _remember_turn(...)
            ├─ artifacts / usage / sanity
            └─ emit run_finished + session.finish()
```

`run_agent`、`execute`、`_finish_fallback` 和 6 个类常量已经按生产填好；
你重点填 27 个 TODO 方法。

## 29 个方法地图

行号是当前 `app/executor.py` 的位置；生产文件变了要先跑对齐检查。

| 方法 | 行 | 作用 |
|---|---:|---|
| `__init__` | 408 | 目录、meta、sandbox、ToolContext、Planner、字段 |
| `_init_state` | 531 | 计数器清零；chat 直接回 |
| `emit` | 595 | 回复捕获 + trace 落盘 + `session.emit` |
| `write_meta` | 609 | 读-合并-写 `meta.json` |
| `new_sub_llm` | 635 | 给并行/子任务新建独立 LLM |
| `_spawn` | 646 | `spawn_task` 子任务 |
| `_plan_tap` | 691 | 规划进度回调 |
| `_compact_context` | 698 | 规划前压缩历史 |
| `_plan_with_checks` | 720 | 跑规划，中途查方向 |
| `_watch_plan` | 771 | 等规划结果并按点巡检 |
| `_check_plan_progress` | 798 | 到点判断有没有方向 |
| `_ask_plan_stall` | 826 | 规划卡住时问用户 |
| `_ask_step_fail` | 868 | 失败后重试/跳过/停 |
| `_kick_title` | 896 | 第一轮起标题 |
| `_plan_phase` | 956 | 规划阶段三条出口 |
| `_save_resume` | 1055 | 每步落断点 |
| `_crashed_run` | 1094 | 找异常中断的 run |
| `_try_resume` | 1128 | 从旧计划继续 |
| `record_step` | 1214 | 一步结果登记四处 |
| `_drop_new_written` | 1249 | 清失败步新写的半成品 |
| `run_batch` | 1268 | 并行跑一批 |
| `_missing_escalate` | 1378 | `MISSING_ARGS` 两段式 |
| `_ask_text` | 1402 | 问用户补字段 |
| `_run_steps` | 1415 | 执行阶段 9 个分支 |
| `_usage_report` | 1726 | 规划/执行用量 |
| `_over_budget` | 1764 | 墙钟/金额闸门 |
| `_finish` | 1783 | 终态、plan/meta、会话、产物、usage、自检 |
| `execute` | 2069 | 生命周期与 finally（已给好） |
| `_finish_fallback` | 2117 | 收尾失败的最小补救（已给好） |

## 手写顺序

1. `__init__`：照 `app/executor.py:408-528`，30 个字段一个都不能少；
   锁、`_redact0`、`sub_ready`、resume 字段最容易漏。
2. `emit` / `write_meta` / `_init_state`：先让事件、meta、状态跑通。
3. `_plan_phase` + `_plan_with_checks`：先串行规划，不加流式巡检也可以。
4. `_run_steps` 串行版：取消、MAX_STEPS、`registry.call`、`record_step`。
5. `record_step` + `_drop_new_written`：三张表（`data_store`/`step_results`/
   `step_artifacts`）和失败半成品清理。
6. `_ask_step_fail` / `_missing_escalate` / `_ask_text`：失败和缺参的交互。
7. `run_batch`：并行批；交互工具不能进批，失败步要 `retry_solo`。
8. `_save_resume` / `_try_resume` / `_crashed_run`：断点续跑。
9. `_finish`：meta/plan/会话/产物/usage/sanity；最后补脱敏和自检。
10. `_usage_report` / `_over_budget`：所有分支都收口后再补。

## 9 个执行分支

严格按 `docs/主循环契约.md` 第 5 节：

1. 已 done 的步骤跳过；
2. 取消 → `cancelled`；
3. `executed - resume_credit >= MAX_STEPS` → `aborted`；
4. 可并行批 → `run_batch()`；失败步改 `retry_solo`；
5. 联网工具未授权 → `_ensure_network`；拒绝 → `aborted`；
6. `registry.call` → 登记三张表 → `step_end`；
7. `TOOL_ERROR` → `failed`，不重规划；
8. `NEED_INPUT` / `MISSING_ARGS` 第二次 → `assistant_reply` + `need_input`；
9. `needs_replan` → `planner.replan`；保留 done 兄弟步；无预算 → 问用户。

## 检查与验收

每写一部分：

```powershell
cd <LAser 仓库>
<LAser 仓库>\.venv\Scripts\python.exe docs\手写主循环\check_executor_shell.py
```

如果 `app/executor_loop.py` 存在，它默认检查 app 那份；也可以显式：

```powershell
<LAser 仓库>\.venv\Scripts\python.exe docs\手写主循环\check_executor_shell.py app\executor_loop.py
```

全部写完后：

```powershell
<LAser 仓库>\.venv\Scripts\python.exe -m compileall -q app
<LAser 仓库>\.venv\Scripts\python.exe -m ruff check app --select F,E9
<LAser 仓库>\.venv\Scripts\python.exe scripts\selftest.py
```

再按下面顺序改 import，验证默认路径：

```text
app/api/runs.py:19
app/cli.py:12
scripts/selftest.py 里所有 `from app.executor import ...`
```

用 `rg -n "from \.executor import|from app\.executor import" app scripts` 找全。

在自测和真实任务通过前，**不要删 `app/executor.py`**；它保留作为回退。
