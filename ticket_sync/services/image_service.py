"""Pillow graphics for the dashboard and Discord embeds.

Visual identity: deep navy cards with a red accent. Each image is cached on disk by a hash of
its content, so the same status graphic is never rendered twice (and never per message).
Rendering reuses the font loader and text helpers of the existing announcement bot, so the
whole repository keeps one visual style and one font fallback chain.
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFilter

from image_generator import _text_width, fit_to_width, load_font, sanitize_text, wrap_text

WIDTH = 1200
HEIGHT = 420
MARGIN = 34
PAD = 64

NAVY_TOP = (12, 22, 46)
NAVY_BOTTOM = (6, 11, 26)
CARD_FILL = (15, 26, 52, 240)
CARD_OUTLINE = (40, 60, 104, 255)
RED = (230, 57, 70)
GREEN = (46, 204, 113)
AMBER = (245, 185, 66)
BLUE = (96, 165, 250)
WHITE = (242, 246, 255)
MUTED = (150, 166, 200)
TILE_FILL = (20, 34, 66, 255)

MAX_CACHED_IMAGES = 200  # oldest generated PNGs are deleted above this cap

KIND_LABELS = {
    "status": "BOT STATUS",
    "ticket": "TICKET REPLICATED",
    "sync": "SYNC STATUS",
    "error": "SYNC ALERT",
    "stats": "DASHBOARD STATISTICS",
}

STATUS_COLORS = {
    "ok": GREEN, "connected": GREEN, "synced": GREEN, "active": GREEN, "completed": GREEN,
    "created": RED, "info": BLUE, "paused": AMBER, "warning": AMBER, "pending": AMBER,
    "error": RED, "failed": RED, "disconnected": RED, "dead": RED,
}


class ImageService:
    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._memo: dict[str, Path] = {}

    # ------------------------------------------------------------------ public API
    def generate(self, kind: str, title: str, subtitle: str = "", *, status: str = "ok",
                 metrics: Optional[dict[str, Any]] = None) -> Path:
        """Return the path of a cached PNG for this content, rendering it on first use."""
        kind = kind if kind in KIND_LABELS else "status"
        metrics = metrics or {}
        key_source = json.dumps(
            [kind, title, subtitle, status, sorted((str(k), str(v)) for k, v in metrics.items())],
            ensure_ascii=False,
        )
        key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()[:20]
        filename = f"{kind}-{key}.png"
        with self._lock:
            cached = self._memo.get(filename)
            if cached is not None and cached.is_file():
                return cached
            path = self.directory / filename
            if path.is_file():
                self._memo[filename] = path
                return path
            image = self.render(kind, title, subtitle, status=status, metrics=metrics)
            tmp = path.with_suffix(".tmp")
            image.save(tmp, format="PNG", optimize=True)
            tmp.replace(path)
            self._memo[filename] = path
            self._prune_cache(keep=filename)
            return path

    def _prune_cache(self, keep: str) -> None:
        cap = max(1, int(MAX_CACHED_IMAGES))
        images = self.list_images()  # newest first
        if len(images) <= cap:
            return
        for old in images[cap:]:
            if old.name == keep:
                continue
            try:
                old.unlink()
                self._memo.pop(old.name, None)
            except OSError:
                pass

    def render(self, kind: str, title: str, subtitle: str = "", *, status: str = "ok",
               metrics: Optional[dict[str, Any]] = None) -> Image.Image:
        metrics = metrics or {}
        status = (status or "info").lower()
        accent = STATUS_COLORS.get(status, BLUE)
        label = KIND_LABELS.get(kind, KIND_LABELS["status"])
        title = sanitize_text(title).replace("\n", " ").strip() or "Ticket Sync"
        subtitle = " ".join(sanitize_text(subtitle).split()) or "Discord ticket replication"

        base = Image.new("RGBA", (WIDTH, HEIGHT), NAVY_BOTTOM + (255,))
        gradient = ImageDraw.Draw(base)
        for y in range(HEIGHT):
            t = y / (HEIGHT - 1)
            gradient.line(
                [(0, y), (WIDTH, y)],
                fill=tuple(int(NAVY_TOP[i] * (1 - t) + NAVY_BOTTOM[i] * t) for i in range(3)) + (255,),
            )
        glow = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((WIDTH - 520, -320, WIDTH + 160, 360), fill=RED + (70,))
        base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(95)))
        draw = ImageDraw.Draw(base)

        draw.rounded_rectangle(
            (MARGIN, MARGIN, WIDTH - MARGIN, HEIGHT - MARGIN), radius=34,
            fill=CARD_FILL, outline=CARD_OUTLINE, width=2,
        )
        draw.rounded_rectangle((PAD, PAD + 6, PAD + 8, HEIGHT - PAD - 30), radius=4, fill=RED)

        left = PAD + 34
        right = WIDTH - PAD
        small = load_font(20, bold=True)
        draw.text((left, PAD), label, font=small, fill=RED)

        # Status pill (top right)
        status_text = status.upper()
        pill_font = load_font(18, bold=True)
        pill_w = int(_text_width(draw, status_text, pill_font)) + 46
        pill_x = right - pill_w
        draw.rounded_rectangle((pill_x, PAD - 4, right, PAD + 30), radius=17,
                               fill=tuple(int(c * 0.22) for c in accent) + (255,),
                               outline=accent, width=2)
        draw.ellipse((pill_x + 14, PAD + 8, pill_x + 24, PAD + 18), fill=accent)
        draw.text((pill_x + 32, PAD + 3), status_text, font=pill_font, fill=accent)

        # Title
        title_font = load_font(50, bold=True)
        title_width = right - left - (pill_w + 24 if len(title) < 30 else 0)
        title_lines = wrap_text(draw, title, title_font, max(320, title_width))[:2]
        if len(title_lines) == 1 and len(wrap_text(draw, title, title_font, max(320, title_width))) > 1:
            title_lines[0] = fit_to_width(draw, title, title_font, max(320, title_width)) + "…"
        y = PAD + 44
        for line in title_lines:
            draw.text((left, y), line, font=title_font, fill=WHITE)
            y += 58

        # Subtitle
        sub_font = load_font(24)
        for line in wrap_text(draw, subtitle, sub_font, right - left)[:2]:
            draw.text((left, y + 4), line, font=sub_font, fill=MUTED)
            y += 34
        y += 14

        # Metric tiles (up to 4)
        if metrics:
            items = list(metrics.items())[:4]
            gap = 16
            tile_w = (right - left - gap * (len(items) - 1)) // len(items)
            tile_h = 82
            tile_top = min(y, HEIGHT - PAD - 34 - tile_h - 22)
            mono = load_font(30, bold=True)
            lab = load_font(16, bold=True)
            for index, (name, value) in enumerate(items):
                x = left + index * (tile_w + gap)
                draw.rounded_rectangle((x, tile_top, x + tile_w, tile_top + tile_h), radius=16,
                                       fill=TILE_FILL, outline=CARD_OUTLINE, width=2)
                draw.text((x + 18, tile_top + 12), sanitize_text(str(name)).upper()[:18],
                          font=lab, fill=MUTED)
                draw.text((x + 18, tile_top + 34),
                          fit_to_width(draw, sanitize_text(str(value)), mono, tile_w - 36),
                          font=mono, fill=WHITE)

        # Footer
        footer_font = load_font(16, bold=True)
        footer = "DISCORD TICKET SYNC  •  LIVE REPLICATION  •  ADMIN PANEL"
        draw.line((left, HEIGHT - PAD - 4, right, HEIGHT - PAD - 4), fill=(34, 52, 92), width=1)
        draw.text((left, HEIGHT - PAD + 10), footer, font=footer_font, fill=MUTED)
        return base.convert("RGB")

    def list_images(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
