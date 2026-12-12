# -*- coding: utf-8 -*-
"""交付验收：**产物到底有没有、是不是空的、报告里有没有图**。
## 为什么在 `sanity.py` 之外再加一层

`sanity.py` 管的是"数算得对不对"（分组合计能不能加回源表、换个维度总数一不一样），
它只看 `aggregate` 的 DataFrame。但真实故障里更常见的是这几类，它一个都盖不住：

- `render_report` 报了成功，产物其实只有几百字节（模板空壳）；
- 用户要"带图的报告"，图生成了却没嵌进去（`charts` 传错 id 时是**静默跳过**的）；
- `export_table` 写了个空表（0 行）；
- `aggregate` 跑完 `frame` 是空的，摘要里却写着"已汇总"。

这些都不是"模型自评"能发现的（它只看到工具返回 ok=True）。所以这里全部用
**确定性判据**：文件存在性、字节数、行数、HTML 里有没有 `<svg`/`<img>`。

## 和 sanity 的关系

两者形状一致（`{ok, checks:[{name,status,detail}], text}`），收尾时**合并成一次
`sanity` 事件**发出去 —— 前端只有一块"自检"卡片，分两次发会互相覆盖。

## 边界

- 只对"计划里真的出现了的步骤"判，不猜用户想要什么；
- 拿不到文件（被删/越界）时只说"找不到"，不判任务失败 —— 验收是提醒，不是拦路虎；
- 任何异常都吞掉，绝不能让一轮跑完的任务因为验收而变 error。
"""
from __future__ import annotations

import zipfile

# 报告小于这个字节数就基本可以断定是空壳（正常带样式的报告至少几 KB）
MIN_REPORT_BYTES = 2048
# 图/表文件的最小体积：SVG 空图也有几百字节，小于这个数基本是坏的
MIN_CHART_BYTES = 200
# 检查"报告里有没有图"时最多读这么多字节（再大就不读了，只说"未检查"）
SCAN_LIMIT = 2 * 1024 * 1024


def _files(executor, step_id: str) -> list[tuple[str, object]]:
    """某一步产出的文件（虚拟路径, 真实 Path）。拿不到真实路径的直接跳过。"""
    out: list[tuple[str, object]] = []
    for a in getattr(getattr(executor, "session", None), "artifacts", []) or []:
        if not isinstance(a, dict):      # 清单里混进坏条目不该让验收整体挂掉
            continue
        if str(a.get("step") or "") != str(step_id):
            continue
        vpath = str(a.get("path") or "")
        if not vpath:
            continue
        try:
            p = executor.sandbox.real(vpath)
        except Exception:  # noqa: BLE001
            continue
        out.append((vpath, p))
    return out


def _size(p) -> int:
    try:
        return int(p.stat().st_size) if p.is_file() else -1
    except OSError:
        return -1


def _office_ok(p, suffix: str) -> bool:
    """docx/pptx/xlsx 是 ZIP；能被打开且含 [Content_Types].xml 才算没有损坏。"""
    if suffix in (".doc", ".xls", ".ppt"):
        return True          # 旧 OLE 格式不做结构校验，避免误杀正常文件
    try:
        with zipfile.ZipFile(p) as z:
            names = set(z.namelist())
            if "[Content_Types].xml" not in names:
                return False
            return z.testzip() is None
    except (OSError, zipfile.BadZipFile):
        return False


def _pdf_ok(p) -> bool:
    """PDF 至少要有魔数头；0 字节/被截断的写入要判 warn，而不是“验收通过”。"""
    try:
        with open(p, "rb") as f:
            head = f.read(1024)
    except OSError:
        return False
    return b"%PDF-" in head


def _read_text(p, limit: int = SCAN_LIMIT) -> str:
    try:
        with open(p, "rb") as f:
            raw = f.read(limit)
        return raw.decode("utf-8", "ignore")
    except OSError:
        return ""


def check(executor) -> dict:
    """跑一遍验收。返回与 `sanity.check()` 同构的字典。"""
    checks: list[dict] = []
    steps = getattr(executor, "steps", None) or []
    results = getattr(getattr(executor, "ctx", None), "step_results", {}) or {}
    chart_steps = [s for s in steps if getattr(s, "tool", "") == "make_chart"
                   and getattr(s, "status", "") == "done"]

    for st in steps:
        if getattr(st, "status", "") != "done":
            continue
        tool = str(getattr(st, "tool", "") or "")
        res = results.get(st.id)
        files = _files(executor, st.id)

        if tool == "render_report":
            if not files:
                checks.append({"name": "报告产物", "status": "warn",
                               "detail": f"{st.id} 报告步骤成功了，但没有找到产物文件"})
                continue
            vpath, p = files[0]
            size = _size(p)
            suffix = p.suffix.lower()
            if suffix == ".pdf" and size > 0 and not _pdf_ok(p):
                checks.append({"name": "报告产物", "status": "warn",
                               "detail": f"{st.id} 的 PDF {vpath} 不是有效 PDF（可能被截断）"})
                continue
            if size < 0:
                checks.append({"name": "报告产物", "status": "warn",
                               "detail": f"{st.id} 的报告 {vpath} 打不开（可能已被移走）"})
                continue
            if size < MIN_REPORT_BYTES:
                checks.append({"name": "报告产物", "status": "warn",
                               "detail": f"报告只有 {size} 字节，很可能是空壳"
                                         f"（正常至少 {MIN_REPORT_BYTES} 字节）"})
            else:
                checks.append({"name": "报告产物", "status": "ok",
                               "detail": f"报告 {size / 1024:.1f} KB"})
            args = getattr(st, "args", None) or {}
            wanted_charts = args.get("charts") if isinstance(args, dict) else None
            want_chart = bool(wanted_charts) if wanted_charts is not None else bool(chart_steps)
            wanted_tables = args.get("tables") if isinstance(args, dict) else None
            html = ""
            if want_chart or wanted_tables:
                html = _read_text(p)
            if want_chart:
                if not html:
                    checks.append({"name": "报告配图", "status": "info",
                                   "detail": "报告太大或读不出来，没检查里面有没有图"})
                elif "<svg" in html or "<img" in html:
                    checks.append({"name": "报告配图", "status": "ok",
                                   "detail": "报告里嵌了图"})
                else:
                    n = len(wanted_charts or chart_steps)
                    checks.append({"name": "报告配图", "status": "warn",
                                   "detail": f"这轮画了 {n} 张图，"
                                             "但报告里没有任何图（charts 可能传错了步骤 id）"})
            if wanted_tables:
                if not html:
                    checks.append({"name": "报告表格", "status": "info",
                                   "detail": "报告太大或读不出来，没检查里面有没有表"})
                elif "<table" in html.lower():
                    checks.append({"name": "报告表格", "status": "ok",
                                   "detail": f"报告里嵌了 {len(wanted_tables)} 张表"})
                else:
                    checks.append({"name": "报告表格", "status": "warn",
                                   "detail": "报告里没有任何表（tables 可能传错了步骤 id）"})

        elif tool in ("export_document", "create_pptx", "edit_pptx"):
            if not files:
                checks.append({"name": "文档产物", "status": "warn",
                               "detail": f"{st.id} 成功了，但没有找到产物文件"})
                continue
            bad = []
            total = 0
            for vpath, p in files:
                size = _size(p)
                total += max(0, size)
                if size <= 0:
                    bad.append(f"{vpath} 是空文件或已被移走")
                elif p.suffix.lower() in (".docx", ".pptx", ".xlsx") \
                        and not _office_ok(p, p.suffix.lower()):
                    bad.append(f"{vpath} 不是可打开的 Office 文件（可能损坏）")
                elif p.suffix.lower() == ".pdf" and not _pdf_ok(p):
                    bad.append(f"{vpath} 不是有效 PDF（可能被截断）")
            if bad:
                checks.append({"name": "文档产物", "status": "warn",
                               "detail": "；".join(bad[:3])})
            else:
                checks.append({"name": "文档产物", "status": "ok",
                               "detail": f"{len(files)} 个文件（{total / 1024:.1f} KB）"})

        elif tool == "export_table":
            if not files:
                checks.append({"name": "表格产物", "status": "warn",
                               "detail": f"{st.id} 导出步骤成功了，但没有找到文件"})
                continue
            vpath, p = files[0]
            size = _size(p)
            if size < 0:
                checks.append({"name": "表格产物", "status": "warn",
                               "detail": f"{st.id} 的表格 {vpath} 打不开（可能已被移走）"})
                continue
            if size == 0:
                checks.append({"name": "表格产物", "status": "warn",
                               "detail": f"{st.id} 导出的表格是空文件（0 字节）"})
                continue
            # 工具自己报了行数就以它为准：xlsx 是压缩包，0 行的表也有几 KB，
            # 光看文件大小拦不住"只有表头没有数据"。
            data = getattr(res, "data", None)
            declared = data.get("rows") if isinstance(data, dict) else None
            suffix = str(vpath).lower()
            if isinstance(declared, int) and declared <= 0:
                checks.append({"name": "表格产物", "status": "warn",
                               "detail": f"{st.id} 导出成功，但数据是 0 行"})
                continue
            # 结构校验放在 0 行之后、行数格式化之前：xlsx 是 ZIP，损坏时仍可能
            # 有几 KB / 有行数；以前放在 elif 链尾永远走不到。
            if suffix.endswith((".xlsx", ".xlsm")) and not _office_ok(p, ".xlsx"):
                checks.append({"name": "表格产物", "status": "warn",
                               "detail": f"{vpath} 不是可打开的 xlsx（可能损坏）"})
                continue
            rows = ""
            if isinstance(declared, int):
                rows = f"，{declared} 行"
            elif suffix.endswith(".csv"):
                text = _read_text(p)
                body = text.count("\n")
                if body < 2:
                    checks.append({"name": "表格产物", "status": "warn",
                                   "detail": "导出的 csv 只有表头或完全为空"})
                    continue
                rows = f"，约 {body} 行"
            checks.append({"name": "表格产物", "status": "ok",
                           "detail": f"{vpath}（{size / 1024:.1f} KB{rows}）"})

        elif tool == "make_chart":
            if not files:
                checks.append({"name": "图表产物", "status": "warn",
                               "detail": f"{st.id} 画图成功了，但没有找到图片文件"})
                continue
            vpath, p = files[0]
            size = _size(p)
            if size <= 0:
                # 之前这里只判了 "0 <= size < 阈值"，文件被移走（size = -1）会掉进
                # else 分支当成"通过" —— 缺文件反而报 ok，是真正的假阳性。
                checks.append({"name": "图表产物", "status": "warn",
                               "detail": f"{vpath} 打不开或已被移走"})
            elif size < MIN_CHART_BYTES:
                checks.append({"name": "图表产物", "status": "warn",
                               "detail": f"图片只有 {size} 字节，可能是空图"})
            else:
                checks.append({"name": "图表产物", "status": "ok",
                               "detail": f"{vpath}（{size / 1024:.1f} KB）"})

        elif tool in ("aggregate", "contrast"):
            table = None
            data = getattr(res, "data", None)
            if isinstance(data, dict):
                # `rows` 可能是整数（aggregate/contrast 都带行数），不能拿它当表；
                # 只有 table / methods 这类真正的集合才参与下面的 len() 判断。
                for key in ("table", "methods"):
                    candidate = data.get(key)
                    if isinstance(candidate, (list, tuple, dict)):
                        table = candidate
                        break
            frame = getattr(res, "frame", None)
            n = -1
            try:
                n = len(frame) if frame is not None else -1
            except Exception:  # noqa: BLE001
                n = -1
            if n == 0 or (n < 0 and table is not None and len(table) == 0):
                checks.append({"name": "汇总结果", "status": "warn",
                               "detail": f"{st.id}（{tool}）算出来的结果表是空的"})
            elif n > 0 or table:
                checks.append({"name": "汇总结果", "status": "ok",
                               "detail": f"{st.id}（{tool}）有结果"})

    ok = not any(c["status"] == "warn" for c in checks)
    n_ok = sum(1 for c in checks if c["status"] == "ok")
    n_warn = sum(1 for c in checks if c["status"] == "warn")
    if not checks:
        text = ""
    elif ok:
        text = f"验收通过（{n_ok} 项）" if n_ok else ""
    else:
        text = f"验收 {n_warn} 项存疑" + (f"，{n_ok} 项通过" if n_ok else "")
    return {"ok": ok, "checks": checks, "text": text}
