def run(args, ctx):
    from docx import Document
    import openpyxl

    path = ctx.sandbox.resolve(str(args["path"]), must_exist=True)
    if path.suffix.lower() != ".docx":
        return {"ok": False, "summary": "只支持 .docx（老式 .doc 请先在 Word 里另存为 docx）"}
    doc = Document(str(path))
    tables = doc.tables
    if not tables:
        return {"ok": False, "summary": "这份文档里一张表格都没有"}

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    total = 0
    for i, table in enumerate(tables, 1):
        ws = wb.create_sheet(title="表%d" % i)
        for row in table.rows:
            ws.append([c.text.strip() for c in row.cells])
            total += 1

    name = str(args.get("output") or (path.stem + "_表格.xlsx"))
    out = ctx.out_path(name)
    wb.save(str(out))
    return {"ok": True,
            "summary": "抽出 %d 张表、共 %d 行 → %s" % (len(tables), total, out.name),
            "artifacts": [ctx.sandbox.rel(out)]}
