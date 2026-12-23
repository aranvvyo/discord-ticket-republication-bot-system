"""discord.py implementation of the gateway interface.

All Discord API calls of the ticket sync system live here. User-facing errors are converted
into GatewayError with a clear message (for example a missing permission).
"""
from __future__ import annotations

import asyncio
import io
import logging
import math
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import aiohttp
import discord

from .gateway import (
    WEBHOOK_NAME, AttachmentInfo, BotIdentity, ChannelInfo, Gateway, GatewayError, GuildInfo,
    MessageInfo, PermissionCheck, SentMessage,
)

log = logging.getLogger("ticket_sync.gateway")

PERMISSION_KEYS = (
    "view_channel", "send_messages", "manage_channels", "manage_messages",
    "read_message_history", "manage_webhooks", "manage_threads", "embed_links", "attach_files",
)

# Attachment downloads may only touch Discord's own CDN hosts (SSRF guard).
ALLOWED_ATTACHMENT_HOSTS = frozenset((
    "cdn.discordapp.com", "media.discordapp.net",
    "images-ext-1.discordapp.net", "images-ext-2.discordapp.net",
))


def is_allowed_attachment_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_ATTACHMENT_HOSTS


def _channel_type_of(channel: Any) -> str:
    if isinstance(channel, discord.Thread):
        return "thread"
    if isinstance(channel, discord.CategoryChannel):
        return "category"
    if isinstance(channel, discord.TextChannel):
        return "text"
    if isinstance(channel, discord.ForumChannel):
        return "forum"
    return "other"


def channel_info_from_discord(channel: Any) -> ChannelInfo:
    category_id = getattr(channel, "category_id", None)
    if category_id is None and isinstance(channel, discord.Thread) and channel.parent is not None:
        category_id = getattr(channel.parent, "category_id", None)
    return ChannelInfo(
        channel_id=channel.id,
        guild_id=channel.guild.id,
        name=getattr(channel, "name", "") or "",
        category_id=category_id,
        channel_type=_channel_type_of(channel),
        topic=getattr(channel, "topic", None),
        is_thread=isinstance(channel, discord.Thread),
        parent_id=getattr(channel, "parent_id", None),
    )


def overwrite_signature(channel: Any) -> dict:
    """Stable summary of a channel's permission overwrites, used to detect changes."""
    result = {}
    for target, overwrite in getattr(channel, "overwrites", {}).items():
        allow, deny = overwrite.pair()
        result[(type(target).__name__, target.id)] = (allow.value, deny.value)
    return result


class DiscordGateway(Gateway):
    def __init__(self, client: discord.Client, webhooks_enabled: Optional[Callable[[], bool]] = None):
        self.client = client
        self.webhooks_enabled: Callable[[], bool] = webhooks_enabled or (lambda: True)
        self._webhooks: dict[int, discord.Webhook] = {}
        self._session: Optional[aiohttp.ClientSession] = None
        self._webhook_lock = asyncio.Lock()

    # ------------------------------------------------------------------ lookup
    def _find_guild(self, guild_id: int) -> Optional[discord.Guild]:
        return self.client.get_guild(int(guild_id))

    async def _guild(self, guild_id: int) -> discord.Guild:
        guild = self._find_guild(guild_id)
        if guild is None:
            try:
                guild = await self.client.fetch_guild(int(guild_id))
            except discord.NotFound:
                raise GatewayError(f"Server {guild_id} was not found or the bot is not a member.") from None
            except discord.Forbidden:
                raise GatewayError(f"No access to server {guild_id}.") from None
            except discord.HTTPException as exc:
                raise GatewayError(f"Discord error while reading server {guild_id}: {exc}") from None
        return guild

    async def _channel(self, guild_id: int, channel_id: int) -> Any:
        channel = self.client.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.client.fetch_channel(int(channel_id))
            except discord.NotFound:
                raise GatewayError(f"Channel {channel_id} was not found.") from None
            except discord.Forbidden:
                raise GatewayError(f"Missing permission to view channel {channel_id}.") from None
            except discord.HTTPException as exc:
                raise GatewayError(f"Discord error while reading channel {channel_id}: {exc}") from None
        guild = getattr(channel, "guild", None)
        if guild is not None and guild.id != int(guild_id):
            raise GatewayError("Channel belongs to a different server.")
        return channel

    async def _category(self, guild_id: int, category_id: int) -> Optional[discord.CategoryChannel]:
        try:
            channel = await self._channel(guild_id, category_id)
        except GatewayError:
            return None
        return channel if isinstance(channel, discord.CategoryChannel) else None

    # ------------------------------------------------------------------ identity / guilds
    async def bot_identity(self) -> Optional[BotIdentity]:
        user = self.client.user
        if user is None:
            return None
        return BotIdentity(user_id=user.id, username=str(user), avatar_url=user.display_avatar.url)

    async def get_guild(self, guild_id: int) -> Optional[GuildInfo]:
        guild = self._find_guild(guild_id)
        if guild is None:
            return None
        return GuildInfo(guild_id=guild.id, name=guild.name, connected=True)

    async def get_channel(self, guild_id: int, channel_id: int) -> Optional[ChannelInfo]:
        try:
            channel = await self._channel(guild_id, channel_id)
        except GatewayError:
            return None
        return channel_info_from_discord(channel)

    async def list_category_channels(self, guild_id: int, category_id: int) -> list[ChannelInfo]:
        category = await self._category(guild_id, category_id)
        if category is None:
            return []
        return [channel_info_from_discord(channel) for channel in category.channels]

    async def find_channel_by_marker(self, guild_id: int, category_id: int,
                                     marker: str) -> Optional[ChannelInfo]:
        category = await self._category(guild_id, category_id)
        if category is None:
            return None
        for channel in category.channels:
            if isinstance(channel, discord.TextChannel) and marker in (channel.topic or ""):
                return channel_info_from_discord(channel)
        return None

    # ------------------------------------------------------------------ channels
    async def create_channel(self, guild_id: int, category_id: int, name: str, marker: str,
                             source: Optional[ChannelInfo] = None,
                             channel_type: str = "text") -> ChannelInfo:
        guild = await self._guild(guild_id)
        category = await self._category(guild_id, category_id)
        if category is None:
            raise GatewayError(f"Destination category {category_id} was not found in server {guild_id}.")
        topic = f"Ticket sync mirror {marker}".strip()[:1024]
        try:
            channel = await guild.create_text_channel(
                name=name[:100], category=category, topic=topic,
                reason=f"Ticket replication {marker}",
            )
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Channels in the destination category.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected channel creation: {exc}") from None
        return channel_info_from_discord(channel)

    async def create_source_channel(self, guild_id: int, category_id: int, name: str) -> ChannelInfo:
        guild = await self._guild(guild_id)
        category = await self._category(guild_id, category_id)
        if category is None:
            raise GatewayError(f"Source category {category_id} was not found in server {guild_id}.")
        try:
            channel = await guild.create_text_channel(
                name=name[:100], category=category, reason="Ticket sync: panel test ticket",
            )
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Channels in the source category.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected test channel creation: {exc}") from None
        return channel_info_from_discord(channel)

    async def delete_channel(self, guild_id: int, channel_id: int) -> bool:
        try:
            channel = await self._channel(guild_id, channel_id)
        except GatewayError:
            return True  # Already gone.
        try:
            await channel.delete(reason="Ticket closed in the mirrored server")
        except discord.NotFound:
            return True
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Channels to close the mirrored ticket.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected channel deletion: {exc}") from None
        return True

    async def rename_channel(self, guild_id: int, channel_id: int, name: str) -> bool:
        channel = await self._channel(guild_id, channel_id)
        try:
            await channel.edit(name=name[:100], reason="Ticket renamed in the mirrored server")
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Channels to rename the mirrored ticket.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected channel rename: {exc}") from None
        return True

    async def copy_permissions(self, source_guild_id: int, source_channel_id: int,
                               dest_guild_id: int, dest_channel_id: int) -> bool:
        source = await self._channel(source_guild_id, source_channel_id)
        dest = await self._channel(dest_guild_id, dest_channel_id)
        dest_guild = dest.guild
        overwrites: dict[Any, discord.PermissionOverwrite] = {}
        skipped = 0
        for target, overwrite in getattr(source, "overwrites", {}).items():
            mapped = None
            if isinstance(target, discord.Role) and target.is_default():
                mapped = dest_guild.default_role
            elif isinstance(target, discord.Member):
                mapped = dest_guild.get_member(target.id)
            elif isinstance(target, discord.Role):
                mapped = dest_guild.get_role(target.id)
            if mapped is None:
                skipped += 1
                continue
            overwrites[mapped] = overwrite
        try:
            await dest.edit(overwrites=overwrites, reason="Ticket sync: copy permission overwrites")
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Channels to copy ticket permissions.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected the permission update: {exc}") from None
        if skipped:
            log.warning("Permission copy skipped %s overwrite(s) that do not exist in the destination server", skipped)
        return True

    async def create_thread(self, guild_id: int, parent_channel_id: int, name: str,
                            marker: str) -> Optional[ChannelInfo]:
        try:
            parent = await self._channel(guild_id, parent_channel_id)
        except GatewayError:
            return None
        if not isinstance(parent, discord.TextChannel):
            return None
        try:
            thread = await parent.create_thread(
                name=name[:100], type=discord.ChannelType.public_thread,
                auto_archive_duration=1440, reason=f"Ticket thread mirror {marker}",
            )
        except discord.Forbidden:
            raise GatewayError("Missing permission: Create Public Threads / Manage Threads.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected thread creation: {exc}") from None
        return channel_info_from_discord(thread)

    # ------------------------------------------------------------------ embeds
    @staticmethod
    def _embeds(embeds: Optional[list[dict]]) -> list[discord.Embed]:
        result: list[discord.Embed] = []
        for raw in (embeds or [])[:10]:
            if not isinstance(raw, dict):
                continue
            cleaned = {key: value for key, value in raw.items() if key in (
                "title", "description", "url", "color", "timestamp", "fields", "footer",
                "image", "thumbnail", "author",
            )}
            try:
                result.append(discord.Embed.from_dict(cleaned))
            except Exception:
                log.debug("Skipping an embed that discord.py could not convert", exc_info=True)
        return result

    @staticmethod
    def _files(files: Optional[list[tuple[str, bytes]]]) -> list[discord.File]:
        result = []
        for name, data in files or []:
            safe = (name or "file").replace("/", "_").replace("\\", "_")[:90] or "file"
            result.append(discord.File(io.BytesIO(data), filename=safe))
        return result

    # ------------------------------------------------------------------ webhooks
    async def _ensure_webhook(self, channel: Any) -> discord.Webhook:
        cached = self._webhooks.get(channel.id)
        if cached is not None and getattr(cached, "token", None):
            return cached
        async with self._webhook_lock:
            cached = self._webhooks.get(channel.id)
            if cached is not None and getattr(cached, "token", None):
                return cached
            hook = await self._search_webhook(channel)
            if hook is not None:
                self._webhooks[channel.id] = hook
                return hook
            try:
                hook = await channel.create_webhook(name=WEBHOOK_NAME, reason="Ticket sync mirror")
            except discord.Forbidden:
                raise GatewayError("Missing permission: Manage Webhooks in the ticket channel.") from None
            except discord.HTTPException as exc:
                raise GatewayError(f"Discord rejected webhook creation: {exc}") from None
            self._webhooks[channel.id] = hook
            return hook

    async def _search_webhook(self, channel: Any) -> Optional[discord.Webhook]:
        try:
            hooks = await channel.webhooks()
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Webhooks in the ticket channel.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord error while listing webhooks: {exc}") from None
        for hook in hooks:
            if hook.name == WEBHOOK_NAME and hook.token and hook.channel_id == channel.id:
                return hook
        return None

    async def _find_existing_webhook(self, channel: Any) -> Optional[discord.Webhook]:
        """Find the mirror webhook even after a restart emptied the in-memory cache."""
        cached = self._webhooks.get(channel.id)
        if cached is not None and getattr(cached, "token", None):
            return cached
        async with self._webhook_lock:
            cached = self._webhooks.get(channel.id)
            if cached is not None and getattr(cached, "token", None):
                return cached
            try:
                hook = await self._search_webhook(channel)
            except GatewayError:
                return None
            if hook is not None:
                self._webhooks[channel.id] = hook
            return hook

    # ------------------------------------------------------------------ messages
    async def send_message(self, guild_id: int, channel_id: int, content: str = "", *,
                           embeds: Optional[list[dict]] = None,
                           files: Optional[list[tuple[str, bytes]]] = None,
                           username: Optional[str] = None,
                           avatar_url: Optional[str] = None) -> SentMessage:
        channel = await self._channel(guild_id, channel_id)
        embed_objs = self._embeds(embeds)
        if username and self.webhooks_enabled():
            try:
                webhook = await self._ensure_webhook(channel)
                msg = await webhook.send(
                    content=content or None, username=username[:80] or "User",
                    avatar_url=avatar_url or None, embeds=embed_objs or [],
                    files=self._files(files), allowed_mentions=discord.AllowedMentions.none(),
                    wait=True,
                )
                if msg is not None:
                    return SentMessage(message_id=msg.id, channel_id=channel.id, used_webhook=True)
            except (GatewayError, discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
                log.warning("Webhook send failed in channel %s (%s); using a bot embed instead", channel.id, exc)
            # Fallback: the bot posts the message with the author name shown in an embed.
            author = discord.Embed(
                description=(content or "")[:4096] or None, color=0xE63946,
            )
            author.set_author(name=username[:256], icon_url=avatar_url or None)
            author.set_footer(text="Mirrored by Ticket Sync")
            embed_objs = [author, *embed_objs]
            content = ""
        try:
            msg = await channel.send(
                content=content or None, embeds=embed_objs or None,
                files=self._files(files) if files else None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.Forbidden:
            raise GatewayError("Missing permission: Send Messages / Embed Links / Attach Files in the ticket channel.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected the message: {exc}") from None
        return SentMessage(message_id=msg.id, channel_id=channel.id, used_webhook=False)

    async def edit_message(self, guild_id: int, channel_id: int, message_id: int,
                           content: str, embeds: Optional[list[dict]] = None) -> bool:
        channel = await self._channel(guild_id, channel_id)
        embed_objs = self._embeds(embeds)
        webhook = await self._find_existing_webhook(channel)
        if webhook is not None and getattr(webhook, "token", None):
            try:
                await webhook.edit_message(message_id, content=content if content else None,
                                           embeds=embed_objs or [])
                return True
            except discord.NotFound:
                pass
            except discord.Forbidden:
                raise GatewayError("Missing permission: Manage Messages to edit the mirrored message.") from None
            except discord.HTTPException as exc:
                raise GatewayError(f"Discord rejected the message edit: {exc}") from None
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(content=content if content else None, embeds=embed_objs or [],
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            raise GatewayError("The mirrored message no longer exists.") from None
        except discord.Forbidden:
            raise GatewayError("Missing permission: Manage Messages to edit the mirrored message.") from None
        except discord.HTTPException as exc:
            raise GatewayError(f"Discord rejected the message edit: {exc}") from None
        return True

    async def delete_message(self, guild_id: int, channel_id: int, message_id: int) -> bool:
        channel = await self._channel(guild_id, channel_id)
        try:
            await channel.get_partial_message(message_id).delete()
            return True
        except discord.NotFound:
            return True
        except discord.Forbidden:
            pass
        except discord.HTTPException as exc:
            log.warning("Partial delete failed for message %s: %s", message_id, exc)
        webhook = await self._find_existing_webhook(channel)
        if webhook is not None and getattr(webhook, "token", None):
            try:
                await webhook.delete_message(message_id)
                return True
            except discord.NotFound:
                return True
            except discord.HTTPException as exc:
                raise GatewayError(f"Discord rejected the message deletion: {exc}") from None
        raise GatewayError("Missing permission: Manage Messages to delete the mirrored message.")

    async def get_message(self, guild_id: int, channel_id: int,
                          message_id: int) -> Optional[MessageInfo]:
        try:
            channel = await self._channel(guild_id, channel_id)
            message = await channel.fetch_message(int(message_id))
        except (GatewayError, discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
        return await message_info_from_discord(message, download=False)

    async def download_attachment(self, url: str, max_bytes: int) -> Optional[bytes]:
        if not is_allowed_attachment_url(url):
            log.warning("Refused attachment download from a non-Discord URL: %s", urlparse(str(url or "")).hostname)
            return None
        try:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession()
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return None
                if response.content_length and response.content_length > max_bytes:
                    return None
                data = await response.content.read(max_bytes + 1)
                return data if len(data) <= max_bytes else None
        except Exception:
            return None

    async def member_avatar_url(self, guild_id: int, user_id: int) -> Optional[str]:
        guild = self._find_guild(guild_id)
        member = guild.get_member(int(user_id)) if guild is not None else None
        if member is None and guild is not None:
            try:
                member = await guild.fetch_member(int(user_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        if member is not None:
            return member.display_avatar.url
        user = self.client.get_user(int(user_id))
        return user.display_avatar.url if user is not None else None

    async def permissions(self, guild_id: int, category_id: Optional[int]) -> list[PermissionCheck]:
        guild = self._find_guild(guild_id)
        if guild is None or guild.me is None:
            return [PermissionCheck(key, False, "Server not available to the bot.") for key in PERMISSION_KEYS]
        category = guild.get_channel(int(category_id)) if category_id else None
        if category is not None and hasattr(category, "permissions_for"):
            perms = category.permissions_for(guild.me)
            where = "Checked on the category"
        else:
            perms = guild.me.guild_permissions
            where = "Category not found; checked on the server"
        return [PermissionCheck(key, bool(getattr(perms, key, False)), where) for key in PERMISSION_KEYS]

    async def connection_status(self) -> dict[str, Any]:
        client = self.client
        ws = getattr(client, "ws", None)
        try:
            closed = bool(client.is_closed())
        except Exception:
            closed = True
        latency = getattr(client, "latency", float("nan")) if ws is not None else float("nan")
        latency_ms: Optional[int] = None
        if isinstance(latency, (int, float)) and math.isfinite(latency) and latency >= 0:
            latency_ms = round(float(latency) * 1000)
        if closed or ws is None:
            heartbeat = "disconnected"
        elif latency_ms is None:
            heartbeat = "waiting"
        elif latency_ms > 15000:
            heartbeat = "late"
        else:
            heartbeat = "ok"
        intents = getattr(client, "intents", None)
        return {
            "connected": not closed and ws is not None,
            "heartbeat_status": heartbeat,
            "latency_ms": latency_ms,
            "last_event_type": getattr(client, "gateway_event_type", None),
            "last_event_at": getattr(client, "gateway_event_at", None),
            "intents": {
                "guilds": bool(getattr(intents, "guilds", False)),
                "guild_messages": bool(getattr(intents, "guild_messages", False)),
                "message_content": bool(getattr(intents, "message_content", False)),
                "members": bool(getattr(intents, "members", False)),
            },
        }

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()


async def message_info_from_discord(message: discord.Message, *, download: bool = False,
                                     max_bytes: int = 8 * 1024 * 1024) -> MessageInfo:
    author = message.author
    attachments: list[AttachmentInfo] = []
    for attachment in message.attachments:
        data: Optional[bytes] = None
        if download and (attachment.size or 0) <= max_bytes and is_allowed_attachment_url(attachment.url):
            try:
                data = await attachment.read()
            except Exception:
                data = None
        attachments.append(AttachmentInfo(
            filename=attachment.filename, url=attachment.url, size=int(attachment.size or 0),
            content_type=attachment.content_type or "", data=data,
        ))
    embeds: list[dict] = []
    for embed in message.embeds:
        try:
            embeds.append(embed.to_dict())
        except Exception:
            continue
    reference_id = message.reference.message_id if message.reference else None
    return MessageInfo(
        message_id=message.id, channel_id=message.channel.id,
        guild_id=message.guild.id if message.guild else None,
        author_id=author.id, author_name=author.name,
        author_display_name=getattr(author, "display_name", author.name),
        author_avatar_url=author.display_avatar.url if author.display_avatar else None,
        is_bot=bool(author.bot), is_webhook=bool(getattr(message, "webhook_id", None)),
        content=message.content or "", embeds=embeds, attachments=attachments,
        reference_message_id=reference_id,
    )
