"""Build the claude.ai label demo card: `uv run --with pillow python docs/demos/claude-ai-label/build.py`.

Inputs in this folder: chat-raw.png (claude.ai screenshot, 2026-11-29), optional sticker.jpg (photo of the label).
Output: demo.png. Fonts from docs/diagrams/fonts.
"""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

HERE = Path(__file__).parent
FONTS = HERE.parent.parent / "diagrams" / "fonts"
CREAM, DEEP, LIME, INK, MUTED = "#f7f3e8", "#1f4d2b", "#a6d96a", "#183a1f", "#5b6f5f"


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / name), size)


def card(img: Image.Image, radius: int = 22, pad: int = 18) -> Image.Image:
    """The image on a white rounded card with a soft shadow."""
    w, h = img.width + 2 * pad, img.height + 2 * pad
    out = Image.new("RGBA", (w + 40, h + 40), (0, 0, 0, 0))
    shadow = Image.new("RGBA", out.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((20, 26, 20 + w, 26 + h), radius, fill=(24, 58, 31, 70))
    out.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(12)))
    ImageDraw.Draw(out).rounded_rectangle((20, 20, 20 + w, 20 + h), radius, fill="white")
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, *img.size), radius - 8, fill=255)
    out.paste(img, (20 + pad, 20 + pad), mask)
    return out


def chat() -> Image.Image:
    img = Image.open(HERE / "chat-raw.png").convert("RGB")
    ImageDraw.Draw(img).rectangle((30, 132, 230, 168), fill="white")  # the marker drawn over the step line
    img = img.crop((0, 30, img.width, img.height))  # the empty title bar
    return img.resize((img.width * 3 // 2, img.height * 3 // 2), Image.LANCZOS)


def main() -> None:
    shot = card(chat())
    sticker_path = next((p for p in (HERE / "sticker.jpg", HERE / "sticker.png") if p.exists()), None)
    sticker = None
    if sticker_path:
        s = ImageOps.exif_transpose(Image.open(sticker_path)).convert("RGB")
        s.thumbnail((520, shot.height - 40))
        sticker = card(s)
    W = 80 + shot.width + (sticker.width + 30 if sticker else 0) + 60
    H = 190 + shot.height + 120
    out = Image.new("RGBA", (W, H), CREAM)
    d = ImageDraw.Draw(out)
    d.rectangle((0, 0, W, 14), fill=DEEP)
    d.text((80, 50), "Seen working: claude.ai prints a label through Canopy", font=font("Fredoka-600.ttf", 52), fill=DEEP)
    d.text((82, 125), 'A plain request in a new chat, no connector named. Canopy found the printer by itself.',
           font=font("AtkinsonHyperlegible-400.ttf", 26), fill=MUTED)
    y = 190
    out.alpha_composite(shot, (60, y))
    if sticker:
        out.alpha_composite(sticker, (60 + shot.width + 10, y))
        d.text((60 + shot.width + 40, y + sticker.height + 4), "...and the label it printed",
               font=font("AtkinsonHyperlegible-400.ttf", 24), fill=MUTED)
    # the route, as chips
    steps = ["claude.ai", "MCP portal (OAuth)", "Canopy front door", "search, then call_tool", "print hub", "Brother P-touch"]
    f = font("AtkinsonHyperlegible-700.ttf", 24)
    x, cy = 80, H - 85
    for i, s in enumerate(steps):
        tw = d.textlength(s, font=f)
        d.rounded_rectangle((x, cy, x + tw + 36, cy + 50), 25, fill=DEEP if i in (0, len(steps) - 1) else LIME)
        d.text((x + 18, cy + 11), s, font=f, fill="white" if i in (0, len(steps) - 1) else INK)
        x += tw + 36
        if i < len(steps) - 1:
            ax, ay = x + 14, cy + 25  # an arrow drawn, since the fonts have no arrow glyph
            d.line((ax, ay, ax + 20, ay), fill=DEEP, width=4)
            d.polygon([(ax + 18, ay - 9), (ax + 30, ay), (ax + 18, ay + 9)], fill=DEEP)
            x += 50
    out.convert("RGB").save(HERE / "demo.png", optimize=True)
    print(HERE / "demo.png", out.size)


if __name__ == "__main__":
    main()
