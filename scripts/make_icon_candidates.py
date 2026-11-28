"""生成 LAser 图标候选方案（不覆盖现有 assets/icon.ico）。

四个概念，全部满足同一条硬标准：**16×16 下依然认得出**。
那才是图标的真实使用尺寸，任何细节到那个大小都是噪点。

    python scripts/make_icon_candidates.py

输出：
    assets/icon_candidates/<名字>_256.png   大图预览
    assets/icon_candidates/<名字>_16.png    小尺寸检验
    assets/icon_candidates/sheet.png        四方案对比图（含 16px 实际尺寸）
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "icon_candidates"

DESIGN = 1024
MASTER = 2048

BLUE = (24, 95, 165, 255)        # #185FA5 现行品牌蓝
DEEP = (16, 62, 110, 255)        # 深一档的蓝，做渐变端
TEAL = (42, 166, 160, 255)       # 渐变另一端
WHITE = (255, 255, 255, 255)
GLOW = (143, 216, 255, 255)      # 光点青
AMBER = (255, 197, 61, 255)      # 光点暖橙

BG_RADIUS = 232
CORNER = 26


def _k(v: float) -> int:
    return int(round(v * MASTER / DESIGN))


def _bg(color=BLUE) -> Image.Image:
    img = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, MASTER - 1, MASTER - 1], radius=_k(BG_RADIUS), fill=color)
    return img


def _bg_gradient(c0, c1) -> Image.Image:
    """对角线性渐变，再套圆角遮罩。逐列插值即可，肉眼平滑。"""
    grad = Image.new("RGBA", (MASTER, MASTER))
    d = ImageDraw.Draw(grad)
    for x in range(MASTER):
        t = x / (MASTER - 1)
        d.line([(x, 0), (x, MASTER)],
               fill=tuple(int(a + (b - a) * t) for a, b in zip(c0, c1, strict=True)))
    mask = Image.new("L", (MASTER, MASTER), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, MASTER - 1, MASTER - 1], radius=_k(BG_RADIUS), fill=255
    )
    img = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)
    return img


def _beam(d: ImageDraw.Draw, x0, y0, x1, y1, w0, w1, color=WHITE):
    """一道从 (x0,y0) 打向 (x1,y1)、宽度从 w0 收窄到 w1 的光束。"""
    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / length, dx / length          # 法向
    d.polygon(
        [
            (_k(x0 + nx * w0 / 2), _k(y0 + ny * w0 / 2)),
            (_k(x1 + nx * w1 / 2), _k(y1 + ny * w1 / 2)),
            (_k(x1 - nx * w1 / 2), _k(y1 - ny * w1 / 2)),
            (_k(x0 - nx * w0 / 2), _k(y0 - ny * w0 / 2)),
        ],
        fill=color,
    )


def _dot(layer: ImageDraw.ImageDraw, x, y, r, core=WHITE, halo=GLOW):
    """光点：一圈半透明光晕 + 实心亮核。"""
    layer.ellipse([_k(x - r * 1.9), _k(y - r * 1.9), _k(x + r * 1.9), _k(y + r * 1.9)],
                  fill=(halo[0], halo[1], halo[2], 90))
    layer.ellipse([_k(x - r * 1.3), _k(y - r * 1.3), _k(x + r * 1.3), _k(y + r * 1.3)],
                  fill=(halo[0], halo[1], halo[2], 200))
    layer.ellipse([_k(x - r), _k(y - r), _k(x + r), _k(y + r)], fill=core)


# ─────────────────────────────────────────────────────────────
# 概念 1 beam：一道斜射光束打向右下的光点 —— 动作感最强
# ─────────────────────────────────────────────────────────────
def render_beam() -> Image.Image:
    img = _bg(BLUE)
    glow = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    _beam(gd, 250, 170, 790, 780, 190, 46, WHITE)
    _dot(gd, 812, 800, 62, core=WHITE, halo=GLOW)
    img.alpha_composite(glow)
    return img


# ─────────────────────────────────────────────────────────────
# 概念 2 ldot：字母 L 保留，横笔尽头一颗光点 —— "激光打中了"
# ─────────────────────────────────────────────────────────────
def render_ldot() -> Image.Image:
    img = _bg(BLUE)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([_k(300), _k(204), _k(432), _k(820)], radius=_k(CORNER), fill=WHITE)
    d.rounded_rectangle([_k(300), _k(688), _k(690), _k(820)], radius=_k(CORNER), fill=WHITE)
    glow = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    _dot(ImageDraw.Draw(glow), 816, 754, 58, core=WHITE, halo=AMBER)
    img.alpha_composite(glow)
    return img


# ─────────────────────────────────────────────────────────────
# 概念 3 gradient：蓝→青渐变底 + 现行 L 形 —— 现代感，识别度不丢
# ─────────────────────────────────────────────────────────────
def render_gradient() -> Image.Image:
    img = _bg_gradient(DEEP, TEAL)
    d = ImageDraw.Draw(img)
    # 与现行图标同构：竖笔 + 收尖横笔
    fx0, foot_y0, foot_x1, tip_x, tip_y, stem_y1 = 306, 658, 706, 788, 724, 790
    d.polygon(
        [(_k(fx0), _k(foot_y0)), (_k(foot_x1), _k(foot_y0)), (_k(tip_x), _k(tip_y)),
         (_k(foot_x1), _k(stem_y1)), (_k(fx0), _k(stem_y1))],
        fill=WHITE,
    )
    d.rounded_rectangle([_k(280), _k(236), _k(412), _k(stem_y1)], radius=_k(CORNER), fill=WHITE)
    return img


# ─────────────────────────────────────────────────────────────
# 概念 4 target：光束打上靶心 —— "精准"的另一种表达，不用字母
# ─────────────────────────────────────────────────────────────
def render_target() -> Image.Image:
    img = _bg(BLUE)
    d = ImageDraw.Draw(img)
    cx, cy = 512, 560
    ring_outer, ring_inner = 300, 178
    d.ellipse([_k(cx - ring_outer), _k(cy - ring_outer), _k(cx + ring_outer), _k(cy + ring_outer)],
              fill=WHITE)
    d.ellipse([_k(cx - ring_inner), _k(cy - ring_inner), _k(cx + ring_inner), _k(cy + ring_inner)],
              fill=BLUE)
    glow = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    _beam(gd, 150, 150, cx, cy, 120, 30, WHITE)
    _dot(gd, cx, cy, 66, core=WHITE, halo=GLOW)
    img.alpha_composite(glow)
    return img


# ─────────────────────────────────────────────────────────────
# LA 字母标：L + A 并排。A 用粗线段画（两腿 + 横杠），顶点自然汇合。
# 布局基准（1024 坐标系）：L 居左，A 居右，笔画约 120-130（16px 下约 2px）。
# ─────────────────────────────────────────────────────────────
def _draw_A(d: ImageDraw.Draw, color=WHITE):
    """四边形腿拼的 A：外轮廓精确可控，中间的负空间（三角孔 + 底部开口）保证透气。

    线段加宽的画法在顶点处会糊成一片，弃用。
    坐标一律过 _k()：之前漏了，A 被画在 2048 画布的左上四分之一，
    看起来就像浮在 L 头上的小字母 —— 这类"忘了缩放"的错肉眼很难第一时间归因。
    """
    top, bottom = _k(260), _k(820)
    # 左腿 / 右腿：顶边共享 655..745（平顶），向下张开
    d.polygon([(_k(655), top), (_k(745), top), (_k(585), bottom), (_k(485), bottom)], fill=color)
    d.polygon([(_k(655), top), (_k(745), top), (_k(915), bottom), (_k(815), bottom)], fill=color)
    # 横杠：两端插进腿里
    d.rectangle([_k(605), _k(585), _k(795), _k(670)], fill=color)


def _draw_L(d: ImageDraw.Draw, color=WHITE):
    d.rounded_rectangle([_k(150), _k(690), _k(415), _k(820)], radius=_k(CORNER), fill=color)
    d.rounded_rectangle([_k(150), _k(260), _k(275), _k(820)], radius=_k(CORNER), fill=color)


def render_la_side() -> Image.Image:
    img = _bg(BLUE)
    d = ImageDraw.Draw(img)
    _draw_A(d)
    _draw_L(d)
    return img


def render_la_dot() -> Image.Image:
    img = _bg(BLUE)
    d = ImageDraw.Draw(img)
    _draw_A(d)
    _draw_L(d)
    glow = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    _dot(ImageDraw.Draw(glow), 885, 190, 50, core=WHITE, halo=AMBER)
    img.alpha_composite(glow)
    return img


def render_la_gradient() -> Image.Image:
    img = _bg_gradient(DEEP, TEAL)
    d = ImageDraw.Draw(img)
    _draw_A(d)
    _draw_L(d)
    return img


# ─────────────────────────────────────────────────────────────
# LA 连字（monogram）：一笔两用 ——
#   竖笔 = L 的竖，同时也是 A 的左腿；
#   斜腿 = A 的右腿，从竖笔顶部打向右下（可收尖成光束）；
#   横杠 = A 的横杠；底座 = L 的横笔。
# 一个字形同时读出 L 和 A，笔画数与单字母图标相同，16px 不吃亏。
# ─────────────────────────────────────────────────────────────
def _draw_la_mono(d: ImageDraw.Draw, color=WHITE, beam: bool = False):
    # 竖笔（L 竖 = A 左腿）
    d.rounded_rectangle([_k(270), _k(250), _k(400), _k(820)], radius=_k(24), fill=color)
    # 斜腿（A 右腿）
    if beam:
        # 收尖成光束，尖端一颗光点
        d.polygon([(_k(270), _k(250)), (_k(400), _k(250)), (_k(845), _k(825))], fill=color)
    else:
        d.polygon([(_k(270), _k(250)), (_k(400), _k(250)), (_k(905), _k(820)), (_k(775), _k(820))],
                  fill=color)
    # 横杠（A 横杠），右端插进斜腿
    d.rectangle([_k(400), _k(570), _k(645), _k(680)], fill=color)
    # 底座（L 横笔）
    d.rounded_rectangle([_k(270), _k(690), _k(615), _k(820)], radius=_k(24), fill=color)


def render_la_mono() -> Image.Image:
    img = _bg(BLUE)
    _draw_la_mono(ImageDraw.Draw(img))
    return img


def render_la_mono_beam() -> Image.Image:
    img = _bg(BLUE)
    d = ImageDraw.Draw(img)
    _draw_la_mono(d, beam=True)
    glow = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    _dot(ImageDraw.Draw(glow), 845, 825, 48, core=WHITE, halo=GLOW)
    img.alpha_composite(glow)
    return img


def render_la_mono_gradient() -> Image.Image:
    img = _bg_gradient(DEEP, TEAL)
    _draw_la_mono(ImageDraw.Draw(img))
    return img


CANDIDATES = [
    ("la-mono", render_la_mono, "LA 连字"),
    ("la-mono-beam", render_la_mono_beam, "LA 连字 + 光束"),
    ("la-mono-gradient", render_la_mono_gradient, "LA 连字渐变底"),
]
SHEET_NAME = "sheet_la.png"


def _font(size: int) -> ImageFont.FreeTypeFont:
    for name in ("msyh.ttc", "simhei.ttf"):
        p = Path(r"C:\Windows\Fonts") / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except OSError:
                continue
    return ImageFont.load_default()


def make_sheet(previews: list[tuple[str, Image.Image, Image.Image]]) -> Image.Image:
    """对比图：每列一个方案 —— 256 大图 + 说明 + 16px 实际尺寸 × 3（看马赛克程度）。"""
    cell, gap, top = 256, 44, 96
    W = cell * len(previews) + gap * (len(previews) + 1)
    H = top + cell + 96 + 110
    sheet = Image.new("RGB", (W, H), (247, 247, 244))
    d = ImageDraw.Draw(sheet)
    d.text((gap, 34), "LAser 图标候选（右下角为 16px 实际尺寸，即任务栏/标题栏大小）",
           font=_font(22), fill=(31, 35, 40))

    for i, (name, big, small) in enumerate(previews):
        x = gap + i * (cell + gap)
        y = top
        sheet.paste(big, (x, y), big)
        d.rectangle([x - 1, y - 1, x + cell, y + cell], outline=(225, 224, 218), width=1)

        label = {n: lbl for n, _, lbl in CANDIDATES}[name]
        d.text((x, y + cell + 18), f"{i + 1}. {name}", font=_font(20), fill=(31, 35, 40))
        d.text((x, y + cell + 48), label, font=_font(16), fill=(129, 133, 140))

        sy = y + cell + 84
        for k in range(3):                      # 16px 摆三份，贴近期望观感
            sheet.paste(small, (x + k * 26, sy), small)
        d.text((x + 86, sy + 2), "← 16px", font=_font(16), fill=(173, 178, 184))
    return sheet


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    previews = []
    for name, fn, _ in CANDIDATES:
        master = fn()
        big = master.resize((256, 256), Image.LANCZOS)
        small = master.resize((16, 16), Image.LANCZOS)
        big.save(OUT / f"{name}_256.png")
        small.save(OUT / f"{name}_16.png")
        previews.append((name, big, small))
        print(f"  {name}: 256px + 16px 已生成")
    sheet = make_sheet(previews)
    sheet.save(OUT / SHEET_NAME)
    print(f"  {SHEET_NAME}  {sheet.size[0]}x{sheet.size[1]}")
    print(f"输出目录：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
