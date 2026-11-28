def run(args, ctx):
    import datetime
    import os

    folder = ctx.sandbox.resolve(str(args["folder"]), must_exist=True)
    if not os.path.isdir(str(folder)):
        return {"ok": False, "summary": "这不是一个文件夹：%s" % folder}
    exts = args.get("ext") or [".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".mp4", ".mov"]
    exts = tuple(str(e).lower() for e in exts)
    sub = str(args.get("subdir") or "按日期归档")

    made = []
    skipped = 0
    for name in sorted(os.listdir(str(folder))):
        src = os.path.join(str(folder), name)
        if not os.path.isfile(src) or not name.lower().endswith(exts):
            continue
        size = os.path.getsize(src)
        if size > 200 * 1024 * 1024:
            skipped += 1
            continue
        stamp = datetime.datetime.fromtimestamp(os.path.getmtime(src)).strftime("%Y%m%d_%H%M%S")
        out = ctx.out_path(os.path.join(sub, stamp + "_" + name))
        with open(src, "rb") as f:
            data = f.read()
        with open(str(out), "wb") as f:
            f.write(data)
        made.append(ctx.sandbox.rel(out))
    if not made:
        return {"ok": False, "summary": "这个文件夹里没有匹配的文件（后缀：%s）" % "、".join(exts)}
    more = "；另有 %d 个超过 200MB 跳过" % skipped if skipped else ""
    return {"ok": True,
            "summary": "归档 %d 个文件 → 成品目录/%s（原文件没有改动）%s" % (len(made), sub, more),
            "artifacts": made[:8]}
