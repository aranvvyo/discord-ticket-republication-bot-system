"""Pure text builders for the plain-text and YouTube announcement formats (no discord.py import)."""
from __future__ import annotations

from typing import Optional

MESSAGE_LIMIT = 2000      # Discord's limit for the text of one message
FORMAT_NAMES = {"image": "Image card", "text": "Plain text", "youtube": "YouTube link"}
FORMAT_DETAILS = {
    "image": "A designed image card with your text, sent inside an embed.",
    "text": "A normal text message with no image. Fast and light.",
    "youtube": "A YouTube video with two buttons: **Open YouTube** and **Open Announcement**.",
}


def format_name(fmt: Optional[str]) -> str:
    return FORMAT_NAMES.get(fmt or "image", "Image card")


def build_plain_text(title: str, message: str, footer: Optional[str], guild_name: str,
                     ping_line: Optional[str] = None) -> str:
    """The full text of a plain-text announcement."""
    lines = []
    if ping_line:
        lines += [ping_line, ""]
    lines += [f"**{title}**", "", message, "", f"-# {footer or 'Official announcement'} · {guild_name}"]
    return "\n".join(lines)


def fits_in_message(text: str) -> bool:
    return len(text) <= MESSAGE_LIMIT


def youtube_content(youtube_url: str, ping_line: Optional[str] = None) -> str:
    """Message text for a YouTube announcement. The bare link lets Discord show the video player."""
    return f"{ping_line}\n{youtube_url}" if ping_line else youtube_url
