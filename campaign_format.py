"""Pure formatting helpers for campaign status displays (no discord.py import)."""
from __future__ import annotations

from database import DELAY_CHOICES
from emojis import emoji

STATUS_NAMES = {
    "draft": "Draft",
    "queued": "Queued",
    "running": "Sending",
    "paused": "Paused",
    "completed": "Completed",
    "cancelled": "Cancelled",
}
STATUS_ICONS = {
    "draft": "📝",
    "queued": "🕒",
    "running": "loading",   # emoji-table name
    "paused": "⏸️",
    "completed": "trophy",
    "cancelled": "no",
}
FINISHED_STATES = ("sent", "failed", "uncertain", "skipped")


def status_icon(status: str) -> str:
    """Icon for a status: server emoji markup when available, otherwise Unicode. Safe for buttons,
    embed text and select options."""
    icon = STATUS_ICONS.get(status, "")
    return emoji(icon) if icon in ("loading", "yes", "no", "trophy", "alert") else icon


def status_label(status: str) -> str:
    icon = status_icon(status)
    name = STATUS_NAMES.get(status, status.title())
    return f"{icon} {name}" if icon else name


def finished_count(counts: dict[str, int]) -> int:
    return sum(counts.get(state, 0) for state in FINISHED_STATES)


def progress_percent(counts: dict[str, int], total: int) -> int:
    if total <= 0:
        return 100
    return min(100, round(finished_count(counts) * 100 / total))


def progress_bar(percent: int, width: int = 14) -> str:
    percent = max(0, min(100, percent))
    filled = round(width * percent / 100)
    return "▰" * filled + "▱" * (width - filled)


def estimate_duration(pending: int, delay_seconds: int) -> str:
    """Rough lower bound: the configured pause between attempts only, not Discord latency."""
    seconds = pending * delay_seconds
    if seconds < 60:
        return f"about {seconds}s"
    if seconds < 3600:
        return f"about {round(seconds / 60)} min"
    return f"about {seconds / 3600:.1f} h"


def delay_choice_label(seconds: int) -> str:
    if seconds not in DELAY_CHOICES:
        raise ValueError(seconds)
    return f"{seconds} seconds"


def short_time(iso_text: str | None) -> str:
    """'2026-11-29T10:00:00+00:00' -> '2026-11-29 10:00 UTC'. Empty values become a dash."""
    if not iso_text:
        return "—"
    return iso_text[:16].replace("T", " ") + " UTC"
