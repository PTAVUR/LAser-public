# LAser 全量审查修复计划（2026-12-08）

## 状态

- 7 路只读审查已完成：PPT 端到端、工具调用/执行流、产物/渲染、核心/API/安全、技能/插件/工具、Web/移动/构建、FastAPI 后端专项。
- 本文件只列修复计划；**暂不重打 exe、不同步 public**。
- 在审查开始前已落 3 个高置信度小修，纳入 Step 0 验证：
  1. `app/planner.py`：PPT 数据任务先 aggregate，再 `create_pptx(tables=...)`；旧 PPT 走 `edit_pptx(page=...)`。
  2. `app/output_layout.py`：绝对路径输出也遵守 `claim`，不再静默覆盖。
  3. `app/ppt/content.py`：只有 `read_table` 数据范围、没有聚合结果时拒绝生成空分析 PPT。

## 当前进度（2026-12-08，恢复后）

> 详细暂停快照见 `docs/PAUSE_STATUS_20261208.md`：完成了什么、怎么做的、还剩什么、恢复命令都在那里。

- 最新全量自测：**393/393 通过**（`fix26`）；`workspace/runs` 前后 78 个目录、`workspace/output` 前后 30 个文件，测试未写真实工作区。
- 第二轮逐项复核见 `docs/VERIFY_20261208.md`：不只读“已完成”说明，按编号回看源码并补了 2 组回归用例。
- 已完成：Step 1.1～1.12；Step 2.1～2.16；Step 3.1～3.15；Step 4.1～4.6、4.8、4.10～4.15；Step 5.2～5.6、5.8、5.10；Step 6.1～6.14；Step 7 代码项除备份删除外已完成。
- 仍部分/未解决：4.7（限速窗口只在内存，重启清零；属资源策略）；5.1/5.9（Android 真机未验证）、5.7（备份文件待用户确认删除）；Step 7 旧备份/构建目录待用户确认。其余编号项本轮已补全。逐项原因见 `docs/VERIFY_20261208.md`。
- Step 1.10 / 5.1 Android `wrap()` 仍需真机/JS bridge 复现；OpenDesign 真实设计系统仍未验证。
- exe 已重打（72,069,597 B，SHA256 `B71169CA443DFD8186F7935C7EDA9FE335AB5A11C6332D7D5D199AEC498ED771`）并通过 `make_release.py` 发布自检（zip/exe 无 splash 音频、无 `.bak-*`）；未同步 `public`、未 commit / push。

## 修复原则

1. 先修**数据丢失/越权/远程可写**，再修**空 PPT/假成功**，最后做性能、冗余和文档。
2. 每个 P0/P1 先补可复现测试，再改实现；修复后跑 `compileall + ruff + scripts/selftest.py`。
3. 不删除用户 `data/`、`conversations/`、`meta.json`、`manifest.json`、`backup/`；测试/实验产物只走临时目录或显式清理脚本。
4. 生产入口只保留一份实现，避免继续在 `executor.py` 修完却实际跑 `executor_loop.py`。

## 参考实现

- 原子写/临时文件替换：`untitaker/python-atomicwrites`、`pikepdf` 的 `_io.py`
- 唯一文件名占位：`JulienRabault/uniqpath`
- PPT 文本编辑与格式：`scanny/python-pptx`（issue #285 的 run/format 讨论）
- 隐藏内部技能：`vercel-labs/skills`（`internal/hidden` 元数据）
- 数据任务先分析后产出：`sabre-code/agentic-data-analysis`
- 已有文件/原地编辑走编辑工具：`JimLiu/open-artifact` 的 agent guide
- 测试临时目录与保留：pytest `tmp_path` / `tmp_path_retention_policy`
- Android WebView 桥接：Android `addJavascriptInterface` 官方模式 + 本项目 `LaserScan.scan` 的空方法占位模式
- FastAPI 远程边界：OWASP ASVS/Cheat Sheet 的“最小权限、二次确认、路径规范化”原则

---

# Step 0：锁定现状，补测试（先不改业务行为）

| 事项 | 文件 | 做法 |
|---|---|---|
| 验证已落 3 个小修 | `app/planner.py`、`app/output_layout.py`、`app/ppt/content.py` | 补 planner 提示词长度、绝对路径 claim、read_table-only 拒绝的测试 |
| 建立失败样例 fixture | `scripts/selftest.py` | 用真实 `plan.json`（`items:[{label,value}]`、`time/text`）、旧 PPT dump、空 chart/KPI 作为固定输入 |
| 建立端到端 fake planner | `scripts/selftest.py` | 让 fake `chat_json` 返回 create_pptx 计划，跑 `run_agent`，断言最终 artifact 是 `.pptx` 且内容页有正文 |
| 基线 | 全仓 | `python -m compileall -q app scripts skills`、`ruff check app scripts skills --select F,E9`、`python scripts/selftest.py` |

验收：现有 373 项不回归；新增测试至少覆盖下面 Step 1～3 的每个 P0。

---

# Step 1：P0 安全与写入边界（最高优先）

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 1.1 | PPT 工具未标 `write=True`，远程无租约可写 | `app/tools/pptx.py` | `create_pptx`/`edit_pptx` 加 `write=True`；原地覆盖加 `ctx.confirm` 或强制串行 | 远程无租约调用必须 `REMOTE_WRITE_DENIED` |
| 1.2 | `output_path` 不统一检查写权限 | `app/output_layout.py` | 入口检查 `ctx.allow_write`；绝对路径统一 `claim`/长度/后缀；失败只删本次新建 | 绝对路径已有文件成功不覆盖、失败不删除 |
| 1.3 | dsh 插件代理工具默认非写工具 | `app/dsh_host.py` | 代理 Tool 默认 `write=True`；能声明则按插件 spec | 远程无租约调用插件工具必须拒绝 |
| 1.4 | 远程租约下 shell 可自确认，等效 RCE | `app/api/runs.py`、`app/runtime.py`、`app/server.py` | 远程 `shell/make_tool/overwrite` 必须电脑端确认或直接拒绝；`run_command` 远程默认禁用；写审计 | 远程确认 shell 必须 403/进入桌面确认队列 |
| 1.5 | 远程 GET 可读桌面管理接口 | `app/server.py`、`app/api/*` | 远程分支也执行 `_desktop_only`；提供专用 `remote-safe` 只读白名单 | 远程 GET `/api/settings`、`/api/models`、`/api/opendesign` 必须 403 |
| 1.6 | OpenDesign GET 可触发本机进程 | `app/server.py`、`app/api/opendesign.py`、`app/tools/opendesign.py` | `/api/opendesign` 所有方法远程拒绝；GET 内部 `desktop_ok`；工具标本地/写 | 远程 GET `/api/opendesign/resources` 不启动进程 |
| 1.7 | 远程可一次清空运行/回收站 | `app/api/runs.py`、`app/api/conversations.py` | `DELETE /api/runs`、`purge_trash` 排除远程租约，要求电脑端确认 | 远程 clear-all 必须 403 |
| 1.8 | 沙箱 `own_roots=BASE_DIR` 泄露 `_backup` Key/用户数据 | `app/state.py`、`app/api/runs.py`、`app/sandbox.py` | `own_roots` 改白名单（app/skills/docs/web 等）；`_sensitive_reason` 加 `models*.json`、`sealed.py`、`_backup/release/dist/build` | `/api/file`、`/api/preview` 读 `_backup/models-*.json` 必须拒绝 |
| 1.9 | `/api/file/delete` 可删程序自身文件 | `app/api/data.py`、`app/sandbox.py` | READ 解析后拒绝 `own_roots`；相对 `program/...` 同样检查 reparse；删除前要求写区 | 删除 `app/sealed.py`、`web/index.html` 必须拒绝 |
| 1.10 | Android `wrap()` 不创建不存在的别名 | `mobile/android/.../MainActivity.java` | 无条件创建 `o[p]` 包装器；补 `LaserVoice.start/stop/cancel`、`LaserLocalSave.*`、`LaserEndpoints.save` 的运行时测试 | 手机端语音/同步/退出登录可实际调用 |
| 1.11 | 上传只在入口检查租约 | `app/api/data.py`、`app/server.py` | 每 64MB、claim 前、replace 前重新检查 `LEASE.active()`；超时清理临时文件 | 慢速上传跨租约必须 403 |
| 1.12 | 0 字节/半成品仍可能登记 | `app/tools/pptx.py`、`app/tools/export.py`、`app/tools/report.py`、`app/api/runs.py` | 失败主动删 claim 文件；`accept` 检查所有交付物 `size>0`；失败不登记 artifacts | 生成失败后 output 无新增 0 字节文件 |

Step 1 验收：P0 安全测试全过；现有 selftest 不回归；不执行 exe 重打包。

---

# Step 2：P0/P1 PPT 正确性（让“一句话做 PPT”真正有内容）

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 2.1 | `items:[{label,value}]`、`{time,text}` 被清空 | `app/ppt/schema.py` | dict 条目允许 `title/label/name/text/value` 任一非空；归一成 `title/desc/text`；不要丢弃渲染器支持的别名 | 真实 plan fixture 不再报“只有标题” |
| 2.2 | `agenda` 标题“目录”被改成 dict 字符串 | `app/ppt/schema.py` | `NON_CONTENT_LAYOUTS` 不参与泛标题改写；`clean_lines` 对 dict 取字段，不 `str(dict)` | agenda 标题保持“目录” |
| 2.3 | 参考稿 cards 导致内容页被丢 | `app/ppt/content.py` | `flush()` 落页条件加入 `items`；补“参考稿 cards → 内容页不减少”测试 | 不再 `EMPTY_SOURCE` |
| 2.4 | 只有封面/结论也当成功；自动补内部开发说明 | `app/ppt/content.py`、`app/ppt/qa.py` | 至少一页真正正文（排除 cover/agenda/section/conclusion）；无正文返回 `EMPTY_SOURCE`；`_conclusion` 无 findings 时用中性收束或省略 | 产物不得含“先写结论”“补充聚合结果” |
| 2.5 | 版式字段写错仍 100 分 | `app/ppt/qa.py`、`app/tools/pptx_render.py` | 按 layout 检查必需字段：KPI 有 value、chart 有 categories+series、comparison 有 columns/left/right、timeline 有 items；空 table/chart/KPI 拒绝 | 空 KPI/chart 不能再 100 分 |
| 2.6 | 只有章节标题生成占位 bullet | `app/ppt/content.py` | 删除“（正文为空，请补充具体事实）”；改为 `NEED_SYNTHESIS`/`EMPTY_SOURCE` | 产物不得含占位语 |
| 2.7 | chart 数值 `21%`/`1,000` 导致 EXPORT_FAILED | `app/tools/pptx_render.py` | 统一数值解析（去 `%`、`,`、空格）；无法解析返回 `BAD_CONTENT`/跳过并 warning；空数据不画开发占位句 | `values:["21%","16%"]` 成功或明确错误 |
| 2.8 | `edit_pptx` 未知字段静默成功 | `app/ppt/edit.py`、`app/tools/pptx.py` | 每个 edit 至少一个可识别字段；`bullets` 字符串按行拆分或拒绝；`changed=[]` 返回 `BAD_ARGS/NO_CHANGES` | 未知字段/空改动不生成副本 |
| 2.9 | 版本快照 mtime 继承源文件，刚备份就被删 | `app/ppt/edit.py`、`app/retention.py` | `copy2` 后 `os.utime(dest, None)`；版本清理按文件名时间戳排序，不删刚创建的版本 | 旧 PPT 编辑后 version 仍存在 |
| 2.10 | 中文溢出漏报 | `app/tools/pptx_render.py`、`app/ppt/content.py` | 中文按接近 `size*1.0` 估宽；阈值降到文本框高度；限制 bullet 字数/表格单元格长度 | 60-100 字 bullet/8 行表格有 warning |
| 2.11 | 模板缺 title/body 占位符时丢标题 | `app/tools/pptx_render.py` | 标题/副标题/正文都加文本框 fallback；按 placeholder 类型而非固定 idx 找 | Blank 模板仍能看到标题 |
| 2.12 | `read_text` 二进制/旧 PPT dump 进正文 | `app/tools/fs.py`、`app/ppt/content.py` | 只允许文本/Office 后缀；二进制头/不可打印比例拒绝；PPT dump 无论有没有 aggregates 都不转正文；显式 `from_step` 走同一守卫 | `.xlsx/.zip`、旧 PPT dump 不再上页 |
| 2.13 | 显式 `from_step` 引用 aggregate 时把 summary 当正文 | `app/ppt/content.py` | 复用 `_aggregate_slides` 生成 KPI/图表，或 `NEED_SYNTHESIS` | 不再出现“按 品类 对 销量 求 sum”正文 |
| 2.14 | PPT 设计/QA 建议放进 warnings 触发重规划 | `app/tools/pptx.py`、执行器 4 份 | 质量/设计/视觉建议改 `notes`；`warnings` 只留阻塞错误；或执行器对成功 `create_pptx` 免重规划 | 带数字的正常 deck 不产生 `_2` |
| 2.15 | PPT 字段对模型不可见 | `app/planner.py`、`app/tools/pptx.py`、`skills/ppt/` | 在 PPT 规则里给最小字段表：kpi/chart/timeline/comparison；或给隐藏 skill 加 prompt 并接入 | 真实模型能一次写对 `label/value`、`time/title` |
| 2.16 | 参数别名缺失（`slides`、`from_step` 列表、`tables` 字符串） | `app/tools/pptx.py` | `slides` 映射到 `spec.slides`；`from_step`/`tables` 接受字符串或数组；`spec` 列表包成 `{"slides":...}` | 常见模型写法不再 MISSING/BAD_ARGS |

Step 2 验收：真实 plan fixture、空数据、参考稿 cards、旧 PPT dump、edit 未知字段、chart 百分比全部有回归测试。

---

# Step 3：P0/P1 执行与产物链路

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 3.1 | 生产实现漂移：API/CLI 走 `*_loop.py` | `app/api/runs.py`、`app/cli.py`、`app/executor.py`、`app/orchestrator.py` | 保留 `*_loop.py` 为唯一实现；旧文件标 reference（不做薄 re-export，因 `_remember_turn` 等仍被生产使用）；补回归断言 `api.runs.run_agent is executor_loop.run_agent` | 修一处即生产生效 |
| 3.2 | `orchestrator_loop` 缺 `_drop_new_written` | `app/orchestrator_loop.py`、`app/executor_loop.py`、`app/attempts.py` | 抽出共享失败清理；串行/并行/自救重试都调用；按完整虚拟路径而非 basename | 失败后 output 无新增 0 字节/半成品 |
| 3.3 | 失败步骤仍登记 artifacts | `app/executor_loop.py`、`app/orchestrator_loop.py` | `res.ok` 为假不登记；清理后同步 `session.artifacts/step_artifacts` | 失败步骤不出现在 UI/zip |
| 3.4 | `delete_run/clear_runs` 不删分类产物，或只按目录名猜 | `app/api/runs.py`、`app/output_layout.py` | 明确“删记录不删成品”或按 `meta.artifacts` 清理；不按 `<run_id>` 猜测；更新 `.index.jsonl` | 删除后 artifacts/zip 一致 |
| 3.5 | 绝对路径覆盖/失败删除旧文件 | `app/output_layout.py`、`app/tools/pptx.py`、`app/tools/export.py`、`app/tools/report.py` | Step 1.2 已完成 claim；补 created 标志；写盘用临时文件 + `os.replace`；失败只删本次新建 | 已有文件不被覆盖/删除 |
| 3.6 | `accept` 不检查 docx/pptx 0 字节 | `app/accept.py`、`app/tools/pptx.py`、`app/tools/export.py` | 交付物统一检查 `size>0`、文件头/可打开性 | 0 字节 Word/PPT 判失败 |
| 3.7 | 计划前置检查误报：`_missing_files` 只看前 60 个文件 | `app/planner.py` | 用 `sandbox.resolve(must_exist=True)`/真实 exists 判断；60 只用于提示词 | 第 61 个文件不被误报不存在 |
| 3.8 | `_missing_columns` 把引号值当列名 | `app/planner.py` | 只在“按/列/字段/维度”上下文启用；纯知识/引号值不拦 | “分析「华东」”不再误报缺列 |
| 3.9 | replan 复用旧 id 导致引用漂移 | `app/planner.py` | 新步骤用独立命名空间；只 remap 新步骤集合；禁止/明确处理引用 failed 步骤 | replan 后 `from_step/source` 指向正确 |
| 3.10 | 未知工具/非法步骤静默丢弃 | `app/planner.py` | 丢弃时 emit notice，或让规划失败；补 note | 不再静默少一步 |
| 3.11 | `render_report` 缺表静默成功/图表路径越界 | `app/tools/report.py` | 记录 `missing_tables` 并 warning/错误；`_resolve_chart` 拒绝绝对路径/`..`，只用沙箱解析 | 缺表/越界读取失败 |
| 3.12 | 子智能体 `from_step` 不可用、看不到导出工具、只回文字也成功 | `app/subagent.py` | 写 `step_results/step_artifacts`；按 goal 加 `export_*`/`create_pptx`；所有成功路径检查交付物 | 子任务“做 PPT/Word”能真正产出 |
| 3.13 | 参数别名/未知字段静默 | `app/registry.py` + 各 tool args_model | 统一别名层：`file/filename/output→path`、`from_step→source`、`sheet_name→sheet`、`word→docx`、`excel→xlsx`；`extra=forbid` 或 ignored_args；错误附可用参数 | 常见模型写法无需反复试错 |
| 3.14 | `create_pptx` 顶层 `slides`/列表参数被忽略 | `app/tools/pptx.py` | 接受常见写法并归一；错误消息点名正确字段 | 模型一次调用成功 |
| 3.15 | planner 不自动给 create_pptx 接 aggregate | `app/planner.py` | `_auto_wire_deliverables` 增加 PPT：有 aggregate 且 content 未引用时填 `tables` | 数据 PPT 自动用上聚合 |

Step 3 验收：fake planner 端到端、失败清理、绝对路径、删除语义、子智能体交付物测试全过。

---

# Step 4：P1 后端、资源与并发

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 4.1 | TLS 证书加载在 try 外，证书坏导致启动失败 | `app/desktop.py` | `load_cert_chain` 包异常；失败关闭远程 HTTPS，保留本地 HTTP | 坏证书仍能启动 |
| 4.2 | `ConversationStore._evict` 淘汰刚创建/读取的会话 | `app/conversation.py`、`app/api/runs.py` | `_evict(skip=当前 cid)`；pin/unpin 在 store 锁内；失败启动清理空会话 | 第 33 段会话不双实例 |
| 4.3 | 技能子项停用后旧 `_MODULES` 仍注册工具 | `app/skills.py` | `selected_modules` 只含本次启用；`_MODULES` 按 mtime/size 失效；技能变更清缓存 | 关闭子项后工具消失 |
| 4.4 | `module_needs` 只影响注册表，提示词仍宣传未装工具 | `app/skills.py`、`app/registry.py` | `activate()` 按 module_needs 过滤模块和 `s.tools` | 未装飞鼠不出现 convert_file |
| 4.5 | 关窗直接杀运行线程 | `app/desktop.py`、`app/api/runs.py` | closing 检查 `state.RUNS`；取消并等待 10-30 秒；输出统一 temp+replace | 运行中关窗有确认/等待 |
| 4.6 | 文档预览无页数/像素/并发上限 | `app/libreoffice.py`、`app/api/runs.py` | 最大页数/像素/字节/耗时；全局信号量；远程只读缓存 | 大 PDF 不 OOM/卡线程池 |
| 4.7 | ASR 无并发限制 | `app/api/voice.py`、`app/localai.py` | Semaphore(1-2)、429、租约/限速、短 timeout | 40 并发不耗尽线程池 |
| 4.8 | 上传 chunked 可跨租约/写满盘 | `app/api/data.py` | 每次 8MB 检查磁盘余量；跨租约重新检查；chunked 限制/拒绝 | 慢上传/大文件不越权 |
| 4.9 | 定时任务部分更新重置 enabled/days/accept | `app/scheduler.py` | 先读旧项，只合并显式字段；`days` 类型校验；load 容错 | 部分更新不重置 |
| 4.10 | 远程可查看本地 trace/events、取消本地任务 | `app/api/runs.py` | trace/events/cancel 检查 `remote_run` 或 desktop_ok；trace 可 desktop-only | 手机不能看/停本机任务 |
| 4.11 | `desktop_ok` 只看 Cookie、不看 TCP 回环 | `app/api/remote.py` | 拆 `desktop_cookie_ok`/`desktop_authorized`；配对码/租约/确认要求 local_peer | 防 Cookie 泄露升级 |
| 4.12 | `_LOCAL_OPEN` 含 `/api/status` | `app/server.py` | 移除，或要求桌面 Cookie/启动 token | 远程不读配置 |
| 4.13 | `clear_runs` 与新 run 竞态 | `app/api/runs.py` | 全程持 `_LAUNCH_LOCK`；删除前重新检查 state.RUNS | 新 run 不被清 |
| 4.14 | 会话删除/彻底删除忽略底层失败 | `app/api/conversations.py`、`app/conversation.py` | drop/purge 返回 bool；失败 409/404 | 不再假成功 |
| 4.15 | schedule `days` 坏类型每 20 秒崩 | `app/scheduler.py` | `normalize` 容错、load try/except | 坏 json 不中断调度 |

Step 4 验收：远程无租约、坏证书、33 段会话、40 并发 ASR、大 PDF、坏 schedules 均有测试。

---

# Step 5：P1 前端、移动端、构建

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 5.1 | Android bridge 别名未安装 | `mobile/android/.../MainActivity.java` | 修 `wrap()` 无条件创建；补运行时桥测试 | 语音/模型同步/退出登录可用 |
| 5.2 | 历史运行只 `setArtifacts` 不画卡片/不同步 runId | `web/index.html` | 历史点击 `renderArtifacts(list, run_id)`；`setArtifacts` 同步 `artifactsRunId` | 历史成品卡/zip 正确 |
| 5.3 | 恢复会话不画成品卡 | `web/index.html` | 明确“只 chips”或同时 `renderArtifacts`；计数与显示一致 | 不再 0 |
| 5.4 | 远程租约轮询 GET 被 `_desktop_only` 403 | `app/server.py`、`web/index.html` | 放行 `GET /api/remote/lease`，或轮询 `/api/remote/status.write` | nginx 无转发头也可写 |
| 5.5 | 发布包含权利不清晰 splash 音频 | `laser.spec`、`make_release.py`、`web/splash` | 排除 `web/splash/audio`；发布自检 exe/zip 不含音频 | 发布包合规 |
| 5.6 | `bench_parallel.py` 删除用户真实 data | `scripts/bench_parallel.py` | 测试数据全部临时目录；`clean` 只删本次生成；结束清 BENCH_ROOT | 不碰 `workspace/data` |
| 5.7 | `web/index.html.bak-*` 进包 | `web/`、`laser.spec`、`make_dev_kit.py` | 删除备份；打包排除 `web/*.bak-*` | 包体积减少约 1.7MB |
| 5.8 | `/api/file/delete` 相对 symlink 检查失效 | `app/api/data.py`、`app/sandbox.py` | 解析前按挂载根映射；逐级 lstat/reparse；own_roots 拒绝 | 不删链接目标 |
| 5.9 | Android token 明文/主线程探测/IPv6/通知服务 | `MainActivity.java`、`NotifyService.java` | 配对码按密码显示；TLS 探测移到后台线程；`Uri.Builder` + IPv6 方括号；服务每轮重读 `server` 并重置旧状态（静态修正完成，无真机未验证） | 真机可用/不 ANR |
| 5.10 | README/selftest 数字漂移 | `README*`、`docs/*` | 由运行结果生成数字，删除硬编码 | 文档一致 |

Step 5 验收：Android bridge 运行时测试、历史成品 UI、发布包音频扫描、bench 不碰 data。

---

# Step 6：P1/P2 工具、技能、插件正确性

| # | 问题 | 文件 | 修改方案 | 参考/验证 |
|---|---|---|---|---|
| 6.1 | `aggregate` 先截断再算合计 | `app/tools/stats.py`、`app/ppt/content.py`、`app/tools/report.py` | 在 `.head(top)` 前保留完整分组，写 total/top3_share 到 attrs/data；消费方改读完整值 | 30 组数据合计/占比正确 |
| 6.2 | `clean_text` 删负号 | `app/ppt/schema.py`、`app/tools/office_text.py` | 只去 Markdown 标记，不删裸 `-`；测试 `-5.2%` | 负数保持 |
| 6.3 | `tool_run` 把生成工具 `ok:false` 当成功 | `skills/tools/tools/tools.py` | 检查内层 `val["ok"]`；失败不 touch_run；sample 同 | 生成工具失败透传 |
| 6.4 | `create_lesson` 质量提示在 warnings | `skills/teach/tools/teach.py` | 改 `notes`，保留 quality_notes | 不重规划撞 EXISTS |
| 6.5 | market update 不装依赖/不写桩 | `app/market.py` | 抽安装后处理，update 复用；失败回滚旧版 | 更新后插件可用 |
| 6.6 | toolsmith 允许 numpy.load allow_pickle | `app/toolsmith.py` | AST 禁止 `allow_pickle=True`、`pandas.eval` 等；长期子进程隔离 | 安全回归 |
| 6.7 | 技能模块路径可逃逸/重复 id | `app/skills.py` | module 名 `^[a-z0-9_-]+$`；最终路径在 tools/ 内；重复 id 拒绝 | 恶意 manifest 被拒 |
| 6.8 | 隐藏 PPT skill 可被 API 卸载 | `app/api/skills.py`、`app/skills.py` | `hidden and by_default` 拒绝 remove | 核心 PPT 不被删 |
| 6.9 | 插件部分成功被整体丢弃 | `app/dsh_host.py` | 有工具/命令时保留桥，error 写 reason | 探针插件可用 |
| 6.10 | 插件 setup 失败工具仍注册 | `app/plugins.py` | 失败回滚注册；tools 只返回 enabled+available | 不可用插件不暴露工具 |
| 6.11 | `market.update` GitHub ref 丢失 kind | `app/market.py` | 保存/还原 source.kind | GitHub 更新走 GitHub |
| 6.12 | 报告 SVG 清洗不严 | `app/tools/report.py` | 白名单标签/属性；只允许本项目 SVG；大小上限 | 外部 SVG 不加载 |
| 6.13 | 图表负数/折线排序/百分比 | `app/tools/chart.py`、`app/tools/pptx_render.py` | 负值零轴或拒绝；line 按 X 排序；数值解析 | 图表不误导 |
| 6.14 | 文件读取/搜索小问题 | `app/tools/fs.py`、`code.py` | offset 越界空结果；先过滤再截断；搜索预算/取消；编码保留 | 回归测试 |

Step 6 验收：数据口径、负数、生成工具失败、技能停用、插件更新测试。

---

# Step 7：P2 清理与可维护性（不阻塞 P0/P1）

| 事项 | 文件 | 做法 |
|---|---|---|
| 死代码 | `app/tools/pptx_render.py` | 删 `_clean_text_lines`、`_pages_from_text`、不可达 `elif template`；确认无调用后删 |
| 死导出 | `app/ppt/qa.py`、`app/ppt/__init__.py` | 删 `audit_rendered` 或真正接入 |
| 重复执行器 | `app/executor.py`、`app/orchestrator.py` | 改薄 re-export/标 reference；生产只保留 `*_loop.py` |
| 重复场景 | `app/ppt/util.py`、`app/tools/pptx_render.py` | `_pick_scenario` 收敛一份 |
| 重复 body 判断 | `app/ppt/schema.py`、`app/tools/pptx_render.py` | `_slide_has_body` 收敛 |
| `.index.jsonl` | `app/output_layout.py`、`retention.py` | 要么实现读取/更新 size，要么删除写入；纳入 retention |
| atomic | `app/atomic.py`、`app/manifest.py`、`app/restore.py` | temp+fsync+replace，失败清 tmp；manifest/restore 原子写 |
| 删除语义 | `app/api/runs.py` | 明确删除成品 vs 保留；按 meta.artifacts 清理 |
| retention | `app/retention.py`、`app/desktop.py` | 只处理带 meta 的 run；空目录 mtime 门槛；单实例锁后启动清理；跳过 junction |
| 预览缓存 | `app/libreoffice.py` | 总字节/页数上限；prune 移出渲染路径；清 `_work/_soffice/_LOCKS` |
| 文档 | `docs/*`、`README*` | 删除过时数字；修正音频/kit/远程权限说明 |
| 备份/构建 | `_backup/*`、`release/*`、`web/*.bak-*` | 用户确认后清理旧构建和含 Key 备份；不自动删用户数据 |

---

# Step 8：最终回归

只在用户确认后执行：

```powershell
python -m compileall -q app scripts skills
ruff check app scripts skills --select F,E9
python scripts/selftest.py
```

要求：

- P0 测试全过；
- 现有 373 项不回归；
- 工作区不新增真实 `runs`/`output` 测试文件；
- 暂时不重打 exe、不同步 public，等用户另行确认。

## 第一批建议执行顺序

1. Step 1.1 / 1.2 / 1.3（PPT/dsh 写权限 + output_path）
2. Step 1.4 / 1.5 / 1.6（远程 shell/桌面接口/OpenDesign）
3. Step 1.8 / 1.9 / 1.10（沙箱 own_roots、file delete、Android bridge）
4. Step 2.1～2.8（PPT 内容契约、空页、编辑、数值）
5. Step 3.1～3.5（生产实现、失败清理、删除语义）

其余按 Step 4～7 依次做。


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
