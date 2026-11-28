"""生成 LAser 图标：以 assets/icon_source.png 为唯一母版，派生全套尺寸。

设计取舍（2026-10-30 晚 换第二稿，用户提供的新图）：
- 图形是一个开口的 A：尖顶、左腿落到底横成直角、右腿短而张，
  末端平切、与底横之间留一道缺口 —— 读作「迈步」，不是错位。
- 底板近黑 #201E20→压平为 #201E1E（实测取 #201E1E 的 R/G/B 均值），字形暖白，右上一点暖橘。
- 两代旧稿都备份着：`_backup/icon_old/`（蓝青渐变 LA 连字）、`_backup/icon_prev/`（第一版开口 A）。

母版来源：assets/icon_source.png（由用户提供的 1024 概念图裁到底板、抠掉米白底，
1024×1024、四角透明；再把 AI 生成留下的方块光晕压平成一个纯色）。
所有尺寸都从这一张降采样，保证 exe 图标 / 任务栏 / 启动画面 / 网页视觉一致。

    python scripts/make_icon.py

外部来源：母版图形由 AI 生成后抠底，未描摹任何现成图标；
Pillow 仅作开发期缩放依赖（MIT-CMU），不随 exe 分发。
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
WEB = ROOT / "web"

SOURCE = ASSETS / "icon_source.png"
DESIGN = 1024


def render_master() -> Image.Image:
    """读出母版（1024×1024、四角透明的圆角方块）。"""
    if not SOURCE.exists():
        raise SystemExit(
            f"缺少母版 {SOURCE.name}。\n"
            f"请把图标母版（1024×1024、四角透明的圆角方块）放到 {ASSETS} 下再运行。"
        )
    img = Image.open(SOURCE).convert("RGBA")
    if img.size != (DESIGN, DESIGN):
        img = img.resize((DESIGN, DESIGN), Image.LANCZOS)
    return img


# 网页/启动页用的位图：母版缩小到 256（网页两处 mark 最大 44px，2 倍图足够清晰）。
# 早期这里是手写的同构 SVG —— 换稿后那个 A 是异形（左腿落底、右腿短、底横左伸），
# 手描容易走样，索性直接出 PNG：所见即母版，不会跟 exe 图标长得不一样。
WEB_LOGO = 256


def make_splash(master: Image.Image) -> None:
    """生成启动画面（窗口加载前的那几秒用的就是它）。"""
    from PIL import ImageFont

    W, H = 540, 300
    img = Image.new("RGB", (W, H), (245, 246, 247))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W - 1, H - 1], outline=(235, 238, 242), width=1)

    logo = master.resize((64, 64), Image.LANCZOS)
    img.paste(logo, ((W - 64) // 2, 74), logo)

    def font(size: int):
        for name in ("msyh.ttc", "simhei.ttf"):
            p = Path(r"C:\Windows\Fonts") / name
            if p.exists():
                try:
                    return ImageFont.truetype(str(p), size)
                except OSError:
                    continue
        return ImageFont.load_default()

    t1 = "LAser"
    f1 = font(24)
    w1 = d.textbbox((0, 0), t1, font=f1)[2]
    d.text(((W - w1) / 2, 156), t1, font=f1, fill=(15, 17, 21))

    t2 = "正在启动本地服务…"
    f2 = font(13)
    w2 = d.textbbox((0, 0), t2, font=f2)[2]
    d.text(((W - w2) / 2, 198), t2, font=f2, fill=(129, 133, 140))

    d.rectangle([(W - 120) // 2, 238, (W + 120) // 2, 240], fill=(235, 238, 242))
    d.rectangle([(W - 120) // 2, 238, (W - 60) // 2, 240], fill=(65, 118, 230))

    img.save(ASSETS / "splash.png")
    print(f"  assets/splash.png  {(ASSETS / 'splash.png').stat().st_size} 字节")


def main() -> int:
    ASSETS.mkdir(parents=True, exist_ok=True)
    master = render_master()

    # 供 README / 文档使用的大图
    master.resize((512, 512), Image.LANCZOS).save(ASSETS / "icon.png")

    # 单独导出几个关键尺寸，方便肉眼检查小尺寸是否还认得出
    for size in (16, 24, 32, 48):
        master.resize((size, size), Image.LANCZOS).save(ASSETS / f"icon_{size}.png")

    # 多尺寸 ico：Windows 会按场景挑最合适的那一档
    master.resize((256, 256), Image.LANCZOS).save(
        ASSETS / "icon.ico",
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)],
    )

    master.resize((WEB_LOGO, WEB_LOGO), Image.LANCZOS).save(WEB / "logo.png")
    make_splash(master)

    print("生成完成：")
    for p in ("assets/icon.ico", "assets/icon.png", "web/logo.png"):
        print(f"  {p}  {(ROOT / p).stat().st_size} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
