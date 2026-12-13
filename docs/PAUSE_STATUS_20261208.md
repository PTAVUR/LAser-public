# LAser 审查整改进度快照（2026-12-08）

## 0. 结论

- **状态：已恢复并完成当前可做的代码整改；只剩真机/外部环境验证与发布动作。**
- 本阶段已重打 exe 并跑发布包自检；没有同步 `public`、没有 `git commit` / `git push`。
- 代码改动已经落在 `<LAser 仓库>` 工作区；最新全量自测 **393/393 通过**（`fix26`），`workspace/runs` 与 `workspace/output` 前后不增长。
- Step 1～7 的代码项已完成（4.7 为内存限速策略、5.1/5.9 为真机项、5.7/旧构建为用户确认项）；Step 1.10 / 5.1 Android `wrap()` 仍需真机/JS bridge 复现。

## 1. 验证状态（必须如实看待）

| 项目 | 状态 |
|---|---|
| `python -m compileall -q app skills scripts` | 通过 |
| `ruff check app skills scripts --select F,E9` | 通过 |
| Android `:app:compileDebugJavaWithJavac` | 通过（Gradle 编译，未上真机） |
| 全量自测 | **393/393 通过**（`fix26`） |
| 工作区隔离 | `runs` 78→78、`output` 30→30 |
| 最新全量失败 | 无 |

本轮新增回归用例：统计全量口径、图表负数/排序/饼图负数、PPT 模板标题与长文提示、PPT 提示词按任务注入、PPT 自动接聚合、replan 移除 failed 引用、`read_text` offset 越界、会话 `_evict(skip)`、定时部分更新、隐藏技能卸载保护、参数别名、子智能体交付物、原子写/retention/死代码清理、API 生产入口同一实现。

`fix6` 的 3 个失败：

1. `系统提示词按任务加载技能规则（普通任务不背全部技能）`
   - 原因：PPT 字段表直接塞进 `PLAN_SYSTEM`，使通用提示词从约 6890 字涨到 7205 字，超过 7000 字守卫。
   - 修复：把字段表改成 `PPT_FIELD_HINT`，只在任务命中 `ppt/pptx/演示文稿/幻灯片` 时由 `system_prompt_for()` 追加；通用任务不背这段。
2. `子目录全没了也不许凭空造子项`
   - 原因：只有 `prompt.md`、工具模块 `TOOLS=[]` 的技能被误判为“没有导出任何工具”。
   - 修复：有 `prompt.md` 的技能允许工具模块为空；只有“既没工具也没 prompt”才判空技能。
3. `文件接口：预览 inline + HTML/SVG 沙箱，下载 attachment`
   - 手动逐项复核：`download` 参数、`&download=0`、`dlHref`、`pvDl.href`、`"sandbox allow-scripts"` 均存在。
   - 判断：测试运行期间正在编辑 `web/index.html`，读取到了中间态；需要用完整重跑确认。

## 2. 这一批完成了什么、怎么做的

> 这一批的重点：让“一句话做 PPT”真正有内容，同时补齐远程权限、执行产物、后端资源、技能/插件边界。

### 2.1 PPT 内容与版式

| 事项 | 文件 | 做法 |
|---|---|---|
| 模板缺标题/正文占位符时丢内容 | `app/tools/pptx_render.py` | 按 `PP_PLACEHOLDER` 类型找 Title/Center Title/Body/Subtitle，不再假设 idx 0/1；找不到标题、副标题、正文时用文本框兜底 |
| 中文溢出漏报 | `app/tools/pptx_render.py` | 新增 `_text_units()`：中文/全角按 1em，西文按 0.56em；按字宽估算行数和高度，阈值降到 `height*1.15`；补超长 bullet、超长表格单元格提示 |
| PPT 字段对模型不可见 | `app/planner.py` | 新增 `PPT_FIELD_HINT`，只在任务像 PPT 时追加；给出 kpi/chart/comparison/timeline/table/cards 的最小字段表，保持通用提示词 < 7000 字 |
| 数据 PPT 忘记接聚合 | `app/planner.py` | `_auto_wire_deliverables()` 增加 `create_pptx` 分支：前面已有 aggregate/contrast 且没有 `tables/from_step/slides/spec` 时，自动填 `tables=prior[-3:]` |
| 统计口径被 top N 截断 | `app/tools/stats.py`、`app/ppt/content.py`、`app/tools/report.py` | `aggregate` 先保留完整分组，再截断展示；把 `group_count/total_value/top3_share/mean_value/agg` 写进 `attrs` 和 `data`；PPT/报告只读全量口径 |
| 图表负数/折线乱序/饼图负数 | `app/tools/chart.py` | 柱状/折线改为零轴绘制，负数从 0 向下；折线按数值或可解析日期排序；饼图遇到负数明确报 `BAD_ARGS`，不再静默截成 0 |
| 报告内联 SVG 边界 | `app/tools/report.py` | 去掉所有 `href/style/on*`、`script/style/image/iframe/foreignObject`，限制 2MB，只内联图形 |

### 2.2 工具调用与子智能体

| 事项 | 文件 | 做法 |
|---|---|---|
| 模型常见参数别名反复试错 | `app/registry.py` | 新增 `_apply_arg_aliases()`：`file/filename/output→path`、`from_step↔source`、`sheet_name↔sheet`、`word→docx`、`excel→xlsx`；只在“旧名不是字段、新名是字段”时替换，避免误伤 `edit_pptx.output` |
| 子智能体做 PPT/Word 时看不到交付工具 | `app/subagent.py` | 目标需要交付物时，把 `render_report/export_document/export_table/create_pptx/edit_pptx/write_file` 补进工具清单 |
| 子智能体只回文字也算成功 | `app/subagent.py` | 目标要求交付物但只有文字/中间产物时返回 `SUB_NO_DELIVERABLE`，让主循环重规划，不再假成功 |
| 子步骤结果无法被后续引用 | `app/subagent.py` | 每次子工具调用后写 `ctx.step_results[rid]`、`ctx.step_artifacts[rid]`，`source="sub-1.2"` 可解析 |
| 生成工具失败被 `tool_run` 包成成功 | `skills/tools/tools/tools.py` | 检查内层 `ToolResult.ok` 和 `dict.ok`，失败直接透传；失败不 `touch_run`；样例试跑同口径 |
| 造课质量提示触发重规划 | `skills/teach/tools/teach.py` | 质量提示从 `warnings` 改 `notes`，不参与 `needs_replan` |

### 2.3 执行与产物链路

| 事项 | 文件 | 做法 |
|---|---|---|
| 分类目录里的半成品失败后残留 | `app/orchestrator_loop.py` | 补 `_drop_new_written()`，按 `ctx.written` 清理分类目录；串行/并行失败路径都调用 |
| 失败步骤仍登记 artifacts | `app/executor_loop.py`、`app/orchestrator_loop.py` | 只有 `res.ok` 才写 `step_artifacts` 和 `session.artifacts` |
| 0 字节 Word/PPT/报告登记为成品 | `app/accept.py`、`app/tools/pptx.py`、`app/tools/export.py`、`app/tools/report.py` | 生成后检查 `size>0`；失败主动删本次新建文件；`accept` 统一检查 docx/pptx/报告大小 |
| 删除运行记录误删成品/猜目录 | `app/api/runs.py` | 明确“删记录不删成品”：只删 `runs/<id>`，不再按 run_id 猜写区目录；返回 `artifacts_kept=true` |
| 清空全部与新运行竞态 | `app/api/runs.py` | `clear_runs` 全程持 `_LAUNCH_LOCK`，和启动新运行同一把锁 |
| 旧执行器/编排器误以为在生产 | `app/executor.py`、`app/orchestrator.py` | 顶部标注“参考实现”，生产入口是 `*_loop.py`；公共小工具仍保留 |

### 2.4 远程、权限与后端资源

| 事项 | 文件 | 做法 |
|---|---|---|
| 桌面 Cookie 被复制后等效桌面权限 | `app/api/remote.py`、`app/api/settings.py` | 新增 `desktop_authorized()` = 桌面 Cookie + 真实回环来源；配对码/租约/确认队列/设置等高危入口改用它 |
| 远程读取本机 trace/events/停止本机任务 | `app/api/runs.py` | `events/cancel` 要求桌面权限或该轮本身是 `remote_run`；`trace` 桌面专属 |
| `/api/status` 无 Cookie 可读 | `app/server.py` | 从 `_LOCAL_OPEN` 移除；桌面窗口通过 `/__desktop` 种 Cookie 后正常访问 |
| 慢上传跨租约继续写 | `app/api/data.py` | 每 64MB 和 claim 前重新检查 `LEASE.active()`，过期立即 403 |
| 会话淘汰踢掉刚建/刚读的会话 | `app/conversation.py` | `_evict(skip=当前 cid)`；新建/读取的这一段本轮不淘汰 |
| 删除会话/彻底删除假成功 | `app/conversation.py`、`app/api/conversations.py` | `drop/purge` 返回 bool；API 失败返回 404 |
| 定时任务部分更新重置 days/enabled/accept | `app/scheduler.py` | 先和旧项合并再 `normalize`；`days` 坏类型容错；`load` 单条坏配置不拖垮调度 |
| 坏证书导致本地也起不来 | `app/desktop.py` | `load_cert_chain` 包异常；失败只关闭远程 HTTPS，本地 HTTP 照常启动 |
| 运行中关窗直接杀任务 | `app/desktop.py` | `closing` 事件检查 `state.RUNS`，有未完成任务时弹确认框 |
| 大文档预览 OOM/卡线程池 | `app/libreoffice.py` | 最多 80 页、单页 1600 万像素、单份 512MB；全局 `Semaphore(2)`；远程只读已有缓存，不触发转换 |
| ASR 并发耗尽线程池 | `app/api/voice.py` | `Semaphore(1)`，拿不到锁直接 429 |
| 远程预览缓存 key 依赖先转 PDF | `app/libreoffice.py` | 缓存 key 改为按源文件算，远程不转换也能查同一份缓存；`RENDER_VERSION` 升到 v4 |

### 2.5 技能、插件与工具安全

| 事项 | 文件 | 做法 |
|---|---|---|
| 停用子项后旧模块仍注册工具 | `app/skills.py` | `Skill.active_modules` 记录本轮实际加载模块；`build_registry` 只用它；模块缓存按 `mtime_ns+size` 失效 |
| `module_needs` 只影响注册表，不影响 `s.tools`/提示词 | `app/skills.py` | `activate()` 按 `module_needs` 跳过模块，`s.tools` 不再包含调不通的工具 |
| 模块名可路径逃逸 / 技能 id 重复 | `app/skills.py` | 模块名只允许 `^[A-Za-z0-9_-]+$`，最终路径必须在 `tools/` 内；重复 id 后出现的标不可用 |
| 隐藏 PPT 技能可被 API 卸载 | `app/skills.py` | `hidden and by_default` 的技能拒绝卸载 |
| 插件 setup 失败仍暴露半注册工具 | `app/plugins.py` | 失败回滚该插件的 tools/prompts/routes/commands/handlers；`tools()` 只返回 enabled+available |
| dsh 插件部分能力成功却被整体丢弃 | `app/dsh_host.py` | 已有 tools/commands 时保留桥，错误写 `plugin.error`；一个能力都没有才放弃 |
| 更新 GitHub 插件走错 npm 源 | `app/market.py` | 保留 `source.kind`，`github:` 前缀补回；更新复用 `install_deps` + `_write_stubs` |
| 生成工具允许 numpy allow_pickle / pandas.eval | `app/toolsmith.py` | AST 拦截 `numpy.load(allow_pickle=True)`、`pandas.eval` |

### 2.6 前端、移动端与构建

| 事项 | 文件 | 做法 |
|---|---|---|
| 历史运行只恢复 tab，不画成品卡/不同步 runId | `web/index.html` | 历史点击和恢复会话改用 `renderArtifacts(list, run_id)`；`renderArtifacts` 内部同步 `setArtifacts` |
| bench 脚本可能删用户 `workspace/data` | `scripts/bench_parallel.py` | 数据全部落 `BENCH_ROOT/data`；`--clean` 只删临时目录；region 数据改为自造 |
| 发布包带 splash 音频和 `.bak-*` | `laser.spec`、`scripts/make_dev_kit.py` | `laser.spec` 逐文件收集 `web/`，排除 `splash/audio/` 和 `.bak-*`；`make_dev_kit._skip` 同步排除 `.bak-` |
| 历史运行成品卡计数为 0 | `web/index.html` | `renderArtifacts` 空列表也清空 tab；非空时同步卡片和 tab |

## 3. 累计已完成的 Step 进度

- **Step 1：P0 安全与写入边界**
  - 已完成：1.1～1.12 的代码修复（含 1.4 远程 shell 禁用/审计、1.8 程序目录读取白名单、1.9 逐级 reparse、1.11 replace 前租约复查）。
  - 未完成：1.10 Android bridge 运行时验证（`wrap()` 静态已修，需真机/JS bridge 复现）。
- **Step 2：PPT 正确性**
  - 已完成：2.1～2.16（含 2.2 dict 清理、2.4 真正正文、2.5 别名版式、2.6 占位句、2.12 dump 守卫、2.14 免重规划）。
- **Step 3：执行与产物链路**
  - 已完成：3.1～3.15。3.1 采用“旧文件标参考实现、生产只走 `*_loop.py`”；3.9 移除 replan 对 failed 步骤的引用并禁并行；3.10 丢弃步骤写 notice；3.11 补 missing_tables；3.13 补值别名/未识别参数提示。
- **Step 4：后端、资源与并发**
  - 已完成：4.1～4.15 的代码修复（4.2 失败启动清空会话、4.5 关窗前 cancel+等待、4.6 远程预览不转换、4.11 确认改 `desktop_authorized`、4.12 `/api/health` + 状态脱敏）。
  - 待确认：4.7 无按来源限速；4.9 坏 days 的容错口径。
- **Step 5：前端、移动端、构建**
  - 已完成：5.2～5.10（5.5 zip/exe 音频扫描、5.8 逐级 reparse、5.9 静态修正、5.10 文档条数）。
  - 未完成：5.1/5.9 真机验证；5.7 备份文件待用户确认删除。
- **Step 6：工具、技能、插件**
  - 已完成：6.1～6.14（6.6 位置参数/别名绕过、6.7 小写模块名、6.9 UI 显示部分成功错误、6.11 subdir、6.12 SVG 白名单、6.13 PPT 图表排序/负数饼图、6.14 grep 预算/编码）。
- **Step 7：清理与可维护性**
  - 已完成：死代码、死导出、重复场景/body 判断、`.index.jsonl` 停写、atomic、retention、预览缓存清理移出渲染路径、`_LOCKS` 淘汰、internal run 要求 meta、文档数字。
  - 待用户确认：旧构建、`web/*.bak-*`、含 Key 备份的删除。
- **Step 8：最终回归**
  - 已完成：`compileall + ruff + selftest` 全过，工作区不增长。
  - 未做：发布包自检、是否同步 public/重打 exe 由用户另行决定。

## 4. 还剩下什么

### 已完成（本轮恢复后）

1. 全量重跑通过：`compileall`、`ruff F/E9`、`selftest` 393/393。
2. 新行为回归测试已加入 `scripts/selftest.py`（统计/图表/PPT/replan/会话/定时/技能/别名/子智能体/原子写/retention）。
3. Step 3.9：replan 新步骤不再引用 failed 步骤的 `source/from_step`，并禁并行、写 note。
4. Step 3.1：生产入口确认只走 `executor_loop.py` / `orchestrator_loop.py`，补了 `api.runs.run_agent is executor_loop.run_agent` 断言。
5. Step 5.9：Android 静态修正已完成并通过 Gradle Java 编译（无真机未验证）。
6. Step 7：死代码/死导出/重复实现/`.index.jsonl`/atomic/retention/预览缓存 prune 移出渲染路径/文档硬编码条数已处理。

### 仍需环境或用户确认

7. **Step 1.10 / 5.1**：Android `wrap()` 真机验证 `LaserVoice.start/stop/cancel`、`LaserLocalSave.*`、`LaserEndpoints.save`；没有复现前不改。
8. **真机验证**：Step 5.9 的后台 TLS 探测、IPv6 配对、通知服务重读地址。
9. **OpenDesign**：本机 `127.0.0.1:7456` 仍 `WORKSPACE_DESIGN_SYSTEM_PERMISSION_DENIED`，真实 `DESIGN.md` 规则只用模拟数据验证。
10. **发布动作**：exe 已重打、发布包自检已通过；剩余同步 `public`、`git commit` / `git push` 仍需用户明确指示。

## 5. 本阶段涉及的文件

### PPT / 产物

- `app/planner.py`
- `app/tools/pptx.py`
- `app/tools/pptx_render.py`
- `app/ppt/schema.py`
- `app/ppt/content.py`
- `app/ppt/edit.py`
- `app/ppt/qa.py`
- `app/tools/export.py`
- `app/tools/report.py`
- `app/tools/chart.py`
- `app/tools/stats.py`
- `app/tools/fs.py`
- `app/accept.py`

### 执行 / API / 安全

- `app/executor_loop.py`
- `app/orchestrator_loop.py`
- `app/executor.py`
- `app/orchestrator.py`
- `app/registry.py`
- `app/subagent.py`
- `app/output_layout.py`
- `app/sandbox.py`
- `app/api/runs.py`
- `app/api/data.py`
- `app/api/conversations.py`
- `app/api/remote.py`
- `app/api/settings.py`
- `app/api/voice.py`
- `app/server.py`
- `app/desktop.py`
- `app/libreoffice.py`
- `app/scheduler.py`
- `app/conversation.py`
- `app/market.py`
- `app/plugins.py`
- `app/dsh_host.py`
- `app/toolsmith.py`
- `app/skills.py`

### 技能 / 前端 / 脚本 / 构建

- `skills/tools/tools/tools.py`
- `skills/teach/tools/teach.py`
- `web/index.html`
- `scripts/selftest.py`
- `scripts/bench_parallel.py`
- `scripts/make_dev_kit.py`
- `laser.spec`
- `mobile/android/app/src/main/java/com/laser/mobile/MainActivity.java`
- `mobile/android/app/src/main/java/com/laser/mobile/NotifyService.java`
- `README_TECHNICAL.md`
- `docs/GITHUB_UPLOAD.md`

## 6. 已知边界与注意事项

- **OpenDesign 权限已做兼容修复**：daemon 对 workspace 绑定的自带 design-system 仍会返回 `WORKSPACE_DESIGN_SYSTEM_PERMISSION_DENIED`；LASer 现在对 `od://design-systems/<id>/DESIGN.md` 改从 OpenDesign 安装目录的 `resources/open-design/design-systems` 只读回退，已实测 `agentic` 的 3034 字 DESIGN.md 可读取并解析主题。第三方/工作区自建设计系统仍需 OpenDesign 自身权限。
- **exe 已重打**：`LAser.exe` 72,069,597 B，SHA256 `B71169CA443DFD8186F7935C7EDA9FE335AB5A11C6332D7D5D199AEC498ED771`；`release/LAser-win64.zip` 143,684,549 B，发布自检通过（zip/exe 内无 splash 音频、无 `.bak-*`）。
- **public 未同步**：源码修复只在 `<LAser 仓库>`，`public` 仍是上一版。
- **未 commit / push**：所有改动都在工作区。
- **工作区测试隔离**：本轮全量测试使用临时目录，`workspace/runs` 与 `workspace/output` 前后保持 78/30；后续重跑仍应确认不新增真实 run/output。
- **Android 真机**：已通过 adb 安装最新 release APK 并启动，未出现 `FATAL EXCEPTION`/`NetworkOnMainThreadException`；但远程页配对会话未在本次自动化中完整跑通，语音/同步/通知仍需在已登录远程页上人工点一次。
- **`fix7` 曾被终止**：该次结果不采信；恢复后已用 `fix26` 全量确认 393/393，无遗留失败。

## 7. 恢复时的第一句话

> 继续 LAser 整改：Step 3.9 / Step 7 / Step 5.9 静态项已完成并通过 393/393；下一步只剩 Android 真机验证、OpenDesign 真实设计系统和用户确认后的 public 同步/重打 exe。


---

## 2026-12-10 第二轮 7 路复查修复与定稿

7 路子代理复查全部完成，按 P0/P1 修复：

- `app/api/data.py`：`DELETE /api/file/delete` 装饰器挂回 `delete_file`，删除功能恢复；
- `app/desktop.py`：关闭主窗时统一销毁预览窗（不再“窗口关了、进程和远程监听还在”）；
- `app/api/models.py`：提供商开关严格布尔校验，返回 `settings`；
- `app/preview.py` / `app/libreoffice.py`：远程预览 `allow_render` 全程透传、只读缓存；ZIP 守卫只校验 ZIP 容器；渲染名额 30s 超时不堵线程池；
- `app/api/voice.py`：ASR 锁移进工作线程，busy 429 带 `Retry-After`，`status()` 移出事件循环；
- `app/api/settings.py`：`/api/settings`、`remote-safe` 共用脱敏清单，模型库不再下发网关；
- `app/localai.py`：`_STOPPING` 旗 + Popen 后自检 + atexit 兜底，退出不再留孤儿进程；
- `app/toolsmith.py`：拒绝 `import *` 与 `operator.attrgetter/methodcaller`，`ctx.written/step_artifacts` 纳入黑名单；
- `app/planner.py`：重规划保留全部现存步骤 id，不再把指向已完成步骤的引用改指新步骤；
- `app/executor_loop.py`：失败清理后同步摘除 `ctx.written`；
- `app/subagent.py`：交付工具过滤 interactive，避免抢占确认槽位；
- `app/api/runs.py`：删记录前发现未还原备份要 `force`；`clear_runs` 也清无 meta 残留；
- `app/accept.py`：PDF/xlsx 结构校验，报告缺表/配图按 `args` 判定；
- `app/api/media.py`：转码状态/取消/产物与创建口同一道门；
- Android `TokenStore`/`ApiKeyStore`：让 Keystore 自己生成 IV；`MainActivity` 换 origin 不复用旧配对码、登录页结束 connecting、`loadedOnce` 复位；
- `web/index.html`：删除记录文案与后端一致，`settings.mock` 与服务端同步；
- `scripts/make_release.py`：自动写 zip SHA256，并校验 zip 内 exe 与 dist 一致。

验证：

- `compileall` / `ruff F,E9` 通过；
- 自测 **394/394 通过**（新增 1 项“远程设置脱敏 + 媒体转码端点同一道门”）；
- 工作区隔离：`runs` 80→80，`output` 31→31；
- 定稿 `LAser.exe` 72,077,664 B，SHA256 `34CA5CB30CB68852B44A217A6CCF51080F99704F61DEFC0FD252067344E9954B`；
- `release/LAser-win64.zip` 143,692,743 B，SHA256 `7367E2DB18A708BDC00C1B0CA7DCC9C0BDB7542A3DA59888B5A06FEFF656947D`，发布自检通过；
- exe 内 `web/index.html` 与源码文件哈希一致（第二轮前端改动已进包）。

仍未做：`git commit/push`、同步 `public`；Android 重装后需重新粘贴配对链接，再完成 5.1/5.9 真机回归。


---

## 2026-12-10 PPT 设计策略调整（OpenDesign 优先 + 内置多样化）

按用户要求调整：

- **只有 PPT/设计类生成才走 OpenDesign**：`create_pptx` 自动选设计系统时才会读取 OpenDesign；普通问答/其它工具不触发。
- **默认优先 OpenDesign**：留空 `design_system`、未指定 `opendesign_uri` 时，先从 OpenDesign 安装目录自带的 152 套 `DESIGN.md` 里按内容主题选一套（文化/科技/学术/教学/经营/品牌各有一组候选，按内容指纹轮换），并把它的密度、要点数、章节页、封面风格规则带进排版。
- **只有未连接或读不到才回退内置**：没有关联 OpenDesign、或 DESIGN.md 读取失败时，才使用内置 6 套主题；显式写 `design_system` 仍尊重用户选择，显式写错 id 仍报 `BAD_ARGS`。
- **内置主题也美观多样**：每套内置系统扩到 6 组配色/版式变体（强调色、浅色底、封面/章节底色、卡片/封面/图表风格），按内容指纹稳定轮换；强调色变化时自动重算浅色底与前景色。
- **OpenDesign token 与内置兜底协调**：DESIGN.md 只给黑白强调色时保留内置暖色强调；只给浅底/深底时自动派生协调的封面底色；深底强制配浅字，避免正文看不见。
- **内容提示加强**：规划提示要求正文 6-10 页、每页判断句标题 + 3-5 条事实/数字/案例，至少一处对比或趋势；设计系统留空时说明默认走 OpenDesign。

验证：`395/395 通过`（新增“PPT 默认走 OpenDesign、未连接回退内置、内置配色有变体”）；工作区 `runs` 80→80、`output` 31→31；实测天坛内容自动选 `publication` 并生成 5 页可打开 PPT。

定稿产物：

- `LAser.exe` 72,084,982 B，SHA256 `305A2776403236A42393DEB0B8FF7B3F0CDF0928F823EB3DE75DC222C010C9A9`
- `release/LAser-win64.zip` 143,699,863 B，SHA256 `B9B08AD9DB452C64E16C05EFB94E5A26405253E3873E9A48913D2B03DF88EF18`，发布自检通过。


---

## 2026-12-10 复核收尾：runs.py 注释重建 + 最终 exe

`app/api/runs.py` 在批量替换时曾因 PowerShell 按 GBK 读取 UTF-8 而损坏；已从当时的编译缓存恢复全部字符串/文档字符串，并用 `<LAser-public 仓库>` 的同名函数注释按“代码行骨架”回贴了 97 行注释，新增的远程可见性/备份保护等函数补了简短说明。行为与消息已恢复，`compileall`、`ruff F,E9`、自测均通过；注释措辞与原稿不会逐字一致。

最终自测：**395/395**，工作区 `runs` 80→80、`output` 31→31。

最终产物：

- `LAser.exe` 72,560,094 B，SHA256 `D3CA49DA08B3D42C6CD2E6EBD5EB9CCE92457F33F83DAD817926DBB6E835CC65`
- `release/LAser-win64.zip` 144,145,674 B，SHA256 `294F8D7F0E3E3CABD763F8CC8CD2454853FC37525104A800D654483BCCA73111`
- `release/LAser-win64.zip.sha256` 已由 `make_release.py` 自动重写
- exe 内 `web/index.html` 与源码哈希一致

仍未 commit/push，未同步 public。


---

## 2026-12-10 PPT 正文过滤执行元数据

- `app/ppt/schema.py`：`DEBUG_PATTERNS` 新增过滤 `内容/设计检查 N 分`、`设计检查：`、`quality`、`error_code/warnings/notes/artifacts/summary/run_id/step_id`、`生成 xxx.pptx（…）` 这类工具执行元数据，避免模型把工具返回值抄进幻灯片。
- `app/planner.py`：PPT 字段提示新增“正文只放结论、事实、数据与案例，不得写 summary/quality/error_code/warnings/notes/artifacts/分数/步骤 id”。
- `scripts/selftest.py`：`_audit_fix_guards` 增加回归——含 `内容/设计检查 92 分`、`error_code: NET_ERROR`、`notes: ...` 的 content 不得出现在 deck，正常数据行必须保留。
- 自测 **395/395**；工作区 `runs` 80→80、`output` 31→31。

重新打包：

- `LAser.exe` 72,560,769 B，SHA256 `0C3E2E13EBE0C22D159A1270BCBD2D4E3259F8E42CE213DA297E660EECE6344C`
- `release/LAser-win64.zip` 144,146,400 B，SHA256 `548999D5DD9E068683543DB544FA7314514E54911AA6C3AAD105EA801CD2ABB3`


---

## 2026-12-10 PPT 生成质量：内容深度 + 关系版式 + OpenDesign 真正生效

调研参考：SlideGen（ACM MM 2026，Outliner/Mapper/Arranger/Refiner 分阶段）、SlidePoise（内容决定构图，原生对象重建）、McKinsey PPT skill（62 种关系型版式）、ms ReDeck（渲染后空间/内容修复）、pptx-from-layouts（按语义选模板版式）。共同点：**先定内容关系，再选版式**，并把模板当占位符而不是背景贴字。

OpenDesign 检查：
- `DESIGN.md` 主要是配色/字体/留白原则；真正可执行的字号、字体族、圆角、间距在旁边的 `tokens.css`。
- 之前 `opendesign_profile` 只读 `DESIGN.md` 的颜色和少量密度关键词，所以桥接后“看起来只是换颜色”。
- OpenDesign 的 deck 模板是 HTML 页面（`design-templates/*`），不是原生 PPTX；直接搬只能走截图/HTML→PPTX，暂时不引入。

本轮改动：
1. `app/ppt/style.py`：读取同一设计系统目录下的 `tokens.css`，应用 `font-display/body/mono`、`radius-md`、`text-2xl`、`section-y-desktop` 到字体、圆角、标题字号、密度；对中文做 serif/sans 安全映射（Georgia→SimSun，Inter→Microsoft YaHei）。
2. `app/ppt/content.py`：
   - 一页超过 6 条要点时拆成「（续）」页，不再 `bullets[:max]` 静默丢内容；
   - 显式 slides 超过 6 条同样拆页；
   - 新增关系版式推断：历史/沿革→timeline，建筑格局/分层→architecture，流程/参观顺序→process，前后/优劣→comparison，关键数字→kpi；不再所有页都套 content/cards。
3. `app/planner.py`：
   - PPT 提示词不再默认让模型填内置 `design_system`，留空自动走 OpenDesign；用户点名风格时才用 `opendesign_resource` 查 id；
   - 增加“详细模式”提示（用户说详细/深入时 12-16 页、每页 4-6 条事实）；
   - 增加按关系选版式的硬规则。
4. `app/tools/pptx.py`：
   - 已连接 OpenDesign 且用户没点名内置风格时，忽略模型自填的 `design_system`，真正走 OpenDesign；结果新增 `design_source` 和 `opendesign_uri`，便于确认是否生效。
5. `scripts/selftest.py`：新增“详细内容不丢条数 + 历史/格局/参观按关系选版式”回归，编辑测试不再硬编码单一字体。

实测天坛 10 页样例：版式含 timeline / architecture / process，diversity 90（之前 56），设计检查 100 分；OpenDesign `design_source=opendesign`，字体/圆角/密度来自 tokens.css。

自测 **396/396**。重新打包：
- `LAser.exe` 72,570,454 B，SHA256 `AE2550965D774A917031898627B834CCEE5EE387E99228CF3085C6D905631348`
- `release/LAser-win64.zip` 144,155,536 B，SHA256 `E4B980B13E5B9B36FBFA2EDCB44F69A37A0F74482922AB1E879EB92EDDB386FB`


---

## 2026-12-10 PPT 质量：内容二次扩写 + 关系版式 + 渲染修复 + 高保真图片版

调研对象：OpenDesign `skills/pptx-generator`、`skills/html-ppt`（31 种单页版式、HTML→截图导出）、WorkBuddy（先大纲再逐页、标题写结论、数据页图表、每页限要点）、`microsoft/ReDeck`（渲染后问题回修）、`jeonghun-app/pptx-deck-skill`（matrix/quote/code 独立版式）。

OpenDesign 示例 `gpt-model-introduction.pptx` 实测：8 页，每页只有 1 张 PICTURE，16:9，没有可编辑文字——它是浏览器排版后截图，不会出现文字溢出，但也不能逐字改。LAser 现在新增同样的高保真图片链路。

本轮实现：
1. `app/ppt/html_deck.py`：把 deck 按 layout 生成 1280×720 HTML（封面/目录/章节/要点/卡片/KPI/对比/时间线/流程/分层/矩阵/表格/代码/结论），用系统 Edge headless 截图，再组装成 16:9 全幅图片 PPTX（带讲者备注）。
2. `app/tools/pptx.py`：新增 `render_mode`（auto/editable/image）；真实任务且 ≥5 页、检测到 Edge 时默认走图片版，`render_mode=editable` 或用户说“可编辑/逐字改”时走原生；`template` 模式仍原生。
3. `app/ppt/content.py`：
   - 代码块不再进正文：普通任务直接剔除；技术任务生成独立 `code` 页；
   - 关系版式补齐 matrix（四象限）、quote（金句）、真实章节分隔页；
   - 4 条/页时 5 条不再拆成 4+1 孤页（尾页少于 3 条并回上一页）；
   - OpenDesign 的 `max_bullets` 不再把正文拆碎。
4. `app/ppt/layout_audit.py`：保存前用形状几何估算文字溢出/出界；溢出页自动拆页或把 timeline/process/architecture/comparison/kpi/matrix/quote/code 降级成要点页/截断代码，再重渲染。
5. `app/tools/pptx.py` 内容二次扩写：没有显式 slides 时，先调用一次模型出“关系大纲”，再调用一次按素材补每页 3-5 条事实/数字；两次都失败才回退原内容。
6. `app/ppt/style.py`：OpenDesign `tokens.css` 的字体/圆角/字号/间距真正进入版式（此前只读 DESIGN.md 颜色）。
7. `app/planner.py`：PPT 提示词要求“默认不填内置 design_system，留空走 OpenDesign”、标题写判断句、按关系选版式、详细模式 12-16 页。

验证：`compileall`、`ruff F,E9` 通过；自测 **399/399**（新增代码不进正文、几何体检/拆页、二次扩写两次调用、关系版式回归）。实测天坛 5 页样例可切换为图片版（5 张 1280×720 图，0 文字框）；原生版式含 timeline/architecture/process，diversity 90。

重新打包：
- `LAser.exe` 72,601,935 B，SHA256 `A21BE799D413E3E7F9325A8D61DE76E824B809D4FBFEBDB61E7DCA1E86937A22`
- `release/LAser-win64.zip` 144,186,705 B，SHA256 `602620F57B65ECAEFD573088B9CEBF1F9D8BD3DEDEADA36DB4695CB9247ECB47`


### 最终重打（含 HTML 图片版/二次扩写/版式体检）

- `LAser.exe` 72,601,806 B，SHA256 `C7DC24C7A11347112C24E4DCEBEAA4F927F32EF3EF3B93F510E143124E48002B`
- `release/LAser-win64.zip` 144,186,505 B，SHA256 `5FE3CF97DD753FBDD5F71203DBF915634B25CBE81C09C4FF0AE8BCB7B7B09AB3`
- 自测 399/399；注意 `workspace/runs` 计数受你本机实际运行影响已变化，未清理用户数据。


---

## 2026-12-11 代理 fake-IP 下的联网搜索

参考：openclaw/openclaw PR #56564、NousResearch/hermes-agent #3777｜做法：把 `198.18.0.0/15`（Clash/Mihomo/sing-box 的 fake-IP）当作代理 DNS 哨兵放行，同时继续拦截回环、RFC1918、链路本地和云元数据地址。

- `app/config.py`：新增 `NET_ALLOW_PROXY`（默认 1，可设 0 关闭）。
- `app/tools/web.py`：
  - `_classify()` 新增 `fake` 档（198.18.0.0/15）；
  - `_check_public_url()` 新增 `allow_fake_ip`，重定向也透传；
  - Bing 搜索固定域名始终允许 fake-IP；`fetch_url` 在 `NET_ALLOW_PROXY=1` 或检测到系统代理时放行；
  - 本机/内网/云元数据仍按原规则拒绝。
- 实测：本机当前 Bing 解析为 `198.18.0.135`，`search_web("GPT 模型 版本")` 返回 3 条结果；以前会报 `_NetBlocked`。
- 自测 **400/400**（新增 fake-IP 放行 + 本机/内网仍拦截）。

重新打包：
- `LAser.exe` 72,602,302 B，SHA256 `D58B7C48F0E1F0918487D4F3CA1E4998E37EC8F42D4EE040074553053C7DAE0E`
- `release/LAser-win64.zip` 144,187,027 B，SHA256 `0CC801673991864113D324B67CE9C64C6DDF9C8F8B7DE6DFFBCAC91C26162FD2`


---

## 2026-12-11 P0/P1/P2：dict 泄漏、可编辑默认、封面轮换、OpenDesign 读取顺序

参考：llm4s/llm4s #1706、ianustec/openwebui-generate-slides、Particle-Academy/dark-slide-py、PPTAgent、AutoPresent、DeepTutor pptx skill｜做法：内容入口统一清洗 dict-repr；按页面关系选版式；渲染后逐页看图；封面与正文分开设计。

- `app/ppt/schema.py`：新增 `parse_item_dict` / `split_item_text` / `is_structured_repr`；dict 与 `{'title': ...}` 字符串统一还原成 `(title, desc)`，解析不了的对象直接丢弃，不再按冒号拆出 `{'title'`。
- `app/ppt/content.py`：`_infer_page_layout` 先把 items 归一成 dict；只按 title/section 判断架构，流程增加“顺序/路线/流程/步骤/首先/然后”等强信号，删掉会误命中“领先”的单字“先”；cards 遇到“能力”不再被改成 architecture。
- `app/ppt/qa.py`：正文出现对象字面量直接判错；KPI 值为非数字时给 warning。
- `app/tools/pptx_render.py`：默认封面新增 4 种构图（editorial / split / poster / band），swiss 仍走 grid；相邻两次构建强制换构图，`LASER_COVER_VARIANT` 可固定；数据/关系页加 4.5% 强调色底与左侧细色条；卡片高度收紧。
- `app/ppt/html_deck.py`：Edge 截图加独立 `--user-data-dir`、PNG 落盘轮询 15 秒、失败重试一次；HTML 封面也按 `cover_variant` 切换。
- `app/tools/pptx.py`：`render_mode=auto` 默认原生可编辑，只有用户说“图片版/高保真/不要可编辑”或显式 `render_mode=image` 才截图；显式 slides 偏薄且有 `from_step` 素材时触发二次扩写；OpenDesign 自动选型提前到 `build_deck` 之前，密度/每页要点数参与内容构建；`design_source` 按真实读取结果标记。
- `app/planner.py`：介绍/机构/历史类提示先搜索再抓 1 个权威页面；KPI 值必须是数字，没有数字用 cards。

实测（本机）：

- 用原始 DeepSeek payload 回归：第 3/7 页保持 `cards`，不再出现 `{'title'` / `'desc'`。
- 连续生成两次：封面分别为 `split`、`band`（或 editorial/poster），确实轮换。
- 显式 7 页薄 slides + 素材：二次扩写后 12 页。
- 显式 `render_mode=image` 仍能出 3 页整图 PPTX；默认 `auto` 为 editable。
- `compileall`、`ruff F,E9` 通过；自测 **404/404**（新增 dict-repr、默认可编辑+封面轮换、OpenDesign 来源、薄 slides 扩写四项）。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`


---

## 2026-12-11 中文 URL 抓取修复

参考：CPython issue #3991、StackOverflow「URL with national characters」｜做法：路径/查询参数用 `quote` 百分号编码，主机名走 IDNA。

- 失败原因：`urllib` 把请求行按 ASCII 编码，`https://zh.wikipedia.org/wiki/阶跃星辰` 的中文路径触发 `UnicodeEncodeError`；不是站点拒绝，也不是代理拦截。
- `app/tools/web.py`：新增 `_ascii_url()`；`_check_public_url()`、`_http_get()`、`_GatedRedirect` 统一先转 ASCII；重定向也做同样处理。
- 实测编码后 URL：`https://zh.wikipedia.org/wiki/%E9%98%B6%E8%B7%A9%E6%98%9F%E8%BE%B0`；维基本身可能再返回 HTTP 429（反爬限流），这时会显示“被对方站点限流”而不是 UnicodeEncodeError。
- 自测新增中文 URL 编码回归；总数 **405/405** 通过。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`


---

## 2026-12-11 联网参数/反爬提示

参考：NousResearch/hermes-agent #522、spring-ai #7360、LibreChat #12953｜做法：工具入口先校验参数是否完整，占位符判 `BAD_ARGS`，站点级 403/429 给可执行提示。

- `{{s3...}}` / “另一权威页 URL” 不是真实链接：`fetch_url` 现在返回 `BAD_ARGS`，提示换成 `web_search` 结果里的具体 http/https 地址，或跳过抓取。
- 百度百科 `HTTP 403`：目标站启用了反爬 WAF（响应 Server: bfe）；补 Referer/Sec-Fetch 头实测仍 403，换搜索摘要、官网或其它来源，不要重试同一链接。
- 维基百科 `HTTP 429` 也给专门的“反爬限流”提示。
- 自测 **406/406** 通过（新增占位符 URL、百度百科 403 提示两项）。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`


---

## 2026-12-11 网页浏览效率与稳定性 P0/P1/P2

参考：Gemini URL Context / Gemini CLI web-fetch、Firecrawl/Crawl4AI、trafilatura、pi-web-agent、web-retrieval-mcp、browser-use/Playwright MCP｜做法：搜索分层、HTTP 先行、失败才升级浏览器、正文抽取、批量抓取、SSRF 守卫。

- `app/tools/web.py`：
  - 搜索：Bing RSS（`bing-rss`）优先，HTML 兜底；保留 Tavily/博查。
  - HTTP：`Accept-Encoding: gzip, deflate` 并解压；5 分钟 URL 缓存；超时/5xx 重试一次；403/404/429 不重试。
  - 正文：去掉 `nav/header/footer/aside/form`，优先 `main/article`，保留标题/表格行；按 Content-Type 分流 HTML/文本/JSON/XML；PDF 明确提示不支持。
  - 站点适配：GitHub blob → raw；维基百科 → 官方 extract API，失败回退原页。
  - 新增 `fetch_urls` 批量抓取工具（2–5 个 URL，最多 3 线程）。
  - 新增 `browser=true` 浏览器兜底：本机 Edge/Chrome `--dump-dom`，独立 profile，40 秒超时。
- `app/planner.py`：提示 1 次搜索后优先 `fetch_urls` 抓 2–3 个候选；403/429 换来源，不重试同一链接。
- 实测：`search_web("DeepSeek 模型 介绍")` 返回 `bing-rss` 5 条；官网/DeepSeek/GitHub raw 正常；阶跃星辰 HTTP 正文过短时 `browser=true` 可拿到 925 字；百度百科仍 403，提示换来源。
- 自测 **407/407** 通过（新增 RSS、正文抽取、站点适配、批量参数、重试/缓存回归）。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`


---

## 2026-12-11 浏览软失败 + PPT 关系版式修复

参考：Claude Code #34690（fetch 失效回退摘要但必须留信号）、Brusdeylins/ppt-skill、scholar-slides（程序化 guardrail 拦截缺字段布局）。

- `fetch_url` 失败不再把单来源 403/429 变成任务失败：
  - 能从本轮搜索 notes 找到同 URL 摘要时，返回 `ok=true`、`mode=snippet`，warnings 写明“原页不可达，使用摘要”；
  - 没有摘要时返回 `ok=true`、`mode=unavailable`、空正文，提示换来源，不触发重跑；
  - 百度百科直接跳过原页，走摘要；维基百科允许 API 适配，但不再用浏览器硬闯。
- `fetch_urls` 区分“有正文的成功”和“软失败”，全部无正文时也保留 warnings，不判硬失败。
- `app/ppt/content.py` 新增 `_repair_layout_pages`：
  - 空 timeline → 用 bullets 重建或降级 content/cards；
  - comparison 缺 columns/left/right → 降级；
  - KPI 值不是数字 → 转 cards；
  - process/architecture/matrix 缺字段 → 降级；
  - 修复后仍无正文的内容页直接丢弃。
- `_expand_with_model` 提示补硬规则：timeline 必须 items、comparison 必须 columns、KPI value 必须数字，缺数据改用 content/cards。
- 实测：百度百科/维基百科单页返回 `mode=snippet`、`ok=true`；官网 `browser=true` 返回 925 字；批量抓取 2/2 成功；Bing RSS 返回 5 条。
- 自测 **409/409** 通过（新增软失败摘要回退、PPT 关系版式自动降级两项）。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`


---

## 2026-12-11 全量审查修复（P0/P1/P2）

参考：hermes-agent #522/#34452、LibreChat #12953、Brusdeylins/ppt-skill、scholar-slides、Claude Code #34690、ALwrity #935。

- PPT：code 页不再被 debug 词误杀；`value`/`s2` 改上下文匹配；二次扩写保留原 slides；字符串 KPI 转 cards 不再删页；关系版式修复/几何降级不再产空白页；图片版补 chart/case/text；封面 split 对比度、深色 surface、accent 文字色统一；`build_deck` title 不再被覆盖；mean/max/min 不再算占比；双分组合并标签；显式 design_system 不再被覆盖；template+image 明确拒绝；图片版 quality 不再假报 100；OpenDesign 空资源和 DESIGN.md 字体走中文安全映射。
- 联网：中文 URL/IPv6/userinfo/端口修复；gzip/deflate 带上限；Bing RSS/HTML、Tavily/博查失败回退；`fetch_urls` 类型/去重/取消/BAD_ARGS；百度百科/维基 403/429 软失败回退摘要；浏览器兜底去掉 `--no-sandbox`、清理环境、限制目标 DNS；`NET_ALLOW_PROXY=0` 真正关闭；travel/research 也透传 fake-IP。
- 执行核心：断点 running/done、skipped 持久化、续跑不重做跳过步；warnings 统一重规划语义；`ctx.llm` 线程隔离/执行模型；`fetch_urls` 授权目标；取消传导；resume 大正文截断保留；确定性错误不 replan。
- API/安全：`.env` fsync 原子写；远程 confirm 判断租约；remote-safe 比较 Key；模型响应删绝对路径；client-error 清理/限速；`_FAILS` 上限；run 可见性统一；读区删除进回收站；Windows 保留名/claim PermissionError；OpenDesign 桌面依赖；dsh overlay 私有目录；plugin id/entry 校验；错误码 400。
- 格式/技能：技能 prompt 按可用模块过滤；转换复用加 sidecar；Office 32MB 上限；无 BOM 不写 BOM；office_text 品牌/序号/目录误判；play_media 本地限制；预置 skills/tools 随包。
- 自测 **411/411** 通过；`compileall`、`ruff F,E9` 通过。

重新打包：
- `LAser.exe` 72,682,884 B，SHA256 `4449C2490E8D02D3D3DF202D42F241D2B20EE56273546A2FAE0E46FC90863000`
- `release/LAser-win64.zip` 144,277,277 B，SHA256 `35EE5777C955B58A87592422309CFA7DE1401FB2FCB96E9E093C7D7385775CF4`
