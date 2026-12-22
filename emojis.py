"""Emoji used in embeds, buttons and menus.

Custom server emoji are used when available. A custom emoji only renders for a bot that is a
member of the server that owns it, so at startup the bot checks each one with ``get_emoji``.
An emoji the bot cannot see falls back to its own Unicode symbol; the others keep working.
"""
from __future__ import annotations

import re

# name -> (custom emoji markup, Unicode fallback)
EMOJI: dict[str, tuple[str, str]] = {
    # core
    "loading": ("<a:loading:1576634168593481779>", "⏳"),
    "sparkles": ("<a:sparklesxx:1576633835523678258>", "✨"),
    "announcement": ("<:announcementxx:1576634714868031598>", "📣"),
    "giveaway": ("<:giveawayxx:1576633961566703778>", "🎁"),
    "no": ("<:noxx:1576634487763243118>", "❌"),
    "yes": ("<:yesxx:1576634418452365442>", "✅"),
    "ping": ("<a:pingxx:1576634054340517888>", "🔔"),
    # added in 2.3
    "fire": ("<:firexx:1576651574355173507>", "🔥"),
    "alert": ("<:alertxx:1576651221740032250>", "🚨"),
    "grow": ("<:growxx:1576651763644112916>", "📈"),
    "eye": ("<:eyexx:1576651851082895595>", "👁️"),
    "giveaway_anim": ("<a:giveawayemojixx:1576633733388312788>", "🎉"),
    "heart": ("<:heartxx:1576651439638450257>", "❤️"),
    "like": ("<:likexx:1576652175449522187>", "👍"),
    "dislike": ("<:dislikexx:1576652262518948072>", "👎"),
    "star": ("<:starxx:1576651311355666493>", "⭐"),
    "trophy": ("<:trophyxx:1576651671637987420>", "🏆"),
    "thunder": ("<:thunderxx:1576651971254030436>", "⚡"),
}

_MARKUP_RE = re.compile(r"^<(a?):(\w+):(\d+)>$")
_custom_enabled = True
_unavailable: set[str] = set()


def set_custom_enabled(enabled: bool) -> None:
    """Switch every custom emoji on or off (configuration switch)."""
    global _custom_enabled
    _custom_enabled = enabled


def custom_enabled() -> bool:
    return _custom_enabled


def set_unavailable(names) -> None:
    """Mark individual emoji the bot cannot see; they use their Unicode fallback."""
    global _unavailable
    _unavailable = {name for name in names if name in EMOJI}


def unavailable() -> frozenset[str]:
    return frozenset(_unavailable)


def emoji(name: str) -> str:
    """Markup for embed text, buttons and select options. Works in all three places."""
    custom, fallback = EMOJI[name]
    return custom if _custom_enabled and name not in _unavailable else fallback


def custom_ids() -> dict[str, int]:
    """Emoji name -> numeric ID for every custom emoji in the table."""
    ids = {}
    for name, (custom, _) in EMOJI.items():
        match = _MARKUP_RE.match(custom)
        if match:
            ids[name] = int(match.group(3))
    return ids
