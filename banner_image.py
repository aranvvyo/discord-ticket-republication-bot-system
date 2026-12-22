"""Wide banner images attached to the bottom of every panel embed.

One fixed layout: kicker line, one title line (the font shrinks, then the text is shortened, so
it can never run past the card), accent underline. Emoji and custom-emoji markup are removed
first because the bundled fonts cannot draw them. Results are cached by content.
"""
from __future__ import annotations

import functools
import io
import re
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter

from image_generator import (
    BG_BOTTOM, BG_TOP, CARD_FILL, CARD_OUTLINE, DEFAULT_ACCENT, MUTED, WHITE,
    _text_width, fit_to_width, load_font, sanitize_text,
)

WIDTH, HEIGHT = 1200, 240
MARGIN = 22
PAD = 70
MAX_TITLE_SIZE, MIN_TITLE_SIZE = 64, 34
_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")


def _rgb(hex_color: Optional[str]) -> tuple[int, int, int]:
    value = (hex_color or "").lstrip("#")
    if len(value) != 6:
        return DEFAULT_ACCENT
    try:
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return DEFAULT_ACCENT


def clean_banner_text(text: Optional[str], fallback: str) -> str:
    text = _CUSTOM_EMOJI_RE.sub("", text or "")
    text = " ".join(sanitize_text(text).split())
    return text or fallback


@functools.lru_cache(maxsize=96)
def render_banner(title: str, kicker: str = "ANNOUNCEMENT PANEL", accent_hex: str = "#20C879") -> bytes:
    title = clean_banner_text(title, "Announcement Panel")
    kicker = clean_banner_text(kicker, "ANNOUNCEMENT PANEL").upper()
    accent = _rgb(accent_hex)

    base = Image.new("RGBA", (WIDTH, HEIGHT))
    gradient = ImageDraw.Draw(base)
    for y in range(HEIGHT):
        t = y / (HEIGHT - 1)
        gradient.line([(0, y), (WIDTH, y)],
                      fill=tuple(int(BG_TOP[i] * (1 - t) + BG_BOTTOM[i] * t) for i in range(3)) + (255,))
    glow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((WIDTH - 520, -300, WIDTH + 120, 280), fill=accent + (70,))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(90)))
    draw = ImageDraw.Draw(base)
    draw.rounded_rectangle((MARGIN, MARGIN, WIDTH - MARGIN, HEIGHT - MARGIN), radius=30,
                           fill=CARD_FILL, outline=CARD_OUTLINE, width=2)

    max_width = WIDTH - PAD * 2
    kicker_font = load_font(22, bold=True)
    draw.rounded_rectangle((PAD, 66, PAD + 10, 94), radius=5, fill=accent)
    draw.text((PAD + 26, 66), fit_to_width(draw, kicker, kicker_font, max_width - 26),
              font=kicker_font, fill=accent)

    size = MAX_TITLE_SIZE
    font = load_font(size, bold=True)
    while size > MIN_TITLE_SIZE and _text_width(draw, title, font) > max_width:
        size -= 2
        font = load_font(size, bold=True)
    title = fit_to_width(draw, title, font, max_width)
    draw.text((PAD, 110), title, font=font, fill=WHITE)
    draw.rounded_rectangle((PAD, 110 + int(size * 1.25) + 6, PAD + 120, 110 + int(size * 1.25) + 13),
                           radius=4, fill=accent)
    return _to_png(base.convert("RGB"))


def _to_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()
