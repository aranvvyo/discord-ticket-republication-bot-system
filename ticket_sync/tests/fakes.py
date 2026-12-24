"""Fake Discord gateway used by the ticket sync tests.

It implements the full Gateway interface in memory: channels, categories, threads, webhooks
and messages. It also supports targeted failures so retry and error paths can be tested.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ticket_sync.bot.gateway import (
    AttachmentInfo, BotIdentity, ChannelInfo, Gateway, GatewayError, GuildInfo, MessageInfo,
    PermissionCheck, SentMessage,
)

PERMISSION_KEYS = (
    "view_channel", "send_messages", "manage_channels", "manage_messages",
    "read_message_history", "manage_webhooks", "manage_threads", "embed_links", "attach_files",
)


@dataclass
class SentRecord:
    guild_id: int
    channel_id: int
    message_id: int
    content: str
    embeds: list[dict] = field(default_factory=list)
    files: list[tuple[str, bytes]] = field(default_factory=list)
    username: Optional[str] = None
    avatar_url: Optional[str] = None
    used_webhook: bool = False
    edited_content: Optional[str] = None
    edited_embeds: Optional[list[dict]] = None


class FakeGateway(Gateway):
    def __init__(self) -> None:
        self._next_id = 800000
        self.guilds: dict[int, str] = {1001: "Source Server", 2001: "Destination Server"}
        self.channels: dict[int, ChannelInfo] = {
            1002: ChannelInfo(1002, 1001, "Source Tickets", category_id=None, channel_type="category"),
            2002: ChannelInfo(2002, 2001, "Destination Tickets", category_id=None, channel_type="category"),
        }
        self.messages: dict[int, dict[int, SentRecord]] = {}
        self.known_messages: dict[tuple[int, int], MessageInfo] = {}
        self.identity: Optional[BotIdentity] = BotIdentity(
            user_id=999, username="TicketSyncBot", avatar_url="https://cdn.example/bot.png",
        )
        self.avatars: dict[tuple[int, int], str] = {
            (2001, 5005): "https://cdn.example/owner.png",
            (1001, 5005): "https://cdn.example/owner.png",
        }
        self.downloads: dict[str, bytes] = {}
        # Failure switches
        self.fail_send_channels: set[int] = set()
        self.fail_edit_channels: set[int] = set()
        self.fail_delete_channels: set[int] = set()
        self.fail_channel_deletes: set[int] = set()
        self.fail_create_channels: bool = False
        self.fail_source_create: bool = False
        self.fail_permissions: bool = False
        self.fail_webhook_channels: set[int] = set()
        self.fail_guilds: set[int] = set()
        self.missing_permissions: set[str] = set()
        self.permission_overwrites: dict[int, dict] = {}
        self.copy_calls: list[tuple[int, int, int, int]] = []
        self.deleted_channels_log: list[tuple[int, int]] = []
        self.renamed_channels_log: list[tuple[int, int, str]] = []

    # ------------------------------------------------------------------ helpers
    def new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def add_channel(self, guild_id: int, name: str, category_id: Optional[int] = None,
                    channel_type: str = "text", topic: Optional[str] = None,
                    is_thread: bool = False, parent_id: Optional[int] = None) -> ChannelInfo:
        info = ChannelInfo(self.new_id(), guild_id, name, category_id=category_id,
                           channel_type=channel_type, topic=topic, is_thread=is_thread,
                           parent_id=parent_id)
        self.channels[info.channel_id] = info
        return info

    def add_category(self, guild_id: int, name: str) -> ChannelInfo:
        return self.add_channel(guild_id, name, channel_type="category")

    def messages_in(self, channel_id: int) -> list[SentRecord]:
        return list(self.messages.get(channel_id, {}).values())

    def texts_in(self, channel_id: int) -> list[str]:
        return [record.content for record in self.messages_in(channel_id)]

    def channel_named(self, guild_id: int, name: str) -> list[ChannelInfo]:
        return [c for c in self.channels.values() if c.guild_id == guild_id and c.name == name]

    # ------------------------------------------------------------------ Gateway API
    async def bot_identity(self) -> Optional[BotIdentity]:
        return self.identity

    async def get_guild(self, guild_id: int) -> Optional[GuildInfo]:
        if guild_id in self.fail_guilds or guild_id not in self.guilds:
            return None
        return GuildInfo(guild_id, self.guilds[guild_id], True)

    async def get_channel(self, guild_id: int, channel_id: int) -> Optional[ChannelInfo]:
        channel = self.channels.get(channel_id)
        if channel is None or channel.guild_id != guild_id:
            return None
        return channel

    async def list_category_channels(self, guild_id: int, category_id: int) -> list[ChannelInfo]:
        return [c for c in self.channels.values()
                if c.guild_id == guild_id and c.category_id == category_id and not c.is_thread
                and c.channel_type == "text"]

    async def find_channel_by_marker(self, guild_id: int, category_id: int,
                                     marker: str) -> Optional[ChannelInfo]:
        for channel in self.channels.values():
            if (channel.guild_id == guild_id and channel.category_id == category_id
                    and not channel.is_thread and marker in (channel.topic or "")):
                return channel
        return None

    async def create_channel(self, guild_id: int, category_id: int, name: str, marker: str,
                             source: Optional[ChannelInfo] = None,
                             channel_type: str = "text") -> ChannelInfo:
        if self.fail_create_channels:
            raise GatewayError("Simulated: Missing permission: Manage Channels.")
        if guild_id not in self.guilds:
            raise GatewayError("Server not found")
        category = self.channels.get(category_id)
        if category is None or category.guild_id != guild_id or category.channel_type != "category":
            raise GatewayError("Destination category not found")
        return self.add_channel(guild_id, name, category_id, channel_type,
                                topic=f"Ticket sync mirror {marker}")

    async def create_source_channel(self, guild_id: int, category_id: int, name: str) -> ChannelInfo:
        if self.fail_source_create:
            raise GatewayError("Simulated: Missing permission: Manage Channels in the source category.")
        if guild_id not in self.guilds:
            raise GatewayError("Server not found")
        category = self.channels.get(category_id)
        if category is None or category.guild_id != guild_id or category.channel_type != "category":
            raise GatewayError("Source category not found")
        return self.add_channel(guild_id, name, category_id, "text")

    async def delete_channel(self, guild_id: int, channel_id: int) -> bool:
        if channel_id in self.fail_channel_deletes:
            raise GatewayError("Simulated: Missing permission: Manage Channels to delete the channel.")
        channel = self.channels.get(channel_id)
        if channel is not None and channel.guild_id == guild_id:
            del self.channels[channel_id]
            self.deleted_channels_log.append((guild_id, channel_id))
        return True

    async def rename_channel(self, guild_id: int, channel_id: int, name: str) -> bool:
        channel = self.channels.get(channel_id)
        if channel is None or channel.guild_id != guild_id:
            raise GatewayError("Channel not found")
        channel.name = name
        self.renamed_channels_log.append((guild_id, channel_id, name))
        return True

    async def copy_permissions(self, source_guild_id: int, source_channel_id: int,
                               dest_guild_id: int, dest_channel_id: int) -> bool:
        self.copy_calls.append((source_guild_id, source_channel_id, dest_guild_id, dest_channel_id))
        if self.fail_permissions:
            raise GatewayError("Simulated: Missing permission: Manage Channels to copy permissions.")
        self.permission_overwrites[dest_channel_id] = dict(self.permission_overwrites.get(source_channel_id, {}))
        return True

    async def create_thread(self, guild_id: int, parent_channel_id: int, name: str,
                            marker: str) -> Optional[ChannelInfo]:
        parent = self.channels.get(parent_channel_id)
        if parent is None or parent.guild_id != guild_id or parent.channel_type != "text":
            return None
        return self.add_channel(guild_id, name, category_id=parent.category_id, channel_type="thread",
                                is_thread=True, parent_id=parent_channel_id)

    async def send_message(self, guild_id: int, channel_id: int, content: str = "", *,
                           embeds: Optional[list[dict]] = None,
                           files: Optional[list[tuple[str, bytes]]] = None,
                           username: Optional[str] = None,
                           avatar_url: Optional[str] = None) -> SentMessage:
        channel = self.channels.get(channel_id)
        if channel is None or channel.guild_id != guild_id:
            raise GatewayError("Channel not found")
        if channel_id in self.fail_send_channels:
            raise GatewayError("Simulated: Missing permission: Send Messages.")
        message_id = self.new_id()
        used_webhook = bool(username)
        if username and channel_id in self.fail_webhook_channels:
            # Mirror the real gateway fallback: bot embed that shows the author name.
            embed = {"description": content or None, "author": {"name": username}}
            embeds = [embed, *(embeds or [])]
            content = ""
            used_webhook = False
        record = SentRecord(guild_id, channel_id, message_id, content, list(embeds or []),
                            list(files or []), username, avatar_url, used_webhook)
        self.messages.setdefault(channel_id, {})[message_id] = record
        return SentMessage(message_id, channel_id, used_webhook)

    async def edit_message(self, guild_id: int, channel_id: int, message_id: int,
                           content: str, embeds: Optional[list[dict]] = None) -> bool:
        if channel_id in self.fail_edit_channels:
            raise GatewayError("Simulated: Missing permission: Manage Messages.")
        record = self.messages.get(channel_id, {}).get(message_id)
        if record is None:
            raise GatewayError("The mirrored message no longer exists.")
        record.edited_content = content
        record.edited_embeds = list(embeds or [])
        return True

    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> bool:
        if channel_id in self.fail_delete_channels:
            raise GatewayError("Simulated: Missing permission: Manage Messages.")
        self.messages.get(channel_id, {}).pop(message_id, None)
        return True

    async def get_message(self, guild_id: int, channel_id: int,
                          message_id: int) -> Optional[MessageInfo]:
        return self.known_messages.get((channel_id, message_id))

    async def download_attachment(self, url: str, max_bytes: int) -> Optional[bytes]:
        data = self.downloads.get(url)
        if data is None or len(data) > max_bytes:
            return None
        return data

    async def member_avatar_url(self, guild_id: int, user_id: int) -> Optional[str]:
        return self.avatars.get((guild_id, user_id))

    async def permissions(self, guild_id: int, category_id: Optional[int]) -> list[PermissionCheck]:
        if guild_id not in self.guilds:
            return [PermissionCheck(key, False, "Server not available.") for key in PERMISSION_KEYS]
        return [PermissionCheck(key, key not in self.missing_permissions, "Checked on the category")
                for key in PERMISSION_KEYS]

    async def connection_status(self) -> dict:
        return {
            "connected": self.identity is not None,
            "heartbeat_status": "ok", "latency_ms": 42,
            "last_event_type": "MESSAGE_CREATE", "last_event_at": None,
            "intents": {"guilds": True, "guild_messages": True,
                        "message_content": True, "members": True},
        }


def make_message(message_id: int, channel_id: int, content: str = "", *, guild_id: int,
                 author_id: int = 7001, display_name: str = "Alice", author_name: Optional[str] = None,
                 avatar: Optional[str] = "https://cdn.example/alice.png",
                 embeds: Optional[list[dict]] = None,
                 attachments: Optional[list[AttachmentInfo]] = None,
                 reference_message_id: Optional[int] = None,
                 is_bot: bool = False, is_webhook: bool = False) -> MessageInfo:
    return MessageInfo(
        message_id=message_id, channel_id=channel_id, guild_id=guild_id, author_id=author_id,
        author_name=author_name or display_name, author_display_name=display_name,
        author_avatar_url=avatar, is_bot=is_bot, is_webhook=is_webhook, content=content,
        embeds=list(embeds or []), attachments=list(attachments or []),
        reference_message_id=reference_message_id,
    )
