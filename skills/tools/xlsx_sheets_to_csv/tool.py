def run(args, ctx):
    import csv
    import openpyxl
    import re

    path = ctx.sandbox.resolve(str(args["path"]), must_exist=True)
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return {"ok": False, "summary": "只支持 .xlsx/.xlsm（.xls 请先在 Excel 里另存）"}
    prefix = str(args.get("prefix") or path.stem)
    prefix = re.sub(r"[\\/:*?\"<>|]", "_", prefix)

    wb = openpyxl.load_workbook(str(path), data_only=True)
    made = []
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(v is not None and str(v).strip() for v in r)]
        if not rows:
            continue
        title = re.sub(r"[\\/:*?\"<>|]", "_", str(ws.title))
        out = ctx.out_path("%s_%s.csv" % (prefix, title))
        with open(str(out), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            for r in rows:
                w.writerow(["" if v is None else v for v in r])
        made.append(ctx.sandbox.rel(out))
    if not made:
        return {"ok": False, "summary": "所有工作表都是空的，没有可导出的内容"}
    return {"ok": True,
            "summary": "导出 %d 个 CSV：%s" % (len(made), "、".join(m.split("/")[-1] for m in made)),
            "artifacts": made}
