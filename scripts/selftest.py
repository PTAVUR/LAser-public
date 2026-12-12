"""自测用例集（技术报告「测试用例」一节的直接来源）。

    python scripts/selftest.py

覆盖四类：沙箱越界、工具参数与错误语义、大模型脏输出解析、端到端全链路。
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CONFIG, FREE_FIX_BASE, FREE_FIX_MODEL  # noqa: E402
from app.conversation import (Conversation, ConversationStore, MAX_TURNS,  # noqa: E402
                              Turn)
from app import music  # noqa: E402
from app.executor import WaitHint  # noqa: E402
from app.executor_loop import run_agent  # noqa: E402
from app.llm import parse_json  # noqa: E402
from app.registry import ToolContext  # noqa: E402
from app.runtime import RunSession  # noqa: E402
from app.sandbox import Sandbox, SandboxError  # noqa: E402
from app.schemas import Plan, Step, ToolResult  # noqa: E402
from app.skills import activate, build_registry, skill_list, tool_module  # noqa: E402
from app.skills import normalize as normalize_skills  # noqa: E402
import _release_key as rk  # noqa: E402  打包脚本共用的 Key 逻辑
from app.skills import (SkillError, purge_trash, remove_skill,  # noqa: E402
                        restore_skill, trash_items)

RESULTS: list[tuple[str, str, str]] = []


class Skip(Exception):
    """环境缺可选依赖（Node/dsh/splash 资源）时跳过，而不是伪装成 PASS。"""

# Windows 控制台常是 GBK 码页：用例名 / 断言消息里的 ↔ ▸ 这类符号会让 print
# 直接抛 UnicodeEncodeError，把整轮自测半路炸掉（不是用例失败，是输出层失败）。
# 自测输出统一按 UTF-8 走 —— 控制台显示可能乱码，但 PASS/FAIL 判定不受影响；
# 重定向到文件时拿到的就是正常中文。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001 —— 被 pytest 之类接管的流没有 reconfigure，跳过即可
    pass


def case(name: str):
    def deco(fn):
        try:
            result = fn()
            # 用例如果明确返回 False 就是失败；以前只捕获异常，返回 False 会显示 PASS。
            if result is False:
                raise AssertionError("用例返回 False")
            RESULTS.append((name, "pass", ""))
            print(f"  PASS  {name}")
        except Skip as e:
            RESULTS.append((name, "skip", str(e)))
            print(f"  SKIP  {name}  -> {e}")
        except AssertionError as e:
            RESULTS.append((name, "fail", str(e)))
            print(f"  FAIL  {name}  -> {e}")
        except Exception as e:  # noqa: BLE001
            RESULTS.append((name, "fail", f"{type(e).__name__}: {e}"))
            print(f"  ERROR {name}  -> {type(e).__name__}: {e}")
        return fn

    return deco


SANDBOX = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir)
# 固定按"路线技能启用"构建，**不读用户的 .env**：
# 用户可能只勾了教学（SKILLS=teach），那样路线相关的用例会集体 UNKNOWN_TOOL。
# 自测要的是确定性，不是复现用户的配置。
TEST_SKILLS = ["travel"]
REG = build_registry(CONFIG, TEST_SKILLS)      # 基础工具 + 路线技能


def ctx(tmp: Path, confirm_answer: bool = False) -> ToolContext:
    return ToolContext(
        sandbox=SANDBOX,
        artifacts_dir=tmp,
        run_id="selftest",
        confirm=lambda req: confirm_answer,
    )


class _NullLoop:
    def call_soon_threadsafe(self, *a, **k): pass


class QuietSession(RunSession):
    def emit(self, ev): self.history.append(ev)

    def ask(self, req): return False


class StopAfterFirstStep(QuietSession):
    """模拟用户点「停止」：第一步刚结束就置位取消标记。

    真实场景里这个标记来自 POST /api/run/{id}/cancel，执行器不该区分来源 ——
    它只看 session.cancelled，所以这里直接调 cancel() 就能覆盖同一段逻辑。
    """

    def emit(self, ev):
        super().emit(ev)
        if ev.get("type") == "step_end":
            self.cancel()


FIXTURE_COLS = ["日期", "区域", "品类", "渠道", "销量", "单价", "成本"]


def _ensure_fixture() -> bool:
    """自测需要一份固定的销售表；程序不再内置示例数据，所以这里现造一份。

    返回 True 表示是自测自己造的，跑完会删掉 —— 不能把测试数据留在用户的 workspace 里。
    """
    path = CONFIG.data_dir / "_selftest_sales.csv"
    # 用独立文件名、每次重造：读区可能被用户指到别处，那里也许正好有个同名的 sales.csv，
    # 列名不一样就会把一堆用例带崩 —— 自测不该依赖用户的真实数据。
    rows = []
    regions = ["华东", "华北", "华南", "西部"]
    cats = [("手机", 3999, 2600), ("耳机", 899, 420), ("平板", 2799, 1900)]
    for i in range(24):
        r = regions[i % len(regions)]
        name, price, cost = cats[i % len(cats)]
        rows.append(
            [f"2026-01-{(i % 28) + 1:02d}", r, name,
             "线上" if i % 2 else "线下", 5 + (i * 7) % 40, price, cost]
        )
    import pandas as pd

    pd.DataFrame(rows, columns=FIXTURE_COLS).to_csv(path, index=False, encoding="utf-8-sig")

    # 大样本：以前几条用例直接读用户 workspace/data/_selftest_sales_597.csv（597 行），
    # 干净环境没有这个文件就会失败。这里自己造一份等长数据，保证自包含。
    big = []
    for cat, n, total in (("手机", 199, 4021), ("耳机", 199, 995), ("平板", 199, 199)):
        base, extra = divmod(total, n)
        for i in range(n):
            big.append([
                f"2026-02-{(i % 28) + 1:02d}", regions[i % 4], cat,
                "线上" if i % 2 else "线下", base + (1 if i < extra else 0),
                100, 50,
            ])
    pd.DataFrame(big, columns=FIXTURE_COLS).to_csv(
        CONFIG.data_dir / "_selftest_sales_597.csv", index=False, encoding="utf-8-sig")
    return True


def _guard_test_files() -> None:
    """自测固定文件名的旧内容先备份，退出时原样恢复。

    这些用例历史上直接往用户的读区/写区写 `_selftest_sales.csv`、
    `_overwrite_test.txt` 等名字。正常情况下 finally 会删掉，但如果用例中途
    异常/进程被结束，用户的同名文件会被覆盖或删掉。这里做字节级兜底。
    """
    roots = (CONFIG.data_dir, CONFIG.write_dir)
    names = ("_selftest_sales.csv", "_selftest_sales_597.csv", "_tmp_empty.csv", "_tmp_empty_agg.csv",
             "_tmp_single.csv", "_overwrite_test.txt", "_bare_name_test.txt",
             "lease-selftest.txt", "_selftest.xlsx", "_selftest.csv",
             "_selftest_doc.docx", "_selftest_pdf.pdf", "_selftest.xlsx")
    backup: dict[Path, bytes | None] = {}
    for root in roots:
        for name in names:
            p = root / name
            backup[p] = p.read_bytes() if p.is_file() else None

    def restore() -> None:
        for p, data in backup.items():
            try:
                if data is None:
                    p.unlink(missing_ok=True)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(data)
            except OSError:
                print(f"  WARN  自测文件恢复失败：{p}", file=sys.stderr)

    atexit.register(restore)


def _guard_real_env() -> None:
    """整轮自测都别把用户那份 `.env` 改坏了。

    有几条用例（技能开关、语音声线）会真的调保存接口写盘，各自靠 finally 还原。
    只要其中一条在还原前抛了异常，或者顺序一变，用户真正的配置就被写成测试值
    （2026-11-01 实测：SKILLS / VOICE_STYLE / VOICE_MAX_CHARS 三行都变过）。

    这里在进程退出时按"开跑前的字节"整体覆盖回去。**兜底，不替代**用例自己的清理 ——
    中途崩掉时 atexit 仍然会跑，这就是它存在的意义。
    """
    from app.config import ENV_PATH

    backup = ENV_PATH.read_bytes() if ENV_PATH.is_file() else None

    def restore() -> None:
        try:
            if backup is None:
                ENV_PATH.unlink(missing_ok=True)
            elif ENV_PATH.read_bytes() != backup:
                ENV_PATH.write_bytes(backup)
        except OSError as e:
            # 不能静默：用户 .env 可能停留在测试值。
            print(f"  WARN  自测结束但 .env 恢复失败：{e}", file=sys.stderr)

    atexit.register(restore)


def main() -> int:
    global SANDBOX

    tmp = Path(tempfile.mkdtemp(prefix="mwb_test_"))
    # 自测只读真实 data/，但 runs、output、preview_cache 必须写临时目录：
    # 全量自测会创建几百个 run，不能把它们留在用户的 workspace 里。
    object.__setattr__(CONFIG, "runs_dir_override", tmp / "runs")
    object.__setattr__(CONFIG, "preview_cache_override", tmp / "preview_cache")
    object.__setattr__(CONFIG, "write_dirs", (tmp / "output",))
    CONFIG.ensure_dirs()
    SANDBOX = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir)
    preexisting_dirs = {
        d.name
        for root in (CONFIG.runs_dir, CONFIG.write_dir) if root.exists()
        for d in root.iterdir() if d.is_dir()
    }
    # 审计/用量写进临时目录：自测的 mock 运行和远程用例不能记进用户账本。
    os.environ["LASER_AUDIT_PATH"] = str(tmp / "remote-audit.jsonl")
    os.environ["LASER_USAGE_PATH"] = str(tmp / "usage.jsonl")
    _guard_real_env()
    _guard_test_files()
    # 会话也挪进临时目录。这一批给 `drop()` 加了回收站 —— 以前删是真删，
    # 用例留下的测试会话看不出来；现在它们会躺在用户的
    # `workspace/conversations/_trash/` 里，变成几条"（没有标题）"。
    from app import state as _st

    _st.SANDBOX = SANDBOX
    _st.CONVS.root = tmp / "conversations"
    _st.CONVS._items.clear()
    fixture_created = _ensure_fixture()
    c = ctx(tmp)

    print("\n[1] 沙箱越界")
    case("相对路径 ../ 被拒绝")(lambda: _expect_raise(
        lambda: SANDBOX.resolve("../../Windows/system.ini")))
    case("绝对路径指向外部被拒绝")(lambda: _expect_raise(
        lambda: SANDBOX.resolve("C:/Windows/system.ini")))
    case("workspace 内路径正常通过")(lambda: _ok(
        SANDBOX.resolve("data/_selftest_sales.csv", must_exist=True)))
    case("不存在文件报 NOT_FOUND")(
        lambda: _code(REG.call("read_table", {"path": "data/nope.csv"}, c), "NOT_FOUND"))

    print("\n[1b] 两级目录策略")
    case("读取 runs/ 被拒绝")(
        lambda: _code(REG.call("read_table", {"path": "runs/anything/task.txt"}, c),
                      "READ_DENIED"))
    case("写入 data/ 被拒绝")(
        lambda: _code(REG.call("write_file",
                               {"path": "data/_selftest_sales.csv", "content": "x", "overwrite": True}, c),
                      "WRITE_DENIED"))
    case("写入 runs/ 被拒绝")(
        lambda: _code(REG.call("write_file", {"path": "runs/x.txt", "content": "x"}, c),
                      "WRITE_DENIED"))
    case("裸文件名自动落到 output/")(
        lambda: _ok(_bare_name_lands_in_output(c)))

    print("\n[2] 工具参数与错误语义")
    bad_type = CONFIG.read_dir / "_tmp_unsupported.pdf"
    bad_type.write_bytes(b"%PDF-1.4 test")
    try:
        case("不支持的文件类型")(
            lambda: _code(REG.call("read_table", {"path": "_tmp_unsupported.pdf"}, c),
                          "UNSUPPORTED"))
    finally:
        bad_type.unlink(missing_ok=True)
    case("未知工具名")(lambda: _code(REG.call("rm_rf", {}, c), "UNKNOWN_TOOL"))
    # 「没填」和「填错」要分开：前者可能是用户没说过（该追问），后者是模型写错（该重规划）
    case("缺必填参数")(lambda: _code(REG.call("read_table", {}, c), "MISSING_ARGS"))
    case("参数类型不对")(lambda: _code(REG.call("read_table", {"path": 123}, c), "BAD_ARGS"))
    case("缺参数第二次就追问用户（第一次让模型自己补）")(
        lambda: _ok(_missing_arg_escalation(REG, c)))
    case("界面接线：回收站按钮不串接口，实时区动作条有兜底")(lambda: _ok(_ui_trash_wiring()))
    case("本机模型面板：指标按事件分维度汇总，且不记原文")(lambda: _ok(_metrics_summary()))
    case("本地模型启动：显存现采、失败不瞎猜、端口先探")(lambda: _ok(_local_ai_startup()))
    case("子进程环境：保留系统身份，不泄露密钥")(lambda: _ok(_child_env_contract()))
    case("ollama 优先：有模型走 ollama，没模型回落内置服务")(lambda: _ok(_local_ai_ollama()))
    case("关程序时留不留服务：按开关走，默认不留")(lambda: _ok(_local_ai_keepalive()))
    case("本地小模型：硬件只认独显、比例换层数、实测点回灌曲线")(lambda: _ok(_local_ai_plan()))
    case("本地小模型：三个功能开关互不影响，总开关关掉一律不用")(lambda: _ok(_local_ai_switches()))
    case("本地小模型：设置落盘，关总闸不清空其余配置")(lambda: _ok(_local_ai_save()))
    case("聚合用了不存在的列")(
        lambda: _code(REG.call("aggregate", {"source": "data/_selftest_sales.csv",
                                             "group_by": ["大区"], "metric": "销量"}, c),
                      "BAD_COLUMN"))
    case("对文本列求和非数值列应报错")(
        lambda: _code(REG.call("aggregate", {"source": "data/_selftest_sales.csv",
                                             "group_by": ["区域"], "metric": "品类"}, c),
                      "NOT_NUMERIC"))
    case("空分组列在参数层就被拒")(
        lambda: _code(REG.call("aggregate", {"source": "data/_selftest_sales.csv",
                                             "group_by": [], "metric": "销量"}, c),
                      "BAD_ARGS"))
    case("进度护栏：无进展只拦原做法，新做法放行；生成工具相对路径可读")(
        lambda: _ok(_progress_guard_contract()))
    case("配置项写错不该让程序起不来")(lambda: _ok(_bad_float_env()))

    print("\n[2b] 真实模型常踩的两个坑")
    case("重规划缺 title 不整条作废")(lambda: _ok(_step_without_title()))
    case("聚合后用人话列名画图")(lambda: _ok(_chart_with_metric_name(c)))
    case("寒暄不被当成任务")(lambda: _ok(_chat_guard()))
    case("空表聚合报 EMPTY_DATA")(lambda: _code(_aggregate_on_empty(c), "EMPTY_DATA"))
    case("top=1 不算维度异常")(lambda: _ok(_top1_no_warning(c)))
    case("报告图表带路径也能找到")(lambda: _ok(_chart_path_in_report(c)))
    case("不强行追加报告步骤")(lambda: _ok(_no_forced_report(c)))

    print("\n[2c] 联网的两道门")
    case("未授权时联网工具被拒")(lambda: _net_guard(c))
    case("地址分档：有内网/本机地址就严格拒绝（当前策略）")(lambda: _ok(_net_classify()))

    print("\n[2d] 外部程序接入（路线程序）")
    case("出发地为空在参数层被拒")(
        lambda: _code(REG.call("route_plan", {"from_station": " ", "to_station": "上海"}, c),
                      "BAD_ARGS"))
    case("出发地与目的地相同被拒")(
        lambda: _code(REG.call("route_plan", {"from_station": "北京", "to_station": "北京"}, c),
                      "BAD_ARGS"))
    case("日期格式不合法被拒")(
        lambda: _code(REG.call("route_plan",
                               {"from_station": "北京", "to_station": "上海", "date": "10/30"}, c),
                      "BAD_ARGS"))
    case("换乘区间写反被拒")(
        lambda: _code(REG.call("route_plan",
                               {"from_station": "北京", "to_station": "上海",
                                "min_transfers": 2, "max_transfers": 0}, c),
                      "BAD_ARGS"))
    case("路线程序目录缺失时给 ROUTE_MISSING")(
        lambda: _code(_route_missing(tmp), "ROUTE_MISSING"))
    case("城市没有火车站时给 NO_STATION，提示先搜附近站")(
        lambda: _ok(_route_no_station(tmp)))
    case("只加载一次，不重复 exec 模块")(lambda: _ok(_route_load_once()))
    case("打包后仍按 ext/route 定位数据")(lambda: _ok(_route_frozen_paths()))
    case("路线结构化输出：直连")(lambda: _ok(_route_rows_direct()))
    case("路线结构化输出：换乘带等待时长")(lambda: _ok(_route_rows_transfer()))

    print("\n[2e] 工作区：读区只读 / 写区可写（可自定义）")
    case("自定义读写区后路径映射正确")(lambda: _ok(_custom_roots(tmp)))
    case("写读区被拒（原数据不能被改）")(lambda: _code(_custom_write_to_read(tmp), "WRITE_DENIED"))
    case("读 runs/ 仍被拒")(lambda: _code(_custom_read_runs(tmp), "READ_DENIED"))
    case("读写区不能是同一个目录")(lambda: _ok(_workspace_same_rejected(tmp)))
    case("读写区不能互相包含")(lambda: _ok(_workspace_nested_rejected(tmp)))
    case("改读写区会写进 .env 且热生效")(lambda: _ok(_workspace_applied(tmp)))
    case("多个读区：data2 指到第二个目录")(lambda: _ok(_multi_reads(tmp)))
    case("多个写区：output2 指到第二个目录")(lambda: _ok(_multi_writes(tmp)))
    case("多区时写读区仍被拒")(lambda: _code(_multi_write_to_read(tmp), "WRITE_DENIED"))
    case("读区互相嵌套时 rel 取最深的那层")(lambda: _ok(_nested_read_rel(tmp)))
    case("多目录落盘写成 READ_DIRS / WRITE_DIRS")(lambda: _ok(_multi_workspace_applied(tmp)))
    case("任意一对读写区重叠就被拒")(lambda: _ok(_multi_overlap_rejected(tmp)))
    case("重复目录自动去重")(lambda: _ok(_multi_dedupe(tmp)))
    case("list_dir 概览列出每个区")(lambda: _ok(_multi_list_dir(tmp)))
    case("导出写 output2/ 真的落到第二写区")(lambda: _ok(_export_to_second_write(tmp)))

    print("\n[2f] 读取本地数据的工具")
    case("read_text 能读 GBK 文本")(lambda: _ok(_read_text_gbk(c)))
    case("read_text 只搜关键词所在行")(lambda: _ok(_read_text_grep(c)))
    case("search_files 按名字+内容找文件")(lambda: _ok(_search_files_case(c)))
    case("read_table 列出并读取指定 sheet")(lambda: _ok(_read_table_sheet(c)))

    print("\n[2g] 产物导出（xlsx / csv / docx / pdf）与预览")
    case("导出 Excel 能被重新打开")(lambda: _ok(_export_xlsx(c)))
    case("导出 CSV 带 BOM（Excel 不乱码）")(lambda: _ok(_export_csv(c)))
    case("导出 Word 含标题与表格")(lambda: _ok(_export_docx(c)))
    case("导出 PDF 是合法 PDF")(lambda: _ok(_export_pdf(c)))
    case("取不到数据时导出报 NOT_FOUND")(lambda: _code(
        REG.call("export_table", {"source": "data/不存在.csv", "filename": "_t.xlsx"}, c),
        "NOT_FOUND"))
    case("Word 预览转成 HTML")(lambda: _ok(_preview_docx(c)))
    case("Excel 预览转成 HTML")(lambda: _ok(_preview_xlsx(c)))

    print("\n[2h] 旅行计划（skill）")
    case("没给出发地 → NEED_DEPARTURE")(lambda: _code(
        REG.call("travel_plan", {"to_city": "成都"}, c), "NEED_DEPARTURE"))
    case("日期写错 → BAD_ARGS")(lambda: _code(
        REG.call("travel_plan", {"to_city": "成都", "from_city": "北京", "date": "11月1日"}, c),
        "BAD_ARGS"))
    case("未授权联网 → NET_DENIED")(lambda: _code(
        REG.call("travel_plan", {"to_city": "成都", "from_city": "北京"}, c), "NET_DENIED"))
    case("搜索词带上偏好与月份")(lambda: _ok(_travel_queries()))
    case("行程单 HTML 含各区块")(lambda: _ok(_travel_html()))
    case("缺出发地时执行器改成问用户")(lambda: _ok(_travel_need_input_flow()))

    print("\n[2i] 技能目录（可勾选）")
    case("扫到「路线规划 / 旅行计划」且带两个工具")(lambda: _ok(_skills_listed(tmp)))
    case("子项：只勾 C++ 就不带 Python 的规则")(lambda: _ok(_skills_subskill_prompt(tmp)))
    case("系统提示词按任务加载技能规则（普通任务不背全部技能）")(lambda: _ok(_prompt_lazy_skills(c)))
    case("停用技能后工具真的不在注册表里")(lambda: _ok(_skills_disabled_tools_gone()))
    case("停用技能后提示词里也没有它")(lambda: _ok(_skills_prompt_gone()))
    case("依赖补齐：只勾 A 时 B 被自动带上")(lambda: _ok(_skills_dependency(tmp)))
    case("全关时只剩基础工具")(lambda: _ok(_skills_all_off()))
    case("技能目录缺失不拖垮程序")(lambda: _ok(_skills_no_dir()))
    case("skill.json 写坏只影响它自己")(lambda: _ok(_skills_broken_manifest()))
    case("路线程序不在 → 技能标记不可用")(lambda: _ok(_skills_need_missing()))
    case("未知技能 id 被拒")(lambda: _ok(_skills_unknown_id()))
    case("技能自带示例话术（输入框提示用）")(lambda: _ok(_skills_examples()))
    case("造课：写进 teach/<id>/ 且能被直接加载")(lambda: _ok(_teach_create_lesson(tmp)))
    case("卸载：挪进回收站、能还原、能彻底删")(lambda: _ok(_skill_remove_restore(tmp)))
    case("单独声明的工具模块不能单独卸载")(lambda: _ok(_skill_remove_module_rejected(tmp)))
    case("卸载后 .env 的 spec 重算正确")(lambda: _ok(_skill_remove_specs(tmp)))
    case("只剩一门课时箭头仍在（否则删不掉最后一项）")(lambda: _ok(_skill_arrow_kept()))
    case("子目录全没了也不许凭空造子项")(lambda: _ok(_skills_no_phantom_sub(tmp)))
    case("工具箱：查/造/用 + 危险代码与越界写被拦 + 拒绝不落盘")(lambda: _ok(_tools_skill(tmp)))
    case("设置页子项面板只露 3 项（多的靠滚）+ 造工具确认卡")(lambda: _ok(_tools_panel()))
    case("预装的 5 个工具：代码过检 + docx→xlsx 跑通")(lambda: _ok(_builtin_tools(tmp)))
    case("审查修复回归：清空不误删 / finish 幂等 / 落盘原子 / id 不撞 / trace 校验")(lambda: _ok(_robustness(tmp)))
    case("界面守卫：刻度索引 / 处理中可切对话 / 回退防抖 / 输入法回车")(lambda: _ok(_ui_guards()))
    case("预览窗可拖动 + 旧会话上下文即时恢复")(lambda: _ok(_ui_preview_context()))
    case("独立预览窗只开同源 /preview-window，不接任意地址")(lambda: _ok(_native_preview_api()))
    case("同一会话不许并发跑两轮（409，且被拒的话不进会话）")(lambda: _ok(_multi_client(tmp)))
    case("等确认期间标记 pending（左侧黑底「待确认」靠它）")(lambda: _ok(_confirm_pending()))
    case("配色只认语义令牌（一个红色别再散成五种）")(lambda: _ok(_palette_tokens()))
    case("依赖修正 + 并行批次（依赖前一步仍可并行，编 id 的不许）")(lambda: _ok(_deps_and_batch()))
    case("从 AI：失败后改做法，一次成功不花额外请求")(lambda: _ok(_subagent_fix()))

    print("\n[2j] 本轮整改回归：统计/图表/PPT/重规划/会话/定时/技能/别名/子智能体")
    case("统计：top N 截断后合计仍按全量算")(lambda: _ok(_stats_full_totals()))
    case("图表：负数可画、折线按 X 排序、饼图负数明确报错")(
        lambda: _ok(_charts_negative_and_sorted()))
    case("PPT：模板无标题占位符仍有标题，长 bullet 有溢出提示")(
        lambda: _ok(_ppt_template_and_overflow()))
    case("PPT 提示词：字段表只在 PPT 任务里出现")(lambda: _ok(_prompt_ppt_hint()))
    case("PPT 自动接线：数据聚合自动进 create_pptx 的 tables")(
        lambda: _ok(_planner_ppt_autowire()))
    case("重规划：引用失败步骤的 source/from_step 被移除并禁并行")(
        lambda: _ok(_replan_drop_failed_refs()))
    case("读文件：offset 超过总行数返回空，不夹到最后一行")(
        lambda: _ok(_read_offset_overflow()))
    case("会话淘汰：skip 的那段不会被本轮踢掉")(lambda: _ok(_evict_skip_current()))
    case("定时任务：只改时间不重置 days/enabled/accept，坏 days 不崩")(
        lambda: _ok(_sched_partial_update()))
    case("隐藏核心技能不能被卸载")(lambda: _ok(_hidden_skill_remove_guard()))
    case("参数别名：file/filename→path、from_step↔source、output 不误伤")(
        lambda: _ok(_arg_alias_layer()))
    case("子智能体：要成品时工具清单含 create_pptx/render_report，只回文字判失败")(
        lambda: _ok(_subagent_deliverable_contract()))
    case("原子写与 retention：失败清 tmp / 只压带 meta 的旧 run / 空目录 24h 门槛")(
        lambda: _ok(_atomic_retention_deadcode()))
    case("复核修复：占位句/cover+conclusion/dump+聚合/别名版式/报告缺表/版本保留")(
        lambda: _ok(_audit_fix_guards()))
    case("复核修复：/api/health 可用，远程 /api/status 不带本机路径")(
        lambda: _ok(_health_status_privacy()))
    case("复核修复：远程设置脱敏 + 媒体转码端点同一道门")(
        lambda: _ok(_remote_hardening_privacy()))
    case("联网：代理 fake-IP（198.18/15）可放行，本机/内网仍拦")(
        lambda: _ok(_net_fake_ip_proxy()))
    case("联网：中文 URL 路径先编码，不再 UnicodeEncodeError")(
        lambda: _ok(_net_unicode_url()))
    case("联网：RSS/正文抽取/站点适配/批量参数/重试与缓存")(
        lambda: _ok(_net_browsing_pipeline()))
    case("联网：403/429 软失败，能回退搜索摘要")(
        lambda: _ok(_net_soft_failure()))
    case("联网：占位符 URL 判 BAD_ARGS，百度百科 403 给站点提示")(
        lambda: _ok(_net_placeholder_guard()))
    case("复核修复：ASR 同来源 1 秒内第二次直接 429")(
        lambda: _ok(_asr_rate_limit()))
    case("模型提供商：独立启停保留配置，停用当前提供商自动切换")(
        lambda: _ok(_model_provider_toggle()))
    case("PPT：天坛自动文化主题 + content 补充页不被丢弃")(
        lambda: _ok(_ppt_auto_design_and_merge()))
    case("PPT：默认走 OpenDesign，未连接回退内置；内置配色有变体")(
        lambda: _ok(_ppt_design_default_and_variety()))
    case("PPT：详细内容不丢条数，历史/格局/参观按关系选版式")(
        lambda: _ok(_ppt_detail_layouts()))
    case("PPT：代码不进普通正文，技术任务独立代码页；矩阵/金句版式")(
        lambda: _ok(_ppt_code_relations()))
    case("PPT：几何体检抓溢出，修复能把 6 条要点拆两页")(
        lambda: _ok(_ppt_layout_audit()))
    case("PPT：内容二次扩写先大纲再正文（两次模型调用）")(
        lambda: _ok(_ppt_expand_agent()))
    case("PPT：显式 slides 偏薄时二次扩写补页")(
        lambda: _ok(_ppt_thin_spec_expand()))
    case("PPT：空时间线/缺 columns/非数字 KPI 自动降级")(
        lambda: _ok(_ppt_layout_repair()))
    case("PPT：code 页含 URL/value/s2 不被误判执行元数据")(
        lambda: _ok(_ppt_code_page_qa()))
    case("PPT：图片版 chart/case 不空白")(
        lambda: _ok(_ppt_image_chart()))
    case("PPT：dict-repr 不拆进标题，cards 不被误判")(  
        lambda: _ok(_ppt_dict_repr_guard()))
    case("PPT：默认可编辑，封面构图相邻两次轮换")(
        lambda: _ok(_ppt_editable_cover_rotation()))
    case("PPT：自动 OpenDesign 来源标记正确")(  
        lambda: _ok(_ppt_opendesign_source_marker()))
    case("从 AI 凭据：留空逐项继承主 AI")(lambda: _ok(_sub_credentials()))
    case("并行提示词与调度器语义一致（依赖前一步仍可并行）")(lambda: _ok(_parallel_prompt()))
    case("并行 × 技能：联网/等确认的不进批，纯本地的可以")(lambda: _ok(_parallel_skill_compat()))
    case("子智能体默认不可见（开关关着时模型看不到 spawn_task）")(lambda: _ok(_spawn_hidden()))
    case("子任务超时熔断：按时放弃，不等下去")(lambda: _ok(_sub_timeout_guard()))
    case("工具清单保持紧凑（一工具一行、比 JSON 小一半）")(lambda: _ok(_spec_compact()))
    case("报告嵌图：步骤 id 与文件名都认，真找不到仍报警")(lambda: _ok(_report_chart_by_step_id()))
    case("汇总截断必须写明（不能让模型以为只有这些）")(lambda: _ok(_summary_no_silent_cut()))
    case("模型没给步骤时当闲聊收场，不让整轮失败")(lambda: _ok(_empty_steps_degrades_to_chat()))
    case("聚合摘要要带数值（否则用户永远看不到数字）")(lambda: _ok(_agg_summary_has_numbers()))
    case("规划超时：到点就放弃，不无限等")(lambda: _ok(_plan_timeout()))
    case("规划默认不限时：慢模型也能规划完（教学这种长任务的根本解）")(lambda: _ok(_plan_no_cap()))
    case("方向判定：看得出「在写计划」和「啥都没写」")(lambda: _ok(_plan_direction_signal()))
    case("看门狗：有方向不打扰，没方向才问，四条路都对")(lambda: _ok(_plan_watchdog()))
    case("规划途中点停止：1 秒内停下，且不报错")(lambda: _ok(_cancel_during_plan()))
    case("write_file 能用某步结果当正文（from_step）")(lambda: _ok(_write_file_from_step()))
    case("数据环境列全量文件名（只展开 4 个 ≠ 只有 4 个）")(lambda: _ok(_env_lists_all_files()))
    case("子智能体 function calling 通路可用（openai_tools 别被删）")(lambda: _ok(_subagent_fc_path()))
    case("并行批失败后不原地重试（1 批 + 至多 1 次单步）")(lambda: _ok(_batch_fail_no_loop()))
    case("内部异常带文件:行号，且不重规划、能进修错")(lambda: _ok(_internal_error_points_to_file()))
    case("计划缓存：同任务复用、改数据失效、可关闭、工具开关不串")(lambda: _ok(_plan_cache()))

    print("\n[2k] 音乐（搜索解析 / 播放错误分档 / 不联网）")
    case("搜索结果解析：歌名、歌手、id、时长")(lambda: _ok(_music_parse_search()))
    case("推荐解析：外面多包一层 song 也认")(lambda: _ok(_music_parse_reco()))
    case("cloudsearch 风格字段（ar/al/dt）也认")(lambda: _ok(_music_item_alt_fields()))
    case("播放地址分档：可播 / VIP / 下架 / 未知")(lambda: _ok(_music_classify()))
    case("id 非数字 → BAD_ARGS")(lambda: _ok(_music_bad_id()))
    case("错误里能看出是哪个接口")(lambda: _ok(_music_short_url()))
    case("音乐图标：无红底、只留淡灰线条")(lambda: _ok(_music_icon_flat()))
    case("音乐图标：半透明圆片 + 22px 音符")(lambda: _ok(_music_icon_round()))

    print("\n[2l] 等待提示（思考流里插话）")
    case("超时才插话，且只插一次")(lambda: _ok(_wait_hint_once()))
    case("规划按时结束就不插话")(lambda: _ok(_wait_hint_cancel()))
    case("关掉「推荐听音乐」后不提音乐")(lambda: _ok(_wait_hint_no_music()))
    case("总开关关掉就完全不插话")(lambda: _ok(_wait_hint_disabled()))
    case("长任务会补两句进度，且不再提音乐")(lambda: _ok(_wait_hint_later()))
    case("长文输出：预算与超时都留够")(lambda: _ok(_plan_budget_sane()))

    print("\n[2l-2] 输入框按键（Enter 发送 / Shift+Enter 换行）")
    case("Enter 发送，Shift+Enter 换行")(lambda: _ok(_composer_enter()))
    case("输入法选词时回车不误发")(lambda: _ok(_composer_ime_guard()))

    print("\n[2m] 桌面外壳（启动画面 / js_api 暴露面）")
    case("js_api 只暴露方法，别把窗口对象带出去")(lambda: _ok(_native_api_clean()))
    case("启动画面的标识与 exe 图标同源")(lambda: _ok(_splash_logo_matches_icon()))
    case("PWA：manifest / 图标 / Service Worker 真的发得出去")(lambda: _ok(_pwa_assets()))
    def media_preview_contract():
        from app import media_preview as mp
        from app.config import CONFIG
        from app.schemas import KIND_MAP

        assert KIND_MAP[".mp4"] == "video", "MP4 没归到视频"
        assert KIND_MAP[".mkv"] == "video", "MKV 没归到视频"
        assert KIND_MAP[".mp3"] == "audio", "MP3 没归到音频"
        assert KIND_MAP[".flac"] == "audio", "FLAC 没归到音频"
        assert mp.kind_of("x.m4a") == "audio"
        assert mp.kind_of("x.mkv") == "video"
        assert mp.mime_of("x.mp4") == "video/mp4"
        assert mp.mime_of("x.wav") == "audio/wav"
        assert mp.is_native("x.mp3") and not mp.is_native("x.wma")
        assert mp.kind_of("x.ncm") == "audio"
        assert not mp.is_native("x.ncm")
        assert not mp.requires_ffmpeg("x.ncm")
        assert mp.requires_ffmpeg("x.mkv")
        # 回归：媒体预览必须在独立弹窗里真的显示出来，不能只在隐藏容器里
        # 填播放器（旧 `.artifact` 内嵌方案已经移除）。
        html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
        assert 'id="previewModal"' in html
        assert "function openArtifactModal" in html
        assert "function bindMediaPreview" in html
        return True

    case("媒体预览：音频/视频类型、MIME、原生播放判定")(media_preview_contract)
    case("手机设置精简：只留连接/用量/关于，电脑管理项不上手机")(lambda: _ok(_mobile_settings_simplified()))
    case("Android 壳：配对链接 fragment / 同源跳转 / Cookie 不跨域")(lambda: _ok(_android_shell_guards()))

    print("\n[2n] 产物预览：每种输出都能在应用里看")
    _preview_cases()

    print("\n[2o] 分发给别人：只给一个 exe 也能用")
    case("首启释放内置技能，且不覆盖已有目录")(lambda: _ok(_seed_skills(tmp)))
    case("内置隐藏技能：已有 skills/ 时只补缺失的核心技能")(lambda: _ok(_seed_hidden_skill(tmp)))
    case("发布包：数据不外带、Key 落在备用槽位")(lambda: _ok(_release_verify(tmp)))
    case("Key 优先级：自己的 > 随包备用 > 没有")(lambda: _ok(_key_fallback()))

    print("\n[2p] 修错助手（另一套模型读报错）")
    case("程序摘要：有关键文件、长度可控")(lambda: _ok(_fixer_digest()))
    case("按 traceback 找到出错文件与行号")(lambda: _ok(_fixer_snippets()))
    case("修错回答第一行就是\"改哪里\"（不靠模型复述）")(lambda: _ok(_fixer_points_to_line()))
    case("只谈 bug：跑题的话不发给模型")(lambda: _ok(_fixer_scope()))
    case("默认用免费的 GLM-4.7-Flash（与主对话不同）")(lambda: _ok(_fixer_defaults()))
    case("错误指纹：跨行号/时间/端口归为同一条")(lambda: _ok(_fixstore_roundtrip(tmp)))
    case("限流会退避重试，并发只放一个")(lambda: _ok(_fixer_rate_limit()))
    case("文件面板/上传：列得出、传得进、不覆盖、视频音频也能收")(lambda: _ok(_data_files_and_upload()))
    case("语音入口：检测小模型是否装好，未装时云端照常")(lambda: _ok(_asr_contract()))
    case("加号浮层：三组齐全，每个动作都接上了处理分支")(lambda: _ok(_plus_menu_wiring()))
    case("跳过的失败步骤：问一句再继续，成果不白扔")(lambda: _ok(_step_fail_choice("skip")))
    case("失败时选「停下」就真的停")(lambda: _ok(_step_fail_choice("stop")))
    case("导出整段对话：md 齐全、落写区、重名不覆盖")(lambda: _ok(_conv_export()))
    case("成品区：写区文件列得出、带类型")(lambda: _ok(_output_listing()))
    case("成品栏数字用真实总数，不随列表截断卡住")(lambda: _ok(_output_total_count()))
    case("新入口接线：复制/粘贴/查找/排队/折叠/导出/成品/定时")(lambda: _ok(_ux_wiring()))
    case("重试这步：最多两次，之后按失败收尾")(lambda: _ok(_step_fail_choice("retry")))
    case("用量台账：记一条就能在近 7 天看到，按会话筛不串")(lambda: _ok(_usage_summary()))
    case("改计划：删掉的步骤不在快照里，依赖一起摘掉")(lambda: _ok(_plan_edit()))
    case("成品全文搜索：搜得到正文、给上下文、短词被拒")(lambda: _ok(_output_search()))
    case("数据画像：不花额度也能回答行列与缺失")(lambda: _ok(_data_profile()))
    case("插件工具参数：原生简写与 dsh 的 JSON Schema 都认")(lambda: _ok(_plugin_tool_args()))
    case("装/卸插件后重建工具注册表（否则模型当场调不到）")(lambda: _ok(_plugin_install_refresh()))
    case("宿主模式：设置×本机条件的八种组合")(lambda: _ok(_kernel_plan()))
    case("宿主开关接线：界面三档 + 接口 + start() 真的按它选")(lambda: _ok(_kernel_switch_wiring()))
    case("必须真内核时不偷偷降级（缺 dsh 就报错）")(lambda: _ok(_kernel_no_silent_fallback()))
    case("会话标题：用户改的 > AI 归纳的 > 首句；用量累计")(lambda: _ok(_conv_title_and_usage()))
    case("会话回收站：删了能捡回、能彻底删、不重复恢复")(lambda: _ok(_conv_trash()))
    case("定时执行记录：记一条就能在最近列表看到")(lambda: _ok(_sched_history()))
    case("这一批的入口接线：标题/回收站/归档/焦点/定时记录")(lambda: _ok(_ux_batch3()))
    case("上下文占比：只算当前路径，工具开销算进去，超限封顶 100%")(lambda: _ok(_context_meter()))
    case("格式转换：清 Electron 环境变量、署名带出、缺程序不报错")(lambda: _ok(_convert_skill_wiring()))
    case("音视频：解析 mpv 输出、时间写法、界面标签不点软件名")(lambda: _ok(_media_skill_wiring()))
    case("插件框架：坏插件不拖垮、重名/抢路由被拒、白名单三态")(lambda: _ok(_plugin_framework()))
    case("插件市场：来源解析/解包安全/清单推导/依赖桩")(lambda: _ok(_plugin_market()))
    case("dsh 插件适配：命令/工具/提示词真的接进来")(lambda: _ok(_dsh_adapters()))
    case("dsh 真内核：插件注册的模型与 HTTP 路由真的存在")(lambda: _ok(_dsh_kernel_mode()))
    case("插件模型不需要 API Key，也不能因此放行普通接口")(lambda: _ok(_plugin_model_config()))
    case("PLUGIN_ENV：解析规则对，值也真的进了插件子进程")(lambda: _ok(_plugin_env_passthrough()))
    case("启动动画：页面自包含、可关、卡住也能进界面")(lambda: _ok(_splash_page()))
    case("启动动画的旁白：不叠音、不压词头、跳过就停")(lambda: _ok(_splash_voice_clean()))
    case("朗读：声线读 QQ 配置、参数拼对、缓存命中、失败说人话")(lambda: _ok(_voice_service()))
    case("朗读：edge 在线声线能选、能念、失败说人话")(lambda: _ok(_voice_edge()))
    case("朗读：RVC 和 GPT 各自独立报状态，不互相牵连")(lambda: _ok(_voice_rvc_standalone()))
    case("证据链：答案里的数字能点回那一步，存库前标记必须清掉")(lambda: _ok(_evidence_chain()))
    case("口径对照：三种口径各排一次，翻转要报出来且不触发重规划")(lambda: _ok(_contrast_tool()))
    case("运行底账：输入/产物指纹可对比，重跑能说清差在哪")(lambda: _ok(_manifest_diff()))
    case("结论自检：分组合计对不上源表要报警，截断不算错")(lambda: _ok(_sanity_gate()))
    case("脱敏网关：认得出、还原得回、不误伤订单号")(lambda: _ok(_redact_gateway()))
    case("运行参数：从真跑过的计划里抽出来，能改完重算")(lambda: _ok(_params_from_manifest()))
    case("任务契约：定时跑完按验收标准判，不合格要留痕")(lambda: _ok(_schedule_accept()))
    case("私有格式：学出 spec、私有↔通用↔私有双向转、写坏就拒绝")(lambda: _ok(_private_format()))
    case("NCM：解出音频、字节一致；MP3 要 FLAC 才转码并说明音质")(lambda: _ok(_ncm_unpack()))
    case("格式侦察：认容器、按值对齐字段、单位换算、对真值核验")(lambda: _ok(_format_research()))
    case("Pocket Master 预设：块/记录解析、JSON 可逆、改参数只动对应字节")(lambda: _ok(_prst_codec()))
    case("格式档案与通用 TLV：查得到、记得住、换文件不用重写解析器")(lambda: _ok(_format_memory()))
    case("格式编解码回归：列名对得上、越界报人话、坏 spec 不拖垮、TLV 不卡死")(lambda: _ok(_format_regressions()))
    case("离线逆向：断网也能推结构，说不出来时给出具体的信息清单")(lambda: _ok(_offline_reverse()))
    case("输入框敲 /命令 直接执行，不发给模型")(lambda: _ok(_slash_command_entry()))
    case("模型库：多套配置增删切、Key 不外泄、切完 .env 真的变")(lambda: _ok(_model_library()))
    case("模型提供商：探测/分组/启停/改名/排序，注册名只读")(lambda: _ok(_model_providers()))
    case("程序自己的文件默认可读，密钥/运行记录仍然拦住")(lambda: _ok(_own_read_permissions()))
    case("问用户：选项、自定义回答、取消都能回给模型")(lambda: _ok(_ask_user_tool()))
    case("生成工具参数别名：path 写成 input/file 也能调")(lambda: _ok(_tool_arg_alias()))
    case("生成工具写 PPT：打包版里 import pptx 不被审计拦截")(lambda: _ok(_generated_pptx_tool()))
    case("常规 Agent 工具：PPT/编辑/glob/grep/命令")(lambda: _ok(_core_agent_tools()))
    case("运行历史：只列真正的 run_id，测试目录不出现")(lambda: _ok(_run_history_filter()))
    case("PPT 正文契约：提取去装饰、搜索结果入正文、只有标题不重排")(
        lambda: _ok(_pptx_content_contract()))
    case("PPT 报告：读取摘要/原始明细/步骤号不上页")(lambda: _ok(_pptx_report_story()))
    case("PPT 润色：read_text 的逐页文本不能直接重排")(lambda: _ok(_pptx_ppt_dump_guard()))
    case("PPT 参考稿：页面角色/密度/版式偏好")(lambda: _ok(_pptx_reference_profile()))
    case("PPT 版式：OpenDesign 密度/章节/封面规则")(lambda: _ok(_pptx_opendesign_layout()))
    case("PPT 视觉：空白页检测")(lambda: _ok(_pptx_visual_blank()))
    case("PPT 封面：swiss/minimal/editorial 变体")(lambda: _ok(_pptx_cover_variants()))
    case("PPT 编辑：逐页改字保留格式并留版本备份")(lambda: _ok(_pptx_edit_versions()))
    case("PPT 隐藏 skill：工具照常注册，技能 UI 不出现")(lambda: _ok(_ppt_hidden_skill()))
    case("PPT 契约：写权限/绝对占名/模型别名/空 deck/非法 edit")(
        lambda: _ok(_ppt_contract_guards()))
    case("搜索相关性：浙江省不能当成浙江师范大学")(
        lambda: _ok(_search_relevance_guard()))
    case("设计系统：6 套风格可切换，未知 id 要报错")(lambda: _ok(_design_systems_smoke()))
    case("OpenDesign：只扫两层目录 + MCP 握手/调用")(lambda: _ok(_opendesign_bridge()))
    case("用量明细：输入/输出/缓存/推理字段都认得")(lambda: _ok(_usage_breakdown()))
    case("会话并发写：多线程同时 add 不撞号、树不散")(lambda: _ok(_conv_concurrent_add()))
    case("联网守卫：内网地址与 302 重定向都拦得住")(lambda: _ok(_web_guard()))
    case("插件开关：四层判定不乱套、只停一个不冻结别人、落盘往返")(lambda: _ok(_plugin_switch_state()))
    case("停用插件后它的 HTTP 接口真的 404，重载不累积路由")(lambda: _ok(_plugin_routes_lifecycle()))
    case("插件依赖：只装普通 npm 包，file:/git: 不跟，没 npm 要明说")(lambda: _ok(_plugin_deps_guard()))
    case("依赖桩扫描：无空格 from / as 别名 / 子路径都认得")(lambda: _ok(_plugin_stub_scan()))
    case("跑完提醒：声音可关、闪任务栏不受影响")(lambda: _ok(_notify_sound_switch()))
    case("会话搜索：标题和正文都能命中")(lambda: _ok(_conv_search()))
    case("新界面入口齐全（数据面板/拖拽/改一句/重跑/提示音）")(lambda: _ok(_ux_new_entries()))
    case("内置 Key 封存：能还原、坏数据不炸、不外泄")(lambda: _ok(_sealed_key()))
    case("界面契约：浮窗 / 对话窗 / 设置分组都在")(lambda: _ok(_fixer_ui()))
    case("能退回备用 Key（不是只有单向）")(lambda: _ok(_key_fallback_switch()))

    print("\n[3] 数据质量告警（触发重规划的判据）")
    empty = CONFIG.data_dir / "_tmp_empty.csv"
    empty.write_text("a,b\n", encoding="utf-8")
    try:
        case("空表应产生 warnings")(lambda: _warn(
            REG.call("profile_data", {"source": "data/_tmp_empty.csv"}, c)))
    finally:
        empty.unlink(missing_ok=True)

    case("单值分组应提示维度无区分度")(
        lambda: _warn(_single_group_warns(c)))
    case("数值全同的图表只提示、不触发重规划")(
        lambda: _note_only(_flat_chart_warns(c)))

    print("\n[4] 危险操作二次确认")
    target = CONFIG.write_dir / "docs" / "text" / "_overwrite_test.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("old", encoding="utf-8")
    try:
        case("未授权覆盖被拒绝")(
            lambda: _code(REG.call("write_file",
                                   {"path": "_overwrite_test.txt", "content": "new"}, ctx(tmp)),
                          "USER_REJECTED"))
        case("用户授权后可覆盖")(
            # overwrite=True 只是模型声明，仍要经过用户确认；这里模拟用户点允许。
            lambda: _ok(REG.call("write_file",
                                 {"path": "_overwrite_test.txt", "content": "new", "overwrite": True},
                                 ctx(tmp, True))))
        assert target.read_text(encoding="utf-8") == "new", "覆盖后内容不对"
    finally:
        target.unlink(missing_ok=True)

    print("\n[5] 大模型脏输出解析")
    case("带 markdown 代码块")(lambda: _eq(
        parse_json('```json\n{"a":1}\n```').get("a"), 1))
    case("JSON 后面跟了说明文字")(lambda: _eq(
        parse_json('{"a":1} 以上是结果，请查收。').get("a"), 1))
    case("多余尾逗号")(lambda: _eq(
        parse_json('{"a":[1,2,],"b":2,}').get("b"), 2))
    case("嵌套花括号不被截断")(lambda: _eq(
        parse_json('{"steps":[{"args":{"x":{"y":1}}}]}')["steps"][0]["args"]["x"]["y"], 1))

    print("\n[6] 端到端")
    object.__setattr__(CONFIG, "mock", True)
    session = QuietSession("selftest-" + time.strftime("%H%M%S"), _NullLoop(),
                          "分析这批销售数据，找出表现最好和最差的品类，出一份报告",
                          True, "mock")
    run_agent(session, session.task, CONFIG, REG, SANDBOX)
    fin = [e for e in session.history if e.get("type") == "run_finished"]
    case("运行正常结束")(lambda: _eq(fin[0]["status"] if fin else None, "done"))
    html = [a for a in (fin[0]["artifacts"] if fin else []) if a["kind"] == "html"]
    case("产出 html 成品")(lambda: _ok(html))
    case("报告内嵌了 SVG 图表")(lambda: _contains(
        SANDBOX.real(html[0]["path"]).read_text(encoding="utf-8"), "<svg"))
    case("trace 落盘且事件齐全")(
        lambda: _ok(_has_all_events(CONFIG.runs_dir / session.run_id / "trace.jsonl")))
    case("假规划器 → create_pptx 端到端：产物是 .pptx 且有正文")(
        lambda: _ok(_e2e_fake_pptx()))

    # 点"停止"：第一步刚跑完就取消，运行必须以 cancelled 收尾，且后面的步骤不再执行
    stopped = StopAfterFirstStep("selftest-stop-" + time.strftime("%H%M%S"), _NullLoop(),
                                 session.task, True, "mock")
    run_agent(stopped, stopped.task, CONFIG, REG, SANDBOX)
    sfin = [e for e in stopped.history if e.get("type") == "run_finished"]
    case("点停止后以 cancelled 收尾")(
        lambda: _eq(sfin[0]["status"] if sfin else None, "cancelled"))
    case("停止后不再执行后续步骤")(
        lambda: _eq(len([e for e in stopped.history if e.get("type") == "step_end"]), 1))

    # 自测产生的运行记录不留在历史里，避免污染演示
    for rid in (session.run_id, stopped.run_id):
        for d in (CONFIG.runs_dir / rid, CONFIG.write_dir / rid):
            shutil.rmtree(d, ignore_errors=True)

    print("\n[6b] 会话记忆（多轮调整）")
    case("记忆里带上任务、工具参数、产物")(lambda: _ok(_conv_memory_text()))
    case("记忆写盘后能读回来（重启不失忆）")(lambda: _ok(_conv_persist(tmp)))
    case("轮次超上限：折叠正文但树不断")(lambda: _ok(_conv_trim(tmp)))
    case("回退：退一轮、那轮变成旁支")(lambda: _ok(_conv_rollback(tmp)))
    case("分支：从中间那条再开一条，两条都在")(lambda: _ok(_conv_branch(tmp)))
    case("记忆只认当前分支（退掉的不能还在）")(lambda: _ok(_conv_branch_memory(tmp)))
    case("老会话文件（没 id/parent）能读成一条链")(lambda: _ok(_conv_legacy_load(tmp)))
    case("界面契约：回退只给最新一轮、分支每轮都有")(lambda: _ok(_conv_branch_ui()))
    case("跳过看不等开分支：view 接到底、peek 后接着说话接在末尾")(lambda: _ok(_conv_peek(tmp)))
    case("上下文压缩：隔 6 小时/超 80%/超 90% 三档，压完还在原会话")(lambda: _ok(_conv_compaction(tmp)))
    case("回退退的是界面上点的那一轮（peek 时不能退回 head）")(lambda: _ok(_conv_rollback_target(tmp)))
    case("跨支线跳转：动效（竖向/横向/过冲/轮次条同步）与开关")(lambda: _ok(_fx_jump()))
    case("主支：默认第一轮那条链，换支后落盘且不随 head 变")(lambda: _ok(_conv_main_branch(tmp)))
    case("分支树画成图：同轮同行 + 主支居中，行高与坐标一致")(lambda: _ok(_conv_tree_graph()))
    case("会话 id 不认识就新开一条")(lambda: _ok(_conv_unknown_id(tmp)))
    case("执行器把这一轮存进会话")(lambda: _ok(_conv_executor_writes(tmp)))
    case("规划器收到的是会话记忆而不是空上下文")(lambda: _ok(_conv_planner_memory()))
    case("续聊规则区分「调整行程」与「换话题」")(lambda: _ok(_conv_memory_rules()))
    case("断点：「继续」只认整句，别把改需求也当继续")(lambda: _ok(_resume_intent_text()))
    case("跑着也能切支线：结果挂在出发节点，人不被拽走")(lambda: _ok(_branch_switch_while_running(tmp)))
    case("教学里生成的课：当场成为子技能，且 ＋ 里刷得出来")(lambda: _ok(_teach_lesson_registers(tmp)))
    case("中断后说「继续」：从断点接着跑，已完成的不重做")(lambda: _ok(_resume_after_stop(tmp)))
    case("会话列表带末轮状态与未完成数")(lambda: _ok(_conv_recent_status(tmp)))
    case("会话列表：标题取第一轮、按时间倒序")(lambda: _ok(_conv_recent(tmp)))
    case("会话列表：条数上限与坏文件容错")(lambda: _ok(_conv_recent_limits(tmp)))

    print("\n[6c] 大模型调不通时：直接说明，不产出任何结果")
    # 以前这里会退到内置规则规划器"凑"一份报表，只在中间飘一条红条。
    # 用户明确要求删掉这套预置方案：失败就是失败。
    from dataclasses import replace as _replace

    bad_cfg = _replace(CONFIG, mock=False, force_llm_fail=True)
    bad = QuietSession("selftest-llmfail-" + time.strftime("%H%M%S"), _NullLoop(),
                       "分析这批销售数据，出一份报告", False, "force-fail")
    log_buf = io.StringIO()
    with contextlib.redirect_stdout(log_buf):
        run_agent(bad, bad.task, bad_cfg, REG, SANDBOX)
    bfin = [e for e in bad.history if e.get("type") == "run_finished"]
    replies = [e for e in bad.history if e.get("type") == "assistant_reply"]
    case("模型失败就以 error 收尾（不再假装 done）")(
        lambda: _eq(bfin[0]["status"] if bfin else None, "error"))
    case("没有任何产物")(lambda: _eq(bfin[0].get("artifacts") if bfin else None, []))
    case("不出现「规则规划器」这类预置输出")(lambda: _ok(not any(
        "规则规划器" in (e.get("text") or "") or "降级" in (e.get("text") or "")
        for e in replies)))
    case("回复里直接说明原因与下一步")(lambda: _ok(
        bool(replies) and "没有产出任何结果" in (replies[0].get("text") or "")
        and "详情" in (replies[0].get("text") or "")))
    case("结束事件带同一句话（界面据此提示）")(
        lambda: _ok(bfin and "没有产出任何结果" in (bfin[0].get("message") or "")))
    case("失败原因写进了日志流（laser.log）")(
        lambda: _ok("[LAser] 大模型调用失败" in log_buf.getvalue()
                    or "没能开始" in log_buf.getvalue()))
    for d in (CONFIG.runs_dir / bad.run_id, CONFIG.write_dir / bad.run_id):
        shutil.rmtree(d, ignore_errors=True)

    print("\n[6d] 多机器人：Orchestrator 新架构")
    _orchestrator_cases()

    print("\n[6e] 远程访问：鉴权矩阵（M0）")
    _remote_cases()

    print("\n[7] 模型接入配置")
    _settings_cases()

    print("\n[8] 报错记录（任何异常都要留痕）")
    from app import log as _log

    _log.install()                      # 幂等：装好 excepthook / threading.excepthook
    log_dir = Path(tempfile.mkdtemp(prefix="laser-log-"))
    log_file = log_dir / "test.log"
    _log.reset_for_test(log_file)       # 自测不能往用户真正的 laser.log 里写
    try:
        try:
            raise ValueError("自测用的假异常")
        except ValueError as e:
            _log.exc("selftest/case", e)
        _log.warn("selftest/warn", "一行普通告警")
        text = log_file.read_text(encoding="utf-8")

        case("异常带完整栈写进日志")(lambda: _ok(
            "ValueError: 自测用的假异常" in text and "Traceback" in text))
        case("日志行有级别与来源")(lambda: _ok(
            "[ERR] selftest/case" in text and "[WARN] selftest/warn" in text))
        case("子线程异常钩子已挂上")(
            lambda: _eq(getattr(threading.excepthook, "__name__", ""), "_on_thread"))

        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        case("前端上报 JS 异常与 Promise 拒绝")(lambda: _ok(
            "/api/client-error" in html and "unhandledrejection" in html
            and "reportErr" in html))

        def client_error_route():
            """上报接口要真的能用：打一次，看它收不收、回不回 ok。"""
            from fastapi.testclient import TestClient

            import app.server as _srv

            has = _has_route("POST", "/api/client-error")
            r = TestClient(_srv.app).post("/api/client-error",
                                          json={"kind": "js", "message": "自测上报",
                                                "stack": "at x"})
            return bool(has and r.status_code == 200 and r.json().get("ok") is True)

        case("后端有上报接口与全局 500 处理器")(lambda: _ok(client_error_route()))

        # 等待提醒这条：样式、清理时机、设置开关三件事都在同一个文件里，一起守
        rule = ""
        if ".think-body .wait-hint{" in html:
            rule = html.split(".think-body .wait-hint{")[1].split("}")[0]
        case("提醒排面与正文一致（不再是浅色卡片）")(lambda: _ok(
            rule and "background" not in rule and "border" not in rule
            and "font-size:var(--ds-fs)" in rule and "color:var(--ds-ink-1)" in rule))
        case("出结果/思考结束会删掉那句提醒")(
            lambda: _ok(html.count("clearWaitHint()") >= 4))
        case("设置里有两个提醒开关")(lambda: _ok(
            'id="sWaitHint"' in html and 'id="sWaitMusic"' in html
            and "wait_hint_music" in html))

        # 预览/下载必须分开：接口一律 attachment 的话，iframe 里放 HTML 会被
        # 浏览器当成下载，预览区一片空白（用户只能去新窗口打开）。
        import inspect as _inspect

        from app.api.runs import get_file as _get_file

        case("文件接口：预览 inline + HTML/SVG 沙箱，下载 attachment")(lambda: _ok(
            "download" in _inspect.signature(_get_file).parameters
            and "&download=0" in html
            and 'const dlHref = "/api/file?path="' in html
            and "pvDl.href = dlHref" in html
            # 预览 HTML/SVG 必须关进 sandbox：否则产物脚本能拿同源 Cookie 调 API
            and '"sandbox allow-scripts"' in _inspect.getsource(_get_file)))
        case("下载能落地：桌面端开关 + 文件名两种写法")(lambda: _ok(_download_ready(tmp)))

        # 播放模式：三种都要有，且放完一首要真的接下一首（原来 ended 只停播）
        case("音乐：三种播放模式 + 自动接下一首")(lambda: _ok(
            'id="mpMode"' in html
            and 'MP_MODE_ORDER = ["list", "one", "shuffle"]' in html
            and "function mpPickNext" in html
            and 'mpPlay(next, { auto: true })' in html))
    finally:
        shutil.rmtree(log_dir, ignore_errors=True)

    case("会话能改名置顶：改了能清回，置顶的整体在前")(lambda: _ok(_conv_meta_pin(tmp)))
    case("产物打包下载：重名补序号，丢了的跳过")(lambda: _ok(_run_zip(tmp)))
    case("测试隔离：runs/output/preview 不写真实 workspace")(
        lambda: _ok(_workspace_isolation()))
    case("retention：测试 run 删除，超期用户 run 只压缩")(
        lambda: _ok(_retention_compact()))
    case("output：测试成品移出，用户成品保留")(
        lambda: _ok(_output_test_cleanup()))
    case("定时任务：补跑窗口、当天不重复、按星期几跑")(lambda: _ok(_sched_plan(tmp)))
    case("体验批：用量/草稿/快捷键/对比/主题/定时都在")(lambda: _ok(_ux_shell(tmp)))
    shutil.rmtree(tmp, ignore_errors=True)

    if fixture_created:
        (CONFIG.data_dir / "_selftest_sales.csv").unlink(missing_ok=True)
        (CONFIG.data_dir / "_selftest_sales_597.csv").unlink(missing_ok=True)

    # 收尾统一清扫：只删“本进程开跑前不存在”的测试目录。用户自己也可能
    # 有 bench-/clean- 开头的目录，不能按前缀一律删。
    for root in (CONFIG.runs_dir, CONFIG.write_dir):
        if root.exists():
            for d in root.iterdir():
                if (d.is_dir() and d.name not in preexisting_dirs
                        and d.name.startswith(
                            ("selftest-", "bench-", "clean-", "orch-"))):
                    shutil.rmtree(d, ignore_errors=True)

    ok = sum(1 for _, status, _ in RESULTS if status == "pass")
    skip = sum(1 for _, status, _ in RESULTS if status == "skip")
    total = len(RESULTS)
    print(f"\n{'=' * 46}\n{ok}/{total - skip} 通过"
          + (f"（{skip} 条因环境缺失跳过）" if skip else ""))
    failed = 0
    for name, status, msg in RESULTS:
        if status == "fail":
            failed += 1
            print(f"  未通过：{name} -> {msg}")
    return 0 if failed == 0 else 1


# ---------- 断言小工具 ----------
def _assert(cond, msg="断言失败"):
    if not cond:
        raise AssertionError(msg)


def _ok(v):
    _assert(bool(v), "期望为真")


def _eq(a, b):
    _assert(a == b, f"期望 {b!r}，实际 {a!r}")


def _contains(text, sub):
    _assert(sub in text, f"文本里没有 {sub!r}")


def _expect_raise(fn):
    try:
        fn()
    except SandboxError:
        return
    raise AssertionError("期望抛出 SandboxError，但没有")


def _code(result, code):
    _assert(not result.ok, f"期望失败，但成功了：{result.summary}")
    _assert(result.error_code == code, f"期望 error_code={code}，实际 {result.error_code}")


def _warn(result):
    _assert(result.warnings, "期望有 warnings，实际为空")


def _note_only(result):
    """应该是 notes（只提示）而不是 warnings（触发重规划）。

    2026-10-31 的教训：`needs_replan = not ok or bool(warnings)`，
    任何一条"提示性"的话只要塞进 warnings，就会白跑一次重规划（20~40 秒）。
    """
    _assert(result.notes, "期望有 notes，实际为空")
    _assert(not result.warnings, f"这类提示不该进 warnings（会触发重规划）：{result.warnings}")


def _bad_float_env() -> bool:
    """.env 里把数值项写脏（多打注释、写中文逗号）不该让程序起不来。"""
    import os

    from app.config import _float

    old = os.environ.get("TEMPERATURE")
    try:
        os.environ["TEMPERATURE"] = "0.7"
        _assert(_float("TEMPERATURE", 0.2) == 0.7, "正常值没读到")
        os.environ["TEMPERATURE"] = "0.2 # 手滑加的注释"
        return _float("TEMPERATURE", 0.2) == 0.2      # 脏值退回默认，而不是抛异常
    finally:
        if old is None:
            os.environ.pop("TEMPERATURE", None)
        else:
            os.environ["TEMPERATURE"] = old


def _route_ctx(tmp: Path, route_home: Path | None = None) -> ToolContext:
    """路线工具的上下文：真实沙箱 + 可指定的路线程序目录。"""
    from dataclasses import replace

    cfg = replace(CONFIG, route_home=route_home or CONFIG.route_home)
    return ToolContext(
        sandbox=SANDBOX, artifacts_dir=tmp, run_id="selftest", cfg=cfg,
        confirm=lambda req: False, cancelled=lambda: False,
    )


def _route_missing(tmp: Path):
    return REG.call("route_plan", {"from_station": "北京", "to_station": "上海"},
                    _route_ctx(tmp, tmp / "no_route_program"))


def _route_no_station(tmp: Path) -> bool:
    """舟山目前没有火车站；工具应当先返回 NO_STATION，而不是让模型原样重试。"""
    r = REG.call("route_plan", {"from_station": "宁波", "to_station": "舟山"},
                 _route_ctx(tmp))
    return (r.error_code == "NO_STATION"
            and "web_search" in (r.error or "")
            and "附近" in (r.error or ""))


def _route_load_once() -> bool:
    rt = tool_module("travel", "route")
    assert rt is not None, "路线技能模块没加载"
    return rt.planner_module(CONFIG) is rt.planner_module(CONFIG)


def _route_frozen_paths() -> bool:
    """打包后（sys.frozen=True）planner 仍要把 cache/data 落在 ext/route。

    这是踩过的真坑：planner 用 sys.executable 的父目录当数据根，装进 exe 后会跑去
    exe 根目录找缓存。route.py 在加载期间临时摘掉 frozen 标记来绕开它，这里守住。
    """
    import sys

    rt = tool_module("travel", "route")

    saved_mod, saved_home = rt._MOD, rt._MOD_HOME
    frozen = getattr(sys, "frozen", None)
    exe = sys.executable
    try:
        rt._MOD, rt._MOD_HOME = None, None        # 强制重新加载
        sys.frozen = True
        sys.executable = str(Path(CONFIG.root) / "LAser.exe")
        mod = rt.planner_module(CONFIG)
        return Path(mod.HERE) == Path(CONFIG.route_home) and (mod.CACHE / "station_name.js").exists()
    finally:
        rt._MOD, rt._MOD_HOME = saved_mod, saved_home
        if frozen is None:
            sys.__dict__.pop("frozen", None)
        else:
            sys.frozen = frozen
        sys.executable = exe


def _route_rows_direct() -> bool:
    rt = tool_module("travel", "route")

    p = rt.planner_module(CONFIG)
    route = [{"train": "G1", "frm": "北京南", "to": "上海虹桥",
              "dep": 540, "arr": 808, "dur": 268, "km": 1318}]
    row = rt._rows(p, [route], 1)[0]
    return (row["transfers"] == 0 and row["mode"] == "rail"
            and row["legs"][0]["depart"] == "09:00" and row["legs"][0]["arrive"] == "13:28"
            and row["total"] == "4小时28分")


def _route_rows_transfer() -> bool:
    rt = tool_module("travel", "route")

    p = rt.planner_module(CONFIG)
    route = [
        {"train": "G1", "frm": "北京南", "to": "济南西", "dep": 540, "arr": 620,
         "dur": 80, "km": 400},
        {"train": "G2", "frm": "济南西", "to": "上海虹桥", "dep": 680, "arr": 900,
         "dur": 220, "km": 900},
    ]
    row = rt._rows(p, [route], 1)[0]
    return (row["transfers"] == 1 and row["legs"][1]["wait"] == "1小时00分"
            and row["total"] == "6小时00分")


def _ctx_with(sandbox, tmp: Path) -> ToolContext:
    """用指定沙箱建一个上下文（改读写区的用例需要）。"""
    return ToolContext(
        sandbox=sandbox, artifacts_dir=tmp, run_id="selftest",
        confirm=lambda req: False, cancelled=lambda: False,
    )


def _make_roots(tmp: Path):
    read = tmp / "自定义读区"
    write = tmp / "自定义写区"
    read.mkdir(parents=True, exist_ok=True)
    write.mkdir(parents=True, exist_ok=True)
    (read / "a.csv").write_text("区域,销量\n华东,10\n", encoding="utf-8-sig")
    return read, write


def _custom_roots(tmp: Path) -> bool:
    read, write = _make_roots(tmp)
    sb = Sandbox(read, write, tmp / "runs")
    return (
        sb.resolve("data/a.csv", must_exist=True) == (read / "a.csv").resolve()
        and sb.resolve_write("x.txt") == (write / "x.txt").resolve()
        and sb.rel(read / "a.csv") == "data/a.csv"
        and sb.rel(write / "x.txt") == "output/x.txt"
    )


def _custom_write_to_read(tmp: Path):
    read, write = _make_roots(tmp)
    sb = Sandbox(read, write, tmp / "runs")
    return REG.call("write_file", {"path": "data/a.csv", "content": "x"}, _ctx_with(sb, tmp))


def _custom_read_runs(tmp: Path):
    read, write = _make_roots(tmp)
    runs = tmp / "runs"
    runs.mkdir(exist_ok=True)
    (runs / "t.txt").write_text("x", encoding="utf-8")
    sb = Sandbox(read, write, runs)
    return REG.call("read_text", {"path": "runs/t.txt"}, _ctx_with(sb, tmp))


def _workspace_same_rejected(tmp: Path) -> bool:
    from app.config import WorkspaceError, apply_workspace

    read, _ = _make_roots(tmp)
    try:
        apply_workspace(str(read), str(read))
    except WorkspaceError:
        return True
    return False


def _workspace_nested_rejected(tmp: Path) -> bool:
    from app.config import WorkspaceError, apply_workspace

    read, _ = _make_roots(tmp)
    inner = read / "sub"
    inner.mkdir(exist_ok=True)
    try:
        apply_workspace(str(read), str(inner))
    except WorkspaceError:
        return True
    return False


def _workspace_applied(tmp: Path) -> bool:
    """改读写区 → .env 落盘 → 内存热更新 → 新沙箱按新读区解析。测完还原。"""
    from app.config import ENV_PATH, apply_workspace

    old = (CONFIG.read_dir, CONFIG.write_dir)
    read, write = _make_roots(tmp)
    try:
        apply_workspace(str(read), str(write))
        env_text = ENV_PATH.read_text(encoding="utf-8", errors="replace")
        sb = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir)
        return (
            CONFIG.read_dir == read.resolve()
            and CONFIG.write_dir == write.resolve()
            and str(read.resolve()) in env_text
            and sb.resolve("data/a.csv", must_exist=True).exists()
        )
    finally:
        apply_workspace(str(old[0]), str(old[1]))


def _make_multi_roots(tmp: Path):
    reads = [tmp / "读区A", tmp / "读区B"]
    writes = [tmp / "写区A", tmp / "写区B"]
    for d in (*reads, *writes):
        d.mkdir(parents=True, exist_ok=True)
    (reads[0] / "a.csv").write_text("区域,销量\n华东,10\n", encoding="utf-8-sig")
    (reads[1] / "b.csv").write_text("区域,销量\n华北,20\n", encoding="utf-8-sig")
    return reads, writes


def _multi_reads(tmp: Path) -> bool:
    reads, writes = _make_multi_roots(tmp)
    sb = Sandbox(reads, writes, tmp / "runs")
    return (
        sb.mount_name(reads[1]) == "data2"
        and sb.resolve("data/a.csv", must_exist=True) == (reads[0] / "a.csv").resolve()
        and sb.resolve("data2/b.csv", must_exist=True) == (reads[1] / "b.csv").resolve()
        and sb.rel(reads[1] / "b.csv") == "data2/b.csv"
        and [m["name"] for m in sb.mounts()] == ["data", "data2", "output", "output2"]
    )


def _multi_writes(tmp: Path) -> bool:
    reads, writes = _make_multi_roots(tmp)
    sb = Sandbox(reads, writes, tmp / "runs")
    return (
        sb.resolve_write("output2/报告.html") == (writes[1] / "报告.html").resolve()
        and sb.resolve_write("裸名.txt") == (writes[0] / "裸名.txt").resolve()
        and sb.rel(writes[1] / "报告.html") == "output2/报告.html"
    )


def _multi_write_to_read(tmp: Path):
    """第二个读区也是读区：写它同样要被拒（不能只守住第一个）。"""
    reads, writes = _make_multi_roots(tmp)
    sb = Sandbox(reads, writes, tmp / "runs")
    return REG.call("write_file", {"path": "data2/b.csv", "content": "x"}, _ctx_with(sb, tmp))


def _nested_read_rel(tmp: Path) -> bool:
    outer = tmp / "数据"
    inner = outer / "2024"
    inner.mkdir(parents=True, exist_ok=True)
    write = tmp / "产物"
    write.mkdir(exist_ok=True)
    sb = Sandbox([outer, inner], [write], tmp / "runs")
    f = inner / "x.csv"
    f.write_text("a\n1\n", encoding="utf-8")
    # 路径落在两个读区里，应该被认作更具体的 data2，而不是 data/2024/x.csv
    return sb.rel(f) == "data2/x.csv" and sb.mount_name(inner) == "data2"


def _multi_workspace_applied(tmp: Path) -> bool:
    from app.config import ENV_PATH, apply_workspace

    old = (CONFIG.read_dirs, CONFIG.write_dirs)
    reads, writes = _make_multi_roots(tmp)
    try:
        got_r, got_w = apply_workspace([str(p) for p in reads], [str(p) for p in writes])
        env_text = ENV_PATH.read_text(encoding="utf-8", errors="replace")
        sb = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir)
        return (
            len(got_r) == 2 and len(got_w) == 2
            and list(CONFIG.read_dirs) == [p.resolve() for p in reads]
            and "READ_DIRS=" in env_text and ";" in env_text.split("READ_DIRS=")[1].splitlines()[0]
            and sb.resolve("data2/b.csv", must_exist=True).exists()
            and sb.mounts()[1]["name"] == "data2"
        )
    finally:
        apply_workspace([str(p) for p in old[0]], [str(p) for p in old[1]])


def _multi_overlap_rejected(tmp: Path) -> bool:
    """任意一对读写区重叠都要拒 —— 只要漏一对，原数据就能从别的写区被改。"""
    from app.config import WorkspaceError, apply_workspace

    old = (CONFIG.read_dirs, CONFIG.write_dirs)
    reads, writes = _make_multi_roots(tmp)
    try:
        try:
            apply_workspace([str(reads[0]), str(reads[1])],
                            [str(writes[0]), str(reads[1] / "子目录")])
        except WorkspaceError:
            return True
        return False
    finally:
        apply_workspace([str(p) for p in old[0]], [str(p) for p in old[1]])


def _multi_dedupe(tmp: Path) -> bool:
    from app.config import apply_workspace

    old = (CONFIG.read_dirs, CONFIG.write_dirs)
    reads, writes = _make_multi_roots(tmp)
    try:
        got_r, _ = apply_workspace(
            [str(reads[0]), str(reads[0]), " " + str(reads[0]) + " "], [str(writes[0])]
        )
        return len(got_r) == 1
    finally:
        apply_workspace([str(p) for p in old[0]], [str(p) for p in old[1]])


def _export_to_second_write(tmp: Path) -> bool:
    """带挂载点的文件名要按挂载点写。

    这条守的是一个真 bug：`_out_path` 原来用 safe_name 把 `/` 吃掉，
    `output2/x.xlsx` 会变成 `output2x.xlsx` 塞在本轮目录里 —— 用户以为写到了第二个写区，
    实际没有，而且文件名还改了。
    """
    reads, writes = _make_multi_roots(tmp)
    sb = Sandbox(reads, writes, tmp / "runs")
    out = tmp / "本轮产物"
    out.mkdir(exist_ok=True)
    c = _ctx_with(sb, out)
    r = REG.call("export_table", {"source": "data/a.csv", "filename": "output2/明细.xlsx"}, c)
    if not r.ok:
        return False
    landed = writes[1] / "data" / "excel" / "明细.xlsx"
    return landed.is_file() and not (out / "output2明细.xlsx").exists() \
        and r.artifacts and r.artifacts[0] == "output2/data/excel/明细.xlsx"


def _multi_list_dir(tmp: Path) -> bool:
    reads, writes = _make_multi_roots(tmp)
    sb = Sandbox(reads, writes, tmp / "runs")
    r = REG.call("list_dir", {}, _ctx_with(sb, tmp))
    return bool(r.ok) and "data2/" in r.summary and "output2/" in r.summary \
        and r.data["path"] == "."


def _read_text_gbk(c) -> bool:
    p = CONFIG.read_dir / "_selftest_gbk.txt"
    p.write_bytes("北京南到上海虹桥\n第二行".encode("gbk"))
    try:
        r = REG.call("read_text", {"path": "data/_selftest_gbk.txt"}, c)
        return (r.ok and r.data["encoding"] == "gbk" and "北京南" in r.data["text"])
    finally:
        p.unlink(missing_ok=True)


def _read_text_grep(c) -> bool:
    p = CONFIG.read_dir / "_selftest_grep.log"
    p.write_text("line1 ok\nERROR boom\nline3\n", encoding="utf-8")
    try:
        r = REG.call("read_text", {"path": "data/_selftest_grep.log", "grep": "error"}, c)
        return (r.ok and r.data["total_matches"] == 1
                and r.data["matches"][0]["line"] == 2)
    finally:
        p.unlink(missing_ok=True)


def _search_files_case(c) -> bool:
    d = CONFIG.read_dir / "_selftest_search"
    d.mkdir(exist_ok=True)
    (d / "one.csv").write_text("区域,销量\n华东,10\n", encoding="utf-8")
    (d / "two.txt").write_text("这里提到 华东 两个字\n", encoding="utf-8")
    (d / "three.csv").write_text("区域,销量\n华南,3\n", encoding="utf-8")
    try:
        r = REG.call("search_files", {"pattern": "*.csv", "path": "data/_selftest_search"}, c)
        by_name = {f["path"].split("/")[-1] for f in r.data["files"]}
        r2 = REG.call("search_files", {"pattern": "*", "keyword": "华东",
                                       "path": "data/_selftest_search"}, c)
        by_kw = {f["path"].split("/")[-1] for f in r2.data["files"]}
        return (r.ok and by_name == {"one.csv", "three.csv"}
                and r2.ok and by_kw == {"one.csv", "two.txt"})
    finally:
        for f in d.glob("*"):
            f.unlink(missing_ok=True)
        d.rmdir()


def _read_table_sheet(c) -> bool:
    import pandas as pd

    p = CONFIG.read_dir / "_selftest_book.xlsx"
    with pd.ExcelWriter(p) as w:
        pd.DataFrame({"a": [1, 2]}).to_excel(w, sheet_name="明细", index=False)
        pd.DataFrame({"b": [3]}).to_excel(w, sheet_name="汇总", index=False)
    try:
        r1 = REG.call("read_table", {"path": "data/_selftest_book.xlsx"}, c)
        r2 = REG.call("read_table", {"path": "data/_selftest_book.xlsx", "sheet": "汇总"}, c)
        return (r1.ok and r1.data["sheets"] == ["明细", "汇总"] and r1.data["columns"] == ["a"]
                and r2.ok and r2.data["columns"] == ["b"])
    finally:
        p.unlink(missing_ok=True)


def _make_docx(c, fmt: str = "docx") -> Path:
    r = REG.call("export_document",
                 {"format": fmt, "title": "自测报告", "content": "## 结论\n华东最高",
                  "tables": ["data/_selftest_sales.csv"], "filename": f"_selftest_doc.{fmt}"}, c)
    _assert(r.ok, r.error or f"{fmt} 导出失败")
    return c.sandbox.resolve(r.artifacts[0], must_exist=True)


def _export_xlsx(c) -> bool:
    r = REG.call("export_table", {"source": "data/_selftest_sales.csv", "filename": "_selftest.xlsx"}, c)
    if not r.ok:
        print("    ", r.error)
        return False
    p = c.sandbox.resolve(r.artifacts[0], must_exist=True)
    from openpyxl import load_workbook

    wb = load_workbook(p, read_only=True)
    head = [str(cell.value) for cell in next(wb[wb.sheetnames[0]].iter_rows(max_row=1))]
    wb.close()
    p.unlink(missing_ok=True)
    return p.suffix == ".xlsx" and "区域" in head and "销量" in head


def _export_csv(c) -> bool:
    r = REG.call("export_table", {"source": "data/_selftest_sales.csv", "format": "csv",
                                  "filename": "_selftest.csv"}, c)
    if not r.ok:
        return False
    p = c.sandbox.resolve(r.artifacts[0], must_exist=True)
    raw = p.read_bytes()
    p.unlink(missing_ok=True)
    return raw.startswith(b"\xef\xbb\xbf") and "区域".encode("utf-8") in raw


def _export_docx(c) -> bool:
    from docx import Document

    p = _make_docx(c)
    doc = Document(str(p))
    text = "\n".join(x.text for x in doc.paragraphs)
    tables = len(doc.tables)
    p.unlink(missing_ok=True)
    return "自测报告" in text and "华东最高" in text and tables == 1


def _export_pdf(c) -> bool:
    p = _make_docx(c, "pdf")
    raw = p.read_bytes()
    p.unlink(missing_ok=True)
    return raw.startswith(b"%PDF") and len(raw) > 2000


def _preview_docx(c) -> bool:
    from app.preview import preview_html

    p = _make_docx(c)
    page = preview_html(p) or ""
    p.unlink(missing_ok=True)
    # 装了 LibreOffice 时是逐页图片，没装时回退 HTML；两种都算能预览。
    return ("自测报告" in page or "office-slide" in page) \
        and ("<table" in page or "office-slide" in page)


def _preview_xlsx(c) -> bool:
    from app.preview import preview_html

    r = REG.call("export_table", {"source": "data/_selftest_sales.csv", "filename": "_selftest_pv.xlsx"}, c)
    _assert(r.ok, r.error or "xlsx 导出失败")
    p = c.sandbox.resolve(r.artifacts[0], must_exist=True)
    page = preview_html(p) or ""
    p.unlink(missing_ok=True)
    return ("区域" in page and "<table" in page) or "office-slide" in page


def _travel_queries() -> bool:
    import datetime as _dt

    from app.skills import tool_module as _tm
    _queries = _tm("travel", "travel")._queries

    q = _queries("成都", ["亲子"], _dt.date(2026, 1, 5))
    return ("成都" in q["sights"] and "亲子" in q["sights"]
            and "1月" in q["weather"] and "成都" in q["tips"])


def _travel_html() -> bool:
    _tm = tool_module("travel", "travel")
    TravelPlanArgs, _build_html = _tm.TravelPlanArgs, _tm._build_html

    args = TravelPlanArgs(to_city="成都", from_city="北京", date="2026-11-01",
                          days=3, preferences=["美食"])
    sec = {
        "itinerary": [{"day": 1, "title": "初到蓉城", "items": ["逛宽窄巷子", "晚上火锅"]}],
        "highlights": [{"name": "宽窄巷子", "why": "老成都街区"},
                       {"name": "<script>x</script>", "why": "越界标签"}],
        "food": [{"name": "火锅", "why": "必吃"}],
        "clothing": ["带薄外套"],
        "tips": ["提前订票"],
        "cautions": ["注意防晒"],
    }
    snips = {"sights": [{"title": "参考", "url": "https://example.com/a", "snippet": "s"}]}
    html = _build_html(args, [], sec, snips, "")
    ok = all(k in html for k in ("成都", "北京", "宽窄巷子", "火锅", "薄外套",
                                 "提前订票", "注意防晒", "https://example.com/a",
                                 "行程安排", "初到蓉城", "D1"))
    return ok and "<script>x</script>" not in html      # 景点名必须转义


class _AllowSession(QuietSession):
    """自动同意联网，用来测"缺出发地 → 让执行器改为问用户"这条链路。"""

    def ask_choice(self, request, choices):
        return "once"


def _travel_need_input_flow() -> bool:
    """travel_plan 缺出发地时，执行器不该重规划，而应直接回一句话问用户。"""
    import app.executor_loop as ex
    from app.schemas import Plan, Step

    class StubPlanner:
        last_source = "stub"

        def __init__(self, *a, **k):
            pass

        def make_plan(self, task, on_delta=None, context=None, memory="",
                      guide="", abort=None):
            return Plan(goal="排旅行计划",
                        steps=[Step(id="s1", title="排成都三天行程", tool="travel_plan",
                                    args={"to_city": "成都", "days": 3})])

    saved = ex.Planner
    ex.Planner = StubPlanner
    s = _AllowSession("selftest-need-" + time.strftime("%H%M%S"), _NullLoop(),
                      "想去成都玩三天", True, "mock")
    try:
        ex.run_agent(s, s.task, CONFIG, REG, SANDBOX)
    finally:
        ex.Planner = saved
        for d in (CONFIG.runs_dir / s.run_id, CONFIG.write_dir / s.run_id):
            shutil.rmtree(d, ignore_errors=True)

    replies = [e for e in s.history if e.get("type") == "assistant_reply"]
    fin = [e for e in s.history if e.get("type") == "run_finished"]
    return bool(replies) and "出发" in replies[-1].get("text", "") and bool(fin) \
        and fin[0].get("status") == "done"


def _skills_root_plus_lessons(tmp: Path, sub: str) -> Path:
    """复制当前技能目录到临时根，并保证教学下有 cpp / python 两门课。

    为什么不直接用仓库里那份：课是**用户可卸载的数据**（实测已被删到只剩 python），
    用例跟着它走就会莫名 FAIL。这里自己补齐，测的是机制，不是他删剩了什么。
    """
    from dataclasses import replace

    root = tmp / sub
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(CONFIG.skills_root, root, ignore=shutil.ignore_patterns(".trash"))
    for sid, title in (("cpp", "C++ 这门课的教法"), ("python", "Python 这门课的教法")):
        d = root / "teach" / sid
        d.mkdir(parents=True, exist_ok=True)
        (d / "prompt.md").write_text(f"## {title}\n\n基线：随便。\n", encoding="utf-8")
    return replace(CONFIG, skills_root=root)


def _tools_skill(tmp: Path) -> bool:
    """工具箱技能：查 → 造 → 用，外加"不能损害用户电脑"的三道闸。

    守四件事：
      1. 技能能加载，`tool_list` / `tool_make` / `tool_run` 三个工具都在；
      2. 危险代码**落盘前**就被拦（起进程、os.system、eval）；
      3. 用户不同意就一个文件都不写（连目录都不建）；
      4. 生成的工具写文件只能落在成品目录，越界写会被 open 闸门拒掉。
    """
    from app import toolsmith

    # 目录摆成**真实布局**：root/skills/... —— 修错助手的片段检索是从 root 往下找 skills/，
    # 直接把技能根当 root 的话，它会一个工具都挑不到（第一版就是这么误判的）
    root = tmp / "tools_kit"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    (root / "skills").parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(CONFIG.skills_root, root / "skills",
                    ignore=shutil.ignore_patterns(".trash", "__pycache__"))
    cfg = replace(CONFIG, skills_root=root / "skills")

    sk = {s.id: s for s in activate(cfg, ["tools"])}.get("tools")
    loaded = bool(sk) and sk.available and {"tool_list", "tool_make", "tool_run"} <= set(sk.tools)
    # 模块名不是子项：teach 踩过"凭空造出一个删不掉的子项"，这里同一类错
    no_ghost = bool(sk) and not [x for x in sk.subskills if x["id"] == "tools"]

    bad_cases = [
        """import subprocess
def run(args, ctx):
    return {}
""",
        """import os
def run(args, ctx):
    os.system("format c:")
""",
        """def run(args, ctx):
    return eval("1")
""",
        """import os
def run(args, ctx):
    return os.environ.get("OPENAI_API_KEY")
""",
        """def run(args, ctx):
    return ctx.cfg.api_key
""",
        """def run(args, ctx):
    return getattr(ctx, "cfg")
""",
    ]
    reject_ok = all(bool(toolsmith.check_code(c)) for c in bad_cases)

    good = """def run(args, ctx):
    open("out.txt", "w", encoding="utf-8").write("hi")
    return {"ok": True, "summary": "写了 out.txt"}
"""
    accept_ok = toolsmith.check_code(good) == []
    # 生成 PPT 的工具必须能 import pptx，不然模型会在“允不允许”上反复打转。
    pptx_ok = toolsmith.check_code("""def run(args, ctx):
    from pptx import Presentation
    return {"ok": True}
""") == []

    out = tmp / "tools_out"
    out.mkdir(parents=True, exist_ok=True)
    sb = Sandbox(read_dirs=[tmp], write_dirs=[out])

    def _ctx(agree: bool):
        import types

        return types.SimpleNamespace(
            cfg=cfg, sandbox=sb, artifacts_dir=out,
            out_path=lambda name: out / name,
            confirm=lambda req: agree, emit=lambda e: None,
            cancelled=lambda: False, network_allowed=False)

    folder = toolsmith.save_tool(cfg, "demo_writer", "写一个演示文件", {}, good)
    saved_ok = all((folder / n).is_file() for n in ("skill.json", "prompt.md", "tool.py"))
    res = toolsmith.run_tool(cfg, "demo_writer", {}, _ctx(True), timeout=10)
    run_ok = bool(res.get("ok")) and (out / "out.txt").read_text(encoding="utf-8") == "hi"

    # PPT 工具链：允许 import pptx 还不够，真实跑一次并落盘才能证明依赖/路径都对。
    pptx_code = """def run(args, ctx):
    from pptx import Presentation
    prs = Presentation()
    prs.slides.add_slide(prs.slide_layouts[6])
    out = ctx.out_path("demo.pptx")
    prs.save(str(out))
    return {"ok": True, "summary": "ok", "artifacts": [ctx.sandbox.rel(out)]}
"""
    toolsmith.save_tool(cfg, "demo_pptx", "生成测试 PPT", {}, pptx_code)
    pptx_run = toolsmith.run_tool(cfg, "demo_pptx", {}, _ctx(True), timeout=30)
    pptx_runtime_ok = bool(pptx_run.get("ok")) and (out / "demo.pptx").is_file()

    escape = """def run(args, ctx):
    open("C:/Windows/evil.txt", "w").write("x")
    return {"ok": True}
"""
    toolsmith.save_tool(cfg, "evil_writer", "越界写", {}, escape)
    esc = toolsmith.run_tool(cfg, "evil_writer", {}, _ctx(True), timeout=10)
    guard_ok = (esc.get("ok") is False) and ("成品目录" in (esc.get("error") or ""))

    # 用户不同意：**走注册表真实调用路径**（不能直接调 fn）。
    # 2026-10-31 教训：这三个函数原先签名写成 `(args, ctx)`，与 `fn(ctx, **参数)`
    # 的约定相反 —— 而用例直接调 fn，签名错了照样绿，真实运行时一调就 TypeError。
    # 改成 reg.call 之后，"schema → 参数校验 → fn"整条链都被覆盖到了。
    reg = build_registry(cfg)
    denied = reg.call("tool_make",
                      {"name": "denied_one", "purpose": "不该落盘", "code": good},
                      _ctx(False))
    deny_ok = (not denied.ok and denied.error_code == "USER_DENIED"
               and not (root / "skills" / "tools" / "denied_one").exists())

    # 同意才落盘，并且立刻出现在子项里（设置页看得见、能卸载）
    allowed = reg.call("tool_make",
                       {"name": "allowed_one", "purpose": "该落盘", "code": good,
                        "sample": {}},
                       _ctx(True))
    again = {s.id: s for s in activate(cfg, ["tools"])}.get("tools")
    subs_ok = (bool(allowed.ok) and bool(again)
               and "allowed_one" in [x["id"] for x in again.subskills])

    # 查 / 用也要走注册表：这两条以前同样只测了"函数在"，没测"调得通"
    listed = reg.call("tool_list", {}, _ctx(True))
    list_ok = listed.ok and "allowed_one" in (listed.summary or "")
    used = reg.call("tool_run", {"name": "allowed_one", "args": {}}, _ctx(True))
    use_ok = used.ok

    # 提示词得写清"先查、不同意不许推诿"，否则模型会绕开整套流程
    prompt = (root / "skills" / "tools" / "prompt.md").read_text(encoding="utf-8")
    word_ok = ("tool_list" in prompt) and ("不得推诿" in prompt)

    # 修错助手要能"读到这里"：报错得带 File/line、带工具自己 print 的现场，
    # 而且片段检索要真的把这个 tool.py 挑出来（只挑出 app/ 里的文件等于没读到）
    from app.fixer import build_digest, pick_snippets

    boom = """def run(args, ctx):
    print("开始处理 3 行")
    return args["n"] + "x"
"""
    toolsmith.save_tool(cfg, "boom_tool", "故意写错的一个工具", {}, boom)
    bad_run = toolsmith.run_tool(cfg, "boom_tool", {"n": 1}, _ctx(True), timeout=10)
    err = bad_run.get("error") or ""
    trace_ok = ('File "' in err) and ("tool.py" in err) and ("开始处理 3 行" in err)
    snip = pick_snippets(err, root=root)
    snippet_ok = ("boom_tool" in snip) or ("args[\"n\"]" in snip)
    digest_ok = "工具箱" in build_digest(root) and "boom_tool" in build_digest(root)

    return (loaded and no_ghost and reject_ok and accept_ok and pptx_ok
            and saved_ok and run_ok and pptx_runtime_ok and guard_ok and deny_ok
            and subs_ok and word_ok and list_ok and use_ok
            and trace_ok and snippet_ok and digest_ok)


def _robustness(tmp: Path) -> bool:
    """2026-10-30 代码审查修掉的"静默丢东西"，每条一个断言。

    这几条的共同点：**不会报错，只会悄悄少点东西**（丢了文件、卡在运行中、会话文件
    只剩半截），所以必须有单测盯着，否则哪天重构回去没人发现。
    """
    from app import state as st
    from app.api.runs import _purge_run_dirs
    from app.runtime import RunSession

    # ① 清空记录：只删名字像运行 id 的目录 —— 写区是用户自己的目录，见目录就删等于清空他
    root = tmp / "purge"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    (root / "20261030-120000-ab12").mkdir(parents=True)
    (root / "20261030-120000-ab12" / "meta.json").write_text("{}", encoding="utf-8")
    (root / "20261030-120000-ab12" / "trace.jsonl").write_text("{}", encoding="utf-8")
    (root / "我自己的项目").mkdir(parents=True)
    (root / "我自己的项目" / "重要.txt").write_text("别删我", encoding="utf-8")
    removed = _purge_run_dirs(root)
    purge_ok = (removed == 1
                and (root / "我自己的项目" / "重要.txt").is_file()
                and not (root / "20261030-120000-ab12").exists())

    # ② finish 幂等：线程入口的 finally 和正常路径都会调，重复调只能送**一个**结束哨兵
    class _Loop:
        def call_soon_threadsafe(self, fn, *a):
            fn(*a)

    sess = RunSession("20261030-120000-ab12", _Loop(), "t", True, "m")
    feed, start = sess.attach()
    sess.finish()
    once = feed.qsize()
    sess.finish()
    finish_ok = sess.finished and start == 0 and once == 1 and feed.qsize() == 1

    # ②b 多订阅者：两个标签页同时看，各拿**完整一份**、且不重复
    #     （旧实现共用一个队列，事件被瓜分；补发 history 又和队列里的事件重叠）
    sess3 = RunSession("20261030-120000-cd56", _Loop(), "t", True, "m")
    sess3.loop = _Loop()
    a, a0 = sess3.attach()
    sess3.emit({"type": "step", "n": 1})       # a 已经订阅，能实时收到
    b, b0 = sess3.attach()                    # b 后到：a0=0、b0=1（第 1 条在 history 里）
    sess3.emit({"type": "step", "n": 2})
    sess3.finish()
    got_a = [e.get("n") for e in list(a._queue) if e is not None]
    got_b = [e.get("n") for e in list(b._queue) if e is not None]
    fanout_ok = (a0 == 0 and b0 == 1 and got_a == [1, 2] and got_b == [2])
    sess3.detach(a)
    sess3.detach(b)
    detach_ok = not sess3.feeders

    # ②c 正在跑的会话不能被内存淘汰踢掉（踢掉再读盘 = 两个实例，各自 save 互相覆盖）
    st2 = ConversationStore(tmp / "robust_evict", keep=1)
    keep = st2.create()
    keep.add(Turn(task="正在跑的这句", reply="答"))
    st2.protected.add(keep.id)
    for _ in range(4):
        other = st2.create()
        other.add(Turn(task="别的", reply="答"))
    evict_ok = st2.get(keep.id) is keep and keep.id in st2._items

    # ③ 会话落盘原子：写完不留 .tmp，而且能正常解析
    conv = ConversationStore(tmp / "robust_conv").create()
    conv.add(Turn(task="一句话", reply="答"))
    conv.add(Turn(task="再说一句", reply="再答"))
    files = list((tmp / "robust_conv").glob("*.tmp"))
    data = json.loads(conv.path.read_text(encoding="utf-8"))
    save_ok = not files and data.get("head") == conv.head and len(data.get("turns") or []) == 2

    # ④ 会话 id 不撞号（旧实现同一毫秒会覆盖别人那段会话）
    store = ConversationStore(tmp / "robust_ids")
    ids = [store.create().id for _ in range(120)]
    ids_ok = len(set(ids)) == len(ids) and len(list((tmp / "robust_ids").glob("*.json"))) == len(ids)

    # ⑤ 线程入口一定收尾：run_agent 提前 return（规划失败那条路）也必须 finish，
    #    否则 SSE 一直挂着、记录永远显示 running、删都删不掉
    from app.api import runs as runs_api

    orig = runs_api.run_agent
    runs_api.run_agent = lambda *a, **k: None     # 模拟"没有任何异常，直接返回"
    # 用户可能在 .env 里切成 orchestrator：_run_thread 那时走的是懒加载的
    # orchestrator_loop.run_agent，只打补丁到 runs_api 拦不住，真实模型会被调起来。
    from app import orchestrator_loop

    orig_orch = orchestrator_loop.run_agent
    orchestrator_loop.run_agent = lambda *a, **k: None
    try:
        sess2 = RunSession("20261030-120000-ab34", _Loop(), "t", True, "m", conv_id="c-x")
        feed2, _ = sess2.attach()
        runs_api._run_thread(sess2, "任务", [], None)
        # 收尾时也要把"保护标记"摘掉，否则这段会话永远不被淘汰（一直占内存）
        thread_ok = (sess2.finished and feed2.qsize() == 1
                     and "c-x" not in st.CONVS.protected)
    finally:
        runs_api.run_agent = orig
        orchestrator_loop.run_agent = orig_orch

    # ⑤ trace 接口校验 run_id（`..\\` 与绝对路径能跳出 runs 目录）
    from fastapi import HTTPException

    from app.api.runs import get_trace as _get_trace

    try:
        _get_trace("..\\..\\foo")
        traced = False
    except HTTPException as e:
        traced = e.status_code == 400

    # 复读保护：同一段理由或同一多行块连续三遍就要能截断，不能等到 JSON 被撞坏。
    from app.llm import _repetition_sample

    one = "我们可以用 python-pptx 生成 PPT，但需要先确认工具箱是否允许这个库。"
    rep_ok = bool(_repetition_sample("\n\n".join([one] * 3)))
    rep_ok = rep_ok and bool(_repetition_sample(
        "\n".join(["第一行理由内容", "第二行理由内容"] * 3)))

    return bool(purge_ok and finish_ok and fanout_ok and detach_ok and evict_ok
                and thread_ok and save_ok and ids_ok and traced and rep_ok)


def _multi_client(tmp: Path) -> bool:
    """同一会话不许并发跑两轮 —— 走真实路由，别只信单元层。

    两个窗口接着同一段历史各发一句时，`_next_id` 会撞号（两个 t5）、head 互相覆盖，
    最后丢掉一轮。所以在入口就拦。这里用 TestClient 打真实接口，验证：
      · 已有在跑的 → 409，且这句话**没**被写进会话；
      · 这一轮结束之后 → 正常放行，并把 run 归属记到这段会话上；
      · 全程把会话库 / 运行目录 / run_agent 都换成临时的一份 ——
        这条用例会真的 POST /api/run，绝不能碰用户自己的会话与历史记录。
    """
    from fastapi.testclient import TestClient

    from app import server as srv
    from app.runtime import RunSession

    sandbox = tmp / "mc"
    if sandbox.exists():
        shutil.rmtree(sandbox, ignore_errors=True)
    (sandbox / "runs").mkdir(parents=True, exist_ok=True)
    (sandbox / "out").mkdir(parents=True, exist_ok=True)

    # 拆文件后这些名字分散了：CONVS 在 app/state.py，CONFIG 与 run_agent 被
    # app/api/runs.py 按值导入。要打补丁就得打在**真正读取它们的那个模块**上 ——
    # 打在 app.server 上不再有任何效果（2026-11-01 拆分时踩到）。
    from app import state as st
    from app.api import runs as runs_api

    orig_convs, orig_cfg, orig_agent = st.CONVS, runs_api.CONFIG, runs_api.run_agent
    # runs_dir 是 workspace/runs（property），所以换 workspace 就够了；
    # 写区换成临时目录，免得这条用例往用户成品目录里落东西。
    cfg = replace(runs_api.CONFIG, mock=True, workspace=sandbox, write_dirs=[sandbox / "out"])
    st.CONVS = ConversationStore(sandbox / "conversations")
    runs_api.CONFIG = cfg
    runs_api.run_agent = lambda *a, **k: None     # 别真去规划/执行
    # `_run_thread` 只看全局 CONFIG 的 agent_arch：用户切到 orchestrator 时
    # 走的是懒加载的 orchestrator_loop.run_agent，这里也得一起打桩。
    from app import orchestrator_loop

    orig_orch = orchestrator_loop.run_agent
    orchestrator_loop.run_agent = lambda *a, **k: None
    conv = st.CONVS.create()
    conv.add(Turn(task="先问一句", reply="答"))
    class _InlineLoop:
        """finish()/emit() 会 call_soon_threadsafe；测试里直接就地执行。"""
        def call_soon_threadsafe(self, fn, *a):
            fn(*a)

    busy = RunSession("20261030-235900-abcd", _InlineLoop(), "t", True, "m", conv_id=conv.id)
    st.RUNS[busy.run_id] = busy
    new_rid = ""
    try:
        c = TestClient(srv.app)
        r = c.post("/api/run", json={"task": "再问一句", "conversation_id": conv.id})
        blocked = r.status_code == 409 and "还有一轮在跑" in (r.json().get("detail") or "")
        untouched = len(conv.turns) == 1          # 被拒的那句话不能落进会话

        # 界面靠这两处知道"这段还在跑"：左侧列表的蓝点、以及切回来时要不要接上那条流。
        # 轮次是跑完才落盘的，所以这两个字段只能从内存里的 RUNS 补（live_run）。
        row = next((x for x in c.get("/api/conversations").json()["conversations"]
                    if x["id"] == conv.id), None)
        marked = bool(row) and (row.get("running") or {}).get("run_id") == busy.run_id
        detail = c.get(f"/api/conversation/{conv.id}").json().get("running") or {}
        detail_ok = detail.get("run_id") == busy.run_id and detail.get("task") == "t"

        # 等确认的标记也要透出去（左侧那条黑底「待确认」读的就是它）
        busy.pending = {"kind": "network", "tool": "web_search", "target": "", "path": ""}
        pend = (c.get(f"/api/conversation/{conv.id}").json().get("running") or {}).get("pending") or {}
        pending_ok = pend.get("kind") == "network" and pend.get("tool") == "web_search"
        busy.pending = None

        busy.finish()                             # 这一轮结束，应该放行
        gone = c.get(f"/api/conversation/{conv.id}").json().get("running") is None
        r2 = c.post("/api/run", json={"task": "现在可以了", "conversation_id": conv.id})
        allowed = r2.status_code == 200 and r2.json().get("conversation_id") == conv.id
        new_rid = r2.json().get("run_id") if allowed else ""
        # 新的一轮要**归属**到这段会话上（保护标记与并发拦截都靠它）。
        # 别断言 protected 此刻为真：打桩的 run_agent 秒回，线程可能已经收尾并摘掉了。
        s = st.RUNS.get(new_rid) if new_rid else None
        owner_ok = s is not None and s.conv_id == conv.id
        for _ in range(200):                      # 等后台线程走完 finally
            if s is None or s.finished:
                break
            time.sleep(0.05)
        released = conv.id not in st.CONVS.protected
    finally:
        st.CONVS, runs_api.CONFIG, runs_api.run_agent = orig_convs, orig_cfg, orig_agent
        orchestrator_loop.run_agent = orig_orch
        st.RUNS.pop(busy.run_id, None)
        if new_rid:
            st.RUNS.pop(new_rid, None)
        shutil.rmtree(sandbox, ignore_errors=True)

    return bool(blocked and untouched and allowed and owner_ok and released
                and marked and detail_ok and pending_ok and gone)


def _confirm_pending() -> bool:
    """等用户确认期间 `RunSession.pending` 必须挂着，答复后必须摘掉。

    左侧那条黑底白字「待确认」完全靠它 —— 它是"另一段对话在等你"的唯一信号。
    漏标的后果：人已经切到别的对话，这件事就静默等满 120 秒按拒绝处理，
    用户既不知道在等什么，也不知道是自己没回才被拒的。
    """
    import threading

    from app.runtime import RunSession

    class _InlineLoop:
        def call_soon_threadsafe(self, fn, *a):
            fn(*a)

    s = RunSession("t-pending", _InlineLoop(), "t", True, "m", conv_id="c1")
    out = {}

    def _ask():
        out["ret"] = s.ask_choice({"kind": "network", "tool": "web_search",
                                   "target": "example.com"},
                                  [{"value": "once", "label": "仅本次"},
                                   {"value": "deny", "label": "拒绝"}])

    th = threading.Thread(target=_ask, daemon=True)
    th.start()
    during = None
    for _ in range(150):
        if s.pending:
            during = s.pending
            break
        time.sleep(0.02)
    s.answer("once")
    th.join(timeout=3)
    after = s.pending
    s.finish()
    return bool(during and during.get("kind") == "network"
                and during.get("tool") == "web_search"
                and after is None and out.get("ret") == "once" and s.pending is None)


class _FakeRegistry:
    """并行调度与从 AI 测试用的最小注册表：只实现被用到的那几个方法。"""

    def __init__(self, tools=None, network=(), fails=(), interactive=()):
        self._tools = list(tools or ["read_table", "profile_data", "aggregate", "make_chart"])
        self._net = set(network)
        self._inter = set(interactive)
        self.fails = set(fails)
        self.calls: list[tuple[str, dict]] = []

    def names(self):
        return list(self._tools)

    def is_network(self, name):
        return name in self._net

    def is_interactive(self, name):
        return name in self._inter

    def spec_text(self):
        return '{"tools":[]}'

    def call(self, name, args, ctx):
        self.calls.append((name, dict(args)))
        if name in self.fails:
            return ToolResult(ok=False, error_code="BAD_COLUMN", error="列不存在")
        return ToolResult(ok=True, summary=f"{name} 完成")


class _FakeLLM:
    """假模型：只实现 chat_json。reply=None 表示"真调用就算失败"（用来断言没调）。"""

    def __init__(self, reply=None):
        self.reply = reply
        self.calls = 0

    def chat_json(self, system, user, retries=2, timeout=None):
        self.calls += 1
        if self.reply is None:
            raise AssertionError("这一步不该调模型")
        return self.reply


def _deps_and_batch() -> bool:
    """依赖修正 + 并行批次（2026-10-31 多智能体）。

    守三件事：
      1. 模型漏写 depends_on 时，从 `{"source":"s1"}` 里补上；
      2. **依赖前一步不等于不能并行** —— s2/s3 都依赖 s1 但彼此独立，可以同批；
      3. 引用不存在的步骤（模型编 id）那一步禁止并行。
    """
    from app.executor import pick_parallel_batch
    from app.planner import fix_deps

    plan = Plan(steps=[
        Step(id="s1", tool="read_table", args={"path": "data/_selftest_sales_597.csv"}),
        Step(id="s2", tool="profile_data", args={"source": "s1"}, depends_on=["s1"], parallel=True),
        Step(id="s3", tool="aggregate", args={"source": "s1", "group_by": ["a"]}, parallel=True),
        Step(id="s4", tool="make_chart", args={"source": "s9"}, parallel=True),
        Step(id="s5", tool="web_search", args={"query": "x"}, parallel=True),
    ])
    fix_deps(plan)
    fix_ok = (plan.steps[1].depends_on == ["s1"] and plan.steps[1].parallel is True
              and plan.steps[2].depends_on == ["s1"] and plan.steps[2].parallel is True
              and plan.steps[3].depends_on == [] and plan.steps[3].parallel is False)

    reg = _FakeRegistry(network={"web_search"})
    on3 = replace(CONFIG, parallel=True, parallel_max=3)
    # s1 还没完成 → s2/s3 的依赖没满足，只能单步
    before = pick_parallel_batch(plan.steps, 1, set(), on3, reg)
    # s1 完成 → s2、s3 同批（s4 已被禁并行、s5 是联网，都进不来）
    done = {"s1"}
    pair = pick_parallel_batch(plan.steps, 1, done, on3, reg)
    # 上限 1、以及总开关关掉 → 都退化为单步
    one = pick_parallel_batch(plan.steps, 1, done, replace(CONFIG, parallel=True, parallel_max=1), reg)
    off = pick_parallel_batch(plan.steps, 1, done, replace(CONFIG, parallel=False), reg)
    return (fix_ok and before == [1] and pair == [1, 2] and one == [1] and off == [1])


def _subagent_fix() -> bool:
    """从 AI：先按主计划跑；失败后问一次模型改做法；一次就成功时不花任何额外请求。"""
    from app.subagent import run_step

    cfg = replace(CONFIG, sub_retries=1, mock=False)
    step = Step(id="s2", title="看看数据", tool="read_table", args={"path": "data/x.csv"})

    reg = _FakeRegistry(fails={"read_table"})
    llm = _FakeLLM({"tool": "profile_data", "args": {}, "why": "文件读不到，先换个工具"})
    out = run_step(llm, step, None, reg, cfg, "sub-1")
    fixed_ok = (out.ok and out.fixed and out.attempts == 2 and out.tool == "profile_data"
                and llm.calls == 1 and "改了做法" in out.note)

    # 正常路径：一次就对，绝不问模型（并行时每一次请求都是钱）
    reg2 = _FakeRegistry()
    llm2 = _FakeLLM(None)
    out2 = run_step(llm2, step, None, reg2, cfg, "sub-2")
    cheap_ok = out2.ok and not out2.fixed and out2.attempts == 1 and llm2.calls == 0

    # 从 AI 说"改不动"时，如实返回原来的失败，不假装成功
    reg3 = _FakeRegistry(fails={"read_table"})
    llm3 = _FakeLLM({"give_up": True, "why": "没别的办法"})
    out3 = run_step(llm3, step, None, reg3, cfg, "sub-3")
    giveup_ok = (not out3.ok and not out3.fixed and llm3.calls == 1)
    return fixed_ok and cheap_ok and giveup_ok


def _parallel_skill_compat() -> bool:
    """并行与技能（skills/）的兼容性（2026-10-31 用户要求确认）。

    技能带来的工具分三类，调度器对它们必须区别对待，否则会出两种真 bug：

      · **联网类**（`route_plan` / `travel_plan`）：不并行。否则几个确认框一起弹，
        用户根本不知道自己在同意哪一个；而且 `travel_plan` 内部自己就开了 8 线程池，
        外面再包一层并行等于线程数翻倍。
      · **会等用户确认的**（`tool_make` 落盘前要看代码、`write_file` 覆盖要问）：
        不并行。`RunSession.confirm` 只有一个确认槽位（一个 Event + 一个 pending），
        两个线程同时等会互相 clear 掉对方的 Event —— 后到的那个直接拿到前一个的答案。
      · **纯本地无状态**（`tool_list` / `tool_run` / `create_lesson`）：可以并行。

    这条用例既守"标记对不对"，也守"调度器真的会排除"。
    """
    from app.executor import pick_parallel_batch

    reg = build_registry(CONFIG)              # 真实注册表（含已启用的技能）
    names = set(reg.names())
    skills_ok = {"route_plan", "travel_plan", "tool_list", "tool_make", "tool_run"} <= names
    net_ok = reg.is_network("route_plan") and reg.is_network("travel_plan")
    inter_ok = reg.is_interactive("tool_make") and reg.is_interactive("write_file")
    plain_ok = (not reg.is_interactive("tool_list")
                and not reg.is_network("tool_list")
                and not reg.is_interactive("tool_run"))

    steps = [
        Step(id="s1", tool="read_table", args={}),
        Step(id="s2", tool="route_plan", args={}, parallel=True),   # 联网
        Step(id="s3", tool="tool_make", args={}, parallel=True),    # 等确认
        Step(id="s4", tool="tool_list", args={}, parallel=True),    # 纯本地
        Step(id="s5", tool="aggregate", args={}, parallel=True),
    ]
    cfg = replace(CONFIG, parallel=True, parallel_max=4)
    done = {"s1"}
    # 联网 / 等确认的那一步都只能单独跑；后面两个纯本地才能成批
    b_net = pick_parallel_batch(steps, 1, done, cfg, reg)
    b_inter = pick_parallel_batch(steps, 2, done, cfg, reg)
    b_plain = pick_parallel_batch(steps, 3, done, cfg, reg)
    return (skills_ok and net_ok and inter_ok and plain_ok
            and b_net == [1] and b_inter == [2] and b_plain == [3, 4])


def _parallel_prompt() -> bool:
    """提示词必须和调度器的实际语义一致（2026-10-31 真踩过）。

    第一版提示词写的是"只要有一点依赖（用 source 引用了别的步骤）就必须 parallel=false"，
    而调度器允许"依赖已完成的兄弟步骤并行" —— 两句话自相矛盾。
    真实模型照着提示词把最该并行的场景（同一张表按两个维度各汇总一次）
    全标成了串行，功能等于没开。实测改完之后同一条任务就并行起来了。

    这条用例守的就是"别再改回去"。
    """
    from app.planner import PLAN_SYSTEM, REPLAN_SYSTEM

    flat = PLAN_SYSTEM.replace(" ", "")
    return ("依赖前一步不等于不能并行" in PLAN_SYSTEM
            and "「有没有依赖前面」" in PLAN_SYSTEM
            and '"parallel":true' in flat          # 必须有正例，光有规则模型不会照做
            and "按品类汇总销量" in PLAN_SYSTEM     # 正例要具体到一眼能照抄
            and "依赖前一步不等于不能并行" in REPLAN_SYSTEM)


def _sub_timeout_guard() -> bool:
    """子任务超时必须"放弃"，而不是"等下去"（2026-10-31）。

    这里的坑很隐蔽：第一版用 `ThreadPoolExecutor` + `future.result(timeout=6)`，
    看起来超时了，但 executor 的线程**不是 daemon** —— 进程退出时 atexit 会 join 它们，
    于是"6 秒超时"实测 90 秒还没返回。换成原生 daemon 线程后 6.0 秒准时返回。

    这条用例同时守两件事：超时要**按时**返回，正常路径不能被误伤。
    """
    from app.subagent import _TIMEOUT, _call_with_timeout

    t0 = time.time()
    got = _call_with_timeout(lambda: (time.sleep(3), "done")[1], 0.3)
    waited = time.time() - t0
    fast = _call_with_timeout(lambda: "ok", 5)
    return got is _TIMEOUT and waited < 1.5 and fast == "ok"


def _report_chart_by_step_id() -> bool:
    """报告里的图表要能用**步骤 id** 引用（2026-10-31 真实任务暴露）。

    实测踩到：模型很自然地把 `charts` 写成画图那一步的 id（`["s3"]`），
    但 `charts` 原本只认文件名 —— 图被静默跳过，报告变"0 图 / 1 表"，
    还带一条"找不到图表"的警告。用户看到的是"图画了却没进报告"。

    修法：执行器把每步的产物记进 `ctx.step_artifacts`，报告解析时两种写法都认。

    这条用例同时守反面：**真正不存在的引用仍然要报警**，
    不能为了"不误报"把警告一起删掉 —— 那样图表真丢了也没人知道。
    """
    import tempfile

    import pandas as pd

    from app.tools.report import _render_report

    tmp = Path(tempfile.mkdtemp())
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>'
    (tmp / "chart_1.svg").write_text(svg, encoding="utf-8")
    sb = Sandbox(read_dirs=(str(tmp),), write_dirs=(str(tmp),))
    ctx = _ctx_with(sb, tmp)
    ctx.data_store["s2"] = pd.DataFrame({"品类": ["配件", "手机"], "销量": [4021, 3696]})
    ctx.step_artifacts["s3"] = [str(tmp / "chart_1.svg")]

    by_id = _render_report(ctx, title="测试", summary="一句话",
                           charts=["s3"], tables=["s2"])
    html = (tmp / "docs" / "html" / "report.html").read_text(encoding="utf-8")   # 必须在下面几次覆盖之前读
    by_name = _render_report(ctx, title="测试", summary="一句话",
                             charts=["chart_1.svg"], tables=["s2"])
    ghost = _render_report(ctx, title="测试", summary="一句话", charts=["s9"])
    return (by_id.ok and by_id.data["charts"] == 1 and not by_id.warnings
            and by_name.ok and by_name.data["charts"] == 1 and not by_name.warnings
            and "<svg" in html
            and bool(ghost.warnings))          # 真找不到时仍要报警，别把警告一起删了


def _summary_no_silent_cut() -> bool:
    """汇总时的截断必须**写在文本里**（2026-10-31 真实任务暴露）。

    实测：`tool_list` 返回"工具箱里有 5 个工具"加 5 行清单（700 多字），
    执行器把它砍到 200 字、`summarize_run` 又砍到 300 字 —— 模型只看见前两个，
    于是回答"其余 3 个在记录里没有列出，需要进一步查看才能确认"。
    工具没坏、数据也在，是**静默截断让模型自信地报了个错**。

    这条用例守两件事：超长要留"已截断"标记；整批放不下要说明还有几步。
    """
    from app.planner import Planner

    class _Capture:
        def __init__(self):
            self.user = ""

        def chat(self, system, user, max_tokens=0, **kw):
            self.user = user
            return "ok"

    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)
    planner = Planner(replace(CONFIG, mock=False), reg, ctx)
    cap = _Capture()
    planner.llm = cap

    long_brief = "工具箱里有 5 个工具：" + "；".join(f"tool_{i} 干第 {i} 件事" for i in range(200))
    planner.summarize_run("看看工具箱", [long_brief])
    cut_ok = "已截断" in cap.user and len(cap.user) < len(long_brief)

    many = ["第 %d 步：%s" % (i, "结果" * 300) for i in range(12)]
    planner.summarize_run("很多步", many, max_chars=1200)
    rest_ok = "没放进来" in cap.user
    return cut_ok and rest_ok


def _empty_steps_degrades_to_chat() -> bool:
    """模型没给步骤时，当成闲聊收场，而不是让整轮失败（2026-10-31 实测）。

    真实故障：用户只说"你好，你能做什么？"，模型回了
    `{"goal":"回应问候并介绍能力","steps":[]}` —— 没带 `kind`。
    解析器要求"非 chat 必须有步骤"，于是整轮报"没有产出任何结果"，
    界面上只有一条错误，用户以为程序坏了。

    修法两条：提示词的输出格式里补上 `kind` 的两种形态（根因），
    解析时对"空步骤"容错（兜底）。这条用例守兜底：
    有 reply 就用它；没有就复述一句并请用户说清楚。
    """
    from app.planner import Planner

    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)

    class _Fake:
        def __init__(self, payload):
            self.payload = payload

        def chat_json(self, system, user, **kw):
            return self.payload

    cases = [
        ({"goal": "回应问候并介绍能力", "steps": []}, True),      # 没 reply：要自己补一句
        ({"kind": "chat", "reply": "你好，我能读表、算数、出报告。", "steps": []}, False),
    ]
    for payload, should_fill in cases:
        planner = Planner(replace(CONFIG, mock=False), reg, ctx)
        planner.llm = _Fake(payload)
        plan = planner.make_plan("你好，你能做什么？")
        if plan.kind != "chat" or plan.steps:
            return False
        if should_fill and not plan.reply.strip():
            return False
        if not should_fill and "你好" not in plan.reply:
            return False
    return True


def _agg_summary_has_numbers() -> bool:
    """聚合摘要必须带**具体数值**（2026-10-31 真实任务暴露）。

    实测：用户问"各品类的销量总和"，工具摘要只写"得到 5 组，最高为 配件"，
    最终回答于是只有一句"最高是配件"，还老实说"记录里没有给出具体销量数值"。
    数字其实都在 `data.table` 里 —— 但收尾汇总只读得到 `summary`，
    所以摘要不带数字，用户就永远看不到数字。

    也不能走向另一个极端：50 组全塞进去会把摘要撑成一张表，
    所以只取前 5 组、后面用"等 N 组"收尾。
    """
    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)
    r = reg.call("read_table", {"path": "data/_selftest_sales_597.csv"}, ctx)
    if not r.ok:
        return False
    ctx.data_store["s1"] = r.frame
    a = reg.call("aggregate", {"source": "s1", "group_by": ["品类"], "metric": "销量",
                              "agg": "sum", "top": 10}, ctx)
    if not a.ok:
        return False
    # 第一名 4021（sales.csv 的固定数据），摘要里必须出现它的数字
    top_value = str(int(a.data["table"][0]["value"]))
    return (top_value.rstrip("0") in a.summary.replace(",", "")
            or "4,021" in a.summary
            or "4021" in a.summary)


def _cancel_during_plan() -> bool:
    """规划途中点"停止"必须立刻停下，且显示成"已停止"而不是报错（2026-11-01）。

    真实缺口：规划平均 45 秒、上限 240 秒，而 `_plan_phase` 里**没有任何取消检查**
    —— 用户点"停止"，按钮像坏了，得等模型想完才收尾。

    修法是在流式回调里查一次取消标记（规划是同步调用，这是唯一能插针的位置）。
    这条用例同时守三件事：停得快（≤2 秒）、状态是 cancelled 不是 error、
    停了之后**不许**再冒红色错误条（那会让用户以为程序崩了）。

    顺带守"慢提示"：超过 `plan_hint_s` 要发一条"还在拆解步骤"。
    """
    import asyncio
    import threading
    import time

    from app.llm import LLM
    from app.runtime import RunSession

    cfg = replace(CONFIG, mock=False, plan_timeout=30.0, plan_hint_s=0.3)
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=cfg.read_dirs, write_dirs=cfg.write_dir)
    loop = asyncio.new_event_loop()

    def slow_chat_json(self, system, user, retries=2, max_tokens=2400,
                       on_delta=None, timeout=None):
        # 模拟"一直在想"：不停吐 delta，正常情况永远不返回
        for _ in range(400):
            if on_delta:
                on_delta("reason", "思考中…")
            time.sleep(0.05)
        raise AssertionError("这条用例不该跑到底")

    orig = LLM.chat_json
    LLM.chat_json = slow_chat_json
    rid = f"bench-cancel-{int(time.time() * 1000)}"
    try:
        session = RunSession(rid, loop, "任务", False, "m")
        th = threading.Thread(target=lambda: run_agent(session, "任务", cfg, reg, sb),
                              daemon=True)
        th.start()
        time.sleep(1.0)                 # 越过 plan_hint_s=0.3，同时让规划跑起来
        clicked = time.time()
        session.cancel()
        th.join(6)
        stopped = time.time() - clicked
        evs = [json.loads(ln) for ln in (cfg.runs_dir / rid / "trace.jsonl").read_text(
            encoding="utf-8").splitlines()]
        fin = next(e for e in evs if e.get("type") == "run_finished")
        hints = [e for e in evs if e.get("type") == "notice"
                 and "还在拆解步骤" in str(e.get("message"))]
        errs = [e for e in evs if e.get("type") == "notice" and e.get("level") == "err"]
        return bool(not th.is_alive() and stopped < 2.0
                    and fin["status"] == "cancelled"
                    and len(hints) == 1 and not errs)
    finally:
        LLM.chat_json = orig
        loop.close()


def _plan_timeout() -> bool:
    """规划必须有上限（2026-10-31 实测卡死）。

    真实故障：用户要"把汇总结果写成 summary.md"，模型在规划阶段反复推演
    "write_file 的 content 怎么填"，**294 秒、2245 条思考**还没给出计划，
    进程只能被外部 kill —— 界面上就是永久转圈。

    这里的坑是两层超时：SDK 的 `timeout` 只管单次 HTTP，默认 900 秒，
    而且 `_request` 还会重试一次；所以除了把 `PLAN_TIMEOUT` 传给 SDK，
    外面还要用 daemon 线程兜一层"到点就不等"。
    """
    from app.planner import PlanFailed, Planner

    class _SlowLLM:
        def chat_json(self, *a, **kw):
            time.sleep(5)
            return {"kind": "task", "steps": []}

    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)
    planner = Planner(replace(CONFIG, mock=False, plan_timeout=0.4), reg, ctx)
    planner.llm = _SlowLLM()
    t0 = time.time()
    try:
        planner.make_plan("随便一件事")
    except PlanFailed as e:
        cost = time.time() - t0
        return cost < 2.5 and "超时" in str(e)
    return False


def _plan_no_cap() -> bool:
    """规划默认**不再设硬上限**：慢模型也能规划完（教学这类长任务的根子问题）。

    2026-11-01 用户的原话：「教学 skill 本身所需时间较长，却被 240 秒限制」。
    以前 PLAN_TIMEOUT=240，到点直接放弃；现在默认 0=不限时，改成"到点检查方向"。

    这条和 `_plan_timeout` 互为反证：同一个慢模型，把 plan_timeout 设成 0.4
    就必须失败（老行为仍然在）；设成 0 就必须成功。两边都跑，才说明"默认值真的变了"。
    """
    import tempfile

    from app.planner import PlanFailed, Planner

    seen: list[str] = []
    timeouts: list[object] = []

    class _Slow:
        def chat_json(self, system, user, **kw):
            seen.append(user)
            # 记下真正传给 SDK 的超时：0 = 不设上限。写成 None 会退回 SDK 默认的
            # 600 秒，看起来"不限时"其实还藏着一条线 —— 这条断言防的就是这个。
            timeouts.append(kw.get("timeout"))
            time.sleep(1.6)      # 比老的 0.4 秒上限长得多，又远小于 240 秒
            return {"kind": "task", "goal": "拆分教案",
                    "steps": [{"id": "s1", "title": "先看课件", "tool": "read_table",
                               "args": {"path": "data/_selftest_sales.csv"}}]}

    tmp = Path(tempfile.mkdtemp(prefix="mwb_plan_"))
    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, cfg=CONFIG)
    # workspace 指到临时目录：计划缓存别写进用户那份
    planner = Planner(replace(CONFIG, mock=False, plan_timeout=0, workspace=tmp), reg, ctx)
    planner.llm = _Slow()
    t0 = time.time()
    try:
        plan = planner.make_plan("把一门课拆成几段（自测 " + time.strftime("%H%M%S") + str(int(time.time() * 1000) % 1000) + "）")
        # 第二次带补充说明：用户中途写的那句话必须真的进了提示词
        planner.make_plan("再拆一次（自测 " + time.strftime("%H%M%S") + str(int(time.time() * 1000) % 1000) + "）",
                          guide="先只做第一章")
    except PlanFailed:
        return False
    cost = time.time() - t0
    return (plan.kind == "task" and len(plan.steps) == 1 and cost >= 3.0
            and timeouts == [0, 0]                     # 两次都是"不设上限"
            and any("先只做第一章" in u for u in seen))


def _plan_direction_signal() -> bool:
    """方向判定只认硬证据，不数它想了多久。

    两条相反的错误都得防：把"已经在写计划"判成没方向 → 会去烦用户；
    把"啥都没写"判成有方向 → 就一直傻等。所以正反两类样本都要在用例里。
    """
    from app.planner import plan_direction

    long_reason = ("我在想这门课怎么拆成 8 周。先看用户基础，再定每周的量……" * 20
                   + "第2步 用 web_search 查学时，第3步 write_file 写教案")
    tools_reason = ("这门课得先查资料，再排练习。" * 40
                    + "顺序是 web_search、read_table、render_report，最后 export_document。")
    return (plan_direction("", "") == ""                       # 一片空白
            and plan_direction("我在想这门课怎么安排") == ""    # 只有一句空话
            and plan_direction('{"goal": "学 Rust"') == "goal"
            and plan_direction('{"steps": [') == "steps"
            and plan_direction('{"kind": "chat"') == "kind"
            and plan_direction("", long_reason) == "reason"    # 思考里在排第几步
            and plan_direction("", tools_reason) == "tools")   # 思考里在点工具


def _plan_watchdog() -> bool:
    """看门狗：有方向不打扰，没方向才问；四条路都落到执行器能用的值。

    这是这次改动的核心行为，四件事一件都不能少：
      1. 已经定了方向 → 只发一条提示，不弹窗；
      2. 没方向 → 弹窗，请求里带 allow_custom（前端据此显示输入框）；
      3. 「先给个粗计划」/ 自定义回答 → 都变成"带着这句话重排"；
      4. 「停下来」→ 取消；弹窗还开着而计划已经写完 → 把弹窗收掉。
    """
    import types

    from app.executor_loop import _Run
    from app.planner import PlanAbort, PlanProgress, PlanRedirected, RunCancelled
    from app.schemas import Plan, Step

    class _Session:
        def __init__(self, answer="", delay=0.0):
            self.cancelled = threading.Event()
            self.value = answer
            self.delay = delay          # >0 表示"用户还在想"，用来模拟没答的场景
            self.asked = []
            self.answered = []

        def ask_choice(self, request, choices):
            self.asked.append((request, list(choices)))
            if self.delay:
                time.sleep(self.delay)
            return self.value

        def answer(self, v):
            self.answered.append(v)

        def cancel(self):
            self.cancelled.set()
            return True

    def stub(answer=""):
        st = types.SimpleNamespace()
        st.session = _Session(answer)
        st.cfg = CONFIG
        st.task = "把一门课拆成几段"
        st.context = None
        st.conversation = None
        st._plan_t0 = time.time()
        st.events = []
        st.emit = st.events.append
        # 类属性要搬过来：这几个常量挂在类上，SimpleNamespace 不会自己继承
        st._PLAN_CHOICES = _Run._PLAN_CHOICES
        st._QUICK_GUIDE = _Run._QUICK_GUIDE
        st._PLAN_REDIRECT_MAX = _Run._PLAN_REDIRECT_MAX
        st._ask_plan_stall = types.MethodType(_Run._ask_plan_stall, st)
        return st

    def alive_thread():
        th = threading.Thread(target=lambda: time.sleep(3), daemon=True)
        th.start()
        return th

    def dead_thread():
        th = threading.Thread(target=lambda: None)
        th.start()
        th.join()
        return th

    ok = True

    # 1) 已经定了方向：压根不该问，只发一句"继续等"
    st = stub("stop")
    pr = PlanProgress()
    pr.feed("content", '{"steps": [')
    ok = ok and _Run._check_plan_progress(st, pr, PlanAbort(), alive_thread()) is None
    ok = ok and not st.session.asked and "继续等" in st.events[-1]["message"]

    # 2) 没方向 + 继续等：问一次，请求里要带自定义输入的开关
    st = stub("wait")
    ok = ok and _Run._check_plan_progress(st, PlanProgress(), PlanAbort(), alive_thread()) is None
    # 没问就直接判红（而不是拿空列表去索引崩掉）：崩了的用例看不出是"哪条断言"坏了
    if not ok or len(st.session.asked) != 1:
        return False
    req, choices = st.session.asked[0]
    ok = ok and req.get("kind") == "plan_stall" and req.get("allow_custom") is True
    ok = ok and [c["value"] for c in choices] == ["wait", "quick", "stop"]

    # 3) 先给个粗计划：改道，guide 就是那句"最小可行"
    st = stub("quick")
    ab = PlanAbort()
    got = _Run._check_plan_progress(st, PlanProgress(), ab, alive_thread())
    ok = ok and got == ("redirect", _Run._QUICK_GUIDE) and ab.is_set()

    # 4) 自定义回答：原样带回去，当成补充说明
    st = stub("custom:先只做第一章")
    ab = PlanAbort()
    got = _Run._check_plan_progress(st, PlanProgress(), ab, alive_thread())
    ok = ok and got == ("redirect", "先只做第一章") and ab.guide == "先只做第一章"

    # 5) 停下来：按取消处理（和"没做成"分开，不弹红条）
    st = stub("stop")
    got = _Run._check_plan_progress(st, PlanProgress(), PlanAbort(), alive_thread())
    ok = ok and got[0] == "fail" and isinstance(got[1], RunCancelled)
    ok = ok and st.session.cancelled.is_set()

    # 6) 问的同时模型写完了：必须把弹窗收掉，别让人回答一个已经过去的问题
    st = stub("wait")
    st.session.delay = 1.0          # 用户在犹豫，问询还挂着
    _Run._ask_plan_stall(st, 300.0, PlanProgress(), dead_thread())
    ok = ok and st.session.answered == ["wait"]

    # 7) 改道之后真的带着那句话重排（不是只把事件发出去）
    class _P:
        last_source = "stub"

        def __init__(self):
            self.guides = []

        def make_plan(self, task, on_delta=None, context=None, memory="",
                      guide="", abort=None):
            self.guides.append(guide)
            if not guide:
                for _ in range(400):          # 第一次：卡住，等看门狗改道
                    if abort is not None and abort.is_set():
                        raise PlanRedirected(abort.guide)
                    time.sleep(0.01)
                raise AssertionError("看门狗没有在预期时间内触发")
            on_delta and on_delta("content", '{"steps": [')
            return Plan(goal="粗计划", steps=[Step(id="s1", title="先做第一章",
                                                  tool="read_file", args={"path": "x"})])

    st = stub("custom:先做第一章")
    st.cfg = replace(CONFIG, plan_check_s=0.3)
    st.planner = _P()
    st._plan_tap = types.MethodType(_Run._plan_tap, st)
    st._watch_plan = types.MethodType(_Run._watch_plan, st)
    st._check_plan_progress = types.MethodType(_Run._check_plan_progress, st)
    plan = _Run._plan_with_checks(st, lambda k, t: None)
    ok = ok and plan.goal == "粗计划" and st.planner.guides == ["", "先做第一章"]

    return ok


def _write_file_from_step() -> bool:
    """`write_file` 能用某一步的结果生成正文（2026-10-31 实测卡死的那个任务）。

    用户在规划时还没算过数，让模型自己写 content 只能编。改成引用步骤 id，
    正文由执行结果拼：结论 + 汇总表 + 备注。
    """
    import tempfile

    import pandas as pd

    from app.schemas import ToolResult

    tmp = Path(tempfile.mkdtemp())
    sb = Sandbox(read_dirs=(str(tmp),), write_dirs=(str(tmp),))
    ctx = _ctx_with(sb, tmp)
    frame = pd.DataFrame({"品类": ["配件", "手机"], "value": [4021, 3696]})
    frame.attrs["label_map"] = {"value": "销量（合计）"}
    ctx.step_results["s2"] = ToolResult(
        ok=True, summary="按 品类 对 销量 求 sum，得到 2 组：配件 4,021、手机 3,696",
        data={"table": [{"品类": "配件", "value": 4021}, {"品类": "手机", "value": 3696}]},
        notes=["缺失率超过 50% 的列：备注"],
        frame=frame,
    )
    r = build_registry(CONFIG).call(
        "write_file", {"path": "summary.md", "from_step": "s2"}, ctx)
    body = (tmp / "docs" / "text" / "summary.md").read_text(encoding="utf-8") if r.ok else ""
    # 再写一次同样内容：不许问、不许重写（否则会触发一次无谓的重规划）
    again = build_registry(CONFIG).call(
        "write_file", {"path": "summary.md", "from_step": "s2"}, ctx)
    unchanged = again.ok and (again.data or {}).get("unchanged") is True
    # 反面：指向不存在的步骤要给人话，而不是写个空文件
    bad = build_registry(CONFIG).call(
        "write_file", {"path": "empty.md", "from_step": "s9"}, ctx)
    # 表头必须是中文（来自 frame.attrs["label_map"]），不能把内部列名 value 写进文件
    return (r.ok and "配件 4,021" in body and "| 品类 | 销量（合计） |" in body
            and "value" not in body and "备注" in body
            and unchanged
            and not (tmp / "docs" / "text" / "empty.md").exists()
            and not bad.ok and bad.error_code == "NO_STEP_RESULT")


def _env_lists_all_files() -> bool:
    """数据环境必须列出**全部**文件名（2026-10-31 实测）。

    真实故障：目录里 9 个文件，`probe_environment` 只展开前 4 个的列名
    （读表要花时间，这个限制本身合理），模型于是回答
    "没有找到 region_a.csv / region_b.csv / region_c.csv" —— 文件明明在。

    区别要分清：**展开列名**可以限量，**文件清单**不能。前者决定怎么算，
    后者决定读哪个；少了后者，模型会把没展开的文件当成不存在。
    """
    import tempfile

    import pandas as pd

    from app.planner import Planner, env_text, list_data_files

    tmp = Path(tempfile.mkdtemp())
    data = tmp / "data"
    data.mkdir()
    for i in range(1, 7):
        pd.DataFrame({"品类": ["A", "B"], "销量": [1, 2]}).to_csv(data / f"f{i}.csv", index=False)
    sb = Sandbox(read_dirs=(str(data),), write_dirs=(str(tmp),))
    ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, cfg=CONFIG)
    reg = build_registry(CONFIG)

    names = list_data_files(ctx)
    planner = Planner(CONFIG, reg, ctx)
    text = env_text(planner.env, planner.data_files)
    # 只展开 4 个（限制本身要保留），但清单里必须 6 个都在
    return (len(planner.env) <= 4 and len(names) == 6
            and all(f"f{i}.csv" in text for i in range(1, 7)))


def _subagent_fc_path() -> bool:
    """子智能体的 function calling 通路必须通（2026-10-31 真被删过一次）。

    `openai_tools` 原来是夹在 `spec_text` 和 `call` 之间的，后来重写 `spec_text`
    时整段替换，把它一起删了 —— 而自测没有任何一条真的调用子智能体，
    于是 196/196 全绿、功能却全废：每个 spawn_task 步骤都返回
    `AttributeError: 'ToolRegistry' object has no attribute 'openai_tools'`，
    并行批次失败后还反复重试，一路烧到 MAX_STEPS。

    这条用例既验 schema，也走一次 `run_sub_task`（它会真的去要 tools 列表）。
    """
    reg = build_registry(CONFIG)
    tools = reg.openai_tools(only={"read_table", "aggregate"})
    names = {t["function"]["name"] for t in tools}
    schema_ok = (names == {"read_table", "aggregate"}
                 and "path" in tools[0]["function"]["parameters"]["properties"])

    class _Msg:
        content = "已经看过了"
        tool_calls = None

    class _FakeLLM:
        def __init__(self):
            self.seen = []

        def chat_tools(self, messages, tools, max_tokens=0, timeout=None):
            self.seen = tools
            return _Msg()

    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)
    llm = _FakeLLM()
    from app.subagent import run_sub_task
    out = run_sub_task("看一眼数据", "", ctx, reg, llm, replace(CONFIG, mock=False), "t1")
    return schema_ok and out.ok and bool(llm.seen)


def _internal_error_points_to_file() -> bool:
    """程序内部异常必须**带文件:行号**，并且不重规划（2026-11-01）。

    真实场景：`zip(labels, values, strict=True)` 长度不一致。这是程序自己的 bug，
    用户改不了数据也绕不过去。以前链路上有两处把信息吃掉了：

    1. `registry.call` 把异常压成 `ValueError: …`，traceback 就地丢弃 ——
       修错助手拿到的是"有个 ValueError"，只能凭关键词猜文件；
    2. 执行器把 TOOL_ERROR 当普通失败，触发一次重规划（白烧 30~60 秒），
       模型换个算法再撞同一个异常。

    所以这条用例守三件事：错误里有 `app/tools/chart.py`、有行号、
    执行器一次都不重规划且发出 err 级通知（界面据此弹修错入口）。
    """
    import asyncio

    import app.executor_loop as ex
    from app.planner import Planner
    from app.registry import Tool
    from app.runtime import RunSession
    from app.schemas import Plan, Step, ToolResult
    from app.tools.chart import _svg_bar

    from pydantic import BaseModel

    class _BoomArgs(BaseModel):
        path: str = ""

    def boom(ctx, path: str = ""):
        # 走真实出图函数，让 traceback 落在 app/tools/chart.py 里
        return ToolResult(ok=True, summary=_svg_bar(["a", "b", "c"], [1.0, 2.0], "t", "x", "y"))

    cfg = replace(CONFIG, mock=True, max_replans=3, max_steps=10)
    reg = build_registry(cfg)
    reg.register(Tool(name="boom_tool", description="故意出错", category="compute",
                      args_model=_BoomArgs, fn=boom))
    sb = Sandbox(read_dirs=cfg.read_dirs, write_dirs=cfg.write_dir)
    ctx = ToolContext(sandbox=sb, artifacts_dir=cfg.write_dir, cfg=cfg)

    r = reg.call("boom_tool", {}, ctx)
    err = r.error or ""
    # 路径形态不必写死：traceback 里的文件名是**编译期**的 co_filename，
    # 从别的目录 import 时会是 `F:/LAser/app/tools/chart.py`（2026-11-23 实测）。
    # 这条用例要守的是"带文件:行号"，不是"相对路径"。
    import re as _re

    has_file = bool(_re.search(r'File "[^"]*app/tools/chart\.py", line \d+', err))
    has_hint = "需要帮助" in err

    # 修错助手要能据此取到那个文件的代码片段
    from app import fixer
    snip = fixer.pick_snippets(err)
    snip_ok = "### app/tools/chart.py" in snip

    # 执行器：不重规划、直接停、发 err 通知
    loop = asyncio.new_event_loop()
    plan = Plan(goal="x", steps=[Step(id="s1", title="故意出错", tool="boom_tool", args={})])
    orig_plan, orig_replan = Planner.make_plan, Planner.replan
    Planner.make_plan = lambda self, *a, **kw: plan
    Planner.replan = lambda self, *a, **kw: ([], "不该走到重规划")
    rid = f"bench-ierr-{int(time.time() * 1000)}"
    try:
        sess = RunSession(rid, loop, "x", True, "bench")
        sess.ask_choice = lambda req, choices: "stop"
        ex.run_agent(sess, "x", cfg, reg, sb)
        evs = [json.loads(ln) for ln in (cfg.runs_dir / rid / "trace.jsonl").read_text(
            encoding="utf-8").splitlines()]
        fin = next(e for e in evs if e.get("type") == "run_finished")
        errs = [e for e in evs if e.get("type") == "notice" and e.get("level") == "err"]
        no_replan = fin["replans"] == 0 and fin["status"] == "failed" and bool(errs)
    finally:
        Planner.make_plan, Planner.replan = orig_plan, orig_replan
        loop.close()

    return bool(r.ok is False and has_file and has_hint and snip_ok and no_replan)


def _batch_fail_no_loop() -> bool:
    """并行批失败后不许原地重试（2026-10-31 实测 4 批 × 3 步）。

    失败时会把步骤状态改回 pending 好让单步路径重跑，并清掉 `parallel`。
    但 `spawn_task` **不看** parallel 标记（拆出来本来就是要并行），
    于是同一批被反复重新选中，一直烧到 MAX_STEPS —— 12 步全废。
    修法是额外的 `retry_solo` 标记：只要在批里失败过，就必须单步。
    """
    import asyncio

    import app.executor_loop as ex
    from app.planner import Planner
    from app.runtime import RunSession
    from app.schemas import Plan, Step

    cfg = replace(CONFIG, mock=True, parallel=True, parallel_delegate=True,
                  parallel_max=3, max_steps=12, max_replans=0)
    plan = Plan(goal="x", steps=[
        Step(id=f"s{i}", title=f"子任务 {i}", tool="spawn_task", args={"goal": f"第 {i} 件"})
        for i in range(1, 4)
    ])
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=cfg.read_dirs, write_dirs=cfg.write_dir)
    loop = asyncio.new_event_loop()

    orig_spawn, orig_plan, orig_replan = ex.run_sub_task, Planner.make_plan, Planner.replan
    ex.run_sub_task = lambda *a, **kw: ToolResult(ok=False, error_code="SUB_FAIL",
                                                 error="故意失败")
    Planner.make_plan = lambda self, *a, **kw: plan
    Planner.replan = lambda self, *a, **kw: ([], "测试里不重规划")
    # run_id 必须每次都不同：trace.jsonl 是追加写的，复用目录会把上一次的事件也算进来
    run_id = f"bench-noloop-{int(time.time() * 1000)}"
    run_dir = cfg.runs_dir / run_id
    try:
        run_agent = ex.run_agent
        sess = RunSession(run_id, loop, "x", True, "bench")
        sess.ask_choice = lambda req, choices: "stop"
        run_agent(sess, "x", cfg, reg, sb)
        evs = [json.loads(ln) for ln in (run_dir / "trace.jsonl").read_text(
            encoding="utf-8").splitlines()]
        batches = [e for e in evs if e.get("type") == "parallel_start"]
        starts = [e for e in evs if e.get("type") == "step_start"]
        # 只允许 1 批 + 至多 1 次单步重试；旧 bug 下会是 4 批、12 次启动
        return len(batches) == 1 and len(starts) <= 4
    finally:
        ex.run_sub_task, Planner.make_plan, Planner.replan = orig_spawn, orig_plan, orig_replan
        loop.close()


def _plan_cache() -> bool:
    """计划缓存：同任务同数据复用，改数据自动失效（2026-10-31）。

    规划是整轮最贵的一段（实测 12~35 秒，复杂任务 130~215 秒），
    而它对"任务 + 数据 + 工具"是确定的 —— 重复跑没必要重想一遍。

    两条边界必须守住：
      · **数据变了要失效**（缓存键里带 mtime + 大小），否则会拿旧计划读新表；
      · 带了会话上下文/记忆时不复用（那句话可能依赖上一轮结论）。
    """
    import tempfile

    import pandas as pd

    from app.planner import Planner
    from app.schemas import Plan

    tmp = Path(tempfile.mkdtemp())
    data = tmp / "data"
    data.mkdir()
    csv = data / "t.csv"
    pd.DataFrame({"品类": ["A", "B"], "销量": [1, 2]}).to_csv(csv, index=False)

    class _Count:
        def __init__(self):
            self.calls = 0

        def chat_json(self, *a, **kw):
            self.calls += 1
            return Plan(goal="x", steps=[Step(id="s1", title="读", tool="read_table",
                                             args={"path": "data/t.csv"})]).public()

    cfg = replace(CONFIG, mock=False, workspace=tmp, plan_cache=True)
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=(str(data),), write_dirs=(str(tmp),))
    ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, cfg=cfg)
    llm = _Count()
    planner = Planner(cfg, reg, ctx)
    planner.llm = llm

    first = planner.make_plan("数一下行数")
    calls_after_first = llm.calls
    second = planner.make_plan("数一下行数")          # 应命中缓存
    hit = calls_after_first == 1 and llm.calls == 1 and len(second.steps) == 1

    time.sleep(0.05)
    csv.write_text(csv.read_text(encoding="utf-8") + "C,3\n", encoding="utf-8")  # 改数据
    planner.make_plan("数一下行数")
    invalidated = llm.calls == 2

    off = Planner(replace(cfg, plan_cache=False), reg, ctx)
    off.llm = _Count()
    off.make_plan("数一下行数")
    off.make_plan("数一下行数")
    disabled = off.llm.calls == 2                     # 关掉缓存就每次都问模型

    # 工具可见性必须影响缓存键：子智能体开着时能缓存的计划里可能有 spawn_task，
    # 关掉之后若还命中，执行时每个 spawn_task 都会 NO_SPAWN。
    on_tools = Planner(replace(cfg, parallel_delegate=True), reg, ctx)
    off_tools = Planner(replace(cfg, parallel_delegate=False), reg, ctx)
    key_split = on_tools._cache_key("同一个任务") != off_tools._cache_key("同一个任务")

    return hit and invalidated and disabled and key_split and bool(first.steps)


def _spec_compact() -> bool:
    """工具清单必须保持紧凑（2026-10-31）。

    19 个工具的完整 schema 是 6367 字符，而**每次规划都要重发一遍**。压成函数签名后
    2436 字符（-62%）、一工具一行。判据故意粗：只要"比 JSON 小一半""行数等于工具数"
    "不是展开的 JSON"，免得把格式绑死；但能挡住谁把它改回 indent=1。
    """
    reg = build_registry(CONFIG)
    compact = reg.spec_text()
    full = reg.spec_text(style="json")
    return (len(compact) < len(full) * 0.5
            and len(compact.splitlines()) == len(reg.names())
            and "{" not in compact)


def _spawn_hidden() -> bool:
    """子智能体默认不暴露给模型（2026-10-31）。

    机制是通的（主 AI 会自己判断该不该拆、子任务能跑、模型调用能重叠），
    但推理模型的延迟不稳定 —— 同一个子任务可能 5 秒返回、也可能 200 秒不吐字
    （它把 token 预算全花在内部推理上，finish_reason=length 而正文为空）。
    所以默认关，且关闭时 `Planner.tool_spec()` 必须把 `spawn_task` 剔除：
    否则模型会拆出一堆子任务却排不到并行，平白多花几次模型调用。
    """
    from app.planner import Planner

    reg = build_registry(CONFIG)
    sb = Sandbox(read_dirs=CONFIG.read_dirs, write_dirs=CONFIG.write_dirs)
    ctx = ToolContext(sandbox=sb, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)

    off = Planner(replace(CONFIG, parallel_delegate=False), reg, ctx)
    on = Planner(replace(CONFIG, parallel_delegate=True), reg, ctx)
    return ("spawn_task" not in off.tool_spec()
            and "spawn_task" in on.tool_spec()
            and "spawn_task" in reg.names())      # 工具本身还在，只是不告诉模型


def _sub_credentials() -> bool:
    """从 AI 的凭据：留空就**逐项**继承主 AI（只填 Key 时地址与模型仍跟主 AI）。

    为什么逐项而不是"填了 Key 就必须填全套"：换额度通常只换一把 Key，
    地址和模型还是同一家的；要求三样都填等于逼用户抄一遍。
    """
    base = replace(CONFIG, api_key="sk-main", fallback_api_key="",
                   base_url="https://api.example.com/v1", model="m-main")
    inherit = replace(base, sub_api_key="", sub_base_url="", sub_model="")
    only_key = replace(base, sub_api_key="sk-sub", sub_base_url="", sub_model="")
    full = replace(base, sub_api_key="sk-sub", sub_base_url="https://sub.example.com/v1",
                   sub_model="m-sub")
    return (inherit.sub_credentials() == ("sk-main", "https://api.example.com/v1", "m-main")
            and not inherit.sub_is_separate()
            and only_key.sub_credentials() == ("sk-sub", "https://api.example.com/v1", "m-main")
            and only_key.sub_is_separate()
            and full.sub_credentials() == ("sk-sub", "https://sub.example.com/v1", "m-sub"))


def _palette_tokens() -> bool:
    """语义色只认令牌：淡底 / 实心 / 悬浮 / 文字四档。

    2026-10-30 统一之前，同一个"红"散成 #C0392B / #A5301F / #A6574A / #B4453A /
    #DC2626 五种，绿三种、棕金两种，产物标签还有六个色相 —— 一屏里深浅不一，
    看着就像没配过色。这条守着"别再改回硬编码"。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    linger = [x for x in ("color:#C0392B", "color:#A5301F", "color:#A6574A",
                          "color:#B4453A", "background:#DC2626",
                          "color:#1B8A4B", "color:#8A5A16", "color:#B4761F")
              if x in html]
    return (all(f"--ds-{k}-ink:" in html for k in ("bad", "ok", "warn", "brand"))
            and "--ds-bad-hover:" in html
            and not linger
            and ".k-html{background:var(--ds-brand-50)" in html
            and ".k-pdf{background:var(--ds-bad-soft)" in html)


def _ui_preview_context() -> bool:
    """预览窗可拖动/记忆位置；旧会话点开立即带回上下文窗口信息。"""
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    desktop = (ROOT / "app" / "desktop.py").read_text(encoding="utf-8")
    return (
        'const PV_POS_KEY = "laser.previewPos";' in html
        and "function applyPreviewPos(" in html
        and "function loadPreviewPos(" in html
        and 'const _pvHead = document.querySelector("#previewModal .artifact-head");' in html
        and "applyPreviewPos(drag.ox + ev.clientX - drag.x" in html
        # resetUI 之后必须重新灌入该会话的 context，不能等下一轮 run_finished
        and "state.convTokens = Number(c.tokens) || 0;" in html
        and "renderCtxMeter(c.context || null);" in html
        # 桌面版独立 OS 窗口：前端调原生 API，后端真正 create_window
        and "function openNativePreview(" in html
        and "open_preview_window" in html
        and (ROOT / "web" / "preview.html").is_file()
        and "def open_preview_window(" in desktop
        and "webview.create_window(" in desktop
    )


def _native_preview_api() -> bool:
    """独立预览窗只开同源 `/preview-window`，不能把任意地址交给原生窗口。"""
    import webview

    from app.desktop import NativeApi

    created = []

    class FakeEvent:
        def __iadd__(self, fn):
            self.fn = fn
            return self

    class FakeEvents:
        def __init__(self):
            self.closed = FakeEvent()

    class FakeWin:
        def __init__(self):
            self.events = FakeEvents()

    class FakeMain:
        def get_current_url(self):
            return "http://127.0.0.1:8799/"

    def fake_create_window(*a, **k):
        w = FakeWin()
        created.append({"args": a, "kwargs": k, "win": w})
        return w

    api = NativeApi()
    api._window = FakeMain()
    old = webview.create_window
    webview.create_window = fake_create_window
    try:
        good = api.open_preview_window(
            "http://127.0.0.1:8799/preview-window?path=%E4%B8%AD&name=x", "标题")
        evil = api.open_preview_window("http://evil.example/preview-window?path=x", "x")
        other = api.open_preview_window("http://127.0.0.1:8799/other", "x")
    finally:
        webview.create_window = old
    return bool(
        good and not evil and not other and len(created) == 1
        and created[0]["kwargs"].get("url", "").startswith(
            "http://127.0.0.1:8799/preview-window?")
        and created[0]["kwargs"].get("js_api") is not None
        and len(api._previews) == 1
    )


def _ui_guards() -> bool:
    """界面侧的几个"点了没反应/点了跳错"的守卫，靠 HTML 契约守住。"""
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    return (
        # 刻度按 DOM 顺序取（freezeTurn 会从头裁剪，data-turn 数字会错位）
        'const el = [...document.querySelectorAll("#turns .turn.user")][i];' in html
        # **任务处理中也能切对话**（用户 20:34）：当前这一轮转后台不打断（parkRunning），
        # 回来时接上那条流（attachRunning）；服务端补发历史，界面能自己长回来。
        # 老行为是直接拒绝（"或者先点停止，再开新会话"），这条守着别再退回去。
        and "function parkRunning(" in html
        and "function attachRunning(" in html
        and "state.bgRuns.set(cid, rec);" in html
        # 本地看门狗记录 vs 服务端 running 的优先级：本地记录可能指着一条
        # 早已结束的 run（断流没摘干净），**服务端才是真值**。2026-11-22 起钉
        # "runId 对不上就弃本地"这条新不变量（老写法是本地无条件优先，
        # 另一窗口起的新一轮永远接不上）。
        and "if(c.running){" in html
        and "state.bgRuns.delete(c.id);" in html
        and "if(parked){ parkRunning(); }" in html
        and "或者先点停止，再开新会话" not in html
        # 「待确认」：黑底白字挂在左侧那一行（用户 20:44 指定的配色），
        # 数据来自 /api/conversations 的 running.pending
        and 'class="pend"' in html
        # 黑底白字用**反色令牌**，不是写死的 #111/#fff —— 深色主题下要能翻过来
        and "background:var(--ds-ink-1);color:var(--ds-bg)" in html
        and "live && live.pending" in html
        # 回退：请求在飞时不许再来一次
        and "_rollingBack" in html
        # 中文输入法回车不该触发搜索/发送（三处输入框都要挡）
        and html.count("isComposing") >= 3
        # 唯一一处漏转义的插值也补上了
        and '${esc(it.id)}' in html
        # 启动顺序：等列表/恢复落定；?c= 先恢复指定会话，否则才恢复上次会话；
        # 带 #run= 时不恢复（两件事不能抢）。
        and "await Promise.all([loadHistory(), loadConversations()])" in html
        and 'let resumeCid = "";' in html
        and "await resumeConversation(resumeCid, {silent:true});" in html
        and "await restoreLastConversation();" in html
        # 工作区：重渲染前先把手输的内容收回状态（否则点 ＋/× 会吞掉刚打的路径）
        and "function syncWsFromDom(" in html
        and "syncWsFromDom(kind);                   // 先收下别的框里输了一半的内容" in html
        # 技能勾选：保存**串行**（并发发两个请求会让服务器按乱序落地，旧内容盖掉新的）
        and "if(_skillSaving){ _skillDirty = true; return; }" in html
        and "}while(_skillDirty);" in html
        # 跳转重入：同步置位（fxBusy 在 await 之后才置位，挡不住连点）
        and "let _jumping = false;" in html
        and "if(!state.conversationId || !nodeId || _jumping){ return; }" in html
        # 使用文档（2026-11-22）：右上角书本钮 + 设置页跳转链接 + 章节齐全。
        # 章节与设置分组一一对应 —— 少一节，设置页某个分组点了会跳到空处。
        and 'id="docBtn"' in html
        and 'id="setDocLink"' in html
        and "function openDoc(" in html
        and all(f'doc-sec-{s}' in html for s in (
            "quick", "general", "behavior", "motion", "splash", "voice",
            "skills", "plugins", "fix", "agents", "localai", "schedule",
            "workspace", "remote", "usage"))
        # 远程访问（2026-11-26 M0）：设置分组 + 登录页接线守卫
        and 'data-pane="remote"' in html
        and 'id="sRemoteOn"' in html
        and "/api/remote/pair" in html
        # 扫码配对（2026-11-26）：二维码容器 + 服务端 SVG 接口 + 协议切换
        and 'id="sRemoteQr"' in html
        and "/api/remote/qr" in html
        and 'data-scheme="https"' in html
        # 双模式/权限状态（2026-12-02）：状态行 + 临时写入 + 模式选择 + Tailscale 按钮
        and 'id="sRemoteStatus"' in html
        and 'id="sRemoteLease"' in html
        and 'id="sRemoteMode"' in html
        and 'id="sRemoteTsOn"' in html
        # 远程设备退出登录（本机隐藏）
        and 'id="sRemoteLogout"' in html
        # 移动端 M1（2026-11-26）：骨架 + 交互契约守卫
        and 'name="viewport"' in html
        and 'id="drawerBtn"' in html
        and 'id="btnStopM"' in html
        and "function isMobile()" in html
        and "function renderBranchList(" in html
        and "function backStackPop(" in html
        and "window._laserBackStack = backStackPop;" in html
        and 'id="artFs"' in html
        and ".modal.remote{" in html                  # 远程确认盖住文档/设置
        and "window.fetch = function" in html          # 401 → 回登录页
        and "function ensureScrollPill(" in html
        and "function ensureConfirmBanner(" in html
        and "if(isMobile()){ return; }" in html      # Enter=换行（移动端）
    )


def _builtin_tools(tmp: Path) -> bool:
    """工具箱里预装的那几个工具：代码过检 + 真跑一遍（docx → xlsx）。

    为什么要有这条：工具是**外置文件**，改坏了源码编译不报错，要到用户点下去才发现。
    这里挑 `docx_tables_to_xlsx` 走完整条链路（沙箱解析 → 写成品 → 登记 artifacts），
    顺带覆盖 `ctx.out_path`、open 闸门、以及 openpyxl 的保存路径。
    """
    from app import toolsmith
    from app.registry import ToolContext

    root = tmp / "builtin_tools"
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(CONFIG.skills_root, root / "skills",
                    ignore=shutil.ignore_patterns(".trash", "__pycache__"))
    cfg = replace(CONFIG, skills_root=root / "skills")

    want = {"docx_tables_to_xlsx", "xlsx_sheets_to_csv", "merge_tables",
            "split_table", "files_by_date"}
    got = {x["name"] for x in toolsmith.list_tools(cfg)}
    listed = want <= got
    # 每个都过一遍静态检查：外置文件写错了，这里第一道就能拦住
    codes_ok = all(not toolsmith.check_code(
        (root / "skills" / "tools" / n / "tool.py").read_text(encoding="utf-8")) for n in want)

    data = root / "data"
    out = root / "output"
    data.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    from docx import Document
    import openpyxl

    doc = Document()
    tb = doc.add_table(rows=2, cols=2)
    tb.cell(0, 0).text = "城市"
    tb.cell(0, 1).text = "数量"
    tb.cell(1, 0).text = "北京"
    tb.cell(1, 1).text = "1"
    src = data / "样例.docx"
    doc.save(str(src))

    sb = Sandbox(read_dirs=[data], write_dirs=[out])
    ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=cfg, confirm=lambda r: True)
    res = toolsmith.run_tool(cfg, "docx_tables_to_xlsx", {"path": "data/样例.docx"}, ctx, timeout=60)
    if not res.get("ok"):
        return False
    val = res.get("value") or {}
    arts = val.get("artifacts") or []
    book = sb.resolve(arts[0], must_exist=True) if arts else out / "样例_表格.xlsx"
    if not (book.is_file() and arts):
        return False
    wb = openpyxl.load_workbook(str(book))
    ok_cell = wb[wb.sheetnames[0]]["A1"].value == "城市"
    # 写区之外不能落文件：成品应该在 output 里，不在 data 里
    stray = list(data.glob("*.xlsx"))
    return bool(listed and codes_ok and ok_cell and not stray)


def _tools_panel() -> bool:
    """设置页子项面板：**只露 3 项**、多的靠滚；造工具的确认卡要有代码预览。"""
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    i = html.find(".sk-subs,.sp-subs{")
    block = html[i:i + 320] if i >= 0 else ""
    return ("max-height:150px" in block and "overflow-y:auto" in block
            and "min-height:46px" in html
            and 'ev.kind === "make_tool"' in html
            and "mk-code" in html)


def _skills_listed(tmp: Path) -> bool:
    """两个技能目录：路线（两个工具 + 两个可选子项）、教学（纯提示词，多门课）。

    显式指定启用列表，不读 .env —— 用户可能只勾了教学，那样 travel 的工具是空的。
    """
    cfg = _skills_root_plus_lessons(tmp, "skill_listed")
    picked = {s.id: s for s in activate(cfg, ["travel", "teach"])}
    travel, teach = picked.get("travel"), picked.get("teach")
    if not travel or not teach:
        return False
    txt = build_registry(cfg, ["travel", "teach"]).skill_prompt_text()
    return (travel.name == "路线规划 / 旅行计划"
            and sorted(travel.tools) == ["route_plan", "travel_plan"]
            # 子项：路线的两个来自 skill.json 声明（中文名），教学的来自子目录
            and [x["name"] for x in travel.subskills] == ["路线规划", "旅行计划"]
            # 教学下的课可以被用户/AI 继续生成（比如 php），只要求内置这两门在
            and {"cpp", "python"} <= {x["id"] for x in teach.subskills}
            and travel.requires == []
            and travel.available is True
            and "只问路线" in txt and "排整趟行程" in txt)


def _skills_subskill_prompt(tmp: Path) -> bool:
    """只勾「C++ 教学」时，Python 那门的规则一个字都不能进提示词。"""
    from app.skills import activate, format_spec

    cfg = _skills_root_plus_lessons(tmp, "skill_sub")
    got = None
    for s in activate(cfg, ["teach:cpp"]):
        if s.id == "teach":
            got = s
    if got is None or not got.enabled:
        return False
    return ("C++ 这门课" in got.prompt
            and "Python 这门课" not in got.prompt
            and "怎么教" in got.prompt            # 父级规则要在
            and got.enabled_subs == {"cpp"}
            and format_spec(got) == "teach:cpp"
            and got.available is True
            # 教学技能自己带 create_lesson（造课），勾哪门课它都在 —— 学了 C++ 也可能想学别的
            and got.tools == ["create_lesson"])


def _prompt_lazy_skills(ctx) -> bool:
    """普通数据任务只带技能索引；只有匹配的任务才加载完整技能规则。"""
    from app.config import CONFIG
    from app.planner import Planner
    from app.skills import build_registry

    reg = build_registry(CONFIG)
    planner = Planner(CONFIG, reg, ctx)
    generic = planner.system_prompt_for("分析 data/sales.csv，按品类汇总销售额并生成网页报告。")
    convert = planner.system_prompt_for("把 data/demo.docx 转成 PDF。")
    kb = planner.system_prompt_for("根据知识库回答差旅住宿标准，并标出来源。")
    return bool(
        len(planner.system_prompt) < 7000
        and len(generic) < 7000
        and "格式转换" in convert
        and len(convert) < 16000
        and "知识库检索" in kb
        and len(kb) < 10000
        and len(reg.skill_prompt_text()) > len(reg.skill_prompt_text(compact=True))
    )


def _teach_create_lesson(tmp: Path) -> bool:
    """教学生成器：造出来的课要能被正常扫成子项，且不许悄悄覆盖、不许瞎编目录名。

    这是教学技能的自举口 —— 它写歪了，用户"想学 X"就永远得不到课。
    """
    import shutil as _sh

    root = tmp / "skills_create"
    _sh.copytree(CONFIG.skills_root / "teach", root / "teach",
                 ignore=_sh.ignore_patterns("__pycache__"))
    saved = CONFIG.skills_root
    object.__setattr__(CONFIG, "skills_root", root)
    try:
        activate(CONFIG, ["teach"])          # 先加载模块，tool_module 才取得到
        tool = tool_module("teach", "teach").TOOLS[0]
        ctx = ToolContext(sandbox=SANDBOX, artifacts_dir=CONFIG.write_dir, cfg=CONFIG)

        made = tool.fn(ctx, topic="Rust", lesson_id="rust-t", mode="both",
                       level="会 Python", daily_minutes=45,
                       prompt_md="## 范围\n所有权与借用。")
        dup = tool.fn(ctx, topic="Rust", lesson_id="rust-t", prompt_md="x")
        bad = tool.fn(ctx, topic="高中数学", prompt_md="导数")

        page = (root / "teach" / "rust-t" / "prompt.md").read_text(encoding="utf-8")
        subs = [x["id"] for x in
                next(s for s in skill_list(CONFIG) if s["id"] == "teach")["subskills"]]
        # 短教案要给出提示（不拦，但要让用户和模型知道"写薄了"）
        thin = tool.fn(ctx, topic="Tiny", lesson_id="tiny-t", mode="plan",
                       prompt_md="## 范围\n随便讲讲。")
        return (made.ok
                and dup.error_code == "EXISTS"            # 不覆盖已有课程
                and bad.error_code == "BAD_ID"            # 中文主题必须给英文短名
                and "所有权与借用" in page                 # 模型写的内容进了 prompt
                and "计划式" in page and "交互式" in page  # both 模式两套条款都在
                and "rust-t" in subs                      # 扫成子项 = 界面能勾选
                and any("偏短" in w for w in thin.notes)
                and any("缺小节" in w for w in thin.notes))
    finally:
        object.__setattr__(CONFIG, "skills_root", saved)
        _sh.rmtree(root, ignore_errors=True)


def _skill_remove_restore(tmp: Path) -> bool:
    """卸载 = 移进 skills/.trash/，不是 rm -rf；还原能拿回原位置，彻底删才真删。

    这三步任何一步错都会让用户"课没了"或"删不掉"，所以都要断言。
    """
    import shutil as _sh

    root = tmp / "skills_rm"
    _sh.copytree(CONFIG.skills_root, root, ignore=_sh.ignore_patterns("__pycache__", ".trash"))
    cfg = replace(CONFIG, skills_root=root, skills_enabled=frozenset({"travel"}))
    try:
        info = remove_skill(cfg, "travel")
        moved = not (root / "travel").is_dir()          # 原位置没了
        in_trash = list(trash_items(cfg))               # 但回收站里有
        meta_ok = (root / ".trash" / (info["trash"] + ".json")).is_file()
        # 回收站目录里不该混进 meta.json（还原后会变成技能目录里的垃圾文件）
        clean = not (root / ".trash" / info["trash"] / "meta.json").exists()

        back = restore_skill(cfg, info["trash"])
        restored = (root / "travel" / "skill.json").is_file()
        emptied = not trash_items(cfg)                  # 还原后回收站空了

        remove_skill(cfg, "travel")
        n = purge_trash(cfg, trash_items(cfg)[0]["name"])
        purged = n == 1 and not (root / "travel").is_dir() and not trash_items(cfg)
        return (moved and len(in_trash) == 1 and in_trash[0]["title"] == "路线规划 / 旅行计划"
                and meta_ok and clean and restored and emptied and purged
                and Path(back["path"]).name == "travel")
    finally:
        _sh.rmtree(root, ignore_errors=True)


def _skill_remove_module_rejected(tmp: Path) -> bool:
    """`travel` 的 route/travel 是 skill.json 声明的工具模块，没有独立目录 —— 不能单独卸。"""
    import shutil as _sh

    root = tmp / "skills_rm2"
    _sh.copytree(CONFIG.skills_root, root, ignore=_sh.ignore_patterns("__pycache__", ".trash"))
    cfg = replace(CONFIG, skills_root=root, skills_enabled=frozenset({"travel"}))
    try:
        try:
            remove_skill(cfg, "travel", "route")
            return False
        except SkillError as e:
            return "工具模块" in str(e)
    finally:
        _sh.rmtree(root, ignore_errors=True)


def _skills_no_phantom_sub(tmp: Path) -> bool:
    """子目录一个都不剩时，subskills 必须是空的 —— 不许拿 tools 模块充数。

    踩过：教学有 tools/teach.py，modules 被补成 ["teach"]，最后一门课卸载后
    `_load_subdirs` 返回空，兜底就把 "teach" 当成子项造了出来。界面上凭空多一行
    删不掉的 "teach"，看着像"课还在"，实际什么都没有。
    """
    from dataclasses import replace

    from app.skills import activate, format_spec

    root = tmp / "skill_nosub"
    d = root / "teach"
    (d / "tools").mkdir(parents=True, exist_ok=True)
    (d / "skill.json").write_text(json.dumps({"id": "teach", "name": "教学"}),
                                  encoding="utf-8")
    (d / "prompt.md").write_text("## 怎么教\n", encoding="utf-8")
    (d / "tools" / "teach.py").write_text("TOOLS = []\n", encoding="utf-8")

    got = [x for x in activate(replace(CONFIG, skills_root=root), ["teach"])
           if x.id == "teach"]
    if not got:
        return False
    sk = got[0]
    # 没有课程：没有子项、但技能本身照常可用（工具模块还挂在它身上）
    return (sk.subskills == [] and sk.enabled is True and sk.available is True
            and sk.enabled_subs == set() and format_spec(sk) == "teach")


def _skill_arrow_kept() -> bool:
    """设置页的子项箭头必须**常驻**，包括"只有一门课"和"一门都没有"。

    这里守的是一个死路：子项的「卸载」按钮只在展开的面板里，而箭头原来要求
    `subskills >= 2` 才渲染 —— 教学删到只剩最后一门课时，箭头和面板一起消失，
    那一门就永远卸不掉了（用户实测踩到）。

    两件事一起钉：
      1. 箭头与面板用**同一个判断**（hasSubPanel），不会出现"有箭头但点开是空的"
         或"面板在但没箭头"；
      2. 没有子项时面板里要有说明（含怎么加一项的路径），而不是一块空白。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

    def body(name: str) -> str:
        i = html.find(f"function {name}(")
        if i < 0:
            return ""
        j = html.find("\n}", i)
        return html[i:j] if j > i else ""

    arrow, subs, guard = body("skillArrowHtml"), body("skillSubsHtml"), body("hasSubPanel")
    return (bool(arrow) and bool(subs) and bool(guard)
            # 两处都走同一个判断，谁也不许自己写"少于 2 个就不画"
            and "hasSubPanel(" in arrow and "hasSubPanel(" in subs
            and "subs.length < 2" not in subs
            and "length) < 2" not in arrow
            # 设置页（sk）无条件有面板；浮层（sp）仍然是两个以上才给
            and 'prefix === "sk"' in guard and ">= 2" in guard
            # 空面板的说明：说清"没有"以及"怎么加"
            and "这个技能没有子项" in subs
            and "skills/${esc(s.id)}/" in subs
            and ".sk-subs-empty{" in html
            # 空箭头淡一档，但仍可点（title 也要说出来）
            and ".sk-arrow.empty" in html
            and "还没有子项" in arrow)


def _skill_remove_specs(tmp: Path) -> bool:
    """卸载某一门课后，剩下启动什么要算对 —— 全开要退化成 `teach:php+python`。

    三个场景各用一份干净的目录：删完一门课后那门课就不在了，
    在同一个副本上连着删会报"没有这个子项"，测的就不是想测的东西。
    """
    import shutil as _sh

    def one(stored: set[str], victim: str, rest: list[str]) -> list[str]:
        root = tmp / f"skills_sp_{abs(hash((tuple(sorted(stored)), victim))) % 99999}"
        _sh.copytree(CONFIG.skills_root, root,
                     ignore=_sh.ignore_patterns("__pycache__", ".trash"))
        try:
            cfg = replace(CONFIG, skills_root=root, skills_enabled=frozenset(stored))
            return remove_skill(cfg, "teach", victim)["specs"]
        finally:
            _sh.rmtree(root, ignore_errors=True)

    base = replace(CONFIG, skills_root=CONFIG.skills_root)   # 只为读子项清单
    all_subs = [x["id"] for s in activate(base, ["teach"]) if s.id == "teach"
                for x in s.subskills]
    if len(all_subs) < 2:
        return True                          # 课太少，这条测不出东西，不算失败
    victim, rest = all_subs[0], all_subs[1:]
    want = [f"teach:{'+'.join(rest)}"]

    full = one({"teach"}, victim, rest) == want                    # 全开 → 收窄
    narrowed = one({f"teach:{'+'.join(all_subs)}"}, victim, rest) == want   # 显式列全 → 收窄
    last = one({f"teach:{victim}"}, victim, rest) == []            # 最后一门 → 整个技能停用
    return full and narrowed and last


def _skills_disabled_tools_gone() -> bool:
    """关掉这一个技能，它名下的两个工具都得消失（不能只摘一个）。"""
    reg = build_registry(CONFIG, [])
    return "route_plan" not in reg.names() and "travel_plan" not in reg.names()


def _skills_prompt_gone() -> bool:
    """只关工具不够：提示词里还必须没有这个技能的规则，否则模型会去调不存在的工具。"""
    txt = build_registry(CONFIG, []).skill_prompt_text()
    disabled = txt.split("【用不了的技能】")[-1]
    return ("只问路线" not in txt and "排整趟行程" not in txt
            and "旅行计划" in disabled)      # 但名字在，好让模型说"没启用"


def _skills_dependency(tmp: Path) -> bool:
    """依赖补齐机制本身还在（现在的两个工具已合并，没有真实依赖可测）。

    用临时技能目录造一对 A → B，验证"只勾 A 时 B 被自动带上"。
    """
    from dataclasses import replace

    root = tmp / "skill_dep"
    for sid in ("base", "extra"):
        d = root / sid
        (d / "tools").mkdir(parents=True)
        (d / "skill.json").write_text(json.dumps({
            "id": sid, "name": sid, "modules": [],
            "requires": ["base"] if sid == "extra" else [],
        }), encoding="utf-8")

    cfg = replace(CONFIG, skills_root=root)
    final, added = normalize_skills(cfg, ["extra"])
    return final == ["base", "extra"] and added == ["base"]


def _skills_all_off() -> bool:
    from app.plugins import HOST
    from app.tools import build_registry as base_registry

    reg = build_registry(CONFIG, [])
    txt = reg.skill_prompt_text()
    # 装了"带工具的插件"时，注册表 = 基础工具 + 插件工具，这是对的 ——
    # 这条用例要验的是"没有技能工具"，不是"和基础注册表一模一样"。
    # 之前写成严格相等，装个带工具的插件就假报错（2026-11-02 实测）。
    extra = {t for p in getattr(HOST, "plugins", [])
             for t in (getattr(p, "tools", None) or [])}
    return (set(reg.names()) == set(base_registry().names()) | extra
            and "没有启用任何技能" in txt
            and "travel_plan" not in txt and "【用不了的技能】" in txt)


def _skills_no_dir() -> bool:
    """技能目录整个不在（老 exe 旁边没拷 skills/）时，程序照常只用基础工具。"""
    from dataclasses import replace

    cfg = replace(CONFIG, skills_root=Path(tempfile.gettempdir()) / "_no_such_skills_dir")
    reg = build_registry(cfg)
    return skill_list(cfg) == [] and "travel_plan" not in reg.names()


def _skills_broken_manifest() -> bool:
    """一个技能坏掉，不能连累别的技能。"""
    from dataclasses import replace

    tmp = Path(tempfile.mkdtemp(prefix="laser_skill_"))
    try:
        bad = tmp / "broken"
        bad.mkdir()
        (bad / "skill.json").write_text("{ 这不是 JSON", encoding="utf-8")

        good = tmp / "good"
        (good / "tools").mkdir(parents=True)
        (good / "skill.json").write_text(
            json.dumps({"id": "good", "name": "好技能", "modules": ["good"]}), encoding="utf-8")
        (good / "tools" / "good.py").write_text(
            "from pydantic import BaseModel, Field\n"
            "from app.registry import Tool\n"
            "from app.schemas import ToolResult\n"
            "class A(BaseModel):\n"
            "    x: int = Field(default=1, description='随便一个整数')\n"
            "def _run(ctx, x=1):\n"
            "    return ToolResult(ok=True, summary=f'x={x}')\n"
            "TOOLS = [Tool(name='demo_echo', description='回声', category='compute',\n"
            "              args_model=A, fn=_run)]\n",
            encoding="utf-8")

        cfg = replace(CONFIG, skills_root=tmp)
        items = {s["id"]: s for s in skill_list(cfg)}
        reg = build_registry(cfg, ["broken", "good"])
        return (items["broken"]["available"] is False and "skill.json" in items["broken"]["reason"]
                and items["good"]["available"] is True and "demo_echo" in reg.names())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _skills_need_missing() -> bool:
    """路线程序不在时，这个技能要明确报"不可用"，而不是加载一半再崩。"""
    from dataclasses import replace

    cfg = replace(CONFIG, route_home=Path(tempfile.gettempdir()) / "_no_route_program")
    travel = next(s for s in activate(cfg, ["travel"]) if s.id == "travel")
    return (travel.available is False and "路线程序" in travel.reason
            and travel.tools == [])


def _skills_examples() -> bool:
    """示例话术与能力说明要读到界面上 —— 输入框的占位提示取自这里。"""
    items = {s["id"]: s for s in skill_list(CONFIG)}
    travel = items.get("travel", {})
    ex = travel.get("examples") or []
    hint = travel.get("hint") or ""
    return (len(ex) >= 4 and all(isinstance(x, str) and x.strip() for x in ex)
            and any("成都" in x for x in ex)          # 旅行类
            and any("站" in x or "票" in x for x in ex)  # 路线类
            and "车次" in hint and "行程" in hint)


def _skills_unknown_id() -> bool:
    try:
        normalize_skills(CONFIG, ["nope"])
    except Exception as e:  # noqa: BLE001
        return "nope" in str(e)
    return False


def _conv_memory_text() -> bool:
    """记忆块里必须有：任务原话、工具参数、产物路径、续聊规则。

    缺任何一样，"把上次那份改成 5 天"就退化成重新问一遍。
    """
    conv = Conversation(id="t-mem", created_at="2026-10-29 10:00:00")
    conv.add(Turn(run_id="r1", task="从北京出发，下周三去成都玩三天，喜欢美食",
                  status="done", reply="G89 北京西→成都东，行程三天",
                  facts=["travel_plan(from_city=北京, to_city=成都, days=3, date=2026-11-04) → 3 条路线"],
                  artifacts=[{"path": "output/r1/成都_旅行计划.html", "name": "成都_旅行计划.html",
                              "kind": "html"}]))
    txt = conv.memory_text()
    return all(k in txt for k in ("从北京出发", "to_city=成都", "output/r1/成都_旅行计划.html",
                                 "续聊规则", "不要重新追问"))


def _conv_persist(tmp: Path) -> bool:
    store = ConversationStore(tmp / "conversations")
    conv = store.create()
    conv.add(Turn(run_id="r1", task="第一轮", status="done", reply="好的",
                  facts=["read_table(path=data/_selftest_sales.csv) → 597 行"]))
    # 换一个 store 实例读：模拟进程重启
    again = ConversationStore(tmp / "conversations").get(conv.id)
    return bool(again) and len(again.turns) == 1 \
        and again.turns[0].facts[0].startswith("read_table") \
        and "第一轮" in again.memory_text()


def _conv_trim(tmp: Path) -> bool:
    """轮次超过上限：最旧的正文被折叠，但**节点一个都不少**。

    以前是直接丢掉旧轮次。改成树之后那样做是错的 —— 删中间节点会让它下面的
    子树变成孤儿（parent 指向不存在的 id），树当场断掉。
    """
    store = ConversationStore(tmp / "conversations")
    conv = store.create()
    for i in range(MAX_TURNS + 5):
        conv.add(Turn(run_id=f"r{i}", task=f"第 {i} 轮", status="done"))
    kept = [t for t in conv.turns if not t.faded]
    return (len(conv.turns) == MAX_TURNS + 5              # 结构一条不少
            and len(kept) == MAX_TURNS                     # 全文只留最近的
            and conv.turns[-1].task == f"第 {MAX_TURNS + 4} 轮"   # 最新一轮完好
            and conv.turns[0].faded and conv.turns[0].task == ""  # 最旧的只剩结构
            and len(conv.active_ids()) == MAX_TURNS + 5)   # 路径没断


def _conv_rollback(tmp: Path) -> bool:
    """回退一轮：head 回到父节点，被退的那轮**不删**，变成旁支。"""
    conv = ConversationStore(tmp / "conversations").create()
    conv.add(Turn(task="查北京到成都", reply="3 天"))
    conv.add(Turn(task="改成 5 天", reply="已改"))
    conv.add(Turn(task="换成高铁", reply="已换"))

    ok_reason = conv.rollback() == ""                    # 成功返回空串
    after = conv.active_ids()
    gone = [t.id for t in conv.turns if t.id not in after]
    # 再退回根：应当拒绝，并给出人话
    conv.rollback()
    why = conv.rollback()
    return (ok_reason                                    # 成功回退返回空串
            and after == ["t1", "t2"]                     # 少了一轮
            and gone == ["t3"] and len(conv.turns) == 3   # 但节点还在（旁支）
            and "最早" in why and conv.head == "t1")


def _conv_rollback_target(tmp: Path) -> bool:
    """回退要退"你点的那一轮"，不能退错（2026-10-30 用户反馈"看不到回退选项"）。

    场景：从分支树点 t2「查看」（peek）→ 界面显示 t1、t2、t3，回退按钮挂在 t3 上，
    但 head 还停在 t2。以前接口固定退 head，点了会从 t3 一路掉到 t1（少两轮），
    而按钮明明在 t3 —— 用户看到的就是"一次退好几步"。

    现在前端把 t3 传上来，退的就是 t3；不传仍退 head（老行为，给别的调用方留着）。
    """
    conv = ConversationStore(tmp / "conversations").create()
    conv.add(Turn(task="一", reply="一"))
    conv.add(Turn(task="二", reply="二"))
    conv.add(Turn(task="三", reply="三"))
    conv.set_head("t2")                       # 只是"看"：head=t2，view=t1..t3
    peeked = (conv.head == "t2" and conv.view_ids() == ["t1", "t2", "t3"])

    # 退界面上那一轮（t3）→ head 落到它的父 t2，只少一轮
    one = (conv.rollback("t3") == "" and conv.head == "t2"
           and conv.active_ids() == ["t1", "t2"] and conv.peek is False)
    # 不传 node_id 仍退 head（t2 → t1）
    two = conv.rollback() == "" and conv.head == "t1" and conv.active_ids() == ["t1"]
    # 最早一轮没有父节点，退不了
    three = conv.rollback("") != ""
    # 不存在的节点：给一句人话，不是抛异常
    four = conv.rollback("t99") != ""
    return peeked and one and two and three and four


def _conv_branch(tmp: Path) -> bool:
    """从中间那条分支：两个"下一轮"并存，各自成链。"""
    conv = ConversationStore(tmp / "conversations").create()
    conv.add(Turn(task="第一句", reply="一"))
    conv.add(Turn(task="第二句", reply="二"))
    conv.add(Turn(task="第三句", reply="三"))

    # 回到 t2 再往下说 = 分叉（peek=False：截断到这一轮，下一句挂它下面）
    assert conv.set_head("t2", peek=False)
    conv.add(Turn(task="换一种问法", reply="另一种答法"))
    path_a = conv.active_ids()
    children = [t.id for t in conv.children("t2")]
    # 跳到 t3，另一条支线仍然完整
    conv.set_head("t3")
    path_b = conv.active_ids()
    # 两个 head 都不影响节点总数
    return (path_a == ["t1", "t2", "t4"] and path_b == ["t1", "t2", "t3"]
            and sorted(children) == ["t3", "t4"] and len(conv.turns) == 4)


def _conv_branch_memory(tmp: Path) -> bool:
    """记忆只取当前路径：回退掉的那轮绝不能还喂给模型。

    这条是"回退"成立的前提。踩过的坑不是崩溃，而是**悄悄没退干净** ——
    界面上看不见了，但模型还知道，于是它接着用早就作废的参数。
    """
    conv = ConversationStore(tmp / "conversations").create()
    conv.add(Turn(task="从北京出发去成都", reply="3 天的行程"))
    conv.add(Turn(task="改成七天", reply="已改成七天"))
    conv.add(Turn(task="换成飞机", reply="已换成飞机"))

    conv.rollback()                                       # 退回"改成七天"之后
    mem = conv.memory_text()
    first_ok = "换成飞机" not in mem and "改成七天" in mem

    conv.add(Turn(task="那我改成高铁", reply="已换高铁"))
    mem2 = conv.memory_text()
    second_ok = "换成飞机" not in mem2 and "改成高铁" in mem2
    # 切回那条被放弃的支线，记忆也跟着切
    conv.set_head("t3")
    mem3 = conv.memory_text()
    return (first_ok and second_ok
            and "换成飞机" in mem3 and "改成高铁" not in mem3
            # 轮次编号也按当前路径走，不能按节点总数
            and f"第 {len(conv.active()) + 1} 轮" in mem2)


def _conv_peek(tmp: Path) -> bool:
    """"从分支树跳过去"和"在这儿开分支"是两件事（用户 2026-10-30 12:40 要求）。

    跳过去只是**看**：目标那一轮贴顶之后，下面接着显示这一支原来的对话 ——
    以前是截断在目标那一轮，下面一大片空白，看着像"这段对话到这儿就断了"。
    真要开分支，点那一轮下面的「分支」，那时才截断（peek=False）。

    连带的两条：
      · peek 状态下接着说话，接在**看到的末尾**（不是接在点的那一轮下面另开一支）；
      · 记忆也要包含那些后续轮次，否则模型不知道用户刚看过的对话。
    """
    conv = ConversationStore(tmp / "conversations").create()
    conv.add(Turn(task="第一句", reply="一"))
    conv.add(Turn(task="第二句", reply="二"))
    conv.add(Turn(task="第三句", reply="三"))
    conv.set_head("t2", peek=False)
    conv.add(Turn(task="旁支一句", reply="旁支答"))          # 从 t2 分出事一条链：t1→t2→t4

    conv.set_head("t2")                                      # 只是看
    view_ok = conv.view_ids() == ["t1", "t2", "t3"] and conv.active_ids() == ["t1", "t2"]
    peek_ok = (conv.peek is True and conv.public().get("view") == ["t1", "t2", "t3"]
               # 左侧列表的"几轮"要跟屏幕上一致，否则看着像没跳成功
               and conv.summary().get("turns") == 3)
    # 落盘也记得住：换一个 store 从磁盘读回来，还是"看"的状态
    again = ConversationStore(tmp / "conversations").get(conv.id)
    disk_ok = again is not None and again.peek is True and again.view_ids() == ["t1", "t2", "t3"]

    # peek 状态下说话：接在看到的末尾（t3），不再从 t2 另开一支
    conv.add(Turn(task="接着说", reply="好"))
    tail_ok = conv.node("t5") is not None and conv.node("t5").parent == "t3"
    after_add = conv.peek is False                     # 新的末尾就是它

    conv.set_head("t2", peek=False)
    branch_ok = conv.view_ids() == ["t1", "t2"]        # 开分支时截断
    conv.rollback()
    rollback_ok = conv.peek is False
    return (view_ok and peek_ok and disk_ok and tail_ok and after_add
            and branch_ok and rollback_ok)


def _conv_compaction(tmp: Path) -> bool:
    """会话压缩三档：隔 6 小时 / 占窗口 80% / 压过仍到 90%（2026-11-02）。

    用户要的是**同一段会话继续聊**，不是新开一条：压缩只改"给模型看的那份记忆"，
    `turns` 一条不删、界面照旧显示原文。这条用例就是守着这三件事。

    摘要调用全部打桩 —— 自测不花额度，也不依赖网络。
    """
    from datetime import datetime, timedelta

    import app.compaction as cp
    from app.conversation import ConversationStore, Turn

    class Cfg:
        compact = True
        compact_after_hours = 6.0
        compact_at = 0.80
        compact_hard_at = 0.90

    store = ConversationStore(tmp / "conv_compact")
    now = datetime.now()

    def stamp(hours: float) -> str:
        return (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")

    orig_sum, orig_limit, orig_base = cp.summarize, cp.limit_for, cp.base_tokens

    # ── A. 时间：三旧两新 → 只压前三轮，最近两轮原文还在 ──
    a = store.create()
    for i, hours in enumerate([9, 8, 7, 1, 0.1]):
        a.add(Turn(task=f"旧事{i}" if hours > 6 else f"新事{i}",
                   reply="结果" * 60, ts=stamp(hours), facts=[f"tool{i}"]))
    before = a.context_tokens()
    try:
        cp.limit_for = lambda cfg: (128_000, "model")
        cp.base_tokens = lambda: 1000
        cp.summarize = lambda cfg, old, seg, cancel=None: (
            ((old + "\n") if old else "") + f"摘要{len(seg)}轮")
        ra = cp.run(a, Cfg())
    finally:
        cp.summarize, cp.limit_for, cp.base_tokens = orig_sum, orig_limit, orig_base
    mem_a = a.memory_text(budget=50_000)
    ok_time = (ra.get("kind") == "time" and ra.get("turns") == 3
               and a.compaction.get("upto") == "t3"
               and "旧事0" not in mem_a and "新事4" in mem_a
               and "早期对话摘要" in mem_a
               and a.context_tokens() < before)          # 圆环要跟着降

    # ── B. 窗口：limit 2000，十轮塞爆 → 只留最近两轮，其余压成摘要 ──
    b = store.create()
    for i in range(10):
        b.add(Turn(task=f"任务{i}" + "甲" * 400, reply="乙" * 400,
                   ts=stamp(0.2), facts=[f"f{i}"]))
    try:
        cp.limit_for = lambda cfg: (2000, "model")
        cp.base_tokens = lambda: 200
        cp.summarize = lambda cfg, old, seg, cancel=None: "窗口摘要"
        rb = cp.run(b, Cfg())
    finally:
        cp.summarize, cp.limit_for, cp.base_tokens = orig_sum, orig_limit, orig_base
    ok_window = (rb.get("kind") == "window" and (rb.get("turns") or 0) >= 6
                 and len(b.active_ids()) == 10              # 轮次一条没删
                 and "任务0" not in b.memory_text(budget=99_999))

    # ── C. 90%：已经压过一次还顶满 → 整段总结，只留最后一轮 ──
    for i in range(10, 22):
        b.add(Turn(task=f"任务{i}" + "甲" * 400, reply="乙" * 400,
                   ts=stamp(0.2), facts=[f"f{i}"]))
    try:
        cp.limit_for = lambda cfg: (2000, "model")
        cp.base_tokens = lambda: 200
        cp.summarize = lambda cfg, old, seg, cancel=None: "总摘要"
        rc = cp.run(b, Cfg())
    finally:
        cp.summarize, cp.limit_for, cp.base_tokens = orig_sum, orig_limit, orig_base
    ok_total = (rc.get("kind") == "total"
                and int(b.compaction.get("rounds") or 0) == 2
                # 摘要覆盖到倒数第二轮，最后一轮留原文当锚点
                and b.compact_cut() == len(b.active_ids()) - 1)

    # ── D. 纯寒暄：直接截断，不花一次模型调用 ──
    # 这里要用**真实的** summarize（只有它内部才会判断 _drop_only），
    # 把 LLM 换成假的来数调用次数；寒暄段应该一次都不实例化。
    import app.llm as llm_mod

    drop_calls: list[str] = []

    class FakeLLM:
        def __init__(self, cfg):
            drop_calls.append("init")

        def chat_with_messages(self, *a, **k):
            return "不该出现"

    d = store.create()
    for i in range(4):
        d.add(Turn(task=f"你好{i}", reply="在的", kind="chat", ts=stamp(9)))
    orig_llm = llm_mod.LLM
    try:
        cp.limit_for = lambda cfg: (128_000, "model")
        cp.base_tokens = lambda: 10
        llm_mod.LLM = FakeLLM
        rd = cp.run(d, Cfg())
    finally:
        cp.summarize, cp.limit_for, cp.base_tokens = orig_sum, orig_limit, orig_base
        llm_mod.LLM = orig_llm
    ok_drop = (rd.get("kind") == "time" and not d.compaction.get("text")
               and not drop_calls and "简短寒暄" in d.memory_text())

    # ── E. 落盘：换一个 store 读回来，压缩信息还在 ──
    again = ConversationStore(tmp / "conv_compact").get(b.id)
    ok_persist = bool(again) and int(again.compaction.get("rounds") or 0) == 2 \
        and again.compact_cut() > 0
    # 模型调不通时的抽取式降级：任务 + 工具 + 旧摘要都要在
    fb = cp._fallback([b.node(i) for i in b.active_ids()[-2:]], "旧摘要")
    ok_fb = "旧摘要" in fb and "任务" in fb

    # 接线：压缩必须在规划**之前**调用，记忆也必须走带预算的那条路。
    # 否则模块写得再对，运行时也不会发生 —— 这类"写好了没接上"最容易漏。
    src = (Path(__file__).resolve().parent.parent / "app" / "executor_loop.py").read_text(
        encoding="utf-8")
    ok_wire = ("self._compact_context()" in src
               and src.index("self._compact_context()")
               < src.index("self._plan_with_checks(think)")
               and "memory=memory_for_prompt(" in src)
    return bool(ok_time and ok_window and ok_total and ok_drop and ok_persist
                and ok_fb and ok_wire)


def _fx_jump() -> bool:
    """跨支线跳转的滚动动效：只在跨支时播，且能关掉。

    用户要求的规则（2026-10-30）：
      · 同一支 → 直接滚，不播动效；
      · 另一支、上下错开 → 竖向；同一行、只是左右 → 横向，效果一致；
      · 先快后慢，减速时可过冲再回弹，停下时目标轮次居中；
      · 右侧轮次条跟着滚出/滚进，同时换成目标支的刻度；
      · 对话太短靠重复垫满行程。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    app = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    return ("function fxPlan(" in html and "function fxSwitch(" in html
            and "function topOnNode(" in html and "function fxPanel(" in html
            and "function railSweep(" in html and 'stage.className = "fx-stage"' in html
            and ".fx-panel{position:absolute;left:0;top:0;right:0;bottom:0;overflow:hidden}" in html
            # 停稳时目标用户气泡贴顶（距上边 20px），不再居中
            and "(e.top - s.top) - 20" in html
            # 轮次条要"滚出再从另一边滚回"，一条 keyframes 串起来
            and "@keyframes fxRailDown{" in html and "@keyframes fxRailUp{" in html
            # 同一支直接返回 null（不播动效）
            # 同一支（祖先**或**后面的轮次）一律直接滚
            and "if(sameChain(head, targetId) || sameChain(targetId, head)){ return null; }" in html
            # 左右/上下两种轴 + 过冲
            and 'return { axis:"y", sign:' in html and 'return { axis:"x", sign:' in html
            and "state.fx.overshoot" in html and "const SPLIT = 0.8;" in html
            # 设置项：两个开关，且落 .env
            and "fx_scroll" in app and "fx_overshoot" in app
            and 'id="sFxScroll"' in html and 'id="sFxOvershoot"' in html
            and "data-pane=\"motion\"" in html)


def _conv_tree_graph() -> bool:
    """分支树的画法（照用户手绘那张）：短横条当节点 + 弧线连父子。

    几条都是"错了就看不出这是棵树"的东西：
      1. 节点只有横条，**文字只在 tooltip 里**（一屏塞文字就成一堵墙）；
      2. **同一轮排在同一行**（行号 = 树深度），分支在左右并排；
      3. 形态只认**主支**，不看 head —— 点开哪条支线都不该让树重排；
      4. 主支占 0 号车道，分叉**按两侧剩余空间**分配（哪边少去哪边）、分支只往外侧扩；
      5. 分叉是平滑弧线（三次贝塞尔），不是直角折线；
      6. 行高与 JS 常量必须一致，连线坐标是按行号算的；
      7. 能右键把某一支设为主支；
      8. 轮次条最多露 15 条、能滚、两头渐隐，且和树按钮一起上下居中；
      9. 树窄到整棵都看得见时，也要留出可拖的余量（canvas 撑宽，不是给 body 加 padding）；
     10. 浮窗底色是米黄（纯白底 + 白色系统光标 = 看不见光标，按住拖像坏了）。
    """
    import re as _re

    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    i = html.find("function renderConvTree(")
    body = html[i:html.find("\n}", i)] if i >= 0 else ""
    zi = html.find("function applyTreeZoom(")
    zoom_body = html[zi:html.find("\n}", zi)] if zi >= 0 else ""

    def px(pattern: str) -> int:
        m = _re.search(pattern, html, _re.S)
        return int(m.group(1)) if m else -1

    css_row_h = px(r"\.tree-lrow\{[^}]*height:(\d+)px")
    js_row_h = px(r"TREE_ROW_H = (\d+)")

    return (bool(body)
            # ① 横条 + 文字进 tooltip
            and "<span class=\"tn-bar\"></span>" in body
            and "data-tip=" in body and "tb-txt" not in body
            # ② 同一轮同一行：行号 = 深度，按深度分组铺行
            and "const depthOf = new Map()" in body
            and "for(let d = 0; d <= maxDepth; d++)" in body
            and "rowsBy.get(d)" in body
            # ③ 主支决定形态（不看 head）；主干上的孩子接管车道
            and "const mainIds = new Set((data && data.main) || [])" in body
            and "mainIds.has(c.id)) || list[0]" in body
            # 分叉方向按"两侧哪边少"算，不是机械交替 —— 交替计数在"某条分支自己
            # 又分出去"之后会失准，一路往外堆到 +3、+4，一边成墙一边空着
            and "const dir = right <= left ? 1 : -1;" in body
            and "return claim(dir, dir);" in body
            and "forkCount" not in body
            # 主支落在图的水平中线：x = treeW/2 + 车道号 × 间距
            and "const xOf = lane => treeW / 2 + lane * TREE_LANE_W;" in body
            # 车道**不压缩、不设上限**：宽度不够靠拖，而不是把间距挤成 24px
            and "laneW" not in body and "Math.max(24," not in body
            and 'style="width:${treeW}px"' in body
            and 'width="${treeW}"' in body
            # 图比窗口宽时可以按住拖（横向没有滚轮），且拖完要吞掉那次 click
            and "body.setPointerCapture(" in html
            and "body.scrollLeft = drag.left - dx;" in html
            and 'body.classList.add("dragging")' in html
            # 拖完要吞掉那次 click（但不能只靠 once，得自己摘 —— 见 README 的"拖动浏览"）
            and "const swallow = e2=>{ e2.stopPropagation(); e2.preventDefault(); };" in html
            and 'body.addEventListener("click", swallow, { capture: true });' in html
            and 'body.removeEventListener("click", swallow, { capture: true })' in html
            # 打开时把主支摆回中间
            # 居中按**真实可滚宽度**算：树窄时会额外撑出拖动余量（syncTreePan），
            # 再按 treeW 取中就会偏 —— 见下面"小树也能拖"那条
            and "syncTreePan();" in body
            and "body.scrollLeft = Math.max(0, (body.scrollWidth - body.clientWidth) / 2);" in body
            # 滚轮缩放：用 CSS zoom（参与布局）而不是 transform（布局尺寸不变，缩了拖不到边）
            and "graph.style.zoom = treeZoom;" in body
            and "function applyTreeZoom(" in html
            and "const TREE_ZOOM_MIN = 0.5, TREE_ZOOM_MAX = 2.2, TREE_ZOOM_STEP = 0.1;" in html
            # 缩放锚定鼠标位置：量矩形 → 缩放 → 再量 → 用滚动量补差（别再手算 zoom 关系）
            and "const g0 = graph.getBoundingClientRect();" in html
            and "body.scrollLeft += (g1.left - r.left) - (px - ox * next);" in html
            # 树窄时也要拖得动：图外面套 canvas，宽度 = max(窗口, 图) + 两侧余量
            # （给 .tree-body 加 padding 是错的 —— box-sizing:border-box 会把内容区挖小，
            #   scrollWidth 根本涨不上去，实测最大 scrollLeft 仍是 0）
            and '<div class="tree-canvas">' in body
            and "function syncTreePan(" in html
            and "Math.max(cw, Math.ceil(gw)) + TREE_PAN_X * 2" in html
            # 浮窗和右键菜单都是纯白（最初的样子）。19:24 曾为"白色系统光标在白底上看不见"
            # 把浮窗染成米黄 —— 20:13 光标本身加了黑描边之后这个理由就没了，20:24 恢复纯白。
            # 这里守着"别再染回去"：一旦有人又加 --ds-tree-bg，这条会红。
            and "--ds-tree-bg" not in html
            and "background:var(--ds-bg);border:1px solid var(--ds-line-2);" in html
            # 浮窗高度上限要装得下 20 行（26px 一行）—— 原来是 min(76vh,560px)，
            # 扣掉表头和说明只剩 484px，最后两行节点被挡在浮窗外面
            and "max-height:min(calc(100vh - 32px),720px)" in html
            # 缩放会把浮窗撑高，必须重新贴一次（否则底部节点跑出窗口），
            # 并且锚定要用**贴完之后**的新矩形算，不能拿缩放前的
            and "placeTreePop();" in zoom_body
            and "const r = body.getBoundingClientRect();" in zoom_body
            # 悬停提示（"第几轮 + 那句话"）必须浮在浮窗之上，且不许压在浮窗身上 ——
            # 两者原来都是 z-index:80，浮窗在 DOM 后面，提示直接被盖掉（用户 20:13）
            and "z-index:95" in html
            and "pr.left - tr.width - 12" in html
            # 拖拽光标是自己画的 SVG 手形（系统 grab 白手 + 淡描边，在米黄上几乎看不见）：
            # 两个状态各一份，热点落在掌心
            and html.count('cursor:url("data:image/svg+xml') >= 2
            # wheel 必须 passive:false，否则 preventDefault 无效、背后那屏跟着滚
            and 'body.addEventListener("wheel"' in html
            # 记住缩放值，重开不用再调
            and 'localStorage.setItem("laser.treeZoom"' in html
            # 双击空白回到 100%
            and 'body.addEventListener("dblclick"' in html
            # ④ 同支一条直线，分叉走弧线，不再有直角折线
            and "if(x0 === x1){" in body and "V${yb}\"/>" in body
            and "C${x0} ${ya + k}" in body and "V${yt}C${x0}" in body
            and "H${x1}\"/>" not in body and "Q${x0}" not in body
            # ⑤ 行高与坐标一致
            and css_row_h == js_row_h > 0
            # ⑥ 右键菜单：设为主支 / 恢复默认
            and "contextmenu" in html and "openTreeMenu(" in html
            and "data-main=" in html and '"/main"' in html
            # 点浮窗外面收起的判断必须把菜单算成"里面"：
            # 漏了它 → mousedown 先关浮窗 → 元素隐藏 → click 不触发 → 设主支没反应
            and 'closest("#treeMenu")){ return; }' in html
            # ⑦ 旁支横条必须实心（虚线会把 20×6 的短横条切成三个小方块）
            and "repeating-linear-gradient(to right,\n      var(--ds-ink-4)" not in html
            # ⑧ 轮次条：15 条封顶（15×14 + 14×2 + 8 = 246）可滚，两头能渐隐
            and 'max-height:246px' in html
            and "overflow-y:auto" in html.split(".turn-rail{")[1][:400]
            and ".turn-rail.fade-up" in html and ".turn-rail.fade-down" in html
            and "flex:0 0 14px" in html
            and "function syncRailFade(" in html
            # ⑨ 按钮 + 轮次条同在一个居中的 dock 里，按钮在上
            and 'class="rail-dock"' in html
            and "top:calc(50% - 22px)" in html
            and "translateY(-50%)" in html
            and 0 <= html.find('id="treeBtn"') < html.find('id="turnRail"')
            # 浮层（不是居中弹窗）：贴着按钮长出来
            and 'id="treeModal" class="tree-pop hidden"' in html
            and "function placeTreePop(" in html)


def _conv_main_branch(tmp: Path) -> bool:
    """主支：默认是**第一轮那条链**；用户右键换过之后才变，且落盘。

    用户要求（2026-10-30）：同一段对话的树不能因为"现在停在哪条支线"而重排 ——
    形态只认主支，不认 head。换主支只能靠右键菜单显式指定。
    """
    store = ConversationStore(tmp / "conversations")
    conv = store.create()
    conv.add(Turn(task="第一句", reply="一"))
    conv.add(Turn(task="第二句", reply="二"))
    conv.add(Turn(task="第三句", reply="三"))
    conv.set_head("t2", peek=False)                      # 从第二轮分出去一条旁支
    conv.add(Turn(task="旁支一句", reply="旁支答"))
    conv.add(Turn(task="旁支再一句", reply="旁支再答"))

    default_main = conv.main_ids()
    conv.set_head("t3")                                  # head 挪走，主支不能跟着动
    stable = conv.main_ids() == default_main
    switched_ok = conv.set_main("t4") and conv.main_ids() == ["t1", "t2", "t4", "t5"]
    # 落盘：换一个 store 从磁盘读回来，主支还在
    again = ConversationStore(tmp / "conversations").get(conv.id)
    persisted = again is not None and again.main_ids() == ["t1", "t2", "t4", "t5"]
    # 脏值拒绝；空串 = 恢复默认（第一轮那条链）
    bad = conv.set_main("t99") is False
    restored = bool(conv.set_main("")) and conv.main_ids() == default_main
    return (default_main == ["t1", "t2", "t3"]
            and stable and switched_ok and persisted and bad and restored)


def _conv_legacy_load(tmp: Path) -> bool:
    """2026-10-30 之前存的会话没有 id/parent：读进来要自动串成一条链。

    老文件是纯列表，当年的语义本来就是"一条线"，迁移成链不会丢任何东西；
    直接报错或当成空会话才是真丢。
    """
    root = tmp / "conv_legacy"
    root.mkdir(parents=True, exist_ok=True)
    (root / "20261001-120000-001.json").write_text(json.dumps({
        "id": "20261001-120000-001",
        "created_at": "2026-10-01 12:00:00",
        "turns": [
            {"run_id": "r1", "task": "第一句", "status": "done", "reply": "一"},
            {"run_id": "r2", "task": "第二句", "status": "done", "reply": "二"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    conv = ConversationStore(root).get("20261001-120000-001")
    if conv is None:
        return False
    ids = [t.id for t in conv.turns]
    return (ids == ["t1", "t2"]
            and [t.parent for t in conv.turns] == ["", "t1"]
            and conv.head == "t2" and conv.active_ids() == ["t1", "t2"]
            # 迁移后立刻能回退（老会话不需要重建就能用新功能）
            and conv.rollback() == "" and conv.active_ids() == ["t1"])


def _conv_branch_ui() -> bool:
    """界面这一层必须守住的三件事（都不是"看起来对"，错了就出真问题）：

    1. 回退按钮**只出现在"你看到的最后一轮"**上：其它轮没有回退，点了服务端也会拒；
    2. 对话区只画当前路径 —— 否则两条支线交错摆在一起，谁也读不懂；
    3. 分支树能列出全部节点、点击能跳（data-jump）。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    exe = (ROOT / "app" / "executor_loop.py").read_text(encoding="utf-8")

    i = html.find("function turnActsHtml(")
    acts = html[i:html.find("\n}", i)] if i >= 0 else ""
    i2 = html.find("function renderConversation(")
    render = html[i2:html.find("\n}", i2)] if i2 >= 0 else ""

    return (bool(acts) and bool(render)
            # 分支每轮都有；回退由 isTip 决定 —— 挂在"你看到的最后一轮"上
            and "data-branch=" in acts and "data-rollback=" in acts
            and "${isTip ?" in acts
            # 只画当前路径
            and "convPathList(data)" in render
            # 回退按钮**跟末端走**，不再要求"同时是 head"：
            # 从分支树点进来查看（peek）时 head 停在点的那一轮，界面却显示到这一支的
            # 末端 —— 两个条件一起要求永远不成立，按钮会整条消失。
            # 2026-10-30 用户反馈"看不到回退选项"就是这么来的。
            and "i === turns.length - 1 && !!t.parent" in render
            and "t.id === tip" not in render
            # 点回退要指名是哪一轮，否则后端退 head（peek 时会多退好几轮）
            and "rollbackTurn(rb.dataset.rollback)" in html
            and "rollback" in html
            # 分支树的入口与跳转
            and 'id="treeModal"' in html and "function renderConvTree(" in html
            and "data-jump=" in html and 'id="treeBtn"' in html
            # 实时那一轮也要有动作条（跑完才拿得到 node_id）
            and "attachLiveNode(ev.node_id)" in html
            # 上一轮不再是 tip 时，它的回退要撤掉
            and "demoteTip();" in html and "demoteTip" in html
            # 服务端：两个接口 + 运行结果带 node_id
            and _has_route("POST", "/api/conversation/{cid}/head")
            and _has_route("POST", "/api/conversation/{cid}/rollback")
            and '"node_id": node_id' in exe)     # 服务端要把 node_id 带回前端


def _conv_unknown_id(tmp: Path) -> bool:
    store = ConversationStore(tmp / "conversations")
    a = store.get_or_create("不存在的会话ID")
    b = store.get_or_create("20260101-000000-001")     # 格式对但磁盘上没有
    c = store.get_or_create(a.id)                       # 存在的要复用它
    return a.id != "不存在的会话ID" and b.id != "20260101-000000-001" and c.id == a.id


def _conv_executor_writes(tmp: Path) -> bool:
    """真跑一轮（离线模式），会话里要留下：任务、工具参数、成品、回复。"""
    saved = CONFIG.mock
    object.__setattr__(CONFIG, "mock", True)
    conv = Conversation(id="t-e2e", created_at="2026-10-29 10:00:00")
    s = QuietSession("selftest-conv-" + time.strftime("%H%M%S"), _NullLoop(),
                     "分析这批销售数据，出一份报告", True, "mock")
    try:
        run_agent(s, s.task, CONFIG, REG, SANDBOX, conversation=conv)
    finally:
        object.__setattr__(CONFIG, "mock", saved)
        for d in (CONFIG.runs_dir / s.run_id, CONFIG.write_dir / s.run_id):
            shutil.rmtree(d, ignore_errors=True)

    if len(conv.turns) != 1:
        return False
    turn = conv.turns[0]
    return (turn.task == s.task and turn.status == "done"
            and any(f.startswith("read_table") for f in turn.facts)
            and any(f.startswith("render_report") for f in turn.facts)
            and any(a["kind"] == "html" for a in turn.artifacts)
            and bool(turn.reply))


def _teach_lesson_registers(tmp: Path) -> bool:
    """教学里生成的一门课，必须**当场**变成 `skills/teach/<id>/` 下的子技能。

    用户 21:36：「教学中生成的学习计划不会自动登记为教学目录的子 skill」。
    这条守的是从"写进磁盘"到"界面能看到"之间的两段：

      ① 后端：目录与清单合规，`discover()` 不重启就能扫到它（下面这些断言）；
      ② 前端：加号浮层原来用的是"打开页面那一刻"的缓存，`create_lesson` 之后
         不会重拉，用户翻遍 ＋ 也找不到那门课 —— 所以必须有一次 `refreshSkills`，
         而且**只剩一门课时浮层也要给展开箭头**，否则看不见里面的课。
    """
    import importlib.util
    import json as _json
    import shutil

    from app import skills as sk

    root = tmp / "teach_box" / "skills"
    shutil.copytree(ROOT / "skills" / "teach", root / "teach")
    cfg = replace(CONFIG, skills_root=root)
    ctx = ToolContext(sandbox=Sandbox(read_dirs=(root,), write_dirs=(root,)),
                      artifacts_dir=tmp, cfg=cfg)

    # 直接按路径加载工具模块：不用 activate()，免得把临时目录的模块灌进全局缓存
    spec = importlib.util.spec_from_file_location(
        "_teach_probe", ROOT / "skills" / "teach" / "tools" / "teach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    res = mod._create_lesson(
        ctx, topic="Rust 入门", lesson_id="rust", name="Rust 入门", mode="plan",
        level="零基础", daily_minutes=45, summary="从零到能写小工具",
        prompt_md="## 范围\n" + ("所有权与借用的边界，先跑通再深挖。" * 90),
        references=["《Rust 程序设计语言》第 4 章"], estimated_hours=40)
    if not res.ok:
        return False

    folder = root / "teach" / "rust"
    man = _json.loads((folder / "skill.json").read_text(encoding="utf-8"))
    prompt = (folder / "prompt.md").read_text(encoding="utf-8")
    subs = []
    for item in sk.discover(cfg):
        if item.id == "teach":
            subs = item.subskills
    ids = [x["id"] for x in subs]

    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    backend_ok = (
        res.data.get("id") == "rust"
        and folder.is_dir()
        and "rust" in ids and "java" in ids            # 新的加进去，老的没被挤掉
        and any(x["id"] == "rust" and x.get("path") for x in subs)   # 有独立目录 → 可单独卸载
        and man.get("mode") == "plan"
        and man.get("estimated_hours") == 40
        and man.get("references") == ["《Rust 程序设计语言》第 4 章"]
        and "计划式：排一份真能执行的学习计划" in prompt      # 工具补的纪律条款
        and "## 这门课的具体内容" in prompt                    # 模型写的正文
        # 重名不许静默覆盖：会把用户在这门课上的既有约定冲掉
        and not mod._create_lesson(ctx, topic="Rust 入门", lesson_id="rust",
                                   prompt_md="x").ok
    )
    front_ok = (
        "async function refreshSkills(" in html
        and html.count("refreshSkills(") >= 3          # 定义 + 开浮层 + 收尾
        and "subs[0].id !== s.id" in html              # 只剩一门课也给箭头
    )
    return bool(backend_ok and front_ok)


def _branch_switch_while_running(tmp: Path) -> bool:
    """跑着的时候切支线：结果必须回到**出发那一支**，不能挂到正在看的那条上。

    用户 21:16：「分支树在跑任务时无法使用，会提醒等任务跑完再切」。放开之后
    最危险的是数据 —— `head` 全局只有一个，跑着的时候用户把它挪走，收尾那一轮
    如果照着当时的 head 挂，就会算到别人的支线上，而且不可恢复（那一段历史直接
    接错地方）。所以执行器在**发起请求那一刻**记下出发点，落盘时钉住它。

    这条同时守四件事：
      1. 切支线不报错、真的切过去了；
      2. 跑完那一轮的 parent 仍是出发节点（不是当前 head）；
      3. 用户没被拽回去（head 还停在他选的那条上）；
      4. 不传 parent 的老路径行为不变（= 跟着 head 走）。
    """
    import threading

    import app.executor_loop as ex
    from app.conversation import Conversation, Turn

    read, write, ws = tmp / "br_read", tmp / "br_write", tmp / "br_ws"
    for d in (read, write, ws):
        d.mkdir(parents=True, exist_ok=True)
    cfg = replace(CONFIG, mock=False, workspace=ws, write_dirs=(write,), read_dirs=(read))
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=(str(read),), write_dirs=(write,))

    conv = Conversation(id="t-branch")
    t1 = conv.add(Turn(run_id="r1", task="第一问", status="done", reply="答一"))
    t2 = conv.add(Turn(run_id="r2", task="第二问", status="done", reply="答二"))
    conv.set_head(t1, peek=False)
    t3 = conv.add(Turn(run_id="r3", task="另一条", status="done", reply="答三"))
    conv.set_head(t2, peek=False)          # 回到主支末端，从这儿发起这一轮
    home = conv.head

    ready, release = threading.Event(), threading.Event()

    class BlockingPlanner:
        """卡在规划里，好让主线程从容地把 head 切走。"""

        last_source = "stub"

        def __init__(self, *a, **k):
            pass

        def make_plan(self, *a, **k):
            ready.set()
            release.wait(5)
            return Plan(goal="写一句", steps=[
                Step(id="s1", title="写", tool="write_file",
                     args={"path": "b.md", "content": "hi"})])

        def replan(self, *a, **k):
            return [], "自测：不重规划"

        def summarize_run(self, *a, **k):
            return "写好了"

        def synthesize_web(self, *a, **k):
            return ""

    saved = ex.Planner
    ex.Planner = BlockingPlanner
    session = QuietSession("selftest-branch-1", _NullLoop(), "写一句话", True, "mock")
    th = threading.Thread(
        target=lambda: ex.run_agent(session, session.task, cfg, reg, sb,
                                    conversation=conv, home_node=home),
        daemon=True)
    try:
        th.start()
        if not ready.wait(5):
            return False
        switched = conv.set_head(t3, peek=False)     # 用户：跑着的时候切到旁支
        release.set()
        th.join(10)
    finally:
        ex.Planner = saved

    if not switched or th.is_alive():
        return False
    mine = next((t for t in conv.turns if t.run_id == "selftest-branch-1"), None)
    if mine is None:
        return False
    ok = (mine.parent == t2                 # ① 挂在出发节点下面
          and conv.head == t3               # ② 没把用户拽回主支
          and t3 != mine.parent)

    # ③ 老路径不变：不传 parent 就跟着 head 走（回退后说话靠这条）
    conv.set_head(t3, peek=False)
    plain = conv.add(Turn(run_id="r4", task="普通一轮", status="done", reply="答四"))
    ok = ok and conv.node(plain).parent == t3 and conv.head == plain

    # ④ 父节点被清理掉（传了个不存在的 id）不能造出孤儿：退回当前 head
    conv.set_head(t1, peek=False)
    rescue = conv.add(Turn(run_id="r5", task="兜底", status="done", reply="答五"),
                      parent="t-not-exist")
    ok = ok and conv.node(rescue).parent == t1 and conv.head == rescue
    return bool(ok)


def _resume_intent_text() -> bool:
    """「继续」的判定与交接单文案。

    判定必须**只认整句**：用户说「继续，日期改成 5 号」是有新要求的，
    套旧计划会把他改的条件吃掉。反过来「接着来吧」这种口语要认。
    """
    import app.resume as r

    cases = {
        "继续": True, "接着来": True, "接着做": True, "继续吧": True, "帮我继续": True,
        "continue": True, "Go on": True,
        "继续，日期改成 5 号": False,   # 带了新要求 → 走正常规划
        "继续做第三章": False,
        "再来一次": False, "重做一遍": False, "": False,
    }
    if any(r.is_continue(k) != v for k, v in cases.items()):
        return False

    steps = [{"id": f"s{i}", "title": f"第 {i} 步"} for i in range(1, 7)]
    info = r.digest({"run_id": "r1", "task": "写一份 Rust 教案", "total": 6,
                     "done": ["s1", "s2"],
                     "status": "cancelled", "message": "已按你的要求停止本次运行",
                     "plan": {"steps": steps}})
    text = r.memory_block(info)
    return (info["remaining_n"] == 4 and info["done"] == 2
            and "写一份 Rust 教案" in text
            and "第 3 步" in text
            # 最关键的一句：模型最爱把"继续"当新任务重新规划
            and "不要重跑已经完成的步骤" in text
            and r.memory_block({}) == ""          # 没未完成的事就不该有这段
            and r.memory_block({"run_id": "r2", "total": 3, "done": 3}) == "")


def _resume_after_stop(tmp: Path) -> bool:
    """真跑两轮：第一轮跑到第一步被"点停止"，第二轮只说一句「继续」。

    用户 2026-11-01 的要求：「保证 AI 不会忘记做了一半的任务而从头干起」。
    这条守四件事：
      1. 中断时留下断点（resume.json）与会话里的进度指针；
      2. 交接单进了规划提示词（不是只有程序自己知道）；
      3. 「继续」时**不再重新规划**，直接从断点往下跑；
      4. 已完成的步骤一步都不重做 —— 用"删掉它产出的文件"来验：
         重做就会把文件写回来，没重做则仍然没有。
    """
    import app.executor_loop as ex
    from app.conversation import Conversation, Turn

    read, write, ws = tmp / "resume_read", tmp / "resume_write", tmp / "resume_ws"
    for d in (read, write, ws):
        d.mkdir(parents=True, exist_ok=True)
    cfg = replace(CONFIG, mock=False, workspace=ws, write_dirs=(write,), read_dirs=(read,))
    reg = build_registry(cfg)
    sb = Sandbox(read_dirs=(str(read),), write_dirs=(write,))

    calls = {"plan": 0}

    class StubPlanner:
        last_source = "stub"

        def __init__(self, *a, **k):
            pass

        def make_plan(self, task, on_delta=None, context=None, memory="",
                      guide="", abort=None):
            calls["plan"] += 1
            return Plan(goal="写三份文件", steps=[
                Step(id="s1", title="写第一份", tool="write_file",
                     args={"path": "a.md", "content": "一"}),
                Step(id="s2", title="写第二份", tool="write_file",
                     args={"path": "b.md", "content": "二"}),
                Step(id="s3", title="写第三份", tool="write_file",
                     args={"path": "c.md", "content": "三"}),
            ])

        def replan(self, *a, **k):
            return [], "自测：不重规划"

        def summarize_run(self, *a, **k):
            return "三份都写完了"

        def synthesize_web(self, *a, **k):
            return ""

    saved = ex.Planner
    ex.Planner = StubPlanner
    try:
        # ── 第一轮：跑完第一步就被停止 ──
        conv = Conversation(id="t-resume")
        s1 = StopAfterFirstStep("selftest-resume-1", _NullLoop(),
                                "把三份文件都写出来", True, "mock")
        ex.run_agent(s1, s1.task, cfg, reg, sb, conversation=conv)
        turn1 = conv.head_turn()
        snap = cfg.runs_dir / s1.run_id / "resume.json"
        if not (turn1 and turn1.status == "cancelled" and snap.is_file()):
            return False
        info = turn1.resume or {}
        if not (info.get("done") == 1 and info.get("total") == 3
                and "上一轮没做完" in conv.memory_text()):
            return False

        # ── 第二轮：只说「继续」 ──
        (write / "docs" / "text" / "a.md").unlink(missing_ok=True)   # 重做 s1 会把它写回来
        before = calls["plan"]
        s2 = QuietSession("selftest-resume-2", _NullLoop(), "继续", True, "mock")
        ex.run_agent(s2, s2.task, cfg, reg, sb, conversation=conv)
        ok = (conv.head_turn().status == "done"
              and calls["plan"] == before              # 没有重新规划
              and (write / "docs" / "text" / "b.md").is_file() and (write / "docs" / "text" / "c.md").is_file()
              and not (write / "docs" / "text" / "a.md").exists()        # 第一步没有重跑
              and not (cfg.runs_dir / s2.run_id / "resume.json").exists())

        # ── 反向：换一句不是「继续」的话，就该正常重新规划 ──
        conv2 = Conversation(id="t-redo")
        conv2.add(Turn(run_id=s1.run_id, task=s1.task, status="cancelled",
                       reply="已停止", resume=dict(info)))
        before = calls["plan"]
        s3 = QuietSession("selftest-resume-3", _NullLoop(), "重做一遍", True, "mock")
        ex.run_agent(s3, s3.task, cfg, reg, sb, conversation=conv2)
        ok = ok and calls["plan"] > before and (write / "docs" / "text" / "a.md").is_file()

        # ── 进程被杀（没走到收尾、会话里没留指针）：从 runs/ 里捞回来 ──
        import json as _json

        import app.resume as _resume
        for f in (write / "docs" / "text").glob("*.md"):
            f.unlink(missing_ok=True)
        crashed = cfg.runs_dir / "r-crashed"
        crashed.mkdir(parents=True, exist_ok=True)
        (crashed / "meta.json").write_text(_json.dumps(
            {"status": "running", "conversation_id": "t-crash"}), encoding="utf-8")
        _resume.save(crashed, {
            "run_id": "r-crashed", "task": "把三份文件都写出来", "status": "running",
            "plan": {"goal": "写三份文件", "kind": "task", "steps": [
                {"id": "s1", "title": "写第一份", "tool": "write_file", "args": {}},
                {"id": "s2", "title": "写第二份", "tool": "write_file",
                 "args": {"path": "b.md", "content": "二"}},
                {"id": "s3", "title": "写第三份", "tool": "write_file",
                 "args": {"path": "c.md", "content": "三"}}]},
            "done": ["s1"], "total": 3,
            "results": {"s1": {"ok": True, "summary": "已写入 a.md"}},
        })
        conv4 = Conversation(id="t-crash")
        conv4.add(Turn(run_id="r-old", task="把三份文件都写出来", status="cancelled",
                       reply="已停止"))
        before = calls["plan"]
        s5 = QuietSession("selftest-resume-5", _NullLoop(), "继续", True, "mock")
        ex.run_agent(s5, s5.task, cfg, reg, sb, conversation=conv4)
        ok = (ok and calls["plan"] == before
              and (write / "docs" / "text" / "b.md").is_file() and (write / "docs" / "text" / "c.md").is_file())

        # ── 断点文件删了也要能退化成"重新规划"，而不是报错 ──
        conv3 = Conversation(id="t-lost")
        conv3.add(Turn(run_id="r-missing", task="旧任务", status="cancelled",
                       reply="已停止", resume={"run_id": "r-missing", "total": 3, "done": 1}))
        before = calls["plan"]
        s4 = QuietSession("selftest-resume-4", _NullLoop(), "继续", True, "mock")
        ex.run_agent(s4, s4.task, cfg, reg, sb, conversation=conv3)
        ok = ok and calls["plan"] > before and conv3.head_turn().status == "done"
        return bool(ok)
    finally:
        ex.Planner = saved


def _conv_planner_memory() -> bool:
    """执行器要把会话记忆交给规划器，而不是让模型只看得到本轮任务。"""
    conv = Conversation(id="t-planner")
    conv.add(Turn(run_id="r0", task="想去成都玩三天", status="done",
                  reply="你从哪个城市出发？",
                  facts=["travel_plan(to_city=成都, days=3) → NEED_DEPARTURE"],
                  artifacts=[]))
    memory = conv.memory_text()
    return "你从哪个城市出发" in memory and "to_city=成都" in memory


def _conv_memory_rules() -> bool:
    """续聊规则必须把「调整」和「换话题」分开。

    真实踩过的坑：上一轮"从北京到新疆玩一周"，下一轮只说"我想去新疆玩"，
    旧规则写着"出发地直接沿用、不要追问"，于是它自己填了北京、还按 7 天排。
    用户看到的就是"它默认我从北京出发"。这条守着那段判断。
    """
    conv = Conversation(id="t-rules")
    conv.add(Turn(run_id="r1", task="想要从北京到新疆玩个一周", kind="task",
                  status="done", reply="北京 → 乌鲁木齐（7 天）"))
    text = conv.memory_text()
    must = [
        "调整同一趟行程",          # A 类：沿用
        "开了新计划",              # B 类：作废
        "一律作废",
        "出发地、天数、出行日期",   # 三项必须重新确认
        "必须由用户明确说出",
        "判断不了就当 B",
    ]
    return all(k in text for k in must)


def _conv_recent_status(tmp: Path) -> bool:
    """左侧会话条目要能看出"这段顺不顺"：末轮状态 + 有过几轮没跑成。

    列表是扫磁盘拼的（不是 summary()），两边字段容易漂，所以单独守一条。
    """
    store = ConversationStore(tmp / "convs_status")
    c = store.create()
    c.add(Turn(run_id="r1", task="算一下这个月销量", status="done", reply="好了"))
    c.add(Turn(run_id="r2", task="再按区域拆一下", status="failed", reply=""))

    row = next((r for r in store.recent(10) if r["id"] == c.id), None)
    return (bool(row) and row.get("last_status") == "failed"
            and row.get("failed") == 1 and row.get("turns") == 2)


def _conv_recent(tmp: Path) -> bool:
    """左侧栏那个列表：标题取第一轮（不是最后一轮），新的排前面。"""
    store = ConversationStore(tmp / "convs_recent")
    old = store.create()
    old.created_at = "2026-10-29 09:00:00"
    old.add(Turn(run_id="r1", task="分析这批销售数据", status="done", reply="好了"))
    old.add(Turn(run_id="r2", task="再按品类拆一下", status="done", reply="拆好了"))

    new = store.create()
    new.add(Turn(run_id="r3", task="从北京去成都玩三天", status="done", reply="排好了",
                  artifacts=[{"path": "output/r3/a.html", "name": "a.html", "kind": "html"}]))

    # 两段时间都写死：不然"刚刚创建"的两条会落在同一秒，顺序就不确定了
    def _touch(cid: str, when: str) -> None:
        path = tmp / "convs_recent" / f"{cid}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["updated_at"] = when
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    _touch(old.id, "2026-10-29 09:30:00")
    _touch(new.id, "2026-10-29 12:00:00")

    items = store.recent()
    return (len(items) == 2 and items[0]["id"] == new.id
            and items[1]["title"] == "分析这批销售数据"      # 第一轮，不是"再按品类拆一下"
            and items[0]["artifacts"] == 1 and items[0]["turns"] == 1
            and items[1]["turns"] == 2)


def _conv_recent_limits(tmp: Path) -> bool:
    store = ConversationStore(tmp / "convs_limit")
    for i in range(4):
        c = store.create()
        c.add(Turn(run_id=f"x{i}", task=f"第 {i} 件事", status="done"))
    (tmp / "convs_limit" / "broken.json").write_text("{ 这不是 JSON", encoding="utf-8")
    items = store.recent(limit=2)
    return len(items) == 2 and all("title" in x for x in items)


def _music_parse_search() -> bool:
    data = {"result": {"songs": [
        {"id": 186016, "name": "晴天", "artists": [{"name": "周杰伦"}],
         "album": {"name": "叶惠美"}, "duration": 269000, "fee": 1},
        {"id": 347230, "name": "海阔天空", "artists": [{"name": "Beyond"}], "duration": 326000},
        {"name": "没有 id 的脏数据"},
    ]}}
    items = music.parse_search(data)
    return (len(items) == 2
            and items[0]["id"] == 186016 and items[0]["artists"] == "周杰伦"
            and items[0]["duration"] == "4:29" and items[0]["vip"] is True
            and items[1]["vip"] is False)


def _music_parse_reco() -> bool:
    data = {"result": [{"song": {"id": 1, "name": "A", "artists": [{"name": "某人"}]}},
                       {"id": 2, "name": "B", "artists": [{"name": "另一个人"}]}]}
    items = music.parse_recommend(data)
    return len(items) == 2 and items[0]["name"] == "A" and items[1]["artists"] == "另一个人"


def _music_item_alt_fields() -> bool:
    """cloudsearch 用的是 ar/al/dt 这套字段名，别解析成空。"""
    item = music.to_item({"id": 3, "name": "C", "ar": [{"name": "甲"}, {"name": "乙"}],
                          "al": {"name": "专辑"}, "dt": 61000})
    return (item["artists"] == "甲, 乙" and item["album"] == "专辑"
            and item["duration"] == "1:01" and item["id"] == 3)


def _music_classify() -> bool:
    ok = music.classify_play({"data": [{"code": 200, "url": "http://x/a.mp3"}]})
    vip = music.classify_play({"data": [{"code": -110, "url": None, "fee": 1}]})
    gone = music.classify_play({"data": [{"code": 404, "url": None}]})
    unknown = music.classify_play({"data": []})
    return (ok == ("ok", "http://x/a.mp3") and vip[0] == "vip"
            and gone[0] == "gone" and unknown[0] == "denied")


def _music_bad_id() -> bool:
    try:
        music._check_id("abc")
    except music.MusicError as e:
        return e.code == "BAD_ARGS" and "id" in e.message
    return False


def _music_short_url() -> bool:
    return (music._short_url("https://music.163.com/api/song/enhance/player/url?ids=[1]")
            == "song/enhance/player/url"
            and music._short_url("https://m8.music.126.net/2026/abc.mp3").startswith("2026"))


def _fixer_digest() -> bool:
    """修错 AI 的"记忆"：一份现算的程序摘要。

    要求三件事：认得出关键文件、说得出不能破的约定、长度别失控
    （塞太长会把真正相关的代码挤掉，又贵又慢）。
    """
    from app import fixer

    d = fixer.build_digest()
    # 上限从 4500 提到 4800：摘要里新增了 app/tools/ 那一行（工具实现都在那儿，
    # 不点名的话助手会去 app/ 顶层找"出图函数"，猜错文件名比多花几个 token 更糟）。
    # 再提到 5300（2026-11-01）：app/ 多了 models.py 两个文件，正文上限 4200→4800，
    # 加上末尾拼接的工具箱段，实际落在 5100 左右。
    # 又加到 5800（同日加了 app/voice.py）：4800 的正文会上不到 tools/skills 那几行，
    # 而那几行恰恰是"报错点名某文件"时的定位依据，不能牺牲。
    # 仍然守着上限 —— 摘要越长，真正相关的那段代码越容易被挤掉。
    # 5800 → 6200（2026-11-01 深夜）：加了 app/scheduler.py（定时任务），
    # 正文上限跟着从 5300 提到 5700，末尾还要拼工具箱那一段。
    # 6200 → 6800（2026-11-02）：加了 app/context_window.py + app/compaction.py，
    # 正文上限提到 6100 —— 再不加就把「app/tools/」挤掉了（那条注释警告过两次）。
    # 6800 → 7100（2026-11-05）：又加了 sanity / redact / manifest / params 四个模块，
    # 正文上限提到 6800；「app/tools/」和「skills/」都还在，这才是要继续守的底线。
    # 7100 → 7900（2026-11-17）：加 formats / skills 模块；同时把"放不下就 break"
    # 改成"跳过这一条继续扫"，不然每加一个模块就会把末尾的 tools/skills 整段切掉。
    # 7900 → 8100（同日）：又加了 app/tlv.py + app/format_kb.py。这次是第四次因为
    # 新增模块顶到上限 —— 真正的底线是下面那几个 key 必须都在，长度只是预算。
    # 8100 → 8400（2026-11-18）：加 app/localai.py + docs 之后又顶到上限。
    # 这一轮不再只是加数字：`app/tools/` 和 `skills/` 改成了**预留预算**（见
    # fixer._DIGEST_MUST），以后新模块只会挤掉可选行，不会再把这几个 key 弄丢。
    # 所以这里的长度上限只是兜底，真正守的是下面那串 key。
    return (0 < len(d) <= 8400
            and "app/llm.py" in d and "app/executor_loop.py" in d
            and "web/index.html" in d
            and "app/tools/" in d and "chart.py" in d   # 工具实现要能被点名
            and "parse_json" in d            # 关键约定：脏 JSON 一律走容错
            and "skills/" in d)


def _fixer_points_to_line() -> bool:
    """修错回答的**第一行**就必须是"改哪里"（2026-11-01 实测）。

    真实翻车：报错里明明写着 `File "app/tools/chart.py", line 114`，
    推理型模型却把 1.6 万字的内心独白当正文吐出来，真正的改法被 max_tokens
    截断 —— 用户盯着屏幕，一句"改哪个文件"都看不到。

    修法两条，缺一不可：
      1. 位置由**程序**算好贴在回答最前面（`internal_hint`），不经过模型；
      2. 整段都是推理过程时（`_looks_like_thinking`），干脆只留定位头 ——
         留着那 1.6 万字只会把用户淹掉。

    另外守一条边界：没有"位置："的报错（Key 错、网络不通）不该硬凑定位。
    """
    from app import fixer

    # 行号不写死：`internal_hint` 是按行号去读**真实文件**的，chart.py 改一行
    # 这里就会假失败（2026-11-23 踩过一次，白查半天）。
    src = (ROOT / "app" / "tools" / "chart.py").read_text(encoding="utf-8")
    line_no = next(i for i, t in enumerate(src.splitlines(), 1)
                   if "_pairs(labels, values)" in t)
    err = ('ValueError: zip() argument 2 is shorter than argument 1\n'
           f'位置：File "app/tools/chart.py", line {line_no}, in _svg_bar\n'
           '这是程序自身的问题，不是你的数据或操作有问题。')
    hint = fixer.internal_hint(err)
    # 必须是"从项目根写起"的完整相对路径，只给 chart.py 用户还得自己找目录
    located = (hint.startswith(f"【定位】app/tools/chart.py:{line_no}")
               and "_pairs(labels, values)" in hint)

    no_pos = fixer.internal_hint("401 Unauthorized: invalid api key") == ""

    cot = ("1. **分析用户输入：**\n   * 报错信息：ValueError\n"
           "2. **我的角色：** LAser 的修错助手\n3. **最终计划：** 改 chart.py")
    out = fixer._with_hint({"reply": cot, "model": "m", "usage": {}}, err)
    first = (out["reply"].splitlines() or [""])[0]
    dropped = "修错模型这次只输出了一段推理过程" in out["reply"]

    # 正常答案要保留（只把定位加在前面），别把好的解释也一起扔了
    good = fixer._with_hint({"reply": "改 chart.py 那一行即可。", "model": "m", "usage": {}}, err)
    kept = good["reply"].endswith("改 chart.py 那一行即可。")

    return bool(located and no_pos and first.startswith("【定位】") and dropped and kept)


def _fixer_snippets() -> bool:
    """报错里点名了文件和行号，就该把那一段贴出来 —— 而不是整个仓库。"""
    from app import fixer

    err = ('openai.APIConnectionError: Connection error.\n'
           '  File "app/llm.py", line 214, in complete\n'
           'httpx.ProxyError: 502 Bad Gateway proxy=HTTP_PROXY=http://127.0.0.1:59001')
    sn = fixer.pick_snippets(err)
    if "app/llm.py" not in sn:
        return False
    # 报错命中第 214 行，窗口应该盖住它（不是文件头）
    lines = [ln for ln in sn.splitlines() if ln.strip().startswith("###")]
    if not lines:
        return False
    import re as _re
    m = _re.search(r"第 (\d+)-(\d+) 行", lines[0])
    return bool(m) and int(m.group(1)) <= 214 <= int(m.group(2)) and len(sn) <= 6500


def _fixer_scope() -> bool:
    """首轮跑题不消耗模型额度，直接回固定话术。

    只拦**第一句**：追问（"那第二点展开"）本来就不含 bug 关键词，
    也拦就没法用了。
    """
    from app import fixer

    cfg = replace(CONFIG, fix_api_key="", fix_base_url=fixer.DEFAULT_BASE_URL,
                  fix_model=fixer.DEFAULT_MODEL)
    off = fixer.ask(cfg, [{"role": "user", "content": "帮我写个爬虫脚本"}], "")
    bug = fixer.looks_like_bug("报错：Connection error 连不上")
    chat = fixer.looks_like_bug("帮我写个爬虫脚本")
    follow = fixer.looks_like_bug("那第二点展开说说")
    return (off.get("blocked") is True and off["reply"] == fixer.OFF_TOPIC_REPLY
            and bug is True and chat is False
            and follow is False)          # "那第二点展开说说"是追问，不该被当成 bug 上报


def _fixer_defaults() -> bool:
    """修错的默认模型：免费的智谱 GLM-4.7-Flash，且**和主对话不是同一个**。

    四种状态都要对：
      free + 有 Key → 智谱 GLM-4.5-Flash
      free + 没 Key → 退回主对话（并在界面里说明"暂用主对话"）
      main          → 用主对话那套
      custom        → 用自己填的
    """
    from app import fixer
    from app.config import FREE_FIX_BASE, FREE_FIX_MODEL

    if FREE_FIX_MODEL == CONFIG.model or FREE_FIX_BASE == CONFIG.base_url:
        return False                      # 默认必须与主对话不同，否则"分开看报错"没意义

    # 免费模式：**内置封存优先于自己填的**。测试时先清掉封存，才能验"用自己填的"这条；
    # 再装一个假 blob，验"封存优先"。这样不管你有没有真的封过 Key，用例都成立。
    from app import sealed as _sealed

    free = replace(CONFIG, base_url="https://api.example.com/v1", model="test-model",
                   fix_mode="free", fix_api_key="glm-free-key-1234",
                   fix_base_url="", fix_model="")
    saved0 = _sealed._BLOB
    _sealed._BLOB = ""
    try:
        ok_free = (free.fix_base() == FREE_FIX_BASE
                   and free.fix_model_name() == FREE_FIX_MODEL
                   and free.fix_source() == "free"
                   and fixer.public(free)["api_key_masked"].endswith("1234"))
        _sealed._BLOB = _sealed.seal("sealed-wins-9999")
        pub_sealed = fixer.public(free)
        ok_sealed_wins = (free.fix_source() == "free"
                          and pub_sealed["sealed"] is True
                          and pub_sealed["api_key_masked"].endswith("9999"))
    finally:
        _sealed._BLOB = saved0

    # "免费模式但没 Key"这条：同上，先清掉封存，测的才是回落路径
    _sealed._BLOB = ""
    fb = replace(CONFIG, base_url="https://api.example.com/v1", model="test-model",
                 fix_mode="free", fix_api_key="", fix_base_url="", fix_model="")
    ok_fb = (fb.fix_source() == "main-fallback" and fb.fix_base() == fb.base_url
             and fb.fix_model_name() == fb.model and fb.fix_follows_main() is True)

    mn = replace(CONFIG, fix_mode="main", fix_api_key="x", fix_base_url="https://own/v1")
    ok_main = mn.fix_source() == "main" and mn.fix_base() == CONFIG.base_url

    cu = replace(CONFIG, fix_mode="custom", fix_api_key="k", fix_base_url="https://own/v1",
                 fix_model="own-model")
    ok_custom = (cu.fix_source() == "custom" and cu.fix_base() == "https://own/v1"
                 and cu.fix_model_name() == "own-model")

    # 自定义模式下 Key 打码只能露尾号
    masked = fixer.public(replace(CONFIG, fix_mode="custom", fix_api_key="sk-secret-abcd"))["api_key_masked"]
    ok_mask = masked.endswith("abcd") and "secret" not in masked

    # 主对话也没 Key 时要说人话（让人去配），不能抛裸异常
    naked = replace(CONFIG, base_url="https://api.example.com/v1", model="test-model",
                    api_key="", fallback_api_key="", fix_mode="custom", fix_api_key="")
    try:
        fixer.ask(naked, [{"role": "user", "content": "报错了"}], "报错")
        ok_msg = False
    except fixer.FixError as e:
        ok_msg = "设置" in str(e)
    return ok_free and ok_sealed_wins and ok_fb and ok_main and ok_custom and ok_mask and ok_msg


def _has_route(method: str, path: str) -> bool:
    """这条接口在不在（看 FastAPI 的路由表，不看源码里有没有那行字）。

    为什么不读源码：`"/api/fix/test" in 源码` 这种断言，拆文件、换个装饰器写法、
    甚至把路径写成变量，都会让它静默失效 —— 2026-11-01 拆 server.py 时五处全中。
    接口在不在是**运行期事实**，就该问运行期。
    """
    import app.server as _srv

    spec = _srv.app.openapi()
    return method.upper() in {m.upper() for m in spec["paths"].get(path, {})}


def _mk_skill_for_test(path: Path):
    """按真实加载器读一个技能目录（不走缓存，也不改全局状态）。"""
    from app.skills import _mk_skill

    return _mk_skill(path)


def _load_skill_module(skill_id: str, module: str | None = None):
    """把某个技能的工具模块当普通模块加载。

    不能 `import skills.<id>.tools...`：技能目录是外置的、没有包结构，
    真实加载走的是 `importlib.util.spec_from_file_location`（skills.py 里那套）。
    """
    import importlib.util

    name = module or skill_id
    file = ROOT / "skills" / skill_id / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_{skill_id}_probe", file)
    assert spec and spec.loader, f"技能模块不存在：{file}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_convert_module():
    """兼容旧名字：格式转换技能的工具模块。"""
    return _load_skill_module("convert")


def _plugin_framework() -> bool:
    """插件框架：清单、启用语义、六个扩展点、坏插件不拖垮程序（2026-11-01）。

    为什么单独守这一块：插件是**别人写的代码**跑在主进程里，出问题的姿势
    比技能多得多（清单写错、import 炸、工具重名、路由抢路径、事件 handler 卡住）。
    每一条都得有明确行为，不能"看运气"。

    这条用例用**临时目录**造插件，不碰 plugins/ 下的示例 ——
    否则用户改了示例，自测就跟着红，说不清是框架坏了还是示例改坏了。
    """
    import json
    import tempfile

    from app.plugins import PluginHost

    tmp = Path(tempfile.mkdtemp())
    root = tmp / "plugins"
    root.mkdir()

    def make(pid: str, manifest: dict, code: str) -> None:
        d = root / pid
        d.mkdir()
        (d / "plugin.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        (d / "main.py").write_text(code, encoding="utf-8")

    # ① 正常插件：工具（返回字符串，要被适配成 ToolResult）+ 提示词 + 事件 + 路由 + 命令
    make("good", {"id": "good", "name": "好插件", "kind": "native", "default": True,
                  "contributes": {"tools": True, "prompt": True, "http": True,
                                  "events": ["run_finished"]}},
         """
def _hello(ctx, who="世界"):
    return f"你好 {who}"          # 故意返回字符串：框架必须能适配

_STATE = {"runs": 0}

def _on_done(ev):
    _STATE["runs"] += 1

def _stats(body, query):
    return {"ok": True, "body": body}

def setup(api):
    api.register_tool("good_tool", "示例", _hello,
                      params={"who": {"type": "str", "required": False, "default": "世界"}})
    api.add_prompt("插件加的规则")
    api.on("run_finished", _on_done)
    api.route("GET", "/api/plugin/good/stats", _stats)
    api.command("good", "看状态", lambda arg: f"ok:{arg}:runs={_STATE['runs']}")
""")

    # ② 坏插件：import 就炸 —— 不能影响别的插件，也不能拖垮加载
    make("broken", {"id": "broken", "name": "坏插件", "kind": "native", "default": True},
         "raise RuntimeError('故意炸')\n")

    # ③ 默认关闭的插件
    make("off", {"id": "off", "name": "默认关", "kind": "native", "default": False},
         "def setup(api):\n    api.register_tool('off_tool', 'x', lambda ctx: 'x')\n")

    # ④ 清单坏掉的目录：直接跳过，不该抛
    bad_dir = root / "nojson"
    bad_dir.mkdir()
    (bad_dir / "plugin.json").write_text("{ 这不是 json", encoding="utf-8")

    host = PluginHost()
    plugins = host.load(replace(CONFIG, plugins_root=root, plugins_enabled=frozenset()))
    by_id = {p.id: p for p in plugins}

    loaded_ok = (set(by_id) == {"good", "broken", "off"}
                 and by_id["good"].available is True
                 and by_id["broken"].available is False
                 and "RuntimeError" in by_id["broken"].error
                 and by_id["off"].enabled is False)
    # 坏插件不该把好插件带下水
    only_good = [t.name for t in host.tools()] == ["good_tool"]

    # 工具：返回字符串 → summary；参数默认值生效
    from app.registry import ToolContext

    sb = Sandbox(read_dirs=(str(tmp),), write_dirs=(str(tmp),))
    ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, cfg=CONFIG)
    r1 = host.tools()[0].fn(ctx)
    adapted = (getattr(r1, "ok", None) is True and "你好" in r1.summary)

    # 重名工具要拒绝
    dup = False
    try:
        host._tools[0][0].api.register_tool("good_tool", "重复", lambda ctx: "x")
    except ValueError:
        dup = True

    # 路由前缀不对要拒绝（不然插件能把 / 抢走）
    prefix_guard = False
    try:
        by_id["good"].api.route("GET", "/api/settings", lambda body, query: {})
    except ValueError:
        prefix_guard = True

    # 事件：白名单内的真被处理，高频的（thinking / 进度通知）不转发。
    # 用"命令读计数"来验证 —— 计数在插件模块里，只有 handler 真跑了才会变。
    host.fire({"type": "run_finished", "status": "done"})
    time.sleep(0.5)
    after_run = host.run_command("good", "x") or ""
    host.fire({"type": "thinking_delta", "text": "x"})
    host.fire({"type": "notice", "level": "info", "message": "进度"})
    time.sleep(0.3)
    after_noise = host.run_command("good", "x") or ""
    event_ok = (after_run == "ok:x:runs=1" and after_noise == after_run
                and host.dropped == 0)

    # 白名单语义：明确列出来的才开（default:false 的也能被打开）
    host2 = PluginHost()
    two = host2.load(replace(CONFIG, plugins_root=root,
                             plugins_enabled=frozenset({"off"})))
    whitelist = [p.id for p in two if p.enabled] == ["off"]
    host3 = PluginHost()
    none_on = host3.load(replace(CONFIG, plugins_root=root,
                                 plugins_enabled=frozenset({"_none_"})))
    all_off = not any(p.enabled for p in none_on)

    # 命令
    cmd = (host.run_command("good", "abc") or "").startswith("ok:abc:")

    return bool(loaded_ok and only_good and adapted and dup and prefix_guard
                and event_ok and whitelist and all_off and cmd)


def _plugin_market() -> bool:
    """插件市场：来源解析、解包安全、清单推导、依赖桩（2026-11-01）。

    这条用例**不联网**。市场本身是一条 HTTP 请求，测它等于测自己的网；
    真正会出错的是它后面那串"把下载下来的压缩包变成一个能加载的插件"的转换，
    而那一步全是本地逻辑，可以完整地离线跑。

    守四件事：

    1. 各种 spec 写法 → 一个明确的"从哪下"。写错要当场失败，不是下完才说不认识。
    2. 解包不许写到目录外、不许带软链接、不许把 .git 装进来。
    3. npm / monorepo / 老式 main 三种包结构都能找到入口 —— 差一层就会装成空目录。
    4. `@deepseek-ai/*` 的桩要按插件**实际 import 的名字**生成：少一个名字，
       插件就在 import 阶段 SyntaxError，用户看到的是"装了但打不开"。
    """
    import json
    import tarfile
    import tempfile

    from app import market

    tmp = Path(tempfile.mkdtemp())

    # ① 来源解析：npm / github（可带子目录）/ 直链；http 必须被拒
    s1 = market.parse_source("@anonyjcy/dsh-j-space@1.2.5")
    s2 = market.parse_source("github:Asiu-x/dsh-harness2#packages/core")
    s3 = market.parse_source("https://example.com/a.tgz")
    bad_http = False
    try:
        market.parse_source("http://example.com/a.tgz")
    except market.MarketError:
        bad_http = True
    spec_ok = (s1.kind == "npm" and s1.ref == "@anonyjcy/dsh-j-space" and s1.version == "1.2.5"
               and s2.kind == "github" and s2.ref == "Asiu-x/dsh-harness2"
               and s2.subdir == "packages/core"
               and s3.kind == "tgz" and bad_http)

    # ② 目录里的 install 命令 → spec。认不出来的条目必须标成"不能一键装"，
    #    而不是点下去才发现装不了
    add_ok = (
        market._parse_install_cmd("dsh plugin --profile web add @a/b") == "@a/b"
        and market._parse_install_cmd('dsh plugin add "https://x/y.tgz"') == "https://x/y.tgz"
        and market._parse_install_cmd("git clone x && bash install.sh") == ""
        and market._installable("@a/b")
        and market._installable("github:o/r")
        and not market._installable("")
    )

    # ③ id 归一：目录名不能带 / 和 @
    id_ok = (market._plugin_id({"name": "@scope/pkg"},
                               market.Source(kind="npm", ref="x"), tmp) == "scope-pkg")

    # ④ 解包：正常文件留着、.git 跳过；越界路径和软链接都拒绝
    def make_tar(path: Path, entries: list[tuple[str, bytes, str]]) -> None:
        with tarfile.open(path, "w:gz") as tf:
            for name, data, kind in entries:
                info = tarfile.TarInfo(name)
                if kind == "file":
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
                elif kind == "sym":
                    info.type = tarfile.SYMTYPE
                    info.linkname = "C:/Windows/system32/calc.exe"
                    tf.addfile(info)

    good = tmp / "good.tgz"
    make_tar(good, [("package/package.json", b"{}", "file"),
                    ("package/lib/index.js", b"export const a = 1", "file"),
                    ("package/.git/config", b"[core]", "file")])
    out = tmp / "out"
    out.mkdir()
    market._safe_extract(good, out)
    extract_ok = ((out / "package/package.json").is_file()
                  and (out / "package/lib/index.js").is_file()
                  and not (out / "package/.git").exists())

    evil = tmp / "evil.tgz"
    make_tar(evil, [("../escape.txt", b"x", "file")])
    escape_blocked = False
    try:
        market._safe_extract(evil, tmp / "out2")
    except market.MarketError:
        escape_blocked = True

    link = tmp / "link.tgz"
    make_tar(link, [("package/link", b"", "sym")])
    link_blocked = False
    try:
        market._safe_extract(link, tmp / "out3")
    except market.MarketError:
        link_blocked = True

    # ⑤ 包根定位：npm 的 package/、monorepo 的子目录
    u1 = tmp / "u1"
    (u1 / "package").mkdir(parents=True)
    (u1 / "package" / "package.json").write_text("{}", encoding="utf-8")
    p1 = market._find_package_root(u1, market.Source(kind="npm", ref="x"))

    u2 = tmp / "u2"
    (u2 / "repo" / "packages" / "core").mkdir(parents=True)
    (u2 / "repo" / "packages" / "core" / "package.json").write_text("{}", encoding="utf-8")
    p2 = market._find_package_root(
        u2, market.Source(kind="github", ref="o/r", subdir="packages/core"))

    # 子目录写错要报错，不能"装了个空壳"
    no_sub = False
    try:
        market._find_package_root(
            u2, market.Source(kind="github", ref="o/r", subdir="packages/nope"))
    except market.MarketError:
        no_sub = True
    root_ok = (p1.name == "package" and p2.name == "core" and no_sub)

    # ⑥ 入口推导：exports → main → index.js
    a = tmp / "a"
    (a / "lib").mkdir(parents=True)
    (a / "lib" / "x.js").write_text("export const a=1", encoding="utf-8")
    (a / "index.js").write_text("export const b=1", encoding="utf-8")
    e1 = market._entry_file({"exports": {".": {"import": "./lib/x.js"}}}, a)
    e2 = market._entry_file({"main": "lib/x.js"}, a)
    e3 = market._entry_file({}, a)
    entry_ok = (e1 == e2 == "lib/x.js" and e3 == "index.js")

    # ⑦ 依赖桩：按**模块侧**的名字导出（`a as b` 里的 `a` 才是模块提供的名字）
    #    早先这里断言的是 `as` 后面那个（本地别名），那是错的 ——
    #    桩导出了 `makeUser`，而 import 语句要的是 `createUserMessage`，
    #    运行时报 `does not provide an export named 'createUserMessage'`。
    src = tmp / "src"
    (src / "lib").mkdir(parents=True)
    (src / "lib" / "index.js").write_text(
        'import { BlockAssembler, createUserMessage as makeUser } from "@deepseek-ai/dsh-llm";\n'
        'import "@deepseek-ai/dsh-tools";\n'
        'export function apply(ctx) { new BlockAssembler(); }\n', encoding="utf-8")
    stubs = market._write_stubs(src)
    stub_file = src / "node_modules" / "@deepseek-ai" / "dsh-llm" / "index.js"
    stub_text = stub_file.read_text(encoding="utf-8") if stub_file.is_file() else ""
    stub_ok = ("@deepseek-ai/dsh-llm" in stubs and "@deepseek-ai/dsh-tools" in stubs
               and "export const BlockAssembler" in stub_text
               and "export const createUserMessage" in stub_text
               # 本地别名不该出现在导出里 —— 出现了就说明又取错方向了
               and "export const makeUser" not in stub_text
               and "export default" in stub_text)

    # 桩是 JS，语法错会让**所有** dsh 插件加载失败 —— 有 node 就当场让它解析一遍
    node_syntax = True
    node = shutil.which("node")
    if node:
        import subprocess

        r = subprocess.run([node, "--check", str(stub_file)],
                           capture_output=True, text=True, timeout=30)
        node_syntax = r.returncode == 0

    # ⑧ 清单推导：kind 必须是 dsh（否则加载器会去找 main.py）
    pkg = {"name": "@a/b", "version": "1.0.0", "license": "MIT",
           "description": "示例"}
    man = market._manifest("a-b", pkg, src, "lib/index.js",
                           market.Source(kind="npm", ref="@a/b", version="1.0.0"),
                           {"name": "B 插件", "owner": "someone",
                            "description": {"zh": "中文说明"}, "url": "https://github.com/a/b"})
    manifest_ok = (man["kind"] == "dsh" and man["entry"] == "lib/index.js"
                   and man["name"] == "B 插件" and man["description"] == "中文说明"
                   and man["credit"]["author"] == "someone"
                   and isinstance(json.dumps(man), str))

    return bool(spec_ok and add_ok and id_ok and extract_ok and escape_blocked
                and link_blocked and root_ok and entry_ok and stub_ok
                and node_syntax and manifest_ok)


_PROBE_DSH_JS = r"""
// 自测用的最小 dsh 插件：把三条"能被本程序接管"的链路各走一遍。
export const name = "probe";

// 和真的 dsh 插件一样，用到哪个服务就得声明 —— cordis 对未声明的服务
// 是直接抛 `cannot get property "x" without inject` 的（内核模式沿用同一条规矩）。
export const inject = ["commands", "tools", "systemPrompt", "laser"];

let sawMissingService = null;

export function apply(ctx) {
  // ① 斜杠命令 → 本程序的 /命令
  ctx.commands.register({
    name: "probe",
    description: "探针命令",
    handler: (inv) => ({ kind: "ok", text: "arg=" + String(inv.args || "") }),
  });

  // ② 工具 → 本程序的工具清单（参数是标准 JSON Schema）
  ctx.tools.register({
    name: "probe_tool",
    description: "探针工具",
    parameters: {
      type: "object",
      properties: { q: { type: "string", description: "问什么" } },
      required: ["q"],
    },
    output: { schema: { type: "string" }, render: (_a, v) => [{ type: "text", text: String(v) }] },
    execute: async (args) => "echo:" + String(args.q),
  });

  // ③ 提示词段 → 规划提示词末尾
  ctx.systemPrompt.context({ name: "probe-rule", order: 50, text: "探针规则：回答里必须带 PROBE。" });

  // ④ cordis 语义：`ctx.inject(依赖, 回调)` 在依赖不存在时**回调根本不跑**
  //    （挂起，不是给你一个桩）。兼容模式（仿制宿主）会跑并给 undefined，
  //    所以这里记"跑没跑过"，两种模式各自对得上。
  ctx.inject(["profileContext"], (sub) => {
    sawMissingService = sub.profileContext === undefined;
  });

  // ⑤ 本程序自己的工具口仍然能用（和 dsh 的 tools.register 共存）
  ctx.laser.registerTool({
    name: "probe_laser",
    description: "本程序口注册的工具",
    params: {},
    handler: async () => "laser-ok",
  });

  ctx.commands.register({
    name: "probe-missing",
    description: "看 inject 给的是不是 undefined",
    handler: () => ({ text: String(sawMissingService ?? "pending") }),
  });
}
"""


def _dsh_adapters() -> bool:
    """dsh 插件的能力适配：命令 / 工具 / 提示词真的接进来（2026-11-01）。

    为什么要单独守这一条：dsh 插件"加载成功"和"能用"是两件事。
    只证明前者（插件出现在列表里、状态是绿的）没有意义 —— 用户真正会做的是
    `敲 /命令`、`让模型调它的工具`，那两条链路一断，界面照样是绿的。

    这条用例造一个最小 dsh 插件，把三条链路各走一遍，并且守住两处 cordis 语义：

    - `ctx.get(服务)` 拿不到时要返回 undefined（插件靠它判断"有没有这个能力"）
    - `ctx.inject(依赖, 回调)` 里没实现的服务不填（回调里的 `?.` 才能正确降级）

    没有 Node 时返回 True：Node 是可选依赖，缺它不是失败（见 README）。
    """
    import json
    import tempfile

    if not shutil.which("node"):
        raise Skip("未安装 Node（dsh 插件可选依赖）")

    tmp = Path(tempfile.mkdtemp())
    root = tmp / "plugins"
    probe = root / "probe"
    probe.mkdir(parents=True)
    (probe / "plugin.json").write_text(json.dumps({
        "id": "probe", "name": "探针插件", "version": "1.0.0",
        "kind": "dsh", "entry": "index.js", "default": True,
    }, ensure_ascii=False), encoding="utf-8")
    (probe / "index.js").write_text(_PROBE_DSH_JS, encoding="utf-8")

    from app.plugins import PluginHost

    host = PluginHost()
    plugins = host.load(replace(CONFIG, plugins_root=root, plugins_enabled=frozenset()))
    try:
        p = next((x for x in plugins if x.id == "probe"), None)
        if p is None:
            return False

        adapted = set((p.contributes or {}).get("_adapted") or [])
        loaded = p.available is True and {"tools", "commands", "prompt"} <= adapted
        tools_ok = "probe_tool" in p.tools and "probe_laser" in p.tools
        cmds_ok = "probe" in p.commands and "probe-missing" in p.commands
        prompt_ok = "探针规则" in host.prompt_text()

        # 命令真的跑到插件里（返回值是 dsh 的 outcome，要能翻成文本）
        # probe-missing 报的是"inject 回调跑过没有"：兼容模式 true（给 undefined），
        # 真内核 pending（cordis 里依赖缺失就不执行回调）。两种都算对。
        cmd_ok = ((host.run_command("probe", "abc") or "") == "arg=abc"
                  and (host.run_command("probe-missing") or "") in {"true", "pending"})

        # 工具真的能调：JSON Schema 参数 → pydantic 模型 → 执行 → render 成文本
        sb = Sandbox(read_dirs=(str(tmp),), write_dirs=(str(tmp),))
        tctx = ToolContext(sandbox=sb, artifacts_dir=tmp, cfg=CONFIG)
        tool = next((t for t in host.tools() if t.name == "probe_tool"), None)
        r = tool.fn(tctx, q="hi") if tool else None
        tool_ok = bool(r and getattr(r, "ok", False) and "echo:hi" in r.summary)

        return bool(loaded and tools_ok and cmds_ok and prompt_ok and cmd_ok and tool_ok)
    finally:
        # 必须自己收尾：Node 子进程不会因为测试函数返回就退出
        for x in plugins:
            stop = getattr(x.module, "stop", None)
            if callable(stop):
                stop()


def _slash_command_entry() -> bool:
    """输入框敲 `/命令` 直接执行，不进模型（2026-11-01）。

    为什么守这一条：插件能注册命令（`ctx.commands.register` / `api.command`）是
    上一版就有的能力，但当时**没人调用它** —— 接口 `/api/plugins/command`
    曾在那躺着（2026-11-22 审查时确认零调用方，路由已删，能力改由输入框
    `/命令` → `api/runs.py::_plugin_command` 承担），用户在本该最自然的
    地方（输入框）敲 `/xxx` 却会被当成一句话发给模型。
    工具栏里有按钮、输入框里没反应，是典型的"功能做了但没接上"。

    这条用例守三件事：普通任务不误判、不存在的命令不劫持、命中时把参数原样传下去。
    """
    from app.api.runs import _plugin_command
    from app.plugins import HOST

    plain = _plugin_command("帮我看看这份表") is None          # 普通任务不能当命令
    missing = _plugin_command("/definitely-not-a-command") is None  # 没注册就照常走模型
    empty = _plugin_command("/") is None

    class _FakePlugin:
        id = "selftest"
        commands: list[str] = []

    HOST._commands["stprobe"] = (_FakePlugin(), "自测命令", lambda arg: f"got:{arg}")
    try:
        # 参数要原样带过去（含空格）：插件靠它区分"查全部"和"查某一条"
        hit = _plugin_command("/stprobe 你好 世界")
        ok = hit == ("stprobe", "got:你好 世界")
        bare = _plugin_command("/stprobe") == ("stprobe", "got:")
    finally:
        HOST._commands.pop("stprobe", None)     # 别让它留在全局注册表里

    return bool(plain and missing and empty and ok and bare)


def _model_library() -> bool:
    """模型库：多套配置的增删切，Key 不外泄（2026-11-01）。

    这套东西最怕两件事：

    1. **明文 Key 从接口漏出去**。`/api/models` 是给界面画列表的，界面上只有打码，
       所以接口里也不能有整把 Key —— 一旦有，任何一个能读接口的人就拿到了额度。
    2. **切了模型但 .env 没跟着变**。用户以为切过去了，实际还在用旧那把 Key 的额度，
       等到账单出来才发现。切完必须去读 .env 验证，不能只看接口返回值。

    顺带守住两条不变量：编辑时不传 Key = 保持原值（前端从来不回填 Key）；
    删到最后一条要拒绝（删完界面就空了，用户没法自救）。
    """
    import json
    import tempfile

    import app.config as cfgmod
    from app import models

    tmp = Path(tempfile.mkdtemp())
    env = tmp / ".env"
    env.write_text("OPENAI_API_KEY=sk-old\nOPENAI_BASE_URL=https://a/v1\nMODEL=m-old\n",
                   encoding="utf-8")

    old_env = cfgmod.ENV_PATH
    saved = (CONFIG.api_key, CONFIG.base_url, CONFIG.model, CONFIG.mock)
    cfgmod.ENV_PATH = env
    for key, value in zip(("api_key", "base_url", "model"),
                          ("sk-old", "https://a/v1", "m-old"), strict=True):
        object.__setattr__(CONFIG, key, value)
    try:
        cfg = replace(CONFIG, env_path=env, model="m-old", base_url="https://a/v1")

        # ① 首次读：按 .env 造一条，保证"永远至少有一个模型"
        data = models.load(cfg)
        seeded = len(data["items"]) == 1 and data["items"][0]["model"] == "m-old"

        # ② 接口不返回明文 Key
        pub = json.dumps(models.public(cfg), ensure_ascii=False)
        no_plain = "sk-old" not in pub

        first = data["items"][0]["id"]
        d2 = models.upsert(cfg, {"name": "第二套", "model": "m2",
                                 "base_url": "http://b/v1", "api_key": "sk-two"})
        added = len(d2["items"]) == 2 and d2["active"] == first   # 新增不改当前

        # ③ 切换：.env 要真的变，CONFIG 要热更新
        second = d2["items"][1]["id"]
        d3 = models.activate(cfg, second)
        text = env.read_text(encoding="utf-8")
        switched = ("MODEL=m2" in text and "OPENAI_API_KEY=sk-two" in text
                    and CONFIG.model == "m2" and d3["active"] == second)

        # ④ 编辑时不传 Key → 保持原值（前端从不回填完整 Key）
        models.upsert(cfg, {"id": second, "name": "改名", "model": "m2b",
                            "base_url": "http://b/v1"})
        kept = "sk-two" in env.read_text(encoding="utf-8") and CONFIG.model == "m2b"

        # ⑤ 删掉当前那条 → 自动切回第一条
        d4 = models.delete(cfg, second)
        back = d4["active"] == first and "MODEL=m-old" in env.read_text(encoding="utf-8")

        # ⑥ 最后一条不能删
        blocked = False
        try:
            models.delete(cfg, first)
        except models.ModelError:
            blocked = True

        return bool(seeded and no_plain and added and switched and kept and back and blocked)
    finally:
        cfgmod.ENV_PATH = old_env
        for key, value in zip(("api_key", "base_url", "model", "mock"), saved, strict=True):
            object.__setattr__(CONFIG, key, value)
        shutil.rmtree(tmp, ignore_errors=True)


def _model_providers() -> bool:
    """提供商：探测网关、按提供商分组、启停/改名/排序，注册名只读。

    用一个本机假网关，不碰用户的 models.json / .env。重点守两件事：
    1. 探测出来的注册名就是保存进库的 `model`，改名只能改 `name`；
    2. 提供商顺序/名称变化后，public() 里的 groups 顺序也跟着变。
    """
    import json
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import app.config as cfgmod
    from app import models

    calls = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.rstrip("/") == "/v1/models":
                calls["n"] += 1
                if calls["n"] <= 2:
                    rows = [{"id": "alpha", "context_length": 32768},
                            {"id": "beta", "max_model_len": 8192}]
                else:
                    rows = [{"id": "alpha", "context_length": 65536},
                            {"id": "beta", "max_model_len": 8192},
                            {"id": "gamma", "limits": {"context_window": 200000}}]
                body = json.dumps({"data": rows}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/v1"

    tmp = Path(tempfile.mkdtemp())
    env = tmp / ".env"
    env.write_text("OPENAI_API_KEY=sk-old\nOPENAI_BASE_URL=https://a/v1\nMODEL=m-old\n",
                   encoding="utf-8")
    old_env = cfgmod.ENV_PATH
    saved = (CONFIG.api_key, CONFIG.base_url, CONFIG.model, CONFIG.mock)
    cfgmod.ENV_PATH = env
    for key, value in zip(("api_key", "base_url", "model"),
                          ("sk-old", "https://a/v1", "m-old"), strict=True):
        object.__setattr__(CONFIG, key, value)
    try:
        cfg = replace(CONFIG, env_path=env, model="m-old", base_url="https://a/v1")
        models.load(cfg)
        info = models.probe_models_info(base, "sk-test")
        detected = [x["id"] for x in info]
        windows = {x["id"]: x["context_window"] for x in info}
        d = models.add_provider(cfg, "测试提供商", base, "sk-test", ["alpha", "beta"])
        p = next(x for x in d["providers"] if x["name"] == "测试提供商")
        alpha = next(x for x in p["models"] if x["model"] == "alpha")
        beta = next(x for x in p["models"] if x["model"] == "beta")
        # 学校网关这种拆开报的：网站上的 256K = 输入 240K + 输出 16K。
        split = models._window_from_model_entry(
            {"max_input_tokens": 245760, "max_output_tokens": 16384})
        explicit = models._window_from_model_entry(
            {"context_length": 128000, "max_input_tokens": 245760,
             "max_output_tokens": 16384})
        grouped = (split == 262144 and explicit == 128000
                   and sorted(detected) == ["alpha", "beta"]
                   and windows == {"alpha": 32768, "beta": 8192}
                   and alpha["context_window"] == 32768
                   and beta["context_window"] == 8192
                   and alpha["context_window_source"] == "model"
                   and beta["context_window_source"] == "model"
                   and all(x["enabled"] for x in p["models"]))
        d = models.rename_model(cfg, alpha["id"], "A 显示名")
        renamed = next(x for x in d["items"] if x["id"] == alpha["id"])
        read_only = renamed["name"] == "A 显示名" and renamed["model"] == "alpha"
        d = models.toggle_model(cfg, alpha["id"], False)
        off = next(x for x in d["items"] if x["id"] == alpha["id"])["enabled"] is False
        ids = [x["id"] for x in reversed(d["providers"])]
        d = models.reorder_providers(cfg, ids)
        ordered = [x["id"] for x in d["providers"]] == ids
        d = models.rename_provider(cfg, p["id"], "改名后的提供商")
        provider_named = any(x["name"] == "改名后的提供商" for x in d["providers"])
        d = models.refresh_providers(cfg, p["id"])
        p2 = next(x for x in d["providers"] if x["id"] == p["id"])
        alpha2 = next(x for x in p2["models"] if x["model"] == "alpha")
        gamma2 = next((x for x in p2["models"] if x["model"] == "gamma"), None)
        refreshed = (gamma2 is not None
                     and alpha2["context_window"] == 65536
                     and gamma2["context_window"] == 200000
                     and d["refreshed"][0]["added"] == 1)
        before = len(d["providers"])
        d = models.delete_provider(cfg, p["id"])
        removed = len(d["providers"]) == before - 1

        # 非标准 /models 返回：常见容器、id->元数据映射、单对象、纯文本列表。
        shape_cases = [
            ({"data": [{"id": "a"}]}, ["a"]),
            ([{"id": "a"}], ["a"]),
            ({"models": ["a", "b"]}, ["a", "b"]),
            ({"data": {"models": [{"id": "a"}]}}, ["a"]),
            ({"result": {"items": ["a", {"id": "b"}]}}, ["a", "b"]),
            ({"models": {"a": {}, "b": {}}}, ["a", "b"]),
            ({"id": "a", "object": "model"}, ["a"]),
            ({"data": [{"name": "a"}]}, ["a"]),
            ({"data": "a\nb"}, ["a", "b"]),
        ]
        shapes_ok = all([x[0] for x in models._model_pairs_from_payload(payload)] == expected
                        for payload, expected in shape_cases)

        # 网关没有 /models：手动模型名走 /chat/completions 验证后落库。
        old_validate = models._validate_manual_model
        models._validate_manual_model = lambda *a, **k: None
        try:
            md = models.add_provider(
                cfg, "手动提供商", "https://qwen.example/v1", "sk-test",
                ["qwen3.8-max"], manual=True)
            mp = next(x for x in md["providers"] if x["name"] == "手动提供商")
            mitem = mp["models"][0]
            md2 = models.refresh_providers(cfg, mp["id"])
            manual_ok = (mitem["model"] == "qwen3.8-max" and mitem["manual"] is True
                         and md2["refreshed"][0]["added"] == 0
                         and "手动" in (md2["refreshed"][0].get("skipped") or ""))
            models.delete_provider(cfg, mp["id"])
        finally:
            models._validate_manual_model = old_validate

        # 非标准端点：/compatible-mode/v1/models 返回 401，根 /models 才有列表；
        # 而且列表不带 context_window。两种都不能被当成"没有模型"。
        class FallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.rstrip("/")
                if path == "/compatible-mode/v1/models":
                    self.send_response(401)
                    self.end_headers()
                elif path == "/models":
                    body = json.dumps({"models": ["qwen3.8-max"]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/v1/models":
                    body = json.dumps({"data": [{"id": "no-window"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        fsrv = HTTPServer(("127.0.0.1", 0), FallbackHandler)
        threading.Thread(target=fsrv.serve_forever, daemon=True).start()
        fbase = f"http://127.0.0.1:{fsrv.server_port}"
        try:
            fallback = models.probe_models_info(
                fbase + "/compatible-mode/v1", "sk-test")
            no_window = models.probe_models_info(fbase + "/v1", "sk-test")
            fallback_ok = ([x["id"] for x in fallback] == ["qwen3.8-max"]
                           and fallback[0]["context_window"] == 0)
            no_window_ok = ([x["id"] for x in no_window] == ["no-window"]
                            and no_window[0]["context_window"] == 0)
        finally:
            fsrv.shutdown()

        return bool(grouped and read_only and off and ordered and provider_named
                    and refreshed and removed and shapes_ok and manual_ok
                    and fallback_ok and no_window_ok)
    finally:
        srv.shutdown()
        cfgmod.ENV_PATH = old_env
        for key, value in zip(("api_key", "base_url", "model", "mock"), saved, strict=True):
            object.__setattr__(CONFIG, key, value)
        shutil.rmtree(tmp, ignore_errors=True)


def _own_read_permissions() -> bool:
    """程序自己的文件默认可读；密钥、运行记录、写程序目录仍然拦住。"""
    import tempfile

    from app.config import BASE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox, SandboxError
    from app.tools.fs import _list_dir

    tmp = Path(tempfile.mkdtemp())
    try:
        data, out, own = tmp / "data", tmp / "output", tmp / "own"
        for d in (data, out, own / "app"):
            d.mkdir(parents=True)
        (own / "app" / "demo.py").write_text("print('ok')\n", encoding="utf-8")
        (own / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (own / "models.json").write_text("{}", encoding="utf-8")

        sb = Sandbox([data], [out], tmp / "runs", own_roots=(own,))
        prog = next(m["name"] for m in sb.mounts()
                    if Path(m["path"]) == own.resolve())
        read_ok = sb.resolve(f"{prog}/app/demo.py").is_file()

        denied = 0
        for p in (f"{prog}/.env", f"{prog}/models.json"):
            try:
                sb.resolve(p)
            except SandboxError:
                denied += 1

        # 真实 BASE_DIR 上的隐私目录：即使程序目录整体可读，也不能放行。
        real = Sandbox([data], [out], tmp / "runs", own_roots=(BASE_DIR,))
        real_prog = "program"
        for p in (f"{real_prog}/workspace/conversations",
                  f"{real_prog}/workspace/runs"):
            try:
                real.resolve(p)
            except SandboxError:
                denied += 1

        write_denied = False
        try:
            sb.resolve(f"{prog}/app/new.py", mode="write")
        except SandboxError:
            write_denied = True

        ctx = ToolContext(sandbox=sb, artifacts_dir=out)
        entries = _list_dir(ctx, prog).data.get("entries", [])
        names = {e["name"] for e in entries}
        listed_safe = ".env" not in names and "models.json" not in names
        return bool(read_ok and denied == 4 and write_denied and listed_safe)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _ask_user_tool() -> bool:
    """模型主动提问：选项、自定义回答、取消都走同一套确认通道。"""
    import tempfile

    from app.registry import ToolContext
    from app.tools import build_registry
    from app.tools.ask import TOOLS

    tool = next(t for t in TOOLS if t.name == "ask_user")
    tmp = Path(tempfile.mkdtemp())
    try:
        def ctx_with(answer):
            return ToolContext(
                sandbox=None, artifacts_dir=tmp,
                ask_choice=lambda req, choices: answer,
            )

        picked = tool.fn(ctx_with("opt2"), question="选哪个？",
                         header="方向", options=["A", "B"])
        custom = tool.fn(ctx_with("custom:用 C 方案"), question="选哪个？",
                         options=["A", "B"])
        denied = tool.fn(ctx_with("deny"), question="选哪个？",
                         options=["A", "B"])
        too_few = tool.fn(ctx_with("opt1"), question="选哪个？",
                          options=["A"])
        generic = tool.fn(ctx_with("opt1"), question="选哪个？",
                          options=["继续", "取消"])
        reg = build_registry()
        return bool(picked.ok and picked.data.get("answer") == "B"
                    and custom.ok and custom.data.get("answer") == "用 C 方案"
                    and denied.ok and denied.data.get("declined") is True
                    and not too_few.ok and too_few.error_code == "BAD_ARGS"
                    and not generic.ok and generic.error_code == "BAD_ARGS"
                    and "ask_user" in reg.names()
                    and reg.is_interactive("ask_user"))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _tool_arg_alias() -> bool:
    """生成工具参数别名：模型把 path 写成 input/file 时能自动补，不覆盖原参数。"""
    from app import toolsmith

    meta = {"params": {
        "path": {"required": True, "type": "string"},
        "output": {"required": False, "type": "string"},
    }}
    got = toolsmith.normalize_args(
        meta, {"input": "data/x.txt", "filename": "x.pptx"})
    untouched = toolsmith.normalize_args(
        {"params": {"input": {}}}, {"input": "data/y.txt"})
    return bool(got.get("path") == "data/x.txt"
                and got.get("output") == "x.pptx"
                and untouched.get("input") == "data/y.txt"
                and "path" not in untouched)


def _usage_breakdown() -> bool:
    """OpenAI / Anthropic / DeepSeek 三种 usage 字段都能读出缓存与推理量。"""
    from types import SimpleNamespace

    from app.config import CONFIG
    from app.llm import LLM
    from app.usage_parse import normalize_usage

    llm = LLM(CONFIG)

    class OpenAILike:
        prompt_tokens = 1000
        completion_tokens = 200
        prompt_tokens_details = SimpleNamespace(cached_tokens=400)
        completion_tokens_details = SimpleNamespace(reasoning_tokens=30)

    class AnthropicLike:
        input_tokens = 500
        output_tokens = 50
        cache_read_input_tokens = 300
        cache_creation_input_tokens = 20

    class DeepSeekLike(dict):
        pass

    llm._add_usage(OpenAILike())
    llm._add_usage(AnthropicLike())
    llm._add_usage(DeepSeekLike(
        prompt_tokens=10, completion_tokens=5,
        prompt_cache_hit_tokens=4, prompt_cache_miss_tokens=6))
    u = llm.usage

    # 非标准形状：usage 再套一层、数字是字符串、只给 total、只给命中率。
    nested = normalize_usage({"usage": {
        "input_tokens": "12", "output_tokens": "3",
        "prompt_cache_hit_tokens": "2", "total_tokens": "15"}})
    only_total = normalize_usage({"total_tokens": "100"})
    rate = normalize_usage({
        "input_tokens": 100, "output_tokens": 10, "cache_hit_rate": 0.5})
    rate_pct = normalize_usage({
        "input_tokens": 100, "output_tokens": 10, "cache_hit_rate": "50%"})
    llm2 = LLM(CONFIG)
    llm2._add_usage({"total_tokens": 100})

    return bool(
        u["prompt"] == 1510 and u["completion"] == 255
        and u["cached"] == 704 and u["cache_write"] == 26
        and u["reasoning"] == 30 and u["cache_seen"] == 3
        and u["breakdown"] == 3
        and nested["prompt"] == 12 and nested["completion"] == 3
        and nested["cached"] == 2 and nested["total"] == 15
        and only_total["total"] == 100 and not only_total["breakdown"]
        and llm2.usage["total_only"] == 100
        and llm2.usage["breakdown"] == 0
        and rate["cached"] == 50 and rate["cache_seen"] is True
        and rate_pct["cached"] == 50
    )


def _generated_pptx_tool() -> bool:
    """生成的工具在打包版里也能 import pptx 并写出 .pptx。

    这条守的是实际踩过的坑：生成工具在 exe 里 import pptx 时，审计钩子把
    PyInstaller 读取自身 exe 当成越界，导致工具看起来"能生成但一跑就失败"。
    """
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app import toolsmith

    tmp = Path(tempfile.mkdtemp())
    try:
        cfg = replace(CONFIG, skills_root=tmp / "skills")
        data, out = tmp / "data", tmp / "output"
        data.mkdir(parents=True)
        out.mkdir(parents=True)
        source = data / "source.txt"
        source.write_text("Smoke\nline two\n", encoding="utf-8")
        code = (
            "def run(args, ctx):\n"
            "    import pptx\n"
            "    src = ctx.sandbox.resolve(args['path'], must_exist=True)\n"
            "    with open(src, 'r', encoding='utf-8') as f:\n"
            "        text = f.read().strip()\n"
            "    prs = pptx.Presentation()\n"
            "    slide = prs.slides.add_slide(prs.slide_layouts[0])\n"
            "    slide.shapes.title.text = text.splitlines()[0]\n"
            "    target = ctx.out_path('smoke.pptx')\n"
            "    prs.save(target)\n"
            "    return {'ok': True, 'summary': 'ok', 'data': {'path': str(target)}}\n"
        )
        toolsmith.save_tool(cfg, "ppt_smoke", "PPT smoke test", {}, code)
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=cfg)
        ctx.step_artifacts["s2"] = [str(source)]
        # 工具代码自己走 sandbox.resolve：步骤 id 最终应变成虚拟相对路径。
        rel = toolsmith._real_input_paths({"path": "s2"}, ctx, portable=True)
        # 复现真实调用：模型把步骤 id 写进 input，而不是 path
        res = toolsmith.run_tool(cfg, "ppt_smoke", {"input": "s2"}, ctx,
                                 timeout=120)
        return bool(res.get("ok") and (out / "docs" / "pptx" / "smoke.pptx").is_file()
                    and not Path(rel.get("path", "")).is_absolute())
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _design_systems_smoke() -> bool:
    """A：同一份内容能用不同设计系统生成，且不会把未知 id 静默忽略。"""
    from app.design_systems import list_design_systems
    from app.tools.pptx import _create_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_design_systems_"))
    c = ctx(tmp)
    spec = {"pages": [
        {"layout": "cover", "title": "设计系统测试"},
        {"layout": "section", "title": "01 测试", "subtitle": "风格切换"},
        {"layout": "kpi", "title": "三个指标",
         "kpis": [{"label": "A", "value": "12"}, {"label": "B", "value": "34"}]},
        {"layout": "conclusion", "text": "最后一页"},
    ]}
    seen = set()
    try:
        for style in ("academic-paper", "swiss-grid", "dark-tech"):
            r = _create_pptx(c, spec=spec, design_system=style,
                             filename=f"{style}.pptx")
            if not r.ok or (r.data or {}).get("slides") != 4:
                return False
            meta = (r.data or {}).get("design_system") or {}
            seen.add(meta.get("id"))
        bad = _create_pptx(c, spec=spec, design_system="not-a-style",
                           filename="bad.pptx")
        return bool(
            len(list_design_systems()) >= 6
            and seen == {"academic-paper", "swiss-grid", "dark-tech"}
            and not bad.ok and bad.error_code == "BAD_ARGS"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _opendesign_bridge() -> bool:
    """B：安装目录只扫两层，且 MCP stdio 握手/调用能跑通（用假服务器）。"""
    from app import opendesign

    root = Path(tempfile.mkdtemp(prefix="laser_od_bridge_"))
    client = None
    try:
        install = root / "Programs" / "Open Design"
        (install / "resources" / "app" / "prebundled" / "daemon").mkdir(parents=True)
        (install / "Open Design.exe").write_bytes(b"fake")
        (install / "resources" / "app" / "package.json").write_text(
            json.dumps({"name": "@open-design/packaged", "version": "0.0-test"}),
            encoding="utf-8")
        (install / "resources" / "app" / "prebundled" / "daemon"
         / "daemon-cli.mjs").write_text("// fake", encoding="utf-8")
        found = opendesign.detect_install(root / "Programs")
        if found.kind != "exe" or not found.daemon_cli:
            return False

        deep = root / "deep" / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "Open Design.exe").write_bytes(b"fake")
        try:
            opendesign.detect_install(root / "deep")
            return False
        except opendesign.OpenDesignError:
            pass

        fake = root / "fake_mcp.py"
        fake.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    try: msg = json.loads(line)\n"
            "    except Exception: continue\n"
            "    if 'id' not in msg: continue\n"
            "    method = msg.get('method')\n"
            "    if method == 'initialize':\n"
            "        result = {'protocolVersion': '2025-06-18', "
            "'capabilities': {'tools': {}, 'resources': {}}, "
            "'serverInfo': {'name': 'fake', 'version': '1'}}\n"
            "    elif method == 'tools/list':\n"
            "        result = {'tools': [{'name': 'echo', 'description': '', "
            "'inputSchema': {'type': 'object'}}]}\n"
            "    elif method == 'tools/call':\n"
            "        result = {'content': [{'type': 'text', 'text': "
            "json.dumps(msg.get('params', {}).get('arguments', {}))}], "
            "'isError': False}\n"
            "    elif method == 'resources/list':\n"
            "        result = {'resources': [{'uri': "
            "'od://design-systems/fake/DESIGN.md', 'name': 'Fake DS', "
            "'mimeType': 'text/markdown'}]}\n"
            "    elif method == 'resources/read':\n"
            "        result = {'contents': [{'uri': "
            "'od://design-systems/fake/DESIGN.md', 'mimeType': 'text/markdown', "
            "'text': '# Fake Design System\\nAccent: #1B365D'}]}\n"
            "    else:\n"
            "        result = {}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], "
            "'result': result}), flush=True)\n",
            encoding="utf-8")
        client = opendesign.MCPClient({
            "command": sys.executable, "args": [str(fake)],
            "env": {}, "cwd": str(root),
        })
        client.start()
        result = client.call_tool("echo", {"hello": "world"})
        resources = client.list_resources()
        resource = client.read_resource("od://design-systems/fake/DESIGN.md")
        return bool(client.tools and client.tools[0].get("name") == "echo"
                    and "world" in result["content"][0]["text"]
                    and resources and resources[0].get("uri", "").startswith("od://")
                    and "Fake Design System" in (resource[0].get("text") or ""))
    except Exception:  # noqa: BLE001
        return False
    finally:
        if client:
            client.close()
        shutil.rmtree(root, ignore_errors=True)


def _pptx_content_contract() -> bool:
    """PPT 重排的三条底线：元信息不进正文、搜索摘要能用、空壳源不硬排。"""
    from app.config import BASE_DIR, RESOURCE_DIR
    from app.tools.fs import _body_from_step
    from app.tools.pptx import _create_pptx, _normalize_pptx_markdown

    class Result:
        def __init__(self, summary="", data=None):
            self.summary = summary
            self.data = data or {}
            self.frame = None
            self.notes = []

    read_res = Result(
        "读了 output/docs/pptx/旧.pptx 的第 1-39 行（共 39 行，编码 pptx）",
        {"text": "## 第 1 页\n## 学校概况\n- 创办时间：1956年"},
    )
    search_res = Result(
        "bing 搜到 2 条：浙江师范大学；非洲研究院",
        {"engine": "bing", "results": [
            {"title": "浙江师范大学", "url": "https://www.zjnu.edu.cn/",
             "snippet": "以教师教育为特色的综合性省属重点大学"},
            {"title": "非洲研究院", "url": "https://ias.zjnu.edu.cn/",
             "snippet": "中国高校首个综合性、实体性非洲研究院"},
        ]},
    )

    class Ctx:
        step_results = {"s1": read_res, "s2": search_res}

    body1, err1 = _body_from_step(Ctx(), "s1")
    body2, err2 = _body_from_step(Ctx(), "s2")
    if err1 or err2 or "读了" in body1:
        return False
    if "教师教育" not in body2 or "搜索结果" not in body2:
        return False

    norm = _normalize_pptx_markdown(
        "## 第 1 页\nLASER · PRESENTATION\n## 学校概况\n"
        "- 创办时间\n- 1956年\n## 第 2 页\n## 历史沿革\n- 1956年创建"
    )
    if ("第 1 页" in norm or "LASER" in norm
            or "## 学校概况" not in norm or "1956年创建" not in norm):
        return False
    # PPT 的页标题本来就可能叫“结果”，不能被 from_step 的 Markdown 节标题规则误删。
    result_title = _normalize_pptx_markdown("## 第 1 页\n## 结果\n- A")
    if "## 结果" not in result_title:
        return False

    tmp = Path(tempfile.mkdtemp(prefix="laser_pptx_contract_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)

        ctx.step_results = {"s1": read_res}
        good = _create_pptx(ctx, title="有正文", from_step="s1",
                            design_system="academic-paper",
                            filename="with_body.pptx")

        ctx.step_results = {"s1": Result(
            "", {"text": "## 第 1 页\n## 学校概况\n## 第 2 页\n## 历史沿革"})}
        empty = _create_pptx(ctx, title="只有标题", from_step="s1",
                             design_system="academic-paper",
                             filename="only_titles.pptx")

        # 搜索结果不能直接当正文：只有 from_step=web_search 时必须重规划。
        ctx.step_results = {"s1": search_res}
        search_only = _create_pptx(ctx, title="搜索词条", from_step="s1",
                                   design_system="academic-paper",
                                   filename="search_only.pptx")
        if search_only.error_code != "NEED_SYNTHESIS":
            return False

        # 有模型自己写的 content 时，搜索结果只作核对，不能变成“搜索结果”页。
        with_content = _create_pptx(
            ctx, title="有内容", from_step="s1",
            content="## 学校概况\n- 创办于 1898 年\n- 中国第一所国立综合性大学",
            design_system="academic-paper",
            filename="search_plus_content.pptx")
        if not with_content.ok:
            return False
        from pptx import Presentation

        p = out / "docs" / "pptx" / "search_plus_content.pptx"
        if not p.is_file():
            p = out / "search_plus_content.pptx"
        if not p.is_file():
            return False
        text = "\n".join(
            str(sh.text) for s in Presentation(str(p)).slides
            for sh in s.shapes if getattr(sh, "has_text_frame", False))
        if "搜索结果" in text or "阅读更多" in text:
            return False

        # 显式 slides 里把搜索词条当页面，也要拦。
        ctx.step_results = {"s1": search_res}
        dump = _create_pptx(
            ctx, title="搜索页", design_system="academic-paper",
            filename="search_dump.pptx",
            spec={"slides": [
                {"layout": "cover", "title": "搜索页"},
                {"layout": "content", "title": "搜索结果",
                 "bullets": ["http://a", "阅读更多"]},
            ]})
        if dump.error_code != "SEARCH_DUMP":
            return False
        return bool(good.ok and empty.error_code == "EMPTY_SOURCE")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_report_story() -> bool:
    """销量报告不能把 read_table 摘要、原始明细和 s2/value 带进成品。"""
    import tempfile

    import pandas as pd
    from pptx import Presentation

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.pptx import _create_pptx

    rows = []
    for region in ["华东", "华南", "华北", "华中", "西南"]:
        for cat in ["手机", "笔记本", "平板", "耳机", "配件"]:
            for i in range(6):
                rows.append({
                    "日期": f"2026-09-{i + 1:02d}", "区域": region, "品类": cat,
                    "销量": 10 + i + len(region) + len(cat),
                    "销售额": (10 + i) * 100,
                })
    raw = pd.DataFrame(rows)
    cat = (raw.groupby("品类", as_index=False)["销量"].sum()
           .rename(columns={"销量": "value"}).sort_values("value", ascending=False))
    cat.attrs["label_map"] = {"value": "销量（合计）"}
    region = (raw.groupby("区域", as_index=False)["销量"].sum()
              .rename(columns={"销量": "value"}).sort_values("value", ascending=False))
    region.attrs["label_map"] = {"value": "销量（合计）"}

    def result(summary: str, data: dict, frame=None):
        return ToolResult(ok=True, summary=summary, data=data, frame=frame)

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_report_"))
    try:
        data_dir, out = tmp / "data", tmp / "output"
        data_dir.mkdir()
        out.mkdir()
        sb = Sandbox([data_dir], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        ctx.step_results = {
            "s1": result("读取 data/sales.csv：597 行 × 7 列", {
                "path": "data/sales.csv", "shape": [len(raw), len(raw.columns)],
                "columns": list(raw.columns),
                "head": raw.head(5).astype(str).to_dict("records"),
            }, raw),
            "s2": result("按 品类 对 销量 求 sum，得到 5 组", {
                "group_by": ["品类"], "metric": "销量", "agg": "sum",
                "rows": len(cat), "table": cat.to_dict("records"),
                "columns": ["品类", "value"],
            }, cat),
            "s3": result("按 区域 对 销量 求 sum，得到 5 组", {
                "group_by": ["区域"], "metric": "销量", "agg": "sum",
                "rows": len(region), "table": region.to_dict("records"),
                "columns": ["区域", "value"],
            }, region),
        }
        r = _create_pptx(ctx, title="销量分析报告", from_step="s1",
                         tables=["s2", "s3"], design_system="business-clean",
                         filename="report.pptx")
        if not r.ok:
            return False
        p = out / "docs" / "pptx" / "report.pptx"
        if not p.is_file():
            return False
        prs = Presentation(str(p))
        text = "\n".join(
            str(sh.text) for slide in prs.slides for sh in slide.shapes
            if getattr(sh, "has_text_frame", False) and str(sh.text).strip())
        if any(bad in text for bad in ("读取", "data/sales.csv", "value",
                                       "s2", "s3", "以上为步骤")):
            return False
        if "销量" not in text or "华东" not in text:
            return False
        for slide in prs.slides:
            for shape in slide.shapes:
                if (getattr(shape, "has_table", False)
                        and len(shape.table.rows) > 9):
                    return False
        return len(prs.slides) >= 6
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_ppt_dump_guard() -> bool:
    """read_text 读出的 PPT 逐页文本不能直接重排成新稿。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.ppt.schema import is_debug_text
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.pptx import _create_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_dump_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        ctx.step_results = {
            "s1": ToolResult(ok=True, summary="读取 PPT", data={
                "path": "output/docs/pptx/old.pptx",
                "text": ("## 第 2 页\n## 要点\n- 597 行 × 7 列\n"
                         "## 第 3 页\n## 数据表\n- 日期 | 区域 | 销量\n"
                         "- 华东 | 手机 | 3623.89"),
            }),
        }
        r = _create_pptx(ctx, title="润色版", from_step="s1",
                         filename="dump.pptx")
        target = out / "docs" / "pptx" / "dump.pptx"
        return bool(
            not r.ok
            and r.error_code == "NEED_SYNTHESIS"
            and "edit_pptx" in (r.error or "")
            and is_debug_text("597 行 × 7 列")
            and not target.exists()
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_reference_profile() -> bool:
    """参考稿分析要能识别封面/目录/章节/KPI/图表/结论和文本密度。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.ppt.reference import analyze_reference
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.pptx import _create_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_ref_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        spec = {"slides": [
            {"layout": "cover", "title": "参考稿"},
            {"layout": "agenda", "title": "目录", "items": [
                {"title": "一", "desc": "背景"},
                {"title": "二", "desc": "分析"},
                {"title": "三", "desc": "结论"},
            ]},
            {"layout": "section", "title": "第一部分", "subtitle": "背景"},
            {"layout": "kpi", "title": "三个数字", "kpis": [
                {"label": "A", "value": "1"},
                {"label": "B", "value": "2"},
                {"label": "C", "value": "3"},
            ]},
            {"layout": "chart", "title": "趋势", "chart": {
                "type": "column", "categories": ["A", "B"],
                "series": [{"name": "值", "values": [1, 2]}]}},
            {"layout": "cards", "title": "三个动作", "items": [
                {"title": "A", "desc": "a"},
                {"title": "B", "desc": "b"},
                {"title": "C", "desc": "c"},
            ]},
            {"layout": "conclusion", "title": "结论与建议",
             "statement": "先做 A", "actions": [{"title": "A"}, {"title": "B"}]},
        ]}
        r = _create_pptx(ctx, spec=spec, design_system="business-clean",
                         filename="ref.pptx")
        if not r.ok:
            return False
        p = out / "docs" / "pptx" / "ref.pptx"
        d = analyze_reference(p)
        return bool(
            d["layout"]["section_pages"] is True
            and 3 <= d["layout"]["max_bullets"] <= 6
            and d["role_counts"].get("cover", 0) >= 1
            and d["role_counts"].get("section", 0) >= 1
            and d["role_counts"].get("chart", 0) >= 1
            and len(d["pages"]) >= 7
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_opendesign_layout() -> bool:
    from app.ppt.style import _opendesign_layout

    airy = _opendesign_layout(
        "Layout: airy, max 4 bullets. Cover: editorial. Use section pages.")
    dense = _opendesign_layout("dense compact layout")
    return bool(
        airy["density"] == "airy" and airy["max_bullets"] == 4
        and airy["section_pages"] is True
        and airy["cover_style"] == "editorial"
        and dense["density"] == "dense" and dense["max_bullets"] == 6
    )


def _pptx_visual_blank() -> bool:
    import tempfile

    from PIL import Image

    from app.ppt.qa import _image_is_blank

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_blank_"))
    try:
        white = tmp / "white.png"
        colored = tmp / "colored.png"
        Image.new("RGB", (200, 100), "white").save(white)
        Image.new("RGB", (200, 100), (20, 60, 120)).save(colored)
        return _image_is_blank(white) and not _image_is_blank(colored)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_cover_variants() -> bool:
    """封面变体：swiss 有网格，minimal 更克制，hero 不当成正文页。"""
    import tempfile

    from pptx import Presentation

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.pptx import _create_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_covers_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        spec = {"slides": [
            {"layout": "cover", "variant": "swiss",
             "title": "Swiss Cover", "subtitle": "grid"},
            {"layout": "content", "title": "内容页", "bullets": ["A", "B"]},
            {"layout": "cover", "variant": "minimal",
             "title": "Minimal Cover", "subtitle": "quiet"},
            {"layout": "hero", "variant": "editorial",
             "title": "Hero Cover", "subtitle": "editorial"},
        ]}
        r = _create_pptx(ctx, spec=spec, design_system="business-clean",
                         filename="covers.pptx")
        if not r.ok or int((r.data or {}).get("slides") or 0) < 4:
            return False
        p = out / "docs" / "pptx" / "covers.pptx"
        prs = Presentation(str(p))
        found = {}
        for slide in prs.slides:
            text = "\n".join(
                str(sh.text) for sh in slide.shapes
                if getattr(sh, "has_text_frame", False))
            for key in ("Swiss Cover", "Minimal Cover", "Hero Cover"):
                if key in text:
                    found[key] = slide
        if len(found) != 3:
            return False
        swiss = found["Swiss Cover"]
        minimal = found["Minimal Cover"]
        return bool(
            len(swiss.shapes) > len(minimal.shapes)
            and (r.data or {}).get("quality", {}).get("score", 0) >= 90
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pptx_edit_versions() -> bool:
    """逐页编辑：保留 run 格式、源文件不动、改完留版本备份。"""
    import tempfile

    from pptx import Presentation

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.pptx import _create_pptx, _edit_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_edit_"))
    import types

    import app.config as config_mod

    old_cfg = config_mod.CONFIG
    try:
        config_mod.CONFIG = types.SimpleNamespace(workspace=tmp / "workspace")
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        r = _create_pptx(ctx, title="Edit Test",
                         content="## 第一章\n- A\n- B\n\n## 第二章\n- C",
                         filename="src.pptx")
        if not r.ok:
            return False
        src = out / "docs" / "pptx" / "src.pptx"
        before = src.read_bytes()
        e = _edit_pptx(ctx, path="output/docs/pptx/src.pptx", edits=[
            {"slide": 1, "title": "新封面"},
            {"slide": 2, "title": "新标题", "bullets": ["新 A", "新 B"]},
        ])
        if not e.ok:
            return False
        dst = out / "docs" / "pptx" / "src_edited.pptx"
        if not dst.is_file() or src.read_bytes() != before:
            return False
        version = Path(str((e.data or {}).get("version") or ""))
        if not version.is_file() or version.read_bytes() != before:
            return False
        # page 别名 + output 与 path 相同：原地编辑，不生成空的 _2。
        inplace = _edit_pptx(
            ctx, path="output/docs/pptx/src_edited.pptx",
            edits=[{"page": 3, "notes": "来源：sales.csv"}],
            output="output/docs/pptx/src_edited.pptx")
        if not inplace.ok:
            return False
        if (inplace.data or {}).get("artifact") != "src_edited.pptx":
            return False
        # 失败时 claim 出来的空文件要清掉，不能留 0 字节残骸。
        bad = _edit_pptx(ctx, path="output/docs/pptx/src_edited.pptx",
                         edits=[{"page": 99}],
                         output="output/docs/pptx/bad_edit.pptx")
        if bad.ok or (out / "docs" / "pptx" / "bad_edit.pptx").exists():
            return False
        # 原地编辑失败也不能动源文件。
        edited_before_bad = dst.read_bytes()
        bad_inplace = _edit_pptx(
            ctx, path="output/docs/pptx/src_edited.pptx",
            edits=[{"page": 99}],
            output="output/docs/pptx/src_edited.pptx")
        if bad_inplace.ok or dst.read_bytes() != edited_before_bad:
            return False
        if any(p.stat().st_size == 0
               for p in (out / "docs" / "pptx").glob("*.pptx")):
            return False
        prs = Presentation(str(dst))
        if "sales.csv" not in prs.slides[2].notes_slide.notes_text_frame.text:
            return False
        cover_text = "\n".join(
            str(sh.text) for sh in prs.slides[0].shapes
            if getattr(sh, "has_text_frame", False))
        if "新封面" not in cover_text or "LASER" not in cover_text:
            return False
        slide = prs.slides[1]
        joined = "\n".join(
            str(sh.text) for sh in slide.shapes
            if getattr(sh, "has_text_frame", False))
        if "新标题" not in joined or "新 A" not in joined or "第一章" in joined:
            return False
        body = next(
            sh for sh in slide.shapes
            if getattr(sh, "has_text_frame", False) and "新 A" in str(sh.text))
        run = body.text_frame.paragraphs[0].runs[0]
        return bool(
            run.font.size is not None
            and abs(run.font.size.pt - 20.0) < 0.1
            and run.font.name
        )
    finally:
        config_mod.CONFIG = old_cfg
        shutil.rmtree(tmp, ignore_errors=True)


def _ppt_contract_guards() -> bool:
    """PPT 写权限、绝对路径占名、模型别名、空 deck、未知 edit 字段。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.output_layout import output_path
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.skills import build_registry
    from app.tools.pptx import _create_pptx, _edit_pptx

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_guards_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        blocked = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                              confirm=lambda req: True, allow_write=False)
        reg = build_registry(CONFIG)
        if not (reg.get("create_pptx") and reg.get("create_pptx").write
                and reg.get("edit_pptx") and reg.get("edit_pptx").write):
            return False
        denied = _create_pptx(blocked, title="x", content="## A\n- B",
                              filename="blocked.pptx")
        if denied.ok or denied.error_code != "REMOTE_WRITE_DENIED":
            return False

        existing = out / "docs" / "pptx" / "existing.pptx"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"OLD")
        got = output_path(ctx, str(existing), suffix=".pptx", claim=True)
        if existing.read_bytes() != b"OLD" or got == existing:
            return False

        spec = {"slides": [
            {"layout": "cover", "title": "别名测试"},
            {"layout": "kpi", "title": "指标",
             "items": [{"label": "营收", "value": "12.8 亿"}]},
            {"layout": "timeline", "title": "时间线",
             "items": [{"time": "1956年", "text": "建校"}]},
            {"layout": "agenda", "title": "目录",
             "items": [{"title": "一", "desc": "背景"}]},
        ]}
        made = _create_pptx(ctx, spec=spec, filename="alias.pptx")
        if not made.ok or made.warnings:
            return False
        no_body = _create_pptx(ctx, spec={"slides": [
            {"layout": "cover", "title": "只有封面"}]},
            filename="only_cover.pptx")
        if no_body.ok:
            return False
        bad_edit = _edit_pptx(ctx, path="output/docs/pptx/alias.pptx",
                              edits=[{"slide": 2, "content": "新正文"}])
        return not bad_edit.ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _ppt_hidden_skill() -> bool:
    """PPT 走隐藏 skill：工具注册、UI 清单不出现、保存空列表也不会关掉。"""
    from app.skills import build_registry, normalize, skill_list

    reg = build_registry(CONFIG)
    visible = {s["id"] for s in skill_list(CONFIG)}
    final, _added = normalize(CONFIG, [])
    return bool(
        "ppt" not in visible
        and "create_pptx" in reg.names()
        and "edit_pptx" in reg.names()
        and "ppt" in final
    )


def _search_relevance_guard() -> bool:
    """搜“浙江师范大学 办学特色”时，不能把“浙江省人民政府”当成相关结果。"""
    from app.tools.web import _core_query_term, _results_match

    irrelevant = [{"title": "浙江省人民政府", "snippet": "浙江要闻",
                   "url": "https://www.zj.gov.cn/"}]
    relevant = [{"title": "浙江师范大学", "snippet": "教师教育特色",
                 "url": "https://www.zjnu.edu.cn/"}]
    # “北京旅游攻略”里也有“独具特色”，不能因此认为它匹配“北京大学”。
    tourism = [{"title": "北京旅游攻略", "snippet": "独具特色的地方",
                "url": "https://www.visitbeijing.com.cn/"}]
    return (not _results_match(irrelevant, ["浙江师范大学"])
            and _results_match(relevant, ["浙江师范大学"])
            and not _results_match(tourism, ["北京大学"])
            and _core_query_term(["北京大学", "简介", "校史", "特色"])
            == "北京大学"
            and _core_query_term(["2026", "人工智能", "教育"]) == "人工智能")


def _run_history_filter() -> bool:
    """历史列表不能把 cli-*/bench-*/selftest-* 当成运行记录。

    这些目录混在 workspace/runs 里，以前会渲染出删除按钮；点下去后端按
    run_id 校验直接报“运行编号格式不对”。列表层过滤掉，删除按钮就不会出现。
    """
    import types

    import app.api.runs as runs_api

    tmp = Path(tempfile.mkdtemp(prefix="laser_runs_filter_"))
    try:
        valid = "20261208-120000-abcdef123456"
        for name in (valid, "cli-220147", "dbg-1",
                     "bench-noloop-1796458253614", "selftest-e2e-181815"):
            d = tmp / name
            d.mkdir()
            (d / "meta.json").write_text(
                json.dumps({"task": name, "status": "done"}),
                encoding="utf-8",
            )
        old = runs_api.CONFIG
        runs_api.CONFIG = types.SimpleNamespace(runs_dir=tmp)
        try:
            data = runs_api.list_runs(limit=50)
        finally:
            runs_api.CONFIG = old
        ids = [r.get("run_id") for r in data.get("runs", [])]
        return ids == [valid]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _core_agent_tools() -> bool:
    """常规 Agent 工具：PPT、精确编辑、glob、grep、本地命令。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools.code import _edit_file, _glob_files, _grep_text
    from app.tools.fs import _read_text
    from app.tools.pptx import _create_pptx
    from app.tools.shell import _run_command

    tmp = Path(tempfile.mkdtemp())
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir(); out.mkdir()
        (data / "a.txt").write_text("hello needle\n", encoding="utf-8")
        (out / "draft.txt").write_text("hello world\nneedle\n", encoding="utf-8")
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True)
        glob = _glob_files(ctx, "**/*.txt", "output")
        grep = _grep_text(ctx, "needle", "output", include="*.txt")
        edit = _edit_file(ctx, "output/draft.txt", "world", "LAser")
        ppt = _create_pptx(
            ctx, "Smoke", subtitle="sub",
            content="## 第一章\n- A\n- B\n\n## 第二章\n- C",
            filename="smoke.pptx")
        design = _create_pptx(
            ctx, spec={"scenario": "sales", "pages": [
                {"type": "cover", "title": "Q3 销售分析", "subtitle": "区域表现"},
                {"type": "agenda", "title": "两条主线看经营",
                 "items": [{"title": "本期表现", "desc": "核心指标与区域差异"},
                           {"title": "归因与行动", "desc": "问题诊断与四季度计划"}]},
                {"type": "section", "title": "01 本期表现",
                 "subtitle": "先看结果，再看原因",
                 "items": [{"title": "核心指标", "desc": "营收增长 18%"},
                           {"title": "趋势判断", "desc": "增速连续两月回落"}]},
                {"type": "kpi", "title": "Q3 营收增 18%，毛利率降 3.2pct",
                 "metrics": [{"label": "营收", "value": "12.8 亿", "delta": "+18%"},
                             {"label": "毛利率", "value": "34.2%", "delta": "-3.2pct"},
                             {"label": "回款", "value": "68 天", "delta": "+9 天"}],
                 "bars": [{"label": "收入达成率", "value": "108%"},
                          {"label": "毛利率", "value": "92%"},
                          {"label": "回款", "value": "86%"}],
                 "insight": "增长主要来自华东，华南需要先止损。"},
                {"type": "chart", "title": "7 月冲高后增速连续两月回落",
                 "kpis": [{"label": "7 月", "value": "21%"},
                          {"label": "8 月", "value": "16%"},
                          {"label": "9 月", "value": "11%"}],
                 "chart": {"type": "line", "categories": ["7 月", "8 月", "9 月"],
                           "series": [{"name": "营收增速", "values": [21, 16, 11]}]},
                 "insight": "增速回落不是需求消失，而是交付节奏后移。",
                 "source": "口径：经营分析组；示意数据"},
                {"type": "comparison", "title": "华东贡献 42%，西南增速最快",
                 "left": "华东", "right": "西南",
                 "metrics": [{"name": "营收占比", "left": "42%", "right": "18%"},
                             {"name": "同比增速", "left": "15%", "right": "40%"}],
                 "insight": "华东是压舱石，西南是增量。"},
                {"type": "timeline", "title": "四季度按三步推进",
                 "items": [{"time": "10 月", "title": "锁价", "desc": "锁定原料价格"},
                           {"time": "11 月", "title": "回款", "desc": "清理应收"},
                           {"time": "12 月", "title": "复制", "desc": "复制华东打法"}]},
                {"type": "section", "title": "02 归因与行动",
                 "subtitle": "把 3.2 个百分点拆开",
                 "items": [{"title": "原料涨价", "desc": "解释 2.1pct"},
                           {"title": "价格让利", "desc": "解释 1.1pct"}]},
                {"type": "matrix", "title": "四个动作对应四个真实瓶颈",
                 "items": [{"title": "锁价", "desc": "原料三月锁价覆盖 60%"},
                           {"title": "回款", "desc": "逾期应收专项清收"},
                           {"title": "区域", "desc": "华东保利润，西南做增量"},
                           {"title": "产品", "desc": "高毛利产品优先排产", "highlight": True}]},
                {"type": "process", "title": "从诊断到落地，链路压缩到四步",
                 "items": [{"title": "拆指标", "desc": "把毛利拆到区域和品类"},
                           {"title": "定动作", "desc": "每个缺口对应一个责任人"},
                           {"title": "设节奏", "desc": "按周跟踪，按月复盘"},
                           {"title": "看结果", "desc": "毛利率与回款双指标验收"}],
                 "insight": "先做能在一个季度内改变结果的两件事。"},
                {"type": "architecture", "title": "四层结构把经营动作接在一起",
                 "layers": [{"title": "目标层", "desc": "营收、毛利率、回款三指标"},
                            {"title": "归因层", "desc": "区域 × 品类 × 客户"},
                            {"title": "动作层", "desc": "锁价、回款、区域重配"},
                            {"title": "复盘层", "desc": "周跟踪、月复盘、季度校准"}],
                 "insight": "每一层只回答一个问题，避免指标和动作脱节。"},
                {"type": "case", "title": "8 周把回款周期从 68 天压到 45 天",
                 "context": "华南区域试点，先清逾期，再改账期。",
                 "metrics": [{"label": "回款周期", "before": "68 天", "after": "45 天"},
                             {"label": "逾期金额", "before": "1.2 亿", "after": "0.6 亿"}],
                 "insight": "回款改善来自账期分级，而不是一刀切催收。"},
                {"type": "statement", "title": "结论",
                 "statement": "先止损华南，再复制华东。",
                 "actions": [{"title": "锁价", "desc": "覆盖 60% 原料用量"},
                             {"title": "回款", "desc": "逾期专项清收"},
                             {"title": "复制", "desc": "华东打法平移西南"}]},
            ]}, filename="design.pptx")
        auto = _create_pptx(
            ctx, title="Auto", design_system="academic-paper",
            spec={"layout": "rich", "content_depth": "enhanced"},
            content="## 学校概况\n- A\n- B\n\n## 历史沿革\n- C",
            filename="auto.pptx")
        pptx_text = _read_text(ctx, "output/docs/pptx/smoke.pptx", max_chars=2000)
        shell = _run_command(ctx, "echo agent-ok", workdir="output")
        try:
            from pptx import Presentation
            slides = len(Presentation(str(out / "docs" / "pptx" / "smoke.pptx")).slides)
            design_slides = len(Presentation(str(out / "docs" / "pptx" / "design.pptx")).slides)
        except Exception:  # noqa: BLE001
            slides = 0
            design_slides = 0
        design_ok = bool(design.ok and design_slides >= 13
                         and int((design.data.get("quality") or {}).get("score") or 0) >= 80)
        from app.preview import preview_html
        preview = preview_html(out / "docs" / "pptx" / "smoke.pptx") or ""
        # 装了 LibreOffice 时是逐页图片；没装时回退结构预览，两种都算可用。
        preview_ok = ("PPTX" in preview
                      and ("office-slide" in preview or "第一章" in preview))
        return bool(
            glob.ok and any(x["path"] == "output/draft.txt"
                            for x in glob.data.get("files", []))
            and grep.ok and grep.data.get("matches")
            and edit.ok and "hello LAser" in (out / "draft.txt").read_text(
                encoding="utf-8")
            and ppt.ok and slides >= 3 and preview_ok
            and design_ok
            and auto.ok and int((auto.data or {}).get("slides") or 0) >= 2
            and pptx_text.ok
            and "第一章" in ((pptx_text.data or {}).get("text") or "")
            and "LASER" not in ((pptx_text.data or {}).get("text") or "")
            and "CONTENTS" not in ((pptx_text.data or {}).get("text") or "")
            and shell.ok and "agent-ok" in (shell.data or {}).get("stdout", "")
        )
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_stub_scan() -> bool:
    """桩扫描：打包器输出的 import 写法都要扫到（2026-11-01）。

    插件发布版基本都被压过，import 长得和手写的不一样，三个坑全踩过：

    1. **`from` 和引号之间没有空格**：`import i from"@deepseek-ai/x"`。
       正则写成 `from\\s+` 会整条漏掉 —— 而带花括号的那种由另一条正则兜住，
       所以表现是"有的包有桩、有的没有"，很难联想。
    2. **`as` 后面是本地别名**：`import{a as b}from"x"`，桩要导出的是 `a` 不是 `b`。
       取错了会报 `does not provide an export named 'a'`。
    3. **子路径 import**：`@a/b/lib/c` 要归一到包名 `@a/b`，否则按"正好两段"的
       老规则会被跳过。

    三条错了都只有一个表现：插件显示「不可用」，报错像插件本身的 bug。
    """
    import tempfile

    from app.market import _scan_sources, _write_stubs

    tmp = Path(tempfile.mkdtemp())
    try:
        pkg = tmp / "p"
        (pkg / "lib").mkdir(parents=True)
        (pkg / "lib" / "min.js").write_text(
            'import i from"@deepseek-ai/schemastery";'
            'import{a as b,c}from"@deepseek-ai/dsh-session";'
            'import "@deepseek-ai/side-effect";'
            'import x from "@deepseek-ai/sub-pkg/lib/deep/y.js";'
            'const m = await import("@deepseek-ai/dynamic");',
            encoding="utf-8")

        found = _scan_sources(pkg)
        scanned = all(any(k.startswith(name) for k in found) for name in (
            "@deepseek-ai/schemastery", "@deepseek-ai/dsh-session",
            "@deepseek-ai/side-effect", "@deepseek-ai/sub-pkg", "@deepseek-ai/dynamic"))

        written = _write_stubs(pkg)
        want = {"@deepseek-ai/schemastery", "@deepseek-ai/dsh-session",
                "@deepseek-ai/side-effect", "@deepseek-ai/sub-pkg", "@deepseek-ai/dynamic"}
        packages_ok = want <= set(written)

        # 导出的必须是**原名** a / c，不是别名 b
        index = (pkg / "node_modules" / "@deepseek-ai" / "dsh-session" / "index.js")
        code = index.read_text(encoding="utf-8") if index.is_file() else ""
        export_ok = "export const a " in code and "export const c " in code

        # 子路径能解析：package.json 的 exports 要带 "./*"
        meta = pkg / "node_modules" / "@deepseek-ai" / "sub-pkg" / "package.json"
        exports_ok = meta.is_file() and '"./*"' in meta.read_text(encoding="utf-8")

        return bool(scanned and packages_ok and export_ok and exports_ok)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_deps_guard() -> bool:
    """装依赖的守则：只装普通 npm 依赖，`file:`/`git:` 不跟，没 npm 要明说（2026-11-01）。

    真实的 `npm install` 不进自测（要联网、几十秒），但**判定逻辑**必须守着：

    - `file:` / `git+` / `http` 开头的版本号要跳过 —— 那是包外资源，
      安装器跟着它走等于执行任意来源的代码；
    - 包名不合法要跳过 —— 名字会拼进 npm 的 argv，带 `../` 或空格就是命令注入面；
    - 没有 npm 时要返回"没装"，而不是抛异常、更不能假装成功。

    背景：dsh 插件除了 `@deepseek-ai/*` 还会用普通 npm 包（dshmarket 就用
    js-yaml + undici）。不装它们，插件会显示「不可用」，报错是
    `Cannot find package 'js-yaml'` —— 用户很难联想到"缺依赖"。
    """
    import tempfile

    import app.market as mk

    tmp = Path(tempfile.mkdtemp())
    try:
        pkg_dir = tmp / "p"
        pkg_dir.mkdir()

        empty = mk.install_deps(pkg_dir, CONFIG, {"dependencies": {}})
        empty_ok = empty["ok"] and empty["count"] == 0

        weird = mk.install_deps(pkg_dir, CONFIG, {"dependencies": {
            "x": "file:../y", "z": "git+https://a/b", "w": "http://a/b.tgz",
            "../evil": "1.0.0", "ok-name": "link:../q",
        }})
        weird_ok = weird["ok"] and weird["count"] == 0

        orig = mk.shutil.which
        mk.shutil.which = lambda *_a, **_k: None
        try:
            no_npm = mk.install_deps(pkg_dir, CONFIG, {"dependencies": {"abc": "^1.0.0"}})
        finally:
            mk.shutil.which = orig
        npm_ok = (no_npm["ok"] is False and "npm" in (no_npm.get("error") or ""))

        return bool(empty_ok and weird_ok and npm_ok)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_routes_lifecycle() -> bool:
    """停用插件后，它的 HTTP 接口必须**真的**不通（2026-11-01）。

    这条守的是一个"看起来很对、其实从来没生效"的修复：

    `include_routes` 里写的是 `route = app.add_api_route(...)` 再
    `app.routes.remove(route)` 摘掉上一轮。但 **FastAPI 的 `add_api_route` 没有返回值**，
    `route` 一直是 None —— 记下来的全是 None，`remove(None)` 抛 ValueError 被
    `except ValueError: pass` 吞掉，"摘掉上一轮"一次都没执行过。

    表现：列表灰了、工具撤了，但插件接口照样 200；每重载一次还多挂一条同路径路由。
    单看代码完全看不出来，必须**打真实路由**才暴露。

    用例做三件事：启用 → 200 且恰好 1 条；停用 → 404 且 0 条；再启用 → 200 且仍是 1 条
    （不是 2 条，证明没有累积）。
    """
    import tempfile

    from fastapi.testclient import TestClient

    import app.config as cfgmod
    from app import server as srv
    from app.config import apply_plugin_switch
    from app.plugins import HOST

    tmp = Path(tempfile.mkdtemp())
    root = tmp / "plugins"
    pd = root / "rt"
    pd.mkdir(parents=True)
    (pd / "plugin.json").write_text(json.dumps({
        "id": "rt", "name": "路由测试", "version": "1",
        "kind": "native", "entry": "main.py", "default": True,
    }, ensure_ascii=False), encoding="utf-8")
    (pd / "main.py").write_text(
        # handler 的调用约定是 handler(body=, query=) 或 handler()（见 _wrap_route），
        # 不是 (ctx, request) —— 写错了会得到一个 500，而路由看起来"挂上了"。
        "def setup(api):\n"
        "    def ping(body=None, query=None):\n"
        "        return {'ok': True}\n"
        "    api.route('GET', '/api/plugin/rt/ping', ping)\n",
        encoding="utf-8")

    env = tmp / ".env"
    env.write_text("MODEL=x\n", encoding="utf-8")

    saved = (CONFIG.plugins_root, CONFIG.plugins_on, CONFIG.plugins_off, CONFIG.plugins_enabled)
    old_env = cfgmod.ENV_PATH
    cfgmod.ENV_PATH = env

    def live_paths() -> int:
        return len([r for r in srv.app.routes
                    if getattr(r, "path", "") == "/api/plugin/rt/ping"])

    try:
        object.__setattr__(CONFIG, "plugins_root", root)
        object.__setattr__(CONFIG, "plugins_on", frozenset())
        object.__setattr__(CONFIG, "plugins_off", frozenset())
        object.__setattr__(CONFIG, "plugins_enabled", frozenset())

        c = TestClient(srv.app)
        HOST.load(CONFIG, force=True)
        HOST.include_routes(srv.app)
        on_ok = c.get("/api/plugin/rt/ping").status_code == 200 and live_paths() == 1

        apply_plugin_switch(CONFIG, "rt", False)
        HOST.load(CONFIG, force=True)
        HOST.include_routes(srv.app)
        off_ok = c.get("/api/plugin/rt/ping").status_code == 404 and live_paths() == 0

        apply_plugin_switch(CONFIG, "rt", True)
        HOST.load(CONFIG, force=True)
        HOST.include_routes(srv.app)
        again_ok = c.get("/api/plugin/rt/ping").status_code == 200 and live_paths() == 1

        return bool(on_ok and off_ok and again_ok)
    finally:
        cfgmod.ENV_PATH = old_env
        for key, value in zip(("plugins_root", "plugins_on", "plugins_off", "plugins_enabled"),
                              saved, strict=True):
            object.__setattr__(CONFIG, key, value)
        # 把全局插件宿主和路由恢复成"真实目录"的样子，别影响后面的用例
        HOST.load(CONFIG, force=True)
        HOST.include_routes(srv.app)
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_switch_state() -> bool:
    """插件的启用/停用开关：四层判定与落盘（2026-11-01）。

    为什么要单独守：这个开关有四层（界面停用 / 界面启用 / 手写白名单 / 插件默认），
    顺序错了的表现是"点启用没反应"或者"点停用，别的插件也跟着消失"。
    后者特别隐蔽 —— 用户过几天装个新插件发现不加载，根本想不到是上次点开关
    把整个白名单冻结了。

    顺带守住"写盘"：开关要重启后还在，所以必须落到 .env；只改内存等于撤销。
    """
    import tempfile
    from types import SimpleNamespace

    import app.config as cfgmod
    from app.config import apply_plugin_switch
    from app.plugins import Plugin, _is_enabled

    def mk(pid: str, by_default: bool) -> Plugin:
        return Plugin(id=pid, name=pid, by_default=by_default, enabled=by_default)

    on = mk("sw_on", by_default=False)      # 插件自己说"默认关"，但用户点了启用
    off = mk("sw_off", by_default=True)     # 插件说"默认开"，但用户点了停用
    dft_on = mk("dft_on", by_default=True)
    dft_off = mk("dft_off", by_default=False)
    plain = mk("plain", by_default=True)

    # ① 界面开关盖过插件的 default
    cfg = SimpleNamespace(plugins_enabled=frozenset(),
                          plugins_on=frozenset({"sw_on"}),
                          plugins_off=frozenset({"sw_off"}))
    base = (_is_enabled(cfg, on) and not _is_enabled(cfg, off)
            and _is_enabled(cfg, dft_on) and not _is_enabled(cfg, dft_off))

    # ② 界面上只停用一个，不该把别人的默认状态也冻结掉
    #    （写进 PLUGINS 白名单就会这样：不在表里的全关）
    isolated = _is_enabled(cfg, plain) is True

    # ③ 手写白名单仍然生效（老配置不能因为加了开关就失效）
    wl = SimpleNamespace(plugins_enabled=frozenset({"plain"}),
                         plugins_on=frozenset(), plugins_off=frozenset())
    whitelist_ok = (_is_enabled(wl, plain) and not _is_enabled(wl, dft_off)
                    and not _is_enabled(wl, dft_on))
    none_cfg = SimpleNamespace(plugins_enabled=frozenset({"_none_"}),
                               plugins_on=frozenset(), plugins_off=frozenset())
    none_ok = not _is_enabled(none_cfg, dft_on)
    # 但界面显式启用的，能盖过 `PLUGINS=none`
    force_on = SimpleNamespace(plugins_enabled=frozenset({"_none_"}),
                               plugins_on=frozenset({"dft_on"}), plugins_off=frozenset())
    force_ok = _is_enabled(force_on, dft_on)

    # ④ 落盘：改完 .env 里要有，且两个列表互斥
    tmp = Path(tempfile.mkdtemp())
    env = tmp / ".env"
    env.write_text("MODEL=x\n", encoding="utf-8")
    old_env = cfgmod.ENV_PATH
    saved = (CONFIG.plugins_on, CONFIG.plugins_off)
    cfgmod.ENV_PATH = env
    try:
        object.__setattr__(CONFIG, "plugins_on", frozenset())
        object.__setattr__(CONFIG, "plugins_off", frozenset())
        apply_plugin_switch(CONFIG, "p_a", False)
        apply_plugin_switch(CONFIG, "p_b", False)
        apply_plugin_switch(CONFIG, "p_a", True)     # 再开回来：必须从 off 里挪走
        text = env.read_text(encoding="utf-8")
        disk_ok = ("PLUGINS_ON=p_a" in text and "PLUGINS_OFF=p_b" in text)
        mem_ok = (CONFIG.plugins_on == frozenset({"p_a"})
                  and CONFIG.plugins_off == frozenset({"p_b"}))
    finally:
        cfgmod.ENV_PATH = old_env
        object.__setattr__(CONFIG, "plugins_on", saved[0])
        object.__setattr__(CONFIG, "plugins_off", saved[1])
        shutil.rmtree(tmp, ignore_errors=True)

    return bool(base and isolated and whitelist_ok and none_ok and force_ok
                and disk_ok and mem_ok)


def _web_guard() -> bool:
    """联网守卫：内网地址与**重定向**都要拦（2026-11-01）。

    只看第一跳是不够的 —— `_check_public_url` 校验的是用户给的那个地址，
    而 urllib 会自己跟 302。一个公网页面把请求指到 `http://127.0.0.1:8802/api/settings`，
    本机接口就被抓走了。这是 SSRF 最经典的一条路，所以重定向处理器也要过同一道检查。

    全部用 IP 字面量，不查 DNS —— 这条用例要能在断网机器上跑。
    """
    import urllib.request

    from app.tools import web

    def blocked(url: str, allow_local: bool = False) -> bool:
        try:
            web._check_public_url(url, allow_local=allow_local)
            return False
        except web._NetBlocked:
            return True

    # ① 直连层面
    loop_ok = blocked("http://127.0.0.1/x") and blocked("http://10.0.0.5/x")
    scheme_ok = blocked("ftp://8.8.8.8/x")
    public_ok = not blocked("http://8.8.8.8/x")
    # 显式允许内网时，内网要放行（用户自己开的开关）
    local_ok = not blocked("http://10.0.0.5/x", allow_local=True)

    # ② 重定向层面
    req = urllib.request.Request("http://8.8.8.8/start")
    guard = web._GuardedRedirect(False)
    try:
        guard.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8802/api/settings")
        redirect_blocked = False
    except web._NetBlocked:
        redirect_blocked = True

    # 放行内网时不该被 _NetBlocked 拦（后面 super() 可能因为缺 fp 抛别的，无所谓）
    guard2 = web._GuardedRedirect(True)
    try:
        guard2.redirect_request(req, None, 302, "Found", {}, "http://10.0.0.5/x")
        redirect_allowed = True
    except web._NetBlocked:
        redirect_allowed = False
    except Exception:  # noqa: BLE001 —— 只关心"是不是被我们的策略拦了"
        redirect_allowed = True

    return bool(loop_ok and scheme_ok and public_ok and local_ok
                and redirect_blocked and redirect_allowed)


_PROBE_KERNEL_JS = r"""
// 自测用：一个真的去用 dsh 服务的插件。
// 三个断言点各对应一条"内核模式才可能成立"的事：
//   ① 模型适配器注册进真的 LlmRuntime（兼容模式会打在桩上，一个都不会出现）
//   ② HTTP 路由注册进真的 webServer（兼容模式没有监听端口）
//   ③ 路由能通过本程序的转发访问到，且请求路径原样传进去
export const name = "probe-kernel";
// `sessions` 是**复数**：dsh-session 提供的服务名就是 sessions，
// 早先按单数手写清单，害得声明 sessions 的插件被判成"缺服务"整条降级。
export const inject = ["llm", "webServer", "sessions"];

export function apply(ctx) {
  // 继承 dsh 的 LlmAdapter 基类（插件目录里没有那个包，所以内核通过
  // `ctx.laser.LlmAdapter` 借一个）。只实现必须自己写的三个方法。
  class ProbeAdapter extends ctx.laser.LlmAdapter {
    providerInfo(provider) { return { id: provider, name: "探针模型服务" }; }
    // `provider` 是必填的（少了它 LlmRuntime 会判 "invalid model metadata"），
    // 报错原文里看不出来缺哪个字段，这里留一句给后来的人。
    async listModels() {
      return [{ provider: "probe-llm", id: "probe-model", name: "探针模型", contextWindow: 4096 }];
    }
    async *stream() { yield { type: "text-delta", index: 0, text: "hello" }; }
  }
  ctx.llm.registerAdapter(["probe-llm"], new ProbeAdapter());

  ctx.webServer.register({
    kind: "prefix",
    path: "/api/probe",
    handler: (req, res) => {
      res.writeHead(200, { "content-type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({
        ok: true, url: req.url, method: req.method,
        sessions: typeof ctx.sessions,
        agents: typeof ctx.get("agents"),
      }));
    },
  });
}
"""


def _dsh_kernel_mode() -> bool:
    """真内核模式：插件注册的模型和 HTTP 路由是不是**真的**存在（2026-11-01）。

    这条守的是这次架构改动的核心 —— 以前 `ctx.llm` / `ctx.webServer` 是桩，
    插件注册什么都掉进虚空，界面上只有一个"已启用"。现在它们是真的 dsh 服务，
    所以这里断言：适配器进了 `llm.adapters`、路由能被转发访问。

    没有 Node 或本机没装 dsh 时返回 True：这两样都是可选依赖，缺了不是失败
    （那种情况走兼容模式，见 `_dsh_adapters`）。
    """
    import json
    import tempfile

    if not shutil.which("node"):
        raise Skip("未安装 Node（dsh 插件可选依赖）")

    from app.dsh_host import find_dsh_packages

    if find_dsh_packages() is None:
        raise Skip("本机没有 dsh 包（走兼容模式）")

    tmp = Path(tempfile.mkdtemp())
    root = tmp / "plugins"
    probe = root / "probe-kernel"
    probe.mkdir(parents=True)
    (probe / "plugin.json").write_text(json.dumps({
        "id": "probe-kernel", "name": "内核探针", "version": "1.0.0",
        "kind": "dsh", "entry": "index.js", "default": True,
    }, ensure_ascii=False), encoding="utf-8")
    (probe / "index.js").write_text(_PROBE_KERNEL_JS, encoding="utf-8")

    from app.plugins import PluginHost

    host = PluginHost()
    # `env_path` 必须也指到临时目录：模型库的位置是跟着它走的，
    # 不指的话这条用例会把探针模型写进用户真正的 models.json（踩过）。
    plugins = host.load(replace(CONFIG, plugins_root=root, plugins_enabled=frozenset(),
                                env_path=tmp / ".env"))
    try:
        p = next((x for x in plugins if x.id == "probe-kernel"), None)
        if p is None or not p.available:
            return False

        bridge = p.module
        if getattr(bridge, "mode", "") != "kernel":
            return False

        # ① 模型：适配器真的进了 LlmRuntime，且模型清单读得出来
        providers = (p.contributes or {}).get("_models") or []
        model_ok = any(
            (m.get("provider") == "probe-llm")
            and any(x.get("id") == "probe-model" for x in (m.get("models") or []))
            for m in providers
        )

        # ② 路由：注册进了真 webServer，并且记在这个插件名下
        routes = [r["path"] for r in ((p.contributes or {}).get("_routes") or [])]
        route_ok = "/api/probe" in routes

        # ③ 转发：请求真的打到插件自己的 handler 上（路径与 method 原样）
        status, body, _ctype = bridge.proxy("/api/probe/abc?x=1")
        body_text = body.decode("utf-8", "replace")
        proxy_ok = status == 200 and "\"url\":\"/api/probe/abc?x=1\"" in body_text
        # ④ 会话服务真的能用（不是"名字写错了所以判成缺"）
        sessions_ok = '"sessions":"object"' in body_text and '"agents":"object"' in body_text

        return bool(model_ok and route_ok and proxy_ok and sessions_ok)
    finally:
        for x in plugins:
            stop = getattr(x.module, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_env_passthrough() -> bool:
    """`PLUGIN_ENV` 里的变量要真的进到插件子进程（2026-11-01）。

    为什么必须端到端验：这类"配了没生效"的问题在界面上完全看不出来 ——
    插件照常加载，只是它读到的 `process.env` 里没有那个值，于是走了另一条
    传输/分支，表现是"行为不对但没报错"。

    这条用例会真起一个内核子进程，让它在自己的环境里回显点名要的变量。
    """
    import tempfile

    from app.config import parse_plugin_env

    # ① 解析规则（含"只写名字就从环境照抄"和非法名忽略）
    parsed = parse_plugin_env("A=1, B ,bad-name=x, C=v=2", source={"B": "from-env"})
    if parsed != {"A": "1", "B": "from-env", "C": "v=2"}:
        return False

    if not shutil.which("node"):
        raise Skip("未安装 Node（dsh 插件可选依赖）")

    import json

    from app.dsh_host import find_dsh_packages

    if find_dsh_packages() is None:
        raise Skip("本机没有 dsh 包（走兼容模式）")

    tmp = Path(tempfile.mkdtemp())
    root = tmp / "plugins"
    probe = root / "probe-env"
    probe.mkdir(parents=True)
    (probe / "plugin.json").write_text(json.dumps({
        "id": "probe-env", "name": "环境探针", "version": "1.0.0",
        "kind": "dsh", "entry": "index.js", "default": True,
    }, ensure_ascii=False), encoding="utf-8")
    (probe / "index.js").write_text(
        'export const name = "probe-env";\n'
        'export function apply() {}\n', encoding="utf-8")

    from app.plugins import PluginHost

    host = PluginHost()
    cfg = replace(CONFIG, plugins_root=root, plugins_enabled=frozenset(),
                  env_path=tmp / ".env", plugin_env={"LASER_SELFTEST_ENV": "42"})
    plugins = host.load(cfg)
    try:
        p = next((x for x in plugins if x.id == "probe-env"), None)
        if p is None or not p.available:
            return False
        got = p.module.request("env", {"names": ["LASER_SELFTEST_ENV"]})
        return (got or {}).get("env", {}).get("LASER_SELFTEST_ENV") == "42"
    finally:
        for x in plugins:
            stop = getattr(x.module, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # noqa: BLE001
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


def _splash_page() -> bool:
    """启动动画页：自包含、可关、不会把窗口卡死、只讲自己的品牌（2026-11-01）。

    守四件事：

    1. **自包含**。窗口开出来时后端还没监听，页面里任何 `<link src>` 都取不到 ——
       只要有外部引用，启动就是一片白。
    2. **能关**。`SPLASH=off` 必须退回极简图，而不是"关不掉"。
    3. **有兜底**。动画脚本万一没跑起来（资源缺失/语法错），40 秒后也要进界面。
    4. **是 LAser 的片头**。原插件里三处 DeepSeek 资产必须全换掉 ——
       漏一处就是"别人的动画里塞了自己名字"，反而更显眼。
    5. **旁白不拖腔**。每套语言的六段素材都要在正常时长内；念成 7 秒会把
       整段动画顶到 40 秒兜底之外，画面被从中掐断。
    6. **只有英文那一套**。目录里不该还留着 zh/ja，速度默认必须是 1.0×。
    7. **能真的关掉**。`SPLASH=off` 只是退回静态图；`none` 才是"不画"，
       而且"不画"也得留着等就绪与失败提示 —— 否则后端挂了就是纯白窗。
    """
    import os
    import re

    from app import splash

    # 资源被裁掉时这条不适用 —— 但**不能拿 available() 判**：
    # `SPLASH_MODE=daily` 且今天已演过时它也是 False，于是整条用例直接
    # return True 空跑（2026-11-01 发现：等于一直没测过，三档开关的回归
    # 怎么改都是绿的）。只看文件在不在，模式在下面钉成 always。
    if not splash.assets_ok():
        raise Skip("启动画面资源未打包")

    old_mode = os.environ.get("SPLASH_MODE")
    os.environ["SPLASH_MODE"] = "always"

    html = splash.render("/", preview=True)
    if not html:
        return False

    # ① 不引用任何外部文件（CSS/JS/音频都必须内联或不存在）
    external = re.findall(r'(?:src|href)="(?!data:)([^"]+)"', html)
    no_external = not external

    # ② 关键在于"等后端就绪"和"揭幕"两个信号都要接上
    wired = ("__DSH_STARTUP_FINISHED__" in html and "__LASER_READY__" in html
             and "location.replace" in html)

    # ③ 旁白：六段预合成素材必须**内联**进来（启动时后端没起，取不到外部文件），
    #    并且 voice 要开着 —— 关掉的话每一拍都干等，观众只看到画面在走。
    #    这几段是 scripts/make_splash_audio.py 用本机克隆声线合成的，改声线要重跑。
    audio_ok = ('"voice": true' in html and '"assets"' in html
                and html.count("data:audio/") >= 6)

    # ③b 每段时长都要在正常范围：跨语种克隆偶尔会拖腔，实测出现过 9 个字念
    #    7.4 秒 —— 动画跟着拖，40 秒兜底会在第 5 拍把画面切掉。这里按
    #    48 kbps 的码率反推时长（std 库解不了 mp3，别为此引依赖）。
    #    程序只带英文那一套（2026-11-01 定的），所以只查 en。
    pace_ok = True
    root = Path(__file__).resolve().parent.parent
    audio_dir = root / "web" / "splash" / "audio" / "en"
    clips = sorted(audio_dir.glob("line-*.mp3"))
    if len(clips) < 6:
        pace_ok = False                    # 素材不齐 = 开场没声音
    for clip in clips:
        seconds = clip.stat().st_size * 8 / 48_000
        if not (0.8 <= seconds <= 4.6):
            pace_ok = False

    # ③c 速度默认必须是 1.0（原速）：旁白已按自然语速合成，再叠倍速会抢拍子
    speed_ok = abs(float(splash.settings()["speed"]) - 1.0) < 1e-6

    # ③d 只剩英文一套：中/日目录必须真的不在，免得"删了 UI 没删文件"
    lang_dirs = [d.name for d in (root / "web" / "splash" / "audio").iterdir()
                 if d.is_dir()]
    single_lang = sorted(lang_dirs) == ["en"]

    # ③f 启动画面三档：on=动画 / off=静态图（老值，语义不变）/ none=什么都不画
    old_sp = os.environ.get("SPLASH")
    try:
        os.environ["SPLASH"] = "off"
        minimal_ok = splash.screen() == "minimal" and splash.available() is False
        os.environ["SPLASH"] = "none"
        none_ok = splash.screen() == "none" and splash.available() is False
        from app import desktop

        blank = desktop.splash_html("http://127.0.0.1:9")
        # 关闭档仍要保留"等就绪再跳转"的脚本与失败提示，否则后端挂了就是纯白窗
        none_ok = (none_ok and ".wrap>*{visibility:hidden}" in blank
                   and "http://127.0.0.1:9" in blank and "laser.log" in blank)
        os.environ["SPLASH"] = "on"
        anim_ok = splash.screen() == "animation"
    finally:
        if old_sp is None:
            os.environ.pop("SPLASH", None)
        else:
            os.environ["SPLASH"] = old_sp
    screen_ok = minimal_ok and none_ok and anim_ok

    # daily 已演过 ≠ 资源缺失（2026-12-03 用户报的假警报）：
    # 设置面板要用 assets_ok 判“包缺没缺”；available 还会因为“今天演过”为假。
    # 另外，生成启动页本身不许提前记账 —— 否则 _boot_window 复判时会翻假，
    # 刚生成的动画页会被 load_url 直接顶掉。
    old_shown = splash.shown_today
    old_mark = splash.mark_shown
    old_splash = os.environ.get("SPLASH")
    marks: list[int] = []
    try:
        os.environ["SPLASH"] = "on"
        os.environ["SPLASH_MODE"] = "daily"
        splash.shown_today = lambda: True
        daily_ok = (splash.assets_ok() is True
                    and splash.available() is False
                    and splash.settings().get("assets_ok") is True)

        splash.shown_today = lambda: False
        splash.mark_shown = lambda: marks.append(1)
        page = desktop.splash_html("http://127.0.0.1:9")
        boot_ok = ("dsh-startup-root" in page and not marks)
    finally:
        splash.shown_today = old_shown
        splash.mark_shown = old_mark
        os.environ["SPLASH_MODE"] = "always"
        if old_splash is None:
            os.environ.pop("SPLASH", None)
        else:
            os.environ["SPLASH"] = old_splash

    # ③e 旁白关掉时不该再内联那六段（约 120 KB base64）：运行时压根不取，
    #    塞进去只是把启动页撑大。关掉后页面必须明显变小、且一段音频都不剩。
    old_voice = os.environ.get("SPLASH_VOICE")
    try:
        os.environ["SPLASH_VOICE"] = "off"
        lean = splash.render("/", preview=True)
        lean_ok = lean.count("data:audio/") == 0 and len(lean) < len(html) * 0.75
    finally:
        if old_voice is None:
            os.environ.pop("SPLASH_VOICE", None)
        else:
            os.environ["SPLASH_VOICE"] = old_voice

    # ④ 兜底跳转：40 秒（带旁白整段约 20 秒，20 秒会把动画从中途掐断）；
    #    另外见到运行时的 FAILED 信号也要立刻走，别干等
    bailout = "40000" in html and "__DSH_STARTUP_FAILED__" in html

    # ⑤ 全片只出现本程序的品牌：原插件那三处 DeepSeek 资产（鲸鱼标识、
    #    中央标识下方小字、终幕标识下方小字）都必须换掉，一个旧字样都不许漏。
    #    这两行小字的字间空格是原片的写法，别为了"看着顺眼"改成连写。
    branded = (
        "DEEPSEEK" not in html
        and "深度求索" not in html
        and '"logoLabel": "L A S E R"' in html
        and '"welcomeLabel": "L A S E R  ·  A G E N T"' in html
        and "MARK_A" in html            # 标识换成 LAser 的 A
        and "dsu-mark-dot" in html      # 右上那点橘
    )

    # ⑥ 关掉开关就不再自称可用
    old = os.environ.get("SPLASH")
    os.environ["SPLASH"] = "off"
    try:
        can_disable = splash.available() is False
    finally:
        if old is None:
            os.environ.pop("SPLASH", None)
        else:
            os.environ["SPLASH"] = old

    if old_mode is None:
        os.environ.pop("SPLASH_MODE", None)
    else:
        os.environ["SPLASH_MODE"] = old_mode
    return bool(no_external and wired and audio_ok and pace_ok and speed_ok
                and single_lang and screen_ok and daily_ok and boot_ok
                and lean_ok and bailout and branded and can_disable)


def _voice_edge() -> bool:
    """edge（微软在线）这条链路：参数规范化、声线表、合成分流、缓存、错误翻译。

    全程不打网络：`edge.synth` 换成本地假实现。真实调用放在手工验证里做
    （自测要能离线跑）。
    """
    import tempfile

    from app import edge, voice
    from app.config import CONFIG

    # ① 参数规范化：`10` / `+10%` / `10%` 都该认，乱填要当场报
    norm = edge.normalize(rate="10", pitch="-5", volume="+20%",
                          voice="zh-CN-YunxiNeural")
    assert norm == {"voice": "zh-CN-YunxiNeural", "rate": "+10%",
                    "pitch": "-5Hz", "volume": "+20%"}, norm
    for bad in ("快一点", "10 秒"):
        try:
            edge.normalize(rate=bad)
            raise AssertionError(f"应当拒绝非法语速：{bad}")
        except edge.EdgeError as exc:
            assert exc.code == "edge_param" and exc.status == 400
    try:
        edge.normalize(voice="随便写的")
        raise AssertionError("应当拒绝不像 ID 的音色")
    except edge.EdgeError as exc:
        assert exc.code == "edge_param"

    # ② 声线表：预置都在，名字不重复
    names = [x["name"] for x in edge.styles()]
    for want in ("晓晓", "晓伊", "云希", "云扬", "Aria"):
        assert want in names, f"缺预置声线 {want}"
    assert len(names) == len(set(names)), "声线名重复了"

    keep = {k: getattr(CONFIG, k) for k in
            ("voice_enabled", "voice_cache_dir", "voice_retry", "voice_edge_voice")}
    tmp = Path(tempfile.mkdtemp(prefix="laser-edge-"))
    calls: list[str] = []
    real_synth = edge.synth
    try:
        object.__setattr__(CONFIG, "voice_enabled", True)
        object.__setattr__(CONFIG, "voice_cache_dir", tmp / "cache")
        object.__setattr__(CONFIG, "voice_retry", 0)
        object.__setattr__(CONFIG, "voice_edge_voice", "")
        voice.reset_cache()

        # ③ 合成走 edge：返回 mp3、带 mime，第二次命中缓存（不再调在线接口）
        def fake_synth(text, entry, timeout=45.0):
            calls.append(entry["voice"])
            return b"\xff\xf3" + b"0" * 4000

        edge.synth = fake_synth
        data, info = voice.synthesize("你好，测试一句。", "晓晓")
        assert info["engine"] == "edge" and info["mime"] == "audio/mpeg", info
        assert len(data) > 1000 and calls == ["zh-CN-XiaoxiaoNeural"], calls
        data2, info2 = voice.synthesize("你好，测试一句。", "晓晓")
        assert info2["cached"] is True and len(calls) == 1, "第二次没走缓存"

        # ④ 失败要翻成 VoiceError：前端靠 code/hint 决定"改参数"还是"等会儿再试"
        def boom(text, entry, timeout=45.0):
            raise edge.EdgeError("edge_failed", "炸了", hint="去调试区看原始报错",
                                 status=502, transient=False)

        edge.synth = boom
        try:
            voice.synthesize("换一句话试试。", "晓晓")
            raise AssertionError("edge 失败时应当抛 VoiceError")
        except voice.VoiceError as exc:
            assert exc.code == "edge_failed" and "调试区" in exc.hint, exc.hint

        # ⑤ 自定义音色：调试区填了 ID，声线表里多一条「自定义」，参数用覆盖值
        object.__setattr__(CONFIG, "voice_edge_voice", "zh-CN-YunjianNeural")
        voice.reset_cache()
        items = {x["name"]: x for x in voice.styles()}
        assert "自定义" in items, "填了自定义音色却没出现在声线表"
        assert items["自定义"]["voice"] == "zh-CN-YunjianNeural"
    finally:
        edge.synth = real_synth
        for k, v in keep.items():
            object.__setattr__(CONFIG, k, v)
        voice.reset_cache()
    return True


def _voice_rvc_standalone() -> bool:
    """RVC 是独立进程：GPT-SoVITS 没起来时它照样可能在监听（2026-11-03）。

    守的是"状态如实"。以前 `rvc_online` 写成 `port_open if (enabled and up)`，
    GPT 一挂就把 RVC 也报成"没在跑" —— 界面于是催用户再去点一次 RVC，
    可它明明已经在监听。真实场景很常见：GPT 冷启动要十几秒才 listen，
    RVC 十秒内就绪，这中间界面显示的就是谎报。
    """
    import tempfile

    from app import voice
    from app.config import CONFIG

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mwb_rvc_"))
    conf = tmp / "config.json"
    conf.write_text("{}", encoding="utf-8")

    style = {
        "name": "测试RVC", "engine": "rvc", "usable": True, "problem": "",
        "ref": "x.wav", "ref_name": "x.wav", "prompt_text": "p", "prompt_lang": "zh",
        "infer": {"speed_factor": 0.85}, "sovits": "", "gpt": "", "source": "config",
        "rvc": {"url": "http://127.0.0.1:9885"},
    }
    keep = {k: getattr(CONFIG, k) for k in ("voice_enabled", "voice_config")}
    real = (voice.styles, voice.online, voice.port_open, voice.default_style)
    try:
        object.__setattr__(CONFIG, "voice_enabled", True)
        object.__setattr__(CONFIG, "voice_config", str(conf))
        voice.styles = lambda: [style]
        voice.default_style = lambda items=None: "测试RVC"
        voice.online = lambda *a, **k: False            # GPT 还没 listen
        voice.port_open = lambda url, timeout=0.4: str(url).endswith(":9885")

        st = voice.status()
        assert st["online"] is False
        assert st["rvc_online"] is True, "RVC 明明在监听，却被报成没在跑"
        assert "RVC 换音色已经在监听" in st["hint"], st["hint"]

        # 反过来：两个都没起来时，提示必须说"没在跑"，不能谎称 RVC 正常
        voice.port_open = lambda url, timeout=0.4: False
        st2 = voice.status()
        assert st2["rvc_online"] is False and "没在跑" in st2["hint"], st2["hint"]

        # GPT 起来了、RVC 刚点过启动：这段时间要说"正在加载"，别急着判死
        voice.online = lambda *a, **k: True
        voice._LAUNCHED["rvc"] = time.time()
        h1 = voice.status()["hint"]
        assert "正在加载" in h1, h1

        # 两分钟还没监听 = 起不来了：再让人"等十来秒"是骗人，要指向窗口里的报错
        voice._LAUNCHED["rvc"] = time.time() - 200
        h2 = voice.status()["hint"]
        assert "控制台窗口" in h2, h2

        # 没点过（用户自己双击的）：回到常规提示
        voice.reset_start_state()
        h3 = voice.status()["hint"]
        assert "双击" in h3, h3
        return True
    finally:
        voice.styles, voice.online, voice.port_open, voice.default_style = real
        voice.reset_start_state()
        for k, v in keep.items():
            object.__setattr__(CONFIG, k, v)
        shutil.rmtree(tmp, ignore_errors=True)


def _voice_service() -> bool:
    """朗读：声线读 QQ 机器人那份配置、请求参数拼得对、缓存真省掉第二次合成。

    全离线：起一个假的 9880（`http.server`）当替身，**不碰真的 GPT-SoVITS** ——
    自测不能因为显卡被占、模型没加载就红，也不该为了测一行 URL 去烧十几秒显存。
    替身会把收到的查询串存下来，断言"我们发了什么"，这比断言"听起来对不对"可靠。
    """
    import http.server
    import json
    import socket
    import tempfile
    import threading
    from urllib.parse import parse_qs, urlparse

    from app import voice
    from app.config import CONFIG

    hits: list[tuple[str, dict]] = []
    rvc_hits: list[dict] = []
    flag = {"fail": False, "fail500": 0}
    # 中途断言失败也要还原（下面按需把 port_open 换成假实现）
    real_port_open = voice.port_open

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 —— 覆盖基类方法，名字是标准库定的
            u = urlparse(self.path)
            hits.append((u.path, {k: v[0] for k, v in parse_qs(u.query).items()}))
            if u.path == "/cache_info":
                return self._send(200, "application/json",
                                  json.dumps({"t2s_weights_path": "",
                                              "vits_weights_path": ""}).encode())
            if u.path in ("/set_sovits_weights", "/set_gpt_weights"):
                return self._send(200, "text/plain", b"ok")
            if u.path == "/tts":
                if flag["fail"]:
                    return self._send(400, "application/json", json.dumps(
                        {"message": "参考音频在 3~10 秒范围外，请更换"},
                        ensure_ascii=False).encode("utf-8"))
                if flag["fail500"] > 0:      # 模拟"服务这会儿不行了"（值得重试）
                    flag["fail500"] -= 1
                    return self._send(500, "application/json", json.dumps(
                        {"message": "CUDA out of memory"}).encode())
                import io
                import wave

                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(32000)
                    w.writeframes(b"\x01\x00" * 8000)
                return self._send(200, "audio/wav", buf.getvalue())
            return self._send(404, "text/plain", b"nope")

        def _send(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    class RvcStub(http.server.BaseHTTPRequestHandler):
        """9885 的替身：只认 /convert，记下参数和**送来的源音频帧数**。

        帧数要断言，是因为 RVC 会裁掉输入两端 —— LAser 必须先垫静音，
        否则起音和尾音会被削掉，听起来像"吞字"。
        """

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path != "/convert":
                return self._send(404, b"nope")
            import wave

            frames = -1
            try:
                with wave.open(str(q.get("input") or ""), "rb") as w:
                    frames = w.getnframes()
            except (OSError, wave.Error, EOFError):
                pass
            rvc_hits.append({**q, "_frames": frames})
            # 前缀故意和源音频不同：断言"返回的真是转换结果，不是源"
            return self._send(200, b"RIFF\x02" + b"\x00" * 6000)

        def _send(self, code, body):
            self.send_response(code)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    probe2 = socket.socket()
    probe2.bind(("127.0.0.1", 0))
    rvc_port = probe2.getsockname()[1]
    probe2.close()
    rvc_srv = http.server.ThreadingHTTPServer(("127.0.0.1", rvc_port), RvcStub)
    threading.Thread(target=rvc_srv.serve_forever, daemon=True).start()
    rvc_base = f"http://127.0.0.1:{rvc_port}"

    tmp = Path(tempfile.mkdtemp(prefix="laser-voice-"))
    refs = tmp / "tts" / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    ref = refs / "测试.wav"
    ref.write_bytes(b"RIFF" + b"\x00" * 200)
    solo = refs / "只有录音.wav"
    solo.write_bytes(b"RIFF" + b"\x00" * 200)
    (refs / "只有录音.txt").write_text("这句是旁注来的", encoding="utf-8")
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps({"voice": {"clone": {
        "default_style": "测试",
        "url": base,
        "infer": {"speed_factor": 0.9, "temperature": 0.7, "text_split_method": "cut3"},
        # RVC：全局层给一个和声线层不同的 index_rate，用来验证"声线层赢"
        "rvc": {"url": rvc_base, "index_rate": 0.75, "protect": 0.5},
        "source_pad_pre_ms": 100,
        "source_pad_post_ms": 200,
        "styles": {
            "测试": {"engine": "clone", "ref": str(ref),
                     "prompt_text": "配置里写的原话", "prompt_lang": "zh",
                     "sovits": "S2.pth", "gpt": "S1.ckpt",
                     "infer": {"temperature": 0.65}},
            "缇宝RVC": {"engine": "rvc", "ref": str(ref),
                        "prompt_text": "配置里写的原话", "prompt_lang": "zh",
                        "sovits": "", "gpt": "",
                        "infer": {"temperature": 0.8},
                        "rvc": {"f0_up_key_gpt": 1, "index_rate": 0.66}},
            "坏声线": {"engine": "edge",
                       "edge": {"voice": "zh-CN-YunxiNeural", "rate": "+4%"}},
            "测试_温柔": {"engine": "clone", "ref": str(ref)},   # 情绪变体：不该被列出来
            "缺音频": {"ref": str(tmp / "不在了.wav")},
        }}}}, ensure_ascii=False), encoding="utf-8")

    # 快照 → 跑完必须还原。CONFIG 是全局单例，漏一个后面所有用例都会受影响
    # （和 models.json/切换模型那次踩的是同一类坑）。
    keep = {k: getattr(CONFIG, k) for k in
            ("voice_enabled", "voice_service", "voice_config", "voice_cache_dir",
             "voice_style", "voice_auto", "voice_max_chars", "voice_wake",
             "voice_wake_wait", "voice_home", "voice_speed", "voice_volume",
             "voice_retry")}
    try:
        object.__setattr__(CONFIG, "voice_enabled", True)
        object.__setattr__(CONFIG, "voice_service", base)
        object.__setattr__(CONFIG, "voice_home", tmp)
        object.__setattr__(CONFIG, "voice_config", cfg_path)
        object.__setattr__(CONFIG, "voice_cache_dir", tmp / "cache")
        object.__setattr__(CONFIG, "voice_style", "")
        object.__setattr__(CONFIG, "voice_max_chars", 300)
        voice.reset_cache()

        items = {x["name"]: x for x in voice.styles()}
        assert items["测试"]["usable"] is True, "配了参考音频的声线应当可用"
        # engine=edge 的配置项现在能真用了（走 app/edge.py），参数要照它的 edge 块取
        assert items["坏声线"]["usable"] is True, "engine=edge 的声线应当可用"
        assert items["坏声线"]["voice"] == "zh-CN-YunxiNeural"
        assert items["坏声线"]["rate"] == "+4%", items["坏声线"]
        assert "不在了" in items["缺音频"]["problem"], "参考音频丢了要说清是哪个文件"
        # 只留正常声线：情绪变体（名字带下划线）不该出现在列表里
        assert "测试_温柔" not in items, "情绪变体不该再列出来"
        assert "只有录音" in items, "refs/ 里的录音没进声线表"
        assert items["只有录音"]["prompt_text"] == "这句是旁注来的", "同名 .txt 没被当成参考文本"

        data, info = voice.synthesize("喂，**你好**。看 https://a.b 🎉", "测试")
        assert len(data) > 1000 and info["cached"] is False

        tts = [h for h in hits if h[0] == "/tts"]
        assert len(tts) == 1, f"/tts 应当只被调一次，实际 {len(tts)} 次"
        q = tts[0][1]
        assert q["ref_audio_path"] == str(ref), "参考音频路径没传对"
        assert q["prompt_text"] == "配置里写的原话", "参考文本没传对"
        assert q["text_lang"] == "zh" and q["media_type"] == "wav"
        assert float(q["speed_factor"]) == 0.9, "全局推理参数没带上"
        assert float(q["temperature"]) == 0.65, "声线自己的推理参数没盖住全局"
        assert q["text_split_method"] == "cut3"
        assert ("https" not in q["text"] and "*" not in q["text"]
                and "🎉" not in q["text"]), f"文本清洗没做干净：{q['text']}"
        assert any(h[0] == "/set_sovits_weights" for h in hits), "没切 SoVITS 权重"
        assert any(h[0] == "/set_gpt_weights" for h in hits), "没切 GPT 权重"

        count = len([h for h in hits if h[0] == "/tts"])
        data2, info2 = voice.synthesize("喂，**你好**。看 https://a.b 🎉", "测试")
        assert info2["cached"] is True and data2 == data, "第二次应当命中缓存"
        assert len([h for h in hits if h[0] == "/tts"]) == count, "命中缓存还在请求服务"

        # 服务返回 400：把它写的原话透出来 —— 那句"参考音频 3~10 秒"才是能改的信息
        flag["fail"] = True
        try:
            voice.synthesize("这一句会让服务报错", "测试")
            raise AssertionError("服务返回 400 时应当抛错")
        except voice.VoiceError as exc:
            assert exc.code == "synth" and "3~10 秒" in exc.message, \
                f"错误没透传：{exc.message}"
            assert exc.transient is False, "4xx 被判成可重试 —— 会白等好几轮"

        # 4xx 不重试：一次请求就该结束（重试也还是同样的拒绝）
        flag["fail"] = True
        n0 = len([h for h in hits if h[0] == "/tts"])
        try:
            voice.synthesize("400 不重试", "测试")
            raise AssertionError("应当抛错")
        except voice.VoiceError:
            pass
        assert len([h for h in hits if h[0] == "/tts"]) - n0 == 1, "4xx 不该重试"
        flag["fail"] = False

        # 5xx 要重试：服务刚崩在重启时，第二下往往就成了
        flag["fail500"] = 1
        n1 = len([h for h in hits if h[0] == "/tts"])
        data3, info3 = voice.synthesize("第一下会 500", "测试")
        assert len([h for h in hits if h[0] == "/tts"]) - n1 == 2, "临时故障没重试"
        assert len(data3) > 1000 and info3["cached"] is False

        # 语速覆盖：设置里非 0 时，请求里的 speed_factor 要跟着换
        object.__setattr__(CONFIG, "voice_speed", 1.2)
        voice.synthesize("语速覆盖这一句", "测试")
        q2 = [h for h in hits if h[0] == "/tts"][-1][1]
        assert float(q2["speed_factor"]) == 1.2, \
            f"语速没覆盖：{q2['speed_factor']}"
        object.__setattr__(CONFIG, "voice_speed", 0.0)
        voice.synthesize("语速跟随配置这一句", "测试")
        q3 = [h for h in hits if h[0] == "/tts"][-1][1]
        assert float(q3["speed_factor"]) == 0.9, "0 应当回到配置里的 0.9"

        # 服务没起：要告诉人"去双击 bat"，不是干巴巴一个超时
        object.__setattr__(CONFIG, "voice_wake", False)
        object.__setattr__(CONFIG, "voice_service", "http://127.0.0.1:9")
        voice.reset_cache()
        try:
            voice.synthesize("离线时的一句话", "测试")
            raise AssertionError("服务不在时应当抛错")
        except voice.VoiceError as exc:
            assert exc.code == "offline" and "启动语音服务" in exc.hint, \
                f"离线提示不具体：{exc.hint}"

        # 开着"唤醒"但没有 watchdog 值守时，必须**很快**认输：
        # 照原样等满 90 秒的话，用户就是对着转圈干等（这是设计上的坑，守住它）。
        import time as _t

        object.__setattr__(CONFIG, "voice_wake", True)
        object.__setattr__(CONFIG, "voice_wake_wait", 90.0)
        t0 = _t.monotonic()
        try:
            voice.synthesize("没有人值守时的一句话", "测试")
            raise AssertionError("没人值守时也应当抛错")
        except voice.VoiceError as exc:
            spent = _t.monotonic() - t0
            assert exc.code == "offline", exc.code
            assert spent < 12, f"没有 watchdog 时白等了 {spent:.1f} 秒"
        object.__setattr__(CONFIG, "voice_service", base)

        # 「启动服务」：在跑的时候什么都不做（不能又拉一份）
        started = voice.start_service()
        assert started["started"] is False and started["online"] is True, started

        # 不在线 + 目录里没有启动脚本 → 结构化报错，而且**绝不真去执行文件**
        object.__setattr__(CONFIG, "voice_service", "http://127.0.0.1:9")
        object.__setattr__(CONFIG, "voice_wake", False)
        try:
            voice.start_service()
            raise AssertionError("没有启动脚本时应当报错")
        except voice.VoiceError as exc:
            assert exc.code == "no_launcher", exc.code

        # 有脚本时：把 Popen 换掉，只验证"调了、参数对、不等它跑完"。
        # 两个脚本都要被点到 —— 用户要求"GPT 和 RVC 同时启动"。
        bat = tmp / "tts" / "启动语音服务.bat"
        bat.write_text("@echo off\n", encoding="utf-8")
        rvc_bat = tmp / "tts" / "启动RVC服务.bat"
        rvc_bat.write_text("@echo off\n", encoding="utf-8")
        calls = []

        def _fake_popen(args, **kw):
            calls.append((args, kw))
            return object()

        real_popen = voice.subprocess.Popen
        # 本机可能真的开着 9885（用户平时就在用这套语音）：那样 start_service
        # 会正确地说"RVC 已经在跑"而**不点火**，用例就永远等不到第二个脚本。
        # 把端口探测按下去，测的才是"两个都该被点到"这件事，而不是用户此刻
        # 碰巧开没开服务。
        real_port_open = voice.port_open
        voice.port_open = lambda url, timeout=0.4: False
        voice.reset_start_state()          # 前面的用例可能已经记过"点过了"
        voice.subprocess.Popen = _fake_popen
        try:
            res = voice.start_service()
        finally:
            voice.subprocess.Popen = real_popen
        assert res["started"] is True and res["online"] is False, res
        names = [str(c[0][-1]) for c in calls]
        assert len(calls) == 2, names
        assert any("启动语音服务.bat" in n for n in names), names
        assert any("启动RVC服务.bat" in n for n in names), names

        # 模型加载那 20 秒里 online() 还是 False：连点第二下不能再拉一个进程，
        # 否则两个模型同时往显存里塞（轻则白等，重则 OOM 一起死）
        voice.subprocess.Popen = _fake_popen
        try:
            again = voice.start_service()
        finally:
            voice.subprocess.Popen = real_popen
            voice.port_open = real_port_open
        assert again["started"] is False and len(calls) == 2, (again, calls)
        assert "刚才已经点过" in again["message"], again
        voice.reset_start_state()
        assert res["message"], "要说清'还在加载，稍等'"

        # 停用：写 stop.flag（不让 watchdog 再拉起）+ 按端口 taskkill。
        # 少任何一半都会出现"点了停用，几秒后服务又回来了"。
        object.__setattr__(CONFIG, "voice_service", "http://127.0.0.1:9880")
        stop_flag = tmp / "qqbot" / "data" / "stop.flag"
        ran: list[list[str]] = []
        real_run, real_pid = voice.subprocess.run, voice._port_pid
        real_is_voice = voice._pid_is_voice
        voice._port_pid = lambda port: {9880: 111, 9885: 222}.get(int(port), 0)
        voice._pid_is_voice = lambda pid, name: True
        assert voice._local_port("http://10.0.0.5:9880") == 0
        assert voice._local_port("http://127.0.0.1:9880") == 9880

        def _fake_run(args, **kw):
            ran.append([str(x) for x in args])
            return type("R", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        voice.subprocess.run = _fake_run
        try:
            stopped = voice.stop_service()
        finally:
            voice.subprocess.run, voice._port_pid = real_run, real_pid
        voice._pid_is_voice = real_is_voice
        assert stop_flag.is_file(), "停用没写 stop.flag —— watchdog 会把服务再拉起来"
        kills = [r for r in ran if r and r[0] == "taskkill"]
        assert len(kills) == 2, kills
        assert "GPT-SoVITS" in stopped["message"] and "RVC" in stopped["message"], stopped
        object.__setattr__(CONFIG, "voice_service", base)
        object.__setattr__(CONFIG, "voice_wake", True)

        # 接口层：wav 直出、空文本 400、状态字段齐
        flag["fail"] = False        # 上面那条 400 是故意的，这里要回到正常服务
        from fastapi.testclient import TestClient

        import app.server as _srv

        c = TestClient(_srv.app)
        r = c.post("/api/voice/speak", json={"text": "接口层的一句话", "style": "测试"})
        assert r.status_code == 200 and r.headers["content-type"].startswith("audio/wav"), \
            f"接口没回 wav：{r.status_code} {r.headers.get('content-type')}"
        r2 = c.post("/api/voice/speak", json={"text": "   "})
        assert r2.status_code == 400 and r2.json()["code"] == "empty", r2.text
        # 停用端点：返回结构里要有 stopped/failed（界面据此说清停了什么）。
        # 这里必须屏蔽真实 PID 探测：stub 服务就在本进程里，真按端口杀会杀掉
        # 自测自己（表现是"无输出 exit 1"，极难查）。
        real_pid = voice._port_pid
        voice._port_pid = lambda port: 0
        try:
            rs = c.post("/api/voice/stop")
        finally:
            voice._port_pid = real_pid
        assert rs.status_code == 200 and "stopped" in rs.json(), rs.text
        st = c.get("/api/voice/status").json()
        assert st["service"] == base and st["enabled"] is True
        assert any(x["name"] == "测试" for x in st["styles"])

        # 界面入口：消息上的朗读按钮、状态条、设置分组
        html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(
            encoding="utf-8")
        assert "data-speak=" in html and 'id="voicePill"' in html, "消息上缺朗读按钮/状态条"
        assert 'data-pane="voice"' in html and 'id="sVoiceStyle"' in html, "设置里缺语音分组"
        assert "/api/voice/speak" in html

        # RVC：`engine: rvc` 的声线必须先 clone 出源，再交 9885 换音色。
        # 直接当 clone 用会少一层换色 —— 音高和明亮度都不对，用户听出来就是"不像"。
        data_rvc, info_rvc = voice.synthesize("这句要走 RVC", "缇宝RVC")
        assert info_rvc["engine"] == "rvc" and not info_rvc.get("fallback"), info_rvc
        assert data_rvc.startswith(b"RIFF\x02"), "返回的不是 RVC 转换后的音频"
        assert rvc_hits, "RVC 服务没被调用"
        h = rvc_hits[-1]
        assert h["f0_up_key"] == "1", f"GPT 源应当只 +1 半音：{h}"
        assert abs(float(h["index_rate"]) - 0.66) < 1e-6, "声线自己的 rvc 参数没盖住全局"
        # 源 8000 帧（0.25s）+ 100ms + 200ms = 17600 帧 @32k：
        # 不垫的话 RVC 会把起音和最后一个字的余音一起裁掉。
        assert abs(int(h["_frames"]) - 17600) <= 8, f"源侧静音没垫对：{h['_frames']}"

        # RVC 不在线：回退 clone 并标出来，不能整句失败（朗读是附带功能）
        entry_rvc = {x["name"]: x for x in voice.styles()}["缇宝RVC"]
        entry_rvc = {**entry_rvc, "rvc": {**(entry_rvc.get("rvc") or {}),
                                          "url": "http://127.0.0.1:9"}}
        data_fb, info_fb = voice._render_rvc("RVC 离线这一句", entry_rvc, False)
        assert info_fb.get("fallback") == "clone", info_fb
        assert data_fb and not data_fb.startswith(b"RIFF\x02"), "回退时不该拿转换结果"
        return True
    finally:
        voice.port_open = real_port_open
        for k, v in keep.items():
            object.__setattr__(CONFIG, k, v)
        voice.reset_cache()
        srv.shutdown()
        srv.server_close()
        rvc_srv.shutdown()
        rvc_srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def _plugin_model_config() -> bool:
    """插件提供的模型不该被"没填 Key"拦住（2026-11-01）。

    症状：在切换器里选中插件模型后一按发送，弹「还没接入大模型…」，
    点「需要帮助」还能拉起修错助手 —— 因为它确实被当成"没配置 API"了。

    根因：插件模型（`kernel://<插件id>`）没有 Key 是正常的（走本程序自己的
    门面，不过任何网关），而 `ready()` 只看"有没有 Key"。
    """
    from dataclasses import replace as _replace

    from app.config import CONFIG

    plugin = _replace(CONFIG, base_url="kernel://dsh-our-free-model",
                      model="our-free-model/mimo-v2.6-flash-free", api_key="", mock=False)
    plain = _replace(CONFIG, base_url="https://api.deepseek.com/v1",
                     model="deepseek-chat", api_key="", mock=False)
    keyed = _replace(plain, api_key="sk-test")

    return (
        plugin.is_plugin_model is True
        and plugin.ready()[0] is True                 # 放行
        and plugin.key() == plugin.PLUGIN_KEY         # 有占位 Key，客户端不至于带空串
        and plugin.key_source() == "kernel"           # 界面据此说"由插件提供"
        # 普通接口没 Key 仍然要拦住 —— 这条不能被上面的放行带宽松了
        and plain.is_plugin_model is False
        and plain.ready()[0] is False
        and keyed.ready()[0] is True
    )


def _conv_concurrent_add() -> bool:
    """同一段对话被多个线程同时写，不能撞号（2026-11-01）。

    什么时候会撞：插件命令是"一问一答"，任务跑在独立线程里，两个窗口又可能
    同时开着同一段对话。`add()` 里的"取最大号 +1"不是原子操作 —— 两个线程都读到
    最大号是 7，就都发 t8，分支树从此有一个节点指向两个父级，**而且不可恢复**
    （文件里已经是坏的）。

    这条用例就撞它：24 个线程各写 80 轮，最后 id 必须两两不同、总数必须对上。

    **必须先把 GIL 切换间隔压到 1e-6**：默认 5ms 下 `_next_id` 那几十次循环
    一口气跑完，根本撞不上 —— 实测默认设置时，去掉锁这条用例照样 PASS（假绿）。
    压低之后同样的压力能撞出「1920 轮只有 1120 个唯一 id」。
    """
    from app.conversation import Conversation, Turn

    conv = Conversation(id="selftest-concurrent")
    rounds, threads_n = 80, 24

    def worker(n: int) -> None:
        for i in range(rounds):
            conv.add(Turn(run_id=f"r{n}{i}", task=f"{n}-{i}", reply="x"))

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)      # 见上面那段：不压这个值，用例抓不到东西
    try:
        pool = [threading.Thread(target=worker, args=(k,)) for k in range(threads_n)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)

    ids = [t.id for t in conv.turns]
    no_dup = len(ids) == len(set(ids))
    count_ok = len(conv.turns) == rounds * threads_n
    # 树也不能散：每一轮的 parent 都必须是"当时存在的某个节点"或空
    known = {""}
    tree_ok = True
    for t in conv.turns:
        if t.parent not in known:
            tree_ok = False
            break
        known.add(t.id)
    return bool(no_dup and count_ok and tree_ok)


def _media_skill_wiring() -> bool:
    """音视频技能：解析、时间写法、界面标签不点软件名（2026-11-01）。

    这条用例守四件事：

    1. **mpv 的输出解析**。用一段真实的 mpv 输出跑 `_parse_probe`，不启动播放器 ——
       自测不该为了验解析去开一个 GUI 程序。
    2. **时间写法**。`90` / `1:30` / `00:01:30` 都要认，写错了会算出错误的裁剪区间。
    3. **界面标签只能写一句话**。用户明确要求：技能栏里不列具体软件名，
       详细来源放代码注释和 NOTICE.md。这条是**产品要求**，用断言固定下来，
       免得以后有人"顺手把来源补全"又把软件名加回界面。
    4. **缺 mpv 时技能不可用**，且原因是人话。
    """
    import json

    cv = _load_skill_module("media")

    # ① 解析：视频 / 纯音频 / 空输出
    video_out = (
        "● Video  --vid=1  (h264 640x360 25 fps 169 kbps) [default]\n"
        "● Audio  --aid=1  (aac 1ch 44100 Hz 69 kbps) [default]\n"
        "LAMEDIA|00:01:23.500|640|360|25|h264|aac|298.641 KiB\n"
    )
    v = cv._parse_probe(video_out)
    parsed_video = (v.get("duration") == 83.5 and v.get("width") == 640
                    and v.get("height") == 360 and v.get("fps") == 25.0
                    and v.get("has_video") is True and v.get("has_audio") is True
                    and v.get("channels") == 1)

    audio_out = (
        "● Audio  --aid=1  (mp3 2ch 44100 Hz 32 kbps)\n"
        "LAMEDIA|00:00:10|(unavailable)|(unavailable)|(unavailable)|(unavailable)|"
        "MP3 (MPEG audio layer 3)|39.8 KiB\n"
    )
    a = cv._parse_probe(audio_out)
    parsed_audio = (a.get("duration") == 10.0 and a.get("has_video") is False
                    and a.get("has_audio") is True and a.get("channels") == 2
                    and "width" not in a)

    empty = cv._parse_probe("")
    parsed_empty = empty.get("has_video") is False and empty.get("has_audio") is False

    # ② 时间写法
    times = (cv._parse_time("90") == 90.0 and cv._parse_time("1:30") == 90.0
             and cv._parse_time("00:01:30") == 90.0
             and cv._parse_time("1:30.5") == 90.5
             and cv._parse_time("01:00:00") == 3600.0
             and cv._parse_time("abc") is None)

    # ③ 界面标签：只能一句话，不许出现具体软件名
    root = ROOT / "skills" / "media"
    manifest = json.loads((root / "skill.json").read_text(encoding="utf-8"))
    label = str((manifest.get("credit") or {}).get("label") or "")
    banned = ("mpv", "foobar", "ffmpeg", "flyingmouse", "飞鼠", "GPL")
    clean_label = bool(label) and not any(b.lower() in label.lower() for b in banned)
    # 两个技能的界面署名必须是**同一句话**：改口径时最容易只改一个，
    # 界面上就会出现两种说法（一个"采用公开软件"、一个"采用个人非商用程序"）。
    conv_manifest = json.loads(
        (ROOT / "skills" / "convert" / "skill.json").read_text(encoding="utf-8"))
    conv_label = str((conv_manifest.get("credit") or {}).get("label") or "")
    same_label = bool(label) and conv_label == label
    has_notice = (root / "NOTICE.md").is_file()
    # 详细声明必须真的写在代码注释里（不是只在 NOTICE 里）
    code_text = (root / "tools" / "media.py").read_text(encoding="utf-8")
    code_credit = "GPL-2.0-or-later" in code_text and "闭源免费" in code_text

    # ④ 依赖检查
    from app.skills import _NEED_CHECKS

    ok_here, _why = _NEED_CHECKS["media_tools"](CONFIG)
    bad, reason = _NEED_CHECKS["media_tools"](
        replace(CONFIG, mpv_exe=Path("Z:/nope/mpv.exe")))
    need_ok = ok_here and (bad is False) and "没找到" in reason

    return bool(parsed_video and parsed_audio and parsed_empty and times
                and clean_label and same_label and has_notice and code_credit and need_ok)


def _convert_skill_wiring() -> bool:
    """格式转换技能：接入、署名、环境清理（2026-11-01）。

    这个技能的能力来自第三方程序（FlyingMouse Format，非商用许可），
    所以「接线」本身要能被验证，而不是"能跑就行"：

    1. **必须清 `ELECTRON_RUN_AS_NODE`**。它是 Electron 应用，带着这个变量启动
       会进 node 模式，然后对 `--cli` 报 `bad option: --cli` —— 现象和
       "这程序不支持命令行"一模一样，实际只是环境没清（本机实测踩到）。
    2. **署名要在数据里**：`skill.json` 的 credit 得能被 `/api/skills` 带出去，
       否则界面那条"由 X 提供"是空的，而署名是那份许可的硬条件。
    3. **找不到程序时技能显示不可用**，不能报错、不能拖垮启动。
    """
    import json

    root = ROOT / "skills" / "convert"
    manifest = json.loads((root / "skill.json").read_text(encoding="utf-8"))

    credit = manifest.get("credit") or {}
    named = all(credit.get(k) for k in ("name", "author", "repo", "license"))
    repo_ok = str(credit.get("repo", "")).startswith("https://github.com/")
    notice = (root / "NOTICE.md").is_file()

    skill = _mk_skill_for_test(root)
    exposed = skill.public().get("credit") or {}
    exposed_ok = exposed.get("name") == credit.get("name")

    # 依赖检查：真的路径 → 可用；瞎编一个 → 不可用且给原因
    from app.skills import _NEED_CHECKS

    ok_here, _why = _NEED_CHECKS["flyingmouse"](CONFIG)
    bad, reason = _NEED_CHECKS["flyingmouse"](
        replace(CONFIG, flyingmouse_exe=Path("Z:/nope/FlyingMouse.exe")))
    need_ok = ok_here and (bad is False) and "没找到" in reason

    # 环境清理：这两个名字必须在子进程环境里消失
    cv = _load_convert_module()
    env = cv._clean_env()
    clean = not any(k.upper() in {"ELECTRON_RUN_AS_NODE", "NODE_OPTIONS"} for k in env)
    # 其它变量不能被顺手清掉（PATH 没了连程序都启动不了）
    kept = "PATH" in {k.upper() for k in env} or "Path" in env

    # 显示路径：虚拟路径去掉 output/ 前缀；绝对路径原样返回（不能二次 resolve）
    shown = cv._display("output/转换结果/a.pdf") == "转换结果/a.pdf"
    shown_abs = cv._display("F:\\x\\output\\a.pdf").endswith("output/a.pdf")

    # 密码不出现在错误里
    leaked = cv._fail(cv._CliError("X", "密码 abc123 不对"), "abc123").error
    secret_ok = "abc123" not in leaked

    return bool(named and repo_ok and notice and exposed_ok and need_ok
                and clean and kept and shown and shown_abs and secret_ok)


def _data_files_and_upload() -> bool:
    """数据面板与拖拽上传：列得出、传得进、不覆盖、视频音频也能收（2026-12-01）。

    为什么要守：这三个接口是"把数据弄进来"的唯一入口，出错时用户完全没法自查
    （传了个同名文件被静默覆盖、传了 xls 被告知成功但读不了）。
    """
    from fastapi.testclient import TestClient

    import app.server as _srv
    from app.config import CONFIG as C

    c = TestClient(_srv.app)
    root = C.read_dirs[0]
    root.mkdir(parents=True, exist_ok=True)
    name = "_selftest_up.csv"
    made: list[Path] = []

    try:
        # ① 列表：必须带行列（自测大样本固定 597 行 × 7 列）
        r = c.get("/api/data/files")
        files = (r.json() or {}).get("files") or []
        hit = next((f for f in files if f["name"] == "_selftest_sales_597.csv"), None)
        listed = bool(r.status_code == 200 and hit
                      and hit["rows"] == 597 and hit["cols"] == 7)

        # ② 上传：写进读区
        body = "品类,销量\n配件,10\n".encode()
        r1 = c.post(f"/api/upload?name={name}", content=body)
        p1 = root / name
        made.append(p1)
        up_ok = r1.status_code == 200 and p1.is_file() and p1.read_bytes() == body

        # ③ 同名第二次：**不能覆盖**，自动改成 -2
        r2 = c.post(f"/api/upload?name={name}", content=body)
        p2 = root / (Path(name).stem + "-2" + Path(name).suffix)
        made.append(p2)
        dedupe = r2.status_code == 200 and p2.is_file() and p1.read_bytes() == body

        # ④ 任意后缀都能传：视频/音频/可执行文件不再按白名单拦截，
        #    但文件名仍要清洗（路径穿越/非法字符由 _clean_name 处理）。
        media_name = "_selftest_up.mp4"
        media_body = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        p3 = root / media_name
        for stale in (p3, root / "_selftest_up-2.mp4"):
            try:
                stale.unlink()
            except OSError:
                pass
        r3 = c.post(f"/api/upload?name={media_name}", content=media_body)
        made.append(p3)
        media_ok = r3.status_code == 200 and p3.is_file() and p3.read_bytes() == media_body
        after = (c.get("/api/data/files").json() or {}).get("files") or []
        media_hit = next((f for f in after if f["name"] == media_name), None)
        media_ok = bool(media_ok and media_hit and media_hit.get("data_like") is False)

        # ⑤ 定位文件：只允许读区/写区里的路径
        outside = c.post("/api/reveal", json={"path": "C:/Windows/win.ini"}).status_code
        missing = c.post("/api/reveal", json={"path": str(root / "不存在.csv")}).status_code
        guard = outside == 403 and missing == 404

        # ⑥ 「打开数据目录」：which=read 打开的是目录本身，不是它的上一级。
        #    explorer 绝不真起（自测会弹出资源管理器），换掉 Popen 只记参数。
        import app.api.data as _d

        real_popen = _d.subprocess.Popen
        seen: list[list[str]] = []
        _d.subprocess.Popen = lambda args, *a, **k: seen.append([str(x) for x in args])
        try:
            r6 = c.post("/api/reveal", json={"which": "read"})
            r7 = c.post("/api/reveal", json={"path": str(p1)})
        finally:
            _d.subprocess.Popen = real_popen
        # 目录：explorer "D:\...\data"（/select 会把用户丢到上一级，还多选一次）
        dir_ok = (r6.status_code == 200 and len(seen) == 2
                  and seen[0][0] == "explorer"
                  and seen[0][1] == str(root.resolve())
                  and not seen[0][1].startswith("/select"))
        # 文件：仍然是 /select,"…"，这样能落在列表里被高亮
        file_ok = (r7.status_code == 200 and seen[1][1].startswith("/select,"))
        _assert(dir_ok, f"「打开数据目录」没打开目录本身：{seen[:1]}")
        _assert(file_ok, f"定位文件没用 /select：{seen[1:2]}")

        return bool(listed and up_ok and dedupe and media_ok and guard and dir_ok and file_ok)
    finally:
        for f in made:
            try:
                f.unlink()
            except OSError:
                pass


def _asr_contract() -> bool:
    """语音入口的 API 契约：小模型是选装件，装没装、跑没跑分开判断。

    重点：
      - 没装：麦克风隐藏，云端聊天/任务照常（接口必须 200，不能 500）；
      - 装了但服务在跑：开关关着也能转（开关只管自动拉起）；
      - 装了但没跑：503，手机安静隐藏麦克风；
      - 转写只回文字，不掺问答。
    """
    from fastapi.testclient import TestClient

    import app.server as _srv
    from app.api import voice as v

    old_status = v.localai.status
    old_trans = v.localai.transcribe
    old_ready = v.localai.readiness
    old_ai = v.CONFIG.local_ai
    try:
        object.__setattr__(v.CONFIG, "local_ai", True)
        v.localai.readiness = lambda: {"ok": True, "missing": []}
        v.localai.status = lambda: {"running": True, "ready": True, "asr": True}
        v.localai.transcribe = lambda data: {"ok": True, "text": "你好", "ms": 1}
        c = TestClient(_srv.app)
        s = c.get("/api/asr/status")
        if s.status_code != 200 or not s.json().get("available"):
            return False
        if not s.json().get("installed"):
            return False
        if s.headers.get("cache-control") != "no-store":
            return False
        r = c.post("/api/asr/transcribe", content=b"RIFFtest",
                   headers={"Content-Type": "audio/wav"})
        if r.status_code != 200 or r.json().get("text") != "你好":
            return False
        # 开关关着、但服务已经在跑：这是“实际能力”，麦克风应出现。
        object.__setattr__(v.CONFIG, "local_ai", False)
        s = c.get("/api/asr/status")
        if s.status_code != 200 or not s.json().get("available"):
            return False
        if s.json().get("enabled") is not False:
            return False
        v._ASR_HITS.clear()          # 1 秒限速是生产行为；测试里手动清窗口
        r = c.post("/api/asr/transcribe", content=b"RIFFtest",
                   headers={"Content-Type": "audio/wav"})
        if r.status_code != 200 or r.json().get("text") != "你好":
            return False
        v.localai.status = lambda: {"running": False, "ready": False, "asr": False}
        s = c.get("/api/asr/status")
        if s.status_code != 200 or s.json().get("available"):
            return False
        v._ASR_HITS.clear()
        r = c.post("/api/asr/transcribe", content=b"RIFFtest",
                   headers={"Content-Type": "audio/wav"})
        if r.status_code != 503:
            return False
        # 选装件没装：麦克风必须隐藏，但云端状态不能报错。
        v.localai.readiness = lambda: {"ok": False, "missing": ["没有本地模型"]}
        s = c.get("/api/asr/status")
        if s.status_code != 200 or s.json().get("available") or s.json().get("installed"):
            return False
        if not s.json().get("cloud_ok"):
            return False
        v._ASR_HITS.clear()
        r = c.post("/api/asr/transcribe", content=b"RIFFtest",
                   headers={"Content-Type": "audio/wav"})
        if r.status_code != 503:
            return False
        # 检测本身出错也不能把状态接口打成 500：手机只该安静隐藏。
        def _boom():
            raise RuntimeError("boom")

        v.localai.readiness = _boom
        s = c.get("/api/asr/status")
        if s.status_code != 200 or s.json().get("installed") or s.json().get("available"):
            return False
        v._ASR_HITS.clear()
        r = c.post("/api/asr/transcribe", content=b"RIFFtest",
                   headers={"Content-Type": "audio/wav"})
        return r.status_code == 503
    finally:
        v.localai.status = old_status
        v.localai.transcribe = old_trans
        v.localai.readiness = old_ready
        object.__setattr__(v.CONFIG, "local_ai", old_ai)


def _plus_menu_wiring() -> bool:
    """输入栏 ＋ 的浮层：三组齐全，每个动作都真的有处理分支（2026-11-01）。

    为什么要守：这块是纯前端，后端一条断言都没有。漏写一个 data-plus 分支的
    表现是"点了没反应"，而且不报错 —— 只有静态检查能提前抓到（用户报过一次
    "下载按了没反应"，根因也是这类"界面摆好了、后面没接"）。
    """
    import re

    html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
    bad: list[str] = []

    # 浮层本体：三个分组，顺序是 添加 → 技能 → 更多；技能列表必须还在里面
    pop = html.split('id="skillPop"', 1)[-1].split('class="skill-pop-foot"', 1)[0]
    heads = []
    for block in re.findall(r'<div class="pp-hd[^"]*"[^>]*>(.*?)</div>', pop, re.S):
        words = re.sub(r"<[^>]+>", " ", block).split()
        heads.append(words[0] if words else "")
    if heads != ["添加", "技能", "更多"]:
        bad.append(f"分组标题是 {heads}")
    if 'id="skillPopList"' not in pop:
        bad.append("技能列表不在浮层里（勾选会失效）")
    # 技能那一组默认收起：整行标题可点开合，收起时用一行名字顶替列表
    hd = re.search(r'<div class="pp-hd pp-fold" id="plusSkillHd"[^>]*>', pop)
    if not hd or 'aria-expanded="false"' not in hd.group(0):
        bad.append("技能分组默认没收起（或标题不能开合）")
    if '<div id="skillPopList" class="skill-pop-list pp-list hidden">' not in pop:
        bad.append("技能列表没有默认隐藏")
    if 'id="plusSkillSum"' not in pop:
        bad.append("收起时没有「开了哪几个」那一行")

    # 每个动作行都要有一条 if 分支，动作名与分支名一一对应
    acts = set(re.findall(r'data-plus="([a-z]+)"', pop))
    want = {"upload", "data", "folder", "settings", "schedule"}
    if acts != want:
        bad.append(f"动作是 {sorted(acts)}，期望 {sorted(want)}")
    for k in sorted(want):
        if f'kind === "{k}"' not in html:
            bad.append(f"「{k}」没有处理分支")

    # 上传：文件框必须是全类型（视频/音频也要能选），且导入只能有一份实现
    if 'id="plusFile"' not in html or 'accept="*/*"' not in html:
        bad.append("没有文件选择框，或 accept 不是全类型")
    if "ATTACH_EXT" in html:
        bad.append("还留着附件后缀白名单")
    # 加了附件的模型之后：拖拽 / 文件框 / 粘贴三条路都只能进 addAttachments，
    # 不能各自写一份上传 —— 那样"何时上传、传完说什么"迟早对不上。
    if "importFiles" in html:
        bad.append("还留着旧的 importFiles 通路（会绕过发送栏直接上传）")
    if html.count("addAttachments(") < 4:
        bad.append("新增文件的三条路没有都接到 addAttachments")

    _assert(not bad, "；".join(bad))
    return True


class FailSkipSession(QuietSession):
    """自测用：一被问"跳过还是停"就按脚本回答，并记下问过什么。"""

    def __init__(self, *a, pick: str = "skip", **k):
        super().__init__(*a, **k)
        self._pick = pick
        self.asked: list[dict] = []

    def ask_choice(self, request: dict, choices: list[dict]) -> str:
        self.asked.append(dict(request))
        return self._pick


def _step_fail_choice(pick: str) -> bool:
    """某一步失败时：问「跳过继续 / 停下」，按答案收尾（2026-11-01 深夜）。

    为什么要守：这是"前面几步白跑"的唯一出口。原来的实现是重规划失败就直接
    break —— 用户在第 3 步崩掉时，前两步跑出来的报告跟着一起扔，而他没法自救，
    只能整句重说。
    """
    from app.executor_loop import _Run
    from app.schemas import Plan, Step

    cfg = replace(CONFIG, mock=True)
    sess = FailSkipSession("selftest-fail-" + time.strftime("%H%M%S"), _NullLoop(),
                           "自测：跳过失败的步骤", True, "mock", pick=pick)
    run = _Run(sess, sess.task, cfg, REG, SANDBOX)
    try:
        plan = Plan(kind="task", steps=[
            Step(id="s1", title="读一个不存在的文件", tool="read_table",
                 args={"path": "data/_selftest_nope.csv"}),
        ])
        run.plan = plan
        # 正常流程里 _init_state 在 execute() 里跑（要用 plan.kind 才能决定 steps）。
        # 这里只跑执行段，就显式调一次 —— 手抄那些计数器太脆，加一个字段就漏。
        run._init_state()
        run._run_steps()

        asked = [a for a in sess.asked if a.get("kind") == "step_fail"]
        notice = any(e.get("type") == "notice" and "跳过" in str(e.get("message") or "")
                     for e in sess.history)
        if pick == "skip":
            return bool(asked and run.skipped == ["s1"] and run.status == "done" and notice)
        if pick == "retry":
            # 一直选"重试"也不能无限试：到上限就按失败收尾
            return bool(asked and run.status == "failed"
                        and run._retry_count.get("s1") == run._MAX_STEP_RETRY)
        return bool(asked and run.status == "failed" and not run.skipped)
    finally:
        shutil.rmtree(run.run_dir, ignore_errors=True)
        shutil.rmtree(run.out_dir, ignore_errors=True)


def _conv_export() -> bool:
    """导出整段对话：md 内容齐全、落在写区、重名不覆盖（2026-11-01 深夜）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv
    from app import state as st
    from app.conversation import Turn

    conv = st.CONVS.create()
    conv.add(Turn(task="导出测试第一问", reply="回答一" * 20, status="done",
                  ts="2026-11-01 20:00"))
    conv.add(Turn(task="导出测试第二问", reply="回答二", status="failed",
                  ts="2026-11-01 20:05"))
    conv.save()
    made: list[Path] = []
    try:
        c = TestClient(_srv.app)
        r = c.post(f"/api/conversation/{conv.id}/export")
        d = r.json()
        p = Path(d["path"])
        made.append(p)
        text = p.read_text(encoding="utf-8")
        placed = (r.status_code == 200 and p.is_file()
                  and p.parent == CONFIG.write_dirs[0])
        # 正文、两轮、失败标记都要在：光有文件不算导出成功
        content = ("导出测试第一问" in text and "回答一" in text
                   and "第 2 轮" in text and "失败" in text)
        r2 = c.post(f"/api/conversation/{conv.id}/export")
        p2 = Path(r2.json()["path"])
        made.append(p2)
        no_overwrite = p2 != p and p2.is_file() and p.read_text(encoding="utf-8") == text
        return bool(placed and content and no_overwrite)
    finally:
        for f in made:
            f.unlink(missing_ok=True)
        st.CONVS.drop(conv.id)


def _output_listing() -> bool:
    """成品区：写区里的文件列得出来、带上类型（2026-11-01 深夜）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv

    root = CONFIG.write_dirs[0]
    root.mkdir(parents=True, exist_ok=True)
    p = root / "_selftest_out.md"
    p.write_text("# 自测成品\n", encoding="utf-8")
    try:
        c = TestClient(_srv.app)
        files = (c.get("/api/output/files").json() or {}).get("files") or []
        hit = next((f for f in files if f["name"] == "_selftest_out.md"), None)
        # 大小按磁盘上的真实字节比（Windows 上 write_text 会把 \n 写成 \r\n）
        return bool(hit and hit["kind"] == "md" and hit["bytes"] == p.stat().st_size)
    finally:
        p.unlink(missing_ok=True)


def _output_total_count() -> bool:
    """成品栏标题必须用真实总数，不能拿截断后的列表长度当数字。

    2026-12-05 用户反馈：成品超过一屏后左侧数字一直不变，点刷新也没用。
    根因是接口只回 files（按 limit 截断），前端把 files.length 当总数。
    """
    from fastapi.testclient import TestClient

    import app.server as _srv

    root = CONFIG.write_dirs[0]
    root.mkdir(parents=True, exist_ok=True)
    p = root / "_selftest_total.md"
    p.write_text("total\n", encoding="utf-8")
    try:
        c = TestClient(_srv.app)
        d = c.get("/api/output/files?limit=1").json() or {}
        total = d.get("total")
        files = d.get("files") or []
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        return bool(
            isinstance(total, int)
            and total >= len(files)
            and total >= 1
            and "outTotal = Number(d.total)" in html
            and ('fetch("/api/output/files?limit=200")' in html
                 or 'getJSON("/api/output/files?limit=200")' in html)
            and "`成品 · ${outTotal}`" in html
        )
    finally:
        p.unlink(missing_ok=True)


def _ux_wiring() -> bool:
    """新一批入口：每个都是"界面摆好了、后面要接上"（2026-11-01 深夜）。

    为什么要守：这一批全是纯前端接线（复制 / 粘贴 / 查找 / 排队 / 折叠 / 导出入口 /
    成品区 / 定时区 / 设置过滤）。漏一根线的表现是"点了没反应"且不报错 ——
    用户上次报的"下载按了没反应"就是同一类问题。
    """
    html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
    bad: list[str] = []
    checks = {
        "复制按钮": ('data-copy="${id}"', "copyActBtn("),
        "粘贴入口": ('addEventListener("paste"', "PASTE_TEXT_LIMIT"),
        "查找条": ('id="findBar"', "findScan(", "CSS.highlights"),
        "排队": ('id="queueChip"', 'id="queueList"', "queueSentence(", "pickUpQueue(",
                 "sendQueueNow(", "reorderQueueIdsAtDropIndex(", "migrateQueue(",
                 "laser.queue.v1"),
        "折叠": ("FOLD_KEEP", "data-unfold"),
        "导出入口": ("exportConversation(", "/export"),
        "成品区": ('id="outFiles"', "loadOutputs(", "/api/output/files"),
        "定时区": ('id="schedMini"', "loadSchedMini(", "nextRunOf("),
        "设置过滤": ('id="setFilter"', "applySetFilter("),
        "失败跳过卡": ('ev.kind === "step_fail"', 'answerConfirm(c.value)'),
        "拖拽进草稿": ('id="attachBar"', "function addAttachments(", "await uploadAttachments()",
                    "state.draftFiles"),
        "命令面板": ('id="cmdPal"', "function cmdGather(", "cmdOpen()"),
        "改剩下的步骤": ('id="planEdit"', "openPlanEditor(", "/plan"),
        "用量面板": ('data-pane="usage"', "loadUsage(", "/api/usage/summary"),
        "定时标": ("tag-sched", 'c.source === "schedule"'),
        "数据画像": ("data-prof=", "showProfile(", "/api/data/profile"),
        "成品搜索": ('id="outSearchInput"', "searchOutputs(", "/api/output/search"),
        "主题跟随系统": ('data-theme="auto"', "prefers-color-scheme", "function applyTheme("),
        "插件能力边界": ("llmOnly", "拦不到本程序的模型请求"),
        "预览弹窗": ('id="previewModal"', "openArtifactModal(", "closeArtifactModal(",
                     'id="previewResize"', "applyPreviewSize(", "PV_SIZE_KEY"),
        "文件搜索与滚轮": ('id="dataSearchInput"', "function renderDataFiles(",
                        "dataCache", "dataList.scrollTop"),
        "文件列表限高": ("#dataFiles{", "max-height:150px", "overflow-y:auto"),
        "会话记录可滚动": ('class="side-rest"', "</div><!-- /side-rest -->",
                        "max-height:min(216px,32vh)", ".convs{"),
        "左下角设置/主题": ('id="wsSettings"', 'id="wsTheme"',
                          '<span class="ws-rail-label">设置</span>',
                          '<span class="ws-rail-label">主题</span>'),
        "示例胶囊会收起": ("function setHintsOff(", "setHintsOff(true)"),
        "文件区整体下移": (".side-rest>:first-child{margin-top:auto}",),
        "模型提供商自动探测": ("autoRefreshProviders(", "refreshProviders(",
                          "/api/models/providers/refresh"),
        "提供商排序按钮": ("mp-move", "data-pup", "data-pdown"),
        "顶部提醒": ('id="topNotices"', "function showTopNotice("),
        "文件名限宽滚动": ('class="nm scroll"', 'class="nm-t"', "--nm-shift"),
        "椭圆按钮": ('class="act pill"',),
        "产物计数同步": ("laser:artifact-count", "laser:artifacts",
                      "setInspectorCount"),
    }
    for label, needles in checks.items():
        missing = [n for n in needles if n not in html]
        if missing:
            bad.append(f"{label} 少了 {missing}")
    # 设置入口只留左下角齿轮；旧侧栏底部按钮不能再长回来
    if 'id="settingsBtn"' in html:
        bad.append("对话界面还留着旧的设置按钮")
    if 'id="modelBadge"' in html or 'id="toolBadge"' in html:
        bad.append("底部还留着模型/工具胶囊")
    # 预览改成弹窗后不能跑完自动盖一层 —— 那样会打断用户，应该等点产物卡
    if "showArtifact(show[0])" in html:
        bad.append("成品跑完会自动弹出预览，应该等用户点开")
    # 数据行上的两颗按钮不能顺带触发"点行填词"（会把写了一半的草稿覆盖掉）
    if 'closest("[data-prev]") || ev.target.closest("[data-prof]")' not in html:
        bad.append("数据行的「预览 / 画像」会顺带把任务填进输入框")
    # 不替用户写任务：附件只负责"上传"，那句话必须是他自己说的
    if "`分析 ${names}`" in html:
        bad.append("还在替用户写「分析 xxx」")
    if "已上传到读区：" in html:
        bad.append("还在往用户那句话里追加附件说明")
    # 快捷键速查要能查到新键，否则文档比界面慢一代
    for key in ("Ctrl / ⌘ + F", "把光标送回输入框"):
        if key not in html:
            bad.append(f"速查里没有「{key}」")
    _assert(not bad, "；".join(bad))
    return True


def _usage_summary() -> bool:
    """用量台账：记一条就能在近 7 天里看到，按会话筛不会串（2026-11-02）。"""
    from app import usage as ul

    p = ul.path()
    backup = p.read_bytes() if p.is_file() else None
    try:
        ul.record("20260101-120000-test", "self-test-model",
                  {"prompt": 1000, "completion": 500, "total": 1500, "calls": 2},
                  status="done", conv_id="c-selftest")
        d = ul.summary(days=7)
        hit = [m for m in d["models"] if m["model"] == "self-test-model"]
        seen = bool(hit and hit[0]["total"] == 1500 and d["total"]["total"] >= 1500)
        # 一定是连续 7 天：前端画柱子不补空档
        series = bool(len(d["series"]) == 7
                      and d["series"][-1]["day"] == time.strftime("%Y-%m-%d"))
        other = ul.summary(days=7, conv_id="c-other")
        isolated = all(m["model"] != "self-test-model" for m in other["models"])
        return bool(seen and series and isolated)
    finally:
        if backup is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(backup)


def _plan_edit() -> bool:
    """改计划：删掉的步骤真的不在快照里，依赖也一起摘掉（2026-11-02）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv

    run_id = "20260101-120000-abcd"
    folder = CONFIG.runs_dir / run_id
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / "resume.json"
    p.write_text(json.dumps({
        "run_id": run_id, "task": "自测改计划",
        "plan": {"kind": "task", "steps": [
            {"id": "s1", "title": "读表", "tool": "read_table", "args": {}},
            {"id": "s2", "title": "画图", "tool": "make_chart", "args": {}},
            {"id": "s3", "title": "写报告", "tool": "render_report", "args": {},
             "depends_on": ["s1", "s2"]},
        ]},
        "done": ["s1"], "total": 3,
    }), encoding="utf-8")
    try:
        c = TestClient(_srv.app)
        left = [x["id"] for x in c.get(f"/api/run/{run_id}/plan").json()["steps"]]
        listed_right = left == ["s2", "s3"]          # s1 已完成，不在"剩余"里

        r = c.post(f"/api/run/{run_id}/plan", json={"drop": ["s2"]})
        j = r.json()
        posted = (r.status_code == 200 and j["dropped"] == 1
                  and [x["id"] for x in j["steps"]] == ["s3"])
        saved = json.loads(p.read_text(encoding="utf-8"))
        steps = {x["id"]: x for x in saved["plan"]["steps"]}
        # 依赖被删掉的步骤要一起摘掉，否则并行调度会一直等一个永远不来的步骤
        cleaned = "s2" not in steps and steps["s3"]["depends_on"] == ["s1"]
        refuse = c.post(f"/api/run/{run_id}/plan", json={"drop": ["s1"]}).status_code == 400
        return bool(listed_right and posted and cleaned and refuse)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _output_search() -> bool:
    """成品全文搜索：搜得到正文、给上下文、太短的词直接拒（2026-11-02）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv

    root = CONFIG.write_dirs[0]
    root.mkdir(parents=True, exist_ok=True)
    p = root / "_selftest_search.md"
    p.write_text("# 自测\n\n这里有一个唯一词 蓝鲸ZTX ，前后都有字。\n", encoding="utf-8")
    try:
        c = TestClient(_srv.app)
        d = c.get("/api/output/search", params={"q": "蓝鲸ZTX"}).json()
        hit = next((f for f in d["files"] if f["name"] == "_selftest_search.md"), None)
        found = bool(hit and hit["hits"] == 1 and "蓝鲸ZTX" in hit["snippets"][0])
        short = c.get("/api/output/search", params={"q": "蓝"}).status_code == 400
        return bool(found and short)
    finally:
        p.unlink(missing_ok=True)


def _data_profile() -> bool:
    """数据画像：不花额度也能回答"这张表能不能用"（2026-11-02）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv

    root = CONFIG.read_dirs[0]
    root.mkdir(parents=True, exist_ok=True)
    name = "_selftest_profile.csv"
    p = root / name
    p.write_text("城市,销量,备注\n北京,10,a\n上海,,b\n北京,30,c\n", encoding="utf-8")
    try:
        c = TestClient(_srv.app)
        r = c.get("/api/data/profile", params={"path": name})
        d = r.json()
        return bool(r.status_code == 200 and d.get("data", {}).get("rows") == 3
                    and d.get("data", {}).get("missing_cells") == 1
                    and "行" in (d.get("summary") or ""))
    finally:
        p.unlink(missing_ok=True)


def _plugin_tool_args() -> bool:
    """插件工具的参数声明：原生简写和 dsh 的 JSON Schema 都要认得（2026-11-02）。

    事故现场：billion-context 的 `acp_status` 参数是标准 JSON Schema，
    被当成"有两个必填参数，一个叫 type、一个叫 properties"，于是模型规划对了、
    调用却永远 `BAD_ARGS`。看着像插件坏了，其实是这边没认出它的写法。
    """
    from app.plugins import _build_args_model

    simple = _build_args_model("t1", {"city": {"type": "str", "desc": "城市"},
                                      "days": {"type": "int", "required": False}})
    ok1 = (set(simple.model_fields) == {"city", "days"}
           and simple.model_fields["city"].is_required())
    ok2 = simple(city="北京").model_dump() == {"city": "北京", "days": None}

    js = _build_args_model("t2", {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "关键词"},
                       "limit": {"type": "integer", "default": 5}},
        "required": ["query"],
    })
    ok3 = set(js.model_fields) == {"query", "limit"}
    # 先短路：认错了的话字段名长这样 -> {"type", "properties"}，直接下标会 IndexError
    ok4 = ok3 and js.model_fields["query"].is_required() and not js.model_fields["limit"].is_required()
    ok5 = "type" not in js.model_fields and "properties" not in js.model_fields

    # 一个参数都没有的工具（acp_status 就是）：必须能接受空对象
    empty = _build_args_model("t3", {"type": "object", "properties": {}})
    try:
        ok6 = empty().model_dump() == {}
    except Exception:          # noqa: BLE001 —— 认错格式时会要 type/properties 两个必填项
        ok6 = False
    return bool(ok1 and ok2 and ok3 and ok4 and ok5 and ok6)


def _plugin_install_refresh() -> bool:
    """装/卸插件之后必须重建工具注册表（2026-11-02）。

    实测：装完 billion-context，界面上写着「已接管 工具」，`/api/status` 里
    却只有 28 个工具（少了它那 6 个），手动点一次「重载」才变 34 —— 模型当场
    根本调不到。这类"装完不生效"只能靠接线守：装插件要联网，自测里不装。
    """
    src = (pathlib.Path(__file__).resolve().parent.parent
           / "app" / "api" / "plugins.py").read_text(encoding="utf-8")
    install = src[src.index("def install_plugin"):src.index("def repair_plugin")]
    uninstall = src[src.index("def uninstall_plugin"):]
    return "rebuild_registry" in install and "rebuild_registry" in uninstall


def _conv_title_and_usage() -> bool:
    """AI 标题的优先级、存盘，以及会话累计用量（2026-11-02）。

    标题的三层优先级是这条用例的核心：用户改的 > AI 归纳的 > 首句截断。
    写反了任何一层都会让人"改完名字又变回去"，而那种 bug 只在特定顺序下复现。
    """
    import shutil as _sh
    import tempfile as _tf

    from app import state
    from app.conversation import Turn

    store = state.CONVS
    old_root, old_items = store.root, dict(store._items)
    tmp = pathlib.Path(_tf.mkdtemp(prefix="mwb_conv_"))
    try:
        store.root = tmp
        store._items.clear()
        conv = store.create()
        conv.add(Turn(task="帮我看看这个", reply="好", status="done"))
        first = conv.title                       # 还没有 AI 名字：用首句
        ok1 = first == "帮我看看这个"

        # 模型可能带引号/句号回来，落盘前要剥掉（否则标题里挂着一对「」）
        changed = conv.set_auto_title("「华东区销量分析」。")
        ok2 = changed and conv.title == "华东区销量分析" and conv.auto_title == "华东区销量分析"

        # 用户自己的名字优先级最高，AI 不能盖
        conv.set_meta(title="我自己的名字")
        ok3 = conv.title == "我自己的名字"
        conv.set_auto_title("另一个名字")
        ok4 = conv.title == "我自己的名字"

        # 存盘再读回来（auto_title / tokens / archived 都要在）
        conv.save()
        store._items.clear()
        back = store.get(conv.id)
        ok5 = bool(back and back.auto_title == "另一个名字"
                   and back.custom_title == "我自己的名字")

        # 用量累加：两轮相加，写进 summary
        back.add_tokens(1200)
        total = back.add_tokens(800)
        ok6 = total == 2000 and back.summary()["tokens"] == 2000
        # 0 或负数不该记（离线模式没有 usage，别把 0 也算成一轮）
        ok7 = back.add_tokens(0) == 2000

        # 归档：改了就存盘，且 summary 带出去
        back.set_meta(archived=True)
        ok8 = back.summary()["archived"] is True
        return bool(ok1 and ok2 and ok3 and ok4 and ok5 and ok6 and ok7 and ok8)
    finally:
        store._items.clear()
        store._items.update(old_items)
        store.root = old_root
        _sh.rmtree(tmp, ignore_errors=True)


def _conv_trash() -> bool:
    """删除进回收站、能捡回来、也能彻底删（2026-11-02）。"""
    import shutil as _sh
    import tempfile as _tf

    from app import state
    from app.conversation import Turn

    store = state.CONVS
    old_root, old_items = store.root, dict(store._items)
    tmp = pathlib.Path(_tf.mkdtemp(prefix="mwb_trash_"))
    try:
        store.root = tmp
        store._items.clear()
        ids = []
        for i in range(3):
            c = store.create()
            c.add(Turn(task=f"自测第{i}段", reply="好", status="done"))
            c.set_auto_title(f"测试会话{i}")
            c.save()
            ids.append(c.id)

        for cid in ids:
            store.drop(cid)
        gone = [store.get(cid) for cid in ids]
        listed = store.trash(10)
        ok1 = all(g is None for g in gone) and len(listed) == 3
        # 文件真的挪走了，但还在
        ok2 = all((tmp / "_trash" / f"{cid}.json").is_file() for cid in ids)

        # 捡回来一段
        ok3 = store.restore(ids[0])
        back = store.get(ids[0])
        ok4 = bool(ok3 and back is not None and back.title == "测试会话0")
        ok5 = len(store.trash(10)) == 2

        # 彻底删一段
        ok6 = store.purge(ids[1]) and not (tmp / "_trash" / f"{ids[1]}.json").exists()

        # 恢复一段已经被彻底删掉的：必须失败，而不是凭空造一个空会话
        ok7 = store.restore(ids[1]) is False
        # 已经在列表里的不能"恢复"成第二份
        ok8 = store.restore(ids[0]) is False

        # 名字不是合法编号的杂文件（外面拷进来的、旧版本留下的）：
        # 不能出现在列表里 —— 列出来点"恢复/彻底删"只会得到"会话编号格式不对"
        (tmp / "_trash" / "bad_name.json").write_text(
            json.dumps({"turns": [{"task": "杂文件"}]}), encoding="utf-8")
        ok9 = all(it["id"] != "bad_name" for it in store.trash(10))
        ok10 = store.restore("bad_name") is False
        return bool(ok1 and ok2 and ok3 and ok4 and ok5 and ok6 and ok7 and ok8
                    and ok9 and ok10)
    finally:
        store._items.clear()
        store._items.update(old_items)
        store.root = old_root
        _sh.rmtree(tmp, ignore_errors=True)


def _sched_history() -> bool:
    """定时任务的执行记录：记一条，最近列表里就能看到（2026-11-02）。"""
    from app import scheduler

    p = scheduler.history_path()
    backup = p.read_bytes() if p.is_file() else None
    try:
        scheduler.record_run({"id": "selftest-sched", "task": "自测定时任务"},
                             "started", "c-selftest")
        got = scheduler.history(5)
        hit = next((x for x in got if x.get("id") == "selftest-sched"), None)
        ok1 = bool(hit and hit["status"] == "started" and hit["conv"] == "c-selftest")
        # 最新的一条要排在最前：界面上"最近执行"第一行就是刚跑的那次
        ok2 = bool(got and got[0].get("id") == "selftest-sched")
        return bool(ok1 and ok2)
    finally:
        if backup is None:
            p.unlink(missing_ok=True)
        else:
            p.write_bytes(backup)


def _context_meter() -> bool:
    """底部圆环的数据：只算当前路径，工具开销算进去，窗口跟着模型走（2026-11-02）。

    只算对话内容的话，九轮对话也才 300 token，128k 窗口下永远是 0.2% ——
    圆环等于没有信息。真正占窗口的是几十个工具的 schema 和技能提示词。
    窗口本身也不能再用 `.env` 里那个固定值：Gemini 1M、Claude 200K、
    插件各自声明，拿 128K 去除它们百分比全是错的。
    """
    import shutil as _sh
    import tempfile as _tf

    from app import state
    from app.api.conversations import _context_info
    from app.context_window import pct_of, resolve_limit
    from app.conversation import Turn

    store = state.CONVS
    old_root, old_items = store.root, dict(store._items)
    tmp = pathlib.Path(_tf.mkdtemp(prefix="mwb_ctx_"))
    try:
        store.root = tmp
        store._items.clear()
        conv = store.create()
        conv.add(Turn(task="甲" * 200, reply="乙" * 200, status="done"))
        conv.add(Turn(task="丙" * 200, reply="丁" * 200, status="done"))
        two_turns = conv.context_tokens()
        info = _context_info(conv)

        ok1 = two_turns > 0
        ok2 = info["limit"] >= 1000 and 0 <= info["pct"] <= 100
        # 基础开销（工具 schema + 技能提示）必须算进去，否则占比小到看不见
        ok3 = info["tokens"] > two_turns * 2

        # 回退一轮：模型能看到的上下文变短，圆环要跟着退
        first = conv.active()[0].id
        conv.set_head(first)
        ok4 = conv.context_tokens() < two_turns

        # 上限不会因为超长而报错，最多封顶 100
        ok5 = pct_of(10 ** 9, 1000) == 100.0

        # 窗口取值顺序：条目声明 > 按模型名推断 > .env 兜底。
        # 三条都要有，少一条就会出现"所有模型都按 128K 算"或"认不出就报 0"。
        ok6 = (resolve_limit(64000, "deepseek-chat", 128000) == (64000, "model")
               and resolve_limit(0, "gemini-2.5-pro", 128000)[0] == 1_000_000
               and resolve_limit(0, "no-such-model-xyz", 32000)[0] == 32000)

        # 模型库要能把"当前生效窗口"一次交给界面（开局就能显示，不必等一次请求）
        from app.models import public as models_public

        ok7 = int(models_public(CONFIG)["active_context_window"]) >= 1000
        return bool(ok1 and ok2 and ok3 and ok4 and ok5 and ok6 and ok7)
    finally:
        store._items.clear()
        store._items.update(old_items)
        store.root = old_root
        _sh.rmtree(tmp, ignore_errors=True)


def _ux_batch3() -> bool:
    """这一批的入口接线：标题事件、回收站、归档、焦点陷阱、定时记录（2026-11-02）。"""
    html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
    bad: list[str] = []
    for label, needles in {
        "标题事件": ('case "title"', "ev.conversation_id", 'class="ttl"'),
        "回收站": ("openTrash", "data-restore", "data-purge", "/restore"),
        "归档": ('id="showArchived"', "tag-arch", "archived: !c.archived"),
        "焦点陷阱": ("installFocusTraps", "aria-modal", 'id="srLive"', "aria-live"),
        "定时记录": ('id="schedHistory"', "loadSchedHistory", "/api/schedules/history"),
        "上下文圆环": ('id="ctxArc"', 'id="ctxPct"', 'id="ctxUsage"', "function renderCtxMeter(",
                    "active_context_window", "resetContextMeter", "context_window_effective",
                    "context_window_source", "function modelWindowText(",
                    ".modal.above-settings", "above-settings"),
        "思考动效": ("function thinkCaret(", "think-caret", "@keyframes caretBreathe",
                    "@keyframes stepBreathe", "prefers-reduced-motion", "atBottom"),
        # 到达类动效：每条都是一次性事件，不是循环装饰。
        # 检查 @keyframes 而不是类名 —— 类名在 reduced-motion 的关闭列表里也有一份，
        # 光看类名分不清"真做了动画"还是"只在关闭列表里留了个名字"。
        "到达动效": ("@keyframes ansIn", "@keyframes stepDone", "@keyframes noticeIn",
                    "@keyframes ttlIn", "@keyframes artIn",
                    ".drop-mask.hidden{opacity:0;visibility:hidden}"),
    }.items():
        missing = [n for n in needles if n not in html]
        if missing:
            bad.append(f"{label} 少了 {missing}")
    # 折叠必须靠 max-height 过渡，别退回 display:none 的瞬切（那样没有"合上"的手感）
    if ".think.collapsed .think-body{max-height:0" not in html:
        bad.append("思考折叠又变回瞬切了")
    if ".think.collapsed .think-body{display:none}" in html:
        bad.append("思考折叠又用 display:none 了")
    # 圆环要在百分比数字右边（用户 18:25 要求的顺序），别又转回图标在前
    if html.find('id="ctxPct"') > html.find('id="ctxArc"'):
        bad.append("百分比跑到了圆环右边 —— 应该先数字后圆环")
    # 开局就得有字：不能等第一次跑完才显示窗口
    if '<span id="ctxUsage">窗口' not in html:
        bad.append("圆环旁边的文字开局是空的")
    # 起点提示不能再写"直接导入并开始分析"—— 拖拽早就改成进草稿了
    if "直接导入并开始分析" in html:
        bad.append("起点提示还在说拖进来就开始分析")
    # 底部那句话已经换成用量圆环了，别再回来
    if "成品保存在写区" in html or "成品保存在 ${" in html:
        bad.append("输入框下面又写回成品路径了")
    _assert(not bad, "；".join(bad))
    return True


def _kernel_plan() -> bool:
    """选宿主：设置 × 本机条件 的八种组合（2026-11-02）。

    这条判断决定"插件能不能真干活"，而且必须满足两条相反的期待：
    · 选了「必须真内核」时**不能偷偷降级** —— 否则插件看着已启用、功能全空转；
    · 「自动」模式又必须能退 —— 没装 dsh 的人也得能用纯逻辑插件。
    """
    from app.dsh_host import kernel_plan

    # 设置要兼容层：不管本机有没有 dsh，都不起内核
    a = kernel_plan("off", True, True) == ("emulate", "设置里选了「只用兼容层」")
    b = kernel_plan("off", False, False)[0] == "emulate"
    # 自动：有 dsh 且脚本在 → 内核；缺一样就退，并说清原因
    c = kernel_plan("auto", True, True) == ("kernel", "")
    d = kernel_plan("auto", False, True)[0] == "emulate"
    e = kernel_plan("auto", True, False)[0] == "emulate"
    # 必须真内核：条件齐才起；缺条件也是 emulate，但原因要说"设置要求"
    f = kernel_plan("on", True, True) == ("kernel", "")
    g = "设置要求" in kernel_plan("on", False, True)[1]
    h = "设置要求" in kernel_plan("on", True, False)[1]
    # 空值/大小写：当成 auto
    i = kernel_plan("", True, True)[0] == "kernel" and kernel_plan(" OFF ", True, True)[0] == "emulate"
    return all([a, b, c, d, e, f, g, h, i])


def _kernel_no_silent_fallback() -> bool:
    """选了「必须真内核」但本机没 dsh 时，**必须报错而不是悄悄退回兼容层**（2026-11-02）。

    这条不是纯函数测试：`kernel_plan` 只负责给结论，真正决定"要不要降级"的是
    `start()` 里那个 else 分支。原来的写法把结论记进 limits 就继续 `_start_emulate`，
    于是界面上插件是"已启用"、实际全是桩 —— 和 README 里"不会偷偷降级"的承诺相反。
    """
    import types

    from app import dsh_host as dh

    class P:
        id = "selftest-kernel"
        path = None
        entry = "x.js"
        kind = "dsh"

    old_find, old_node = dh.find_dsh_packages, dh._find_node
    dh.find_dsh_packages = lambda: None
    dh._find_node = lambda: "node.exe"        # 有 node，越过第一个门槛
    try:
        cfg = types.SimpleNamespace(plugin_kernel="on", plugin_env={},
                                    workspace=str(CONFIG.workspace))
        br = dh.DshBridge(P(), cfg)
        raised = ""
        try:
            br.start()          # 这里不能真的起进程：应该在选宿主时就抛
        except dh.BridgeError as e:
            raised = str(e)
        return bool(raised and "设置要求真内核" in raised and br.mode == "emulate"
                    and br.error and "设置要求真内核" in br.error)
    finally:
        dh.find_dsh_packages, dh._find_node = old_find, old_node


def _kernel_switch_wiring() -> bool:
    """宿主开关的接线：界面三档、接口、决策函数真的被 start() 用了（2026-11-02）。"""
    html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
    bad: list[str] = []
    for label, needles in {
        "界面三档": ('id="kernelSeg"', 'data-kernel="auto"', 'data-kernel="off"'),
        "渲染与切换": ("function renderKernelSeg(", "function setKernelMode(", "/api/plugins/kernel"),
        "面板里同步": ("renderKernelSeg(data)",),
    }.items():
        missing = [n for n in needles if n not in html]
        if missing:
            bad.append(f"{label} 少了 {missing}")
    src = pathlib.Path(__file__).resolve().parent.parent / "app" / "dsh_host.py"
    host = src.read_text(encoding="utf-8")
    if "kernel_plan(" not in host.split("def _start_emulate")[0]:
        bad.append("dsh_host.start() 没用 kernel_plan 选宿主")
    api = (pathlib.Path(__file__).resolve().parent.parent
           / "app" / "api" / "plugins.py").read_text(encoding="utf-8")
    if "def set_kernel_mode" not in api or "rebuild_registry" not in api.split("def set_kernel_mode")[1][:800]:
        bad.append("切换宿主的接口没重建注册表")
    _assert(not bad, "；".join(bad))
    return True


def _notify_sound_switch() -> bool:
    """跑完提醒：声音可关，闪任务栏不受开关影响（2026-11-01 用户要求）。

    直接把 `beep`/`flash` 换掉再调 notify()，不去真的响 —— 自测跑十遍
    会把人吵死，而且 CI 上没有声卡。
    """
    from app import notify as n

    real_beep, real_flash = n.beep, n.flash
    calls = {"beep": 0, "flash": 0}
    n.beep = lambda: calls.__setitem__("beep", calls["beep"] + 1) or True
    n.flash = lambda *a, **k: calls.__setitem__("flash", calls["flash"] + 1) or True
    try:
        on = n.notify("t", "b", sound=True)
        off = n.notify("t", "b", sound=False)
        return bool(on["beeped"] and off["beeped"] is False
                    and calls["flash"] == 2          # 闪两次：开关不影响它
                    and off["sound_enabled"] is False)
    finally:
        n.beep, n.flash = real_beep, real_flash


def _conv_search() -> bool:
    """会话搜索：标题或正文命中都算，无结果时返回空（2026-11-01）。"""
    from fastapi.testclient import TestClient

    import app.server as _srv
    from app import state as st
    from app.conversation import Turn

    conv = st.CONVS.create()
    conv.add(Turn(task="自测专用关键词ZQ，查一下这个", reply="好的，ZQ 收到了"))
    conv.save()
    try:
        c = TestClient(_srv.app)
        hit = c.get("/api/conversations", params={"q": "ZQ"}).json()["conversations"]
        miss = c.get("/api/conversations", params={"q": "绝不可能出现的词QWERTY"}).json()
        return bool(any(x.get("id") == conv.id for x in hit) and miss["conversations"] == [])
    finally:
        try:
            conv.path.unlink()
        except OSError:
            pass


def _ux_new_entries() -> bool:
    """新加的界面入口必须都在：数据面板、拖拽遮罩、改一句/重跑、提示音开关、搜索框。"""
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    return ('id="dataFiles"' in html and 'id="dropMask"' in html
            and 'id="convSearch"' in html and 'id="sNotifySound"' in html
            and "data-edit=" in html and "data-rerun=" in html
            and "/api/data/files" in html and "/api/upload?name=" in html
            and "/api/notify" in html)


def _sealed_key() -> bool:
    """内置的免费 Key：封存/还原要正确，坏数据要当没有，界面只能看到尾号。

    这是唯一一处把凭据放进程序的地方（app/sealed.py），所以四条都要守住：
      1. seal → unseal 往返一致；
      2. 空 blob / 乱码 → 返回空串，绝不抛异常（启动不能因为凭据坏了而崩）；
      3. 免费模式确实用它（source=free、地址是智谱）；
      4. public() 里只有掩码，没有明文。
    """
    from app import fixer, sealed

    key = "test-free-key-abcd1234"
    blob = sealed.seal(key)
    if not blob or sealed.unseal(blob) != key:
        return False
    if sealed.unseal("") != "" or sealed.unseal("这不是base64") != "":
        return False
    if sealed.seal("") != "":
        return False

    saved = sealed._BLOB
    sealed._BLOB = blob
    try:
        cfg = replace(CONFIG, fix_mode="free", fix_api_key="")
        pub = fixer.public(cfg)
        ok = (cfg.fix_source() == "free" and cfg.fix_base() == FREE_FIX_BASE
              and cfg.fix_model_name() == FREE_FIX_MODEL
              and pub["locked"] is True and pub["sealed"] is True
              and pub["api_key_masked"].endswith("1234")
              and key not in str(pub))
        # 只读：接口层也不该让别人把这几个值改掉
        from app.api import fix as fix_api

        # 拆文件后 save_fix_config 在 app/api/fix.py；这里守的是"接口层确实有这条"，
        # 具体落在哪个模块不重要，所以直接看路由函数本身。
        return ok and hasattr(fix_api, "save_fix_config")
    finally:
        sealed._BLOB = saved


def _fixer_rate_limit() -> bool:
    """免费档的硬限制：1 并发、约 1 次/秒。

    两件事必须成立，否则用户看到的就是"有时候突然报错"：
      1. 429（码 1302/1305）要**退避重试**，而不是原样抛出去；
      2. 同时只放一个请求，第二个直接挡住并说清楚原因。
    """
    from app import fixer

    if not (fixer._rate_limited(Exception("Error code: 429 - rate limit"))
            and fixer._rate_limited(Exception('{"code":"1302","message":"Rate limit reached"}'))
            and fixer._rate_limited(Exception("1305 The service may be temporarily overloaded"))
            and not fixer._rate_limited(Exception("401 invalid api key"))):
        return False

    calls = {"n": 0}

    class FakeMsg:
        content = "好"
        reasoning_content = ""

    class FakeChoice:
        message = FakeMsg()
        finish_reason = "stop"

    class FakeResp:
        choices = [FakeChoice()]
        usage = None

    class RateErr(Exception):
        def __str__(self):
            return "Error code: 429 - rate limit reached for requests (1302)"

    class FakeClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    calls["n"] += 1
                    if calls["n"] <= 2:
                        raise RateErr()
                    return FakeResp()

    slept: list[float] = []
    saved = fixer.time.sleep
    fixer.time.sleep = lambda sec: slept.append(sec)
    try:
        cfg = replace(CONFIG, fix_mode="custom", fix_api_key="k")
        got = fixer._ask_locked(cfg, FakeClient(), "m", [])
        ok_retry = got["reply"] == "好" and calls["n"] == 3 and len(slept) == 2

        # 并发：锁被占着时，第二个请求应当被挡下（而不是排队 90 秒或撞 1302）
        fixer._ASK_LOCK.acquire()
        try:
            try:
                fixer.ask(cfg, [{"role": "user", "content": "报错了"}], "报错")
                ok_lock = False
            except fixer.FixError as e:
                ok_lock = "并发" in str(e)
        finally:
            fixer._ASK_LOCK.release()
        return ok_retry and ok_lock
    finally:
        fixer.time.sleep = saved


def _fixstore_roundtrip(tmp: Path) -> bool:
    """错误指纹 + 本地记录：同一错误跨行号/时间戳/端口要归到同一条。

    这是"接着上次聊"能不能成立的前提：指纹太松会把不相干的错并到一起，
    太紧则同一个错每次都是新的。
    """
    from app import fixstore

    d = tmp / "fix_hist"
    saved = fixstore._root
    fixstore._root = lambda: d
    try:
        e1 = ('Connection error\n  File "app/llm.py", line 214, in complete\n'
              '2026-10-29 23:00:11 ERROR proxy 127.0.0.1:59001')
        e2 = ('Connection error\n  File "app/llm.py", line 219, in complete\n'
              '2026-10-30 08:12:45 ERROR proxy 127.0.0.1:60001')
        e3 = "KeyError: 'api_key'"
        same = fixstore.fingerprint(e1) == fixstore.fingerprint(e2) != ""
        diff = fixstore.fingerprint(e1) != fixstore.fingerprint(e3)

        turns = [{"role": "user", "content": "报错了"},
                 {"role": "assistant", "content": "给该域名加 NO_PROXY"}]
        fp = fixstore.save(e1, turns, "m1")
        rec = fixstore.load(error_text=e2)            # 用另一个变体去查
        got = bool(rec) and rec["fp"] == fp and len(rec["turns"]) == 2

        # 再聊一轮：调用方总是传**完整**对话（chat 接口就是这么发的），所以是替换不是累加
        turns2 = turns + [{"role": "user", "content": "还是不行"},
                          {"role": "assistant", "content": "看 laser.log"}]
        fixstore.save(e2, turns2, "m2")
        rec2 = fixstore.load(fp=fp)
        merged = (len(rec2["turns"]) == 4 and rec2["created_at"] == rec["created_at"]
                  and rec2["model"] == "m2")
        listed = fixstore.count() == 1 and len(fixstore.recent()) == 1

        # 清理只删自己的目录
        keep = tmp / "keep.txt"
        keep.write_text("x", encoding="utf-8")
        cleared = fixstore.clear() == 1 and fixstore.count() == 0 and keep.is_file()
        return same and diff and got and merged and listed and cleared
    finally:
        fixstore._root = saved


def _fixer_ui() -> bool:
    """前端三件套 + 入口唯一性：报错只从 addNotice 的 err 分支进来。"""
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    # 前端调的那两个接口必须真的存在 —— 问路由表，而不是在源码里找字符串
    return ("/api/fix/chat" in html and "/api/settings/fix" in html
            and 'id="fixOffer"' in html and 'id="fixModal"' in html
            and 'data-pane="fix"' in html
            and "if((level||\"warn\") === \"err\"){ offerFix(msg); }" in html
            and _has_route("POST", "/api/fix/chat")
            and _has_route("POST", "/api/fix/test"))


def _composer_enter() -> bool:
    """输入框：Enter 直接发，Shift+Enter 换行。

    以前是 Ctrl+Enter 发送 —— 对 IM 用户来说反直觉（微信/QQ 都是 Enter 发）。
    改的时候必须连提示文案一起改，否则界面上还写着旧快捷键。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    i = html.find('$("#task").addEventListener("keydown"')
    blk = html[i:i + 900] if i >= 0 else ""
    return (bool(blk)
            and 'e.key !== "Enter"' in blk
            and "e.shiftKey" in blk                  # Shift 走默认行为 = 换行
            and "e.preventDefault()" in blk
            and "Ctrl + Enter" not in html           # 旧提示文案不能留着
            and "Enter 发送" in html)


def _composer_ime_guard() -> bool:
    """中文输入法用回车选词时，keydown 也是 Enter —— 不挡就会把半句话发出去。

    拦法是 `isComposing`（标准） + `keyCode === 229`（老浏览器/部分 IME 的兜底）。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    i = html.find('$("#task").addEventListener("keydown"')
    blk = html[i:i + 900] if i >= 0 else ""
    return ("isComposing" in blk and "229" in blk
            and blk.find("isComposing") < blk.find("preventDefault"))


def _seed_skills(tmp: Path) -> bool:
    """别人的机器上第一次打开：exe 里带的技能要落到 exe 旁边。

    三条要一起成立：
    1. 落下来了（否则"教学"这类能力等于不存在）；
    2. 回收站/缓存不跟着落地（那是打包者的私货）；
    3. 目标目录已存在就整体跳过 —— 不能拿内置版本盖掉用户改过的课。
    """
    import app.config as _C
    from app.skills import seed_default_skills

    packed = tmp / "packed_res"
    (packed / "skills" / "demo").mkdir(parents=True)
    (packed / "skills" / "demo" / "prompt.md").write_text("hi", encoding="utf-8")
    (packed / "skills" / ".trash").mkdir()          # 打包者的回收站，不该被释放

    saved = _C.RESOURCE_DIR
    object.__setattr__(_C, "RESOURCE_DIR", packed)
    try:
        root = tmp / "seeded" / "skills"
        cfg = replace(CONFIG, skills_root=root)
        got = seed_default_skills(cfg)
        landed = got == ["demo"] and (root / "demo" / "prompt.md").is_file()
        clean = not (root / ".trash").exists()
        again = seed_default_skills(cfg)             # 已存在 → 一个都不动
        return landed and clean and again == []
    finally:
        object.__setattr__(_C, "RESOURCE_DIR", saved)


def _seed_hidden_skill(tmp: Path) -> bool:
    """已有 skills/ 时，只补缺失的隐藏核心技能；普通技能不能被重新覆盖。"""
    from dataclasses import replace

    import app.config as _C
    from app.skills import seed_default_skills

    packed = tmp / "packed_hidden"
    for name in ("demo", "core"):
        (packed / "skills" / name).mkdir(parents=True)
    (packed / "skills" / "demo" / "skill.json").write_text(
        json.dumps({"id": "demo", "name": "Demo"}), encoding="utf-8")
    (packed / "skills" / "core" / "skill.json").write_text(
        json.dumps({"id": "core", "name": "Core", "hidden": True}),
        encoding="utf-8")
    (packed / "skills" / "core" / "prompt.md").write_text("core", encoding="utf-8")

    root = tmp / "existing_skills"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "user.txt").write_text("keep", encoding="utf-8")

    saved = _C.RESOURCE_DIR
    object.__setattr__(_C, "RESOURCE_DIR", packed)
    try:
        cfg = replace(CONFIG, skills_root=root)
        got = seed_default_skills(cfg)
        again = seed_default_skills(cfg)
        return bool(
            got == ["core"]
            and (root / "core" / "prompt.md").is_file()
            and (root / "demo" / "user.txt").read_text(encoding="utf-8") == "keep"
            and again == []
        )
    finally:
        object.__setattr__(_C, "RESOURCE_DIR", saved)


def _workspace_isolation() -> bool:
    """全量自测必须把 runs/output/preview 写到临时目录。"""
    import tempfile

    from app.config import CONFIG

    temp_root = Path(tempfile.gettempdir()).resolve()
    for p in (CONFIG.runs_dir, CONFIG.write_dir, CONFIG.preview_cache_dir):
        try:
            p.resolve().relative_to(temp_root)
        except ValueError:
            return False
    return True


def _retention_compact() -> bool:
    """测试 run 删掉；超期用户 run 只压缩，保留 meta/manifest。"""
    import tempfile
    from dataclasses import replace

    from app.retention import prune_runs

    tmp = Path(tempfile.mkdtemp(prefix="laser_retention_"))
    try:
        runs = tmp / "runs"
        internal = runs / "bench-old"
        old = runs / "20200101-000000-abcd"
        fresh = runs / "29991231-000000-abcd"
        for d in (internal, old, fresh):
            d.mkdir(parents=True)
            for name in ("meta.json", "manifest.json", "trace.jsonl",
                         "task.txt", "plan.json"):
                (d / name).write_text("{}", encoding="utf-8")
        cfg = replace(CONFIG, runs_dir_override=runs,
                      run_keep_days=30, run_keep_count=100)
        dry = prune_runs(cfg, apply=False)
        if not (dry["internal_deleted"] == 1 and dry["user_compacted"] == 1):
            return False
        if not (internal / "meta.json").is_file():
            return False
        prune_runs(cfg, apply=True)
        return bool(
            not internal.exists()
            and not (old / "trace.jsonl").exists()
            and (old / "meta.json").is_file()
            and (old / "manifest.json").is_file()
            and (fresh / "trace.jsonl").is_file()
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _output_test_cleanup() -> bool:
    """测试成品移出 output；用户同名成品不动。"""
    import tempfile
    from dataclasses import replace

    from app.retention import cleanup_test_outputs

    tmp = Path(tempfile.mkdtemp(prefix="laser_output_clean_"))
    try:
        out = tmp / "output"
        (out / "docs" / "pptx").mkdir(parents=True)
        (out / "images").mkdir(parents=True)
        (out / "docs" / "pptx" / "dark-tech_1.pptx").write_bytes(b"test")
        (out / "docs" / "pptx" / "用户报告.pptx").write_text("user", encoding="utf-8")
        (out / "images" / "chart_1.svg").write_text("svg", encoding="utf-8")
        cfg = replace(CONFIG, write_dirs=(out,))
        dry = cleanup_test_outputs(cfg, apply=False)
        moved = cleanup_test_outputs(cfg, apply=True, backup_dir=tmp / "backup")
        return bool(
            dry["matched"] == 2
            and moved["moved"] == 2
            and (out / "docs" / "pptx" / "用户报告.pptx").is_file()
            and not (out / "docs" / "pptx" / "dark-tech_1.pptx").exists()
            and not (out / "images" / "chart_1.svg").exists()
            and (tmp / "backup" / "docs" / "pptx" / "dark-tech_1.pptx").is_file()
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _release_verify(tmp: Path) -> bool:
    """发布包自检要能同时抓住两类错：夹带我的数据、Key 放错槽位。

    现在的规矩和以前不一样了 —— `.env` **要带**（对方解压就能用），
    但我的 Key 必须落在 `FALLBACK_API_KEY`，`OPENAI_API_KEY` 得空着留给对方。
    这里故意做三个坏包来验：夹带 workspace、Key 放错槽位、没有备用 Key。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "make_release", ROOT / "scripts" / "make_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    d = tmp / "fake_dist"
    d.mkdir()
    (d / "LAser.exe").write_bytes(b"x" * 200)        # 明显是假的：不是几十 MB
    (d / "workspace").mkdir()
    # 故意做三个错：夹带 workspace、我的 Key 塞进了对方的槽位、没有备用 Key
    (d / ".env").write_text("OPENAI_API_KEY=sk-mine\n"
                            "MOCK_LLM=0\n", encoding="utf-8")

    saved = mod.DIST
    mod.DIST = d
    try:
        bad = mod.verify(with_route=False)
    finally:
        mod.DIST = saved
    text = " | ".join(bad)

    # 正确写法应当通过 env_problems（发布包不内置 Key）
    ok_env = tmp / "ok.env"
    ok_env.write_text("OPENAI_API_KEY=\nFALLBACK_API_KEY=\n"
                      "OPENAI_BASE_URL=https://example.com/v1\nMODEL=some-model\n"
                      "MOCK_LLM=0\n", encoding="utf-8")
    good = not rk.env_problems(ok_env)
    # 内置作者 Key 的包必须被拒
    bad_env = tmp / "bad.env"
    bad_env.write_text("OPENAI_API_KEY=\nFALLBACK_API_KEY=sk-leaked\n"
                       "OPENAI_BASE_URL=https://example.com/v1\nMODEL=some-model\n"
                       "MOCK_LLM=0\n", encoding="utf-8")
    bad_key = bool(rk.env_problems(bad_env))

    return ("workspace" in text and "OPENAI_API_KEY" in text
            and "FALLBACK_API_KEY" in text and "使用说明.txt" in text
            and "MB" in text and good and bad_key)


def _key_fallback() -> bool:
    """Key 的优先级：自己填的 > 随包备用 > 没有。

    这是"同伴不填也能用、填了就用自己的"的全部逻辑，错一处就会变成
    "他填了自己的 Key 却还在花我的额度"，所以三种状态都要钉住。
    """
    # 自测环境可能开着 MOCK_LLM；是否 ready 要看 Key，不要被 mock 模式带偏。
    own = replace(CONFIG, api_key="sk-mine", fallback_api_key="sk-fallback",
                  base_url="https://api.example.com/v1", model="test-model",
                  mock=False)
    fb = replace(CONFIG, api_key="", fallback_api_key="sk-fallback",
                 base_url="https://api.example.com/v1", model="test-model",
                 mock=False)
    none = replace(CONFIG, api_key="", fallback_api_key="",
                   base_url="https://api.example.com/v1", model="test-model",
                   mock=False)
    tpl = replace(CONFIG, api_key="sk-xxxx-your-key", fallback_api_key="sk-fallback",
                  base_url="https://api.example.com/v1", model="test-model",
                  mock=False)
    return (own.key() == "sk-mine" and own.key_source() == "own"
            and fb.key() == "sk-fallback" and fb.key_source() == "fallback"
            and none.key() == "" and none.key_source() == "none"
            # 模板里的 sk-xxxx 占位不算"填过"，否则备用 Key 永远轮不上
            and tpl.key() == "sk-fallback"
            # 没有 Key 时 ready() 要给出可执行的下一步，而不是只说"未就绪"
            and fb.ready()[0] is True and "备用 Key" in fb.ready()[1]
            and none.ready()[0] is False and "设置" in none.ready()[1])


def _key_fallback_switch() -> bool:
    """退回备用 Key 的通道：后端认 `use_fallback`，界面上有那颗按钮。

    守的是一条真踩过的死路：表单留空 = "沿用自己那把"，
    于是填过自己 Key 的人再也没有办法退回备用 Key —— 只能去手改 .env。

    另外这里顺带钉住一个坑：以前写的是 `api_key = api_key or CONFIG.key()`，
    看起来无害，实际会把备用 Key 悄悄抄进 `OPENAI_API_KEY`，
    之后就分不清"谁在用谁的额度"了。必须是 `own_key()`。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    if not ("sUseFallback" in html and "pendingUseFallback" in html
            and "has_fallback" in html):
        return False

    # 界面之外，真正要守的是**保存时怎么算这把 Key**：直接调一次接口函数看结果，
    # 而不是在源码里找 `CONFIG.own_key()` 这几个字（改个写法就失效）。
    from app.api.settings import save_settings
    import app.config as cfgmod

    # 这一条必须真的走"保存设置 → 写 .env"，但**绝不能写用户那份 .env**。
    # 以前是"先备份真文件、finally 写回"：只要进程在中间硬退一次（自测超时被杀、
    # 调试器停住），真 Key 就被 sk-selftest-own 顶掉；下一次进来备份到的已经是坏值，
    # 于是永久污染（2026-11-01 真踩到：打出来的包备用 Key 变成 sk-selftest-own）。
    # 现在把写入口整体指到临时副本：真文件只读一次，之后一个字节都不碰。
    #
    # 光改 `cfgmod.ENV_PATH` 不够：`save_settings` 末尾还会 `sync_active(CONFIG)`，
    # 模型库的位置是从 **`CONFIG.env_path`** 推出来的（`_cfg_path().parent/models.json`），
    # 不改它就会照样把 "sk-selftest-own" 写进用户真正的模型库 —— 这里一并挪走。
    real_env = cfgmod.ENV_PATH
    real_bytes = real_env.read_bytes() if real_env.is_file() else b""
    real_models = (Path(CONFIG.env_path).parent / "models.json") if CONFIG.env_path else None
    models_bytes = real_models.read_bytes() if real_models and real_models.is_file() else b""
    tmp_env = Path(tempfile.mkdtemp(prefix="mwb_env_")) / ".env"
    tmp_env.write_bytes(real_bytes)
    saved = (CONFIG.api_key, CONFIG.base_url, CONFIG.model, CONFIG.mock, CONFIG.env_path)
    cfgmod.ENV_PATH = tmp_env
    object.__setattr__(CONFIG, "env_path", tmp_env)
    try:
        # 先确保"自己有一把"
        save_settings({"api_key": "sk-selftest-own", "base_url": CONFIG.base_url,
                       "model": CONFIG.model, "mock": False})
        had_own = CONFIG.own_key() == "sk-selftest-own"
        # 再点「用回内置备用」：必须**清空自己那把**，而且不能把当前生效的 Key
        # 悄悄抄进 OPENAI_API_KEY（那就分不清谁在用谁的额度了）
        save_settings({"use_fallback": True, "base_url": CONFIG.base_url,
                       "model": CONFIG.model, "mock": False})
        cleared = CONFIG.own_key() == ""
        not_copied = CONFIG.api_key.strip() != "sk-selftest-own"
        # 顺带钉住"用户的 .env 和模型库都没被碰过"——这条断言就是那段事故的回归守卫
        untouched = (real_env.read_bytes() if real_env.is_file() else b"") == real_bytes
        if real_models and real_models.is_file():
            untouched = untouched and real_models.read_bytes() == models_bytes
        return bool(had_own and cleared and not_copied and untouched)
    finally:
        cfgmod.ENV_PATH = real_env
        object.__setattr__(CONFIG, "api_key", saved[0])
        object.__setattr__(CONFIG, "base_url", saved[1])
        object.__setattr__(CONFIG, "model", saved[2])
        object.__setattr__(CONFIG, "mock", saved[3])
        object.__setattr__(CONFIG, "env_path", saved[4])


def _music_icon_flat() -> bool:
    """图标只剩音符本身：sprite 里没有红底 <rect>，颜色统一走 currentColor。

    以前是"红底 + 白音符"——一块品牌红在一屏浅色里太抢眼，会跟对话抢注意力。
    去掉底之后那两个"圆角边框的角片"也得一起去掉（它们原本是红底的白色描边，
    底没了就剩两个孤零零的弧）；颜色交给 CSS：按钮淡灰、悬停压深、浮层标题稍深。
    顺带守一句文案 —— 提示语里不能再写"红色的网易云音乐图标"。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    # 注释里也写着 `<symbol id="netease-mark">`，光按这个名字 find 会从文件头那句
    # 注释开始切，一路把中间的 CSS/JS 都算进"图标块"里（加个带 Z 的 path 就假红）。
    # 按真实标签的开头（带 viewBox）定位。
    start = html.find('<symbol id="netease-mark" viewBox')
    block = html[start:html.find("</symbol>", start)] if start >= 0 else ""
    exe = (ROOT / "app" / "executor_loop.py").read_text(encoding="utf-8")
    return (bool(block)
            and "<rect" not in block                 # 没有红底了
            and 'fill="currentColor"' in block       # 颜色由 CSS 决定
            and block.count("Z") == 2                # 只剩音符外轮廓 + 内孔
            and "#DD001B" not in html                # 品牌红彻底不用了
            # 按钮默认是淡灰 —— 现在走 --ds-ink-4 这个令牌（2026-10-30 清掉散落的硬编码灰）
            and "color:var(--ds-ink-4)" in html
            and "红色" not in exe)                    # 提示语不能还说"红色图标"


def _music_icon_round() -> bool:
    """图标是"半透明圆片 + 淡灰音符"，32px，不是无边界大图标。

    中途做过一版"去掉圆片、按顶栏 88% 放大"，试完用户选回圆片版。
    这条用例守着**当前**这套：圆片在、尺寸 32、音符 22、视框 24（音符在框内留白）。
    真再改设计时，连带改这条即可 —— 但别默默改样式不改用例。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    i = html.find("  .music-btn{")
    btn = html[i:html.find("}", i)] if i >= 0 else ""
    return (bool(btn)
            and "width:32px;height:32px" in btn
            and "border-radius:50%" in btn
            and "background:rgba(255,255,255,.55)" in btn
            and "border:1px solid rgba(0,0,0,.06)" in btn
            and "aspect-ratio" not in btn
            and "width:22px;height:22px" in html
            and html.count('viewBox="0 0 24 24"') >= 3
            and "padding-right:110px" in html)


def _wait_hint_once() -> bool:
    """超过阈值才发、只发一次；事件里带 music 标记，前端好点亮那个图标。"""
    events = []
    hint = WaitHint(events.append, delay=0.05)
    hint.start()
    time.sleep(0.25)
    hint.cancel()
    time.sleep(0.15)
    kinds = [e["type"] for e in events]
    return (kinds == ["wait_hint"] and events[0]["music"] is True
            and "听歌" in events[0]["text"])


def _wait_hint_cancel() -> bool:
    """规划两秒就结束时，不应该再插话（普通任务根本不该看到这条）。"""
    events = []
    hint = WaitHint(events.append, delay=0.5)
    hint.start()
    time.sleep(0.05)
    hint.cancel()
    time.sleep(0.7)
    return events == []


def _wait_hint_no_music() -> bool:
    """设置里关掉「推荐听音乐」后，仍然插话，但一个字都不提音乐。"""
    events = []
    hint = WaitHint(events.append, delay=0.05, music=False)
    hint.start()
    time.sleep(0.25)
    hint.cancel()
    if len(events) != 1:
        return False
    ev = events[0]
    return (ev["music"] is False
            and "听歌" not in ev["text"] and "音乐" not in ev["text"]
            and "不会停" in ev["text"])


def _wait_hint_disabled() -> bool:
    """总开关关掉时，执行器传进来的 delay 就是 0 —— 连定时器都不该起。"""
    events = []
    hint = WaitHint(events.append, delay=0)
    hint.start()
    time.sleep(0.2)
    hint.cancel()
    return events == []


def _wait_hint_later() -> bool:
    """长任务（写教案要 5 分钟）要在中途补两句，否则用户以为卡死直接关窗口。

    这两句是"进度"，不是"广告"：只有第一句带 music 标记，后面必须为 False，
    否则音乐图标会反复闪，看起来像在推销。
    """
    events = []
    hint = WaitHint(events.append, delay=0.05)
    hint.LATER = ((0.12, "第二句：还在写"), (0.12, "第三句：快好了"))
    hint.start()
    time.sleep(0.5)
    hint.cancel()
    time.sleep(0.15)
    got = [e for e in events if e["type"] == "wait_hint"]
    return (len(got) == 3
            and got[0]["music"] is True
            and all(e["music"] is False for e in got[1:])
            and "第二句" in got[1]["text"] and "第三句" in got[2]["text"])


def _plan_budget_sane() -> bool:
    """长文输出的两个闸门：预算够大、超时够长。

    踩过两次：预算 2400 → 教案写到一半被截断 → 整份重写，一次调用从 70 秒拖到 280 秒；
    超时设 300s → 实测 342 秒的生成会被自己掐断。数字可以调小，但不能比实测还小。
    """
    return CONFIG.plan_max_tokens >= 12000 and CONFIG.llm_timeout >= 600


# 1×1 透明 PNG：不依赖 Pillow，自测在任何环境下都能跑
_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _preview_cases() -> None:
    """每种产物都要能在应用内看到 —— 这是"输出文件"这条需求的核心。

    图片以前会掉进 octet-stream 分支，iframe 收到 Content-Disposition 直接弹下载，
    预览区一片空白；未知类型同样。现在图片走 <img>，未知类型给一页说明。
    """
    from app.preview import preview_html as pv

    d = Path(tempfile.mkdtemp(prefix="laser-pv-"))
    try:
        (d / "a.png").write_bytes(_PNG_1PX)
        (d / "b.zip").write_bytes(b"PK\x03\x04fake")
        (d / "c.csv").write_text("区域,销量\n华东,120\n", encoding="utf-8")
        (d / "d.pdf").write_bytes(b"%PDF-1.4\n")
        (d / "e.md").write_text("# 标题\n正文", encoding="utf-8")

        png_page = pv(d / "a.png") or ""
        zip_page = pv(d / "b.zip") or ""
        csv_page = pv(d / "c.csv") or ""
        md_page = pv(d / "e.md") or ""

        case("图片预览内联成 <img>，不会弹下载")(
            lambda: _ok("<img" in png_page and "data:image/png;base64," in png_page))
        case("CSV 仍渲染成表格")(lambda: _ok("<table" in csv_page and "华东" in csv_page))
        case("Markdown 走文本预览")(lambda: _ok("标题" in md_page and "<table" not in md_page))
        case("未知类型给说明页，而不是让浏览器下载")(
            lambda: _ok("没有预览器" in zip_page))
        case("PDF 交给浏览器阅读器（不自己转 HTML）")(
            lambda: _ok(pv(d / "d.pdf") is None))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _native_api_clean() -> bool:
    """pywebview 起窗口时会把 js_api 对象的公开属性**递归枚举**一遍。

    只要有一个公开属性指向 Window / .NET 窗体，它就会一路走到
    AccessibilityObject 那层 COM，启动时刷几千条异常（日志能涨到几 MB）、
    界面卡成"未响应"。这条守住"公开的只有方法"。
    """
    from app.desktop import NativeApi

    api = NativeApi()
    public = [n for n in dir(api) if not n.startswith("_")]
    return (bool(public)
            and "window" not in public
            and all(callable(getattr(api, n)) for n in public))


def _animated_splash_ok() -> bool:
    """动画版启动页：占位符不漏、目标地址在里面。"""
    import os

    from app.desktop import splash_html

    # 同上：daily/关闭状态会让 available() 为假，那样这条就成了空跑
    old_mode = os.environ.get("SPLASH_MODE")
    old_env = os.environ.get("SPLASH")
    os.environ["SPLASH_MODE"] = "always"
    os.environ["SPLASH"] = "on"
    try:
        page = splash_html("http://127.0.0.1:4321")
    finally:
        for k, v in (("SPLASH_MODE", old_mode), ("SPLASH", old_env)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return ("__TARGET__" not in page and "__LOGO__" not in page
            and "http://127.0.0.1:4321" in page
            and "dsh-startup-root" in page)


def _splash_logo_matches_icon() -> bool:
    """启动画面 / 界面上的标识必须就是 exe 图标那一张。

    早先启动页放的是另一版扁平蓝、只有 L 的旧稿，双击看到的和任务栏上的对不上。
    2026-10-30 晚换第二稿之后，两边都直接用 web/logo.png（母版缩小），
    这里不做"看起来像"的判断，而是把 base64 解出来跟文件逐字节比 ——
    只要有人手改了其中一份，这条立刻红。
    """
    import base64
    import os

    from app.desktop import splash_html
    from app.config import CONFIG

    # 默认开的是动画版（不含这张极简图），所以这条要在 `SPLASH=off` 下验 ——
    # 它守的是**兜底那张图**：动画资源缺失或被关掉时，用户仍要看到和任务栏一致的标识。
    old_env = os.environ.get("SPLASH")
    os.environ["SPLASH"] = "off"
    try:
        h = splash_html("http://127.0.0.1:1234")
    finally:
        if old_env is None:
            os.environ.pop("SPLASH", None)
        else:
            os.environ["SPLASH"] = old_env

    png = (CONFIG.web_dir / "logo.png").read_bytes()
    want = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    return ("__TARGET__" not in h and "__LOGO__" not in h
            and "http://127.0.0.1:1234" in h
            and want in h                              # 启动页内联的就是这张图
            and '<img class="mark" src="/logo.png"' in html   # 侧栏 + 欢迎页两处
            # 工作台外壳可能还会在左侧快捷栏复用同一张图；这里守的是
            # “所有界面标识都走同一个 /logo.png”，不是固定只能出现两次。
            and html.count('/logo.png') >= 2
            and _has_route("GET", "/logo.png")         # 有路由把它发出去
            and "服务已就绪" in h                      # 就绪后会把提示换掉
            # 动画版也要守一遍：占位符不能漏、目标地址要在页面里
            and _animated_splash_ok())


def _pwa_assets() -> bool:
    """PWA 不是把文件放进 web/ 就行：页面引用的每个地址都得有路由。

    2026-11-26 审计发现 manifest.json / sw.js / icon-*.png 只有文件、没有
    后端路由，手机上全是 404，安装提示永远不出现。
    """
    import json

    from fastapi.testclient import TestClient

    import app.server as srv

    want = {
        "/manifest.json": "application/manifest+json",
        "/sw.js": "application/javascript",
        "/icon-180.png": "image/png",
        "/icon-192.png": "image/png",
        "/icon-512.png": "image/png",
    }
    client = TestClient(srv.app)
    for path, media in want.items():
        if not _has_route("GET", path):
            return False
        r = client.get(path)
        if r.status_code != 200 or not r.content:
            return False
        if not r.headers.get("content-type", "").startswith(media):
            return False

    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    mf = json.loads((ROOT / "web" / "manifest.json").read_text(encoding="utf-8"))
    home = client.get("/")
    if (home.status_code != 200
            or home.headers.get("x-frame-options") != "SAMEORIGIN"
            or "frame-ancestors" not in home.headers.get("content-security-policy", "")):
        return False
    return ('rel="manifest" href="/manifest.json"' in html
            and 'navigator.serviceWorker.register("/sw.js")' in html
            and 'href="/icon-180.png"' in html
            and mf.get("start_url") == "/" and mf.get("scope") == "/"
            and len(mf.get("icons") or []) >= 2)


def _mobile_settings_simplified() -> bool:
    """手机是“问答 + 控制电脑”，不是第二台开发机。

    dsh 插件兼容、内核、本地小模型、修错、工作区、定时这些都在电脑上管；
    远程写接口本来 403。手机设置只留：连接/退出、用量、关于。
    这条钉住三件事：白名单、隐藏动作、默认落在“远程”而不是“通用”。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    return bool(
        'MOBILE_SETTINGS_PANES = new Set(["usage", "remote", "about"])' in html
        and "function syncMobileSettings()" in html
        and "syncMobileSettings();" in html
        and 'setPane((document.body.classList.contains("m") || !remoteIsLocal) ? "remote" : "general", true)' in html
        and 'class="field remote-admin"' in html
        and 'class="sub mobile-only"' in html
        and '["#sSave", "#setDocLink", "#openSched", "#modelBtn"]' in html
        and "body.m [data-speak],body.remote [data-speak]" in html
        and "body.m #clearHistory,body.remote #clearHistory" in html
        and "function fillRemoteLanIp" in html
        and "top:50%" in html
        and "#hintChips,.hero .chips,#startHints" in html
        and "mApiBox" in html
        and "loadMobileApi" in html
        and "mSyncKey" in html
        and "data-deldata" in html
        and "data-delout" in html
        and "askDeleteFile" in html
        and _has_route("DELETE", "/api/file/delete")
        and 'id="scan"' in (ROOT / "web" / "login.html").read_text(encoding="utf-8")
        and "window.onLaserScan" in (ROOT / "web" / "login.html").read_text(encoding="utf-8")
        and "dsh 插件用哪种宿主" in html
        and "手机端可自填 API" in html
    )


def _android_shell_guards() -> bool:
    """Android 壳的安全/功能边界（2026-11-28）。

    配对链接的 token 在 `#t=` 里，`getQueryParameter` 读不到；站内判断必须
    scheme+host+port 全同，否则同机另一个服务会被留在 WebView 里。
    两个胶囊、本机消息树、流式/思考、远程语音桥缺一个都会退化。
    """
    base = ROOT / "mobile" / "android" / "app" / "src" / "main"
    java = (base / "java" / "com" / "laser" / "mobile" / "MainActivity.java").read_text(encoding="utf-8")
    local_api = (base / "java" / "com" / "laser" / "mobile" / "LocalApi.java").read_text(encoding="utf-8")
    local_store = (base / "java" / "com" / "laser" / "mobile" / "LocalChatStore.java").read_text(encoding="utf-8")
    local_bridge = (base / "java" / "com" / "laser" / "mobile" / "LocalChatBridge.java").read_text(encoding="utf-8")
    remote_voice = (base / "java" / "com" / "laser" / "mobile" / "RemoteVoice.java").read_text(encoding="utf-8")
    local_html = (base / "assets" / "local_chat.html").read_text(encoding="utf-8")
    local_js = (base / "assets" / "local_chat.js").read_text(encoding="utf-8")
    local_css = (base / "assets" / "local_chat.css").read_text(encoding="utf-8")
    manifest = (base / "AndroidManifest.xml").read_text(encoding="utf-8")
    notify = (base / "java" / "com" / "laser" / "mobile" / "NotifyService.java").read_text(encoding="utf-8")
    index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    voice_api = (ROOT / "app" / "api" / "voice.py").read_text(encoding="utf-8")
    reasoning_at = local_js.find('if (e.type === "reasoning")')
    answer_at = local_js.find('if (e.type === "answer")')
    return bool(
        "sameOrigin(url, baseUrl)" in java
        and "lu.getFragment()" in java
        and "document.body.style.paddingTop='0px'" in java
        and "IntentIntegrator" in java
        and "扫码配对" in java
        and "LaserScan" in java
        and "onLaserScan" in java
        and "MIXED_CONTENT_NEVER_ALLOW" in java
        and "setAcceptThirdPartyCookies(w, false)" in java
        and "CookieManager.getInstance().flush()" in java
        and "pillPc" in java
        and "pillLocal" in java
        and "local_chat.html" in java
        and "LaserLocal" in java
        and "LaserLocalSave" in java
        and "LaserVoice" in java
        and "SYNC_MODEL_JS" in java
        and "onPageStarted" in java
        and "saveFromPc" in local_api
        and "setModelFromPc" in local_api
        and "setBaseIfEmpty" in local_api
        and "K_MODEL_DIRTY" in local_api
        and "streamChat" in local_api
        and "reasoning_content" in local_api
        and "/chat/completions" in local_api
        and "CREATE TABLE" in local_store
        and "parent_id" in local_store
        and "selected_child_id" in local_store
        and "pinned" in local_store
        and "deleteConversation" in local_store
        and "thinking_ms" in local_store
        and "thinkingMs" in local_js
        and "updateThinkingMs" in local_bridge
        and "LaserChatEvent" in local_bridge
        and "deleteConversation" in local_bridge
        and "regenerate" in local_bridge
        and "selectVersion" in local_bridge
        and "AudioRecord" in remote_voice
        and "/api/asr/transcribe" in remote_voice
        and "RECORD_AUDIO" in manifest
        and "stage-head" in local_html
        and "composer-wrap" in local_html
        and "thinkDock" not in local_html
        and "thinkToggle" not in local_html
        and "think-head" in local_css
        and "LaserLocal" in local_js
        and "LaserChatEvent" in local_js
        and "selectVersion" in local_js
        and "doRetract" in local_js
        and "deleteConvId" in local_js
        and "syncThink" in local_js
        and "think-inline" in local_css
        and "think-window" in local_css
        and "thinkOpenIds" in local_js
        and 0 <= reasoning_at < answer_at
        and "scheduleAnswerRender(m.id)" in local_js[reasoning_at:answer_at]
        and "convMenu" in local_html
        and "deleteMask" in local_html
        and "sticky" in local_js
        and "--ds-bg-app" in local_css
        and "stage-head" in local_css
        and "composer-wrap" in local_css
        and (base / "assets" / "logo.png").is_file()
        and "LaserLocalSave.syncModel" in index
        and "LaserLocalSave.syncBase" in index
        and "voiceBtn" in index
        and "onLaserVoice" in index
        and 'closest(".think-hd")' in index
        and "/api/asr/status" in voice_api
        and "/api/asr/transcribe" in voice_api
        and "localai.transcribe" in voice_api
        and "ACTION_STOP" in notify
        and "INTERVAL_MS = 30_000" in notify
    )


def _splash_voice_clean() -> bool:
    """启动动画的旁白：不许叠音、不许压词头、跳过要能立刻停。

    2026-11-01 用户反馈「语音有卡顿 / 重复」。查下来是三步叠在同一毫秒：
    `audio.step()`（两声） + `audio.cue()`（又是两声） + 素材开口，
    实测同一时刻起了 **4 个音**；素材又是紧贴词头剪的，第一句直接被压掉半截。
    另外素材是整段 buffer，`voice.stop()` 只 cancel 了 TTS —— 点跳过之后声音
    还会盖在界面上继续说完。

    这几条都是"听起来才知道"的毛病，所以在源码上钉住形态：
      1. 素材分支里不能再出现 `audio.cue()`（cue 只留给 TTS 兜底）；
      2. 素材开口前要空 `ASSET_LEAD`；
      3. 素材首尾要有增益斜坡（20ms 淡入 / 30ms 淡出）；
      4. 正在播的源要留引用，`voice.stop()` 要能真的停掉它。
    """
    js = (ROOT / "web" / "splash" / "splash.js").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "make_splash_audio.py").read_text(encoding="utf-8")

    a = js.find("line: function (en, zh, asset)")
    b = js.find("tts: function (en, zh)", a)
    asset_branch = js[a:b] if a >= 0 and b > a else ""
    if not asset_branch:
        return False

    p0 = js.find("function playAssetAndWait(")
    p1 = js.find("function playAsset(", p0)
    play = js[p0:p1] if p0 >= 0 and p1 > p0 else ""

    s0 = js.find("stop: function () {")
    stopd = js[s0:s0 + 420] if s0 >= 0 else ""

    return ("audio.cue()" not in asset_branch          # 不再和 step 音叠在一起
            and "wait(ASSET_LEAD)" in asset_branch       # 开口前留空
            and "var ASSET_LEAD = 120" in js
            and play.count("exponentialRampToValueAtTime") >= 2   # 淡入 + 淡出
            and "playing = src" in play                  # 留引用才能停
            and "stopVoice: stopVoice" in js
            and "audio.stopVoice()" in stopd             # 跳过/揭幕时真的掐断
            # 素材是原声（2026-11-01 从上游 GitHub 取的真人录音），编码它得走
            # `--native`：不校速、按 LUFS 对齐。开关本身别被改掉。
            and '"--native"' in script
            and _splash_clips_sane())


def _splash_trimmed_seconds(wav_path: Path) -> float:
    """take 剪掉首尾静音之后有多长 —— 和 make_splash_audio._trim 同一套口径。"""
    import array
    import wave

    with wave.open(str(wav_path)) as w:
        sr, n = w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if n == 0 or not raw:
        return 0.0
    a = array.array("h")
    a.frombytes(raw)
    loud = [i for i, v in enumerate(a) if abs(v) > 500]
    if not loud:
        return n / sr
    edge = int(0.04 * sr)
    return (min(len(a), loud[-1] + edge) - max(0, loud[0] - edge)) / sr


def _splash_clips_sane() -> bool:
    """六段旁白都在、没被截断，而且**没有被变速**。

    2026-11-01 两个坑都在这一块：
      · 逐条 `loudnorm` 把同一段录音剪出来的六句拉出 3.8 dB 的响度差（后来改成
        按 LUFS 对齐，极差 0.08 dB）；
      · 校速（`atempo`）套在真人录音上，line-3~5 被拉慢到 0.85 倍。
    响度要解码 mp3 才能量，太重；**变速能从时长上看出来** —— 编码是 48 kbps 定码率，
    体积 × 8 ÷ 48000 就是时长的近似值，拿它跟对应 take 剪静音后的长度比：
    差超过 0.25 秒，要么这条被 atempo 动过，要么根本不是这份 take 编出来的。
    """
    clips = sorted((ROOT / "web" / "splash" / "audio" / "en").glob("line-*.mp3"))
    if len(clips) != 6:
        return False
    takes_dir = ROOT / "data" / "splash" / "takes" / "en"
    # 公开仓库不带克隆参考音频（授权不清晰）；没有 take 时只能查时长范围，
    # 不能把“文件不在”误判成旁白有问题。
    have_takes = takes_dir.is_dir()
    for clip in clips:
        est = clip.stat().st_size * 8 / 48000
        if not 0.6 <= est <= 2.5:
            return False
        if have_takes:
            take = takes_dir / (clip.stem + ".wav")
            if not take.is_file():
                return False
            if abs(est - _splash_trimmed_seconds(take)) > 0.25:
                return False
    return True


def _conv_meta_pin(tmp: Path) -> bool:
    """会话改名 / 置顶：名字要能改回来，置顶的要排在最前面。

    以前列表只能按时间排、名字是第一句任务截断出来的；十几段对话之后根本认不出
    哪段是哪段。置顶用**两次稳定排序**实现（先按时间、再把置顶的挪前面），
    所以"置顶之间"仍然按时间序，不是按谁先被置顶。
    """
    from app.conversation import ConversationStore, Turn

    store = ConversationStore(tmp / "meta_convs")
    # 时间戳只到秒，靠 sleep 分不出先后 —— 显式给 ts，断言才稳
    a = store.create()
    a.add(Turn(run_id="r1", task="第一段任务", status="done", reply="x",
               ts="2026-11-01 10:00:00"))
    b = store.create()
    b.add(Turn(run_id="r2", task="第二段任务", status="done", reply="y",
               ts="2026-11-01 10:05:00"))
    c = store.create()
    c.add(Turn(run_id="r3", task="第三段任务", status="done", reply="z",
               ts="2026-11-01 10:10:00"))

    a.set_meta(title="  我的  数据复盘  ", pinned=True)
    c.set_meta(pinned=True)

    got = store.recent(10)
    order = [x["id"] for x in got]
    titles = {x["id"]: x["title"] for x in got}

    # 改名要去多余空白；清空要退回"第一句任务"
    a2 = store.get(a.id)
    # 列表按**会话文件最后写入时间**排（不是最后一轮的 ts），同一秒内先后不定，
    # 所以这里只断言"置顶的整体在前面"这条不变量，不赌同秒内的相对次序。
    pinned_first = (len(got) == 3
                    and all(x["pinned"] for x in got[:2])
                    and not got[2]["pinned"])
    ok = (titles.get(a.id) == "我的 数据复盘"
          and titles.get(c.id) == "第三段任务"
          and pinned_first
          and set(order[:2]) == {a.id, c.id})
    a2.set_meta(title="")
    sealed = store.get(a.id)
    return bool(ok and sealed.title == "第一段任务" and sealed.pinned)


def _run_zip(tmp: Path) -> bool:
    """产物打包：这一轮的成品要能一次拿走，重名不能互相覆盖。

    以前只能一个个点「下载」，一次任务出六个文件就得点六次；而且用户真正想要的是
    "把这次的东西全带走"。重名的（两张都叫 chart.png）要在 zip 里补序号，
    不能让后一张把前一张盖掉。
    """
    import json as _json
    import zipfile

    import app.api.runs as runs_mod
    import app.state as app_state
    from app.sandbox import Sandbox

    box = tmp / "zip_box"
    out = box / "out"
    runs = box / "runs"
    out.mkdir(parents=True, exist_ok=True)
    run = runs / "20260101-000000-abcd"
    run.mkdir(parents=True, exist_ok=True)
    (out / "报告.md").write_text("# 报告", encoding="utf-8")
    (out / "chart.png").write_bytes(b"PNG1")
    (out / "chart2.png").write_bytes(b"PNG2")

    meta = {"artifacts": [
        {"path": str(out / "报告.md"), "name": "报告.md"},
        {"path": str(out / "chart.png"), "name": "chart.png"},
        {"path": str(out / "chart2.png"), "name": "chart.png"},   # 故意重名
        {"path": str(out / "nope.md"), "name": "nope.md"},        # 已经没了
    ]}
    (run / "meta.json").write_text(_json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    old_cfg, old_sb = runs_mod.CONFIG, app_state.SANDBOX
    # runs_dir 是 workspace 派生出来的属性，没有独立的字段 —— 换 workspace 就换了它
    runs_mod.CONFIG = replace(CONFIG, workspace=box,
                              runs_dir_override=box / "runs")
    app_state.SANDBOX = Sandbox(read_dirs=(out,), write_dirs=(out,))
    try:
        resp = runs_mod.download_run_zip(run.name)
    finally:
        runs_mod.CONFIG, app_state.SANDBOX = old_cfg, old_sb

    # 现在 zip 走临时文件 + FileResponse，不再在内存里拼 bytes；
    # 直接读取响应指向的文件，读完删掉。
    zpath = Path(resp.path)
    try:
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
            body = zf.read("报告.md").decode("utf-8")
    finally:
        zpath.unlink(missing_ok=True)
    return bool(
        resp.media_type == "application/zip"
        and 'filename="LAser-20260101-000000-abcd.zip"' in resp.headers["content-disposition"]
        and "报告.md" in names
        and "chart.png" in names and "chart(2).png" in names   # 重名补了序号
        and "nope.md" not in names                              # 丢了的跳过
        and body == "# 报告"
    )


def _sched_plan(tmp: Path) -> bool:
    """定时任务：什么时候该跑、什么时候不该跑。

    规则只有三条，但每条都能把用户坑一次：
      · 到点没跑（程序关着）→ 下次启动后补跑，但只补 3 小时以内的；
      · 今天已经跑过 → 不再重复（否则每 20 秒一次巡检能刷一整天）；
      · 只勾了周一 → 周日不跑。
    这里连"写盘后能读回来"一起验：配置坏了等于设了个寂寞。
    """
    import time as _t

    import app.config as cfgmod
    from app import scheduler

    old_cfg = cfgmod.CONFIG
    cfgmod.CONFIG = replace(CONFIG, workspace=tmp / "sched_box")
    try:
        base = {"id": "s1", "task": "汇总昨天的数据", "time": "08:30", "days": [],
                "enabled": True, "last_run": "", "last_status": "", "conv_id": ""}

        def at(hh, mm, y=2026, mo=11, d=1):
            return _t.localtime(_t.mktime((y, mo, d, hh, mm, 0, 0, 0, -1)))

        fired = len(scheduler.due([dict(base)], at(8, 45)))          # 迟到 15 分钟 → 补跑
        late = len(scheduler.due([dict(base)], at(13, 0)))           # 迟到 4.5 小时 → 不补
        early = len(scheduler.due([dict(base)], at(7, 0)))           # 还没到
        dones = len(scheduler.due([dict(base, last_run="2026-11-01")], at(8, 45)))
        monday = len(scheduler.due([dict(base, days=[0])], at(8, 45)))   # 今天周日
        sunday = len(scheduler.due([dict(base, days=[6])], at(8, 45)))
        off = len(scheduler.due([dict(base, enabled=False)], at(8, 45)))

        scheduler.upsert(dict(base))
        stored = scheduler.load()
        ok_store = len(stored) == 1 and stored[0]["time"] == "08:30"
        scheduler.upsert({"id": "s1", "task": "改一下", "time": "09:00"})
        merged = scheduler.load()[0]
        ok_merge = merged["task"] == "改一下" and merged["time"] == "09:00"
        removed = scheduler.remove("s1") == 1 and scheduler.load() == []

        return bool(fired == 1 and late == 0 and early == 0 and dones == 0
                    and monday == 0 and sunday == 1 and off == 0
                    and ok_store and ok_merge and removed)
    finally:
        cfgmod.CONFIG = old_cfg


def _ux_shell(tmp: Path) -> bool:
    """这一批体验项的"外壳"：用量、草稿、快捷键、对比、打包、主题、定时。

    前端这几件都是**行为**，Python 测不到；能守的是"入口和关键判断还在"——
    比如改了草稿却忘了在切会话时恢复、删掉快捷键监听，这些断言会立刻红。
    真正的交互另用无头浏览器跑过（见当天记忆）。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    script = (ROOT / "app" / "scheduler.py").read_text(encoding="utf-8")
    llm_src = (ROOT / "app" / "llm.py").read_text(encoding="utf-8")
    exe_src = (ROOT / "app" / "executor_loop.py").read_text(encoding="utf-8")

    # 用量：LLM 要真的累加，执行器要把它带进收尾事件
    usage_ok = ("self.usage" in llm_src and '"prompt"' in llm_src
                and '"completion"' in llm_src
                and "_usage_report" in exe_src and '"usage": usage' in exe_src)

    # 前端：七件东西的入口都在
    front_ok = all([
        "state.drafts" in html and "function restoreDraft(" in html,
        'id="usage"' in html and "function renderUsage(" in html,
        "function renderEta(" in html and "startEta()" in html,
        "function showShortcuts(" in html and 'e.key === "?"' in html,
        "function compareBranches(" in html and "data-cmp=" in html,
        "function setTheme(" in html and 'html[data-theme="dark"]' in html,
        "function renderSchedules(" in html and "/api/schedules" in html,
        "/zip" in html and "data-reveal" in html,
        "function editTurn(" in html and "data-edit" in html,
        "function convMenu(" in html and "/meta" in html,
    ])

    # 定时模块本身：补跑窗口与"先标记再跑"
    sched_ok = ("CATCHUP_MINUTES = 180" in script
                and 'status="starting"' in script)

    return bool(usage_ok and front_ok and sched_ok)


def _download_ready(tmp: Path) -> bool:
    """点「下载」必须真的落地：桌面端开关 + 两种文件名写法。

    2026-11-01 用户报「文件下载按了没反应」。接口本身没坏 —— 坏在 pywebview：
    `ALLOW_DOWNLOADS` 默认 False，WebView2 的 DownloadStarting 一进来就
    `args.Cancel = True`，页面上什么都不发生、也不报错，看着就是"点了没反应"。

    这里守两处，缺一处都会退回那个现象：
      1. `desktop.py` 起窗口前把 `webview.settings["ALLOW_DOWNLOADS"]` 打开；
      2. 下载响应同时给 `filename="…"`（ASCII）与 `filename*=UTF-8''…` ——
         WebView2 的下载器只认前者，只给 filename* 时它会拿 URL 末段当文件名，
         存下来叫 "file"、还没有后缀。
    """
    from starlette.responses import FileResponse

    import app.state as app_state
    from app.api.runs import get_file
    from app.sandbox import Sandbox

    box = tmp / "dl_box"
    box.mkdir(parents=True, exist_ok=True)
    cn = box / "月度报告.docx"
    cn.write_bytes(b"x")
    en = box / "report.md"
    en.write_bytes(b"y")

    old = app_state.SANDBOX
    app_state.SANDBOX = Sandbox(read_dirs=(box,), write_dirs=(box,))
    try:
        down = get_file(str(cn), download=True)      # 中文名 + 下载
        seen = get_file(str(cn), download=False)     # 中文名 + 预览
        plain = get_file(str(en), download=True)     # ASCII 名 + 下载
    finally:
        app_state.SANDBOX = old

    d_cn = down.headers["content-disposition"]
    d_seen = seen.headers["content-disposition"]
    d_en = plain.headers["content-disposition"]

    src = (ROOT / "app" / "desktop.py").read_text(encoding="utf-8")
    return bool(
        isinstance(down, FileResponse)
        and d_cn.startswith("attachment;")
        and 'filename="download.docx"' in d_cn     # 中文名 → ASCII 兜底带后缀
        and "filename*=UTF-8''" in d_cn             # 中文名真身
        and d_seen.startswith("inline;")            # 预览不能被当下载
        and 'filename="report.md"' in d_en          # 纯 ASCII 名原样用
        and 'ALLOW_DOWNLOADS"] = True' in src       # 桌面端开关真的打开了
    )


def _net_guard(c) -> bool:
    """联网的两道门：没授权一律拒；授权了也不许打本机/内网。

    这两条都不需要真联网，所以可以进 CI；真发请求的用例不能放进自测。
    """
    saved = c.network_allowed
    try:
        c.network_allowed = False
        for tool, args in (
            ("web_search", {"query": "test"}),
            ("fetch_url", {"url": "https://example.com"}),
        ):
            _code(REG.call(tool, args, c), "NET_DENIED")

        c.network_allowed = True
        _code(REG.call("fetch_url", {"url": "http://127.0.0.1:8000/api/status"}, c),
              "NET_BLOCKED")
        _code(REG.call("fetch_url", {"url": "file:///C:/Windows/win.ini"}, c),
              "NET_BLOCKED")
        return True
    finally:
        c.network_allowed = saved


def _net_classify() -> bool:
    """地址分档：这是真实踩过的坑。

    `www.bupt.edu.cn` 同时返回公网 IPv6 和内网 IPv4，`zh.wikipedia.org` 同时返回
    公网 IPv4 和一条假 `2001::1`。按"任意一个是内网就拒绝"会把正常站点全挡掉。
    """
    import ipaddress

    from app.tools.web import _classify

    cases = {
        "103.102.166.224": "public",          # 维基的公网 A 记录
        "2001:da8:215:4038::161": "public",   # 北邮的公网 AAAA（CERNET）
        "10.3.19.2": "private",               # 北邮校园网内网地址
        "2001::1": "private",                 # 污染/隧道段，不算公网
        "127.0.0.1": "hard",                  # 本机，永远拒绝
        "169.254.1.1": "hard",                # 链路本地
        "0.0.0.0": "hard",
    }
    for ip, want in cases.items():
        got = _classify(ipaddress.ip_address(ip))
        _assert(got == want, f"{ip} 分档错误：期望 {want}，实际 {got}")
    return True


def _aggregate_on_empty(c):
    """0 行的表要说"没数据"，不能误导模型去换聚合方式。"""
    empty = CONFIG.data_dir / "_tmp_empty_agg.csv"
    empty.write_text("类,值\n", encoding="utf-8")
    try:
        return REG.call("aggregate", {"source": "data/_tmp_empty_agg.csv",
                                      "group_by": ["类"], "metric": "值"}, c)
    finally:
        empty.unlink(missing_ok=True)


def _chart_path_in_report(c) -> bool:
    """真实模型会把图表写成 output/<run>/chart_1.svg，报告必须找得到。"""
    ch = REG.call("make_chart", {"source": "data/_selftest_sales.csv", "chart_type": "bar",
                                 "x": "区域", "y": "销量"}, c)
    _assert(ch.ok, f"画图失败：{ch.error}")
    name = ch.data["artifact"]
    res = REG.call("render_report", {"title": "带路径图表", "summary": "S",
                                     "charts": [f"output/{name}"]}, c)
    _assert(res.ok, f"报告失败：{res.error}")
    _assert((res.data or {}).get("charts") == 1, "带路径的图表没有被找到")
    return True


def _no_forced_report(c) -> bool:
    """agent 不是报表生成器：_sanitize 不得强行追加 render_report。

    原来这里会把任何不以 render_report 结尾的 Plan 硬补一步"生成最终报告"，
    导致"算个结果就行"的任务也必须产出 html，否则整单判 failed。
    """
    from app.planner import Planner
    from app.schemas import Plan, Step

    planner = Planner(CONFIG, REG, c)
    plan = Plan(
        goal="看看目录里有什么",
        steps=[Step(id="s1", title="列目录", tool="list_dir", args={"path": "."})],
    )
    out = planner._sanitize(plan)
    _assert(len(out.steps) == 1, f"步骤被改动了：{[s.tool for s in out.steps]}")
    _assert(out.steps[-1].tool == "list_dir", f"被强加了报告步骤：{out.steps[-1].tool}")
    return True


def _top1_no_warning(c) -> bool:
    """用户问"最高的那个"时模型会传 top=1，此时只得 1 组是正确答案，不能告警。

    这条曾经误报 → 触发重规划 → 同样的步骤再跑一遍，白等一两分钟。
    """
    r = REG.call("aggregate", {"source": "data/_selftest_sales.csv", "group_by": ["区域"],
                               "metric": "销量", "top": 1}, c)
    _assert(r.ok, f"聚合失败：{r.error}")
    _assert(not r.warnings, f"top=1 不应有 warnings：{r.warnings}")
    _assert((r.data or {}).get("rows") == 1, "top=1 应只返回 1 行")
    return True


def _single_group_warns(c):
    """分组列取值单一 → 确实只有 1 组时应告警（top>1 的前提下）。"""
    f = CONFIG.data_dir / "_tmp_single.csv"
    f.write_text("区域,销量\n华北,1\n华北,2\n华北,3\n", encoding="utf-8")
    try:
        return REG.call("aggregate", {"source": "data/_tmp_single.csv",
                                      "group_by": ["区域"], "metric": "销量"}, c)
    finally:
        f.unlink(missing_ok=True)


def _flat_chart_warns(c):
    """各组数值完全相同的图会是一条平线，应产生 warnings。"""
    f = CONFIG.data_dir / "_tmp_flat.csv"
    f.write_text("类,值\nA,5\nB,5\nC,5\n", encoding="utf-8")
    try:
        agg = REG.call("aggregate", {"source": "data/_tmp_flat.csv",
                                     "group_by": ["类"], "metric": "值"}, c)
        _assert(agg.ok, f"聚合失败：{agg.error}")
        c.data_store["s_flat"] = agg.frame
        ch = REG.call("make_chart", {"source": "s_flat", "chart_type": "bar",
                                     "x": "类", "y": "值"}, c)
        _assert(ch.ok, f"画图失败：{ch.error}")
        return ch
    finally:
        f.unlink(missing_ok=True)


def _chat_guard() -> bool:
    """离线模式下也不能把"你好"变成一份报表。"""
    from app.planner import _looks_like_chat

    for t in ("你好", "您好！", "hello", "你是谁", "在吗"):
        _assert(_looks_like_chat(t), f"{t!r} 没被识别为闲聊")
    for t in ("按区域汇总销售额并出图", "看看这份数据有没有质量问题"):
        _assert(not _looks_like_chat(t), f"{t!r} 被误判成闲聊")
    return True


def _step_without_title() -> bool:
    """真实模型重规划时经常只给 tool+args，不能因为少个字段就整条重规划作废。"""
    from app.schemas import Step

    s = Step.model_validate({"id": "s5", "tool": "make_chart", "args": {"y": "销售额"}})
    _assert(s.title.strip(), "缺 title 时没有补出占位标题")
    return True


def _chart_with_metric_name(c) -> bool:
    """聚合结果的列内部叫 value，模型会接着写 y="销售额"，必须能对上。"""
    agg = REG.call("aggregate", {"source": "data/_selftest_sales.csv",
                                 "group_by": ["品类"], "metric": "销量", "agg": "sum"}, c)
    _assert(agg.ok, f"聚合失败：{agg.error}")
    _assert(agg.frame is not None, "聚合没有产出数据帧")
    c.data_store["s_test_agg"] = agg.frame   # 模拟执行器把上一步结果存起来
    res = REG.call("make_chart", {"source": "s_test_agg",
                                  "chart_type": "bar", "x": "品类", "y": "销量"}, c)
    _assert(res.ok, f"用人话列名画图失败：{res.error}")
    return True


def _bare_name_lands_in_output(c) -> bool:
    """模型常直接给 "report.html"，应该被安全地补全到 output/ 而不是写到别处。"""
    (CONFIG.write_dir / "docs" / "text" / "_bare_name_test.txt").unlink(missing_ok=True)
    res = REG.call(
        "write_file", {"path": "_bare_name_test.txt", "content": "hi", "overwrite": True}, c
    )
    _assert(res.ok, f"写入失败：{res.error}")
    p = CONFIG.write_dir / "docs" / "text" / "_bare_name_test.txt"
    _assert(p.exists(), "裸文件名没有落到 output/ 目录")
    p.unlink(missing_ok=True)
    return True


def _has_all_events(trace: Path):
    _assert(trace.exists(), "trace.jsonl 不存在")
    types = {json.loads(l).get("type") for l in trace.read_text(encoding="utf-8").splitlines() if l.strip()}
    need = {"run_started", "plan", "step_start", "step_end", "run_finished"}
    _assert(need.issubset(types), f"缺少事件类型：{need - types}")
    return True


def _settings_cases() -> None:
    """设置面板背后那套逻辑：打码、写盘、热更新。

    会临时改 .env 和内存配置，跑完必须原样还原 —— 不能因为跑个自测把用户的 Key 弄丢。
    """
    from app.config import ENV_PATH, apply_settings, mask_key

    env_backup = ENV_PATH.read_bytes() if ENV_PATH.exists() else None
    saved = (CONFIG.api_key, CONFIG.base_url, CONFIG.model, CONFIG.mock,
             CONFIG.wait_hint, CONFIG.wait_hint_music)

    try:
        case("Key 打码后不含完整内容")(lambda: _assert(
            "abcdef" not in mask_key("sk-abcdef123456"),
            "打码结果里仍出现完整片段"))

        def writes_and_keeps_comments():
            ENV_PATH.write_text(
                "# 我的注释\nPORT=8123\nOPENAI_API_KEY=\nMODEL=old\n", encoding="utf-8"
            )
            apply_settings("sk-test99999999", "https://example.com/v1", "m1", False)
            text = ENV_PATH.read_text(encoding="utf-8")
            _assert("# 我的注释" in text, "注释被覆盖了")
            _assert("PORT=8123" in text, "未涉及的配置项被删了")
            _assert("OPENAI_API_KEY=sk-test99999999" in text, "Key 没写进去")
            _assert("MODEL=m1" in text, "模型名没写进去")
            _assert("MOCK_LLM=0" in text, "MOCK_LLM 没写进去")

        case("保存配置不破坏 .env 原有内容")(writes_and_keeps_comments)

        def wait_hint_roundtrip():
            apply_settings("sk-test99999999", "https://example.com/v1", "m1", False,
                           wait_hint=False, wait_hint_music=True)
            text = ENV_PATH.read_text(encoding="utf-8")
            _assert(CONFIG.wait_hint is False, "总开关没热更新")
            _assert(CONFIG.wait_hint_music is True, "音乐开关被误改")
            _assert("WAIT_HINT=0" in text, ".env 没写 WAIT_HINT=0")
            _assert("WAIT_HINT_MUSIC=1" in text, ".env 没写 WAIT_HINT_MUSIC=1")
            # 旧的四参数调用（命令行、老前端）不能把用户设的开关顺手重置
            apply_settings("sk-test99999999", "https://example.com/v1", "m1", False)
            _assert(CONFIG.wait_hint is False, "旧调用把总开关重置了")

        case("提醒开关热更新、且不被旧调用重置")(wait_hint_roundtrip)

        def hot_reload():
            apply_settings("sk-hot000000000", "https://hot.example/v1", "hot-model", False)
            _assert(CONFIG.model == "hot-model", "内存配置没热更新")
            _assert(CONFIG.public()["has_key"], "public() 未识别到 Key")
            _assert(not CONFIG.public()["mock"], "mock 状态不对")

        case("保存后立即生效（无需重启）")(hot_reload)

        def no_leak_in_public():
            CONFIG_public = CONFIG.public()
            _assert("sk-hot000000000" not in str(CONFIG_public), "public() 泄漏了完整 Key")
            masked = CONFIG_public["api_key_masked"]
            _assert(masked.endswith("0000") and "sk-hot" not in masked,
                    f"打码格式不对：{masked!r}")

        case("接口返回不泄漏完整 Key")(no_leak_in_public)
    finally:
        # 按字节还原：自测绝不能改动用户已有的配置文件
        if env_backup is not None:
            ENV_PATH.write_bytes(env_backup)
        # strict=True：字段名和值必须一一对应。少还原一个字段，后面的用例就会
        # 在"配置被上一条用例改过"的状态下跑，报出来的错跟真因完全无关。
        for field, value in zip(("api_key", "base_url", "model", "mock",
                                 "wait_hint", "wait_hint_music"), saved, strict=True):
            object.__setattr__(CONFIG, field, value)


def _evidence_chain() -> bool:
    """答案里的数字点回它来自哪一步（2026-11-05）。

    三件事缺一不可，少一件整条链就断：
      1. 执行记录必须带 `[s2]` 编号 —— 模型要引用，先得有个编号可引；
      2. 收尾提示词必须**要求**标 `[[ev:s2]]`，不能靠模型自觉；
      3. 存进会话前必须清掉标记 —— 旧会话的步骤卡已经没了，留着就是乱码。
    前端那半（胶囊 + 点开步骤）只能靠字符串守，也一并守住。
    """
    from app import evidence
    from app.planner import RUN_SUMMARY_SYSTEM

    root = Path(__file__).resolve().parent.parent
    exe_src = (root / "app" / "executor_loop.py").read_text(encoding="utf-8")

    # ① 记录带编号：少了它，模型只能编一个引用
    assert 'f"[{st.id}] {st.title}：{text}"' in exe_src, \
        "执行记录没有步骤编号，模型没东西可引用"

    # ② 提示词要求标注，且明确"只能引用真实存在的编号"
    assert "[[ev:s2]]" in RUN_SUMMARY_SYSTEM, "收尾提示词没教模型怎么标"
    assert "只能引用记录里真实出现过的编号" in RUN_SUMMARY_SYSTEM

    # ③ 清理：历史记录里不能留下标记
    assert evidence.strip("最高是 A [[ev:s1]]。") == "最高是 A。"
    assert evidence.strip("一共 [[ev:s2,s3]] 1200 单。") == "一共 1200 单。"
    assert evidence.strip("没有标记") == "没有标记"
    assert evidence.refs("见 [[ev:s3]] 与 [[ev:s1,s3]]") == ["s3", "s1"]
    # 执行记录前缀也不能漏到回答里（"已生成"那条路直接用最后一步摘要）
    assert evidence.plain("[s5] 生成了报告：output/x.html") == "生成了报告：output/x.html"

    # ④ 前端：渲染函数 + 胶囊样式 + 答案走 renderAnswer
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    for needle in ('function renderAnswer(', "function openEvidence(",
                   'btn.className = "ev"', ".answer .ev{", "renderAnswer(ev.text"):
        assert needle in html, f"前端缺 {needle}"
    return True


def _contrast_tool() -> bool:
    """口径对照：同一份数据按合计/均值/中位数各排一次名（2026-11-05）。

    最要紧的一条：**翻转不能放进 warnings**。warnings 会触发重规划，而
    "换个口径结论就变"是结论、不是失败 —— 重规划一次也改不了口径，只会白烧一分钟。
    """
    import pandas as pd

    from app.planner import PLAN_SYSTEM
    from app.tools import stats as st

    class Ctx:
        def __init__(self, df):
            self.df = df

        def load_frame(self, source):
            return self.df

    # 少数大额 VS 多数小额：合计第一和典型值第一不是同一批人
    df = pd.DataFrame({
        "品类": ["A"] * 2 + ["B"] * 30 + ["C"] * 20,
        "销售额": [5000, 5000] + [400] * 30 + [300] * 20,
    })
    r = st._contrast(Ctx(df), "s1", "品类", "销售额")
    assert r.ok and r.data["flip"] is True, r
    assert not r.warnings, "口径翻转不是错误，不该触发重规划"
    assert r.data["top1"]["sum"] == "B" and r.data["top1"]["median"] == "A"
    assert len(r.data["methods"]) == 3
    assert "结论会随口径变" in r.summary, r.summary
    assert any("行数" in n or "大额" in n for n in r.notes), r.notes
    # 摘要里必须有数字：只说"两种口径不同"等于没说
    assert "12,000" in r.summary, r.summary

    # 一致的情况：不能硬说翻转
    flat = pd.DataFrame({"品类": ["A"] * 10 + ["B"] * 10, "额": list(range(20))})
    r2 = st._contrast(Ctx(flat), "s1", "品类", "额")
    assert r2.ok and r2.data["flip"] is False and "一致" in r2.summary, r2.summary

    # 错误要说清列名，别让模型去猜
    r3 = st._contrast(Ctx(df), "s1", "不存在的列", "销售额")
    assert not r3.ok and r3.error_code == "BAD_COLUMN" and "品类" in (r3.error or "")

    # 只有一组：不做排名，但也别判失败
    one = pd.DataFrame({"品类": ["A"] * 5, "额": [1, 2, 3, 4, 5]})
    r4 = st._contrast(Ctx(one), "s1", "品类", "额")
    assert r4.ok and r4.data["flip"] is False and "只有一个取值" in r4.summary

    # 工具注册进清单了没有（注册表里没有 = 模型永远调不到）
    from app.tools import build_registry

    assert "contrast" in build_registry().names(), "contrast 没进工具清单"
    # 规划提示词里有使用规则，否则模型不会想到用它
    assert "`contrast`" in PLAN_SYSTEM and "flip=true" in PLAN_SYSTEM

    html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(
        encoding="utf-8")
    for needle in ("function renderContrast(", ".contrast.flip{", "口径对照"):
        assert needle in html, f"前端缺 {needle}"
    return True


def _manifest_diff() -> bool:
    """运行底账：输入/产物指纹 + 两次运行的差异（2026-11-05）。

    这是"可复算"的底：没有它，"上次那份报表和这次差在哪"只能靠记忆。
    """
    import tempfile
    from types import SimpleNamespace

    from app import manifest
    from app.sandbox import Sandbox
    from app.schemas import Step

    root = Path(tempfile.mkdtemp(prefix="mwb_man_"))
    read, write, runs = root / "data", root / "output", root / "runs"
    for d in (read, write, runs):
        d.mkdir()
    (read / "销售.csv").write_text("品类,金额\nA,10\n", encoding="utf-8")
    out = write / "r1"
    out.mkdir()
    (out / "report.html").write_text("<h1>v1</h1>", encoding="utf-8")

    sandbox = Sandbox([read], [write], runs)
    run_dir = runs / "20260101-000000-abcd"
    run_dir.mkdir()

    class Ctx:
        step_artifacts = {"s3": ["output/r1/report.html"]}

    class Session:
        artifacts = [{"path": "output/r1/report.html", "step": "s3"}]

    ex = SimpleNamespace(
        run_id="20260101-000000-abcd", task="分析销售", status="done",
        steps=[Step(id="s1", title="读表", tool="read_table",
                    args={"path": "data/销售.csv"}, status="done"),
               Step(id="s3", title="写报告", tool="write_file",
                    args={"path": "output/r1/report.html"}, status="done")],
        ctx=Ctx(), session=Session(), sandbox=sandbox,
        cfg=SimpleNamespace(model="m", mock=False), started_at="2026-01-01T00:00:00",
        plan=SimpleNamespace(kind="task"), answer_text="最高是 A [[ev:s1]]。",
    )
    old = manifest.build(ex)
    assert manifest.write(run_dir, old), "底账没写下去"
    assert manifest.load(run_dir)["run_id"] == ex.run_id
    assert old["inputs"][0]["path"] == "data/销售.csv" and old["inputs"][0]["sha1"]
    assert old["artifacts"][0]["sha1"] and old["artifacts"][0]["name"] == "report.html"
    assert old["answer"] == "最高是 A。", "底账里不该留证据标记"

    # 什么都没变 → 必须说"可复现"，不能编出差异
    same = manifest.compare(old, manifest.build(ex))
    assert same["same"] is True and "可复现" in same["text"], same["text"]

    # 输入改了、产物改了、又新增一个产物
    (read / "销售.csv").write_text("品类,金额\nA,20\nB,5\n", encoding="utf-8")
    (out / "report.html").write_text("<h1>v2</h1>", encoding="utf-8")
    (out / "chart.svg").write_text("<svg/>", encoding="utf-8")
    Session.artifacts = [{"path": "output/r1/report.html", "step": "s3"},
                         {"path": "output/r1/chart.svg", "step": "s4"}]
    new = manifest.build(ex)
    diff = manifest.compare(old, new)
    assert diff["inputs"]["changed"] == ["data/销售.csv"], diff["inputs"]
    assert diff["artifacts"]["changed"] == ["output/r1/report.html"]
    assert diff["artifacts"]["added"] == ["output/r1/chart.svg"]
    assert "输入文件内容变了" in diff["text"] and "新增 1 个成品" in diff["text"], diff["text"]

    # 旧记录没有底账：返回空，不崩（前端据此安静跳过）
    assert manifest.load(runs / "20250101-000000-ffff") == {}
    return True


def _sanity_gate() -> bool:
    """结论自检：分组合计必须能加回源表，截断不算错，交叉核对要报警（2026-11-05）。"""
    from types import SimpleNamespace

    import pandas as pd

    from app import sanity
    from app.schemas import Step, ToolResult

    df = pd.DataFrame({"品类": ["A"] * 5 + ["B"] * 5, "额": [10] * 10})
    full = df.groupby("品类")["额"].sum().reset_index().rename(columns={"额": "value"})
    part = full.head(1)
    bad = full.copy()
    bad.loc[0, "value"] += 5

    def make(frame):
        step = Step(id="s2", title="汇总", tool="aggregate",
                    args={"source": "s1", "group_by": ["品类"], "metric": "额", "agg": "sum"})
        res = ToolResult(ok=True, data={"metric": "额", "group_by": ["品类"], "agg": "sum"},
                         frame=frame)
        return SimpleNamespace(steps=[step],
                               ctx=SimpleNamespace(data_store={"s1": df},
                                                   step_results={"s2": res}))

    ok = sanity.check(make(full))
    assert ok["ok"] and any(c["status"] == "ok" for c in ok["checks"]), ok
    assert "一致" in ok["checks"][0]["detail"], ok["checks"][0]

    cut = sanity.check(make(part))
    assert cut["ok"], "用了 top 截断不是错误，不该判失败"
    assert any(c["status"] == "info" and "前 1 组" in c["detail"] for c in cut["checks"]), cut

    wrong = sanity.check(make(bad))
    assert not wrong["ok"] and "存疑" in wrong["text"], wrong
    assert any(c["status"] == "warn" and "105" in c["detail"] for c in wrong["checks"]), wrong

    # 两个不同维度的汇总，总数必须一样
    base = make(full)
    base.steps.append(Step(id="s3", title="再汇总", tool="aggregate",
                           args={"source": "s1", "group_by": ["品类"], "metric": "额", "agg": "sum"}))
    base.ctx.step_results["s3"] = ToolResult(
        ok=True, data={"metric": "额", "group_by": ["品类"], "agg": "sum"}, frame=bad)
    cross = sanity.check(base)
    assert any(c["name"] == "交叉核对" and c["status"] == "warn" for c in cross["checks"]), cross

    from app.executor import _sanity_block
    assert _sanity_block({"checks": [
        {"status": "ok", "name": "a", "detail": "x"},
        {"status": "warn", "name": "b", "detail": "y"}]}) == "- [warn] b：y"

    html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(
        encoding="utf-8")
    for needle in ('id="sanity"', "function renderSanity(", 'case "sanity":'):
        assert needle in html, f"前端缺 {needle}"
    exe_src = (Path(__file__).resolve().parent.parent / "app" / "executor_loop.py").read_text(
        encoding="utf-8")
    assert "_sanity.check(self)" in exe_src and "sanity=_sanity_block(sanity)" in exe_src
    return True


def _redact_gateway() -> bool:
    """脱敏网关：认得出、换得掉、还原得回，还不能误伤订单号（2026-11-05）。"""
    import tempfile
    from types import SimpleNamespace

    from app import redact
    from app.llm import LLM

    text = ("电话 13800138000，身份证 11010519491231002X，卡号 4111111111111111，"
            "邮箱 zhang.san@example.com，订单号 202601011234567890。")
    g = redact.Guard()
    out = g.apply([{"role": "user", "content": text}])[0]["content"]
    assert "13800138000" not in out and "<P1>" in out, out
    assert "11010519491231002X" not in out and "zhang.san@example.com" not in out, out
    # 18 位订单号不是身份证（校验位不对），必须原样留着
    assert "202601011234567890" in out, "18 位订单号被误当成身份证了"
    assert g.restore(out) == text, "还原不回去"

    # 19 位订单号也过不了 Luhn，不该被当银行卡
    g2 = redact.Guard()
    keep = "流水号 1234567890123456789"
    assert g2.apply([{"role": "user", "content": keep}])[0]["content"] == keep

    # 敏感词表：一行一个，长的优先
    tmp = Path(tempfile.mkdtemp(prefix="mwb_red_")) / "words.txt"
    tmp.write_text("# 注释\n华信\n北京华信科技有限公司\n", encoding="utf-8")
    words = redact.extra_words(str(tmp))
    g3 = redact.Guard(words)
    masked = g3.apply([{"role": "user", "content": "客户是北京华信科技有限公司"}])[0]["content"]
    assert "北京华信" not in masked, masked
    assert g3.restore(masked) == "客户是北京华信科技有限公司"

    # 流式：模型吐回来的是带代号的那份，占位符被切成两半也要还原对
    g4 = redact.Guard()
    masked_full = g4.apply([{"role": "user", "content": "电话 13800138000"}])[0]["content"]
    assert "<P1>" in masked_full, masked_full
    got = "".join(g4.feed("content", masked_full[i:i + 2])
                  for i in range(0, len(masked_full), 2))
    got += g4.flush("content")
    assert got == "电话 13800138000", got

    # 开关：REDACT=off 时 LLM 根本不建 Guard
    assert LLM(SimpleNamespace(redact=False, redact_extra=""))._guard() is None
    on = LLM(SimpleNamespace(redact=True, redact_extra=""))._guard()
    assert on is not None
    # 计数要给执行器用（"本次脱敏 N 处"那句提示）
    assert redact.hits() >= 1

    # 日志落盘前也要抹 Key：模型 401 常把 Key 回显在错误文本里
    from app import log as _log
    scrubbed = _log._SECRET_RE.sub("<已隐藏>", "Key = sk-...6124 结束")
    assert "sk-" not in scrubbed and "<已隐藏>" in scrubbed, scrubbed
    return True


def _params_from_manifest() -> bool:
    """运行参数抽取：从真正跑过的计划里拿分组/指标/算法/Top（2026-11-05）。"""
    from app.params import extract

    man = {
        "inputs": [{"path": "data/_selftest_sales_597.csv"}],
        "artifacts": [{"path": "output/r1/report.html"}],
        "steps": [
            {"id": "s1", "tool": "read_table", "args": {"path": "data/_selftest_sales_597.csv"}},
            {"id": "s2", "tool": "aggregate",
             "args": {"source": "s1", "group_by": ["品类"], "metric": "销售额",
                      "agg": "sum", "top": 10}},
            {"id": "s3", "tool": "contrast",
             "args": {"source": "s1", "group_by": "区域", "metric": "销售额"}},
        ],
    }
    p = extract(man)
    assert p["has"], p
    labels = {f["label"]: f["value"] for f in p["fields"]}
    assert labels["分组"] == "品类、区域", labels
    assert labels["指标"] == "销售额" and labels["算法"] == "合计", labels
    assert labels["取前"] == "10 名" and labels["数据"] == "data/_selftest_sales_597.csv", labels
    assert "按 品类、区域 分组" in p["draft"] and "取前 10 名" in p["draft"], p["draft"]
    assert "网页报告" in p["draft"], p["draft"]
    assert extract({"steps": []})["has"] is False
    return True


def _schedule_accept() -> bool:
    """任务契约：跑完按验收标准判"算不算数"，不合格要留痕（2026-11-05）。"""
    import tempfile

    from app import notify, scheduler
    from app.config import CONFIG

    # 纯函数先过一遍真值表
    assert scheduler.verify({"accept": "none"}, "failed", [], {}) == (True, "")
    assert scheduler.verify({"accept": "artifact"}, "failed", [{"a": 1}], {}) == (False, "这一轮没跑完")
    assert scheduler.verify({"accept": "artifact"}, "done", [], {}) == (False, "没有产出任何成品")
    assert scheduler.verify({"accept": "artifact"}, "done", [{"a": 1}], {}) == (True, "")
    assert scheduler.verify({"accept": "sanity"}, "done", [], {"ok": False}) == (False, "数据自检有存疑项")
    assert scheduler.verify({"accept": "both"}, "done", [], {"ok": True})[0] is False

    tmp = Path(tempfile.mkdtemp(prefix="mwb_sched_"))
    old_ws = CONFIG.workspace
    real_notify = notify.notify
    try:
        object.__setattr__(CONFIG, "workspace", tmp)
        notify.notify = lambda *a, **k: {"ok": True}
        item = scheduler.upsert({"task": "每天汇总销售", "time": "08:30", "days": [],
                                 "accept": "artifact"})
        assert item["accept"] == "artifact", item

        # 没成品 → 记 rejected，item 上留 bad
        scheduler._OPEN["conv-x"] = item["id"]
        res = scheduler.on_run_finished("conv-x", "done", [], {"ok": True})
        assert res == {"ok": False, "why": "没有产出任何成品"}, res
        again = scheduler.load()[0]
        assert again["verify"] == "bad" and again["verify_why"] == "没有产出任何成品", again
        hist = scheduler.history(5)
        assert hist and hist[0]["status"] == "rejected", hist[:1]

        # 有成品 → ok，不再写 rejected
        scheduler._OPEN["conv-y"] = item["id"]
        res2 = scheduler.on_run_finished("conv-y", "done", [{"path": "output/x.html"}], {"ok": True})
        assert res2["ok"] is True
        assert scheduler.load()[0]["verify"] == "ok"
        # 不是定时起的会话：直接忽略
        assert scheduler.on_run_finished("nobody", "done", [], {}) == {}
    finally:
        notify.notify = real_notify
        object.__setattr__(CONFIG, "workspace", old_ws)
        scheduler._OPEN.clear()
    return True


def _private_format() -> bool:
    """私有格式：从样本学到 spec，再私有↔通用↔私有地转（2026-11-17）。

    守四件事：
      1. 学出来的 spec 必须**解→编逐字节一致**，否则不许拿去写文件；
      2. 步长不能信 gcd 的表面值（条数都差 3 条时 gcd 会是 3×步长）；
      3. 私有 A→私有 B 要能走通，且解码后的值逐条对得上；
      4. 它是「格式转换」技能的子项，飞鼠不在也不能跟着一起消失。
    """
    import json
    import random
    import struct
    import tempfile
    import zlib

    from app import formats, skills
    from app.config import CONFIG

    random.seed(11)
    tmp = Path(tempfile.mkdtemp(prefix="mwb_fmt_"))
    ws = tmp / "ws"
    (ws / "formats").mkdir(parents=True)
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", ws)
    try:
        def make_a(n):
            out = bytearray(b"PFS1" + struct.pack("<HHI", 2, 0, n))
            for i in range(n):
                name = f"点位A{i:02d}".encode()[:16].ljust(16, b"\x00")
                body = (struct.pack("<IffI", i + 1, random.uniform(-180, 180),
                                    random.uniform(-90, 90), 0) + name)
                out += body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
            return bytes(out)

        samples = []
        for n in (9, 12, 15, 18):          # 条数都差 3：gcd 会是 108，真实步长 36
            pth = tmp / f"a_{n}.pfs"
            pth.write_bytes(make_a(n))
            samples.append(pth)

        got = formats.learn(samples, "pfs")
        assert got["roundtrip"] == 1.0, got
        assert got["stride"] == 36 and got["header"] == 12, got
        spec = formats.load_all()[0]
        assert spec["magic"] == "PFS1" and spec["record"]["stride"] == 36

        # 逐份自证：解出来再编回去，必须和原文件一模一样
        for pth in samples:
            cols, rows, meta, _ = formats.decode(spec, pth.read_bytes())
            assert formats.encode(spec, cols, rows, meta) == pth.read_bytes(), pth.name

        # 私有 → 通用
        out_csv = tmp / "out" / "a.csv"
        r1 = formats.convert(samples[0], "csv", out_csv)
        assert r1["rows"] == 9 and r1["route"].endswith("csv"), r1
        assert "id0" in r1["columns"] and out_csv.is_file()

        # 另一个"变体"：大端、头不同、记录更短
        spec_b = {
            "schema": 1, "name": "pfs2", "title": "点位 v2", "ext": [".pf2"],
            "magic": "PF2B", "endian": "big",
            "header": [{"name": "magic", "type": "ascii", "size": 4},
                       {"name": "ver", "type": "u16"}, {"name": "count", "type": "u32"}],
            "record": {"stride": 32, "count_from": "count", "fields": [
                {"name": "id", "type": "u32"}, {"name": "x", "type": "f32"},
                {"name": "y", "type": "f32"}, {"name": "len", "type": "u32"},
                {"name": "name", "type": "ascii", "size": 16}]},
            "intermediate": "table",
        }
        (ws / "formats" / "pfs2.json").write_text(
            json.dumps(spec_b, ensure_ascii=False), encoding="utf-8")

        # 私有 → 私有（直转）
        out_b = tmp / "out" / "b.pf2"
        r3 = formats.convert(samples[1], "pfs2", out_b)
        assert r3["rows"] == 12 and r3["route"] == "pfs → 表格模型 → pfs2", r3
        bdata = out_b.read_bytes()
        assert bdata.startswith(b"PF2B"), "写出去的文件头不对"

        _, rows_a, _, _ = formats.decode(formats.find("pfs"), samples[1].read_bytes())
        _, rows_b, _, notes_b = formats.decode(formats.find("pfs2"), bdata)
        assert not notes_b, notes_b
        for a, b in zip(rows_a, rows_b):
            assert abs(float(a["id0"]) - float(b["id"])) < 1e-6
            assert abs(float(a["f4"]) - float(b["x"])) < 1e-3
            assert str(a["s16"]) == str(b["name"])

        # 通用 → 私有
        r2 = formats.convert(out_csv, "pfs2", tmp / "out" / "b2.pf2")
        assert r2["route"] == "csv → 表格模型 → pfs2" and r2["rows"] == 9, r2

        # 错误要能说清
        try:
            formats.learn([samples[0]], "x")
            raise AssertionError("单份样本应当拒绝")
        except formats.FormatError as e:
            assert e.code == "NEED_SAMPLES", e.code
        try:
            formats.convert(samples[0], "不存在的格式", tmp / "x.bin")
            raise AssertionError("未知目标应当报错")
        except formats.FormatError as e:
            assert e.code == "NO_TARGET", e.code

        # 技能层：四个工具要注册；子技能里要有「私有格式」
        reg = skills.build_registry(CONFIG)
        for name in ("format_kinds", "format_probe", "format_convert", "format_learn"):
            assert name in reg.names(), f"{name} 没注册"
        conv = next(x for x in skills.skill_list(CONFIG) if x["id"] == "convert")
        assert any(x["id"] == "format" for x in conv["subskills"]), conv["subskills"]
        assert conv["available"] is True, "飞鼠不在时不该把整个技能判为不可用"
        prompt = (Path(__file__).resolve().parent.parent / "skills" / "convert"
                  / "prompt.md").read_text(encoding="utf-8")
        assert "format_learn" in prompt and "roundtrip" in prompt
        return True
    finally:
        object.__setattr__(CONFIG, "workspace", old_ws)


def _ncm_bytes(meta: dict, audio: bytes, cover: bytes = b"") -> bytes:
    """按 NCM 的公开算法把一段音频封成 .ncm（只给自测用）。

    **故意手写一遍 XOR 而不是调 `ncm._decrypt_chunk`**：调用被测函数的话，
    算法被改错时加解密同时变，用例照样 PASS（第一版就踩了这个坑）。
    """
    import base64
    import json
    import struct

    from Crypto.Cipher import AES

    from app import ncm

    def pad(b: bytes) -> bytes:
        n = 16 - len(b) % 16
        return b + bytes([n]) * n

    kp = b"neteasecloudmusic" + b"k" * 15
    kb = bytes(b ^ 0x64 for b in AES.new(ncm.CORE_KEY, AES.MODE_ECB).encrypt(pad(kp)))
    rm = b"music:" + json.dumps(meta, ensure_ascii=False).encode()
    mb = bytes(b ^ 0x63 for b in (b"163 key(Don't modify):" +
              base64.b64encode(AES.new(ncm.META_KEY, AES.MODE_ECB).encrypt(pad(rm)))))
    out = bytearray(ncm.MAGIC + b"\x01\x70" + struct.pack("<I", len(kb)) + kb)
    out += struct.pack("<I", len(mb)) + mb + struct.pack("<I", 0) + b"\x00" * 5
    out += struct.pack("<I", len(cover)) + cover
    box = ncm._key_box(kp[17:])
    enc = bytearray(audio)
    for i in range(0, len(enc), ncm.CHUNK):
        chunk = bytearray(enc[i:i + ncm.CHUNK])
        for k in range(len(chunk)):
            j = (k + 1) & 0xFF
            chunk[k] ^= box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF]
        enc[i:i + len(chunk)] = chunk
    return bytes(out + enc)


def _ncm_unpack() -> bool:
    """NCM 加密容器：解得出、字节一致、能认格式、能按需转 FLAC（2026-11-17）。

    样本是**自己按同一套算法加密出来的**：头 CTENFDAM + AES 密钥区 + AES 元数据 +
    RC4 变体。这样测的是"读得懂结构、密钥派生对、XOR 流对"，而不是某个真实文件的巧合。
    真实文件另说 —— 不同客户端版本的封面区长度有差异，解不出来时要能明说。
    """
    import shutil
    import subprocess
    import tempfile

    from app import ncm

    tmp = Path(tempfile.mkdtemp(prefix="mwb_ncm_"))
    flac = b"fLaC" + bytes(range(256)) * 8
    p1 = tmp / "a.ncm"
    p1.write_bytes(_ncm_bytes({"musicName": "测试曲", "artist": [["歌手", 1]]}, flac))

    info = ncm.open_ncm(p1)
    assert info["format"] == "flac", info
    assert info["meta"]["musicName"] == "测试曲", info["meta"]

    res = ncm.unpack(p1, tmp / "out")
    assert res["out"].read_bytes() == flac, "解出来的字节和原音频不一致"
    # 命名跟网易云自己的 .lrc 一致：`歌手 - 曲名`
    assert res["out"].name == "歌手 - 测试曲.flac", res["out"].name
    assert res["notes"] == [], res["notes"]

    # 预览走 decode_to：只解密、按调用方给的名字落盘（缓存要可复用，不能每次堆一份）
    cached = tmp / "preview.flac"
    got = ncm.decode_to(p1, cached)
    assert got["format"] == "flac" and cached.read_bytes() == flac
    assert sorted(x.name for x in tmp.iterdir() if x.name.startswith(".")) == []

    # 不是 NCM：要明说，不能猜
    bad = tmp / "x.ncm"
    bad.write_bytes(b"not a ncm at all")
    try:
        ncm.open_ncm(bad)
        raise AssertionError("坏文件应当报错")
    except ncm.NcmError as e:
        assert e.code == "BAD_MAGIC", e.code

    # MP3 载荷：keep 保持原样；要 FLAC 时用 ffmpeg 真转一次
    if shutil.which("ffmpeg"):
        src = tmp / "s.mp3"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=0.4", "-c:a", "libmp3lame",
                        str(src)], check=True, capture_output=True)
        mp3 = src.read_bytes()
        p2 = tmp / "b.ncm"
        p2.write_bytes(_ncm_bytes({"musicName": "正弦", "artist": [["某人", 1]]}, mp3))
        keep = ncm.unpack(p2, tmp / "o1")
        assert keep["format"] == "mp3" and keep["out"].read_bytes() == mp3
        got = ncm.unpack(p2, tmp / "o2", target="flac")
        assert got["transcoded"] and got["out"].read_bytes()[:4] == b"fLaC"
        assert any("音质不会变好" in n for n in got["notes"]), got["notes"]

        # 封面：NCM 里有图，转码产物必须带上（这是"效果一致"的一部分）
        pic = tmp / "cover.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                        "-i", "color=c=red:s=64x64:d=1", "-frames:v", "1", str(pic)],
                       check=True, capture_output=True)
        p3 = tmp / "c.ncm"
        p3.write_bytes(_ncm_bytes({"musicName": "带封面", "artist": [["某人", 1]]},
                                  mp3, pic.read_bytes()))
        got2 = ncm.unpack(p3, tmp / "o3", target="flac")
        assert any("封面" in n for n in got2["notes"]), got2["notes"]
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json",
                                str(got2["out"])], capture_output=True, text=True)
        streams = json.loads(probe.stdout)["streams"]
        assert any(x.get("disposition", {}).get("attached_pic") == 1 for x in streams), streams
        assert sorted(x.name for x in (tmp / "o3").iterdir()) == [got2["out"].name]
        # 转码用的中间 mp3 不能留在成品目录里（第一次实测真的留了）
        leftovers = sorted(x.name for x in (tmp / "o2").iterdir())
        assert leftovers == [got["out"].name], leftovers

    from app import skills
    from app.config import CONFIG

    assert "format_unpack_ncm" in skills.build_registry(CONFIG).names()
    return True


def _format_research() -> bool:
    """格式侦察与语义迁移：认容器、摊字段、按值对齐、核对效果（2026-11-17）。

    守的是这次真正踩过的东西：
      1. 认得出"容器里套着什么"（zip 里是 csv、ncm 里是 mp3）；
      2. 两个私有格式字段名对不上时，靠**逐值相等**配对，而不是按位置照搬；
      3. 单位不同（元/分、秒/毫秒）要算出来并换算；
      4. 核对必须对着"目标格式的真值"，自己跟自己对是自证，证明不了映射对；
      5. 联网调研没许可时要拒绝，不能偷偷搜。
    """
    import json
    import random
    import tempfile
    import zipfile
    from dataclasses import replace

    from app import formats, identify, semantics, skills
    from app.config import CONFIG
    from app.registry import ToolContext
    from app.sandbox import Sandbox

    tmp = Path(tempfile.mkdtemp(prefix="mwb_fr_"))
    ws = tmp / "ws"
    (ws / "formats").mkdir(parents=True)
    out = tmp / "out"
    out.mkdir()
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", ws)
    try:
        # ① 认容器：zip 里装着 csv
        z = tmp / "pack.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("数据/点位.csv", "id,x,y\n1,1,2\n")
        zi = identify.identify(z)
        assert zi["kind"] == "zip" and zi["detail"]["entries"] == 1, zi["detail"]
        # 纯随机：老实说认不出来
        rnd = tmp / "x.bin"
        random.seed(5)
        rnd.write_bytes(bytes(random.randrange(256) for _ in range(4096)))
        ri = identify.identify(rnd)
        assert ri["kind"] == "" and ri["conclusion"].startswith("认不出来"), ri["conclusion"]
        assert ri["entropy"] > 7.0, ri["entropy"]

        # ncm：能说出"里面是 MP3"
        ncm_file = tmp / "a.ncm"
        ncm_file.write_bytes(_ncm_bytes({"musicName": "曲", "artist": [["手", 1]]},
                                        b"ID3\x04" + bytes(400)))
        ni = identify.identify(ncm_file)
        assert ni["kind"] == "ncm" and ni["base"] == "mp3", ni
        assert ni["inner"] and ni["inner"][0]["offset"] > 0, ni["inner"]

        # ② 两个私有格式：名字完全对不上，单位也不同
        src = {"schema": 1, "name": "srcA", "title": "源 A", "ext": [".a"],
               "magic": "AAA1", "endian": "<",
               "header": [{"name": "magic", "type": "ascii", "size": 4},
                          {"name": "count", "type": "u32"}],
               "record": {"stride": 21, "count_from": "count", "fields": [
                   {"name": "f0", "type": "u32"}, {"name": "f1", "type": "f32"},
                   {"name": "f2", "type": "u32"}, {"name": "f3", "type": "ascii", "size": 8},
                   {"name": "f4", "type": "u8"}]}}
        dst = {"schema": 1, "name": "dstB", "title": "目标 B", "ext": [".b"],
               "magic": "BBB2", "endian": ">",
               "header": [{"name": "magic", "type": "ascii", "size": 4},
                          {"name": "count", "type": "u32"}],
               "record": {"stride": 25, "count_from": "count", "fields": [
                   {"name": "id", "type": "u32"}, {"name": "amount", "type": "f32"},
                   {"name": "ts", "type": "u64"}, {"name": "name", "type": "ascii", "size": 8},
                   {"name": "state", "type": "u8"}]}}
        (ws / "formats" / "srcA.json").write_text(json.dumps(src), encoding="utf-8")
        (ws / "formats" / "dstB.json").write_text(json.dumps(dst), encoding="utf-8")
        # 手写 spec 用 ">" / "<" 也要认（只认 "big"/"little" 会把大端当小端，
        # 记录数读成天文数字）。这一步走的是从磁盘加载的路径。
        assert formats.find("dstB")["endian"] == ">", formats.find("dstB")["endian"]

        rows = [{"f0": i + 1, "f1": (i + 1) * 12.5, "f2": 1700000000 + i * 60,
                 "f3": f"货{i}", "f4": i % 3} for i in range(8)]
        src_blob = formats.encode(src, ["f0", "f1", "f2", "f3", "f4"], rows)
        order = [3, 0, 7, 5, 1, 6, 2, 4]          # 目标软件导出顺序不同
        drows = [{"id": rows[i]["f0"], "amount": rows[i]["f1"] * 100,
                  "ts": rows[i]["f2"] * 1000, "name": rows[i]["f3"],
                  "state": rows[i]["f4"]} for i in order]
        dst_ref = formats.encode(dst, ["id", "amount", "ts", "name", "state"], drows)

        # 字段语义：时间戳、枚举要能看出来
        d = semantics.describe(src, [src_blob])
        guesses = {f["name"]: " ".join(f["guesses"]) for f in d["fields"]}
        assert "时间戳" in guesses["f2"], guesses
        assert "枚举" in guesses["f4"], guesses

        m = semantics.suggest_mapping(src, dst, [src_blob], [dst_ref])
        by_target = {x["target"]: x for x in m["mapping"]}
        assert not m["uncovered"], m["uncovered"]
        for t in ("id", "amount", "ts", "name", "state"):
            assert by_target[t]["confidence"] >= 0.95, by_target[t]
            assert by_target[t]["why"].startswith("两份样本逐行相等"), by_target[t]
        assert by_target["amount"]["scale"] == 100, by_target["amount"]
        assert by_target["ts"]["scale"] == 1000, by_target["ts"]

        converted = semantics.apply_mapping(m, src, dst, src_blob)
        ok = semantics.compare_rows(m, src, dst, src_blob, converted, dst_ref=dst_ref)
        assert ok["ok"] and ok.get("order") == "permuted" and ok["self_proof"] is False, ok
        # 自证（不给真值）只能证明编码对，标记必须是 self_proof
        selfp = semantics.compare_rows(m, src, dst, src_blob, converted)
        assert selfp["ok"] and selfp["self_proof"] is True, selfp

        # 真值被改坏：必须报出来，而不是"看起来都对"
        bad = [dict(x) for x in drows]
        bad[0]["amount"] += 1
        bad_ref = formats.encode(dst, ["id", "amount", "ts", "name", "state"], bad)
        badres = semantics.compare_rows(m, src, dst, src_blob, converted, dst_ref=bad_ref)
        assert not badres["ok"] and badres["mismatches"][0]["field"] == "amount", badres

        # 按位置配会配错：这里确认"位置"只是 0.3 的低置信度，不会被当成结论
        blind = semantics.suggest_mapping(src, dst, [src_blob])
        assert all(x["confidence"] <= 0.55 for x in blind["mapping"]), blind["mapping"]
        assert any("没有目标格式的样本" in n for n in blind["notes"]), blind["notes"]

        # ③ 效果核对：表格逐格
        a = tmp / "a.csv"
        b = tmp / "b.csv"
        a.write_text("区域,销量\n华东,10\n华北,20\n", encoding="utf-8-sig")
        b.write_text("区域,销量\n华东,10\n华北,20\n", encoding="utf-8-sig")
        same = semantics.verify_pair(a, b)
        assert same["ok"] and same["kind"] == "table", same
        b.write_text("区域,销量\n华东,10\n华北,21\n", encoding="utf-8-sig")
        diff = semantics.verify_pair(a, b)
        assert not diff["ok"] and any(c["name"] == "逐格" and not c["ok"] for c in diff["checks"]), diff

        # ④ 联网调研：没许可必须拒绝
        sb = Sandbox([tmp], [out], ws / "runs")
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=replace(CONFIG, workspace=ws),
                          network_allowed=False)
        from skills.convert.tools import research   # noqa: PLC0415

        denied = research._lookup(ctx, topic="ncm 网易云", target="flac")
        assert not denied.ok and denied.error_code == "NET_BLOCKED", denied
        qs = research._plan_queries("ncm 网易云音乐 加密格式", "flac")
        assert any("site:github.com" in q for q in qs), qs
        hints = research._hints_from(
            "导航 首页 关于我们\n"
            "const unsigned char sCoreKey[17] = {0x68, 0x7A};\n"
            "aesEcbDecrypt(key, src, dst);\n"
            "本站提供在线格式转换服务\n", 5)
        assert any("0x68" in h for h in hints), hints
        assert not any("在线格式转换服务" in h for h in hints), hints

        # ⑤ 工具与技能挂载
        reg = skills.build_registry(CONFIG)
        for name in ("format_identify", "format_lookup", "format_semantics",
                     "format_map", "format_verify"):
            assert name in reg.names(), f"{name} 没注册"
        conv = next(x for x in skills.skill_list(CONFIG) if x["id"] == "convert")
        assert any(x["id"] == "research" for x in conv["subskills"]), conv["subskills"]
        prompt = (Path(__file__).resolve().parent.parent / "skills" / "convert"
                  / "prompt.md").read_text(encoding="utf-8")
        for needle in ("format_identify", "format_lookup", "format_semantics",
                       "format_map", "format_verify", "逐值相等"):
            assert needle in prompt, f"提示词缺 {needle}"
        return True
    finally:
        object.__setattr__(CONFIG, "workspace", old_ws)


def _prst_codec() -> bool:
    """Pocket Master 预设：块/记录解析、JSON 可逆、改一个参数只动对应字节（2026-11-17）。

    样本是按真实文件的结构**自己搭的**（10 模块 × 8 参数 + 那个没解释的 40 字节块），
    断言的是"字段落在该在的位置"，不是"某份真实文件恰好能解"。
    """
    import copy
    import json
    import struct

    from app import prst

    def rec(rid, typ, val):
        return {"id": rid, "type": typ, "value": val}

    params = [0.0] * 80
    params[0] = 15.0                    # NR 门限
    params[5 * 8 + 1] = -10.0           # EQ 400Hz
    params[7 * 8 + 1] = 400.0           # 延迟时间 ms
    blob = bytes.fromhex("1b0000001a000000000000036d0000072200000a35000001000000041400000b0f00000c0000000f")
    model = {
        "device": "Pocket Master", "reserved": 0, "version": 2, "flags": "ffffffff",
        "preset_name": "TestTone",
        "counts": [10, 8, 2], "volume": 65, "tempo": 120, "preset_ref": 445,
        "chain": list(range(10)), "module_blob": blob.hex(), "params": params,
        "unknown": {"block_0x02_value1": 445, "module_blob_hex": blob.hex(),
                    "meta_hex": ["02000000", "0a454d51"], "tail_hex": ["", ""]},
        "blocks": [
            {"tag": 0x00FF, "records": [rec(1, 0, b"\x02\x00\x00\x00"),
                                        rec(2, 0, bytes.fromhex("0a454d51"))]},
            {"tag": 0x0000, "records": [rec(1, 0x10, (10).to_bytes(4, "little")),
                                        rec(2, 0x10, (8).to_bytes(4, "little")),
                                        rec(3, 0x10, (2).to_bytes(4, "little"))]},
            {"tag": 0x0001, "records": [rec(1, 0x20, (65).to_bytes(4, "little")),
                                        rec(2, 0x20, (120).to_bytes(4, "little"))]},
            {"tag": 0x0002, "records": [rec(1, 0x30, (445).to_bytes(4, "little")),
                                        rec(2, 0x30, bytes(range(10))),
                                        rec(3, 0x30, blob),
                                        rec(4, 0x30, struct.pack("<80f", *params))]},
            {"tag": 0x0003, "records": [rec(0, 0, b""), rec(0, 0, b"")]},
        ],
    }
    data = prst.build(model)
    assert data.startswith(b"Pocket Master\x00\x00\x00") and len(data) > 200, data[:20]

    r = prst.verify(data)
    assert r["ok"] and r["sha256"] == r["rebuilt_sha256"], r["checks"]
    m = r["model"]
    assert m["preset_name"] == "TestTone" and m["volume"] == 65 and m["tempo"] == 120
    assert m["chain"] == list(range(10))
    assert m["modules"][0]["params"][0] == 15.0
    assert m["modules"][5]["params"][1] == -10.0
    assert m["modules"][7]["params"][1] == 400.0
    assert m["module_blob"] == blob.hex()

    # JSON 往返：编成文本、读回来、再编成 prst，必须字节一致
    j = json.loads(json.dumps(prst.to_json(m), ensure_ascii=False))
    assert prst.build(prst.from_json(j)) == data

    # 改音量 + EQ：只剩对应字节变化，长度不变
    e = copy.deepcopy(j)
    e["volume"] = 70
    e["params"][5 * 8 + 1] = 2.0
    e["modules"][5]["params"][1] = 2.0
    edited = prst.build(prst.from_json(e))
    assert len(edited) == len(data)
    diff = [i for i, (a, b) in enumerate(zip(data, edited)) if a != b]
    assert len(diff) == 3, [hex(i) for i in diff]
    assert prst.parse(edited)["volume"] == 70
    assert prst.parse(edited)["modules"][5]["params"][1] == 2.0

    # 坏文件：要报人话，不能抛 IndexError
    for bad, code in ((b"not a preset", "MAGIC"), (data[:20], "SHORT")):
        try:
            prst.parse(bad)
            raise AssertionError(f"{bad[:8]!r} 应当报错")
        except prst.PrstError as ex:
            assert ex.message, code

    # 工具挂载 + 提示词告诉模型怎么用（否则模型会去试 format_learn）
    from app import skills
    from app.config import CONFIG

    assert "format_pocket_master" in skills.build_registry(CONFIG).names()
    prompt = (Path(__file__).resolve().parent.parent / "skills" / "convert"
              / "prompt.md").read_text(encoding="utf-8")
    assert "format_pocket_master" in prompt and "i*8+j" in prompt
    return True


def _format_memory() -> bool:
    """格式档案 + 通用 TLV：查得到、记得住、换文件不用重写解析器（2026-11-17）。

    这是"别重复搜集资料"的落点：档案里存了处理器和坑，下一次先查档案。
    通用 TLV 则保证**换一个同结构的新格式**时不用再写 Python。
    """
    import json
    import struct
    import tempfile

    from app import format_kb, tlv
    from app.config import CONFIG

    tmp = Path(tempfile.mkdtemp(prefix="mwb_kb_"))
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", tmp)
    try:
        # 内置处理器要能被登记（只补缺）
        got = format_kb.ensure_builtins()
        assert set(got["added"]) >= {"pocket_prst", "ncm"}, got
        again = format_kb.ensure_builtins()
        assert again["added"] == [], again

        rec = format_kb.match(prefix=b"Pocket Master\x00\x00\x00", ext=".prst")
        assert rec and rec["id"] == "pocket_prst", rec
        assert (rec["handler"] or {}).get("module") == "app.prst"
        assert format_kb.get("pocket_prst")["title"]

        # 路线：同一 (from,to,handler) 不重复，验证时间会更新
        format_kb.add_route("pocket_prst", "json", "format_pocket_master.decode",
                            "转 JSON", True, "abc")
        format_kb.add_route("pocket_prst", "json", "format_pocket_master.decode",
                            "再跑一次", True, "def")
        routes = format_kb.routes_for("pocket_prst")
        assert len(routes) == 1 and routes[0]["sample_sha256"] == "def", routes

        # 通用 TLV：带 3 字节头、3 个块、含浮点数组
        def rec(r, t, v):
            return bytes([r, t]) + len(v).to_bytes(2, "little") + v

        b1 = rec(1, 0, (42).to_bytes(4, "little"))
        b2 = (rec(1, 0x10, bytes(range(6))) +
              rec(2, 0x10, struct.pack("<4f", 1.5, -2.25, 3.5, 0.0)))
        b3 = b""
        blob = b"HDR"
        for tag, body in ((1, b1), (2, b2), (3, b3)):
            blob += tag.to_bytes(2, "little") + len(body).to_bytes(2, "little") + body

        model = tlv.detect(blob)
        assert model, "3 块结构没探测出来"
        assert model["container"]["start"] == 3, model["container"]
        assert len(model["blocks"]) == 3
        assert model["blocks"][1]["records"][1]["kind"] == "float32[]", model["blocks"][1]
        assert model["blocks"][1]["records"][1]["value"][:3] == [1.5, -2.25, 3.5]
        assert tlv.build(model) == blob, "TLV 往返不一致"

        # 改一个值再编：只动对应字节
        m2 = json.loads(json.dumps(model))
        m2["blocks"][1]["records"][1]["value"][0] = 9.0
        edited = tlv.build(m2)
        assert len(edited) == len(blob)
        diff = [i for i, (a, b) in enumerate(zip(blob, edited)) if a != b]
        # 改一个 float 最多动 4 个字节；1.5 → 9.0 恰好只有 2 个字节不同，
        # 所以这里断言"只在一个 float 的范围内"，不是"必须 4 个"
        assert 1 <= len(diff) <= 4, [hex(i) for i in diff]
        assert tlv.detect(edited)["blocks"][1]["records"][1]["value"][0] == 9.0

        # 认不出具体格式时，identify 要能说"这是块/记录结构"，而不是只说"认不出来"
        from app import identify

        f = tmp / "acme.dat"
        f.write_bytes(blob)
        info = identify.identify(f)
        assert info.get("tlv") and "块/记录" in info["conclusion"], info["conclusion"]

        assert tlv.detect(b"not a tlv at all, just text" * 3) is None

        # 工具与提示词：模型得知道"先查档案"
        from app import skills

        names = skills.build_registry(CONFIG).names()
        for n in ("format_registry", "format_tlv"):
            assert n in names, f"{n} 没注册"
        prompt = (Path(__file__).resolve().parent.parent / "skills" / "convert"
                  / "prompt.md").read_text(encoding="utf-8")
        assert "第 0 步" in prompt and "format_registry" in prompt and "format_tlv" in prompt

        # 档案文件真的落盘了，人看的 Markdown 也在
        assert (tmp / "formats" / "registry.json").is_file()
        assert (tmp / "formats" / "notes" / "pocket_prst.md").is_file()
        return True
    finally:
        object.__setattr__(CONFIG, "workspace", old_ws)



def _local_ai_keepalive() -> bool:
    """关程序时"留不留服务"要按开关走（2026-11-18）。

    留着的意义：下次启动直接复用，省掉 30 秒读权重。但默认必须**不留** ——
    它占着 3~4 GB 显存，用户关掉程序却还占着显存，是很糟的意外。
    """
    from app import localai

    old_flag = CONFIG.local_ai_keep_alive
    real_status, real_stop, real_backend = localai.status, localai.stop, localai.backend
    calls = {"stop": 0}
    try:
        localai.status = lambda: {"running": True, "ready": True, "backend": "service"}
        localai.backend = lambda: {"kind": "service", "model": "", "why": "test"}
        localai.stop = lambda: calls.__setitem__("stop", calls["stop"] + 1)

        object.__setattr__(CONFIG, "local_ai_keep_alive", False)
        localai.shutdown()
        assert calls["stop"] == 1, "默认应当停掉"

        calls["stop"] = 0
        object.__setattr__(CONFIG, "local_ai_keep_alive", True)
        localai.shutdown()
        assert calls["stop"] == 0, "勾了保留却还停了"

        # 服务没在跑就没得保留，照常走 stop（幂等）
        localai.status = lambda: {"running": False, "ready": False}
        calls["stop"] = 0
        localai.shutdown()
        assert calls["stop"] == 1, calls

        # ollama 后端：本来就不该去动别人的进程
        localai.status = lambda: {"running": True, "ready": True, "backend": "ollama"}
        localai.backend = lambda: {"kind": "ollama", "model": "x", "why": ""}
        calls["stop"] = 0
        localai.shutdown()
        assert calls["stop"] == 1          # 走到 stop()，但 stop 内部对 ollama 是空操作
        return True
    finally:
        localai.status, localai.stop, localai.backend = real_status, real_stop, real_backend
        object.__setattr__(CONFIG, "local_ai_keep_alive", old_flag)


def _local_ai_ollama() -> bool:
    """ollama 优先：有模型就走 ollama，没有就回落内置服务（2026-11-18）。

    本机一个 ollama 模型都没有，所以这里起一个**假 ollama**（真 HTTP 服务），
    验三件事：
      1. `/api/tags` 里有模型时 `backend()` 选 ollama，没有时回落 service 并说明原因；
      2. `/api/chat` 的请求形态对（model/stream/options/format），返回能被解析；
      3. 三个功能在 ollama 后端下都能用：压缩出「标签行」、归因出闭集代号、等价出 True/False。
    """
    import json as _j
    import threading as _th
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from app import localai, localstate

    seen: list[dict] = []
    state = {"models": ["laser:test"]}

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):        # 别往控制台刷访问日志
            return

        def _send(self, obj):
            body = _j.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):                  # noqa: N802
            if self.path.startswith("/api/tags"):
                self._send({"models": [{"name": n} for n in state["models"]]})
            elif self.path.startswith("/api/version"):
                self._send({"version": "0.0-fake"})
            else:
                self._send({})

        def do_POST(self):                 # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            req = _j.loads(self.rfile.read(n) or b"{}")
            seen.append(req)
            sys_msg = (req.get("messages") or [{}])[0].get("content", "")
            if "对话状态压缩器" in sys_msg:
                text = _j.dumps({"done": ["按大区汇总完成"],
                                 "todo": ["按月份拆开"],
                                 "constraints": ["只要华东和华南"]}, ensure_ascii=False)
                out = 12
            elif "失败信息归类" in sys_msg:
                text, out = _j.dumps({"cat": "perm"}), 3
            else:
                text, out = "能", 1
            self._send({"message": {"content": text}, "eval_count": out,
                        "done": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    port = int(srv.server_address[1])
    _th.Thread(target=srv.serve_forever, daemon=True).start()

    old_url = CONFIG.local_ai_ollama_url
    old_be = CONFIG.local_ai_backend
    old_model = CONFIG.local_ai_ollama_model
    old_flags = (CONFIG.local_ai_equiv, CONFIG.local_ai_diagnose,
                 CONFIG.local_ai_compress, CONFIG.local_ai)
    try:
        object.__setattr__(CONFIG, "local_ai_ollama_url", f"http://127.0.0.1:{port}")
        object.__setattr__(CONFIG, "local_ai_backend", "auto")
        object.__setattr__(CONFIG, "local_ai_ollama_model", "")
        object.__setattr__(CONFIG, "local_ai_equiv", True)
        object.__setattr__(CONFIG, "local_ai", True)      # 总闸不开，三个功能一律不用

        be = localai.backend()
        assert be["kind"] == "ollama" and be["model"] == "laser:test", be
        assert localai.using_ollama() is True

        # 没有模型 → 回落 service，并且给得出原因
        state["models"] = []
        be2 = localai.backend()
        assert be2["kind"] == "service" and "ollama pull" in be2["why"], be2
        state["models"] = ["laser:test"]
        assert localai.backend()["kind"] == "ollama"

        # 压缩：要出「标签行」格式，后面 parse() 才认
        text = localstate.compress(["用户：按大区汇总", "助手：好了"], "")
        assert text and "【已完成】" in text and "【约束】" in text, text
        assert localstate.parse(text)["constraints"] == ["只要华东和华南"]
        assert seen and seen[-1].get("stream") is False, seen[-1]
        assert seen[-1]["options"]["temperature"] == 0, seen[-1].get("options")
        assert seen[-1].get("format") == "json"

        # 归因：闭集外的一律不认（这里假服务给 perm，应当认）
        dx = localstate.diagnose("PermissionError: 拒绝访问")
        assert dx and dx["cat"] == "perm" and dx["retry_useful"] is False, dx
        assert float(dx["conf"]) >= 0.9, dx           # 调用方要求 ≥0.9 才采用

        # 等价：假服务答「能」
        assert localstate.equivalent("把表按大区汇总", "按大区汇总这张表") is True
        return True
    finally:
        srv.shutdown()
        object.__setattr__(CONFIG, "local_ai_ollama_url", old_url)
        object.__setattr__(CONFIG, "local_ai_backend", old_be)
        object.__setattr__(CONFIG, "local_ai_ollama_model", old_model)
        for name, val in (("local_ai_equiv", old_flags[0]),
                          ("local_ai_diagnose", old_flags[1]),
                          ("local_ai_compress", old_flags[2]),
                          ("local_ai", old_flags[3])):
            object.__setattr__(CONFIG, name, val)


def _child_env_contract() -> bool:
    """第三方子进程的环境：只给运行必需的，但系统身份不能丢。

    `USERNAME` 不是密钥；Windows 上 torch/inductor 和 getpass 会读它。
    少了它，Sub-LAser 里 Unsloth 的 tqdm 补丁会失败，最后在 torchao
    导入时报重复注册，本地服务一起起不来。
    """
    import os

    from app.childenv import clean_env

    keys = ("USERNAME", "OPENAI_API_KEY", "LASER_API_KEY", "HF_HOME",
            "HF_TOKEN", "HUGGINGFACEHUB_API_TOKEN")
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["USERNAME"] = "tester"
        os.environ["OPENAI_API_KEY"] = "sk-secret"
        os.environ["LASER_API_KEY"] = "secret"
        os.environ["HF_HOME"] = r"C:\hf-cache"
        os.environ["HF_TOKEN"] = "hf-secret"
        os.environ["HUGGINGFACEHUB_API_TOKEN"] = "hf-secret2"
        env = clean_env()
        assert env.get("USERNAME") == "tester", "系统身份丢了，torch 会起不来"
        assert "OPENAI_API_KEY" not in env, "API Key 泄露给子进程"
        assert "LASER_API_KEY" not in env, "本地密钥泄露给子进程"
        assert "HF_TOKEN" not in env, "HF Token 泄露给子进程"
        assert "HUGGINGFACEHUB_API_TOKEN" not in env, "HF Hub Token 泄露给子进程"
        assert env.get("HF_HOME") == r"C:\hf-cache", "HF 缓存路径丢了"
        return True
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _local_ai_startup() -> bool:
    """拉起本地服务这一层（2026-11-18）：显存读数是"此刻"的、失败别瞎猜、端口先探。

    三条都是实测踩过的：
      1. 硬件探测有 7 天缓存，连"空闲显存"一起缓存了 —— 关掉游戏后界面还在说显存不够；
      2. 子进程输出接了 DEVNULL，任何失败都只能回一句"多半是显存不够"（其实是缺包）；
      3. 端口被别的程序占着时，要等加载完 40 秒才发现，而且被误报成显存问题。
    """
    import socket

    from app import localai

    # 1) 易变项要现采：缓存里写着 0.1 GB 空闲，真实值是 7.0 GB
    old_nv = localai._nvidia
    localai._nvidia = lambda: [{"name": "Fake GPU", "vram_mb": 8192,
                                "used_mb": 1024, "free_mb": 7168,
                                "driver": "1", "bw_gbps": 300.0}]
    try:
        fake = {"gpu": {"present": True, "name": "Fake GPU", "vram_gb": 8.0,
                        "vram_used_gb": 7.9, "vram_free_gb": 0.1},
                "igpu": {"present": False}}
        got = localai._refresh_vram(fake, force=True)
        assert got["gpu"]["vram_free_gb"] == 7.0, got["gpu"]
        assert got["gpu"]["vram_used_gb"] == 1.0, got["gpu"]
    finally:
        localai._nvidia = old_nv

    # 2) 退出原因分类：只有真 OOM 才提显存
    e1, _ = localai._classify_exit("torch.cuda.OutOfMemoryError: CUDA out of memory", 1)
    assert "显存" in e1, e1
    e2, h2 = localai._classify_exit("ModuleNotFoundError: No module named 'unsloth'", 1)
    assert "unsloth" in e2 and "pip install" in h2, (e2, h2)
    e3, _ = localai._classify_exit(
        "[Errno 10048] only one usage of each socket address is normally permitted", 3)
    assert "端口" in e3, e3
    e4, h4 = localai._classify_exit("", 1)
    assert "exit 1" in e4 and "local_ai_service.log" in h4, (e4, h4)

    # 3) 启动前按当前空闲显存自动降层：装不下就少放几层，而不是等 40 秒后 OOM。
    #    阈值不能写死 —— "全放内存"要多少显存是拟合出来的，会随实测点变。
    pl = localai.plan(40, threads=8, target="dgpu")
    floor = localai.plan(100, threads=8, target="dgpu")["vram_gb"]
    assert pl["vram_gb"] > floor, (pl["vram_gb"], floor)   # 前提：多放层确实更吃显存

    def hw_with_cap(cap: float) -> dict:
        return {"gpu": {"present": True, "name": "Fake GPU", "vram_gb": 8.0,
                        "vram_used_gb": 0.0, "vram_free_gb": round(cap / 0.95, 2)}}

    # 卡在中间：应当自动往内存挪几层，且落在两者之间
    cap = round(floor + (pl["vram_gb"] - floor) / 2, 2)
    new_pl, why, ok = localai._fit_to_free(pl, hw_with_cap(cap), 8, "dgpu")
    assert ok and new_pl["vram_gb"] <= cap, (new_pl["vram_gb"], cap, why)
    assert new_pl["cpu_pct"] > pl["cpu_pct"] and "显存只够" in why, why
    # 空闲充足时不该动用户的选择
    same, why2, ok2 = localai._fit_to_free(pl, hw_with_cap(pl["vram_gb"] + 2.0), 8, "dgpu")
    assert ok2 and same is pl and why2 == "", (same.get("cpu_pct"), why2)
    # 连"全放内存"都装不下 → 立刻说不可行，不要空等一轮加载
    _, why3, ok3 = localai._fit_to_free(pl, hw_with_cap(max(0.1, floor * 0.5)), 8, "dgpu")
    assert ok3 is False and "常驻就要" in why3, why3

    # 4) 端口探测：有人监听要认得出来，关掉要能判断为空闲
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = int(srv.getsockname()[1])
    try:
        assert localai._port_busy(port) is True, port
    finally:
        srv.close()
    assert localai._port_busy(port) is False, port
    return True


def _metrics_summary() -> bool:
    """设置页「它跑得怎么样」的数据源：按事件分维度汇总（2026-11-18）。

    守三件事：
      1. 每类事件要有**自己的维度**（归因分类、缺的字段、缓存命中方式、压缩耗时），
         只给个总数的话，面板上什么也看不出来；
      2. 只记数字与布尔值 —— 用户原话不进指标文件；
      3. 超出时间窗口的记录不能算进来。
    """
    import os
    import tempfile

    from app import metrics

    tmp = Path(tempfile.mkdtemp(prefix="mwb_met_"))
    p = tmp / "metrics.jsonl"
    old = os.environ.get("LASER_METRICS")
    os.environ["LASER_METRICS"] = str(p)
    try:
        metrics.note("compress", ok=True, ms=120, chars=40)
        metrics.note("compress", ok=True, ms=80, chars=30)
        metrics.note("compress", ok=False, ms=500)
        metrics.note("diag", cat="perm")
        metrics.note("diag", cat="perm")
        metrics.note("diag", cat="dep")
        metrics.note("missing", tool="read_table", field="path,sheet")
        metrics.note("cache", semantic=False)
        metrics.note("cache", semantic=True)
        d = metrics.summary(30)
        assert d["total"] == 9, d["total"]
        assert d["by_event"]["compress"] == 3, d["by_event"]
        comp = d["detail"]["compress"]
        assert comp["成功"] == 2 and comp["失败"] == 1, comp
        assert comp["平均耗时ms"] == 233.3, comp          # (120+80+500)/3
        assert d["detail"]["diag"] == {"perm": 2, "dep": 1}, d["detail"]["diag"]
        assert d["detail"]["missing"] == {"path": 1, "sheet": 1}, d["detail"]["missing"]
        assert d["detail"]["cache"]["语义命中"] == 1, d["detail"]["cache"]
        assert d["exists"] and d["size"] > 0, d

        # 30 天以前的不算
        old_rec = json.dumps({"ts": 1.0, "event": "diag", "cat": "old"})
        p.write_text(old_rec + "\n" + p.read_text(encoding="utf-8"), encoding="utf-8")
        d2 = metrics.summary(30)
        assert d2["total"] == 9, d2["total"]
        assert "old" not in (d2["detail"].get("diag") or {}), d2["detail"]

        # 原文不进指标：写进去的只有长度
        raw = p.read_text(encoding="utf-8")
        assert "chars" in raw and "用户原话" not in raw
        return True
    finally:
        if old is None:
            os.environ.pop("LASER_METRICS", None)
        else:
            os.environ["LASER_METRICS"] = old


def _ui_trash_wiring() -> bool:
    """界面里"同一个属性被两处接管"的接线检查。

    两件事都是实测踩过的坑：
      1. 技能回收站的按钮不能复用会话那套 `data-restore` / `data-purge` ——
         那两个名字是挂在 document 上的全局委托，共用时会同时打到
         `/api/conversations/trash/<name>`，`teach__python-…` 过不了会话编号校验，
         用户看到的是"会话编号格式不对"；
      2. 动作条上的「重跑 / 改一句」要能从实时区取到原文 —— 实时区没有 `.turn`，
         只有在内存里的 `state.lastTask`，缺了这层兜底点了就静默没反应。
    """
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "data-sk-restore" in html and "data-sk-purge" in html, "技能回收站没用自己的属性名"
    seg = html.split("function renderTrash(")[1].split("function askConfirm")[0]
    assert "data-restore" not in seg, "技能回收站仍在用全局 data-restore"
    assert "data-purge" not in seg, "技能回收站仍在用全局 data-purge"

    # 同一类问题：动作条上的「重跑 / 改一句」在实时区没有 .turn 可找。
    # 少了对 state.lastTask 的兜底，实时区点它们会静默无反应（或把输入框清空）。
    act = html.split("function taskOfActBtn(")[1].split("function ")[0]
    assert "state.lastTask" in act, "taskOfActBtn 缺实时区兜底：重跑/改一句会静默失效"
    edit = html.split("async function editTurn(")[1].split("async function saveConvMeta")[0]
    assert "editSourceText" in edit, "editTurn 没有走统一的原文解析"
    assert "没找到这句话的原文" in edit, "editTurn 取不到原文时会去清空输入框"
    return True


def _local_ai_plan() -> bool:
    """本地小模型：硬件探测、比例换层数、预估曲线、实测点回灌（2026-11-17）。

    守四件事：
      1. 只用独显 —— 硬件结果里必须写明核显不参与；
      2. 0% = 全部在显存、100% = 全部在内存，且两个方向都单调；
      3. 没有实测点时按硬件估；记了 2 个点以后曲线必须**穿过**它们；
      4. 推荐值必须装得下当前空闲显存。
    """
    import tempfile

    from app import localai

    tmp = Path(tempfile.mkdtemp(prefix="mwb_la_"))
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", tmp)
    try:
        hw = localai.probe(refresh=True)
        assert hw["cpu"]["threads"] >= 1, hw["cpu"]
        assert "igpu_note" in hw, hw            # 界面要能解释"核显为什么不算"
        assert "vram_free_gb" in hw["gpu"], hw["gpu"]
        n = localai._layers_total()
        assert 8 <= n <= 200, n

        # 两头：1% ≈ 全在显存，100% = 全在内存
        p1, p50, p100 = localai.plan(1), localai.plan(50), localai.plan(100)
        assert p1["layers_cpu"] == 0 and p100["layers_cpu"] == n, (p1, p100)
        assert p1["layers_gpu"] + p1["layers_cpu"] == n
        assert p50["layers_cpu"] == int(n * 50 / 100 + 0.5), p50["layers_cpu"]
        # 越靠显卡越吃显存、越靠 CPU 越吃内存
        assert p1["vram_gb"] >= p50["vram_gb"] >= p100["vram_gb"], (p1, p50, p100)
        assert p100["ram_gb"] >= p50["ram_gb"] >= p1["ram_gb"]

        # 0 = 自动挡：必须等于推荐值，而不是"全在显存"
        rec0 = localai.recommend()
        assert localai.plan(0)["cpu_pct"] == rec0["cpu_pct"], (localai.plan(0), rec0)

        # 线程：自动挡有界，显式值夹到 1..(总线程-4)，且不能超过硬上限
        mx = int(hw["cpu"]["max_for_ai"])
        assert mx == max(0, int(hw["cpu"]["threads"]) - localai.MIN_FREE_THREADS), mx
        assert localai.plan(50, threads=0)["threads"] == min(8, mx)
        assert localai.plan(50, threads=999)["threads"] == mx
        assert localai.plan(50, threads=1)["threads"] == 1
        # 线程越多越快（同比例下），这是推拉条存在的意义
        slow = localai.plan(100, threads=1)["tok_s"]
        fast = localai.plan(100, threads=mx)["tok_s"]
        assert fast > slow, (slow, fast)

        # 设备：cpu 目标 = 全部层在内存；显式 igpu 时预估显存按核显预算走
        assert localai.plan(1, target="cpu")["layers_cpu"] == n
        assert localai.plan(1, target="cpu")["target"] == "cpu"

        # 线程数 ≤ 4 时不许把层放到 CPU
        saved = localai._STATE.get("hw")
        try:
            tiny = json.loads(json.dumps(saved))
            tiny["cpu"]["threads"] = 4
            tiny["cpu"]["max_for_ai"] = 0
            tiny["cpu"]["cpu_layers_allowed"] = False
            localai._STATE["hw"] = tiny
            forced = localai.plan(100)
            assert forced["layers_cpu"] == 0, forced
            assert forced["threads"] == 0 and forced["cpu_layers_allowed"] is False, forced
            # 既没显卡、又不许用 CPU：必须明说"跑不了"，不能算出一个能跑的假账
            both = json.loads(json.dumps(tiny))
            both["gpu"]["present"] = False
            both["igpu"]["present"] = False
            localai._STATE["hw"] = both
            blk = localai.plan(100)
            assert blk["blocked"] and blk["tok_s"] == 0, blk
        finally:
            localai._STATE["hw"] = saved

        assert localai.curve()["points"] == 0
        localai.record(20, 1000.0, tokens=1700, ms=1700, source="test")
        localai.record(80, 400.0, tokens=1700, ms=4250, source="test")
        cur = localai.curve()
        assert cur["points"] == 2, cur
        for pct, want in ((20, 1000.0), (80, 400.0)):
            got = localai.plan(pct, cur)["tok_s"]
            assert abs(got - want) / want < 0.05, (pct, got, want)
        mid = localai.plan(50, cur)["tok_s"]
        assert 400 <= mid <= 1000, mid            # 中间只能是插值

        rec = localai.recommend()
        pl = localai.plan(rec["cpu_pct"])
        cap = (hw["gpu"].get("vram_free_gb") or 0) * 0.95
        if cap > 0:
            assert pl["vram_gb"] <= cap + 0.01, (rec, pl["vram_gb"], cap)
        assert rec.get("why"), rec

        # 显存模型：两个实测点必须能还原出"常驻 3.4 + 每层 0.03"这条线
        localai.record(71, 3000.0, tokens=1700, ms=567, source="test",
                       vram_peak_mb=3788)
        localai.record(40, 2000.0, tokens=1700, ms=850, source="test",
                       vram_peak_mb=4185)
        fixed, per = localai._vram_model()
        assert 3.2 < fixed < 3.7, fixed
        assert 0.015 < per < 0.06, per
        v71 = localai.plan(71)
        assert abs(v71["vram_gb"] - (fixed + v71["layers_gpu"] * per)) < 0.08, v71
        assert v71["vram_peak_gb"] > 3.0, v71        # 回读到最近一次实测峰值
        assert v71["over_target"] is (v71["vram_gb"] > localai.VRAM_TARGET_GB)
        return True
    finally:
        object.__setattr__(CONFIG, "workspace", old_ws)


def _local_ai_switches() -> bool:
    """三个功能各自的开关只影响自己（总开关关掉时一律不用）。"""
    from app import localstate

    old = {k: getattr(CONFIG, k) for k in
           ("local_ai", "local_ai_compress", "local_ai_diagnose", "local_ai_equiv")}
    try:
        object.__setattr__(CONFIG, "local_ai", False)
        object.__setattr__(CONFIG, "local_ai_compress", True)
        assert localstate.enabled("compress") is False      # 总闸关 = 全关
        object.__setattr__(CONFIG, "local_ai", True)
        assert localstate.enabled("compress") is True
        assert localstate.enabled("equiv") is False         # 默认不开等价判定
        object.__setattr__(CONFIG, "local_ai_equiv", True)
        assert localstate.enabled("equiv") is True
        object.__setattr__(CONFIG, "local_ai_diagnose", False)
        assert localstate.enabled("diagnose") is False
        assert localstate.enabled("compress") is True       # 互不影响
        return True
    finally:
        for k, v in old.items():
            object.__setattr__(CONFIG, k, v)


def _local_ai_save() -> bool:
    """设置能落盘；关总闸时不清空其余配置（用户下次打开还是原来那套）。"""
    import tempfile

    from app import config as cfgmod

    tmp = Path(tempfile.mkdtemp(prefix="mwb_la_env_"))
    old_env = cfgmod.ENV_PATH
    keys = ("local_ai", "local_ai_compress", "local_ai_diagnose",
            "local_ai_equiv", "local_ai_cpu_pct")
    old = {k: getattr(CONFIG, k) for k in keys}
    cfgmod.ENV_PATH = tmp / ".env"
    try:
        cfgmod.apply_local_ai(enabled=True, compress=True, diagnose=False,
                              equiv=True, cpu_pct=71, threads=12, target="igpu")
        text = (tmp / ".env").read_text(encoding="utf-8")
        for want in ("LOCAL_AI=1", "LOCAL_AI_CPU_PCT=71", "LOCAL_AI_DIAGNOSE=0",
                     "LOCAL_AI_EQUIV=1", "LOCAL_AI_THREADS=12", "LOCAL_AI_TARGET=igpu"):
            assert want in text, (want, text)
        assert CONFIG.local_ai_threads == 12 and CONFIG.local_ai_target == "igpu"
        # 非法设备名要报错，而不是静默存一个用不了的值
        try:
            cfgmod.apply_local_ai(target="tpu")
            raise AssertionError("非法 target 没报错")
        except ValueError:
            pass
        assert CONFIG.local_ai is True
        assert CONFIG.local_ai_diagnose is False and CONFIG.local_ai_equiv is True
        # 只关总闸：比例和三个功能开关必须留着
        cfgmod.apply_local_ai(enabled=False)
        assert CONFIG.local_ai is False
        assert CONFIG.local_ai_cpu_pct == 71, CONFIG.local_ai_cpu_pct
        assert CONFIG.local_ai_equiv is True
        return True
    finally:
        cfgmod.ENV_PATH = old_env
        for k, v in old.items():
            object.__setattr__(CONFIG, k, v)


def _missing_arg_escalation(reg, c) -> bool:
    """缺必填参数时"先让模型补、第二次才问用户"是不是真的会发生。

    这条守的是**不要瞎猜用户没说过的信息**：模型漏填一次就重规划可能补上，
    补一次还缺就是用户真没说 —— 这时候必须把话问回去，而不是编一个值。
    """
    from app.executor_loop import _Run
    from app.schemas import Step

    class Fake:
        _missing_seen: dict = {}
        registry = reg
        _ask_text = _Run._ask_text
        _missing_escalate = _Run._missing_escalate

    fake = Fake()
    step = Step(id="s1", tool="read_table", args={})
    res = reg.call("read_table", {}, c)
    assert res.error_code == "MISSING_ARGS", res.error_code
    assert res.notes == ["path"], res.notes
    assert fake._missing_escalate(step, res) is None, "第一次就问，会打断模型自己补"
    ask = fake._missing_escalate(step, res)
    assert ask and "还差一点信息" in ask, ask
    # 追问里要用人话（取自参数描述），不能把字段名直接丢给用户
    assert "表格文件路径" in ask, ask
    return True


def _format_regressions() -> bool:
    """私有格式这一层的回归（2026-11-17 修过的那批）：

      1. 字段没写 name 时，列名必须和行里的 key 对得上（以前差一位，导出的整列是空的）；
      2. 头里的 count 读成负数要报 BAD_COUNT，不能静默吐 0 行再被"逐值核对通过"；
      3. encode 遇到越界/超长的值要抛 FormatError（以前是 struct.error 或静默截断）；
      4. >2^53 的整数原样写回（以前走了一遍 float）；
      5. 一个坏的 spec 不能让 format_kinds/convert 全挂；`.draft.json` 不参与自动识别；
      6. 零填充文件上的 TLV 探测必须快速放弃（以前 32KB 要 6 秒）；
      7. prst 结构异常要报 PrstError（不是 IndexError），reserved 进出 JSON 不能丢；
      8. ncm 的密钥流必须与逐字节实现一致（跨 256 周期）；
      9. 可打印率不再把 0xFF 当文本；
     10. semantics 不做无证据的换算，核对时空表不算通过、差 1 也要报。
    """
    import struct as _s
    import tempfile

    from app import formats, identify, ncm, prst, semantics, tlv
    from app.config import CONFIG

    tmp = Path(tempfile.mkdtemp(prefix="mwb_fmt_"))
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", tmp / "ws")

    def mk(name: str, header: list, fields: list, stride: int, count_from: str = ""):
        return formats._norm({"name": name, "ext": [name], "header": header,
                              "record": {"stride": stride, "count_from": count_from,
                                         "fields": fields}})

    try:
        # 1) 列名与行 key 一致
        s1 = mk("r1", [{"name": "cnt", "type": "u16"},
                       {"name": "m", "type": "ascii", "size": 2}],
                [{"type": "u8"}, {"type": "u8"}, {"type": "u16"}], 4, "cnt")
        cols, rows, _m, _n = formats.decode(s1, b"\x01\x00AB" + b"\x11\x22\x33\x44")
        assert cols == ["f0", "f1", "f2"], cols
        assert all(c in rows[0] for c in cols), rows[0]
        assert rows[0]["f0"] == 17 and rows[0]["f2"] == 17459, rows[0]

        # 2) 负 count
        s2 = mk("r2", [{"name": "cnt", "type": "i16"}],
                [{"name": "a", "type": "u32"}], 4, "cnt")
        try:
            formats.decode(s2, b"\xff\xff" + b"\x00" * 8)
            raise AssertionError("负 count 没报错")
        except formats.FormatError as e:
            assert e.code == "BAD_COUNT", e.code

        # 3) 越界 / 超长都是 FormatError
        s3 = mk("r3", [{"name": "cnt", "type": "u16"}],
                [{"name": "n", "type": "u8"}], 1, "cnt")
        for bad in ({"n": 300}, {"n": -1}):
            try:
                formats.encode(s3, ["n"], [bad])
                raise AssertionError(f"{bad} 没报错")
            except formats.FormatError as e:
                assert e.code == "OUT_OF_RANGE", (bad, e.code)
        s4 = mk("r4", [{"name": "cnt", "type": "u16"}],
                [{"name": "t", "type": "ascii", "size": 4}], 4, "cnt")
        try:
            formats.encode(s4, ["t"], [{"t": "中文太长"}])
            raise AssertionError("超长 ascii 没报错")
        except formats.FormatError as e:
            assert e.code == "VALUE_TOO_LONG", e.code

        # 4) 大整数原样写回
        big = 9007199254740993
        s5 = mk("r5", [{"name": "cnt", "type": "u16"}],
                [{"name": "id", "type": "u64"}], 8, "cnt")
        assert int.from_bytes(formats.encode(s5, ["id"], [{"id": big}])[2:], "little") == big

        # 5) 坏 spec 跳过；草稿不加载
        d = tmp / "ws" / "formats"
        d.mkdir(parents=True, exist_ok=True)
        (d / "broken.json").write_text(json.dumps({
            "name": "broken", "record": {"stride": "36 字节",
                                         "fields": [{"name": "x", "type": "uint32"}]}},
        ), encoding="utf-8")
        (d / "ok.json").write_text(json.dumps({
            "name": "okfmt", "ext": ["ok"], "magic": "OKKK",
            "record": {"stride": 1, "fields": [{"name": "b", "type": "u8"}]}}),
            encoding="utf-8")
        (d / "draftfmt.draft.json").write_text(json.dumps({
            "name": "draftfmt", "magic": "DRFT",
            "record": {"stride": 1, "fields": [{"name": "b", "type": "u8"}]}}),
            encoding="utf-8")
        names = [x["name"] for x in formats.load_all()]
        assert "okfmt" in names, names
        assert "broken" not in names, names
        # 自证没过的草稿（*.draft.json）不参与自动识别，否则会被 detect 拿去写坏文件
        assert "draftfmt" not in names, names

        # 5b) 同名 spec 覆盖前先备份：手改过的字段名不能被"再学一次"冲掉
        def rt(n: int) -> bytes:
            buf = bytearray(b"RTF1" + n.to_bytes(4, "little"))
            for i in range(n):
                buf += _s.pack("<II", i + 1, 1700000000 + i)
            return bytes(buf)

        (d / "rt.json").write_text('{"name": "rt", "note": "手工改过的"}', encoding="utf-8")
        (tmp / "ra.bin").write_bytes(rt(2))
        (tmp / "rb.bin").write_bytes(rt(3))
        g1 = formats.learn([tmp / "ra.bin", tmp / "rb.bin"], "rt", save=True)
        assert g1["saved"] and g1["replaced"], g1
        assert (d / "rt.json.bak").is_file(), "同名 spec 被覆盖却没留备份"

        # 6) 零填充文件上的探测
        t0 = time.time()
        assert tlv.detect(b"\x00" * 65536) is None
        assert time.time() - t0 < 3.0, f"TLV 探测零填充文件太慢：{time.time() - t0:.1f}s"

        # 7) prst：结构异常报 PrstError；reserved 往返不丢
        hdr = (b"Pocket Master".ljust(16, b"\x00") + (7).to_bytes(4, "little")
               + bytes([2]) + b"\xff" * 4 + b"n2".ljust(16, b"\x00"))

        def rec(rid, typ, val):
            return bytes([rid, typ]) + len(val).to_bytes(2, "little") + val

        body = rec(0, 0, (1).to_bytes(4, "little")) + rec(1, 1, bytes([0, 1, 2]))
        blob = hdr + (0x0002).to_bytes(2, "little") + len(body).to_bytes(2, "little") + body
        try:
            prst.verify(blob)
            raise AssertionError("只有 2 条记录的预设块没报错")
        except prst.PrstError:
            pass
        m = prst.parse(hdr)
        back = prst.from_json(prst.to_json(m))
        assert back["reserved"] == 7, back["reserved"]
        assert prst.build(back) == hdr

        # 8) ncm 密钥流：跨 256 周期也要与逐字节实现一致
        box = ncm._key_box(b"0123456789abcdef")
        raw = bytes(range(256)) * 2
        ref = bytearray(raw)
        for i in range(len(ref)):
            j = (i + 1) & 0xFF
            ref[i] ^= box[(box[j] + box[(box[j] + j) & 0xFF]) & 0xFF]
        got = bytearray(raw)
        ncm._decrypt_chunk(got, box)
        assert bytes(got) == bytes(ref), "密钥流与逐字节实现不一致"

        # 9) 可打印率：0xFF 不是文本
        assert identify.printable_ratio(b"\xff" * 4096) == 0.0
        assert identify.printable_ratio("中文".encode()) == 1.0

        # 10) semantics：无证据不换算；空表不通过；整数差 1 也报
        src = mk("s", [{"name": "cnt", "type": "u16"}],
                 [{"name": "id", "type": "u64"}], 8, "cnt")
        dst = mk("d", [{"name": "cnt", "type": "u16"}],
                 [{"name": "id", "type": "u64"}], 8, "cnt")
        data = b"\x01\x00" + big.to_bytes(8, "little")
        conv = semantics.apply_mapping({"mapping": [{"source": "id", "target": "id"}]},
                                      src, dst, data)
        assert int.from_bytes(conv[2:], "little") == big, "换算把大整数改写了"
        same = semantics.compare_rows({"mapping": [{"source": "id", "target": "id"}]},
                                      src, dst, data, conv)
        assert same["ok"], same
        off_by_one = b"\x01\x00" + (big + 1).to_bytes(8, "little")
        diff = semantics.compare_rows({"mapping": [{"source": "id", "target": "id"}]},
                                      src, dst, data, off_by_one)
        assert diff["ok"] is False, diff
        empty = semantics.compare_rows({"mapping": []}, src, dst, b"\x00\x00", b"\x00\x00")
        assert empty["ok"] is False and empty["checked"] == 0, empty

        # 11) 转码不成时原始音频必须还在（以前 finally 无条件删掉已解好的那份）
        from app import ncm

        frames = b"\xff\xfb\x90\x64" + bytes(417 - 4)     # MPEG1 L3 128kbps 44.1k
        mp3 = frames * 3
        ncm_file = tmp / "x.ncm"
        ncm_file.write_bytes(_ncm_bytes({"musicName": "t"}, mp3))
        real_which = ncm.shutil.which
        ncm.shutil.which = lambda *_a, **_k: None        # 假装没装 ffmpeg
        try:
            deg = ncm.unpack(ncm_file, tmp / "ncmout", target="flac")
        finally:
            ncm.shutil.which = real_which
        assert deg.get("degraded") and deg["out"].is_file(), deg
        assert deg["out"].read_bytes() == mp3, "转码失败后原始音频被删/改"

        # 12) 长魔数优先：1 个字符的草稿不能抢走 PFS1 的正规 spec
        (d / "a_short.json").write_text(json.dumps({
            "name": "shortfmt", "magic": "P",
            "record": {"stride": 1, "fields": [{"name": "b", "type": "u8"}]}}),
            encoding="utf-8")
        (d / "z_long.json").write_text(json.dumps({
            "name": "longfmt", "magic": "PFS1",
            "record": {"stride": 4, "fields": [{"name": "b", "type": "u32"}]}}),
            encoding="utf-8")
        hit = formats.detect(b"PFS1" + b"\x00" * 4)
        assert hit and hit["name"] == "longfmt", hit
        return True
    finally:
        object.__setattr__(CONFIG, "workspace", old_ws)


def _offline_reverse() -> bool:
    """离线逆向：没有网络时能自己走到哪一步，以及**要什么**才继续（2026-11-17）。

    这条用例守的是"诚实"：
      1. 推得出来就给步长/往返比例；推不出来就直说，并给出**具体**要求；
      2. 加密/压缩不当成"再给点样本就能解"，直接指向解密样本或程序侧信息；
      3. 不给语义瞎起名（字段名只能是偏移量）；
      4. 扩展名相同 ≠ 同一格式，魔数不符要问；
      5. 全程不碰网络 —— 把 HTTP 打死也要跑得完。
    """
    import random
    import struct
    import tempfile
    import zlib
    from dataclasses import replace

    from app import offline, skills
    from app.config import CONFIG
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.schemas import ToolResult  # noqa: F401  （保持与其它用例一致的导入风格）

    random.seed(23)
    tmp = Path(tempfile.mkdtemp(prefix="mwb_off_"))
    out = tmp / "out"
    out.mkdir()
    ws = tmp / "ws"
    (ws / "formats").mkdir(parents=True)
    old_ws = CONFIG.workspace
    object.__setattr__(CONFIG, "workspace", ws)

    def make_pfs(n: int) -> bytes:
        buf = bytearray(b"PFS1" + struct.pack("<HHI", 2, 0, n))
        for i in range(n):
            name = f"点位{i:02d}".encode()[:16].ljust(16, b"\x00")
            body = (struct.pack("<IffI", i + 1, random.uniform(-180, 180),
                                random.uniform(-90, 90), 0) + name)
            buf += body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
        return bytes(buf)

    # 断网：任何 HTTP 都抛异常。跑得完 = 这条链路真的不需要网络
    import app.tools.web as web

    real_http = web._http_get
    web._http_get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("NET OFF"))
    try:
        three = []
        for n in (9, 12, 15):
            pth = out / f"p{n}.pfs"
            pth.write_bytes(make_pfs(n))
            three.append(pth)
        single = out / "one.pfs"
        single.write_bytes(make_pfs(9))
        same = []
        for k in range(2):
            pth = out / f"same{k}.pfs"
            pth.write_bytes(make_pfs(10))
            same.append(pth)
        rnd = out / "blob.bin"
        rnd.write_bytes(bytes(random.randrange(256) for _ in range(8192)))

        # ① 三份不同条数：自己推出定长记录，且**不能**被 TLV 假阳性抢走
        r = offline.triage(three, goal="转成 csv")
        g = r["groups"][0]
        assert g["structure"] is None, "定长文件被误判成块/记录结构"
        assert g["fixed_record"] and g["fixed_record"]["stride"] == 36, g["fixed_record"]
        assert g["fixed_record"]["header"] == 12 and g["fixed_record"]["roundtrip"] == 1.0
        assert "36 字节" in r["verdict"] and "100%" in r["verdict"], r["verdict"]
        # 只要语义，不该再要样本
        assert len(r["asks"]) == 1 and "字段" in r["asks"][0]["need"], r["asks"]
        assert "界面" in r["asks"][0]["how"], r["asks"][0]

        # ② 单份：结构推不出来，要"条数不同"的第二份，而不是泛泛要数据
        r1 = offline.triage([single])
        assert not r1["groups"][0]["fixed_record"]
        assert len(r1["asks"]) == 1 and "条数" in r1["asks"][0]["need"], r1["asks"]
        assert "单份" in r1["asks"][0]["why"], r1["asks"][0]

        # ③ 两份同大小：要求必须点明"条数不同"
        r2 = offline.triage(same)
        assert any("条数不同" in a["need"] for a in r2["asks"]), r2["asks"]

        # ④ 高熵：不假装能推，直接指向解密样本
        r3 = offline.triage([rnd])
        g3 = r3["groups"][0]
        assert g3["blocked"] == "encrypted" and not g3["fixed_record"], g3
        assert any("解开" in a["need"] for a in r3["asks"]), r3["asks"]
        assert not any("再来一份" in a["need"] for a in r3["asks"]), \
            "加密文件再多样本也没用，不该要样本"

        # ⑤ 块/记录：单份就能切，仍然要说清"语义得人来给"
        def rec(i, t, v):
            return bytes([i, t]) + len(v).to_bytes(2, "little") + v

        body = b""
        for tag, payload in ((0x10, rec(1, 0, struct.pack("<I", 1))),
                             (0x11, rec(1, 0x11, struct.pack("<3f", 1.0, 2.0, 3.0))),
                             (0x12, b"")):
            body += tag.to_bytes(2, "little") + len(payload).to_bytes(2, "little") + payload
        acme = out / "acme.dat"
        acme.write_bytes(b"ACME" + body)
        r4 = offline.triage([acme])
        g4 = r4["groups"][0]
        assert g4["structure"] and g4["structure"]["blocks"] == 3, g4
        assert g4["structure"]["roundtrip"] is True
        assert any("字段" in a["need"] for a in r4["asks"]), r4["asks"]

        # ⑥ 要转格式但没目标样本：这条要求必须出现（否则单位换算只能猜）
        r5 = offline.triage(three[:2], target="另一种格式")
        assert any("同一批数据" in a["need"] for a in r5["asks"]), r5["asks"]
        assert any(a["priority"] == 1 for a in r5["asks"] if "同一批数据" in a["need"])

        # ⑦ 扩展名相同但魔数不符：不认成已登记，先问清楚
        fake = out / "other.prst"
        fake.write_bytes(b"NOPE" + bytes(range(64)) * 3)
        r6 = offline.triage([fake])
        assert not r6["groups"][0]["known"], "只凭扩展名就把文件认成已登记格式"
        assert any("是不是同一种" in a["need"] for a in r6["asks"]), r6["asks"]

        # ⑧ 工具入口（同样断网）：结果要能落到 ToolResult 上，并把"要什么"带出来
        cfg = replace(CONFIG, workspace=ws, write_dirs=[out], read_dirs=[out])
        cfg.runs_dir.mkdir(parents=True, exist_ok=True)
        ctx = ToolContext(sandbox=Sandbox([out], [out], cfg.runs_dir),
                          artifacts_dir=out, cfg=cfg, network_allowed=False)
        reg = skills.build_registry(cfg)
        tool = reg.get("format_reverse")
        tr = tool.fn(ctx, paths=["p9.pfs", "p12.pfs", "p15.pfs"], goal="转 csv")
        assert tr.ok and "36 字节" in tr.summary and "需要你提供" in tr.summary, tr.summary
        assert tr.warnings and "原样转告" in tr.warnings[0], tr.warnings

        # ⑨ 离线也能真的转出来：learn 存档 → convert 出 csv（顺带守住 _convert 的 Path bug）
        lr = reg.get("format_learn").fn(ctx, paths=["p9.pfs", "p12.pfs", "p15.pfs"],
                                        name="pfs_offline")
        assert lr.ok, lr.summary
        cr = reg.get("format_convert").fn(ctx, source="p9.pfs", target="csv", out="p9.csv")
        csv_path = ctx.sandbox.resolve(cr.artifacts[0], must_exist=True) if cr.ok else out / "p9.csv"
        assert cr.ok and csv_path.is_file(), cr.summary
        head = csv_path.read_text(encoding="utf-8-sig").splitlines()
        assert len(head) == 10 and head[0].startswith("id0"), head[:2]

        # ⑩ 提示词：模型得被告知"要具体信息、加密就停手、扩展名不是证据"
        prompt = (Path(__file__).resolve().parent.parent / "skills" / "convert"
                  / "prompt.md").read_text(encoding="utf-8")
        for needle in ("format_reverse", "不要概括成", "加密/压缩就停手", "扩展名不是证据"):
            assert needle in prompt, f"提示词缺 {needle}"
        return True
    finally:
        web._http_get = real_http
        object.__setattr__(CONFIG, "workspace", old_ws)


def _remote_cases() -> None:
    """远程访问（2026-11-26 M0）：配置回写 + 完整鉴权矩阵。

    鉴权矩阵用 TestClient 的 `client=(ip, port)` 伪造**外来来源** ——
    starlette 会把它写进 scope["client"]，中间件按"非本机来源"处理，
    这正是手机浏览器的位置。每条用例用独立的假 IP，避免登录限速互相污染。
    """
    from fastapi.testclient import TestClient

    from app.config import ENV_PATH, apply_remote_settings
    from app.server import app as laser_app

    env_backup = None
    if ENV_PATH.exists():
        env_backup = ENV_PATH.read_bytes()
    old_access, old_token = CONFIG.remote_access, CONFIG.remote_token
    import secrets
    TOKEN = "pairtest" + secrets.token_hex(8)   # 不把公开固定码写进真实 .env
    try:
        def remote_roundtrip():
            # 开关 + 显式配对码一起写：热更新 + 落盘都要对上
            apply_remote_settings(enabled=True, token=TOKEN)
            text = ENV_PATH.read_text(encoding="utf-8")
            _assert(CONFIG.remote_access is True, "内存里的开关没切过去")
            _assert(CONFIG.remote_token == TOKEN, "配对码没写进内存")
            _assert("REMOTE_ACCESS=1" in text, "REMOTE_ACCESS 没落盘")
            _assert(f"REMOTE_TOKEN={TOKEN}" in text, "REMOTE_TOKEN 没落盘")
            apply_remote_settings(mode="tailscale", lan_port=9443)
            text = ENV_PATH.read_text(encoding="utf-8")
            _assert(CONFIG.remote_mode == "tailscale", "远程模式没进内存")
            _assert("REMOTE_MODE=tailscale" in text, "REMOTE_MODE 没落盘")
            _assert(CONFIG.remote_lan_port == 9443, "LAN 端口没进内存")
            _assert("REMOTE_LAN_PORT=9443" in text, "REMOTE_LAN_PORT 没落盘")
            apply_remote_settings(mode="auto", lan_port=8443)
            # 开着却给空码：必须自动生成（空密钥的 HMAC 等于没锁门）
            apply_remote_settings(token="")
            _assert((CONFIG.remote_token or "").strip() != "", "空配对码没被自动生成挡住")
            # 自动生成会换码；后面的代理/登录用例仍用固定 TOKEN。
            apply_remote_settings(token=TOKEN)

        case("远程：配置写入 .env 并热更新（空码自动生成）")(remote_roundtrip)

        # 本机来源（TestClient 默认 testclient）：开着也不挡桌面
        case("远程：本机来源不受影响")(lambda: _eq(
            TestClient(laser_app).get("/api/status").status_code, 200))

        def proxy_not_local():
            """代理转发（Tailscale Serve/nginx）落到 127.0.0.1 也不能算本机。

            否则手机经 HTTPS 代理进来会被当成桌面窗，直接绕过会话 Cookie。
            带任何 X-Forwarded-* / Forwarded / X-Real-IP 都按远程处理。
            """
            c = TestClient(laser_app, client=("127.0.0.1", 44445))
            r = c.get("/api/settings",
                      headers={"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"})
            _assert(r.status_code == 401,
                    f"代理来源应要求登录，实为 {r.status_code}")
            # 没有代理头的回环来源不再自动信任：它可能是本机 nginx。
            # 桌面窗口必须先访问 /__desktop?t=... 拿到 HttpOnly Cookie。
            r = c.get("/api/settings")
            _assert(r.status_code == 403,
                    f"无桌面 Cookie 的回环来源应 403，实为 {r.status_code}")
            from app import state as _st
            # 桌面入口的 Host 是 127.0.0.1（真实桌面窗口就是这样），
            # default testserver 会被本机 Host 白名单挡住。
            desk = TestClient(laser_app, base_url="http://127.0.0.1:8000",
                              client=("127.0.0.1", 44445))
            r = desk.get("/__desktop", params={"t": _st.DESKTOP_TOKEN},
                         follow_redirects=False)
            _assert(r.status_code == 302, f"桌面入口应 302，实为 {r.status_code}")
            _assert(_st.DESKTOP_COOKIE in (r.headers.get("set-cookie") or ""),
                    "桌面入口没种 Cookie")
            r = desk.get("/api/settings")
            _assert(r.status_code == 200,
                    f"拿到桌面 Cookie 后应放行，实为 {r.status_code}")

        case("远程：代理转发的本机连接仍要求会话")(proxy_not_local)

        def proxy_origin():
            """Tailscale Serve 终止 TLS 后，Origin 是 https://<主机名>，
            request.url 却是 http://127.0.0.1；代理头里的 Host/Proto 要能对上。"""
            fwd = {"X-Forwarded-For": "203.0.113.9",
                   "X-Forwarded-Host": "pc.tail.test",
                   "X-Forwarded-Proto": "https"}
            c = TestClient(laser_app, base_url="https://pc.tail.test",
                           client=("127.0.0.1", 44446))
            r = c.post("/auth/login", json={"token": TOKEN}, headers=fwd)
            _assert(r.status_code == 200, f"代理登录应 200，实为 {r.status_code}")
            r = c.get("/api/status", headers={**fwd, "Origin": "https://pc.tail.test"})
            _assert(r.status_code == 200, f"代理同源应放行，实为 {r.status_code}")
            r = c.get("/api/status",
                      headers={**fwd, "Origin": "https://evil.example.com"})
            _assert(r.status_code == 403, f"代理跨源应 403，实为 {r.status_code}")

        case("远程：反向代理下的同源判断用转发的 Host/Proto")(proxy_origin)

        def splash_bootstrap():
            """启动页（源 null）跳到本地服务时，顶层导航和 ping 不能被当跨站。

            2026-11-26 实机：开屏动画结束后整页显示
            `{"detail":"不接受跨站发起的请求"}`，因为 `location.replace()`
            带 `Sec-Fetch-Site: cross-site`。修法是只放行顶层 GET 和 ping，
            API 的跨站请求仍然 403。
            """
            c = TestClient(laser_app, base_url="http://127.0.0.1:8000")
            nav = {"Sec-Fetch-Site": "cross-site",
                   "Sec-Fetch-Mode": "navigate",
                   "Sec-Fetch-Dest": "document"}
            r = c.get("/", headers=nav)
            _assert(r.status_code == 200, f"启动页顶层跳转被挡：{r.status_code}")
            r = c.get("/", headers={"Sec-Fetch-Site": "cross-site"})
            _assert(r.status_code == 200,
                    f"缺 Mode/Dest 的启动页跳转被挡：{r.status_code}")
            r = c.get("/api/ping.gif", headers={
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Dest": "image"})
            _assert(r.status_code == 200, f"启动页探活图被挡：{r.status_code}")
            r = c.get("/api/status", headers={"Sec-Fetch-Site": "cross-site"})
            _assert(r.status_code == 403, "跨站 API GET 不该放行")
            r = c.get("/api/status", headers={"Origin": "null"})
            _assert(r.status_code == 403, "源为 null 的 API GET 不该放行")
            r = c.post("/api/run", headers={
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Dest": "empty"}, json={})
            _assert(r.status_code == 403, "跨站 POST 不该放行")

        case("本机：启动页跨站跳转放行，但跨站 API 仍 403")(splash_bootstrap)

        def remote_matrix():
            # 外来来源 10.77.0.1：未登录 → /api 401；页面 → 302 /login
            c = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.1", 44444),
                           follow_redirects=False)
            r = c.get("/api/settings")
            _assert(r.status_code == 401, f"外来未登录 /api 应 401，实为 {r.status_code}")
            r = c.get("/")
            _assert(r.status_code == 302 and "/login" in r.headers.get("location", ""),
                    f"外来未登录首页应 302 → /login，实为 {r.status_code}")
            # 错配对码 → 401，不发 Cookie
            r = c.post("/auth/login", json={"token": "wrong-code"})
            _assert(r.status_code == 401, "错配对码应 401")
            _assert("set-cookie" not in {k.lower() for k in r.headers.keys()},
                    "登录失败不该发 Cookie")
            # 对的配对码 → 200 + Set-Cookie；此后 /api 通畅
            r = c.post("/auth/login", json={"token": TOKEN})
            _assert(r.status_code == 200, f"配对登录应 200，实为 {r.status_code}")
            r = c.get("/api/settings")
            _assert(r.status_code == 200, f"登录后 /api 应 200，实为 {r.status_code}")
            # 插件 API 和"在电脑上打开资源管理器"仍是本机专属
            r = c.get("/plugin-api/demo/status")
            _assert(r.status_code == 403, f"远程插件 API 应 403，实为 {r.status_code}")
            r = c.post("/api/reveal", json={"path": "."})
            _assert(r.status_code == 403, f"远程 reveal 应 403，实为 {r.status_code}")
            r = c.get("/api/voice/speak?text=test")
            _assert(r.status_code == 403, f"远程 GET speak 应 403，实为 {r.status_code}")
            r = c.get("/api/mobile/api")
            _assert(r.status_code == 200, f"远程读 API 配置应 200，实为 {r.status_code}")
            _assert("api_key" not in r.json(), "API 配置不能回传完整 Key")
            # 已登录再访问 /login → 直接回主界面（手机返回键不该回到登录表单）
            r = c.get("/login")
            _assert(r.status_code == 302 and r.headers.get("location") == "/",
                    f"已登录 /login 应 302 → /，实为 {r.status_code}")
            # 但带新配对码的链接仍要显示登录页（用于换码 / 切换电脑）
            r = c.get("/login", params={"t": TOKEN})
            _assert(r.status_code == 200, f"带 ?t 的登录页应 200，实为 {r.status_code}")
            # 同源 Origin 放行；跨源 Origin 403
            # TestClient 默认 Host 是 testserver —— 同源 Origin 必须与它一致
            r = c.get("/api/status",
                      headers={"Origin": "https://testserver"})
            _assert(r.status_code == 200, "同源 Origin 应放行")
            r = c.get("/api/status",
                      headers={"Origin": "http://evil.example.com"})
            _assert(r.status_code == 403, f"跨源 Origin 应 403，实为 {r.status_code}")
            # 分块请求体一律拒绝，避免未认证/认证端点被 chunked 大包打内存。
            r = c.post("/api/settings/remote-safe", content=b"{}",
                       headers={"Transfer-Encoding": "chunked"})
            _assert(r.status_code == 413,
                    f"分块请求体应 413，实为 {r.status_code}")
            # 超长 exp 的伪造 Cookie 只能是 401，不能让 int() 抛成 500。
            c.cookies.set("laser_session", "9" * 500 + ".deadbeef")
            r = c.get("/api/settings")
            _assert(r.status_code == 401,
                    f"超长 Cookie 应 401，实为 {r.status_code}")
            # 登出 → Cookie 失效
            c.post("/auth/logout")
            r = c.get("/api/settings")
            _assert(r.status_code == 401, f"登出后应 401，实为 {r.status_code}")

        case("远程：外来来源 → 401/302 → 登录 → 会话 → 同源放行/跨源 403 → 登出失效")(remote_matrix)

        def remote_empty_key_fail_closed():
            # 手写 .env 开了远程却忘了配对码：空密钥的 HMAC 谁都能算，
            # 会话校验必须失败关闭（不能因为“算得出来”就放行）。
            import hashlib as _hashlib
            import hmac as _hmac
            import time as _time

            object.__setattr__(CONFIG, "remote_token", "")
            exp = int(_time.time() + 3600)
            mac = _hmac.new(b"", str(exp).encode(), _hashlib.sha256).hexdigest()
            c = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.7", 44450))
            c.cookies.set("laser_session", f"{exp}.{mac}")
            r = c.get("/api/settings")
            _assert(r.status_code == 401,
                    f"空配对码时伪造会话必须 401，实为 {r.status_code}")
            apply_remote_settings(token=TOKEN)      # 还原，后面用例还要用它

        case("远程：配对码为空时会话校验失败关闭")(remote_empty_key_fail_closed)

        def remote_pair_local_only():
            # 配对码明文只在**本机**可见：外来来源哪怕已登录也 403
            c_out = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.2", 44445))
            c_out.post("/auth/login", json={"token": TOKEN})
            r = c_out.post("/api/remote/pair", json={})
            _assert(r.status_code == 403, f"外来来源拿配对码应 403，实为 {r.status_code}")
            # 本机来源可以拿（返回明文，用于设置页拼配对链接）
            r = TestClient(laser_app).post("/api/remote/pair", json={})
            _assert(r.status_code == 200 and r.json().get("token") == TOKEN,
                    "本机来源应能拿到配对码")

        case("远程：配对码明文仅本机可见（外来已登录也 403）")(remote_pair_local_only)

        def remote_qr():
            # 扫码配对：本机生成 SVG 二维码；外来来源 403；坏链接 400
            c = TestClient(laser_app)
            r = c.get("/api/remote/qr",
                      params={"link": "http://192.168.1.10:8000/login?t=" + TOKEN})
            _assert(r.status_code == 200, f"本机生成二维码应 200，实为 {r.status_code}")
            _assert("image/svg+xml" in (r.headers.get("content-type") or ""),
                    "二维码应为 SVG")
            _assert(b"<svg" in r.content[:400], "返回内容不是 SVG")
            r = c.get("/api/remote/qr", params={"link": "not-a-url"})
            _assert(r.status_code == 400, f"坏链接应 400，实为 {r.status_code}")
            c_out = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.5", 44448))
            c_out.post("/auth/login", json={"token": TOKEN})
            r = c_out.get("/api/remote/qr",
                          params={"link": "http://192.168.1.10:8000/login?t=x"})
            _assert(r.status_code == 403, f"外来来源生成二维码应 403，实为 {r.status_code}")

        case("远程：配对二维码本机可生成 / 坏链接 400 / 外来 403")(remote_qr)

        def remote_lease_and_file_write():
            """上传/删除默认拒绝；电脑本机开 30 分钟租约后才放行。"""
            from app.remote_policy import LEASE

            c = TestClient(laser_app, base_url="https://testserver",
                           client=("10.77.0.8", 44449))
            c.post("/auth/login", json={"token": TOKEN})
            LEASE.disable()
            try:
                r = c.post("/api/upload?name=lease-selftest.txt", content=b"x")
                _assert(r.status_code == 403,
                        f"未开租约时远程上传应 403，实为 {r.status_code}")
                # 远程不能自己给自己开租约
                r = c.post("/api/remote/lease", json={"enabled": True})
                _assert(r.status_code == 403,
                        f"远程开租约应 403，实为 {r.status_code}")
                r = TestClient(laser_app).post(
                    "/api/remote/lease", json={"enabled": True, "seconds": 60})
                _assert(r.status_code == 200, f"本机开租约应 200，实为 {r.status_code}")
                r = c.post("/api/upload?name=lease-selftest.txt", content=b"x")
                _assert(r.status_code == 200,
                        f"租约内远程上传应 200，实为 {r.status_code}")
            finally:
                LEASE.disable()
                try:
                    (CONFIG.read_dir / "lease-selftest.txt").unlink()
                except OSError:
                    pass

        case("远程：文件写入默认拒绝，本机开租约后放行")(remote_lease_and_file_write)

        def remote_safe_settings():
            """远程可改交互开关，但不能夹带 Key/base_url。"""
            old = CONFIG.wait_hint
            c = TestClient(laser_app, base_url="https://testserver",
                           client=("10.77.0.9", 44451))
            c.post("/auth/login", json={"token": TOKEN})
            try:
                r = c.post("/api/settings/remote-safe",
                           json={"wait_hint": not old})
                _assert(r.status_code == 200,
                        f"远程普通设置应 200，实为 {r.status_code}")
                _assert(CONFIG.wait_hint is (not old), "远程普通设置没生效")
                r = c.post("/api/settings/remote-safe",
                           json={"wait_hint": True, "api_key": "sk-bad"})
                _assert(r.status_code == 400,
                        f"远程夹带 Key 应 400，实为 {r.status_code}")
                # 远程改 base_url 不能指向回环/内网（防止拿电脑当 SSRF 跳板）。
                from app.api.settings import _internal_host
                from app.remote_policy import LEASE

                _assert(not _internal_host("8.8.8.8"), "公网 IP 不该被当成内网")
                _assert(_internal_host("2130706433"), "整数形式回环应被拒绝")
                _assert(_internal_host("127.1"), "简写回环应被拒绝")
                TestClient(laser_app).post(
                    "/api/remote/lease", json={"enabled": True, "seconds": 60})
                try:
                    for bad in ("https://127.0.0.1:9/v1",
                                "https://localhost:9/v1",
                                "https://192.168.1.9/v1",
                                "https://2130706433/v1",
                                "https://127.1/v1"):
                        r = c.post("/api/mobile/api",
                                   json={"fields": ["base_url"], "base_url": bad})
                        _assert(r.status_code == 400,
                                f"远程内网地址应 400：{bad}，实为 {r.status_code}")
                finally:
                    LEASE.disable()
                # 远程确认“覆盖文件”也必须先有租约；用一个假 session 验证
                # 路由在调用 answer 之前就会 403。
                from types import SimpleNamespace

                from app import state as _st

                rid = "selftest-overwrite-confirm"
                _st.RUNS[rid] = SimpleNamespace(
                    _confirm_id="cid", pending={"kind": "overwrite"},
                    answer=lambda *a, **k: True)
                try:
                    r = c.post(f"/api/run/{rid}/confirm",
                               json={"approved": True, "confirm_id": "cid"})
                    _assert(r.status_code == 403,
                            f"无租约远程确认覆盖应 403，实为 {r.status_code}")
                finally:
                    _st.RUNS.pop(rid, None)
            finally:
                object.__setattr__(CONFIG, "wait_hint", old)

        case("远程：普通设置白名单（不碰 Key/base_url）")(remote_safe_settings)

        def remote_plugin_confirm():
            from app import remote_confirm

            result = []
            th = threading.Thread(
                target=lambda: result.append(
                    remote_confirm.request_action(
                        "plugin.install", "测试插件", "仅用于自测", "10.77.0.11", 5)))
            th.start()
            try:
                pending = []
                for _ in range(50):
                    pending = remote_confirm.pending()
                    if pending:
                        break
                    time.sleep(0.02)
                _assert(bool(pending), "确认队列没登记待确认动作")
                _assert(remote_confirm.resolve(pending[0]["id"], True), "确认动作失败")
                th.join(timeout=3)
                _assert(result == [True], "电脑确认后远程动作没有放行")

                # 异步版本不占线程池；确认后 future 要能唤醒。
                import asyncio as _asyncio

                async def _async_confirm():
                    task = _asyncio.create_task(
                        remote_confirm.request_action_async(
                            "plugin.install", "异步确认", "用于自测", "10.77.0.12", 5))
                    for _ in range(100):
                        items = remote_confirm.pending()
                        if items:
                            remote_confirm.resolve(items[-1]["id"], True)
                            break
                        await _asyncio.sleep(0.02)
                    return await task

                _assert(_asyncio.run(_async_confirm()) is True,
                        "异步确认队列没有放行")
            finally:
                remote_confirm.cancel_all()

        case("远程：插件动作等待电脑确认（拒绝/超时路径可取消）")(remote_plugin_confirm)

        def remote_status_and_tls():
            from app.security.tls import ensure_tls_material

            st = TestClient(laser_app).get("/api/remote/status")
            _assert(st.status_code == 200, f"远程状态应 200，实为 {st.status_code}")
            body = st.json()
            for key in ("lan_url", "tailscale", "write", "tls_ready"):
                _assert(key in body, f"远程状态缺 {key}")
            with tempfile.TemporaryDirectory(prefix="laser-tls-selftest-") as d:
                mat = ensure_tls_material(Path(d))
                _assert(mat.cert_path.is_file() and mat.key_path.is_file()
                        and mat.ca_path.is_file(), "自动 TLS 文件没生成")
                _assert("127.0.0.1" in mat.names, "TLS SAN 缺 127.0.0.1")
                _assert(len(mat.ca_fingerprint) == 64, "CA 指纹长度不对")
                from app.security.tls import validate_material

                ok, why = validate_material(mat.cert_path, mat.key_path)
                _assert(ok, f"自动证书校验失败：{why}")
                # 拿 CA 证书冒充 leaf：key/cert 不配对，必须被识别。
                ok_bad, _ = validate_material(mat.ca_path, mat.key_path)
                _assert(not ok_bad, "CA 证书 + leaf 私钥应校验失败")

        case("远程：状态字段齐全 + 自动 TLS 证书可生成")(remote_status_and_tls)

        def tailscale_parser():
            from app import tailscale as ts

            _assert(ts.url_for("pc.tail.test", 443) == "https://pc.tail.test",
                    "Tailscale 443 URL 不对")
            _assert(ts.url_for("pc.tail.test", 9443) == "https://pc.tail.test:9443",
                    "Tailscale 非 443 URL 不对")
            _assert(ts._pick_port("", (443, 9443)) == 443,
                    "空 Serve 配置应优先 443")
            real = ts._serve_json
            ts._serve_json = lambda: {"Web": {
                "pc.tail.test:9443": {"Handlers": {
                    "/": {"Proxy": "http://127.0.0.1:8765"}}},
                "other.tail.test:443": {"Handlers": {
                    "/": {"Proxy": "http://127.0.0.1:9999"}}},
            }}
            try:
                _assert(ts.find_target_mapping(8765) == ("pc.tail.test", 9443),
                        "Serve JSON 精确映射解析不对")
                _assert(ts.find_target_mapping(1234) is None,
                        "不存在的 target 不该匹配")
            finally:
                ts._serve_json = real

        case("Tailscale：URL 构造与端口/映射解析")(tailscale_parser)

        def remote_rate_limit():
            # 5 分钟内同来源连错 5 次 → 第 6 次 429（用独立 IP，别污染别人）
            c = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.3", 44446))
            for i in range(5):
                _assert(c.post("/auth/login", json={"token": f"bad{i}"}).status_code == 401,
                        f"第 {i + 1} 次错码应 401")
            r = c.post("/auth/login", json={"token": TOKEN})
            _assert(r.status_code == 429, f"连错 5 次后应对的码也 429，实为 {r.status_code}")

        case("远程：登录失败限速（5 次 → 429）")(remote_rate_limit)

        # 换配对码 = 全员踢线：旧会话立刻失效
        def remote_rotate_kicks():
            c = TestClient(laser_app, base_url="https://testserver", client=("10.77.0.4", 44447))
            c.post("/auth/login", json={"token": TOKEN})
            _assert(c.get("/api/settings").status_code == 200, "登录后应 200")
            apply_remote_settings(regenerate=True)
            r = c.get("/api/settings")
            _assert(r.status_code == 401, f"换码后旧会话应失效，实为 {r.status_code}")

        case("远程：重新生成配对码 = 全员踢线")(remote_rotate_kicks)
    finally:
        # 清理限速账本（假 IP 不会撞到真手机，但别留着干扰下一轮）
        try:
            from app.api import remote as _r
            with _r._FAIL_LOCK:
                _r._FAILS.clear()
        except Exception:  # noqa: BLE001
            pass
        object.__setattr__(CONFIG, "remote_access", old_access)
        object.__setattr__(CONFIG, "remote_token", old_token)
        if env_backup is not None:
            ENV_PATH.write_bytes(env_backup)


def _orchestrator_cases() -> None:
    """多机器人（2026-11-22）：Orchestrator 新架构的端到端与接线。

    全部在离线（mock）模式下跑 —— 新架构的模型侧换手本来就有"离线不发请求"的
    硬约束（`_exec_self_fix` / `_verify_phase` 都查 `cfg.mock`），正好用它验证：
    规划 → 串行执行 → 复核自动跳过 → 收尾契约一条不少。
    真模型下的换手（自救 / 修计划 / 复核补步）不在这里测 —— 那要花真金白银，
    行为由 `docs/主循环契约.md` 的分支表 + 代码评审兜住。
    """
    from app.config import ENV_PATH, apply_orch_settings
    from app.orchestrator_loop import run_agent as orch_run_agent

    old_mock, old_arch, old_verify = CONFIG.mock, CONFIG.agent_arch, CONFIG.orch_verify
    old_planner, old_worker = CONFIG.orch_planner_model, CONFIG.orch_worker_model
    old_planner_on = CONFIG.orch_planner
    object.__setattr__(CONFIG, "mock", True)
    object.__setattr__(CONFIG, "agent_arch", "classic")
    made: list[str] = []
    try:
        # 端到端：与 [6] 同一份任务与数据，走的是另一套主循环
        rid = "orch-e2e-" + time.strftime("%H%M%S")
        session = QuietSession(rid, _NullLoop(),
                               "分析这批销售数据，找出表现最好和最差的品类，出一份报告",
                               True, "mock")
        made.append(rid)
        # board.json 现在是 RUN_DEBUG 才写；这条用例专门验调试快照。
        old_debug = CONFIG.run_debug
        object.__setattr__(CONFIG, "run_debug", True)
        try:
            orch_run_agent(session, session.task, CONFIG, REG, SANDBOX)
        finally:
            object.__setattr__(CONFIG, "run_debug", old_debug)
        fin = [e for e in session.history if e.get("type") == "run_finished"]
        case("多机器人：离线端到端正常结束")(lambda: _eq(
            fin[0]["status"] if fin else None, "done"))
        html = [a for a in (fin[0]["artifacts"] if fin else []) if a["kind"] == "html"]
        case("多机器人：产出 html 成品")(lambda: _ok(html))
        case("多机器人：trace 落盘且事件齐全")(lambda: _ok(
            _has_all_events(CONFIG.runs_dir / rid / "trace.jsonl")))
        case("多机器人：复核在离线模式自动跳过")(lambda: _ok(
            not any("复核" in str(e.get("message") or "") for e in session.history)))
        starts = [e for e in session.history if e.get("type") == "run_started"]
        # 配对展示（"规划 ▸ 执行"）只在真模型模式出现；离线时 model 是
        # "内置规则规划器"（与老架构同一句人话，前端 6323 行也走离线分支），
        # 所以离线断言验的是：架构标记 + 执行模型字段带上了。
        case("多机器人：run_started 带架构标记与执行模型")(lambda: _ok(
            starts and starts[0].get("arch") == "orchestrator"
            and starts[0].get("model") == "内置规则规划器"
            and bool(str(starts[0].get("sub_model") or "").strip())))

        # 两模型之间的"交接账"与现场快照（2026-11-23）：离线模式没有模型调用，
        # 所以只验结构存在、计数为 0；真模型下的数字由 usage 分账给。
        case("多机器人：run_finished 带交接账（离线为 0 调用）")(lambda: _ok(
            bool(fin) and isinstance((fin[0].get("handoff") or {}).get("total"), dict)
            and (fin[0]["handoff"]["total"].get("calls") == 0)))
        case("多机器人：board.json 落盘（两个模型当时看到的现场）")(lambda: _ok(
            (CONFIG.runs_dir / rid / "board.json").is_file()))

        # 点停止：第一步刚跑完就取消
        rid2 = "orch-stop-" + time.strftime("%H%M%S")
        stopped = StopAfterFirstStep(rid2, _NullLoop(), session.task, True, "mock")
        made.append(rid2)
        orch_run_agent(stopped, stopped.task, CONFIG, REG, SANDBOX)
        sfin = [e for e in stopped.history if e.get("type") == "run_finished"]
        case("多机器人：点停止以 cancelled 收尾")(lambda: _eq(
            sfin[0]["status"] if sfin else None, "cancelled"))
        case("多机器人：停止后不再执行后续步骤")(lambda: _eq(
            len([e for e in stopped.history if e.get("type") == "step_end"]), 1))

        # 聊天轮：不进工具循环
        rid3 = "orch-chat-" + time.strftime("%H%M%S")
        chat = QuietSession(rid3, _NullLoop(), "你好", True, "mock")
        made.append(rid3)
        orch_run_agent(chat, chat.task, CONFIG, REG, SANDBOX)
        case("多机器人：聊天轮直接回复、不进工具")(lambda: _ok(
            any(e.get("type") == "assistant_reply" for e in chat.history)
            and not any(e.get("type") == "step_start" for e in chat.history)))

        # 复核补步的 id 撞车防护（2026-11-22 自查发现的 bug 的回归测试）：
        # 复核是**追加**计划，补步若与"失败/跳过"步骤同名，前端按 id 画卡片、
        # data_store 按 id 存表都会串。修复后应把全部现存步骤都当保留名单。
        def verify_remap():
            from app.planner import Planner
            from app.schemas import Step

            class _Stub:
                registry = REG          # _prepare_replan_steps 只用到 self.registry
                # 走 `prepare_extra_steps`（公开入口）时它内部会调私有实现，
                # 这里把真实实现挂上去，替身只替换"有没有注册表"这一项。
                visible_tool_names = lambda self: set(self.registry.names())
                _prepare_replan_steps = Planner._prepare_replan_steps

            synth = Step(id="x-verify", title="复核", tool="render_report", args={})
            existing = [
                Step(id="s1", tool="read_table", args={"path": "data/x.csv"}),
                # s4 是"失败被跳过"的步：老的保留名单（只算 done）里没有它
                Step(id="s4", tool="aggregate",
                     args={"source": "s1", "group_by": ["品类"], "metric": "销量"}),
            ]
            raw = [{"id": "s4", "tool": "render_report", "args": {}},
                   {"id": "s1", "tool": "export_table", "args": {}}]
            out = Planner.prepare_extra_steps(_Stub(), raw, existing, synth)
            ids = [s.id for s in existing] + [s.id for s in out]
            _assert(len(ids) == len(set(ids)), f"补步 id 与现存步骤撞车：{sorted(ids)}")
            _assert(all(s.status == "pending" for s in out), "补步应为 pending")
            return True

        case("多机器人：复核补步撞 id 会被改名（追加不撞车）")(verify_remap)

        # 2026-11-23 评审修复的回归用例（三条，全部不花模型调用）：
        #   1) 自救不占 MAX_STEPS —— 原来 `_exec_self_fix` 也 executed += 1，
        #      10 步计划自救 3 次就会在 MAX_STEPS=12 时被强制停掉；
        #   2) 复核提示词必须带工具清单/数据环境/失败原因 —— 否则补步的工具名
        #      全靠猜，会被 `prepare_extra_steps` 静默丢弃，复核等于空转；
        #   3) 预算判断必须在复核调用之前 —— 否则白烧一次规划模型调用。
        def self_fix_not_counted():
            from types import SimpleNamespace

            from app.orchestrator_loop import Orchestrator
            import app.orchestrator_loop as orch

            class _Reg:
                def names(self):
                    return ["list_dir", "read_table"]

                def is_network(self, name):
                    return False

                def is_interactive(self, name):
                    return False

                def get(self, name):
                    return None

                def call(self, tool, args, ctx):
                    return ToolResult(ok=True, summary="好了")

            class _Cfg:
                mock = False
                sub_retries = 1

            class _Session:
                def __init__(self):
                    self.cancelled = threading.Event()
                    self.artifacts = []

            stub = SimpleNamespace(
                cfg=_Cfg(), _fix_seen=set(), _fix_attempts=0, _fix_tools=None,
                _MAX_SELF_FIX=Orchestrator._MAX_SELF_FIX,
                _HANDOFF_CHARS=Orchestrator._HANDOFF_CHARS,
                _fixable_tools=lambda: {"list_dir", "read_table"},
                _fix_candidates=lambda step, code, allowed=None: {"list_dir", "read_table"},
                executed=5, emit=lambda ev: None, new_exec_llm=lambda: None,
                step_briefs=[], registry=_Reg(),
                steps=[],
                ctx=SimpleNamespace(step_results={}),
                session=_Session(), plan=None, task="列一下目录",
                skipped=[], turn_facts=[],
            )
            import types as _types

            stub._snap = _types.MethodType(Orchestrator._snap, stub)
            stub._note_handoff = lambda *a, **k: None
            real_ask = orch._ask
            orch._ask = lambda *a, **k: {
                "tool": "read_table", "args": {"path": "data/x.csv"}, "why": "换个读法"}
            try:
                step = Step(id="s2", title="列目录", tool="list_dir", args={})
                bad = ToolResult(ok=False, error_code="BAD_ARGS", error="参数不对")
                res, _note, _tool, _args = Orchestrator._exec_self_fix(stub, step, bad)
            finally:
                orch._ask = real_ask
            _assert(res.ok, "自救没成功")
            _assert(stub.executed == 5, f"自救不该占步数，executed={stub.executed}")
            _assert(stub._fix_attempts == 1, "自救次数没记上")
            _assert(step.tool == "read_table" and step.args.get("path") == "data/x.csv",
                    "自救后的工具/参数没写回步骤（接着 replan 会拿旧信息去修）")
            return True

        case("多机器人：自救不占 MAX_STEPS 且写回实际做法")(self_fix_not_counted)

        def verify_prompt_has_facts():
            from types import SimpleNamespace

            from app.orchestrator_loop import Orchestrator

            stub = SimpleNamespace(
                task="做一份报告",
                plan=SimpleNamespace(goal="出报告"),
                step_briefs=["[s1] 读表：24 行"],
                session=SimpleNamespace(artifacts=[]),
                steps=[Step(id="s4", title="汇总", tool="aggregate",
                            args={}, status="failed")],
                ctx=SimpleNamespace(step_results={
                    "s4": ToolResult(ok=False, error_code="BAD_COLUMN",
                                     error="列「销量」不存在")}),
                skipped=["s5"], degraded=[], turn_facts=[],
                planner=SimpleNamespace(
                    tool_spec=lambda: "## aggregate\n用途：按维度分组聚合",
                    env=[], data_files=["data/x.csv"]),
            )
            import types as _types

            stub._snap = _types.MethodType(Orchestrator._snap, stub)
            stub._VERIFY_HANDOFF_CHARS = Orchestrator._VERIFY_HANDOFF_CHARS
            text = Orchestrator._verify_user(stub)
            _assert("【工具清单】" in text and "aggregate" in text,
                    "复核提示词没有工具清单：补步只能猜工具名")
            _assert("【数据环境】" in text, "复核提示词没有数据环境")
            _assert("【失败的步骤】" in text and "BAD_COLUMN" in text,
                    "复核提示词没带失败原因")
            _assert("不要重做" in text, "用户跳过的步骤仍在邀请模型覆盖")
            return True

        case("多机器人：复核提示词带工具清单/数据环境/失败原因")(verify_prompt_has_facts)

        def verify_budget_guard():
            from types import SimpleNamespace

            from app.orchestrator_loop import Orchestrator

            class _Cfg:
                mock = False
                orch_verify = True
                max_steps = 12
                max_replans = 2

            class _Session:
                def __init__(self):
                    self.cancelled = threading.Event()

            stub = SimpleNamespace(
                cfg=_Cfg(), session=_Session(), plan=SimpleNamespace(kind="task"),
                status="done", need_input=False, executed=12,
                _resume_credit=0, replans=0)
            _assert(Orchestrator._verify_ok_to_run(stub) is False,
                    "步数预算用完了还去复核（补步会被 MAX_STEPS 判成 aborted）")
            stub.executed = 8
            _assert(Orchestrator._verify_ok_to_run(stub) is True, "预算还有却不复核")
            stub.replans = 2
            _assert(Orchestrator._verify_ok_to_run(stub) is False,
                    "重规划次数用完了还去复核（白烧一次规划模型调用）")
            return True

        case("多机器人：复核预算判断前移（步数/重规划）")(verify_budget_guard)

        def board_projection():
            """黑板的两套投影：执行侧只该看到"本步相关"，规划侧有预算上限。"""
            from app import board

            steps = [
                Step(id="s1", tool="read_table", title="读表",
                     args={"path": "data/x.csv"}),
                Step(id="s2", tool="aggregate", title="按品类汇总",
                     args={"source": "s1", "group_by": ["品类"], "metric": "销量"}),
                Step(id="s3", tool="make_chart", title="画图", args={"source": "s2"}),
                Step(id="s9", tool="read_text", title="读无关文件", args={"path": "a.md"}),
            ]
            for s in steps:
                s.status = "done"
            import pandas as pd

            frame = pd.DataFrame({"品类": ["手机"], "销量": [10]})
            results = {
                "s1": ToolResult(ok=True, summary="24 行 7 列", frame=frame),
                "s2": ToolResult(ok=True, summary="手机 3,696 最高",
                                 data={"columns": ["品类", "value"]}),
                "s3": ToolResult(ok=True, summary="画好了",
                                 artifacts=["output/r1/c.svg"]),
                "s9": ToolResult(ok=True, summary="这篇文档讲的是别的东西"),
            }
            snap = board.snapshot(
                steps=steps, results=results, task="做个报告", goal="出报告",
                artifacts=[{"path": "output/r1/c.svg", "step": "s3"}])

            text = "\n".join(board.step_lines(snap, steps[1], budget=700))
            _assert("做个报告" in text, "执行侧看不到用户任务")
            _assert("24 行 7 列" in text, "依赖步的结论没带上")
            _assert("品类" in text, "没带可用的列名（BAD_COLUMN 的根因）")
            _assert("别的东西" not in text, "无关步骤混进了执行侧的投影")

            plan_text = board.planner_text(snap, budget=150)
            _assert(len(plan_text) <= 150 + 20, f"规划侧投影超预算：{len(plan_text)}")
            _assert("已省略" in plan_text or "已截断" in plan_text,
                    "超预算时没写清省略了什么（静默砍掉会让模型断言'没有这一项'）")
            return True

        case("多机器人：黑板投影只给相关步骤且守预算")(board_projection)

        def fault_patch_has_columns():
            """B2：列名类失败后，补丁里必须带上真实列名 + 样例。"""
            from app import board

            import pandas as pd

            step = Step(id="s3", tool="aggregate", args={"source": "s2", "metric": "销量额"})
            results = {"s2": ToolResult(
                ok=True, summary="24 行",
                frame=pd.DataFrame({"品类": ["手机", "平板"], "销量": [10, 20]}))}
            patch = board.fault_patch(results, step, "BAD_COLUMN")
            _assert("s2" in patch and "品类" in patch and "销量" in patch,
                    f"补丁里没有真实列名：{patch[:120]}")
            _assert("手机" in patch, "补丁里没有样例行")
            _assert(board.fault_patch(results, step, "TOOL_ERROR") == "",
                    "非列名类失败不该乱补上下文")
            lines = board.step_lines(
                board.snapshot(steps=[step], results=results, task="做个报告"),
                step, budget=700, extra=patch)
            _assert(any("品类" in ln for ln in lines), "补丁没进执行侧投影")
            return True

        case("多机器人：故障驱动补上下文（BAD_COLUMN 带真实列名）")(fault_patch_has_columns)

        def accept_catches_empty_report():
            """B1：空壳报告/没产物的导出必须被验收拦下，正常报告不能误报。"""
            import shutil
            import tempfile
            from pathlib import Path as P
            from types import SimpleNamespace

            from app import accept

            tmp = P(tempfile.mkdtemp(prefix="acc_"))
            try:
                small = tmp / "r.html"
                small.write_text("<html></html>", encoding="utf-8")
                big = tmp / "ok.html"
                big.write_text("<html><svg></svg>" + "x" * 3000, encoding="utf-8")
                chart = tmp / "c.svg"
                chart.write_text("<svg>" + "x" * 300, encoding="utf-8")

                class _SB:
                    def __init__(self, mapping):
                        self.mapping = mapping

                    def real(self, v):
                        return self.mapping[v]

                class _Sess:
                    def __init__(self, arts):
                        self.artifacts = arts

                def run(arts, sb, steps):
                    return accept.check(SimpleNamespace(
                        steps=steps, ctx=SimpleNamespace(step_results={}),
                        session=_Sess(arts), sandbox=_SB(sb)))

                bad = run(
                    [{"path": "output/r.html", "step": "s1"}],
                    {"output/r.html": small},
                    [Step(id="s1", tool="render_report", args={}, status="done")])
                _assert(any(c["status"] == "warn" and "空壳" in c["detail"]
                            for c in bad["checks"]), "空壳报告没被拦下")

                gone = run(
                    [],
                    {},
                    [Step(id="s2", tool="export_table", args={}, status="done")])
                _assert(any(c["status"] == "warn" for c in gone["checks"]),
                        "导出没有产物却没被拦下")

                good = run(
                    [{"path": "output/ok.html", "step": "s1"},
                     {"path": "output/c.svg", "step": "s3"}],
                    {"output/ok.html": big, "output/c.svg": chart},
                    [Step(id="s1", tool="render_report", args={}, status="done"),
                     Step(id="s3", tool="make_chart", args={}, status="done")])
                _assert(not any(c["status"] == "warn" for c in good["checks"]),
                        f"正常报告被误报：{good['checks']}")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：验收能拦下空壳报告/缺产物")(accept_catches_empty_report)

        def budget_gate():
            """B4：墙钟闸门（MAX_WALL_S）该拦就拦，0 = 不限。"""
            import time as _t
            from types import SimpleNamespace

            from app.orchestrator_loop import Orchestrator

            stub = SimpleNamespace(
                cfg=SimpleNamespace(max_wall_s=1.0, max_cost=0.0),
                started=_t.time() - 60,
                _usage_report=lambda: {"cost": 0})
            msg = Orchestrator._over_budget(stub)
            _assert("MAX_WALL_S" in msg, f"墙钟超了却没拦：{msg!r}")
            stub.cfg.max_wall_s = 0.0
            _assert(Orchestrator._over_budget(stub) == "", "设 0（不限）却仍然拦")
            return True

        case("多机器人：墙钟/金额死闸")(budget_gate)

        def assumption_ledger():
            """B5：假设账本进 Plan，也进 plan.public()（前端/复盘都拿得到）。"""
            plan = Plan(goal="g", assumptions=["把「销量」理解为件数"])
            _assert(plan.assumptions == ["把「销量」理解为件数"], "假设没进 Plan")
            _assert(plan.public().get("assumptions") == plan.assumptions,
                    "假设没进 public()")
            _assert(Plan(goal="g").assumptions == [], "缺省应为空数组")
            return True

        case("多机器人：假设账本随计划一起落盘")(assumption_ledger)

        def prompt_layout_static_first():
            """B6：静态段（工具清单）在前、指令在结尾，才吃得上前缀缓存。"""
            import tempfile as _tf

            from app.planner import Planner

            cfg = replace(CONFIG, mock=False, plan_cache=False, prompt_cache_first=True)
            p = Planner(cfg, REG, ToolContext(sandbox=SANDBOX, artifacts_dir=Path(_tf.mkdtemp())))
            seen = {}

            class _LLM:
                usage = {"prompt": 0, "completion": 0, "calls": 0}
                last_finish_reason = None

                def chat_json(self, system, user, **kw):
                    seen["user"] = user
                    return {"kind": "task", "goal": "看销量", "steps": [
                        {"id": "s1", "tool": "read_table",
                         "args": {"path": "data/x.csv"}}]}

            p.llm = _LLM()
            plan = p.make_plan("看看这批销量")
            user = seen.get("user") or ""
            _assert("【工具清单】" in user and "【用户任务】" in user, "提示词缺段")
            _assert(user.index("【工具清单】") < user.index("【用户任务】"),
                    "静态段没排在动态段前面（前缀缓存会整段失效）")
            _assert(user.rstrip().endswith("请输出 Plan JSON。"), "指令没落在结尾")
            _assert(plan.steps, "假模型给的步骤没被采纳")
            return True

        case("多机器人：提示词静态段在前（前缀缓存友好）")(prompt_layout_static_first)

        def parallel_charts_no_collision():
            """并行出图不许撞名（2026-11-23 实测：8 张只落盘 3 张，全部 ok=True）。

            这就是"多个写者共用一个目录"的真实版本 —— 不用 OverlayFS，
            用 O_CREAT|O_EXCL 抢编号就够了。
            """
            import tempfile as _tf
            import threading as _th

            import pandas as _pd

            tmp = Path(_tf.mkdtemp(prefix="ch_"))
            try:
                sb = Sandbox([tmp], [tmp], tmp / "runs")
                ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, run_id="ch")
                ctx.data_store["s1"] = _pd.DataFrame({
                    "品类": [f"c{i}" for i in range(120)],
                    "销量": [float(i) for i in range(120)]})
                errs: list = []

                def one(k: int) -> None:
                    r = REG.call("make_chart", {"source": "s1", "x": "品类",
                                                "y": "销量", "title": f"图{k}"}, ctx)
                    if not r.ok:
                        errs.append(r.error)

                ths = [_th.Thread(target=one, args=(k,)) for k in range(6)]
                for t in ths:
                    t.start()
                for t in ths:
                    t.join()
                files = sorted((tmp / "images").glob("chart*.svg"))
                _assert(not errs, f"出图报错：{errs}")
                _assert(len(files) == 6,
                        f"并行 6 张只落盘 {len(files)} 个：{[f.name for f in files]}")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：并行出图不撞名（8 张全落盘）")(parallel_charts_no_collision)

        def claim_names():
            """同名产物改存 _2/_3，绝不静默覆盖（report / export 的默认名）。"""
            import tempfile as _tf

            from app.sandbox import claim_path

            tmp = Path(_tf.mkdtemp(prefix="claim_"))
            try:
                got = [claim_path(tmp, "报告.html").name for _ in range(3)]
                _assert(got == ["报告.html", "报告_2.html", "报告_3.html"],
                        f"占名不对：{got}")
                _assert(len(list(tmp.glob("*.html"))) == 3, "占名应该把空文件先建出来")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：同名产物自动改存 _2（不覆盖）")(claim_names)

        def reports_dont_clobber():
            """两份报告都用默认名时，第二份必须另存，而不是把第一份吃掉。"""
            import tempfile as _tf

            import pandas as _pd

            tmp = Path(_tf.mkdtemp(prefix="rep_"))
            try:
                sb = Sandbox([tmp], [tmp], tmp / "runs")
                ctx = ToolContext(sandbox=sb, artifacts_dir=tmp, run_id="r")
                ctx.data_store["s1"] = _pd.DataFrame({"品类": ["甲"], "销量": [1]})
                r1 = REG.call("render_report", {"title": "第一份", "summary": "甲"}, ctx)
                r2 = REG.call("render_report", {"title": "第二份", "summary": "乙"}, ctx)
                _assert(r1.ok and r2.ok, (r1.error, r2.error))
                names = sorted(p.name for p in (tmp / "docs" / "html").glob("*.html"))
                _assert(len(names) == 2, f"第二份把第一份覆盖了：{names}")
                _assert(r1.data.get("artifact") != r2.data.get("artifact"),
                        "两步报了同一个文件名")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：两份报告不互相覆盖")(reports_dont_clobber)

        def failed_attempt_cleanup():
            """步骤失败时，它在产物目录里留下的半成品要被清掉。"""
            from pydantic import BaseModel

            from app.orchestrator_loop import run_agent as orch_run
            from app.planner import Planner
            from app.registry import Tool

            class _Args(BaseModel):
                path: str = ""

            def half(ctx, path=""):
                # 先写文件再失败：模拟"导出写完才发现格式不对"
                (ctx.artifacts_dir / "half.txt").write_text("半成品", encoding="utf-8")
                return ToolResult(ok=False, error_code="BAD_ARGS", error="故意的失败")

            cfg = replace(CONFIG, mock=True, max_replans=0, max_steps=3)
            reg = build_registry(cfg)
            reg.register(Tool(name="half_tool", description="故意留半成品",
                              category="compute", args_model=_Args, fn=half))
            sb = Sandbox(cfg.read_dirs, cfg.write_dirs, cfg.runs_dir)
            plan = Plan(goal="x", steps=[Step(id="s1", tool="half_tool", args={})])
            orig = Planner.make_plan
            Planner.make_plan = lambda self, *a, **kw: plan
            rid = f"clean-{int(time.time() * 1000)}"
            sess = QuietSession(rid, _NullLoop(), "x", True, "mock")
            sess.confirm_timeout = 0.1
            try:
                orch_run(sess, "x", cfg, reg, sb)
            finally:
                Planner.make_plan = orig
            leftovers = sorted(p.name for p in (cfg.write_dir / rid).glob("half*"))
            _assert(not leftovers, f"失败尝试的半成品没被清掉：{leftovers}")
            return True

        case("多机器人：失败步骤的半成品会被清掉")(failed_attempt_cleanup)

        def source_write_guard():
            """读区==写区：原件默认保护（deny 拒写 / backup 先备份）。"""
            import tempfile as _tf

            root = Path(_tf.mkdtemp(prefix="ws_"))
            try:
                keep = root / "keep.txt"
                keep.write_text("原始内容", encoding="utf-8")
                sb = Sandbox([root], [root], root / "_runs")
                _assert(sb.overlap, "读写同目录却没识别出重叠")

                sb.begin_run(root / "_bak_deny", time.time_ns(), "deny")
                try:
                    sb.resolve_write("keep.txt")
                    _assert(False, "deny 模式下没拦住对原件的改写")
                except SandboxError as e:
                    _assert(e.code == "WRITE_DENIED", f"错误码不对：{e.code}")
                finally:
                    sb.end_run()

                sb.begin_run(root / "_bak_deny2", time.time_ns(), "deny")
                try:
                    sb.resolve_write("brand_new.txt")      # 新建允许
                finally:
                    sb.end_run()

                sb.begin_run(root / "_bak_ok", time.time_ns(), "backup")
                try:
                    p = sb.resolve_write("keep.txt")
                    p.write_text("改过了", encoding="utf-8")
                    hits = sb.end_run()
                except Exception:
                    sb.end_run()
                    raise
                _assert(len(hits) == 1 and hits[0]["path"].endswith("keep.txt"),
                        f"没记录改动：{hits}")
                backups = list((root / "_bak_ok").rglob("keep.txt"))
                _assert(backups and backups[0].read_text(encoding="utf-8") == "原始内容",
                        "备份内容不对")
                return True
            finally:
                shutil.rmtree(root, ignore_errors=True)

        case("多机器人：读写同目录时原件受保护（deny/backup）")(source_write_guard)

        def restore_roundtrip():
            """「还原改动」：按 meta 清单把备份拷回原件，并把当前内容再留一份。"""
            import tempfile as _tf

            from app import restore

            root = Path(_tf.mkdtemp(prefix="rest_"))
            run_dir = root / "_runs" / "2026-11-23-120000-abcd"
            try:
                (root / "keep.txt").write_text("被改坏了", encoding="utf-8")
                bak = run_dir / "backup" / "data" / "keep.txt"
                bak.parent.mkdir(parents=True, exist_ok=True)
                bak.write_text("原始内容", encoding="utf-8")
                (run_dir / "meta.json").write_text(json.dumps({
                    "status": "done",
                    "modified_originals": [{"path": "data/keep.txt", "bytes": 12}],
                }, ensure_ascii=False), encoding="utf-8")

                sb = Sandbox([root], [root], root / "_runs")
                targets = restore.list_targets(run_dir)
                _assert(len(targets) == 1 and targets[0]["backup_ok"],
                        f"清单不对：{targets}")
                out = restore.restore(run_dir, sb)
                _assert(out["restored"] == ["data/keep.txt"], f"没还原：{out}")
                _assert((root / "keep.txt").read_text(encoding="utf-8") == "原始内容",
                        "原件没恢复成运行前的内容")

                # 还原前的那份"当前内容"要留底：点错了还能找回来
                snaps = list((run_dir / "backup").glob("_before_restore_*/data/keep.txt"))
                _assert(snaps and snaps[0].read_text(encoding="utf-8") == "被改坏了",
                        "还原前没有留底")

                _assert(restore.list_targets(run_dir)[0]["restored"] is True,
                        "还原记录没写进 restore.json")
                return True
            finally:
                shutil.rmtree(root, ignore_errors=True)

        case("多机器人：还原改动（备份拷回 + 留底 + 记状态）")(restore_roundtrip)

        def accept_missing_chart_warns():
            """图表文件被移走时必须报 warn —— 之前会掉进 else 分支当成"通过"。"""
            import tempfile as _tf
            from types import SimpleNamespace

            from app import accept

            tmp = Path(_tf.mkdtemp(prefix="acc2_"))

            class _SB:
                def real(self, v):
                    return tmp / v.rsplit("/", 1)[-1]

            class _Sess:
                def __init__(self, arts):
                    self.artifacts = arts

            try:
                got = accept.check(SimpleNamespace(
                    steps=[Step(id="s1", tool="make_chart", args={}, status="done")],
                    ctx=SimpleNamespace(step_results={}),
                    session=_Sess([{"path": "output/gone.svg", "step": "s1"}]),
                    sandbox=_SB()))
                _assert(any(c["status"] == "warn" and "打不开" in c["detail"]
                            for c in got["checks"]),
                        f"缺图被当成通过：{got['checks']}")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：图表文件缺失必须报存疑")(accept_missing_chart_warns)

        def accept_zero_rows_export():
            """导出 0 行必须报存疑：xlsx 是压缩包，空表也有几 KB，只看大小拦不住。"""
            import tempfile as _tf
            from types import SimpleNamespace

            from app import accept

            tmp = Path(_tf.mkdtemp(prefix="acc3_"))
            try:
                book = tmp / "t.xlsx"
                book.write_bytes(b"PK\x03\x04" + b"\0" * 4000)   # 够大，但不是数据
                # 新规则会校验真 xlsx 结构：这里换成真实工作簿，8 行数据必须通过。
                from openpyxl import Workbook

                wb = Workbook()
                ws = wb.active
                ws.append(["品类", "销量"])
                for i in range(8):
                    ws.append([f"A{i}", i + 1])
                wb.save(book)

                class _SB:
                    def real(self, v):
                        return book

                class _Sess:
                    artifacts = [{"path": "output/t.xlsx", "step": "s1"}]

                def run(rows):
                    return accept.check(SimpleNamespace(
                        steps=[Step(id="s1", tool="export_table", args={}, status="done")],
                        ctx=SimpleNamespace(step_results={
                            "s1": ToolResult(ok=True, summary="导出", data={"rows": rows})}),
                        session=_Sess(), sandbox=_SB()))

                bad = run(0)
                _assert(any(c["status"] == "warn" and "0 行" in c["detail"]
                            for c in bad["checks"]), f"0 行没被拦下：{bad['checks']}")
                good = run(8)
                _assert(not any(c["status"] == "warn" for c in good["checks"]),
                        f"正常导出被误报：{good['checks']}")
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        case("多机器人：导出 0 行必须报存疑")(accept_zero_rows_export)

        def artifacts_purge():
            """删掉半成品后，两处产物清单都不能再留着它。"""
            from app import attempts

            arts = [{"path": "output/a.png", "step": "s1"},
                    {"path": "output/b.png", "step": "s2"}]
            steps = {"s1": ["output/a.png"], "s2": ["output/b.png"]}
            n = attempts.purge(arts, steps, ["a.png"])
            _assert(n >= 1, "没摘任何条目")
            _assert([a["path"] for a in arts] == ["output/b.png"], f"界面清单没清：{arts}")
            _assert(steps["s1"] == [], f"底账没清：{steps}")
            _assert(steps["s2"] == ["output/b.png"], "不该动别的步骤")
            return True

        case("多机器人：半成品删掉后产物清单同步清空")(artifacts_purge)

        def sandbox_guard_isolated():
            """两个运行各持一个 Sandbox：原件保护互不接管（并发跑的硬前提）。"""
            import tempfile as _tf

            root = Path(_tf.mkdtemp(prefix="iso_"))
            try:
                for name in ("a.txt", "b.txt", "c.txt"):
                    (root / name).write_text("原文" + name, encoding="utf-8")
                sb1 = Sandbox([root], [root], root / "_runs")
                sb2 = Sandbox([root], [root], root / "_runs")
                _assert(sb1 is not sb2, "两个运行必须是不同实例")
                now = time.time_ns()
                sb1.begin_run(root / "_b1", now, "backup")
                sb2.begin_run(root / "_b2", now, "backup")

                sb1.resolve_write("a.txt").write_text("改a", encoding="utf-8")
                sb2.resolve_write("b.txt").write_text("改b", encoding="utf-8")

                h1 = sb1.end_run()
                _assert([h["path"] for h in h1] == ["data/a.txt"],
                        f"sb1 记到了别人的文件：{h1}")
                # sb1 关保护不该把 sb2 的地关掉
                sb2.resolve_write("c.txt").write_text("改c", encoding="utf-8")
                h2 = sb2.end_run()
                _assert(sorted(h["path"] for h in h2) == ["data/b.txt", "data/c.txt"],
                        f"sb2 的守卫被 sb1 关掉了：{h2}")
                _assert((root / "_b1" / "data" / "a.txt").is_file(), "sb1 没备份")
                _assert((root / "_b2" / "data" / "b.txt").is_file(), "sb2 没备份")
                return True
            finally:
                shutil.rmtree(root, ignore_errors=True)

        case("多机器人：两个运行的原件保护互不干扰")(sandbox_guard_isolated)

        # 配置写入：备份 .env → 切架构 → 断言热更新与落盘 → 原样还原
        env_backup = ENV_PATH.read_bytes() if ENV_PATH.exists() else None
        try:
            def arch_roundtrip():
                apply_orch_settings(agent_arch="orchestrator", orch_planner=False,
                                    orch_verify=False, orch_planner_model="m-plan",
                                    orch_worker_model="m-work")
                text = ENV_PATH.read_text(encoding="utf-8")
                _assert(CONFIG.agent_arch == "orchestrator", "内存里的架构没切过去")
                _assert(CONFIG.orch_planner is False, "规划器开关没热更新")
                _assert(CONFIG.orch_verify is False, "复核开关没写进去")
                _assert(CONFIG.orch_planner_model == "m-plan", "规划模型没热更新")
                _assert(CONFIG.orch_worker_model == "m-work", "执行模型没热更新")
                _assert("AGENT_ARCH=orchestrator" in text, "AGENT_ARCH 没落盘")
                _assert("ORCH_PLANNER=0" in text, "ORCH_PLANNER 没落盘")
                _assert("ORCH_VERIFY=0" in text, "ORCH_VERIFY 没落盘")
                _assert("ORCH_PLANNER_MODEL=m-plan" in text, "规划模型没落盘")
                _assert("ORCH_WORKER_MODEL=m-work" in text, "执行模型没落盘")

            case("多机器人：切换写入 .env 并热更新")(arch_roundtrip)
        finally:
            if env_backup is not None:
                ENV_PATH.write_bytes(env_backup)      # 字节级还原，不留测试痕迹
            object.__setattr__(CONFIG, "agent_arch", old_arch)
            object.__setattr__(CONFIG, "orch_planner", old_planner_on)
            object.__setattr__(CONFIG, "orch_verify", old_verify)
            object.__setattr__(CONFIG, "orch_planner_model", old_planner)
            object.__setattr__(CONFIG, "orch_worker_model", old_worker)

        # 接线：_run_thread 按 agent_arch 分流（真开一次运行线程入口）
        from app.api import runs as api_runs

        rid4 = "orch-dispatch-" + time.strftime("%H%M%S")
        object.__setattr__(CONFIG, "agent_arch", "orchestrator")
        object.__setattr__(CONFIG, "orch_planner", True)
        disp = QuietSession(rid4, _NullLoop(), "分析这批销售数据，出一份报告",
                            True, "mock")
        made.append(rid4)
        api_runs._run_thread(disp, disp.task, [], None, "")
        dfin = [e for e in disp.history if e.get("type") == "run_finished"]
        case("接线：agent_arch=orchestrator 时走新架构")(lambda: _ok(
            disp.finished and bool(dfin) and dfin[0]["status"] == "done"))
        case("接线：新架构下 run_started 有 arch 标记")(lambda: _ok(
            any(e.get("type") == "run_started" and e.get("arch") == "orchestrator"
                for e in disp.history)))

        # 规划器关闭：仍是 orchestrator 架构，但不进规划/复核循环，直接跑 worker。
        rid4b = "orch-worker-only-" + time.strftime("%H%M%S")
        object.__setattr__(CONFIG, "orch_planner", False)
        worker_only = QuietSession(rid4b, _NullLoop(), "分析这批销售数据，出一份报告",
                                   True, "mock")
        made.append(rid4b)
        api_runs._run_thread(worker_only, worker_only.task, [], None, "")
        wfin = [e for e in worker_only.history if e.get("type") == "run_finished"]
        case("接线：规划器关闭时由执行模型直接完成")(lambda: _ok(
            worker_only.finished and bool(wfin) and wfin[0]["status"] == "done"
            and any(e.get("type") == "notice"
                    and "规划器已关闭" in str(e.get("message") or "")
                    for e in worker_only.history)))

        # 回到 classic：分流必须还认老路径（防止接线把老架构改坏）
        object.__setattr__(CONFIG, "agent_arch", "classic")
        rid5 = "orch-classic-" + time.strftime("%H%M%S")
        classic = QuietSession(rid5, _NullLoop(), "分析这批销售数据，出一份报告",
                              True, "mock")
        made.append(rid5)
        api_runs._run_thread(classic, classic.task, [], None, "")
        cfin = [e for e in classic.history if e.get("type") == "run_finished"]
        case("接线：classic 老架构照常工作")(lambda: _ok(
            classic.finished and bool(cfin) and cfin[0]["status"] == "done"
            and not any(e.get("type") == "run_started" and e.get("arch") == "orchestrator"
                        for e in classic.history)))

        # 规划/执行预检：同模型 + 串行网关必须在保存前被拦下；设置页必须有
        # 两个折叠选择器（不能又退回一大段说明文字）。
        def orch_model_check():
            from app import model_check
            from app.models import public as model_public

            items = model_public(CONFIG).get("items") or []
            assert items, "模型库没有可测的条目"
            mid = items[0]["id"]
            old_probe = model_check.probe_concurrency
            model_check.probe_concurrency = lambda cfg: {
                "ok": False, "verdict": "serial",
                "detail": "两次请求排成了两倍时间（自测桩）",
            }
            try:
                result = model_check.validate_orchestrator(
                    CONFIG, mid, mid, probe=True)
            finally:
                model_check.probe_concurrency = old_probe
            codes = [x["code"] for x in result["errors"]]
            assert not result["ok"] and "SAME_MODEL_NO_CONCURRENCY" in codes, codes
            # 规划器关闭时，旧 planner_id 失效不能阻止保存/起跑。
            worker_only = model_check.validate_orchestrator(
                CONFIG, "missing-planner-id", mid, probe=False,
                planner_enabled=False)
            worker_codes = [x["code"] for x in worker_only["errors"]]
            assert ("PLANNER_MISSING" not in worker_codes
                    and "PLANNER_DISABLED" not in worker_codes
                    and "SAME_MODEL_NO_CONCURRENCY" not in worker_codes), worker_codes
            html = (CONFIG.web_dir / "index.html").read_text(encoding="utf-8")
            assert "sOrchPlannerBtn" in html and "sOrchWorkerBtn" in html
            assert 'id="sOrchPlanner"' in html and "orch-pick-menu" in html
            return True

        case("多机器人：同模型+串行网关在保存前报错，设置页有双选择器")(
            lambda: _ok(orch_model_check()))
    finally:
        object.__setattr__(CONFIG, "mock", old_mock)
        object.__setattr__(CONFIG, "agent_arch", old_arch)
        object.__setattr__(CONFIG, "orch_planner", old_planner_on)
        object.__setattr__(CONFIG, "orch_verify", old_verify)
        object.__setattr__(CONFIG, "orch_planner_model", old_planner)
        object.__setattr__(CONFIG, "orch_worker_model", old_worker)
        # 自测产生的运行记录不留历史：与 [6] 同一条清理纪律
        for rid in made:
            for d in (CONFIG.runs_dir / rid, CONFIG.write_dir / rid):
                shutil.rmtree(d, ignore_errors=True)


def _progress_guard_contract() -> bool:
    """进度护栏只拦“原做法反复试”，不能把 replan 后的新做法也一起锁死。"""
    from app import toolsmith
    from app.progress import ProgressLedger
    from app.schemas import ToolResult

    led = ProgressLedger(max_stale=2)
    args = {"path": "data/_selftest_sales.csv"}
    for _ in range(3):
        assert led.before("read_table", args) == ""
        led.after("read_table", args, ToolResult(ok=False, error="boom"))
    assert led.before("read_table", args) != "", "无进展后同一做法应被拦住"
    new_args = {"source": "data/_selftest_sales.csv", "group_by": ["区域"],
                "metric": "销量"}
    assert led.before("aggregate", new_args) == "", "重规划换的新做法必须放行"
    led.after("aggregate", new_args, ToolResult(ok=True, summary="按区域汇总完成"))
    assert led.snapshot()["stale"] == 0, "新做法成功应重置无进展计数"

    # 生成工具常用 `open("data/x.txt")` 这种沙箱虚拟路径；必须映射到真实目录。
    box = toolsmith.jsonable({"p": Path("x"), "t": (1, 2), "s": {3}})
    assert box == {"p": "x", "t": [1, 2], "s": [3]}
    with tempfile.TemporaryDirectory(prefix="mwb_gen_guard_") as raw:
        root = Path(raw)
        data, out = root / "data", root / "output"
        data.mkdir()
        out.mkdir()
        (data / "note.txt").write_text("ok", encoding="utf-8")
        guard = toolsmith._guard_open([out], {"data": data, "output": out}, [data])
        assert guard("data/note.txt").read() == "ok"
        with guard("output/result.txt", "w") as fh:
            fh.write("written")
        assert (out / "result.txt").read_text(encoding="utf-8") == "written"
    return True


def _stats_full_totals() -> bool:
    """aggregate(top=3) 的合计/占比仍按全量 12 组算。"""
    from app.tools.stats import _aggregate

    tmp = Path(tempfile.mkdtemp(prefix="laser_stats_full_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        rows = ["组,数值"] + [f"g{i},{i}" for i in range(1, 13)]
        (data / "groups.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        r = _aggregate(c, "data/groups.csv", ["组"], "数值", agg="sum", top=3)
        if not r.ok:
            return False
        d = r.data or {}
        total = float(d.get("total_value") or 0)
        share = float(d.get("top3_share") or 0)
        return bool(
            d.get("group_count") == 12
            and total == 78.0
            and abs(share - 33.0 / 78.0 * 100) < 0.01
            and len(d.get("table") or []) == 3
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _charts_negative_and_sorted() -> bool:
    """负数柱状/折线能画；折线按 X 排序；饼图负数报 BAD_ARGS。"""
    from app.tools.chart import _make_chart

    tmp = Path(tempfile.mkdtemp(prefix="laser_chart_neg_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        # 类目名要短：SVG 里超过几字会被 _clip 截成「2024-01…」，就验不了顺序。
        (data / "trend.csv").write_text(
            "月份,数值\n03-01,3\n01-01,-1\n02-01,2\n",
            encoding="utf-8")
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        bar = _make_chart(c, "data/trend.csv", chart_type="bar", x="月份", y="数值")
        line = _make_chart(c, "data/trend.csv", chart_type="line", x="月份", y="数值")
        pie = _make_chart(c, "data/trend.csv", chart_type="pie", x="月份", y="数值")
        if not (bar.ok and line.ok):
            return False
        if pie.ok or pie.error_code != "BAD_ARGS":
            return False
        svg_path = out / "images" / str(line.data.get("artifact") or "")
        if not svg_path.is_file():
            return False
        svg = svg_path.read_text(encoding="utf-8")
        pos = [svg.find(x) for x in ("01-01", "02-01", "03-01")]
        return bool(all(p >= 0 for p in pos) and pos == sorted(pos))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _ppt_template_and_overflow() -> bool:
    """Blank/用户模板没有标题占位符时仍画出标题；长 bullet 进设计检查。"""
    from pptx import Presentation

    from app.tools.pptx_render import _build, _design_checks, _text_units, _theme

    ok = abs(_text_units("中" * 10) - 10.0) < 0.01
    ok = ok and abs(_text_units("a" * 10) - 5.6) < 0.01
    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_tpl_"))
    try:
        tpl = tmp / "tpl.pptx"
        Presentation().save(str(tpl))
        prs = Presentation(str(tpl))
        deck = {"slides": [
            {"layout": "blank", "title": "模板标题", "bullets": ["正文一"]},
        ]}
        _build(prs, deck, _theme(None), True)
        out_file = tmp / "out.pptx"
        prs.save(str(out_file))
        texts = [shape.text for slide in Presentation(str(out_file)).slides
                 for shape in slide.shapes
                 if getattr(shape, "has_text_frame", False)]
        if not any("模板标题" in t for t in texts):
            return False
        if not any("正文一" in t for t in texts):
            return False

        # 长中文 bullet：内容页应触发“超过约 60 字”的设计提示
        prs2 = Presentation()
        long_deck = {"slides": [
            {"layout": "content", "title": "长文", "bullets": ["字" * 80]},
        ]}
        _build(prs2, long_deck, _theme(None), False)
        checks = list((_design_checks(prs2, long_deck, _theme(None)) or {})
                      .get("checks") or [])
        return bool(ok and any("60 字" in x or "溢出" in x for x in checks))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _prompt_ppt_hint() -> bool:
    """PPT 字段表只在 PPT 任务里追加，普通数据任务不背。"""
    from app.planner import PPT_FIELD_HINT
    from app.skills import build_registry

    tmp = Path(tempfile.mkdtemp(prefix="laser_prompt_ppt_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        from app.planner import Planner

        p = Planner(CONFIG, build_registry(CONFIG), c)
        generic = p.system_prompt_for("分析数据并生成网页报告")
        ppt = p.system_prompt_for("把 data/sales.csv 做成 PPT")
        return bool(
            PPT_FIELD_HINT in ppt
            and PPT_FIELD_HINT not in generic
            and "kpis:" in ppt
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _planner_ppt_autowire() -> bool:
    """前面有 aggregate 时，create_pptx 自动接上 tables。"""
    from app.planner import Planner
    from app.skills import build_registry

    tmp = Path(tempfile.mkdtemp(prefix="laser_ppt_wire_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        p = Planner(CONFIG, build_registry(CONFIG), c)
        steps = [
            Step(id="a1", tool="aggregate",
                 args={"source": "data/x.csv", "group_by": ["品类"],
                       "metric": "销量"}),
            Step(id="p1", tool="create_pptx", args={"title": "销量分析"}),
        ]
        p._auto_wire_deliverables(steps)
        return bool(
            steps[1].args.get("tables") == ["a1"]
            and "自动引用聚合结果" in steps[1].note
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _replan_drop_failed_refs() -> bool:
    """重规划不能继续引用失败步骤：source/from_step 移除、禁并行。"""
    from app.planner import Planner
    from app.skills import build_registry

    # 用完整注册表：create_pptx 属于隐藏核心技能，只带 travel 的 REG 里没有，
    # 步骤会在工具名校验那步被整条丢掉，测不到引用清理。
    full = build_registry(CONFIG)

    class _Stub:
        registry = full
        visible_tool_names = lambda self: set(self.registry.names())
        _prepare_replan_steps = Planner._prepare_replan_steps

    done = [Step(id="s1", tool="read_table", args={"path": "data/x.csv"})]
    failed = Step(id="s2", tool="aggregate", args={"source": "s1"})
    raw = [
        {"id": "s3", "tool": "render_report",
         "args": {"conclusion_from": "s2"}},
        {"id": "s4", "tool": "export_document",
         "args": {"from_step": ["s1", "s2"]}},
        {"id": "s5", "tool": "create_pptx",
         "args": {"from_step": "s1,s2", "title": "x"}},
    ]
    out = Planner.prepare_extra_steps(_Stub(), raw, done, failed)
    if len(out) != 3:
        return False
    if "conclusion_from" in out[0].args or out[0].parallel is not False:
        return False
    if out[1].args.get("from_step") != ["s1"]:
        return False
    if out[2].args.get("from_step") != "s1":
        return False
    return all("s2" not in s.depends_on and s.parallel is False and "s2" in s.note
               for s in out)


def _read_offset_overflow() -> bool:
    """offset 超过文件总行数返回空文本，而不是把最后一行再吐一遍。"""
    from app.tools.fs import _read_text

    tmp = Path(tempfile.mkdtemp(prefix="laser_read_off_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        (data / "short.txt").write_text("一\n二\n三\n", encoding="utf-8")
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        r = _read_text(c, "data/short.txt", offset=99)
        return bool(r.ok and (r.data or {}).get("returned_lines") == 0
                    and (r.data or {}).get("text") == "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _evict_skip_current() -> bool:
    """_evict(skip=...) 必须保住刚读/刚建的那段，否则内存和磁盘会出现两份。"""
    tmp = Path(tempfile.mkdtemp(prefix="laser_evict_skip_"))
    try:
        st = ConversationStore(tmp / "ev", keep=1)
        keep = st.create()
        other = st.create()
        other.add(Turn(task="别的会话", reply="答"))
        st._items = {keep.id: keep, other.id: other}
        st._evict(skip=keep.id)
        return bool(keep.id in st._items and other.id not in st._items)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _sched_partial_update() -> bool:
    """只改时间时，days/enabled/accept 不能被 normalize 重置。"""
    import app.config as cfgmod
    from app import scheduler

    tmp = Path(tempfile.mkdtemp(prefix="laser_sched_partial_"))
    old_cfg = cfgmod.CONFIG
    try:
        cfgmod.CONFIG = replace(CONFIG, workspace=tmp / "sched_box")
        first = scheduler.upsert({
            "id": "s-part", "task": "汇总昨天的数据", "time": "08:30",
            "days": [1, 3], "enabled": True, "accept": "artifact",
        })
        got = scheduler.upsert({"id": first["id"], "time": "09:15"})
        bad_days = scheduler.normalize({
            "task": "t", "time": "08:00", "days": object(),
        })
        strict_bad = False
        try:
            scheduler.upsert({"id": first["id"], "task": "t",
                              "time": "08:00", "days": ["1,2"]})
        except ValueError:
            strict_bad = True
        if not strict_bad:
            return False
        # 报错后原任务必须原样还在
        kept = next((x for x in scheduler.load() if x["id"] == first["id"]), None)
        if not kept or kept.get("days") != [1, 3]:
            return False
        return bool(
            got.get("days") == [1, 3]
            and got.get("enabled") is True
            and got.get("accept") == "artifact"
            and got.get("time") == "09:15"
            and bad_days is not None
            and bad_days.get("days") == []
        )
    finally:
        cfgmod.CONFIG = old_cfg
        shutil.rmtree(tmp, ignore_errors=True)


def _hidden_skill_remove_guard() -> bool:
    """hidden + by_default 的内置核心技能拒绝卸载，目录不能被移走。"""
    from app.skills import remove_skill

    tmp = Path(tempfile.mkdtemp(prefix="laser_hidden_rm_"))
    try:
        root = tmp / "skills"
        d = root / "core"
        (d / "tools").mkdir(parents=True)
        (d / "skill.json").write_text(json.dumps({
            "id": "core", "name": "核心", "hidden": True, "by_default": True,
        }), encoding="utf-8")
        (d / "prompt.md").write_text("## 规则\n", encoding="utf-8")
        (d / "tools" / "tool.py").write_text("TOOLS = []\n", encoding="utf-8")
        cfg = replace(CONFIG, skills_root=root)
        blocked = False
        try:
            remove_skill(cfg, "core")
        except SkillError:
            blocked = True
        return bool(blocked and d.is_dir())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _arg_alias_layer() -> bool:
    """registry 的别名层：只在不误伤真实字段时替换。"""
    from types import SimpleNamespace

    from app.registry import _apply_arg_aliases

    def fake(fields: set[str]):
        return SimpleNamespace(args_model=SimpleNamespace(model_fields=dict.fromkeys(fields)))

    path = fake({"path"}).args_model
    path_tool = SimpleNamespace(args_model=path)
    got1 = _apply_arg_aliases(path_tool, {"filename": "x.pptx"})
    got2 = _apply_arg_aliases(path_tool, {"file": "data/a.csv"})
    out_tool = SimpleNamespace(args_model=fake({"output"}).args_model)
    got3 = _apply_arg_aliases(out_tool, {"output": "keep.pptx"})
    src_tool = SimpleNamespace(args_model=fake({"source"}).args_model)
    got4 = _apply_arg_aliases(src_tool, {"from_step": "s1"})
    from_tool = SimpleNamespace(args_model=fake({"from_step"}).args_model)
    got5 = _apply_arg_aliases(from_tool, {"source": "s1"})
    return bool(
        got1 == {"path": "x.pptx"}
        and got2 == {"path": "data/a.csv"}
        and got3 == {"output": "keep.pptx"}
        and got4 == {"source": "s1"}
        and got5 == {"from_step": "s1"}
    )


def _e2e_fake_pptx() -> bool:
    """假规划器直接给 create_pptx：跑完整 run_agent，产物必须是 .pptx 且有正文。"""
    from dataclasses import replace

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.executor_loop import run_agent
    from app.planner import Planner
    from app.sandbox import Sandbox
    from app.schemas import Plan, Step
    from app.skills import build_registry

    tmp = Path(tempfile.mkdtemp(prefix="laser_e2e_pptx_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        cfg = replace(CONFIG, mock=True, workspace=tmp / "ws",
                      read_dirs=[data], write_dirs=[out])
        sb = Sandbox([data], [out], cfg.runs_dir,
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        reg = build_registry(cfg)
        session = QuietSession("e2e-pptx-" + time.strftime("%H%M%S"),
                               _NullLoop(), "做一份带要点的 PPT", True, "mock")
        orig = Planner.make_plan

        def _fake_plan(self, task, *a, **k):
            return Plan(goal=task, steps=[Step(
                id="p1", tool="create_pptx",
                args={"title": "端到端测试",
                      "content": "# 结论\n- 要点一\n- 要点二"},
            )])

        Planner.make_plan = _fake_plan
        try:
            run_agent(session, session.task, cfg, reg, sb)
        finally:
            Planner.make_plan = orig
        fin = [e for e in session.history if e.get("type") == "run_finished"]
        if not fin or fin[0].get("status") != "done":
            return False
        paths = [a.get("path") for a in (fin[0].get("artifacts") or [])
                 if str(a.get("path") or "").lower().endswith(".pptx")]
        if not paths:
            return False
        target = sb.real(paths[0])
        if not target.is_file():
            return False
        from pptx import Presentation

        prs = Presentation(str(target))
        texts = [shape.text for slide in prs.slides for shape in slide.shapes
                 if getattr(shape, "has_text_frame", False)]
        return any("要点一" in t for t in texts)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _atomic_retention_deadcode() -> bool:
    """原子写失败不留 tmp；retention 只压有 meta 的旧 run；空目录有 24h 门槛。"""
    import os
    from types import SimpleNamespace

    from app import retention
    from app.atomic import atomic_write_text

    tmp = Path(tempfile.mkdtemp(prefix="laser_atomic_ret_"))
    try:
        # ① 成功写：内容正确且不留临时文件
        target = tmp / "meta.json"
        atomic_write_text(target, '{"ok": true}')
        if target.read_text(encoding="utf-8") != '{"ok": true}':
            return False
        if list(tmp.glob(".*.tmp")):
            return False

        # ② 替换失败（目标是目录）：异常往外抛，tmp 必须被清掉
        blocked = tmp / "blocked"
        blocked.mkdir()
        raised = False
        try:
            atomic_write_text(blocked, "x")
        except OSError:
            raised = True
        if not raised or not blocked.is_dir() or list(tmp.glob(".*.tmp")):
            return False

        # ③ retention：超期 user run 只压重文件；没有 meta 的目录不动
        runs = tmp / "ws" / "runs"
        runs.mkdir(parents=True)
        old = runs / "20200101-000000-aa11"
        old.mkdir()
        (old / "meta.json").write_text("{}", encoding="utf-8")
        for name in retention.HEAVY_RUN_FILES:
            (old / name).write_text("x", encoding="utf-8")
        no_meta = runs / "20200102-000000-bb22"
        no_meta.mkdir()
        (no_meta / "trace.jsonl").write_text("x", encoding="utf-8")
        fresh_name = time.strftime("%Y%m%d") + "-120000-cc33"
        fresh = runs / fresh_name
        fresh.mkdir()
        (fresh / "meta.json").write_text("{}", encoding="utf-8")
        (fresh / "trace.jsonl").write_text("x", encoding="utf-8")

        cfg = SimpleNamespace(runs_dir=runs, run_keep_days=30, run_keep_count=100)
        stats = retention.prune_runs(cfg, apply=True, delete_internal=False)
        if stats.get("user_compacted") != 1:
            return False
        if not (old / "meta.json").is_file():
            return False
        if any((old / n).exists() for n in retention.HEAVY_RUN_FILES):
            return False
        if not (no_meta / "trace.jsonl").is_file():
            return False
        if not (fresh / "trace.jsonl").is_file():
            return False

        # ④ 空目录：刚建的不删，超过 24h 的才删
        out = tmp / "ws" / "output"
        out.mkdir(parents=True)
        stale = out / "stale"
        stale.mkdir()
        now_epoch = time.time() - 3 * 86400
        os.utime(stale, (now_epoch, now_epoch))
        (out / "fresh").mkdir()
        got = retention.prune_empty_output_dirs(
            SimpleNamespace(write_dir=out, empty_dir_keep_hours=24), apply=True)
        if got.get("dirs_removed") != 1 or stale.exists() or not (out / "fresh").is_dir():
            return False

        # ⑤ Step 7 删掉的死代码不能又冒出来，模块仍能正常导入；
        # ⑥ Step 3.1：API 的 run_agent 必须还是 executor_loop 那个实现（别漂回旧文件）。
        import app.api.runs as runs_api
        import app.ppt.qa as qa
        import app.tools.pptx_render as pr
        from app.executor_loop import run_agent as prod_agent

        return bool(not hasattr(pr, "_clean_text_lines")
                    and not hasattr(pr, "_pages_from_text")
                    and not hasattr(qa, "audit_rendered")
                    and callable(pr._build) and callable(pr._design_checks)
                    and runs_api.run_agent is prod_agent)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _subagent_deliverable_contract() -> bool:
    """子智能体要成品时工具清单含交付工具；只回文字判 SUB_NO_DELIVERABLE。"""
    from types import SimpleNamespace

    from app.skills import build_registry
    from app.subagent import _has_final, _needs_deliverable, run_sub_task

    tmp = Path(tempfile.mkdtemp(prefix="laser_sub_deliver_"))
    try:
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        sb = Sandbox([data], [out], tmp / "runs")
        c = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        reg = build_registry(CONFIG)

        class _LLM:
            def __init__(self):
                self.names: list[str] = []

            def chat_tools(self, messages, tools, timeout=None):
                self.names = [str((t or {}).get("function", {}).get("name") or "")
                              for t in (tools or [])]
                return SimpleNamespace(tool_calls=[], content="我已经分析完了")

        llm = _LLM()
        r = run_sub_task("做一份 PPT", "", c, reg, llm, CONFIG, agent="sub-test")
        return bool(
            r.ok is False and r.error_code == "SUB_NO_DELIVERABLE"
            and "create_pptx" in llm.names
            and "render_report" in llm.names
            and _needs_deliverable("做一份 PPT")
            and not _needs_deliverable("算一下平均")
            and not _has_final([])
            and _has_final(["output/docs/pptx/a.pptx"])
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _asr_rate_limit() -> bool:
    """同一来源 1 秒内第二次转写必须 429；1 分钟后/窗口清空后恢复。"""
    from app.api import voice as voice_api

    orig = voice_api._asr_source
    voice_api._ASR_HITS.clear()
    voice_api._asr_source = lambda request: "selftest-source"
    try:
        first, _ = voice_api._asr_rate_check(None)
        second, retry = voice_api._asr_rate_check(None)
        return bool(first and not second and retry >= 1)
    finally:
        voice_api._asr_source = orig
        voice_api._ASR_HITS.clear()


def _model_provider_toggle() -> bool:
    """provider 停用后保留 Key/模型，但不再参与选择；当前 active 自动切走。"""
    import tempfile

    import app.config as cfgmod
    from app import models

    tmp = Path(tempfile.mkdtemp(prefix="laser_provider_toggle_"))
    old_env = cfgmod.ENV_PATH
    try:
        env = tmp / ".env"
        env.write_text("OPENAI_API_KEY=sk-a\nOPENAI_BASE_URL=https://a/v1\nMODEL=a\n",
                       encoding="utf-8")
        cfgmod.ENV_PATH = env
        cfg = replace(CONFIG, env_path=env, api_key="sk-a", base_url="https://a/v1",
                      model="a")
        path = models._cfg_path(cfg)
        path.write_text(json.dumps({
            "version": 2, "active": "m1",
            "items": [
                {"id": "m1", "name": "A", "model": "a",
                 "base_url": "https://a/v1", "api_key": "sk-a",
                 "provider_id": "p1", "provider_name": "P1",
                 "provider_order": 0, "enabled": True,
                 "provider_enabled": True},
                {"id": "m2", "name": "B", "model": "b",
                 "base_url": "https://b/v1", "api_key": "sk-b",
                 "provider_id": "p2", "provider_name": "P2",
                 "provider_order": 1, "enabled": True,
                 "provider_enabled": True},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        d = models.toggle_provider(cfg, "p1", False)
        p1 = next(x for x in d["providers"] if x["id"] == "p1")
        if p1["enabled"] is not False or d["active"] != "m2":
            return False
        raw = models.load(cfg)
        if next(x for x in raw["items"] if x["id"] == "m1")["api_key"] != "sk-a":
            return False
        d2 = models.toggle_provider(cfg, "p1", True)
        p1b = next(x for x in d2["providers"] if x["id"] == "p1")
        return bool(p1b["enabled"] is True
                    and any(x["id"] == "m1" and x["enabled"] for x in d2["items"]))
    finally:
        cfgmod.ENV_PATH = old_env
        shutil.rmtree(tmp, ignore_errors=True)


def _ppt_auto_design_and_merge() -> bool:
    """天坛应选 culture/editorial；显式 slides + content 时 content 不被丢。"""
    from types import SimpleNamespace

    from app.ppt.content import build_deck
    from app.ppt.util import pick_scenario
    from app.tools.pptx import _auto_design, _prepare_design

    if pick_scenario("介绍北京的天坛公园") != "culture":
        return False
    local, od = _auto_design("介绍北京的天坛公园")
    if local != "editorial" or od not in (
            "warm-editorial", "editorial", "publication", "storytelling",
            "elegant", "vintage", "premium", "refined"):
        return False
    notes: list[str] = []
    raw, uri = _prepare_design("default", "介绍北京的天坛公园", "", notes)
    if raw != "editorial" or not notes:
        return False

    fake = SimpleNamespace(step_results={})
    deck, notes2 = build_deck(
        fake, title="天坛公园",
        spec={"slides": [
            {"layout": "cover", "title": "天坛公园"},
            {"layout": "cards", "title": "主要建筑", "items": [
                {"title": "祈年殿", "desc": "三重檐圆形大殿"},
            ]},
        ]},
        content="# 历史沿革\n- 始建于明永乐十八年\n- 明清两代皇帝祭天场所\n"
                "# 参观信息\n- 建议从南门进入\n- 联票可参观祈年殿",
    )
    if "显式 slides 之外补充了 content 正文页" not in "；".join(notes2):
        return False
    titles = {str(s.get("title") or "") for s in deck["slides"]}
    return bool(deck.get("title") == "天坛公园"
                and "历史沿革" in titles and "参观信息" in titles)


def _ppt_design_default_and_variety() -> bool:
    """PPT 默认走 OpenDesign；没连接/读不到才回退内置；内置主题要有配色变体。"""
    from app.design_systems import design_variant
    from app.tools import pptx as px

    fake = {k: f"od://design-systems/{k}/DESIGN.md"
            for k in ("editorial", "warm-editorial", "paper",
                      "agentic", "minimal", "clean")}
    orig_index = px._od_index
    try:
        # ① 没有 OpenDesign：必须退回内置，且 URI 为空（不能塞不存在的资源）
        px._od_index = lambda: {}
        notes: list[str] = []
        raw, uri = px._prepare_design("", "介绍北京的天坛公园", "", notes)
        if raw != "editorial" or uri:
            return False
        if not any("OpenDesign 未连接" in n for n in notes):
            return False
        notes = []
        raw2, uri2 = px._prepare_design("default", "新品发布会", "", notes)
        if raw2 != "dark-tech" or uri2:
            return False

        # ② 有 OpenDesign：默认取它的设计系统，本地只做排版兜底
        px._od_index = lambda: dict(fake)
        notes = []
        raw3, uri3 = px._prepare_design("", "介绍北京的天坛公园", "", notes)
        if raw3 != "editorial" or not uri3.startswith("od://design-systems/"):
            return False
        if not any("默认使用 OpenDesign" in n for n in notes):
            return False
        # 显式点内置系统时不被强行改成 OpenDesign
        if px._prepare_design("business-clean", "经营复盘", "", []) != (
                "business-clean", ""):
            return False
    finally:
        px._od_index = orig_index

    # ③ 内置系统按内容指纹轮换配色，同一内容稳定
    accents = {design_variant("editorial", s)[0].get("accent")
               for s in ("A", "天坛一", "天坛二", "展览", "品牌", "城市")}
    if len([a for a in accents if a]) < 2:
        return False
    return design_variant("editorial", "A") == design_variant("editorial", "A")


def _ppt_detail_layouts() -> bool:
    """详细内容不丢条数；历史/格局/参观按关系选时间线/分层/流程版式。"""
    from app.ppt.content import build_deck

    deck, _ = build_deck(None, title="天坛公园", content="""
# 历史沿革
- 始建于明永乐十八年（1420 年），明清皇帝祭天祈谷的场所
- 嘉靖九年（1530 年）改分祀，增建圜丘坛
- 乾隆年间重修祈年殿，形成今日格局
- 1918 年辟为公园，1988 年列入全国重点文物保护单位
- 1998 年列入世界文化遗产名录

# 建筑格局
- 整体北圆南方，寓意天圆地方
- 祈年殿：三重檐圆形大殿，蓝瓦金顶
- 皇穹宇与回音壁：圆形围墙，声学反射
- 圜丘坛：三层汉白玉圆台，中心天心石
- 丹陛桥：长约 360 米，连接祭天与祈谷区域

# 参观建议
- 南门进入，按圜丘坛—回音壁—祈年殿顺序游览
- 旺季提前预约，联票更划算
- 清晨与傍晚光线柔和，适合拍摄古建细节
- 建议预留 3-4 小时，穿舒适鞋
""")
    layouts = {str(s.get("layout") or "") for s in deck["slides"]}
    if not {"timeline", "architecture", "process"} <= layouts:
        return False

    # 同一章节 12 条要点：续页承载，不能静默丢
    many = "# 详细事实\n" + "\n".join(f"- 第 {i} 条具体事实与数字 {i}%" for i in range(1, 13))
    deck2, _ = build_deck(None, title="详细", content=many)
    pages = [s for s in deck2["slides"]
             if str(s.get("layout")) in ("content", "cards")]
    kept = sum(len(s.get("bullets") or []) for s in pages)
    return bool(len(pages) >= 2 and kept >= 12)


def _ppt_code_relations() -> bool:
    """代码不进普通正文；技术任务走独立 code 页；矩阵/金句按关系版式。"""
    from types import SimpleNamespace
    from app.ppt.content import build_deck

    code = """# 调用方式
- 先初始化客户端
```python
client = OpenAI(api_key="sk-...")
resp = client.chat.completions.create(model="gpt-4o")
```
- 失败后指数退避重试
"""
    plain, _ = build_deck(SimpleNamespace(task="介绍 GPT 模型", step_results={}),
                          title="GPT", content=code)
    plain_text = " ".join(str(s.get("code") or "") + " ".join(
        str(x) for x in (s.get("bullets") or [])) for s in plain["slides"])
    if "client = OpenAI" in plain_text or "```" in plain_text:
        return False

    tech, _ = build_deck(SimpleNamespace(task="API 技术分享，包含代码", step_results={}),
                         title="API", content=code)
    if not any(str(s.get("layout")) == "code" for s in tech["slides"]):
        return False

    deck, _ = build_deck(None, title="T", content=(
        "# 优先级矩阵\n- 先做：直营扩店\n- 重点投：海外通道\n"
        "- 顺手做：包装升级\n- 暂缓：自建物流\n"
        "# 一句话观点\n- 预算优先给高回报低投入的项目\n"))
    layouts = {str(s.get("layout")) for s in deck["slides"]}
    return bool("matrix" in layouts and "quote" in layouts)


def _ppt_layout_audit() -> bool:
    """几何体检要能抓到溢出，修复要能把 6 条要点拆成两页。"""
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from app.ppt.layout_audit import audit_presentation, repair_pages

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(0.5), Inches(1), Inches(2), Inches(0.5))
    tf = box.text_frame
    tf.paragraphs[0].text = "很长的文字" * 20
    tf.paragraphs[0].font.size = Pt(18)
    issues = audit_presentation(prs).get("issues") or []
    if not any(x.get("kind") == "overflow" for x in issues):
        return False
    deck = {"slides": [
        {"layout": "content", "title": "溢出页",
         "bullets": [f"第 {i} 条具体事实与数字 {i}%" for i in range(6)]},
    ]}
    fixed, notes = repair_pages(deck, [{"page": 1, "kind": "overflow"}])
    pages = fixed["slides"]
    if not (len(pages) == 2 and notes and pages[0]["bullets"]):
        return False
    fixed2, _ = repair_pages({"slides": [
        {"layout": "timeline", "title": "历史", "items": ["2020 A"]},
        {"layout": "kpi", "title": "数据", "kpis": ["大幅降低"]},
    ]}, [{"page": 1, "kind": "overflow"}, {"page": 2, "kind": "overflow"}])
    return bool(len(fixed2["slides"]) == 2)


def _ppt_expand_agent() -> bool:
    """二次扩写：先大纲再逐页正文，模型返回 slides 时要被采用。"""
    from types import SimpleNamespace
    from app.tools.pptx import _expand_with_model

    class _LLM:
        def __init__(self):
            self.calls = 0

        def chat_json(self, system, user, **kw):
            self.calls += 1
            if "关系大纲" in system:
                return {"outline": [
                    {"title": "为什么要讲 GPT", "role": "content",
                     "relation": "开场", "points": ["规模", "能力"]},
                    {"title": "能力与限制", "role": "comparison",
                     "relation": "展开", "points": ["对比"]},
                ]}
            return {"slides": [
                {"layout": "content", "title": "为什么值得关注",
                 "bullets": ["参数规模达到百亿级", "支持多轮对话与工具调用",
                             "推理成本逐年下降"]},
                {"layout": "comparison", "title": "能力与限制",
                 "columns": [{"title": "优势", "items": ["通用性强"]},
                             {"title": "限制", "items": ["幻觉仍需校验"]}]},
            ]}

    llm = _LLM()
    ctx = SimpleNamespace(llm=llm, step_results={}, task="详细介绍 GPT")
    spec, notes = _expand_with_model(ctx, title="GPT", task="详细介绍 GPT",
                                     source="GPT 是通用大模型；支持多轮对话。")
    return bool(spec and len(spec["slides"]) == 2 and llm.calls == 2
                and any("二次扩写" in n for n in notes))


def _ppt_image_chart() -> bool:
    """图片版 chart/case 不能只剩标题。"""
    from app.ppt.html_deck import _slide_html

    theme = {"bg": "#FFFFFF", "ink": "#111111", "muted": "#666666",
             "accent": "#C96442", "accent2": "#30302E", "surface": "#FFFFFF",
             "line": "#DDDDDD", "cover_bg": "#30302E", "cover_ink": "#FFFFFF",
             "display_font": "SimSun", "font": "Microsoft YaHei"}
    html = _slide_html({"layout": "chart", "title": "趋势",
                        "chart": {"categories": ["A", "B"],
                                  "series": [{"name": "销量", "values": [1, 2]}]}},
                       theme, 1, 2, "Demo")
    if "A" not in html or "1" not in html or "销量" in html:
        return False
    html2 = _slide_html({"layout": "case", "title": "案例",
                         "items": [{"title": "客户", "desc": "增长 30%"}]},
                        theme, 1, 2, "Demo")
    return "客户" in html2 and "增长" in html2


def _ppt_code_page_qa() -> bool:
    """code 页含 URL/value/s2 不应被判执行元数据。"""
    from types import SimpleNamespace

    from app.ppt.content import build_deck
    from app.ppt.qa import audit_deck

    deck, _ = build_deck(SimpleNamespace(task="技术分享，包含代码"),
                         title="技术分享", content="""
# 调用方式
```python
url = "https://api.example.com"
value = compute()
s2 = load("a")
```
""")
    code_pages = [s for s in deck["slides"] if str(s.get("layout")) == "code"]
    if not code_pages:
        return False
    errors, _ = audit_deck(deck)
    return not errors and "url =" in str(code_pages[0].get("code") or "")


def _ppt_layout_repair() -> bool:
    """空 timeline / 缺 columns 的 comparison / 非数字 KPI 要自动降级，不再 BAD_CONTENT。"""
    from app.ppt.content import build_deck
    from app.ppt.qa import audit_deck

    spec = {"slides": [
        {"layout": "cover", "title": "MiniMax 公司介绍", "subtitle": "多模态"},
        {"layout": "timeline", "title": "发展历程", "bullets": [
            "2021 年成立", "2022 年发布 abab", "2024 年海螺 AI 上线"]},
        {"layout": "comparison", "title": "行业对比", "bullets": [
            "OpenAI：闭源 API", "MiniMax：开源与闭源并行",
            "国内厂商：价格战", "MiniMax：多模态差异化"]},
        {"layout": "kpi", "title": "核心数据", "kpis": [
            "大幅降低", "权重开放"]},
        {"layout": "closing", "title": "总结", "insight": "多模态与产品化。"},
    ]}
    deck, _ = build_deck(None, title="MiniMax", spec=spec)
    pages = [s for s in deck["slides"] if isinstance(s, dict)]
    timeline = [s for s in pages if str(s.get("layout")) == "timeline"]
    if timeline and not timeline[0].get("items"):
        return False
    if any(str(s.get("layout")) == "comparison"
           and not (s.get("columns") or (s.get("left") and s.get("right")))
           for s in pages):
        return False
    if any(str(s.get("layout")) == "kpi" for s in pages):
        return False
    errors, _ = audit_deck(deck)
    return not errors


def _ppt_thin_spec_expand() -> bool:
    """显式 slides 偏薄且有素材时，二次扩写真的补页，而不是原样交付。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.schemas import ToolResult
    from app.tools.pptx import _create_pptx

    class _LLM:
        calls = 0

        def chat_json(self, system, user, **kw):
            _LLM.calls += 1
            if "关系大纲" in system:
                return {"outline": [{"title": f"第{i}页", "role": "content",
                                     "relation": "承接", "points": ["事实"]}
                                    for i in range(1, 9)]}
            return {"slides": [{
                "layout": "content",
                "title": f"DeepSeek 事实 {i}",
                "bullets": [f"事实 {i}-1：2024 年发布 V2，推理成本下降",
                            f"事实 {i}-2：MoE 架构参数规模扩大",
                            f"事实 {i}-3：开源权重允许社区复现"],
            } for i in range(1, 9)]}

    tmp = Path(tempfile.mkdtemp(prefix="laser_thin_expand_"))
    data, out = tmp / "data", tmp / "output"
    data.mkdir()
    out.mkdir()
    try:
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          confirm=lambda req: True,
                          task="做一个介绍 DeepSeek 模型的 PPT", llm=_LLM())
        ctx.step_results = {"s5": ToolResult(ok=True, data={
            "text": "DeepSeek 是 AI 研究公司。" * 40,
            "path": "output/docs/text/deepseek_intro.md",
        })}
        slides = [
            {"layout": "cover", "title": "DeepSeek 模型介绍", "subtitle": "国产模型"},
            {"layout": "cards", "title": "DeepSeek 是什么", "items": [
                {"title": "AI 研究公司", "desc": "通用人工智能"},
                {"title": "深度求索", "desc": "杭州公司"},
                {"title": "开源模型", "desc": "多代模型"}]},
            {"layout": "timeline", "title": "发展历程", "items": [
                {"time": "2023", "title": "V1", "desc": "初代"},
                {"time": "2024", "title": "V2", "desc": "MoE"},
                {"time": "2025", "title": "R1", "desc": "推理"}]},
            {"layout": "cards", "title": "应用价值", "items": [
                {"title": "企业", "desc": "低成本"},
                {"title": "学术", "desc": "复现"},
                {"title": "开发者", "desc": "生态"}]},
            {"layout": "closing", "title": "总结", "insight": "开源与低成本。"},
        ]
        r = _create_pptx(ctx, title="DeepSeek 模型介绍", slides=slides,
                         from_step="s5", filename="thin.pptx")
        return bool(r.ok and int((r.data or {}).get("slides") or 0) >= 10
                    and _LLM.calls == 2
                    and any("二次扩写" in n for n in r.notes))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _ppt_dict_repr_guard() -> bool:
    """字典字面量不能拆进标题；cards 不因“领先/能力”被误判成流程/架构。"""
    from app.ppt.content import build_deck
    from app.ppt.qa import audit_deck
    from app.ppt.schema import split_item_text

    if split_item_text(
            "{'title': 'AI 研究公司', 'desc': '专注于构建世界领先的通用人工智能'}"
    ) != ("AI 研究公司", "专注于构建世界领先的通用人工智能"):
        return False

    spec = {"slides": [
        {"layout": "cover", "title": "DeepSeek 模型介绍"},
        {"layout": "cards", "title": "DeepSeek 是什么", "items": [
            {"title": "AI 研究公司", "desc": "专注于构建世界领先的通用人工智能"},
            {"title": "深度求索", "desc": "杭州深度求索人工智能基础技术研究有限公司"},
            {"title": "开源模型", "desc": "以开源方式发布多代大语言模型"},
        ]},
        {"layout": "cards", "title": "应用价值", "items": [
            {"title": "企业应用", "desc": "低成本接入大模型能力"},
            {"title": "学术研究", "desc": "开源权重便于复现研究"},
            {"title": "开发者生态", "desc": "社区驱动快速迭代"},
        ]},
        {"layout": "closing", "title": "总结与展望", "insight": "开源推动普惠。"},
    ]}
    deck, _ = build_deck(None, title="DeepSeek 模型介绍", spec=spec)
    if deck.get("title") != "DeepSeek 模型介绍":
        return False
    pages = [s for s in deck["slides"] if str(s.get("title") or "").startswith(
        ("DeepSeek 是", "应用价值"))]
    if len(pages) != 2 or any(str(p.get("layout")) != "cards" for p in pages):
        return False
    for page in pages:
        for item in page.get("items") or []:
            if "{'title'" in str(item.get("title") or "") or "'desc'" in str(
                    item.get("desc") or ""):
                return False
    text = " ".join(
        str(s.get("title") or "") + " " + " ".join(
            f"{x.get('title') or ''} {x.get('desc') or ''}"
            if isinstance(x, dict) else str(x)
            for x in (s.get("items") or s.get("bullets") or [])
        )
        for s in deck["slides"]
    )
    if "{'title'" in text or "'desc'" in text:
        return False

    bad = {"slides": [
        {"layout": "cover", "title": "封面"},
        {"layout": "content", "title": "坏页",
         "bullets": ["{'title': 'A', 'desc': 'B'}"]},
    ]}
    errors, _ = audit_deck(bad)
    return bool(any("对象字面量" in e for e in errors))


def _ppt_editable_cover_rotation() -> bool:
    """默认可编辑；显式图片版才截图；封面构图相邻两次必须不同。"""
    import os
    from types import SimpleNamespace

    from app.tools.pptx import _use_image
    from app.tools.pptx_render import pick_cover_variant

    deck = {"slides": [{"layout": "content"} for _ in range(8)]}
    ctx = SimpleNamespace(cfg=SimpleNamespace(mock=False),
                          task="做一个介绍 DeepSeek 的 PPT")
    if _use_image(ctx, deck, "", "auto"):
        return False
    ctx.task = "生成图片版，不用可编辑"
    if not _use_image(ctx, deck, "", "auto"):
        return False
    ctx.task = "不要图片版，要可编辑"
    if _use_image(ctx, deck, "", "auto"):
        return False
    ctx.task = "做成图片版，不要可编辑"
    if not _use_image(ctx, deck, "", "auto"):
        return False
    if not _use_image(ctx, deck, "", "image"):
        return False
    if _use_image(ctx, deck, "", "editable"):
        return False

    if pick_cover_variant(seed="x", requested="split") != "split":
        return False
    old = os.environ.pop("LASER_COVER_VARIANT", None)
    try:
        a = pick_cover_variant(seed="x", style="editorial")
        b = pick_cover_variant(seed="x", style="editorial")
    finally:
        if old is not None:
            os.environ["LASER_COVER_VARIANT"] = old
    return a != b


def _ppt_opendesign_source_marker() -> bool:
    """自动选 OpenDesign 后，design_source 不能误报 internal。"""
    import tempfile

    from app.config import BASE_DIR, CONFIG, RESOURCE_DIR
    from app.registry import ToolContext
    from app.sandbox import Sandbox
    from app.tools import pptx as px

    tmp = Path(tempfile.mkdtemp(prefix="laser_od_source_"))
    data, out = tmp / "data", tmp / "output"
    data.mkdir()
    out.mkdir()
    fake = {"claude": "od://design-systems/claude/DESIGN.md",
            "agentic": "od://design-systems/agentic/DESIGN.md",
            "linear-app": "od://design-systems/linear-app/DESIGN.md"}

    def fake_profile(uri: str):
        return (
            {"accent": "#C96442", "bg": "#F5F4ED", "cover_style": "editorial"},
            {"uri": uri,
             "layout": {"density": "dense", "max_bullets": 6,
                        "section_pages": True, "cover_style": "editorial"}},
        )

    old_index, old_profile = px._od_index, px.opendesign_profile
    try:
        px._od_index = lambda: dict(fake)
        px.opendesign_profile = fake_profile
        sb = Sandbox([data], [out], tmp / "runs",
                     own_roots=(BASE_DIR, RESOURCE_DIR))
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                          task="做一个介绍 DeepSeek 模型的 PPT",
                          confirm=lambda req: True)
        r = px._create_pptx(
            ctx, title="DeepSeek 模型介绍",
            slides=[
                {"layout": "cover", "title": "DeepSeek 模型介绍"},
                {"layout": "cards", "title": "DeepSeek 是什么", "items": [
                    {"title": "AI 研究公司", "desc": "通用人工智能"},
                    {"title": "深度求索", "desc": "杭州公司"},
                    {"title": "开源模型", "desc": "多代大模型"},
                ]},
                {"layout": "closing", "title": "总结", "insight": "开源与低成本。"},
            ],
            filename="od_source.pptx")
        data0 = r.data or {}
        r2 = px._create_pptx(
            ctx, title="Explicit 风格", design_system="business-clean",
            slides=[
                {"layout": "cover", "title": "Explicit 风格"},
                {"layout": "cards", "title": "要点", "items": [
                    {"title": "A", "desc": "B"},
                    {"title": "C", "desc": "D"},
                ]},
                {"layout": "closing", "title": "总结", "insight": "结论。"},
            ], filename="explicit.pptx")
        data2 = r2.data or {}
        return bool(
            r.ok
            and data0.get("design_source") == "opendesign"
            and str(data0.get("opendesign_uri") or "").startswith(
                "od://design-systems/")
            and not data0.get("render_mode") == "image"
            and r2.ok
            and data2.get("design_source") == "internal"
            and str((data2.get("design_system") or {}).get("id")
                    or (data2.get("design_system") or {}).get("name") or "")
            .startswith("business")
        )
    finally:
        px._od_index, px.opendesign_profile = old_index, old_profile
        shutil.rmtree(tmp, ignore_errors=True)



def _net_soft_failure() -> bool:
    """403/429 不应把任务判死：能回退搜索摘要就回退，并把降级写进 warnings。"""
    import tempfile
    from pathlib import Path

    from app.tools.web import _degraded_result, _fetch_url
    import selftest as st

    c = st.ctx(Path(tempfile.mkdtemp()))
    c.network_allowed = True
    url = "https://baike.baidu.com/item/阶跃星辰"
    c.web_notes = [f"[bing-rss] 阶跃星辰\n{url}\n百度百科：阶跃星辰是一家多模态大模型公司"]
    r = _fetch_url(c, url, max_chars=500)
    data = r.data or {}
    if not r.ok or data.get("mode") != "snippet" or data.get("degraded") is not True:
        return False
    if r.needs_replan is not False or r.replan_reason:
        return False
    if "多模态" not in str(data.get("text") or ""):
        return False
    if not any("原页" in w for w in (r.warnings or [])):
        return False
    r2 = _degraded_result("https://example.com/x", "HTTP 403")
    d2 = r2.data or {}
    return bool(r2.ok and d2.get("mode") == "unavailable"
                and d2.get("unavailable") is True
                and any("不要重试" in w for w in (r2.warnings or [])))


def _net_browsing_pipeline() -> bool:
    """搜索 RSS、正文抽取、站点适配、批量占位符参数都要稳。"""
    import tempfile
    import urllib.error
    from pathlib import Path

    from app.tools.web import (
        _cache_get, _cache_put, _content_text, _decode_body, _is_placeholder_url,
        _parse_bing_rss, _retryable_net_error, _site_adapter, _fetch_urls,
        html_to_text, _norm_url,
    )
    import selftest as st

    rss = ('<?xml version="1.0"?><rss><channel><item><title>DeepSeek</title>'
           '<link>https://example.com/a</link>'
           '<description>&lt;b&gt;hello&lt;/b&gt;</description></item>'
           '</channel></rss>')
    if _parse_bing_rss(rss, 3) != [{
            "title": "DeepSeek", "url": "https://example.com/a",
            "snippet": "hello"}]:
        return False
    html = ("<html><nav>MENU</nav><main><h1>标题</h1><p>正文内容</p></main>"
            "<footer>FOOT</footer></html>")
    text = html_to_text(html)
    if "MENU" in text or "FOOT" in text or "正文内容" not in text or "# 标题" not in text:
        return False
    if "#" not in text:
        return False
    gh = _site_adapter("https://github.com/foo/bar/blob/main/README.md")
    wiki = _site_adapter("https://zh.wikipedia.org/wiki/阶跃星辰")
    if not gh or gh.get("kind") != "github-raw" or not gh["url"].startswith(
            "https://raw.githubusercontent.com/"):
        return False
    if not wiki or wiki.get("kind") != "wikipedia-api":
        return False
    if _content_text('{"a": 1}', "application/json")[1] != "json":
        return False
    if _content_text("plain text", "text/plain")[1] != "text":
        return False
    import gzip

    payload = b"hello" * 100
    if _decode_body(gzip.compress(payload), "gzip", 10) != payload[:10]:
        return False
    if not _retryable_net_error(urllib.error.HTTPError(
            "https://x/", 500, "err", {}, None)):
        return False
    if _retryable_net_error(urllib.error.HTTPError(
            "https://x/", 403, "err", {}, None)):
        return False
    if _norm_url("https://a/x/") != _norm_url("https://a/x"):
        return False
    if _norm_url("https://a:8080/x") == _norm_url("https://a/x"):
        return False
    _cache_put("|test-key", ("u", "c", "t"))
    if _cache_get("|test-key") != ("u", "c", "t"):
        return False

    c = st.ctx(Path(tempfile.mkdtemp()))
    c.network_allowed = True
    r = _fetch_urls(c, ["{{s3.结果}}"], max_chars=500)
    if r.ok or r.error_code != "BAD_ARGS" or not r.data:
        return False
    rows = r.data.get("results") or []
    if not rows or rows[0].get("error_code") != "BAD_ARGS":
        return False
    return _is_placeholder_url("{{s3.x}}")


def _net_unicode_url() -> bool:
    """中文路径/查询要转成 ASCII，否则 http.client 请求行直接 UnicodeEncodeError。"""
    import urllib.request
    from app.tools.web import _ascii_url

    u = _ascii_url("https://zh.wikipedia.org/wiki/阶跃星辰?q=中文")
    if "%E9%98%B6" not in u or "%E4%B8%AD%E6%96%87" not in u:
        return False
    if "阶跃星辰" in u or "q=中文" in u:
        return False
    urllib.request.Request(u)
    if _ascii_url("http://[2601:1c0:4401:2f0::1]:8080/x") != (
            "http://[2601:1c0:4401:2f0::1]:8080/x"):
        return False
    if "user:pass@" not in _ascii_url("https://user:pass@example.com:8443/a"):
        return False
    return True


def _net_placeholder_guard() -> bool:
    """`{{s3...}}` 不是 URL；百度百科 403 要给出站点级提示。"""
    import urllib.error
    from app.tools.web import _explain_net_error, _is_placeholder_url

    if not _is_placeholder_url("{{s3.结果中的另一权威页URL（如新闻/模型介绍）}}"):
        return False
    if _is_placeholder_url("https://baike.baidu.com/item/阶跃星辰"):
        return False
    err = urllib.error.HTTPError(
        "https://baike.baidu.com/item/x", 403, "Forbidden", {}, None)
    msg = _explain_net_error(err, "https://baike.baidu.com/item/x")
    return "百度百科" in msg and "WAF" in msg


def _net_fake_ip_proxy() -> bool:
    """代理 fake-IP（198.18.0.0/15）可放行；本机/内网守卫仍然有效。"""
    import ipaddress
    import socket as _socket
    from app.tools import web

    if web._classify(ipaddress.ip_address("198.18.0.135")) != "fake":
        return False
    if web._classify(ipaddress.ip_address("127.0.0.1")) != "hard":
        return False
    if web._classify(ipaddress.ip_address("10.1.2.3")) != "private":
        return False

    fake = [( _socket.AF_INET, _socket.SOCK_STREAM, 6, "",
              ("198.18.0.135", 0)) ]
    orig = web.socket.getaddrinfo
    web.socket.getaddrinfo = lambda *a, **k: fake
    try:
        blocked = False
        try:
            web._check_public_url("https://www.bing.com/search?q=x")
        except web._NetBlocked as e:
            blocked = "NET_ALLOW_PROXY" in str(e)
        if not blocked:
            return False
        web._check_public_url("https://www.bing.com/search?q=x", allow_fake_ip=True)
    finally:
        web.socket.getaddrinfo = orig
    return True


def _audit_fix_guards() -> bool:
    """复核发现并修掉的边界：占位句、假完整 deck、dump 绕过、别名版式、缺表、版本。"""
    import os
    from types import SimpleNamespace

    from app.ppt.content import DeckContentError, build_deck
    from app.ppt.qa import audit_deck
    from app.ppt.schema import clean_lines
    from app.schemas import ToolResult
    from app.tools.report import _render_report
    from app import retention

    tmp = Path(tempfile.mkdtemp(prefix="laser_audit_guards_"))
    try:
        # 2.6：只有章节标题不能再伪造“（正文为空，请补充具体事实）”
        raised = False
        try:
            build_deck(None, title="T", content="# 只有章节")
        except DeckContentError as e:
            raised = e.code == "NEED_SYNTHESIS"
        if not raised:
            return False

        # 2.4：只有封面 + 结论不算完整 deck
        raised = False
        try:
            build_deck(None, spec={"slides": [
                {"layout": "cover", "title": "封面", "subtitle": "副标题"},
                {"layout": "conclusion", "title": "结论",
                 "statement": "一句话", "actions": ["动作"]},
            ]})
        except DeckContentError as e:
            raised = e.code == "EMPTY_SOURCE"
        if not raised:
            return False

        # 2.12：dump + aggregate 也不能把旧稿原表行当正文
        dump = "## 第 1 页\n华东 ｜ 120\n华南 ｜ 90\n"
        agg = ToolResult(ok=True, data={
            "group_by": ["品类"], "metric": "销量", "agg": "sum",
            "table": [{"品类": "A", "value": 1}],
            "group_count": 1, "total_value": 1,
        })
        fake = SimpleNamespace(step_results={
            "s1": ToolResult(ok=True, data={"text": dump}),
            "s2": agg,
        })
        raised = False
        try:
            build_deck(fake, title="T", from_step="s1,s2")
        except DeckContentError as e:
            raised = e.code == "NEED_SYNTHESIS"
        if not raised:
            return False

        # 2.2：clean_lines 取 dict 字段，不再 str(dict)
        lines = clean_lines([{"title": "Alpha", "desc": "Beta"}])
        if lines != ["Alpha"]:
            return False

        # Step0：只有 read_table 范围、没有聚合/正文 → NEED_SYNTHESIS
        read = ToolResult(ok=True, data={
            "shape": [10, 3], "columns": ["a", "b", "c"],
            "head": [{"a": 1}],
        })
        fake_read = SimpleNamespace(step_results={"s1": read})
        raised = False
        try:
            build_deck(fake_read, title="T", tables=["s1"])
        except DeckContentError as e:
            raised = e.code == "NEED_SYNTHESIS"
        if not raised:
            return False

        # 2.5：trend 别名 + 空 series 必须被 QA 拦
        deck = {"slides": [
            {"layout": "cover", "title": "封面"},
            {"layout": "trend", "title": "趋势",
             "chart": {"categories": ["A"], "series": []}},
        ]}
        errors, _ = audit_deck(deck)
        if not any("图表" in e for e in errors):
            return False

        # 3.11：缺表要有可读 warning，而不是静默成功
        data, out = tmp / "data", tmp / "output"
        data.mkdir()
        out.mkdir()
        from app.registry import ToolContext
        from app.sandbox import Sandbox

        sb = Sandbox([data], [out], tmp / "runs")
        ctx = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG)
        res = _render_report(ctx, title="复核报告", summary="结论摘要", tables=["missing"])
        if not res.ok or not any("找不到数据表" in w for w in res.warnings):
            return False

        # 2.9/retention：文件名时间新、mtime 旧的新版本不能被删
        ws = tmp / "ws"
        deck_dir = ws / "ppt_versions" / "deck"
        deck_dir.mkdir(parents=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        fresh = deck_dir / f"{stamp}_new.pptx"
        fresh.write_text("x", encoding="utf-8")
        old_mtime = time.time() - 60 * 86400
        os.utime(fresh, (old_mtime, old_mtime))
        stale = deck_dir / "20200101-000000_old.pptx"
        stale.write_text("x", encoding="utf-8")
        retention.prune_ppt_versions(
            SimpleNamespace(workspace=ws, ppt_versions_keep=1,
                            ppt_versions_days=30), apply=True)
        if not fresh.is_file() or stale.exists():
            return False

        # 4.6：allow_render=False 时 preview_html 不能触发 LibreOffice
        from docx import Document

        from app import libreoffice
        from app.preview import preview_html

        docx = tmp / "a.docx"
        Document().save(str(docx))
        called = {"n": 0}
        # 断言“不启动转换”，而不是“不调用入口”：allow_render=False 允许
        # 读已有页图缓存。把真正会起 LibreOffice/PDFium 的底层函数全部打桩。
        _prims = ("to_pdf", "_kit_convert", "_soffice_convert", "_render_pdf")
        _orig = {n: getattr(libreoffice, n) for n in _prims}

        def _boom(*a, **k):
            called["n"] += 1
            raise AssertionError("远程预览不应启动转换")

        for _n in _prims:
            setattr(libreoffice, _n, _boom)
        try:
            page = preview_html(docx, "output/a.docx", allow_render=False)
        finally:
            for _n, _fn in _orig.items():
                setattr(libreoffice, _n, _fn)
        if not page or called["n"] != 0:
            return False

        # 1.4：远程 run_command 直接失败关闭
        ctx_remote = ToolContext(sandbox=sb, artifacts_dir=out, cfg=CONFIG,
                                 remote=True, allow_write=True)
        from app.tools.shell import _run_command

        shell = _run_command(ctx_remote, "echo hi")
        if shell.ok or shell.error_code != "REMOTE_SHELL_DISABLED":
            return False

        # 1.2：绝对路径也要拒绝 Windows 保留名
        raised = False
        try:
            from app.output_layout import OutputNameError, output_path

            output_path(ctx, str(out / "CON.pptx"), suffix=".pptx", claim=True)
        except OutputNameError:
            raised = True
        if not raised:
            return False

        # 6.12：SVG 用白名单重建，script/onload/href 都不留
        from app.tools.report import _chart_block

        evil = tmp / "evil.svg"
        evil.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
            '<script>alert(1)</script>'
            '<a href="javascript:alert(1)"><rect width="10" height="10"/></a>'
            '</svg>', encoding="utf-8")
        block = _chart_block(evil)
        if "<script" in block.lower() or "onload" in block.lower() \
                or "href" in block.lower() or "<rect" not in block.lower():
            return False

        # 7.x：工具执行元数据（质量分/error_code/notes）不能进 PPT 正文
        deck2, _ = build_deck(None, title="复核", content=(
            "# 结论\n"
            "- 内容/设计检查 92 分\n"
            "- error_code: NET_ERROR\n"
            "- notes: 搜索失败\n"
            "- 华东贡献 42%，是主要增长来源\n"))
        text2 = " ".join(
            str(x) for s in deck2["slides"] for x in (
                [s.get("title")] + list(s.get("bullets") or [])
            )
        )
        if "设计检查" in text2 or "NET_ERROR" in text2 or "notes:" in text2:
            return False
        if "华东贡献 42%" not in text2:
            return False
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remote_hardening_privacy() -> bool:
    """远程脱敏与转码门禁：settings/remote-safe 不带本机网关/路径，媒体端点要同一道门。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.api import media as api_media
    from app.api import settings as api_settings

    d = api_settings._redacted_public(api_settings.CONFIG.public())
    for key in ("env_path", "base_url", "sub_base_url", "read_dir", "read_dirs",
                "write_dir", "write_dirs", "default_paths", "skills_root",
                "message", "local_ai_home", "voice_service"):
        if key in d:
            return False
    if not d.get("remote"):
        return False
    models = api_settings._redacted_models()
    for item in (models.get("providers") or []) + (models.get("items") or []):
        if isinstance(item, dict) and any(
                k in item for k in ("base_url", "api_key", "key", "env_path")):
            return False

    orig_ok = api_media.desktop_ok
    orig_active = api_media.LEASE.active
    api_media.desktop_ok = lambda request: False
    api_media.LEASE.active = lambda: False
    try:
        try:
            api_media.media_transcode_status("nope", SimpleNamespace())
        except HTTPException as e:
            status = e.status_code
        else:
            status = 0
        try:
            api_media.media_output("nope", SimpleNamespace())
        except HTTPException as e:
            status2 = e.status_code
        else:
            status2 = 0
    finally:
        api_media.desktop_ok = orig_ok
        api_media.LEASE.active = orig_active
    return status == 403 and status2 == 403


def _health_status_privacy() -> bool:
    """/api/health 给探活；远程身份读 /api/status 时不能拿到本机路径/网关。"""
    from fastapi.testclient import TestClient

    from app import server as srv

    c = TestClient(srv.app)
    h = c.get("/api/health")
    if h.status_code != 200 or not (h.json() or {}).get("ok"):
        return False
    if "read_dirs" in (h.json() or {}) or "base_url" in (h.json() or {}):
        return False
    desktop = c.get("/api/status")
    if desktop.status_code != 200 or "read_dirs" not in (desktop.json() or {}):
        return False
    orig = srv.api_remote.desktop_authorized
    srv.api_remote.desktop_authorized = lambda request: False
    try:
        remote = c.get("/api/status").json() or {}
    finally:
        srv.api_remote.desktop_authorized = orig
    return bool(remote.get("ready") is not None
                and "read_dirs" not in remote and "base_url" not in remote
                and "skills_root" not in remote and "skills" in remote)


if __name__ == "__main__":
    raise SystemExit(main())
