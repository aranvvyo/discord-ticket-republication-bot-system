"""Announcement artwork rendered with Pillow.

Layout is measured before anything is drawn:

* text is wrapped by measured pixel width, never by character count;
* the canvas height follows the wrapped content (no fixed-height clipping);
* when a message is very long the body font shrinks, down to a readable minimum, so the
  picture stays within ``MAX_HEIGHT`` without cutting any text off;
* characters the fonts cannot draw (emoji, control and format characters) are removed
  before measuring, so no tofu boxes appear.

Rendering is CPU-bound. Callers in async code should run it with ``asyncio.to_thread``.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

log = logging.getLogger("announcement.images")

WIDTH = 1200
PAD = 84
CARD_MARGIN = 38
MAX_HEIGHT = 6000
TITLE_SIZE = 58
BODY_SIZE = 31
MIN_BODY_SIZE = 20
MIN_TITLE_SIZE = 40
SMALL_SIZE = 22
BRAND_SIZE = 24
DEFAULT_ACCENT = (32, 200, 121)
DEFAULT_FOOTER = "STAY INFORMED  •  STAY CONNECTED"
OFFICIAL_LABEL = "OFFICIAL ANNOUNCEMENT"

BG_TOP = (8, 15, 14)
BG_BOTTOM = (5, 9, 10)
WHITE = (245, 250, 247)
MUTED = (164, 183, 174)
BODY_TEXT = (218, 231, 224)
CARD_FILL = (10, 20, 18, 235)
CARD_OUTLINE = (34, 95, 69, 255)
PANEL_FILL = (14, 29, 25, 245)
PANEL_OUTLINE = (29, 68, 52, 255)
DIVIDER = (39, 75, 59)

_REGULAR_NAMES = ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "NotoSans-Regular.ttf", "arial.ttf")
_BOLD_NAMES = ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf", "arialbd.ttf")
_FONT_DIRS = [
    Path(p) for p in (
        os.getenv("ANNOUNCEMENT_FONT_DIR", ""),
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/truetype/liberation",
        "/usr/share/fonts/truetype/liberation2",
        "/usr/share/fonts/truetype/noto",
        "/usr/share/fonts/TTF",
        "/System/Library/Fonts/Supplemental",
        "C:/Windows/Fonts",
    ) if p
]

# Emoji, pictographs, variation selectors and joiners. These cannot be drawn with text fonts.
_UNDRAWABLE_RE = re.compile(
    "[\U00010000-\U0010FFFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE00-\uFE0F\u200D\u20E3]"
)
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def sanitize_text(text: str) -> str:
    """Return text containing only characters the fonts can be expected to draw."""
    text = unicodedata.normalize("NFC", str(text)).replace("\r\n", "\n").replace("\r", "\n")
    text = _UNDRAWABLE_RE.sub("", text)
    out = []
    for ch in text:
        if ch == "\n":
            out.append(ch)
        elif ch in "\t\u00a0\u2007\u202f" or unicodedata.category(ch) == "Zs":
            out.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    return _BLANK_LINES_RE.sub("\n\n", "".join(out))


@functools.lru_cache(maxsize=32)
def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    names = _BOLD_NAMES if bold else _REGULAR_NAMES
    for directory in _FONT_DIRS:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                try:
                    return ImageFont.truetype(str(candidate), size=size)
                except OSError:
                    log.warning("Could not load font %s; trying the next one", candidate)
    log.warning("No TrueType font found; falling back to Pillow's built-in font.")
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow older than 10.1 has no sized default font
        return ImageFont.load_default()


def _line_height(font: ImageFont.ImageFont, size: int, factor: float) -> int:
    preferred = int(size * factor)
    try:
        ascent, descent = font.getmetrics()
        return max(preferred, ascent + descent)
    except AttributeError:
        return preferred


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
    return draw.textlength(text, font=font)


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont,
              max_width: float) -> list[str]:
    """Wrap by measured width. Paragraphs are preserved; overlong words are broken by character."""
    lines: list[str] = []
    for paragraph in (text.split("\n") or [""]):
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        line = ""
        for word in words:
            candidate = word if not line else f"{line} {word}"
            if _text_width(draw, candidate, font) <= max_width:
                line = candidate
                continue
            if line:
                lines.append(line)
                line = ""
            piece = ""
            for ch in word:
                if piece and _text_width(draw, piece + ch, font) > max_width:
                    lines.append(piece)
                    piece = ch
                else:
                    piece += ch
            line = piece
        lines.append(line)
    return lines


def fit_to_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont,
                 max_width: float) -> str:
    """Trim a single line with an ellipsis so it fits the width."""
    if _text_width(draw, text, font) <= max_width:
        return text
    ellipsis = "…"
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _text_width(draw, text[:mid].rstrip() + ellipsis, font) <= max_width:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + ellipsis


@dataclass
class Layout:
    title_font: ImageFont.ImageFont
    body_font: ImageFont.ImageFont
    title_lines: list[str]
    body_lines: list[str]
    title_lh: int
    body_lh: int
    height: int
    panel_top: int = 0
    panel_bottom: int = 0
    divider_y: int = 0
    footer_y: int = 0
    body_size: int = BODY_SIZE
    title_size: int = TITLE_SIZE
    text_width: int = 0
    extra: dict = field(default_factory=dict)


def _measure(title: str, message: str, body_size: int, title_size: int) -> Layout:
    probe = ImageDraw.Draw(Image.new("RGB", (WIDTH, 100)))
    title_font = load_font(title_size, bold=True)
    body_font = load_font(body_size)
    content_width = WIDTH - PAD * 2
    text_width = content_width - 56  # message panel inner padding
    title_lines = wrap_text(probe, title, title_font, content_width) or [""]
    body_lines = wrap_text(probe, message, body_font, text_width) or [""]
    title_lh = _line_height(title_font, title_size, 1.3)
    body_lh = _line_height(body_font, body_size, 1.55)

    title_block = len(title_lines) * title_lh
    divider_y = 190 + title_block + 22
    panel_top = divider_y + 62
    panel_bottom = panel_top + 25 + len(body_lines) * body_lh + 23
    footer_y = panel_bottom + 54
    height = max(680, footer_y + 98)
    return Layout(
        title_font=title_font, body_font=body_font, title_lines=title_lines,
        body_lines=body_lines, title_lh=title_lh, body_lh=body_lh, height=height,
        panel_top=panel_top, panel_bottom=panel_bottom, divider_y=divider_y,
        footer_y=footer_y, body_size=body_size, title_size=title_size, text_width=text_width,
    )


def compute_layout(title: str, message: str) -> Layout:
    """Shrink fonts only when the content would exceed MAX_HEIGHT."""
    body_size, title_size = BODY_SIZE, TITLE_SIZE
    layout = _measure(title, message, body_size, title_size)
    while layout.height > MAX_HEIGHT and (body_size > MIN_BODY_SIZE or title_size > MIN_TITLE_SIZE):
        if body_size > MIN_BODY_SIZE:
            body_size -= 1
        if title_size > MIN_TITLE_SIZE and layout.height > MAX_HEIGHT:
            title_size -= 2
        layout = _measure(title, message, body_size, title_size)
    return layout


def _rgb(hex_color: Optional[str]) -> tuple[int, int, int]:
    if not hex_color:
        return DEFAULT_ACCENT
    value = hex_color.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # validated upstream


def render_announcement(*, title: str, message: str, server_name: str,
                        footer: Optional[str] = None, accent_hex: Optional[str] = None,
                        label: Optional[str] = None) -> Image.Image:
    title = sanitize_text(title).replace("\n", " ").strip() or "Announcement"
    message = sanitize_text(message).strip() or " "
    server_name = " ".join(sanitize_text(server_name).split())[:64] or "Server"
    footer_text = " ".join(sanitize_text(footer or "").split()) or DEFAULT_FOOTER
    accent = _rgb(accent_hex)
    label_text = " ".join(sanitize_text(label or "").split())[:30].upper() or OFFICIAL_LABEL

    layout = compute_layout(title, message)
    width, height = WIDTH, layout.height

    base = Image.new("RGBA", (width, height))
    gradient = ImageDraw.Draw(base)
    for y in range(height):
        t = y / max(1, height - 1)
        gradient.line([(0, y), (width, y)],
                      fill=tuple(int(BG_TOP[i] * (1 - t) + BG_BOTTOM[i] * t) for i in range(3)) + (255,))

    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((width - 560, -360, width + 180, 380), fill=accent + (65,))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(100)))
    draw = ImageDraw.Draw(base)

    draw.rounded_rectangle((CARD_MARGIN, CARD_MARGIN, width - CARD_MARGIN, height - CARD_MARGIN),
                           radius=38, fill=CARD_FILL, outline=CARD_OUTLINE, width=2)

    # Header: accent tab, label on the left, server name on the right (never overlapping).
    small_font = load_font(SMALL_SIZE, bold=True)
    brand_font = load_font(BRAND_SIZE, bold=True)
    draw.rounded_rectangle((PAD, 86, PAD + 12, 130), radius=6, fill=accent)
    draw.text((PAD + 30, 86), label_text, font=small_font, fill=accent)
    label_right = PAD + 30 + _text_width(draw, label_text, small_font)
    server_max = (width - PAD) - label_right - 48
    server_label = fit_to_width(draw, server_name, brand_font, server_max)
    server_w = _text_width(draw, server_label, brand_font)
    draw.text((width - PAD - server_w, 91), server_label, font=brand_font, fill=MUTED)

    y = 190
    for line in layout.title_lines:
        draw.text((PAD, y), line, font=layout.title_font, fill=WHITE)
        y += layout.title_lh

    draw.rounded_rectangle((PAD, layout.divider_y, PAD + 110, layout.divider_y + 7), radius=4, fill=accent)

    draw.rounded_rectangle((PAD, layout.panel_top, width - PAD, layout.panel_bottom), radius=24,
                           fill=PANEL_FILL, outline=PANEL_OUTLINE, width=2)
    text_y = layout.panel_top + 25
    for line in layout.body_lines:
        draw.text((PAD + 28, text_y), line, font=layout.body_font, fill=BODY_TEXT)
        text_y += layout.body_lh

    footer_y = layout.footer_y
    draw.line((PAD, footer_y, width - PAD, footer_y), fill=DIVIDER, width=2)
    draw.ellipse((PAD, footer_y + 30, PAD + 14, footer_y + 44), fill=accent)
    footer_max = width - PAD * 2 - 28
    draw.text((PAD + 28, footer_y + 23), fit_to_width(draw, footer_text, small_font, footer_max),
              font=small_font, fill=MUTED)

    return base.convert("RGB")


def render_png(**kwargs) -> bytes:
    import io

    buffer = io.BytesIO()
    render_announcement(**kwargs).save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def campaign_image_name(campaign_id: int) -> str:
    return f"campaign-{campaign_id:06d}-{secrets.token_hex(4)}.png"


def save_campaign_png(directory: Path, campaign_id: int, data: bytes) -> Path:
    """Write already-rendered PNG bytes under a unique, campaign-based name."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / campaign_image_name(campaign_id)
    path.write_bytes(data)
    return path


def save_campaign_image(directory: Path, campaign_id: int, **kwargs) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / campaign_image_name(campaign_id)
    render_announcement(**kwargs).save(path, "PNG", optimize=True)
    return path
