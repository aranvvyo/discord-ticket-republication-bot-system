"""Image cards for the admin panel: dashboard overview and per-campaign status.

Built on the same measured-layout helpers as the announcement artwork. Text is sanitised
first, so no emoji reach the image (fonts cannot draw them); status words are plain text.
"""
from __future__ import annotations

import io
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter

from image_generator import (
    BG_BOTTOM, BG_TOP, CARD_FILL, CARD_OUTLINE, DEFAULT_ACCENT, MUTED, PAD, PANEL_FILL,
    PANEL_OUTLINE, WHITE, _text_width, fit_to_width, load_font, sanitize_text, wrap_text,
)

WIDTH = 1200
CARD_MARGIN = 38
INNER = WIDTH - PAD * 2

RED = (239, 68, 68)
AMBER = (245, 185, 66)
BLUE = (96, 165, 250)
BODY = (218, 231, 224)

STATUS_COLORS = {
    "queued": BLUE, "running": BLUE, "paused": AMBER,
    "completed": DEFAULT_ACCENT, "cancelled": RED, "draft": MUTED,
}
TILES = (
    ("sent", "SENT", DEFAULT_ACCENT),
    ("failed", "FAILED", RED),
    ("pending", "PENDING", BLUE),
    ("uncertain", "UNCERTAIN", AMBER),
    ("skipped", "SKIPPED", MUTED),
)


def _accent_rgb(hex_color: Optional[str]) -> tuple[int, int, int]:
    if not hex_color or len(hex_color.lstrip("#")) != 6:
        return DEFAULT_ACCENT
    value = hex_color.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _canvas(height: int, accent: tuple[int, int, int]) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    base = Image.new("RGBA", (WIDTH, height))
    gradient = ImageDraw.Draw(base)
    for y in range(height):
        t = y / max(1, height - 1)
        gradient.line([(0, y), (WIDTH, y)],
                      fill=tuple(int(BG_TOP[i] * (1 - t) + BG_BOTTOM[i] * t) for i in range(3)) + (255,))
    glow = Image.new("RGBA", (WIDTH, height), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((WIDTH - 560, -360, WIDTH + 180, 380), fill=accent + (60,))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(100)))
    draw = ImageDraw.Draw(base)
    draw.rounded_rectangle((CARD_MARGIN, CARD_MARGIN, WIDTH - CARD_MARGIN, height - CARD_MARGIN),
                           radius=38, fill=CARD_FILL, outline=CARD_OUTLINE, width=2)
    return base, draw


def _header(draw: ImageDraw.ImageDraw, label: str, guild_name: str, accent) -> None:
    small = load_font(22, bold=True)
    brand = load_font(24, bold=True)
    draw.rounded_rectangle((PAD, 86, PAD + 12, 130), radius=6, fill=accent)
    draw.text((PAD + 30, 86), label, font=small, fill=accent)
    left = PAD + 30 + _text_width(draw, label, small)
    name = fit_to_width(draw, sanitize_text(guild_name).replace("\n", " ") or "Server", brand,
                        WIDTH - PAD - left - 48)
    draw.text((WIDTH - PAD - _text_width(draw, name, brand), 91), name, font=brand, fill=MUTED)


def _progress(draw: ImageDraw.ImageDraw, x: int, y: int, width: int, percent: int, accent) -> None:
    height = 28
    draw.rounded_rectangle((x, y, x + width, y + height), radius=14, fill=(24, 44, 38, 255))
    fill = max(0, min(100, percent)) * width // 100
    if fill >= height:
        draw.rounded_rectangle((x, y, x + fill, y + height), radius=14, fill=accent)
    elif fill > 0:
        draw.rectangle((x, y, x + fill, y + height), fill=accent)


def _tiles(draw: ImageDraw.ImageDraw, x: int, y: int, counts: dict[str, int]) -> int:
    gap = 16
    width = (INNER - 56 - gap * (len(TILES) - 1)) // len(TILES)
    label_font = load_font(18, bold=True)
    value_font = load_font(42, bold=True)
    for index, (key, label, color) in enumerate(TILES):
        left = x + index * (width + gap)
        draw.rounded_rectangle((left, y, left + width, y + 104), radius=18,
                               fill=(18, 36, 31, 255), outline=PANEL_OUTLINE, width=2)
        draw.text((left + 18, y + 14), label, font=label_font, fill=color)
        draw.text((left + 18, y + 40), f"{counts.get(key, 0):,}", font=value_font, fill=WHITE)
    return y + 104


def _status_word(status: str) -> str:
    return status.upper()


def _accent_for(status: str):
    return STATUS_COLORS.get(status, MUTED)


def _to_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def render_dashboard(*, guild_name: str, active: Optional[dict], counts: Optional[dict],
                     recent: list[dict]) -> bytes:
    accent = DEFAULT_ACCENT
    title_font = load_font(58, bold=True)
    section_font = load_font(22, bold=True)
    row_font = load_font(26, bold=True)
    small_font = load_font(22)
    height_guess = 1100 + 62 * len(recent)
    base, draw = _canvas(height_guess, accent)

    _header(draw, "ANNOUNCEMENT CONTROL", guild_name, accent)
    draw.text((PAD, 150), "Dashboard", font=title_font, fill=WHITE)

    y = 262
    if active:
        counts = counts or {}
        total = active["total_recipients"]
        finished = sum(counts.get(k, 0) for k in ("sent", "failed", "uncertain", "skipped"))
        percent = 100 if total == 0 else round(finished * 100 / total)
        panel_h = 330
        draw.rounded_rectangle((PAD, y, WIDTH - PAD, y + panel_h), radius=24, fill=PANEL_FILL,
                               outline=PANEL_OUTLINE, width=2)
        status = _status_word(active["status"])
        draw.text((PAD + 28, y + 24), f"CAMPAIGN #{active['id']}  •  {status}",
                  font=section_font, fill=_accent_for(active["status"]))
        name = fit_to_width(draw, sanitize_text(active["title"]).replace("\n", " "), row_font, INNER - 56)
        draw.text((PAD + 28, y + 60), name, font=row_font, fill=WHITE)
        _progress(draw, PAD + 28, y + 118, INNER - 56 - 140, percent, accent)
        pct_text = f"{percent}%"
        draw.text((WIDTH - PAD - 28 - _text_width(draw, pct_text, title_font), y + 104), pct_text,
                  font=title_font, fill=WHITE)
        _tiles(draw, PAD + 28, y + 176, counts)
        y += panel_h
    else:
        draw.rounded_rectangle((PAD, y, WIDTH - PAD, y + 120), radius=24, fill=PANEL_FILL,
                               outline=PANEL_OUTLINE, width=2)
        draw.text((PAD + 28, y + 42), "No active campaign. Start one from the panel.",
                  font=row_font, fill=MUTED)
        y += 120

    y += 44
    draw.text((PAD, y), "RECENT CAMPAIGNS", font=section_font, fill=accent)
    y += 40
    if not recent:
        draw.text((PAD, y + 8), "No campaigns yet.", font=small_font, fill=MUTED)
        y += 60
    for campaign in recent:
        row_h = 52
        draw.rounded_rectangle((PAD, y, WIDTH - PAD, y + row_h), radius=16, fill=PANEL_FILL,
                               outline=PANEL_OUTLINE, width=1)
        draw.text((PAD + 22, y + 12), f"#{campaign['id']}", font=small_font, fill=MUTED)
        status_text = _status_word(campaign["status"])
        status_w = _text_width(draw, status_text, section_font)
        right = WIDTH - PAD - 22
        draw.text((right - status_w, y + 14), status_text, font=section_font,
                  fill=_accent_for(campaign["status"]))
        count_text = f"{campaign['total_recipients']:,} recipients"
        count_w = _text_width(draw, count_text, small_font)
        draw.text((right - status_w - 40 - count_w, y + 14), count_text, font=small_font, fill=MUTED)
        title_left = PAD + 110
        title_max = right - status_w - 40 - count_w - title_left - 40
        draw.text((title_left, y + 12),
                  fit_to_width(draw, sanitize_text(campaign["title"]).replace("\n", " "), small_font, title_max),
                  font=small_font, fill=WHITE)
        y += row_h + 10

    footer_y = y + 30
    draw.line((PAD, footer_y, WIDTH - PAD, footer_y), fill=(39, 75, 59), width=2)
    draw.text((PAD, footer_y + 18), "Only admins can see this panel", font=small_font, fill=MUTED)
    final_h = footer_y + 98
    # The guess above was generous; crop the canvas to the real content height.
    return _to_png(base.crop((0, 0, WIDTH, final_h)))


def render_campaign(*, guild_name: str, campaign: dict, counts: dict[str, int],
                    reasons: list[tuple[str, int]]) -> bytes:
    accent = _accent_rgb(campaign.get("color"))
    title_font = load_font(44, bold=True)
    section_font = load_font(22, bold=True)
    body_font = load_font(26)
    small_font = load_font(22)
    total = campaign["total_recipients"]
    finished = sum(counts.get(k, 0) for k in ("sent", "failed", "uncertain", "skipped"))
    percent = 100 if total == 0 else round(finished * 100 / total)
    reason_lines = []
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    for reason, count in reasons[:4]:
        text = f"{count:,} × {sanitize_text(reason).replace(chr(10), ' ')}"
        reason_lines.extend(wrap_text(probe, text, body_font, INNER - 56))
    height = 900 + 40 * len(reason_lines)
    base, draw = _canvas(height, accent)

    _header(draw, "CAMPAIGN STATUS", guild_name, accent)
    draw.text((PAD, 150), fit_to_width(draw, f"Campaign #{campaign['id']}", title_font, INNER),
              font=title_font, fill=WHITE)
    draw.text((PAD, 210), fit_to_width(draw, sanitize_text(campaign["title"]).replace("\n", " "),
                                       body_font, INNER), font=body_font, fill=BODY)
    draw.text((PAD, 262), _status_word(campaign["status"]), font=section_font,
              fill=_accent_for(campaign["status"]))

    y = 318
    draw.rounded_rectangle((PAD, y, WIDTH - PAD, y + 252), radius=24, fill=PANEL_FILL,
                           outline=PANEL_OUTLINE, width=2)
    _progress(draw, PAD + 28, y + 30, INNER - 56 - 140, percent, accent)
    pct_text = f"{percent}%"
    draw.text((WIDTH - PAD - 28 - _text_width(draw, pct_text, title_font), y + 14), pct_text,
              font=title_font, fill=WHITE)
    draw.text((PAD + 28, y + 78), f"{finished:,} of {total:,} finished", font=small_font, fill=MUTED)
    _tiles(draw, PAD + 28, y + 122, counts)
    y += 252 + 36

    draw.text((PAD, y), "DELIVERY DETAILS", font=section_font, fill=accent)
    y += 40
    delay_text = f"Delay {campaign['delay_seconds']}s between attempts"
    draw.text((PAD, y), delay_text, font=small_font, fill=MUTED)
    y += 40
    if reason_lines:
        draw.text((PAD, y), "TOP REASONS", font=section_font, fill=MUTED)
        y += 40
        for line in reason_lines:
            draw.text((PAD, y), line, font=body_font, fill=BODY)
            y += 40
    else:
        draw.text((PAD, y), "No failures recorded.", font=body_font, fill=MUTED)
        y += 40

    footer_y = y + 30
    draw.line((PAD, footer_y, WIDTH - PAD, footer_y), fill=(39, 75, 59), width=2)
    draw.text((PAD, footer_y + 18),
              "Uncertain = Discord may have delivered it. Never resent automatically.",
              font=small_font, fill=MUTED)
    return _to_png(base.crop((0, 0, WIDTH, footer_y + 98)))
