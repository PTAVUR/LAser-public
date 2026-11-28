"""知识库检索（RAG）的自测用例。

    python scripts/test_kb.py

不调大模型，只验检索层：切块是否合理、两路召回是否都能命中、结果排序对不对。
检索是 RAG 里唯一能被确定性验证的部分 —— 生成那一段只能看人工抽检。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CONFIG  # noqa: E402
from app.registry import ToolContext  # noqa: E402
from app.sandbox import Sandbox  # noqa: E402
from app.skills import activate  # noqa: E402

SANDBOX = Sandbox(CONFIG.read_dirs, CONFIG.write_dirs, CONFIG.runs_dir)
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ok]   {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    print("== 载入 kb 技能 ==")
    skills = activate(CONFIG, ["kb"])
    kb = next((s for s in skills if s.id == "kb"), None)
    check("技能被发现", kb is not None)
    if kb is None:
        return 1
    check("技能可用", kb.available, kb.reason)
    check("导出了工具", set(kb.tools) == {"kb_index", "kb_search"}, str(kb.tools))
    check("提示词已加载", bool(kb.prompt), f"{len(kb.prompt)} 字")

    from app.skills import tool_module
    mod = tool_module("kb", "knowledge")
    check("模块可取到", mod is not None)
    if mod is None:
        return 1

    ctx = ToolContext(sandbox=SANDBOX, artifacts_dir=ROOT / "workspace" / "output",
                      run_id="kb_selftest", cfg=CONFIG)

    print("\n== 建索引 ==")
    t0 = time.perf_counter()
    r = mod._kb_index(ctx)
    cost = (time.perf_counter() - t0) * 1000
    print(r.summary)
    check("索引成功", r.ok, r.error or "")
    docs = (r.data or {}).get("docs") or {}
    check("扫到 3 篇文档", len(docs) == 3, str(list(docs)))
    chunks = (r.data or {}).get("chunks") or 0
    chars = (r.data or {}).get("chars") or 0
    check("块数在合理区间（8~60）", 8 <= chunks <= 60, f"{chunks} 块")
    avg = chars / chunks if chunks else 0
    check("平均块长 ≥ 100 字（不至于碎成一句一块）", avg >= 100, f"{avg:.0f} 字/块")
    check("首次建索引 < 3000ms", cost < 3000, f"{cost:.0f}ms")

    print("\n== 缓存命中 ==")
    t0 = time.perf_counter()
    mod._kb_index(ctx)
    cost2 = (time.perf_counter() - t0) * 1000
    check("二次取索引 < 50ms（走缓存）", cost2 < 50, f"{cost2:.0f}ms")

    # (问句, 期望命中的文档片段, 期望在正文里出现的关键词)
    cases = [
        ("出差住宿每晚上限多少钱", "差旅", "600"),
        ("一线城市住宿标准是多少", "差旅", "600"),
        ("屏幕保修多久", "售后", "18"),
        ("电池保修期多长", "售后", "12"),
        ("已激活的手机能七天无理由退货吗", "售后", "未激活"),
        ("报销单最晚什么时候交", "差旅", "15"),
        ("公司数据分几个级别", "数据安全", "L4"),
        ("绝密数据能不能导出", "数据安全", "禁止导出"),
        ("出差补贴一天多少钱", "差旅", "100"),
        ("星享延保多少钱", "售后", "8%"),
    ]
    print("\n== 检索命中（10 条） ==")
    both_hit = 0
    for q, want_doc, want_word in cases:
        hits = mod.search(mod.load(SANDBOX.resolve("data/kb")), q, 3)
        top = hits[0] if hits else None
        ok = bool(top) and want_doc in top["doc"] and want_word in top["text"]
        if ok:
            both_hit += 1 if top["both"] else 0
            check(q, True, f"{top['doc']} › {top['heading']}（RRF {top['score']:.3f}）")
        else:
            got = f"{top['doc']} › {top['heading']}" if top else "无结果"
            check(q, False, f"期望 {want_doc}/{want_word}，实得 {got}")

    print("\n== 双路召回 ==")
    check("至少 8 条 top1 由两路共同命中", both_hit >= 8, f"{both_hit}/10")

    print("\n== 反例与边界 ==")
    r = mod._kb_search(ctx, "今天天气怎么样")
    check("无关问题不硬给答案", (not r.ok) or bool(r.warnings),
          r.error or (r.warnings[0] if r.warnings else "无误判"))

    r = mod._kb_search(ctx, "")
    check("空查询被拒", not r.ok and r.error_code == "BAD_ARGS", str(r.error_code))

    r = mod._kb_search(ctx, "保修", doc="售后")
    check("doc 过滤生效", r.ok and all("售后" in h["doc"] for h in r.data["hits"]),
          f"{len(r.data['hits'])} 段")

    r = mod._kb_search(ctx, "保修", doc="根本不存在的文档名")
    check("doc 过滤无命中时报错", not r.ok, str(r.error_code))

    r = mod._kb_index(ctx, path="data/没有这个目录")
    check("目录不存在时报 NOT_FOUND", not r.ok and r.error_code == "NOT_FOUND",
          str(r.error_code))

    print("\n== 结果给模型看的形态 ==")
    r = mod._kb_search(ctx, "出差住宿标准", top_k=2)
    check("证据带「资料N」编号", r.data["evidence"].startswith("资料1｜"))
    check("摘要说明来源", "检出" in r.summary, r.summary[:60])
    check("块正文不超过 700 字", all(len(h["text"]) <= 700 for h in r.data["hits"]),
          str([len(h["text"]) for h in r.data["hits"]]))

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
