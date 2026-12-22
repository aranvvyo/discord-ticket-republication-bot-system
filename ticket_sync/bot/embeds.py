"""Discord embed builders for the ticket sync system.

Embeds are plain dicts so they work with discord.py's ``Embed.from_dict`` and with the fake
gateway in tests. All embeds share one identity: red accent, navy tint, generated graphic,
status word, footer and timestamp.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

BRAND_COLOR = 0xE63946
OK_COLOR = 0x2ECC71
WARN_COLOR = 0xF5B942
ERR_COLOR = 0xE63946
INFO_COLOR = 0x60A5FA

FOOTER_TEXT = "Discord Ticket Sync • Live Replication"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _base(title: str, description: str, color: int, *, image_filename: Optional[str] = None,
          fields: Optional[list[tuple[str, str, bool]]] = None,
          footer: Optional[str] = None) -> dict[str, Any]:
    embed: dict[str, Any] = {
        "title": title[:256],
        "description": description[:4096],
        "color": color,
        "timestamp": _now_iso(),
        "footer": {"text": (footer or FOOTER_TEXT)[:2048]},
        "fields": [
            {"name": name[:256], "value": (value or "—")[:1024], "inline": bool(inline)}
            for name, value, inline in (fields or [])
        ],
    }
    if image_filename:
        embed["image"] = {"url": f"attachment://{image_filename}"}
    return embed


def ticket_created_embed(*, ticket_name: str, source_channel_id: int, dest_channel_id: int,
                         image_filename: Optional[str] = None, server_name: str = "") -> dict:
    fields = [
        ("Source channel", f"`{source_channel_id}`", True),
        ("Destination channel", f"`{dest_channel_id}`", True),
        ("Status", "🟢 Live synchronization active", True),
    ]
    if server_name:
        fields.append(("Source server", server_name, True))
    return _base(
        f"Ticket replicated: #{ticket_name}",
        "Messages now sync in real time in both directions. "
        "Owner replies appear in the source ticket as **Owner** through this bot.",
        BRAND_COLOR, image_filename=image_filename, fields=fields,
    )


def sync_status_embed(*, title: str, description: str, status: str = "ok",
                      fields: Optional[list[tuple[str, str, bool]]] = None,
                      image_filename: Optional[str] = None) -> dict:
    color = {"ok": OK_COLOR, "connected": OK_COLOR, "synced": OK_COLOR,
             "warn": WARN_COLOR, "paused": WARN_COLOR}.get(status, ERR_COLOR if status in ("error", "failed") else INFO_COLOR)
    return _base(title, description, color, image_filename=image_filename, fields=fields)


def error_embed(*, title: str, message: str, image_filename: Optional[str] = None,
                fields: Optional[list[tuple[str, str, bool]]] = None) -> dict:
    return _base(f"⚠ {title}", message, ERR_COLOR, image_filename=image_filename, fields=fields)
