"""Input validation and permission rules. No discord.py imports, so these are unit-testable."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional

from database import DELAY_CHOICES

MAX_TITLE = 100
MAX_MESSAGE = 3500
MAX_MESSAGE_LINES = 80  # keeps the rendered artwork a bounded height
MAX_FOOTER = 100
DEFAULT_COLOR = "#20C879"

COLOR_PRESETS = {
    "Emerald": "#20C879",
    "Ocean": "#3B82F6",
    "Gold": "#F5B942",
    "Ruby": "#EF4444",
    "Violet": "#8B5CF6",
}

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


class ValidationError(ValueError):
    """A problem with administrator input. The message is safe to show to the administrator."""


def _strip_control(text: str, keep_newlines: bool) -> str:
    out = []
    for ch in unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n" and keep_newlines:
            out.append(ch)
        elif ch in "\t\n":
            out.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    return "".join(out)


def clean_title(value: str) -> str:
    text = " ".join(_strip_control(value, keep_newlines=False).split())
    if not text:
        raise ValidationError("The announcement title cannot be empty.")
    if len(text) > MAX_TITLE:
        raise ValidationError(f"The title must be {MAX_TITLE} characters or fewer.")
    return text


def clean_message(value: str) -> str:
    text = _strip_control(value, keep_newlines=True).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        raise ValidationError("The announcement message cannot be empty.")
    if len(text) > MAX_MESSAGE:
        raise ValidationError(f"The message must be {MAX_MESSAGE:,} characters or fewer.")
    if text.count("\n") + 1 > MAX_MESSAGE_LINES:
        raise ValidationError(f"The message can have at most {MAX_MESSAGE_LINES} lines.")
    return text


def clean_footer(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(_strip_control(value, keep_newlines=False).split())
    if not text:
        return None
    if len(text) > MAX_FOOTER:
        raise ValidationError(f"The footer must be {MAX_FOOTER} characters or fewer.")
    return text


def parse_hex_color(value: Optional[str], default: str = DEFAULT_COLOR) -> str:
    if not value:
        return default
    match = _HEX_RE.match(value.strip())
    if not match:
        raise ValidationError("Colour must be a six-digit hex value such as #20C879.")
    return "#" + match.group(1).upper()


def parse_delay(value: object) -> int:
    try:
        seconds = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValidationError("Delay must be 5, 10 or 15 seconds.") from None
    if seconds not in DELAY_CHOICES:
        raise ValidationError("Delay must be 5, 10 or 15 seconds.")
    return seconds


def parse_campaign_id(value: object) -> int:
    try:
        campaign_id = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValidationError("Campaign ID must be a whole number.") from None
    if campaign_id <= 0:
        raise ValidationError("Campaign ID must be a positive number.")
    return campaign_id


def is_admin(*, administrator: bool, manage_guild: bool, user_id: int,
             owner_ids: Iterable[int]) -> bool:
    """Who may operate the announcement panel: Administrator, Manage Server, or a listed owner."""
    return bool(administrator or manage_guild or user_id in set(owner_ids))


MAX_PREFIX = 5


def validate_prefix(value: Optional[str]) -> str:
    text = (value or "").strip()
    if not 1 <= len(text) <= MAX_PREFIX:
        raise ValidationError(f"The prefix must be 1–{MAX_PREFIX} characters.")
    if any(ch.isspace() for ch in text) or any(ch in text for ch in "<>@`#"):
        raise ValidationError("The prefix cannot contain spaces, mentions, backticks or '#', '<' or '>'.")
    return text


def access_level(*, administrator: bool, manage_guild: bool, user_id: int, role_ids: Iterable[int],
                 guild_owner_id: Optional[int], global_owner_ids: Iterable[int],
                 owner_role_ids: Iterable[int], admin_role_ids: Iterable[int]) -> Optional[str]:
    """Return 'owner', 'admin' or None.

    owner: Administrator, the server owner, a global owner, or a role in owner_role_ids.
           Owners can change settings (prefix, roles).
    admin: Manage Server, or a role in admin_role_ids. Admins can use every command and the panel.
    None:  no access.
    """
    roles = set(role_ids)
    if (administrator or user_id == guild_owner_id or user_id in set(global_owner_ids)
            or roles & set(owner_role_ids)):
        return "owner"
    if manage_guild or roles & set(admin_role_ids):
        return "admin"
    return None


# ---------------------------------------------------------------- message links
_MESSAGE_LINK_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d{15,25})/(\d{15,25})/(\d{15,25})",
    re.IGNORECASE,
)
MAX_SOURCE_ATTACHMENTS = 4
MAX_SOURCE_ATTACHMENT_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class MessageLink:
    guild_id: int
    channel_id: int
    message_id: int


def parse_message_link(text: Optional[str]) -> MessageLink:
    """Extract the first Discord server message link from text."""
    match = _MESSAGE_LINK_RE.search(text or "")
    if not match:
        raise ValidationError(
            "That is not a server message link. In Discord: right-click (or long-press) a message, "
            "then **Copy Message Link**."
        )
    guild_id, channel_id, message_id = (int(g) for g in match.groups())
    return MessageLink(guild_id, channel_id, message_id)


def split_title_body(text: str) -> tuple[str, str]:
    """Turn copied message text into (title, body).

    A first line of at most MAX_TITLE characters followed by more text becomes the title.
    Otherwise the title is 'Announcement' and the whole text is the body.
    """
    text = clean_message(text)
    lines = text.split("\n")
    first = re.sub(r"^[#>*_~`\s]+|[*_~`\s]+$", "", lines[0])
    rest = "\n".join(lines[1:]).strip()
    if first and rest and len(first) <= MAX_TITLE:
        return first, rest
    return "Announcement", text


# ---------------------------------------------------------------- YouTube and link buttons
from urllib.parse import parse_qs, urlparse  # noqa: E402  (kept next to the code that uses it)

MAX_URL = 400
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
             "youtube-nocookie.com", "www.youtube-nocookie.com"}
_YT_PATH_KINDS = ("shorts", "live", "embed", "v")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\[\]\"']+", re.IGNORECASE)


def _youtube_time(query: dict[str, list[str]]) -> Optional[int]:
    raw = (query.get("t") or query.get("start") or [""])[0].lower().rstrip("s")
    if raw.isdigit() and 0 < int(raw) < 86400 * 2:
        return int(raw)
    return None


def parse_youtube_url(text: Optional[str]) -> str:
    """Return a clean ``https://www.youtube.com/watch?v=ID`` link for any YouTube video URL.

    Accepts watch, youtu.be, shorts, live and embed links (with or without ``https://``) and keeps
    a start time. Playlists and channel pages are rejected, because the button must open one video.
    """
    raw = (text or "").strip().strip("<>")
    if not raw:
        raise ValidationError("Enter a YouTube link.")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        raise ValidationError("That is not a valid YouTube link.") from None
    host = (parsed.hostname or "").lower()
    query = parse_qs(parsed.query)
    video_id: Optional[str] = None
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
    elif host in _YT_HOSTS:
        parts = [p for p in parsed.path.split("/") if p]
        if parts and parts[0] == "watch":
            video_id = (query.get("v") or [""])[0]
        elif len(parts) >= 2 and parts[0] in _YT_PATH_KINDS:
            video_id = parts[1]
    else:
        raise ValidationError("That is not a YouTube link (youtube.com or youtu.be).")
    if not video_id or not _YT_ID_RE.match(video_id):
        raise ValidationError("That YouTube link does not point to one video.")
    url = f"https://www.youtube.com/watch?v={video_id}"
    start = _youtube_time(query)
    return f"{url}&t={start}s" if start else url


def find_youtube_url(text: Optional[str]) -> Optional[str]:
    """First valid YouTube video link inside free text, or None."""
    for match in _URL_IN_TEXT_RE.finditer(text or ""):
        try:
            return parse_youtube_url(match.group(0).rstrip(".,;!?"))
        except ValidationError:
            continue
    return None


def parse_announcement_url(text: Optional[str]) -> Optional[str]:
    """Optional https link for the *Open Announcement* button. Empty means no link."""
    raw = (text or "").strip().strip("<>")
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        raise ValidationError("That is not a valid link.") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "." not in parsed.hostname:
        raise ValidationError("The announcement link must be a web link such as https://discord.com/channels/…")
    if len(raw) > MAX_URL:
        raise ValidationError(f"The link must be {MAX_URL} characters or fewer.")
    return raw


# ---------------------------------------------------------------- durations (mute)
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 28 * 86400  # Discord's timeout ceiling
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_DURATION_PART_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_DURATION_FULL_RE = re.compile(r"^(?:\d+\s*[smhdw]\s*)+$", re.IGNORECASE)


def is_duration(text: str) -> bool:
    return bool(_DURATION_FULL_RE.match((text or "").strip()))


def parse_duration(text: Optional[str]) -> int:
    """'30m', '1h', '2h30m', '1d', '1w' -> seconds. Raises ValidationError outside 10s..28d."""
    raw = (text or "").strip().lower()
    if not _DURATION_FULL_RE.match(raw):
        raise ValidationError("Use a duration like `10m`, `1h`, `2h30m` or `1d`.")
    seconds = sum(int(n) * _DURATION_UNITS[u] for n, u in _DURATION_PART_RE.findall(raw))
    if seconds < MIN_TIMEOUT_SECONDS:
        raise ValidationError(f"The shortest mute is {MIN_TIMEOUT_SECONDS} seconds.")
    if seconds > MAX_TIMEOUT_SECONDS:
        raise ValidationError("Discord allows a mute of at most 28 days (`28d`).")
    return seconds


def format_duration(seconds: int) -> str:
    seconds = int(seconds)
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts) or "0s"


# ---------------------------------------------------------------- purge
MAX_PURGE = 1000


def parse_purge_amount(text: Optional[str]) -> Optional[int]:
    """A count from 1 to MAX_PURGE, or None for ``all`` / ``max`` (everything that can be deleted)."""
    raw = (text or "").strip().lower()
    if raw in ("all", "max"):
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationError(f"Use a number from 1 to {MAX_PURGE:,}, or `all`.")
    amount = int(raw)
    if amount > MAX_PURGE:
        raise ValidationError(f"At most {MAX_PURGE:,} messages at once. Use `all` to clear everything that can be deleted.")
    return amount


# ---------------------------------------------------------------- mass DM
MASS_HARD_LIMIT = 100  # ceiling for MASS_MAX_AMOUNT in the configuration


@dataclass(frozen=True)
class MassArgs:
    target: object | None
    amount: Optional[int]
    message: str


def parse_mass_args(text: Optional[str], resolve) -> MassArgs:
    """Split ``,mass`` arguments in any order of the first two words.

    ``resolve(word)`` returns a member object (or None). A short whole number is the amount,
    a word that resolves to a member is the target, and everything after those is the message.
    Anything missing comes back as None / "" so the command can ask for it.
    """
    words = (text or "").split()
    target = None
    amount: Optional[int] = None
    used = 0
    for word in words[:2]:
        if amount is None and word.isdigit() and len(word) <= 3:
            amount = int(word)
            used += 1
            continue
        if target is None:
            found = resolve(word)
            if found is not None:
                target = found
                used += 1
                continue
        break
    message = " ".join(words[used:]).strip()
    return MassArgs(target, amount, message)
