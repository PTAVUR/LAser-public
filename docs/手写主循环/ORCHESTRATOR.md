# 最新架构：Orchestrator 主循环手写指南

> 状态：已实现并接入 `app/orchestrator_loop.py`，`AGENT_ARCH=orchestrator` 走这份。
> 本指南保留为维护与二次重写参考。

> 本文件是这次主循环重写的详细文档；入口和摘要见同目录 `README.md`。
> 两者都只放在 `docs/手写主循环/`，不写进项目根目录 `README.md`。

> 结论：最新架构不是 `app/executor.py` 的经典「规划 → 执行 → 重规划」，
> 而是 `app/orchestrator.py` 的「规划模型 + 执行模型 + 复核」。
> 要完全替代原主循环，必须对齐 41 个方法、事件契约、9 个执行分支和收尾清单。
>
> **现状**：`app/orchestrator.py` 已经是可完全替代的生产实现，
> 在 `.env` 写 `AGENT_ARCH=orchestrator` 就能启用；
> 本目录的 `orchestrator_shell.py` 是让你照着重写一份，不是唯一可用实现。
>
> 经典版（默认 `AGENT_ARCH=classic`）的手写指南见同目录 `CLASSIC.md`，
> 外壳是 `executor_shell.py`。

## 文件

| 文件 | 用途 |
|---|---|
| `app/orchestrator.py` | **完整参考实现**（2166 行，生产代码） |
| `docs/手写主循环/orchestrator_shell.py` | **生产级手写外壳**（41 个方法签名 + 13 个常量 + TODO） |
| `docs/手写主循环/orchestrator_reference.py` | 可运行参考入口，直接导出 `app.orchestrator` |
| `docs/手写主循环/check_orchestrator_shell.py` | 外壳与生产的入口/方法/常量对齐检查 |
| `docs/主循环契约.md` | 事件、错误码、收尾、9 个分支的契约 |
| `app/executor_loop.py` | 经典版手写目标（29 个方法；见 `CLASSIC.md`） |

不要复制 `app/orchestrator.py` 到 docs：复制会漂移。手写时对照它，
`orchestrator_reference.py` 只负责证明入口兼容。

### 为什么“完整参考实现”不放在 docs

- 生产实现只能有一份，否则修 bug 要改两处；
- 外壳本身已经按方法逐个标了生产行号，足以对照手写；
- 真要跑完整实现，`orchestrator_reference.py` 直接导出生产类，
  和 `AGENT_ARCH=orchestrator` 走的是同一份代码。

---

## 0. 每次动手前：先跑对齐检查

```powershell
cd <LAser 仓库>
python docs\手写主循环\check_orchestrator_shell.py

# 已复制到 app/orchestrator_loop.py 后，检查 app 那份：
python docs\手写主循环\check_orchestrator_shell.py app\orchestrator_loop.py
```

不传路径时：`app/orchestrator_loop.py` 存在就检查它，否则检查 docs 外壳。

它会检查：

1. `run_agent` 在 `app/executor.py`、`app/orchestrator.py`、外壳里签名一致，
   且外壳的函数体与生产一致（预检 / `ORCH_PLANNER=0` 回退）；
2. 41 个方法一个不少，参数、返回注解、`@staticmethod` 一致；
3. 13 个类常量名一个不少，且值（尤其两段提示词）与生产一致；
4. `execute` / `_finish_fallback` 的收尾状态机与生产一致，防止改回简化骨架。

生产代码改了签名而外壳没跟上时，这个脚本会直接失败。先修外壳，再填实现；
否则你填完的循环会在接线时（`app/api/runs.py` / `app/cli.py` / `scripts/selftest.py`）
因为参数对不上或收尾不对而炸掉。

---

## 1. 最新架构的流程

```text
run_agent(session, task, cfg, registry, sandbox, context, conversation, home_node)
  └─ Orchestrator(...).__init__()
       ├─ 建 runs/<id> / write/<id> / task.txt / meta
       ├─ sandbox.begin_run(...)
       ├─ ToolContext + Planner（规划模型 = planner_cfg）
       ├─ exec_cfg = worker_cfg or sub_config(cfg)（执行模型 = SUB_* 凭据）
       └─ emit run_started（arch="orchestrator"）

     execute()
       ├─ _try_resume() 或 _plan_phase()
       ├─ _init_state()
       ├─ _run_steps()
       │    ├─ 串行 / 并行批
       │    ├─ 执行模型自救 _exec_self_fix()
       │    ├─ 失败 → replan / 问用户 / 跳过
       │    └─ 每步 _save_resume()
       ├─ _verify_phase()（执行模型跑完，规划模型复核，缺则补步）
       └─ _finish() / _finish_fallback()
            ├─ plan.json / meta.json
            ├─ _remember_turn(...)
            ├─ artifacts / usage / sanity / redaction
            └─ emit run_finished + session.finish()
```

`run_agent()` 本身还负责模型预检和 `ORCH_PLANNER=0` 的回退：
先 `validate_orchestrator(..., probe=False)`，失败抛 `OrchestratorConfigError`；
规划器关闭时直接把执行模型交给 `executor.run_agent()`，不进入本类。
外壳里的 `run_agent` 已按生产代码复制，`check_orchestrator_shell.py` 会比对函数体，
不要把它简化成一行 `Orchestrator(...).execute()`。

核心区别：

- **规划模型**负责“怎么拆、计划对不对、复核有没有缺东西”；
- **执行模型**负责“这一步碰壁了怎么改、并行批、子任务、收尾汇总”；
- 串行步骤仍然直接调工具，不额外调模型；
- 执行失败先自救一次，救不回来再 `planner.replan`；
- 执行完成后规划模型复核，最多补一轮，避免无限循环。

---

## 2. 41 个方法地图

`orchestrator_shell.py` 已按这个顺序留好签名和 TODO；`app/orchestrator.py` 是参考实现。

| 方法 | 参考行 | 作用 |
|---|---:|---|
| `__init__` | 203 | 目录、meta、sandbox、ToolContext、Planner、执行侧配置、字段 |
| `emit` | 334 | 回复捕获 + trace 落盘 + `session.emit` |
| `write_meta` | 344 | 运行一开始写 `running` |
| `new_exec_llm` | 364 | 给执行侧新建独立 LLM 实例 |
| `_snap` | 382 | 当前现场快照 |
| `_usage_snap` | 396 | 取某个 LLM 的 token 用量 |
| `_note_handoff` | 402 | 记录一次模型交接的成本 |
| `_handoff_report` | 426 | 交接成本汇总 |
| `_spawn` | 440 | `spawn_task` 子任务，交给执行模型 |
| `_init_state` | 465 | 计数器清零；chat 直接回 |
| `execute` | 504 | 规划 → 执行 → 复核 → 收尾（`finally`） |
| `_finish_fallback` | 547 | 收尾失败的最小补救 |
| `_compact_context` | 569 | 规划前压缩旧历史 |
| `_kick_title` | 586 | 第一轮生成会话标题 |
| `_plan_with_checks` | 623 | 跑规划，中途检查用户是否改主意 |
| `_plan_tap` | 662 | 规划进度回调 |
| `_watch_plan` | 668 | 等规划结果并按点巡检 |
| `_check_plan_progress` | 691 | 到点判断“有没有方向” |
| `_ask_plan_stall` | 719 | 规划卡住时问用户继续/粗计划/停 |
| `_plan_phase` | 752 | 规划阶段三条出口 |
| `_save_resume` | 835 | 每步落断点 |
| `_crashed_run` | 864 | 找上一轮异常中断的 run |
| `_try_resume` | 892 | 从旧计划继续 |
| `record_step` | 965 | 一步结果登记四处 |
| `run_batch` | 987 | 并行跑一批（执行模型） |
| `_fixable_tools` | 1093 | 自救允许换上的工具 |
| `_fix_candidates` | 1119 | 自救提示词里的候选工具 |
| `_exec_self_fix` | 1155 | 执行模型自救一次 |
| `_missing_escalate` | 1222 | `MISSING_ARGS` 两段式 |
| `_ask_text` | 1240 | 问用户补字段 |
| `_ask_step_fail` | 1252 | 重试 / 跳过 / 停止 |
| `_over_budget` | 1266 | 墙钟 / 金额闸门 |
| `_run_steps` | 1292 | 执行阶段 9 个分支 |
| `_verify_ok_to_run` | 1573 | 复核是否要跑（开关/状态/预算） |
| `_deliverables_satisfied` | 1591 | 交付物已存在且 summary 有结论时，跳过复核模型 |
| `_verify_phase` | 1643 | 规划模型复核，缺则补步 |
| `_verify_user` | 1749 | 复核提示词 |
| `_usage_report` | 1783 | 规划侧/执行侧用量分开算 |
| `_self_checks` | 1865 | 数字自检 + 交付验收 |
| `_sanity_block` | 1892 | 自检结果压成提示词 |
| `_finish` | 1901 | 终态、plan/meta、会话节点、产物、usage、run_finished |

### 2.1 经典 `_Run`（27 个方法）怎么映射过来

你已经读过的经典主循环在 `app/executor.py::_Run`，不是全都没用：

| 经典 `_Run` | Orchestrator | 变化 |
|---|---|---|
| `__init__` / `_init_state` / `emit` / `write_meta` | 同名 | 多了 `exec_cfg`、resume、交接账等字段 |
| `new_sub_llm` | `new_exec_llm` | 改名为“执行模型”，职责不变 |
| `_spawn` | `_spawn` | 子任务固定交给执行模型 |
| `_plan_tap` / `_compact_context` / `_plan_with_checks` / `_watch_plan` / `_check_plan_progress` / `_ask_plan_stall` / `_kick_title` / `_plan_phase` | 同名 | 规划侧保留，规划模型 = 当前主模型 |
| `_save_resume` / `_crashed_run` / `_try_resume` | 同名 | 断点续跑逻辑一致 |
| `record_step` / `_ask_step_fail` / `_missing_escalate` / `_ask_text` / `_over_budget` / `_usage_report` / `_finish` / `execute` / `_finish_fallback` | 同名 | 收尾多了复核结论与双模型用量分账 |
| `run_batch` | `run_batch` | 批内模型改为执行模型，加上产物认领/清理 |
| `_run_steps` | `_run_steps` | 失败先 `_exec_self_fix`，再走错误码分流 |
| — | `_snap` / `_usage_snap` / `_note_handoff` / `_handoff_report` | Orchestrator 新增：现场快照与交接成本 |
| — | `_fixable_tools` / `_fix_candidates` / `_exec_self_fix` | Orchestrator 新增：执行模型自救 |
| — | `_verify_ok_to_run` / `_verify_phase` / `_verify_user` | Orchestrator 新增：规划模型复核 |
| — | `_self_checks` / `_sanity_block` | 从 executor 的收尾逻辑拆出来，便于复核复用 |

所以手写顺序可以沿用经典版的经验，但不要把 `executor.py` 整个复制过来改：
两套架构的差异集中在“执行侧自救 + 规划侧复核 + 双模型用量”。

---

## 3. 手写顺序（不要从 `_run_steps` 开始）

1. **`__init__` + 字段**：照 `app/orchestrator.py:203-332` 抄；
2. **`emit` / `write_meta` / `_init_state`**：先把事件和状态跑通；
3. **`execute`**：外壳已按生产给好 `state_ready` / `crashed` / `_finish_fallback`
   的完整版本；先读它，除非明确要改生命周期，不要重写成简化骨架；
4. **`_plan_phase` + `_plan_with_checks`**：先跑串行规划，不加流式/巡检；
5. **`_run_steps` 串行版**：取消、MAX_STEPS、`_ensure_network`、`registry.call`、`record_step`；
6. **`_exec_self_fix` + `_missing_escalate` + `_ask_step_fail`**：执行侧自救和失败询问；
7. **`run_batch` + `pick_parallel_batch`**：并行批，注意 `retry_solo` 和交互工具不能并行；
8. **`_verify_phase`**：执行完成后规划模型复核；
9. **`_save_resume` / `_try_resume` / `_crashed_run`**：断点续跑；
10. **`_finish`**：meta/plan/会话/产物/usage/sanity；`_finish_fallback` 已给好。

---

## 4. 执行阶段的 9 个分支（`_run_steps`）

按 `docs/主循环契约.md` 第 5 节：

1. 已 done 的步骤跳过（并行批失败时，成功的兄弟步还在后面）；
2. 取消 → `status=cancelled`；
3. `executed - resume_credit >= MAX_STEPS` → `aborted`；
4. 可并行的一批 → `run_batch()`；失败步改 `retry_solo`，`idx=第一个失败`；
5. 联网工具且未授权 → `_ensure_network`；拒绝 → `aborted`；
6. `registry.call` → 登记三张表 → `step_end`；
7. `TOOL_ERROR` → `failed`，不重规划；
8. `NEED_INPUT` / `MISSING_ARGS` 第二次 → `assistant_reply` + `need_input`；
9. `needs_replan` → `planner.replan`；保留已 done 的兄弟步；无预算 → 问用户。

Orchestrator 在 7 之前多一步：

```text
执行失败 → _exec_self_fix(step, result)
  成功 → 继续
  失败 → 再走上面的错误码分支
```

---

## 5. 收尾清单（少一样就出问题）

- [ ] `run_finished` 只发一次；
- [ ] `session.finish()` 在 `finally`；
- [ ] `meta.json` 写终态；
- [ ] `plan.json` 落最终计划；
- [ ] `kind` 在计划出来时更新（chat/task）；
- [ ] `_remember_turn(...)` 记会话节点；
- [ ] `assistant_reply` 在 `emit()` 里统一捕获；
- [ ] artifacts 去重、真实路径、大小、kind；
- [ ] usage 规划侧/执行侧分开；
- [ ] sanity / 脱敏 / 自检都 `try/except`；
- [ ] `except BaseException` 也写 meta + 补 `run_finished`；
- [ ] `sandbox.end_run()`。

---

## 6. 验收标准

### 6.1 静态

```powershell
cd <LAser 仓库>
python -m compileall -q app
python -m ruff check --select F,E9 app
```

### 6.2 自测

```powershell
cd <LAser 仓库>
python scripts\selftest.py
```

`scripts/selftest.py` 里已有 `[6d] 最新架构（Orchestrator）` 一组用例，
覆盖事件、交接触发、复核、budget、方向判断等；完整自测应全量通过（条数以脚本输出为准）。
改完循环必须重跑，不能只跑 `[6d]` 这一组。

### 6.3 最新架构真实运行

```powershell
# .env 里设置：
AGENT_ARCH=orchestrator
ORCH_VERIFY=1

python main.py
```

跑一条真实任务，检查：

- 顶栏模型显示“主模型 → 执行模型”；
- 步骤条与 `plan` 一致；
- 执行失败先自救，再 replan；
- 完成后规划模型复核，缺则补步；
- 点停止得到 `cancelled`；
- `runs/<id>/meta.json` 和 `plan.json` 正常；
- 刷新页面后会话里仍有这一轮。

### 6.4 手写壳替换（不回改生产）

1. 先跑对齐检查，确保外壳跟上生产：

   ```powershell
   python docs\手写主循环\check_orchestrator_shell.py
   ```

2. 把 `orchestrator_shell.py` 填完，另存为 `app/orchestrator_loop.py`；
3. 改所有 orchestrator 入口的 import（**不止一处**）：

   | 文件 | 位置 | 改成 |
   |---|---|---|
   | `app/api/runs.py` | `_run_thread` 的 orchestrator 分支 | `from ..orchestrator_loop import run_agent as run_agent_orch` |
   | `app/cli.py` | `main` 的 orchestrator 分支 | `from .orchestrator_loop import run_agent as run_agent_orch` |
   | `scripts/selftest.py` | 所有直接 import `app.orchestrator` 的地方（当前 6 处） | `from app.orchestrator_loop import ...` |

   `scripts/selftest.py` **不只 `_orchestrator_cases` 顶部一处**：当前还有
   `Orchestrator` 单元测试直接 import 生产类。只改顶部会让这些用例继续测旧实现，
   给你“新循环通过”的假象。用下面的命令把所有点找全：

   ```powershell
   rg -n "from app\.orchestrator|from \.orchestrator|app\.orchestrator" app scripts
   ```

4. 先跑 `python scripts\selftest.py`，再跑真实任务；
5. 通过后保留 `app/orchestrator.py` 作为回退路径，不要删。

不要在未通过自测前同时改 `app/orchestrator.py` 和 `app/api/runs.py`；
出问题时无法判断是手写循环还是接线的问题。

### 6.5 替换验收矩阵

| 项 | 命令 / 操作 | 通过标准 |
|---|---|---|
| 入口签名 | `check_orchestrator_shell.py` | PASS |
| 静态检查 | `python -m compileall -q app` | 退出码 0 |
| Lint | `python -m ruff check --select F,E9 app` | All checks passed |
| 全量自测 | `python scripts\selftest.py` | 全部通过（条数以输出为准） |
| 正常任务 | 真实跑一条读表 → 汇总 → 报告 | 步骤、产物、回复齐全 |
| 失败自救 | 故意传错工具参数 | 先自救；救不回来再 replan |
| 停止 | 运行中点停止 | `cancelled` + 正常 `run_finished` |
| 续跑 | 中途杀进程后重开 | 已完成步骤不重跑 |
| 收尾 | 看 `runs/<id>/meta.json` | 终态、usage、artifacts 正常 |

全部通过，才算“完全替代原主循环”。只跑通 demo 不算。

### 6.6 本轮实测（2026-12-05）

```text
check_orchestrator_shell.py：PASS
  入口签名一致 / 41 个方法签名一致 / 13 个常量名与值一致
  run_agent 的预检与 ORCH_PLANNER=0 回退与生产一致
  execute / _finish_fallback 生命周期骨架与生产一致
python -m compileall -q app：退出码 0
python -m ruff check --select F,E9 app：All checks passed
python scripts\selftest.py：全部通过（条数以输出为准）
```

CLI 真实分流也验证过：

```powershell
$env:AGENT_ARCH='orchestrator'
python -m app.cli "你好" --mock
# trace.jsonl: arch=orchestrator, model=内置规则规划器, sub_model=deepseek-v4-flash
```

这说明 `app/orchestrator.py` 这条最新架构已经能通过现有接线完整替代原主循环；
手写壳要做的，是把同样的行为用自己的代码再实现一遍。

---

## 7. 参考入口

```python
# docs/手写主循环/orchestrator_reference.py
from app.orchestrator import Orchestrator, run_agent
```

运行：

```powershell
cd <LAser 仓库>
python docs\手写主循环\orchestrator_reference.py
```

它只是导出生产实现，不复制 2166 行，避免两份代码漂移。

---

## 8. 十个最容易写错的点

1. **`emit` 不只是转发**：`assistant_reply` 要在这里记进 `answer_text`，
   还要补 `ts_iso`、加锁写 `trace.jsonl`；少了这些，收尾判断和排错都会缺证据。
2. **`_init_state` 要先处理 chat**：`plan.kind == "chat"` 直接回，
   不要进 `_run_steps`；否则会拿空的 `steps` 跑循环。
3. **`_plan_phase` 失败必须返回 `None`**：不要造一个假 `Plan` 让 `execute()`
   继续跑；三条出口（成功 / 取消 / 等用户补信息）都要自己收干净。
4. **`executed` 统计的是工具调用**：`registry.call()` 后无论成败都 +1；
   `_exec_self_fix` 的自救**不**再 +1，否则会提前撞 `MAX_STEPS`。
5. **`done_ids` 只在真正完成时加**：它是并行批次和重规划“保留已完成兄弟步”的依据；
   失败步、等待输入的步都不能进去。
6. **重规划保留 done 兄弟步**：`self.steps[:idx+1] + keep_done + new_steps`，
   不是直接 `self.steps = new_steps`；否则并行批次里已经成功的步骤会被丢掉。
7. **自救只做一次**：`_fix_seen` 按步骤 id 记；同一步一轮内不要反复调执行模型，
   总量还有 `_MAX_SELF_FIX` 兜底。
8. **复核先算预算再调模型**：`_verify_ok_to_run()` 必须在模型调用之前；
   补步是追加，`len(new_steps) > remaining` 时宁可收尾，不要补成 `aborted`。
9. **`_finish` 只发一次 `run_finished`**：`_finished_emitted` 防重；
   `except BaseException` 也要走 `_finish_fallback`，否则前端永远转圈。
10. **收尾必须 `sandbox.end_run()`**：原件保护是在这里关的；
    artifacts 还要用 `sandbox.real()` 校验存在、补大小和 kind。

另外两个提示词常量已经按生产填好：`_TITLE_SYSTEM` 来自 `executor.TITLE_SYSTEM`，
`VERIFY_SYSTEM` 与 `app/orchestrator.py:182` 一致；改文案必须同步，否则 check 会失败。