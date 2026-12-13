# 手写主循环：教学版 + 经典 / Orchestrator 两套生产外壳

> 状态：经典版与 Orchestrator 均已实现并接入 `app/*_loop.py`；
> 本目录保留为维护、验收和二次重写参考。

这个目录不是生产代码，是给你**照着写**的主循环教材。

## 先看最新架构（要完全替代原主循环，看这一组）

- `ORCHESTRATOR.md`：最新架构的流程、41 个方法地图、9 个执行分支、收尾清单、验收标准；
- `orchestrator_shell.py`：**生产级手写外壳**，41 个方法签名 + 13 个常量 + TODO + 生产行号；
  `run_agent` / `execute` / `_finish_fallback` 和两段提示词已按生产复制；
- `orchestrator_reference.py`：完整参考入口，直接导出 `app.orchestrator`，证明入口签名兼容；
- `check_orchestrator_shell.py`：检查入口/方法/常量/常量值/`run_agent` 行为/生命周期六项对齐。

> 最新架构 = `app/orchestrator.py` 的「规划模型 + 执行模型 + 复核」，
> 不是 `app/executor.py` 的经典单模型循环。
> 完整参考实现就是生产文件 `app/orchestrator.py`（2166 行），**不在 docs 里复制**；
> 外壳只复制入口、生命周期骨架和提示词，其余方法逐方法对照手写，避免两份实现漂移。

## 两份都要手写时

产品里有两套主循环，**不是一份代码分叉**：

- **普通/经典（默认）**：`app/executor.py` → 目标 `app/executor_loop.py`
  - 参考：`app/executor.py`（2144 行，`_Run` 29 个方法）
  - 指南：`CLASSIC.md`
  - 外壳：`executor_shell.py`
  - 检查：`check_executor_shell.py`
- **多机器人 Orchestrator**：`app/orchestrator.py` → 目标 `app/orchestrator_loop.py`
  - 参考：`app/orchestrator.py`（2166 行，41 个方法）
  - 指南：`ORCHESTRATOR.md`
  - 外壳：`orchestrator_shell.py`
  - 检查：`check_orchestrator_shell.py`

`AGENT_ARCH=classic` 走经典版，`AGENT_ARCH=orchestrator` 走 Orchestrator。
两份都写时，先写默认的经典版，保证普通用户路径不退化；再写 Orchestrator。

## 再看教学版（理解最小闭环）

- `loop_skeleton.py`：**空白外壳**，方法体全是 `NotImplementedError`，用来手写；
- `loop_plan_execute.py`：版本 A 参考实现，对应经典「规划 → 执行 → 失败重规划」；
- `loop_react.py`：版本 B，包含纯 ReAct 和混合版（Plan + ReAct）；
- `loop_skeleton.py` 不能直接跑；另外两个文件能直接运行，用假模型和假工具演示，不依赖网络、数据库或 API Key。

```powershell
cd <LAser 仓库>\docs\手写主循环
python loop_plan_execute.py
python loop_react.py          # 纯 ReAct
python loop_react.py hybrid   # 混合版：带 Plan steps 的 ReAct
# 手写时先编辑 loop_skeleton.py，不要直接改参考实现

# 最新架构：先对齐外壳，再逐方法填
cd <LAser 仓库>
python docs\手写主循环\check_orchestrator_shell.py
# 复制到 app/orchestrator_loop.py 后，检查 app 那份：
python docs\手写主循环\check_orchestrator_shell.py app\orchestrator_loop.py
python docs\手写主循环\orchestrator_reference.py

# 经典版：同样先生成外壳，再逐方法填
python docs\手写主循环\check_executor_shell.py
python docs\手写主循环\check_executor_shell.py app\executor_loop.py
```

---

## 0. 先看 LAser 现在的主循环

经典入口在 `app/executor.py`（`AGENT_ARCH=classic`，默认）：

```text
run_agent(...)
  └─ _Run(...).execute()
       ├─ plan_phase()      规划：Planner.make_plan()
       ├─ run_steps()       执行：逐步 registry.call()
       │    ├─ exec_step()  单步 + 登记结果
       │    └─ replan()     失败后 Planner.replan()
       └─ finish()          写终态、发 run_finished、session.finish()
```

最新入口在 `app/orchestrator.py`（`AGENT_ARCH=orchestrator`）：

```text
run_agent(...)
  └─ Orchestrator(...).execute()
       ├─ _plan_phase()      规划模型：Planner.make_plan()
       ├─ _run_steps()       执行模型：串行 / 并行 / 自救
       │    └─ _exec_self_fix()  失败先由执行模型改做法
       ├─ _verify_phase()    规划模型：复核结果，缺则补步
       └─ _finish()          写终态、发 run_finished、session.finish()
```

下面的教学版对应经典入口；要完全替代经典循环看 `CLASSIC.md`，
要替代 Orchestrator 看 `ORCHESTRATOR.md`。

关键文件对应关系：

| 教学文件 | 真实文件 | 作用 |
|---|---|---|
| `Step` / `Plan` / `ToolResult` | `app/schemas.py` | 可序列化的数据契约 |
| `DemoPlanner` | `app/planner.py::Planner` | 生成计划和重规划 |
| `ToolRegistry` | `app/registry.py::ToolRegistry` | `call()` 永不抛异常，统一返回 `ToolResult` |
| `ToolContext` | `app/registry.py::ToolContext` | 工具读写数据、产物、取消状态的唯一通道 |
| `RunSession` | `app/runtime.py::RunSession` | SSE 事件、取消、确认 |
| `PlanExecuteLoop` | `app/executor.py::_Run` | 经典规划-执行-重规划主循环 |
| `Orchestrator`（最新） | `app/orchestrator.py::Orchestrator` | 规划模型 + 执行模型 + 复核 |
| 经典手写目标 | `app/executor_loop.py` | 29 方法生产级经典外壳，复制 `executor_shell.py` 后填 |
| 最新手写目标 | `app/orchestrator_loop.py` | 41 方法生产级 Orchestrator 外壳，复制后填 |
| 最新架构手写壳 | `docs/手写主循环/orchestrator_shell.py` | 41 个方法的生产级骨架 |
| 详细契约 | `docs/主循环契约.md` | 事件、错误码、收尾清单 |

> 经典版和 Orchestrator 版各有一份生产级手写壳；`loop_plan_execute.py` /
> `loop_react.py` 才是更小、更偏教学的演示。真正替换生产循环时，以
> `docs/主循环契约.md` 和对应检查器为准。

---

## 1. 版本 A：规划 → 执行 → 重规划

### 1.1 它解决什么问题

一个任务往往不是一次工具调用能完成的：

```text
读表 → 汇总 → 生成报告
```

所以先让规划模型给出 `Plan.steps`，再按顺序执行。
某一步失败时，不是立刻让用户重说，而是带着「已完成步骤 + 失败步骤 + 错误码」
回去让规划模型修计划，这叫 **replan**。

### 1.2 代码骨架（从 `loop_plan_execute.py` 抄）

```python
class PlanExecuteLoop:
    def execute(self):
        self.emit({"type": "run_started", "task": self.task})
        try:
            plan = self.plan_phase()
            if plan.kind == "chat":
                self.emit({"type": "assistant_reply", "text": plan.reply})
                return
            self.steps = plan.steps
            self.run_steps()
        except RunCancelled:
            self.status = "cancelled"
        except Exception as e:
            self.status = "error"
            self.message = str(e)
        finally:
            self.finish()

    def run_steps(self):
        while self.idx < len(self.steps):
            if self.session.cancelled:
                raise RunCancelled()
            step = self.steps[self.idx]
            missing = [d for d in step.depends_on if d not in self.done_ids]
            if missing:
                result = ToolResult(ok=False, error_code="DEPENDENCY_MISSING",
                                    error=str(missing))
            else:
                step.status = "running"
                result = self.exec_step(step)

            # 不是只看 ok：warnings 非空也算不可靠，要重规划。
            if not result.needs_replan:
                step.status = "done"
                self.done_ids.add(step.id)
                self.idx += 1
                continue

            step.status = "failed"
            if result.error_code == "TOOL_ERROR":
                self.status = "error"      # 工具内部 bug，重规划也修不好
                return
            if self.replans >= self.max_replans:
                self.status = "error"
                return

            new_steps, why = self.planner.replan(...)
            self.replans += 1
            self.steps = self.steps[:self.idx] + new_steps
```

### 1.3 手写顺序

打开 `loop_skeleton.py`，按这个顺序把 `NotImplementedError` 换成代码；
不要一上来就写并行和断点续跑：

1. **数据类**：`Step`、`Plan`、`ToolResult`；
2. **上下文**：`ToolContext` 的 `data_store` / `step_results` / `step_artifacts`；
3. **工具注册表**：`register()`、`call()`、`is_network()`；
4. **`execute()` 外壳**：`run_started` → 规划 → chat 分支 → 执行 → `finally finish()`；
5. **`plan_phase()`**：拿到 `Plan`，发 `plan` 事件；
6. **`run_steps()` 串行版**：取消检查、依赖检查、`exec_step()`、成功/失败；
7. **`exec_step()`**：调用工具，登记三张表，发 `step_start/step_end`；
8. **重规划分支**：错误码分流、`max_replans`、替换失败步骤之后的部分；
9. **`finish()`**：只收尾一次，发 `run_finished`，`session.finish()`；
10. **补并行、授权、追问、断点续跑**（真实项目才需要）。

### 1.4 执行循环里每一步在干什么

| 行 | 逻辑 | 为什么不能省 |
|---|---|---|
| `if session.cancelled` | 每步边界检查取消 | 长任务不能等跑完才响应“停止” |
| `if executed >= max_steps` | 硬上限 | 防止模型/重规划无限加步骤 |
| `if step.status == "done"` | 跳过已完成 | 重规划后前缀可能保留 |
| `missing = depends_on - done_ids` | 依赖检查 | 下一步不能读一个还没产出的结果 |
| `result = exec_step(step)` | 调工具 | 统一经过 `registry.call` |
| `not result.needs_replan` | 可信结果 | `ok=True` 且 `warnings=[]` 才能加入 `done_ids` |
| `error_code == TOOL_ERROR` | 工具内部 bug | 重规划也修不好，直接失败 |
| `BAD_ARGS` / `NOT_FOUND` / 依赖缺失 | 模型可修 | 交给 `replan` 或问用户 |
| `replans < max_replans` | 重规划预算 | 防止“失败→重规划→再失败”死循环 |
| `steps = steps[:idx] + new_steps` | 替换失败步骤及之后 | 保留前面已完成的成果 |
| `finally: finish()` | 保证收尾 | 否则前端永远转圈、磁盘留 running |

---

## 2. 版本 B：ReAct 循环（与现在程序不同）

### 2.1 核心区别

版本 A 是 **先计划，后执行**：

```text
Plan(s1, s2, s3) → 执行 s1 → s2 → s3
```

版本 B 是 **边看边决定**：

```text
看任务 → 决定调 read_table → 看结果
       → 决定调 aggregate   → 看结果
       → 决定调 render_report → 看结果
       → 决定直接回答
```

没有 `plan.steps`，只有 `history: list[Observation]`。
模型每一轮都能看到上一步的真实结果，所以可以在中途换工具、换参数、提前结束。

### 2.2 代码骨架（从 `loop_react.py` 抄）

```python
for round_no in range(1, max_steps + 1):
    if session.cancelled:
        raise RunCancelled()

    action = model.next_action(task, history, registry.names())

    if action.final is not None:
        emit({"type": "assistant_reply", "text": action.final})
        return

    if not action.tool:
        raise ValueError("既没有工具，也没有最终回答")

    signature = (action.tool, json.dumps(action.args, sort_keys=True))
    if signature in seen_actions:
        raise RuntimeError("重复动作，停止")
    seen_actions.add(signature)

    observation = act(round_no, action)
    history.append(observation)
```

### 2.3 为什么它不会“复读”

`ReActLoop` 有两道保险：

1. **同一工具 + 同一参数**第二次出现 → 直接报错停止；
2. **`max_steps`** 跑满还没有 `final` → 报错停止。

这比“让模型自己保证不要重复”可靠。
真实 LAser 里对应的是 `NO_STATION` / `NO_ROUTE` 这类明确错误码，加上提示词里的“不要原样重试”。

### 2.4 A 和 B 怎么选

| 维度 | A 计划-执行-重规划 | B ReAct |
|---|---|---|
| 计划 | 先出完整 steps | 每轮只决定下一步 |
| 可预览 | 强 | 弱 |
| 中途换策略 | 要 replan | 下一轮直接换 |
| 并行 | 容易按 depends_on 分批 | 较难，通常串行 |
| 断点续跑 | 步骤状态天然可存 | 要存整个 history |
| 适合 | 数据管道、报告、固定流程 | 调查、排错、开放式任务 |
| 风险 | 计划错了要大改 | 容易绕圈、上下文变长 |

混合版 `ReActPlanLoop` 取中间：保留计划预览和完成度检查，同时允许模型根据观察
改工具/换参数。真实产品常用这种“先粗计划，执行时用 ReAct 微调”的结构；LAser 的
`app/orchestrator.py` 也是“规划模型 + 执行模型”分工的另一种变体。

### 2.5 混合版：Plan + ReAct（`ReActPlanLoop`）

纯 ReAct 没有计划，容易“走到哪算哪”；纯 A 又要求严格按步骤下标走。
混合版把两者拼起来：

```text
先 make_plan() 得到 Plan
  ↓
每轮把 plan 进度交给模型
  ↓
模型选一个 pending 步骤（也可以调计划外工具）
  ↓
执行 → observation → 标记计划步骤状态
  ↓
final 前检查：计划里还有没有未完成项
```

核心代码：

```python
plan = planner.make_plan(task)
steps = {s.id: s for s in plan.steps}

for round_no in range(max_steps):
    action = model.next_action(task, history, tools, plan_view(steps))

    if action.final is not None:
        unfinished = [s for s in steps.values() if s.status != "done"]
        if unfinished and not action.allow_partial:
            # 往 history 里塞一条 PLAN_INCOMPLETE 观察，让模型继续
            continue
        return action.final

    obs = act(round_no, action)       # act 里按 action.step_id 更新状态
    history.append(obs)
```

混合版新增的字段：

| 字段 | 作用 |
|---|---|
| `AgentAction.step_id` | 这次动作对应计划里的哪一步；为空表示计划外动作 |
| `AgentAction.allow_partial` | 计划没做完时是否允许 final；默认 False |
| `plan_view(steps)` | 只给模型 id/title/tool/args/status，不每轮塞完整对象 |
| `_completion_warnings` | final 被计划完成度挡回几次；两次还不改就报错 |
| `_maybe_replan()` | 失败步骤只替换自己，不推翻整个计划 |

运行：

```powershell
python loop_react.py hybrid
```

你会看到事件里同时有：

```text
plan
thought
step_start  (带 plan_step_id)
step_end    (带 plan_step_id)
assistant_reply
run_finished (带 plan 状态)
```

混合版的 4 条纪律：

1. **计划是软约束**：模型可以调计划外的工具，但要在 observation 里留下痕迹；
2. **状态只存一份**：进度看 `Plan.steps[].status`，不要同时在 history 里维护 done/failed；
3. **执行 id 与计划 id 都要能取到数据**：`act()` 同时写
   `ctx.data_store[call_id]` 和 `ctx.data_store[step_id]`，否则计划参数里的
   `source="s1"` 会找不到实际存在 `a1` 下的结果；
4. **final 必须过计划完成度检查**：没做完就继续，或者显式 `allow_partial=True` 并说明哪些没做。

---

## 3. 语法速查（照着写时最容易卡的地方）

### 3.1 `@dataclass`

```python
from dataclasses import dataclass, field

@dataclass
class Step:
    id: str
    args: dict = field(default_factory=dict)
```

- 自动生成 `__init__`；
- `field(default_factory=dict)` 是给**可变默认值**用的；
- 不要写 `args: dict = {}`，所有实例会共享同一个字典。

### 3.2 类型注解

```python
def call(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ...
```

- `dict[str, Any]`：键是字符串，值是任意类型；
- `str | None`：可能是字符串，也可能是 `None`；
- `list[Step]`：Step 列表；
- 类型注解不会在运行时强制检查，但能让编辑器和读者看懂。

### 3.3 `Protocol`

```python
class PlannerLike(Protocol):
    def make_plan(self, task: str) -> Plan: ...
```

- 不要求 `DemoPlanner` 继承它；
- 只要方法签名对得上，就算满足；
- 主循环只依赖接口，方便替换真实 Planner。

### 3.4 `try / except / finally`

```python
try:
    work()
except RunCancelled:
    status = "cancelled"
except Exception as e:
    status = "error"
finally:
    finish()
```

- `finally` 一定会执行，哪怕 `return` 或抛异常；
- 主循环的 `finish()` 必须放在 `finally`，否则前端会卡死；
- `except Exception` 不要吞掉 `KeyboardInterrupt` / `SystemExit`；真实程序里通常捕获 `BaseException` 做最后收尾，再重新抛出。

### 3.5 `for ... else`

```python
for round_no in range(max_steps):
    if done:
        break
else:
    print("跑满上限还没有结束")
```

- `else` 只在循环**没有被 `break`** 时执行；
- ReAct 用它表示“跑满 `max_steps` 还没 final”。

### 3.6 `property`

```python
@property
def needs_replan(self) -> bool:
    return (not self.ok) or bool(self.warnings)
```

- 访问时写 `result.needs_replan`，不用加括号；
- 适合“由字段计算出来、不需要单独存”的值。

### 3.7 `**args`

```python
result = fn(ctx, **args)
```

等价于：

```python
result = fn(ctx, path="sales.csv", title="报告")
```

- 字典的键必须和函数参数名一致；
- 键多了/少了要翻成 `BAD_ARGS`；
- 真实 registry 会先做“参数绑定/校验”，再执行函数体：绑定失败是 `BAD_ARGS`，
  绑定成功后函数体里再抛异常才是 `TOOL_ERROR`。教学代码用
  `inspect.signature(fn).bind(...)` 模拟这一步。

### 3.8 事件字典

事件不是随便打印的字符串，而是前端契约：

```python
{"type": "run_started", "task": ...}
{"type": "plan", "goal": ..., "steps": [...]}
{"type": "step_start", "step_id": ...}
{"type": "step_end", "step_id": ..., "ok": ...}
{"type": "assistant_reply", "text": ...}
{"type": "run_finished", "status": ...}
```

真实程序里这些事件走 `session.emit()`，由 SSE 推给前端。
事件名不要改；漏发 `step_end` 或 `run_finished` 会直接表现为界面卡住。

---

## 4. 真实主循环必须守住的 10 条

1. **`ToolResult.needs_replan == (not ok) or warnings`**；
   `notes` / `summary` 只是信息，不能塞进 `warnings`。
2. **`registry.call` 永不抛异常**；所有错误变成 `error_code`。
3. **`ctx.data_store[step.id] = result.frame`**；否则下一步 `source="s1"` 拿不到表。
4. **`ctx.step_results[step.id] = result`**；否则 `write_file` 引用“上一步结论”会失败。
5. **`ctx.step_artifacts[step.id] = result.artifacts`**；否则报告里没有图。
6. **`finish()` 放 `finally`**；只发一次 `run_finished`，只调一次 `session.finish()`。
7. **每步边界检查取消**；长工具自己也要读 `ctx.cancelled()`。
8. **`max_steps` / `max_replans` 两个闸门都要有**；防止无限循环。
9. **`depends_on` 必须真的检查**；不能假设模型一定按顺序写。
10. **不要直接替换 `app/executor.py`**；先跑 `python scripts/selftest.py`，
    再对照 `docs/主循环契约.md` 的接线方式。

---

## 5. 手写检查清单

写完自己的循环后，逐条打勾：

- [ ] `run_started` 只发一次；
- [ ] `plan` 事件里的 `steps` 是步骤 id 列表；
- [ ] `kind=chat` 不进工具循环；
- [ ] 每个工具调用都有 `step_start` 和 `step_end`；
- [ ] 成功步骤加入 `done_ids`；
- [ ] 失败步骤不会无限重试；
- [ ] 重规划只替换“失败步骤及之后”，保留已完成前缀；
- [ ] `finally` 里一定 `finish()`；
- [ ] 取消时状态是 `cancelled`，不是 `error`；
- [ ] 最后一条事件是 `run_finished`；
- [ ] `session.finish()` 被调用；
- [ ] 用 `python loop_plan_execute.py`、`python loop_react.py`、
      `python loop_react.py hybrid` 都能跑通演示。

---

## 6. 最后一句

手写时**先写数据契约和串行循环**，不要一上来就并行、重规划、断点续跑。
先把「一步能跑通 → 三步能跑通 → 失败能停 → 失败能重规划」这条链走通，
再去补真实项目里的并行、联网授权、确认弹窗和产物登记。

---

## 7. 本轮审查修复记录

这次不是只跑了一遍演示，下面这些问题都修了：

| 问题 | 修复 |
|---|---|
| A 用 `if result.ok`，导致 `warnings` 被当成成功 | 改成 `if not result.needs_replan` |
| A 把 `BAD_ARGS` 当致命错误 | 只有 `TOOL_ERROR` 致命；`BAD_ARGS` / `NOT_FOUND` / 依赖缺失走重规划 |
| A 的规划阶段返回 `None` 时仍可能显示 done | `execute()` 里明确设为 `error` |
| 同一个产物被 call_id 和 plan_step_id 各登记一次，finish 重复输出 | 三处 `finish()` 都用 `dict.fromkeys` 去重 |
| 混合版 step 有 warnings 仍被标 done | 改成 `not result.needs_replan` 才 done |
| 混合版 `Observation` 看不到 warnings | 给 `Observation` 增加 `warnings` 和 `needs_replan` |
| `plan_view()` 把可变 `args` 直接交给模型 | 返回 `dict(s.args)` 副本 |
| 工具函数体里的 `TypeError` 被误判成 `BAD_ARGS` | 先用 `inspect.signature(fn).bind()` 做参数绑定，函数体异常统一 `TOOL_ERROR` |
| 早期 final、重复动作、取消、最大步骤没有测试 | 用临时审查脚本覆盖，全部通过 |

审查覆盖的场景：

```text
A：正常三步、warnings 重规划、BAD_ARGS 重规划、TOOL_ERROR 致命、
    chat、取消、依赖缺失、max_steps
B：正常、重复动作、max_steps、TOOL_ERROR、取消
混合版：正常、提前 final 被计划完成度挡住、allow_partial、产物去重
```

当前结果：

```text
A 正常执行：done / 3 步
纯 ReAct：done / 3 轮
混合版：done / 3 步
全部审查断言：ALL_REVIEW_CHECKS_PASS
```

---

## 8. 2026-12-05 与生产同步

这一轮把“外壳”从只会签名升级成可直接接生产语义：

- `orchestrator_shell.py::run_agent` 按生产复制：模型预检、`OrchestratorConfigError`、
  `ORCH_PLANNER=0` 时转 `executor.run_agent` 的回退都在；
- `execute()` 和 `_finish_fallback()` 按生产复制：`state_ready` / `crashed` /
  `sandbox.end_run()` / `session.finish()` 的异常路径完整；
- `_TITLE_SYSTEM`、`VERIFY_SYSTEM` 已填成生产文案，不再留空；
- `check_orchestrator_shell.py` 增加 `run_agent` 函数体、常量值、生命周期骨架检查，
  当前 6 项全部 PASS；
- 经典版也生成 `executor_shell.py` / `check_executor_shell.py`，`app/executor_loop.py`
  是 29 方法生产级壳（27 个 TODO），6 项检查同样 PASS；
- 文档里的 1803 行 / 40 个方法 / 旧自测条数 / 旧行号全部更新为
  2166 行 / 41 个方法 / 自测全量通过（条数以脚本输出为准）/ 当前行号。

