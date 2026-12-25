"""Генерирует иконку приложения и картинки для мастера установки Inno Setup.

Запуск:  python packaging/make_assets.py
Требуется Pillow (уже используется при сборке).
"""

from __future__ import annotations

import os

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(HERE, "assets")
FONTS = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")

GREEN = (61, 220, 132)
GREEN_LIGHT = (84, 238, 154)
DARK = (15, 26, 20)
BG_TOP = (13, 19, 29)
BG_BOTTOM = (17, 27, 41)


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    for candidate in (name, "segoeui.ttf", "arial.ttf"):
        path = os.path.join(FONTS, candidate)
        if os.path.isfile(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def make_logo(size: int) -> Image.Image:
    """Зелёный скруглённый квадрат с буквой L — как иконка в самом приложении."""
    scale = 4
    big = size * scale
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = int(big * 0.0625)
    radius = int(big * 0.22)
    # лёгкий блик сверху
    draw.rounded_rectangle(
        (margin, margin, big - margin, big - margin),
        radius=radius,
        fill=GREEN,
    )
    highlight = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    hd = ImageDraw.Draw(highlight)
    hd.rounded_rectangle(
        (margin, margin, big - margin, int(big * 0.55)),
        radius=radius,
        fill=(255, 255, 255, 30),
    )
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (margin, margin, big - margin, big - margin), radius=radius, fill=255
    )
    highlight.putalpha(ImageChops.multiply(highlight.split()[3], mask))
    img = Image.alpha_composite(img, highlight)

    draw = ImageDraw.Draw(img)
    f = font("segoeuib.ttf", int(big * 0.50))
    draw.text((big / 2, big * 0.50), "L", font=f, fill=DARK, anchor="mm")
    return img.resize((size, size), Image.LANCZOS)


def make_ico() -> None:
    base = make_logo(256)
    out = os.path.join(ASSETS, "loudpad.ico")
    base.save(
        out,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    make_logo(256).save(os.path.join(ASSETS, "loudpad.png"))


def vertical_gradient(size: tuple[int, int], top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    w, h = size
    img = Image.new("RGB", size, top)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        c = tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
        draw.line([(0, y), (w, y)], fill=c)
    return img


def make_wizard_image() -> None:
    """Левая панель мастера установки: 164x314."""
    w, h = 164, 314
    img = vertical_gradient((w, h), BG_TOP, BG_BOTTOM).convert("RGBA")
    draw = ImageDraw.Draw(img)

    # мягкое зелёное свечение вверху
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((w // 2 - 95, -85, w // 2 + 95, 105), fill=(61, 220, 132, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(34))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    logo = make_logo(74)
    img.alpha_composite(logo, ((w - 74) // 2, 48))

    f_title = font("segoeuib.ttf", 25)
    f_sub = font("segoeui.ttf", 10)
    f_small = font("segoeui.ttf", 8)
    draw.text((w / 2, 146), "LoudPad", font=f_title, fill=(240, 246, 255), anchor="mm")
    draw.text((w / 2, 168), "звуковая панель", font=f_sub, fill=(159, 176, 201), anchor="mm")

    # эквалайзер
    bars = [10, 22, 34, 18, 44, 28, 14, 30, 20, 12]
    bw, gap = 6, 5
    total = len(bars) * bw + (len(bars) - 1) * gap
    x0 = (w - total) // 2
    base_y = 232
    for i, bh in enumerate(bars):
        x = x0 + i * (bw + gap)
        alpha = 255 if i % 2 == 0 else 190
        color = GREEN + (alpha,) if i % 2 == 0 else (61, 160, 132, alpha)
        draw.rounded_rectangle((x, base_y - bh, x + bw, base_y), radius=3, fill=color)
    draw.line([(x0, base_y + 7), (x0 + total, base_y + 7)], fill=(44, 58, 80, 255), width=1)

    draw.text((w / 2, 268), "звуки в микрофон", font=f_sub, fill=(200, 213, 232), anchor="mm")
    draw.text((w / 2, 286), "для игр, Discord и Telegram", font=f_small, fill=(110, 126, 150), anchor="mm")

    out = os.path.join(ASSETS, "wizard.bmp")
    img.convert("RGB").save(out, format="BMP")


def make_wizard_small_image() -> None:
    """Маленькая картинка в шапке мастера: 55x55."""
    size = 55
    img = Image.new("RGB", (size, size), (255, 255, 255))
    logo = make_logo(45)
    img.paste(logo, (5, 5), logo)
    out = os.path.join(ASSETS, "wizard-small.bmp")
    img.save(out, format="BMP")


def main() -> None:
    os.makedirs(ASSETS, exist_ok=True)
    make_ico()
    make_wizard_image()
    make_wizard_small_image()
    for name in ("loudpad.ico", "loudpad.png", "wizard.bmp", "wizard-small.bmp"):
        path = os.path.join(ASSETS, name)
        print(f"{name}: {os.path.getsize(path)} bytes")


if __name__ == "__main__":
    main()
