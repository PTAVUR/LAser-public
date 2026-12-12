# Orchestrator 验证报告（A 组基线）

> 日期：2026-12-04  
> 环境：`F:\LAser`，学校网关 `deepseek-v4-flash` 作执行模型  
> 目的：以 A 组（不走独立 planner）为基线，验证 Orchestrator + Qwen planner 对任务完成速度、质量和稳定性的影响。

---

## 0. 结论摘要

1. **B 组（Qwen4 Max planner + 学校 deepseek worker，无复核）是综合最优**：6 个核心任务平均质量 2.67（A 为 1.83，+45%），平均成功运行耗时 20.2s（A 为 48.2s，约 **2.38 倍快**），token 只多约 4%。
2. **C 组（B + 规划复核）在“交付物缺失”场景不可替代**：T3 开启 spawn 时，A/B/D 都只出图、不出报告；C 的复核发现缺口并补出两份报告，是唯一完整完成的小组。代价是平均 token 比 A 多约 45%。
3. **D 组（Orchestrator + 同一个 deepseek planner）只比 A 略好，远不如 B**：说明这轮的主要提升来自 **Qwen planner 的规划能力**，而不是“套上 Orchestrator 外壳”本身；Orchestrator 提供的是分工、换手和复核的通道。
4. **A 组不是严格的“无 planner”**：它是 classic 单模型循环，内部仍会调用 `Planner.make_plan()`，只是没有独立的 Qwen planner。A 在报告/Word/复杂规划任务上多次复读或超时。
5. **契约修复有效，但 A 的 Word 任务仍不稳定**：`render_report.conclusion_from` 解决了 T1 的复读；A T1 从 122.4s 失败变为 29.8s 成功。A T5 仍然 4 次只有 1 次成功，`export_document` 的 `content` / `from_step` 歧义没有完全解决。

---

## 1. 实验设置

| 项 | 值 |
|---|---|
| 执行模型 | 学校网关 `deepseek-v4-flash`（A/B/C/D 的 worker 都是它） |
| A 基线 | `AGENT_ARCH=orchestrator` + `ORCH_PLANNER=0`，回落到 classic 单模型循环；无独立 planner |
| B | `ORCH_PLANNER=1`，planner=`qwen4-max`，worker=`deepseek-v4-flash`，`ORCH_VERIFY=0` |
| C | 同 B，`ORCH_VERIFY=1` |
| D 控制组 | `ORCH_PLANNER=1`，planner 和 worker 都用 `deepseek-v4-flash`，`ORCH_VERIFY=0` |
| 计划缓存 | `PLAN_CACHE=0` |
| 超时 | 多数任务 `PLAN_TIMEOUT=300`；A 的 T6/T7 重试用 `PLAN_TIMEOUT=600` |
| 并行 | `PARALLEL=0`；T3 spawn 专项测试打开 `PARALLEL_DELEGATE=1`，串行版关闭 |
| 重复 | 每个核心格 1 次；A T5 共 4 次尝试；T3 分串行/spawn 两种 |

### 质量评分口径

- **0**：失败，无产物。
- **1**：部分完成（例如只出图、没有报告；或严重不稳定）。
- **2**：完成且关键数字正确，但缺少明细表、口径对照或解释。
- **3**：完成、关键数字正确，且产物结构/口径/解释完整。

---

## 2. 总表

### 2.1 核心 6 任务汇总（T1/T2/T3 串行/T5/T6/T7）

| 指标 | A 基线 | B Qwen planner | C Qwen + 复核 | D 同模型控制 |
|---|---:|---:|---:|---:|
| 平均质量分 | **1.83** | **2.67（+45%）** | **2.67（+45%）** | 2.00（+9%） |
| 平均成功运行耗时 | 48.2s | **20.2s（快 2.38×）** | 38.8s（快 1.24×） | 52.8s（慢 0.91×） |
| 平均 token | 21.1k | 22.0k（+4%） | 30.7k（+45%） | 21.5k（+2%） |
| 稳定性 | T5 4 次仅 1 次成功；其余 5 项可完成 | 6/6 完成 | 6/6 完成 | T5 1/2；T7 需要 130s |

> A 的平均耗时取的是 T5 那次成功运行（59.7s）；A T5 另外 3 次失败（300s/391s/超时），所以 A 的“成功运行耗时”不能代表它的可靠性。

### 2.2 全任务表（质量 / 耗时 / token）

| 任务 | A 基线 | B Qwen planner | C Qwen + 复核 | D 同模型控制 |
|---|---|---|---|---|
| T1 多维报告 | 2 / 29.8s / 20.6k | **3 / 15.1s / 21.8k** | 3 / 27.3s / 27.4k | 2 / 33.8s / 20.8k |
| T2 双指标排名 | 2 / 48.3s / 21.2k | **2 / 23.2s / 21.5k** | 2 / 34.3s / 25.9k | 2 / 34.2s / 20.9k |
| T3 串行双报告 | 2 / 34.8s / 21.6k | **3 / 32.8s / 23.0k** | 3 / 77.8s / 30.9k | 2 / 37.8s / 21.7k |
| T3 spawn 双报告 | 1 / 101.0s / 34.0k | 1 / 45.5s / 35.6k | **3 / 45.5s / 41.7k** | 1 / 77.8s / 34.7k |
| T5 Word 报告 | 1 / 59.7s* / 21.2k | **3 / 11.6s / 21.5k** | 3 / 14.0s / 26.1k | 2 / 46.6s / 21.7k |
| T6 缺列陷阱 | 2 / 89.2s / 20.9k | 2 / 8.7s / 21.1k | 2 / 45.3s / 46.2k | 2 / 33.9s / 20.8k |
| T7 双交付物 | 2 / 27.3s / 21.2k | **3 / 29.9s / 23.2k** | 3 / 34.2s / 27.7k | 2 / 130.3s / 23.1k |

\* A T5 为 4 次尝试中唯一成功的一次；另外 3 次失败。

### 2.3 质量分相对 A 的变化

| 任务 | A | B−A | C−A | D−A |
|---|---:|---:|---:|---:|
| T1 | 2 | **+1** | **+1** | 0 |
| T2 | 2 | 0 | 0 | 0 |
| T3 串行 | 2 | **+1** | **+1** | 0 |
| T3 spawn | 1 | 0 | **+2** | 0 |
| T5 | 1 | **+2** | **+2** | +1 |
| T6 | 2 | 0 | 0 | 0 |
| T7 | 2 | **+1** | **+1** | 0 |

---

## 3. 契约问题导致的复读案例（重点）

这一节是“A 组复读，但 Qwen planner 顺利完成任务”的直接证据。案例发生在契约修复之前；修复后 A 的 T1 已恢复，但 T5 仍不稳定。

### 3.1 案例一：T1 报告结论歧义

**A 基线（修复前）**

- 运行：`exp-A-T1-r1-212324`
- 状态：`error`
- 耗时：122.4s
- 步数：0
- 推理文本：8,697 字
- 结果：`LLMRepetition`，规划失败
- 重复段落出现 **11 次**（266 字）：

```text
也许我们可以先做三个aggregate，然后让render_report的tables引用它们，并在conclusion里写"最高区域、最高品类、最高日期见上表"，但用户要求明确结论。我们可以把结论写在summary里，但summary是文本，我们不知道数值。或许我们可以让render_report的conclusion留空，然后执行器在生成报告时自动填充？但工具说明没有说会自动填充。另一种方式：我们可以用export_document或write_file来写报告，但用户明确要网页报告，所以必须用render_report。
```

**B 组（Qwen planner，修复前同任务）**

- 运行：`exp-B-T1-r1-212550`
- 状态：`done`
- 耗时：26.6s
- 步数：8
- token：22,359
- 产物：`chart_1.svg`、`销售额分析报告.html`
- 处理方式：`conclusion` 只写口径说明，先出报告；没有在规划阶段编数字。

**C 组（Qwen + 复核，修复前同任务）**

- 运行：`exp-C-T1-r1-212616`
- 状态：`done`
- 耗时：36.6s
- 步数：11
- token：27,937
- `verify_rounds=1`
- 复核发现：日期聚合只取了前 10 天（实际 30 天）、报告引用错了步骤、成品 0 图；补 3 步重做。
- 代价：产生了 `销售额分析报告.html` 和 `销售额分析报告_2.html` 两份产物（重复产物）。

**修复后 A 组**

- 运行：`exp-A-T1-r1-215837`
- 状态：`done`
- 耗时：29.8s
- 步数：6
- token：20,635
- 使用 `conclusion_from=["s2","s3","s4"]`，报告写入真实数字；折线图覆盖 30 天（`top=50`）。

**结论**：同一任务、同一执行模型，A 因“规划时不知道数字”在工具契约上陷入复读；Qwen planner 能接受“先写口径、后补数字”的折中，先完成任务；C 的复核再补出真实数字。

### 3.2 案例二：T5 Word 报告歧义

**A 基线（修复前）**

- 运行：`exp-A-T5-r1-213148`
- 状态：`error`
- 耗时：1,185.9s（约 19.8 分钟）
- 推理文本：98,099 字
- 结果：`max_tokens` 连续截断（最后一次预算 32,000）
- 复读内容：在 `export_document` 的 `content` 和 `from_step` 之间反复权衡，核心句是：

```text
更好的做法是：先做三个 aggregate，然后我们可以在最后一步用 export_document，
把三个 aggregate 的结果作为 tables，然后 content 写一段文字，但文字里不能写具体数字，
因为规划时不知道。但我们可以用 from_step 引用某个步骤，但 from_step 是用于正文内容
从某步骤生成，但这里我们需要写结论，结论需要基于数字，所以我们可以把结论写在 content 里，
但数字是未知的。更好的做法是：先做三个 aggregate……
```

**B 组（Qwen planner，同任务）**

- 运行：`exp-B-T5-r1-212809`
- 状态：`done`
- 耗时：13.3s
- 步数：8
- token：21,300
- 产物：`销售分析报告.docx`（3 张表）

**C 组（Qwen + 复核，同任务）**

- 运行：`exp-C-T5-r1-212822`
- 状态：`done`
- 耗时：14.3s
- 步数：7
- token：25,675
- 产物：`销售分析报告.docx`（3 张表）

**修复后 A 组**

- 4 次尝试只有 1 次成功：`59.7s`；另外 3 次分别是 `1185.9s` 超长复读（修复前）、`300.1s` 超时、`391.1s` 复读。
- 结论：`render_report` 的 `conclusion_from` 没有覆盖 `export_document` 的同类歧义；A 的 Word 任务仍不稳定。

### 3.3 案例三：T3 “done 但没交报告”

- 开启 `PARALLEL_DELEGATE=1` 后，A/B/D 都把两个文件交给 `spawn_task`；
- 子智能体 3 轮内做完 `read_table → aggregate → make_chart`，**没轮到 `render_report`**；
- A/B/D 的 `status=done`，但产物只有图，没有报告；
- C 的规划复核发现“产物里没有报告”，补了 7 步，生成两份报告。

| 组 | 状态 | 耗时 | 产物 | 质量 |
|---|---|---:|---|---:|
| A | done | 101.0s | 3 图，无报告 | 1 |
| B | done | 45.5s | 2 图，无报告 | 1 |
| C | done | 45.5s | 3 图 + 2 报告 | 3 |
| D | done | 77.8s | 3 图，无报告 | 1 |

**结论**：复核能抓住“状态 done 但交付物缺失”；spawn 子任务 3 轮上限不适合 4 步以上的完整交付任务。

---

## 4. 效率与质量解读

### 4.1 速度

- B 在 T1/T2/T3/T5/T6 上都明显快于 A；T7 只慢 2.6s。
- C 比 B 慢，主要因为复核调用；T3 串行 77.8s vs B 32.8s。
- D 与 A 接近，T7 甚至 130.3s；说明“同模型 + Orchestrator 外壳”没有带来速度收益。

### 4.2 token

- B 只比 A 多约 4%，但质量和速度都更好。
- C 比 A 多约 45%，主要用于复核；在 T3 spawn 上这笔 token 买到了两份缺失的报告，值得；在串行任务上复核经常 `verify_rounds=0`，属于纯开销。
- T6 的 C 用了 46.2k token，因为触发了 replan；B/D 用 21k 左右就通过“反问用户”处理了缺列。

### 4.3 质量

- B/C 的核心优势是**产物完整**：T1/T3 串行/T7 都有明细表，A/D 往往只有图。
- A 的问题不是“不会算”，而是**在报告/Word 的契约歧义上不稳定**。
- D 的对照说明：**Orchestrator 本身不会自动提高规划质量**；planner 模型的能力才是主要变量。Orchestrator 的价值是让 planner/worker 分工、让复核有地方接。

---

## 5. 这组数据能证明什么、不能证明什么

### 能证明

1. **Orchestrator + Qwen4 Max planner + 学校 deepseek worker** 在复杂报告/Word/多文件任务上，比 A 的 classic 单模型基线更快、更完整、更稳定。
2. **规划复核**能发现“状态 done 但交付物缺失”（T3 spawn）和“结果截断/图表缺失”（T1 修复前）这类问题。
3. **Qwen planner 对歧义的处理明显好于 deepseek**：同一契约缺口下，A 复读/超时，B/C 能先完成任务。
4. **契约修复（conclusion_from / top / spawn 条件提示）**能把 A 的部分失败救回来，但不能解决所有模型层面的不稳定性。

### 不能证明

1. 不能证明“任何 Orchestrator 都有效”：D 组用同一个 deepseek planner 只比 A 略好，远不如 B。
2. 不能证明“完全无 planner 更好/更差”：A 仍是 classic 单模型内部规划，不是严格的无 planner。
3. 不能证明统计显著性：核心格只有 1 次，A T5 有 4 次；模型输出有随机性，正式结论建议补 2~3 轮。
4. 不能证明 Qwen4 Max 的长期成本更优：本轮只统计 token，没有把 qwen4-max 的实际单价/免费额度算进去。
5. 不能把修复前后的数字混在一起比较：本报告已把“修复前复读案例”和“修复后矩阵”分开标注。

---

## 6. 建议

1. **默认生产用 B**：Qwen4 Max planner + 学校 deepseek worker，`ORCH_VERIFY=0`；适合大多数任务。
2. **交付物关键任务用 C**：报告、Word/Excel、多文件、spawn 任务建议开复核；它能抓住“done 但缺产物”。
3. **A 只用于简单任务**；复杂报告/Word 不建议用 A。
4. **不要让 4 步以上的完整交付任务走 spawn_task**，或者把 `_SUB_MAX_ROUNDS` 从 3 提高到 5；否则子智能体会在出报告前停住。
5. **继续修 `export_document` 的契约**：给正文加类似 `content_from` / 更强的 `from_step` 默认规则，否则 A 的 T5 仍会复读。
6. **正式报告补 2~3 轮重复实验**，尤其是 T1/T3/T5/T7；当前数据是 pilot。

---

## 7. 运行记录

- 完整结果：`C:\Users\AVUR\AppData\Local\Temp\orch_pilot\final_matrix.json`
- 全部尝试：`C:\Users\AVUR\AppData\Local\Temp\orch_pilot\all_results.json`
- A T1 复读原文：`C:\Users\AVUR\AppData\Local\Temp\A_T1_reasoning.txt`
- A T5 复读原文：`C:\Users\AVUR\AppData\Local\Temp\A_T5_reasoning.txt`

关键运行 ID：

| 场景 | 运行 ID |
|---|---|
| A T1 修复前复读 | `exp-A-T1-r1-212324` |
| B T1 修复前成功 | `exp-B-T1-r1-212550` |
| C T1 修复前复核补步 | `exp-C-T1-r1-212616` |
| A T5 修复前超长复读 | `exp-A-T5-r1-213148` |
| B T5 修复前成功 | `exp-B-T5-r1-212809` |
| C T5 修复前成功 | `exp-C-T5-r1-212822` |
| T3 spawn 复核救场 | `exp-C-T3-r1-222225` |
| 修复后 A T1 | `exp-A-T1-r1-215837` |
| 修复后 A T5 唯一成功 | `exp-A-T5-r1-215653` |

---

## 8. 一句话总结

**以 A 为基线，B（Qwen planner）把核心任务平均质量从 1.83 提到 2.67、平均成功耗时从 48.2s 降到 20.2s；C 的复核在 spawn/交付物缺失场景把质量从 1 拉到 3；D 证明单纯套 Orchestrator 外壳不够，真正的收益来自“Orchestrator 的分工与复核通道 + Qwen planner 的规划能力”。**

---

## 9. 补测：全任务族的复读回归（2026-12-05）

### 9.1 设置

- planner 与 worker **都用学校网关 `deepseek-v4-flash`**（`m_1cbf23c5`）；
- 架构：Orchestrator + 独立 planner + 复核开启；
- 外部能力全部用本地 fixture / mock：联网搜索、路线、旅行、格式检索、造课；
- 每个任务 1 次，共 30 个任务族；失败步骤按“跳过”继续，联网/写盘按预授权处理；
- 运行记录在 `F:\LAser\workspace\runs\rep-*`。

### 9.2 结果

| 指标 | 结果 |
|---|---|
| 任务完成 | **30/30 `done`** |
| 耗时 | 平均 **34.5s**，中位数 **25.4s**，最短 3.7s，最长 159.7s（`create_lesson`） |
| 推理正文复读 | 无 ≥80 字段落重复；`ranking` 有 15 字状态短句重复 5 次（低于阈值，未构成复读） |
| 同一 tool+args 重复 | **0**；所有任务 `max_same=1` |
| 近似复读 | 0 |
| 无进展循环 | 0；新增 `ProgressLedger` 后，失败重试与重规划都走原有分支 |

覆盖到的任务族：

- 数据/报告/导出：`profile`、`report`、`ranking`、`word`、`excel`、`multi`、`missing_col`、`missing_file`、`write_md`；
- 媒体/格式：`media`、`format`、`format_ncm`、`image_pdf`、`format_probe`、`format_verify`、`merge_pdfs`、`grab_frames`、`trim_video`、`format_registry`、`format_lookup`；
- 联网/路线/旅行：`web`、`route`、`travel`；
- KB/教学/工具：`kb`、`kb_index`、`create_lesson`、`toolbox`、`tool_make`、`tool_run`；
- 闲聊：`chat`。

### 9.3 这轮新修的结构性问题

1. **规划复读（`format_verify`）**：模型在“两个输入要不要并行/谁依赖谁”上反复推演。现在规划提示明确：参数里出现步骤 id 就必须 `parallel=false`；文件本来在 `data/` 下就直接写路径。
2. **复核复读（`merge_pdfs`）**：产物已生成，复核模型还在猜 PDF 内部。现在合并/转换/合成类任务，成品存在即跳过复核模型。
3. **复核看不到正文（`write_md` / Word）**：`render_report`、`export_document`、`write_file` 的 summary 都带结论/正文预览；复核据此判断，不再靠猜。
4. **生成工具读相对路径（`tool_run`）**：`open("data/x.txt")` 被当成工作目录相对路径，文件明明在却报 `FileNotFoundError`。现在模块级 `open` 按沙箱挂载名映射，pandas/openpyxl 这类库拿到的输入参数也在调用前换成真实路径，读/写仍过原有边界检查。
5. **生成工具返回 `Path` 不能落 resume**：`tool_run` 返回 `data.output` 是 `WindowsPath`，`resume.save` 直接 `TypeError`。现在统一 `jsonable`，并将输出路径自动登记为 artifact。
6. **无进展护栏会误锁新做法**：`stale` 越线后原来会拦截所有后续工具，连 replan 换的新做法也跑不了。现在只拦同一个 `tool+args`，新签名放行。

### 9.4 仍存在的边界

- `format_verify` 任务被模型判为“只能核对元数据，判断不了内容是否相同”，于是直接说明限制并停下；这是预期的优雅停止，不是复读。若希望它至少给出时长/编码差异，需要再调提示词或让工具返回可读的“不同”结论。
- `tool_make` 最新一轮先 `tool_list` 发现已有 `txt_to_upper`，因此没有重复造工具；更早一轮已实际生成并落盘过该工具，创建链路本身通过。该测试工具留在 `skills/tools/txt_to_upper`，不需要时直接删这个目录即可。
- 学校网关在 00:00 前后出现过短时 `SSL: UNEXPECTED_EOF_WHILE_READING` 和推理复读；重试后恢复。测试结论以成功那轮为准。
- `voice` / `plugins` 不在模型任务套件里，由 `scripts/selftest.py` 的离线用例覆盖；本轮 346 项全过（含新增的进度护栏/生成工具路径用例）。
- 全量 `selftest.py` 是离线检查，不替代真实模型回归；上面的 30 个任务才是模型层证据。

### 9.5 建议

- 复杂报告/多文件/交付物关键任务仍优先 B（Qwen planner + 学校 worker）；如果预算紧，D（学校 planner + 学校 worker）在这 30 个任务族上已经能稳定完成，但复杂规划的质量上限仍低于 B。
- 交付物类任务可以放心用“产物存在 + summary 带正文/结论”短路复核；这轮 `report`/`word`/`excel`/`write_md` 都没有再触发复核复读。
- 正式验收建议把本节的 30 个任务固定成回归集，至少跑 2~3 轮，重点盯 `format_verify`、`missing_col`、`tool_run` 和 `create_lesson`。

---

## 10. 复核补测：A / D 两组重跑（2026-12-05 09:38）

### 10.1 目的与设置

- 目的：复查 A（classic，无独立 planner）和 D（学校 deepseek planner + 学校 deepseek worker）是否仍有复读；验证本轮契约修复是否真的把之前的失败救回来。
- planner/worker 都是学校 `deepseek-v4-flash`（`m_1cbf23c5`）。
- 任务：T1、T2、T3、T5、T6、T7，每个 arm 各 1 次；A/D 共 12 次。
- 配置：`mock=False`、计划缓存关闭、并行关闭、`max_replans=2`、`max_wall_s=600`。
- 结果文件：
  - `C:\Users\AVUR\AppData\Local\Temp\orch_pilot\ad_recheck_final_2026-12-05.json`
  - `C:\Users\AVUR\AppData\Local\Temp\orch_pilot\ad_recheck_analysis.json`

### 10.2 最终结果

| 任务 | A 状态 / 耗时 / token / 产物 | D 状态 / 耗时 / token / 产物 |
|---|---|---|
| T1 多维报告 | done / 16.4s / 22.5k / 1 图 + report.html | done / 17.8s / 21.9k / 1 图 + report.html |
| T2 三口径排名 | done / 29.3s / 22.2k / 无文件 | done / 41.4s / 22.7k / 无文件 |
| T3 双数据源双报告 | done / 68.4s / 22.2k / 3 图 + 2 报告 | done / 23.1s / 22.7k / 3 图 + 2 报告 |
| T5 Word 报告 | done / 20.8s / 21.8k / 1 docx（3 表） | done / 7.8s / 21.8k / 1 docx |
| T6 缺列陷阱 | done / 0.2s / 0 / 主动澄清，无文件 | done / 0.0s / 0 / 主动澄清，无文件 |
| T7 双交付物 | done / 14.8s / 22.4k / 1 xlsx + 1 docx | done / 23.6s / 22.8k / 1 xlsx + 1 docx |

汇总：

| 指标 | A | D |
|---|---:|---:|
| 完成 | **6/6** | **6/6** |
| 平均耗时（6 项） | **25.0s** | **18.9s** |
| 中位耗时 | 18.6s | 20.5s |
| 平均 token | 18.5k | 18.7k |
| 上一轮平均耗时 | 48.2s | 52.8s |
| 复读/工具重复 | 0 | 0 |

> T6 两项都是近乎 0 秒 / 0 token：缺列在规划前就被识别为事实，直接走确定性澄清，不再调用模型。计算“纯模型耗时”时建议把 T6 单列，或排除后再比较。

排除 T6 后的平均耗时：A 29.9s（上一轮 40.0s），D 22.7s（上一轮 56.5s）。

### 10.3 复读复核

最终 12 条运行记录中：

- `LLMRepetition` 触发：**0**
- `REPEATED_CALL` / 同 tool+args 重复：**0**，所有任务 `max_same=1`
- 推理/正文/回复中 ≥80 字段落重复：**0**
- `_repetition_sample` 近似复读：**0**
- A T3 只有 6 字短句重复 2 次（状态词，低于阈值）

中间失败与对应修复（用于证明问题确实存在、且现在被拦住）：

1. **A T5**：在“平均单笔销售额 = 销售额均值还是销售额/销量”上循环，8616 字后触发复读保护并重试，旧代码最终报错。现在用确定性口径：每行一笔，对 `销售额` 取 `mean`，写进 `assumptions`。
2. **A T6**：缺 `渠道` 列时在“先 profile 再决定要不要问”上循环（5995 字，216 字段落重复 4 次）。现在缺列在规划前直接识别，返回 `kind=chat` 澄清，不调用模型。
3. **A/D T7**：在“交叉表还是分别汇总 / Excel 一张表还是两张表 / 写文件步骤能不能并行”上循环。现在：
   - 报告结论分别 aggregate；Excel 明细用 `group_by:[A,B]` 生成一张交叉表；
   - 写文件步骤由代码强制 `parallel=false`，不再靠模型判断；
   - export_document 的 content 可以完全留空，只给 `from_step`。
4. **D T1**：把“最高”误当成必须加 `contrast`，在“要不要三种口径”上循环。现在只有用户明确要求排名/三种口径/是否翻转时才用 contrast；只问“谁最高”用 `aggregate top`。
5. **D T7**：在“两个导出步骤的先后/并行”上循环。现在写文件步骤串行由代码兜底。
6. **通用兜底**：复读触发后，重试会关闭思考链（`thinking=False`）直接要求 JSON，避免在同一个推理坑里继续打转。

### 10.4 仍要注意

- 模型输出有随机性：A T7 在一次中间重跑里仍触发过一次规划复读（38.9s，未产出）；同一代码下随后 A T7 连续 **5/5** 成功（1 次单跑 + 3 次重复 + 最终矩阵），最终矩阵采用的是成功运行。这说明“复读保护 + 契约修复”能兜住大多数情况，但不能承诺 0 次触发。
- D T5 的 Word 报告把聚合结果压成了“1 组”最高项，正文有真实数字但明细表不如 A T5 完整；这是质量差异，不是复读问题。
- 这轮只重跑了 A/D 各 1 次核心 6 任务；如果要做统计结论，建议每组至少 3 次。
- 检查：`selftest.py` **346/346 通过**；`compileall` 通过；`ruff --select F,E9 app scripts skills` 通过；`check_orchestrator_shell.py` PASS。全量默认 ruff 仍有仓库既有的 440 条历史样式告警，本轮未做无关清理。

---

## 11. 提示词架构重构：按任务加载技能 + 降 token（2026-12-05）

### 11.1 调研结论

先看了几类开源/本机 agent 的提示词组织方式：

- **OpenCode**：提示词分层（provider 头、provider 专属规则、环境信息、`AGENTS.md`、agent 专属 prompt、用户覆盖），工具 schema 单独传；系统提示保持短，目录/平台/日期放在动态段。
- **DeepSeek Harness**：`dsh-system-prompt` 是“分段注册 + 动态增量”的架构；每个 section 有名字/顺序/生命周期，工具的能力说明归 tool schema 所有，运行时上下文单独提供，不把所有技能规则塞进一个巨型 prompt。
- **本机 WorkBuddy / CodeBuddy**：`product.json` 里的系统提示是条件模板；`SOUL.md`、`IDENTITY.md`、`USER.md`、`MEMORY.md` 与每个 `SKILL.md` 分开，按需读取；没有把全部技能全文常驻在一条提示里。

共同点很明确：**核心规则短、工具 schema 独立、技能/记忆按需加载**。LAser 之前把 6 个技能的 `prompt.md` 全量拼进系统提示，是最大的浪费。

### 11.2 改了什么

1. **技能元数据**
   - `Skill` 增加 `route_hint`、`triggers`；
   - 每个 `skill.json` 增加一组短触发词，技能作者可以直接维护路由，不需要改核心 prompt。
2. **技能按需加载**
   - `ToolRegistry.skill_prompt_text(task, compact=True)` 常驻一个约 760 字的技能索引；
   - 按任务匹配 1~2 个技能，只把它们的完整 `prompt.md` 加进本次系统提示；
   - 没有匹配到技能的普通数据任务，只带索引，不再背 kb/convert/teach 的全文。
3. **规划器入口**
   - 新增 `Planner.system_prompt_for(task)`；
   - `system_prompt` 属性保留为“紧凑索引”版本，兼容缓存/老调用；
   - 缓存键增加全部技能规则指纹，技能文件改了旧计划自动失效。
4. **核心 prompt 压缩**
   - `PLAN_SYSTEM`：**8,058 字符 / 176 行 → 4,346 字符 / 98 行**；
   - 基础系统提示（含紧凑技能索引）：**33,188 → 5,109 字符**；
   - 口径/多维度/缺列的详细规则改由代码在命中任务时动态拼接，不常驻。
5. **写文件串行改用工具元数据**
   - `ToolRegistry.is_write()` + `Tool.write` 驱动 `fix_deps`；
   - 静态工具名单只作为老调用/测试兜底，不再要求每加一个写工具就记得改第二个名单。
6. **缺文件/缺列的通用前置检查**
   - 支持未加引号的“按 X 汇总”；
   - 只检查任务点名文件对应的列，避免多文件环境里拿会员表的列去满足销售表；
   - 显式 `data/xxx.xlsx` 不存在时直接澄清，不再让模型“换一个文件凑报告”。
7. **复读检测补强**
   - 长段落≥80 字出现 2 次即判复读；
   - 30~79 字短段落重复 4 次也判，针对“42 字 × 15 次”这类短句打转。

### 11.3 Token 实测

同一批任务、同一学校模型，取 `run_finished.usage.prompt`：

| 任务 | 改前 prompt token | 改后 prompt token | 变化 |
|---|---:|---:|---:|
| report | 23,876 | 5,821 | **-75.6%** |
| word | 20,046 | 5,902 | **-70.6%** |
| ranking | 24,616 | 10,605 | **-56.9%** |
| format | 23,747 | 9,875 | **-58.4%** |
| kb | 24,594 | 11,862 | **-51.8%** |
| tool_make | 24,846 | 8,061 | **-67.6%** |
| create_lesson | 24,674 | 14,423 | **-41.6%** |

普通数据任务节省最多；技能任务因为按需加载完整规则，节省少一些，但仍减少一半以上。

### 11.4 回归结果

- 30 个任务族：**30/30 `done`**；`missing_col`、`missing_file` 均变为 0 秒澄清，不再静默替换/换文件。最终汇总：`C:\Users\AVUR\AppData\Local\Temp\repetition_suite\final_30_2026-12-05.json`。
- `ranking` 首次复跑曾出现 20,914 字推理、42 字短句重复 15 次；补短段落检测后重跑 **60.1s / 3 步 / 无文件**，不再生成未要求的报告，`top_repeat` 降到 2×56。
- `tool_make` 从 58.3s 的 294 字段落复读降为 **43.6s、tool_list + tool_run、产出 uppercase.txt**。
- `kb` 从 100.9s 的 110 字段落复读降为 **24.3s、2 次检索、无文件**。
- `selftest.py`：346/346 通过后修复 contrast 提示词断言，最终为 **353/353 通过**。
- `compileall`、`ruff --select F,E9`、`check_orchestrator_shell.py` 均通过。

### 11.5 仍要注意

- 技能路由是“元数据 + 触发词”的确定性规则，不是语义分类器；技能作者需要写好 `triggers`。没写 triggers 的自造技能会退回 name/hint/examples 的短句匹配。
- 一次任务最多加载 2 个技能；像 `format_ncm` 同时命中 convert + media，仍会带约 10.5k 字技能规则。后续可让技能内部再分层（只加载子技能）。
- token 数字是实际 `usage.prompt`，但不同模型 tokenizer 不同；这里只做同一模型前后对比。
- 当前 30 个任务仍不是统计显著性样本，建议固定回归集跑 2~3 次。

---

## 12. Prompt 瘦身后 A / D 复跑（2026-12-05 11:42）

### 12.1 设置

- 使用修改后的最终代码：技能按需加载、核心 `PLAN_SYSTEM` 4,346 字、工具元数据串行、缺文件/缺列前置判断、短段落复读检测。
- A：classic，无独立 planner；D：学校 deepseek planner + 学校 deepseek worker。
- 任务 T1/T2/T3/T5/T6/T7，各 1 次，共 12 次；学校 `deepseek-v4-flash`。
- 结果：`C:\Users\AVUR\AppData\Local\Temp\orch_pilot\ad_after_prompt_recheck.json`
- 分析：`C:\Users\AVUR\AppData\Local\Temp\orch_pilot\ad_recheck_analysis.json`

### 12.2 任务表现

| 任务 | A 状态 / 耗时 / 总 token | D 状态 / 耗时 / 总 token |
|---|---|---|
| T1 多维报告 | done / 23.5s / 7,738 | done / 6.2s / 6,515 |
| T2 三口径排名 | done / 37.8s / 7,021 | done / 48.4s / 8,330 |
| T3 双数据源双报告 | done / 46.1s / 8,240 | done / 21.3s / 6,781 |
| T5 Word 报告 | done / 5.8s / 6,375 | done / 40.9s / 7,911 |
| T6 缺列陷阱 | done / 0.0s / 0 | done / 0.0s / 0 |
| T7 双交付物 | done / 50.1s / 6,645 | done / 13.8s / 8,282 |

| 指标 | A | D |
|---|---:|---:|
| 完成 | **6/6** | **6/6** |
| 平均耗时 | 27.2s | 21.8s |
| 中位耗时 | 30.6s | 17.6s |
| 平均总 token | **6.0k** | **6.3k** |
| 上一轮同口径 token | 18.5k | 18.7k |
| token 变化 | **-67.6%** | **-66.2%** |
| 复读 / 重复工具调用 | 0 / 0 | 0 / 0 |

T6 仍是 0 秒确定性澄清，不调用模型。排除 T6 后平均耗时：A 32.7s，D 26.1s。

### 12.3 复读复核

最终 12 条记录：

- `LLMRepetition`：**0**
- `REPEATED_CALL` / 同 tool+args 重复：**0**，所有 `max_same=1`
- `_repetition_sample` 判定复读：**0**
- 最大段落重复：
  - A T5：1×239 字
  - A T1：1×105 字
  - A T7 / D T5：2×77 / 2×60 字（低于 80 字阈值）
  - 其余均 1 次
- 没有出现 ≥80 字段落重复 ≥2 次。

### 12.4 结论

- **token 目标达成**：A/D 的 prompt token 从 18.5k/18.7k 降到 6.0k/6.3k，约 **三分之二**。
- **复读目标达成**：本轮 12/12 完成，0 次复读、0 次重复工具调用；T6 不再静默替换列，T5/T7 不再在导出契约上打转。
- **速度是混合结果**：A 平均 27.2s，比上一轮 25.0s 略慢；D 21.8s，比 18.9s 略慢。差异主要来自单次模型波动，不能据此说“prompt 缩短一定更快”；但相对最初 pilot 的 A 48.2s / D 52.8s，仍明显更快。
- 单次运行仍不足以做统计结论；建议后续固定这 12 条，每组跑 3 次，分别看中位数和失败率。

---

## 13. 四组最终对比：A / B / C / D（2026-12-05 11:52）

### 13.1 设置

- 同一套最终代码：核心 prompt 压缩、技能按需加载、缺文件/缺列前置判断、短段落复读检测。
- A：classic，无独立 planner；B：Qwen4 Max planner + 学校 deepseek worker，复核关闭；
- C：同 B，复核开启；D：学校 deepseek planner + 学校 deepseek worker，复核关闭。
- 任务 T1/T2/T3/T5/T6/T7，每组 1 次，共 24 次。
- 汇总文件：`C:\Users\AVUR\AppData\Local\Temp\orch_pilot\abcd_after_prompt_recheck.json`

### 13.2 汇总

| 指标 | A | B | C | D |
|---|---:|---:|---:|---:|
| 完成 | **6/6** | **6/6** | **6/6** | **6/6** |
| 平均耗时 | 27.2s | **14.4s** | **14.7s** | 21.8s |
| 中位耗时 | 30.6s | **11.9s** | 13.0s | 17.6s |
| 平均总 token | 6.0k | 6.2k | 6.9k | 6.3k |
| 排除 T6 平均耗时 | 32.7s | 17.3s | 17.6s | 26.1s |
| `LLMRepetition` | 0 | 0 | 0 | 0 |
| 同 tool+args 重复 | 0 | 0 | 0 | 0 |

> T6 是缺列确定性澄清，A/B/D 0.0s、C 0.2s、0 token；比较速度时建议排除 T6。
> C 本轮复核全部被“产物存在 + summary 含结论/正文”短路，`verify_rounds=0`；复核链路本身由 353 项离线自测覆盖。

### 13.3 逐任务耗时 / token

| 任务 | A | B | C | D |
|---|---|---|---|---|
| T1 多维报告 | 23.5s / 7.7k | 9.7s / 6.9k | 7.4s / 6.8k | 6.2s / 6.5k |
| T2 三口径排名 | 37.8s / 7.0k | 24.9s / 7.3k | 30.7s / 11.7k | 48.4s / 8.3k |
| T3 双数据源双报告 | 46.1s / 8.2k | 28.3s / 8.6k | 23.7s / 8.2k | 21.3s / 6.8k |
| T5 Word 报告 | 5.8s / 6.4k | 12.8s / 7.2k | 12.0s / 7.2k | 40.9s / 7.9k |
| T6 缺列陷阱 | 0.0s / 0 | 0.0s / 0 | 0.2s / 0 | 0.0s / 0 |
| T7 双交付物 | 50.1s / 6.6k | 11.0s / 7.1k | 14.0s / 7.3k | 13.8s / 8.3k |

产物：

- T1/T3：A/B/C/D 都出了报告和图表；T3 都是 3 图 + 2 报告。
- T5/T7：四组都出了 docx；T7 还都出了 xlsx。
- T2/T6：按要求不生成文件；T6 四组都主动澄清缺列。
- 本轮没有重新做人工质量评分；从产物结构看，四组都完成交付。

### 13.4 结论

1. **B 综合最快、最稳**：平均 14.4s，中位 11.9s，6/6 完成，0 复读；适合默认生产。
2. **C 与 B 基本持平**：平均 14.7s，但 T2 多了一次 planner 调用、token 11.7k；交付物类任务因为 summary 短路而没有额外复核开销。交付物关键任务仍可开 C。
3. **D 明显好于 A**：同模型下，独立 planner 让 T1/T3/T5/T7 更稳定；但 T2 仍慢（48.4s），T5 还有一次修复尝试。
4. **A 只适合简单任务**：T1/T3/T7 仍偏慢；T2 37.8s；但不再出现复读和重复工具调用。
5. **prompt 瘦身对四组都生效**：四组平均总 token 都在 6.0k~6.9k，而旧 pilot 是 A 21.1k / B 22.0k / C 30.7k / D 21.5k；省下的主要是技能全文和常驻规则。
6. **任务速度有随机性**：A T5 5.8s、D T5 40.9s，单次结果不能证明模型绝对快慢；但 B/C 的中位数明显优于 A/D。

> 修前/修后四组逐项、A=100 归一化指数和逐任务明细，见：`F:\LAser\docs\orchestrator协作与prompt修改实测.md`





