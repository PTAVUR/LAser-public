def run(args, ctx):
    import pandas as pd
    import re

    path = ctx.sandbox.resolve(str(args["path"]), must_exist=True)
    if path.suffix.lower() == ".csv":
        df = None
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                df = pd.read_csv(str(path), encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        if df is None:
            return {"ok": False, "summary": "这个 CSV 的编码认不出来"}
    else:
        df = pd.read_excel(str(path))

    prefix = str(args.get("prefix") or path.stem)
    prefix = re.sub(r"[\\/:*?\"<>|]", "_", prefix)
    column = str(args.get("column") or "").strip()
    rows = int(args.get("rows") or 0)
    made = []

    if column:
        if column not in df.columns:
            return {"ok": False, "summary": "表里没有列「%s」。现有列：%s"
                                            % (column, "、".join(str(c) for c in df.columns[:20]))}
        groups = list(df.groupby(column, dropna=False))
        if len(groups) > 60:
            return {"ok": False, "summary": "「%s」有 %d 个取值，拆出来会是 %d 个文件，太碎了"
                                            % (column, len(groups), len(groups))}
        for key, part in groups:
            tag = re.sub(r"[\\/:*?\"<>|\s]", "_", str(key))[:40] or "空值"
            out = ctx.out_path("%s_%s.csv" % (prefix, tag))
            part.to_csv(str(out), index=False, encoding="utf-8-sig")
            made.append(ctx.sandbox.rel(out))
    elif rows > 0:
        total = len(df)
        for i in range(0, total, rows):
            part = df.iloc[i:i + rows]
            out = ctx.out_path("%s_%03d.csv" % (prefix, i // rows + 1))
            part.to_csv(str(out), index=False, encoding="utf-8-sig")
            made.append(ctx.sandbox.rel(out))
    else:
        return {"ok": False, "summary": "要么给 column（按列拆），要么给 rows（按行数拆）"}

    return {"ok": True,
            "summary": "拆成 %d 个文件，共 %d 行" % (len(made), len(df)),
            "artifacts": made[:8]}
