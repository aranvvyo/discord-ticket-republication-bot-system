"""Gateway interface between the sync logic and Discord.

The sync engine only talks to this interface. ``DiscordGateway`` in ``discord_gateway.py``
implements it with discord.py; the tests use a fake implementation. This keeps every sync
rule testable without a live Discord connection.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

MARKER_PREFIX = "[tsync:"
WEBHOOK_NAME = "TicketSync"


def channel_marker(source_channel_id: int) -> str:
    return f"{MARKER_PREFIX}{source_channel_id}]"


class GatewayError(RuntimeError):
    """Raised by a gateway when Discord rejects an operation."""


@dataclass
class AttachmentInfo:
    filename: str
    url: str = ""
    size: int = 0
    content_type: str = ""
    data: Optional[bytes] = None


@dataclass
class MessageInfo:
    message_id: int
    channel_id: int
    guild_id: Optional[int]
    author_id: int
    author_name: str
    author_display_name: str
    author_avatar_url: Optional[str] = None
    is_bot: bool = False
    is_webhook: bool = False
    content: str = ""
    embeds: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[AttachmentInfo] = field(default_factory=list)
    reference_message_id: Optional[int] = None


@dataclass
class SentMessage:
    message_id: int
    channel_id: int
    used_webhook: bool = False


@dataclass
class ChannelInfo:
    channel_id: int
    guild_id: int
    name: str
    category_id: Optional[int] = None
    channel_type: str = "text"  # text | thread | forum | other
    topic: Optional[str] = None
    is_thread: bool = False
    parent_id: Optional[int] = None


@dataclass
class GuildInfo:
    guild_id: int
    name: str
    connected: bool = True


@dataclass
class BotIdentity:
    user_id: int
    username: str
    avatar_url: Optional[str] = None


@dataclass
class PermissionCheck:
    name: str
    ok: bool
    detail: str = ""


class Gateway(ABC):
    """Discord operations used by the ticket sync engine."""

    @abstractmethod
    async def bot_identity(self) -> Optional[BotIdentity]: ...

    @abstractmethod
    async def get_guild(self, guild_id: int) -> Optional[GuildInfo]: ...

    @abstractmethod
    async def get_channel(self, guild_id: int, channel_id: int) -> Optional[ChannelInfo]: ...

    @abstractmethod
    async def list_category_channels(self, guild_id: int, category_id: int) -> list[ChannelInfo]: ...

    @abstractmethod
    async def find_channel_by_marker(self, guild_id: int, category_id: int,
                                     marker: str) -> Optional[ChannelInfo]: ...

    @abstractmethod
    async def create_channel(self, guild_id: int, category_id: int, name: str, marker: str,
                             source: Optional[ChannelInfo] = None,
                             channel_type: str = "text") -> ChannelInfo: ...

    @abstractmethod
    async def create_source_channel(self, guild_id: int, category_id: int, name: str) -> ChannelInfo:
        """Create a plain text channel in the source category (panel test ticket)."""

    @abstractmethod
    async def delete_channel(self, guild_id: int, channel_id: int) -> bool: ...

    @abstractmethod
    async def rename_channel(self, guild_id: int, channel_id: int, name: str) -> bool: ...

    @abstractmethod
    async def copy_permissions(self, source_guild_id: int, source_channel_id: int,
                               dest_guild_id: int, dest_channel_id: int) -> bool: ...

    @abstractmethod
    async def create_thread(self, guild_id: int, parent_channel_id: int, name: str,
                            marker: str) -> Optional[ChannelInfo]: ...

    @abstractmethod
    async def send_message(self, guild_id: int, channel_id: int, content: str = "", *,
                           embeds: Optional[list[dict]] = None,
                           files: Optional[list[tuple[str, bytes]]] = None,
                           username: Optional[str] = None,
                           avatar_url: Optional[str] = None) -> SentMessage: ...

    @abstractmethod
    async def edit_message(self, guild_id: int, channel_id: int, message_id: int,
                           content: str, embeds: Optional[list[dict]] = None) -> bool: ...

    @abstractmethod
    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> bool: ...

    @abstractmethod
    async def get_message(self, guild_id: int, channel_id: int,
                          message_id: int) -> Optional[MessageInfo]: ...

    @abstractmethod
    async def download_attachment(self, url: str, max_bytes: int) -> Optional[bytes]: ...

    @abstractmethod
    async def member_avatar_url(self, guild_id: int, user_id: int) -> Optional[str]: ...

    @abstractmethod
    async def permissions(self, guild_id: int, category_id: Optional[int]) -> list[PermissionCheck]: ...

    async def connection_status(self) -> dict[str, Any]:
        """Live gateway heartbeat and event state used by the Real-Time Monitor."""
        return {"connected": False, "heartbeat_status": "unavailable", "latency_ms": None,
                "last_event_type": None, "last_event_at": None, "intents": {}}
