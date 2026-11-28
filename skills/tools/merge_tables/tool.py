def run(args, ctx):
    import pandas as pd

    files = args.get("files") or []
    if not isinstance(files, list) or not files:
        return {"ok": False, "summary": "请给一个 files 列表（要合并的表格路径）"}

    def read_one(p):
        if p.suffix.lower() == ".csv":
            for enc in ("utf-8-sig", "gbk", "utf-8"):
                try:
                    return pd.read_csv(str(p), encoding=enc)
                except UnicodeDecodeError:
                    continue
            return pd.read_csv(str(p))
        return pd.read_excel(str(p))

    frames = []
    skipped = []
    for item in files:
        try:
            p = ctx.sandbox.resolve(str(item), must_exist=True)
            df = read_one(p)
        except Exception as e:
            skipped.append("%s（%s）" % (item, type(e).__name__))
            continue
        df["来源文件"] = p.name
        frames.append(df)
    if not frames:
        return {"ok": False, "summary": "一个文件都没读成功：" + "；".join(skipped)}

    merged = pd.concat(frames, ignore_index=True, sort=False)
    name = str(args.get("output") or "合并结果.xlsx")
    out = ctx.out_path(name)
    merged.to_excel(str(out), index=False)

    tail = ("；跳过：" + "、".join(skipped)) if skipped else ""
    return {"ok": True,
            "summary": "合并 %d 个文件、共 %d 行 × %d 列 → %s%s"
                       % (len(frames), len(merged), merged.shape[1], out.name, tail),
            "artifacts": [ctx.sandbox.rel(out)]}
