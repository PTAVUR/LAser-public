# Workspace 文件治理

## 目标

任务产物、运行记录、预览缓存分开管理；测试/实验不写真实 workspace；
用户 run 有保留上限；缓存和 PPT 版本可回收。

## 目录

```text
workspace/
  data/             用户输入，保留
  output/           用户成品（平铺分类目录）
  runs/             用户运行记录
  preview_cache/    LibreOffice 预览缓存，可随时重建
  ppt_versions/     edit_pptx 的版本快照
  conversations/    会话
sub-Laser/
  hf_publish/       模型 adapter（不属于任务产物，已从 workspace 移出）
```

## 每个 run 只保留必要文件

默认：

```text
meta.json       历史列表、状态、耗时、产物摘要
manifest.json   可复算底账、产物哈希
trace.jsonl     阶段事件；不记录 token 级 thinking_delta
```

默认不写：

```text
task.txt        task 已在 meta.json
plan.json       RUN_DEBUG=1 时才写
board.json      RUN_DEBUG=1 时才写
resume.json     只有暂停/可恢复时才写
```

`RUN_DEBUG=1` 会恢复完整调试文件，方便排错，但会重新增加文件数量。

## 保留策略

可在 `.env` 覆盖：

```text
RUN_KEEP_DAYS=30
RUN_KEEP_COUNT=100
PREVIEW_KEEP_DAYS=2
PREVIEW_KEEP_ITEMS=20
PPT_VERSIONS_KEEP=10
PPT_VERSIONS_DAYS=30
```

- 用户 run：最近 100 条 / 30 天内完整保留；超期只保留
  `meta.json` + `manifest.json`，删掉 trace/plan/board/resume/task。
- 测试/实验 run：`exp-/rep-/bench-/clean-/dbg-/selftest-/smoke-/cli-`
  整目录删除。
- 预览缓存：每个子目录最多 20 个 / 2 天。
- `ppt_versions`：每个文件最多 10 个版本 / 30 天。

## 测试隔离

`scripts/selftest.py` 启动时把以下目录指向临时根：

```text
runs_dir
write_dirs（output）
preview_cache_dir
```

因此全量自测不会再在真实 `workspace/runs`、`workspace/output` 里
留下几百个测试 run。`scripts/bench_parallel.py` 同样使用临时 runs/output。

## 工具

```powershell
# 只读盘点
python scripts/workspace_audit.py

# 预览清理（默认 dry-run）
python scripts/workspace_prune.py

# 实际执行
python scripts/workspace_prune.py --apply
```

`--output-test` 会把明显的测试成品移到
`_backup/workspace_cleanup_<时间>/`，不直接删除用户成品。

## 当前清理结果（2026-12-08）

```text
runs:          466 个目录 / 2368 文件 → 78 / 314
output:        282 文件 → 30
preview_cache: 530 文件 / 26.8 MB → 134 / 6.7 MB
hf_publish:    workspace/hf_publish → sub-Laser/hf_publish（280.9 MB）
```

全量自测前后真实 runs 都是 78，说明测试隔离已生效。
