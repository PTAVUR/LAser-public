# PPT 重构

## 目标

把 PPT 从“把步骤结果直接渲染成页面”改成“先把分析结果写成叙事，再渲染成 PPT”。

旧链路的问题：

- `read_table` 的“读取 data/sales.csv / 597 行 × 7 列”被当成正文；
- 原始明细表（最多 50 行）直接塞进一页；
- `s2`、`s3`、`value`、`以上为步骤 s2 的汇总` 等执行元数据进入成品；
- 6 套 design system 只换颜色/字体，版式固定；
- OpenDesign 的 `DESIGN.md` 没有进入 `create_pptx`。

## 新链路

```
Planner / content
      ↓
app/ppt/content.py   （DeckSpec：叙事、页标题、证据、来源）
      ↓
app/ppt/qa.py        （内容/版式/预览检查）
      ↓
app/tools/pptx_render.py （底层 python-pptx 几何渲染）
      ↓
.pptx
```

## 文件

| 文件 | 作用 |
|---|---|
| `app/ppt/schema.py` | 去调试信息、标题/正文清洗、表格截断 |
| `app/ppt/content.py` | read_table/aggregate/content → 干净的页面 |
| `app/ppt/reference.py` | 参考稿页面角色、密度、要点数、章节页、版式偏好 |
| `app/ppt/style.py` | 本地预设 + 参考稿 + OpenDesign `DESIGN.md` token/布局规则 |
| `app/ppt/qa.py` | 内容规则、表格行数、版式多样性、渲染预览 |
| `app/ppt/edit.py` | 逐页编辑、格式保留、版本快照 |
| `app/tools/pptx.py` | `create_pptx` / `edit_pptx` 入口（薄封装） |
| `app/tools/pptx_render.py` | 底层几何渲染库，旧快速模式/旧工具入口已删除 |

## 内容规则

- `read_table` 只提取数据范围（记录数、时间范围、维度、字段），
  读取摘要和原始明细不上页。
- `aggregate` 转成 KPI + 图表：
  - 标题是判断句，例如“华东的销量最高，为 3,261”；
  - 列名用 `frame.attrs["label_map"]` 或 `metric`，不出现 `value`；
  - 不使用步骤 id 做标题；
  - 图表只取前 8 组。
- `content` 的 Markdown 表格最多 8 行；超过直接报 `BAD_CONTENT`。
- 页面里不允许出现 `s1/s2`、`value`、`读取`、`行 × 列`、
  `以上为步骤`、`搜索结果`、URL、`data/...` 等执行元数据。
- 每页内容页必须有正文/图表/KPI；没有正文的页面会被拒绝。
- 数字页没有来源说明会产生 QA warning。

## 新参数

- `reference_deck`：参考 `.pptx` 路径，提取字体、主色、画布比例、
  页面角色、密度、每页要点数、章节页和版式偏好。
- `opendesign_uri`：OpenDesign `DESIGN.md` resource URI，提取主题 token，
  以及密度、要点数、章节页、封面风格等布局规则；读不到会继续生成。
- `audience` / `objective` / `story`：给 Planner 的叙事约束（可选）。
- `from_step`：只引用聚合/正文步骤；`web_search` 只作资料，
  不能直接当正文；`read_table` 的摘要/明细不会上页。

## 删除与备份

- 旧代码备份：`<LAser 仓库>\_backup\ppt_refactor_20261208_130315`
- 已删除缓存：
  - `workspace/preview_cache`（500 个文件，28.5 MB）
  - `workspace/cache/plans`（14 个文件）
- 按用户选择保留：
  - `workspace/output/docs/pptx`（生成成品）
  - `workspace/runs`（运行历史）

## Phase 2 已完成

- `app/ppt/reference.py`：参考稿页面角色分析（封面/目录/章节/KPI/图表/
  卡片/结论）、文本密度、最大要点数、章节页偏好、封面风格。
- `app/ppt/style.py`：OpenDesign `DESIGN.md` 除颜色/字体外，还解析
  密度、最大要点数、是否使用章节页、封面风格。
- `app/ppt/content.py`：参考稿/OpenDesign 的 `max_bullets`、`section_pages`、
  `preferred_layouts` 会真正影响内容组织；长 deck 自动插入章节页。
- `app/ppt/qa.py`：新增版式多样性评分（唯一版式数、连续重复、章节页、
  卡片比例）和渲染后空白页检测。
- `create_pptx` 返回 `quality.diversity`，并把参考稿/OpenDesign 的
  布局规则写入 `design_system.layout`。

## Phase 3 已完成

- 封面变体：`cover`/`hero` 页支持 `variant: swiss / minimal / editorial`。
  - `swiss`：可见网格、直角强调块、无装饰圆；
  - `minimal`：浅色背景、居中标题、去掉装饰；
  - `editorial`：保留侧边强调线和右侧装饰。
- 逐页编辑：新增 `edit_pptx` 工具，按 1-based 页码改
  `title` / `bullets` / `text` / `notes`，只支持 `.pptx`（`.pptm`
  先另存，避免丢宏）。
  - 复制原 run/paragraph 的 `rPr`/`pPr`，改字后字体、字号、颜色、加粗不变；
  - 改标题时同步页脚里重复的旧标题；
  - 默认输出 `原名_edited.pptx`，不覆盖源文件。
- 版本快照：每次编辑前自动复制到
  `workspace/ppt_versions/<文件名去扩展名>/<时间戳>_<文件名>`；
  编辑结果返回 `version` 路径。
- 视觉检查：保持确定性检查（渲染后空白页、越界、文字溢出、
  版式多样性），不依赖视觉模型。
- 死代码清理：`pptx_render.py` 删除旧 `_quick_spec`、
  `_append_frame_slides`、旧 `_create_pptx`、旧 `TOOLS`/`PptxArgs`，
  只保留底层几何渲染；文件从约 3260 行降到约 2612 行。

## PPT 作为隐藏 skill

PPT 不再直接注册在基础工具里，而是由内置 skill `ppt` 提供：

- `skills/ppt/skill.json`：`hidden: true`、`default: true`，工具模块为 `ppt`。
- `skills/ppt/tools/ppt.py`：只做 `from app.tools.pptx import TOOLS`，实现仍在
  `app/tools/pptx.py`，避免把沙箱、参考稿分析、渲染器拆散。
- `app/tools/__init__.py`：`BASE_MODULES` 移除 `pptx`，但保留静态 import，
  让 PyInstaller 仍会把 `app.tools.pptx` 打进 exe。
- `Skill.hidden`：技能列表、`/api/status`、规划器技能索引都会跳过隐藏技能；
  工具仍正常注册，模型仍能看到 `create_pptx` / `edit_pptx`。
- 默认强制启用：`activate()` 无显式列表时自动带上隐藏技能；`normalize()`
  保存技能时也会补回，用户在前端保存其它技能不会把 PPT 关掉。
- 已有 `skills/` 的安装：启动时只补缺失的隐藏核心技能，不覆盖用户改过的
  普通技能；桌面入口随后重建注册表。

## 2026-12-08 修复

- `edit_pptx` 的页码同时接受 `slide` / `page` / `index`，避免模型写
  `page: 3` 时被当成第 0 页。
- `output` 与 `path` 相同时支持原地编辑：先写同目录临时文件，再用
  `os.replace` 原子替换；失败不碰原文件，也不留下 0 字节 `_2` 残骸。
- `create_pptx` 拦截 `read_text` 读出的 PPT 逐页文本：带“第 N 页”、
  管道符表格行或“597 行 × 7 列”这类元信息时返回 `NEED_SYNTHESIS`，
  提示改用 `edit_pptx` 或先写 `content`，不再生成“核心发现 + 空壳页”。
- 同名不同正文的页面不再被去重丢掉；PPT 页码标记“第 N 页”不再当标题。
- 接回旧会话时，右侧“本轮产物”和 tabs 会按最新一轮重新同步，
  不再被 `resetUI()` 清零。
- 已生成修复件：
  `workspace/output/docs/pptx/销量分析报告_润色版_修复.pptx`（8 页）。

## 验证

- private 全量：全量通过（当时 373 条，条数以脚本输出为准）。
- public 全量：全量通过（当时 373 条，条数以脚本输出为准）。
- 最终 `LAser.exe --selftest`：退出码 0，自检通过。
- 新增用例：
  - 隐藏 skill：工具注册、技能 UI 不出现、空保存不关闭。
  - 已有 `skills/` 时只补缺失的隐藏核心技能。

## 后续（可选）

- 封面/金句页的 HTML 截图增强（需要浏览器或 LibreOffice 渲染链路）。
- 多模态视觉审阅（需要可用的视觉模型；当前为确定性检查）。
- 版本历史浏览/一键还原的界面。
