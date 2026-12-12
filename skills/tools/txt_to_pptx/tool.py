def run(args, ctx):
    import pptx
    # 兼容模型常写的 input / file 别名；tool_run 也会先做归一化。
    raw_path = args.get("path") or args.get("input") or args.get("file")
    if not raw_path:
        raise ValueError("缺少文本文件路径：请传 path（或 input）")
    p = ctx.sandbox.resolve(raw_path, must_exist=True)
    prs = pptx.Presentation()
    with open(p, "r", encoding="utf-8") as f:
        lines = [l.rstrip() for l in f if l.strip()]
    # 第一行作为标题页
    title_slide = prs.slides.add_slide(prs.slide_layouts[0])
    title_slide.shapes.title.text = lines[0] if lines else "PPT"
    # 其余行每行一张幻灯片
    for line in lines[1:]:
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = line
        body = slide.placeholders[1]
        body.text = line
    out = ctx.out_path(args.get("output") or args.get("filename") or "生成的PPT.pptx")
    prs.save(out)
    return {"ok": True, "summary": f"生成了 {len(lines)} 页 PPT", "data": {"pages": len(lines)}}
