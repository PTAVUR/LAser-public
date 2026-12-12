def run(args, ctx):
    path = args.get("path")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    upper = content.upper()
    out = ctx.out_path(args.get("output", "uppercase.txt"))
    with open(out, "w", encoding="utf-8") as f:
        f.write(upper)
    return {"ok": True, "summary": f"已转大写，共 {len(content)} 字符", "data": {"output": out}}
