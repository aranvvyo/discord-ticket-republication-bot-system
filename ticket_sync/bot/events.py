"""Translation of discord.py events into SyncService calls.

Only channels inside the configured source category (and their mapped counterparts) lead to
work. Bot and webhook messages are ignored so a mirrored message can never loop back.
Handlers hand long work to background tasks so the gateway stays responsive.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import discord

from ticket_sync.services.sync_service import SyncService

from .discord_gateway import (
    DiscordGateway, channel_info_from_discord, message_info_from_discord, overwrite_signature,
)

log = logging.getLogger("ticket_sync.events")


def build_intents() -> discord.Intents:
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True          # messages, edits, deletes in server channels
    intents.message_content = True         # read message text (privileged, enable in portal)
    intents.members = True                 # display names, avatars and permission checks (privileged)
    return intents


def _is_mapped_channel(service: SyncService, channel_id: int) -> bool:
    return (service.db.get_mapping_by_source(channel_id) is not None
            or service.db.get_mapping_by_dest(channel_id) is not None)


def _edit_key(message_id: int, content: str, embeds: list[dict[str, Any]]) -> str:
    """Dedupe key so on_message_edit and on_raw_message_edit sync one edit only."""
    raw = json.dumps(embeds or [], sort_keys=True, default=str, ensure_ascii=False)
    digest = hashlib.sha1(f"{message_id}:{content}:{raw}".encode("utf-8", "replace")).hexdigest()
    return f"edit:{digest}"


async def on_ready(bot: discord.Client, service: SyncService, gateway: DiscordGateway) -> None:
    identity = await gateway.bot_identity()
    await service.on_ready(identity)
    try:
        await bot.change_presence(
            activity=discord.Activity(type=discord.ActivityType.watching, name="tickets • live sync"),
            status=discord.Status.online,
        )
    except Exception:
        log.debug("Could not set presence", exc_info=True)


def on_guild_channel_create(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                            channel: Any) -> None:
    if isinstance(channel, discord.Thread):
        return  # handled by on_thread_create
    info = channel_info_from_discord(channel)
    log.info(
        "on_guild_channel_create: guild_id=%s category_id=%s channel_id=%s name=%s type=%s",
        info.guild_id, info.category_id, info.channel_id, info.name, info.channel_type,
    )
    service.spawn(service.handle_channel_created(info), "channel_create")


def on_thread_create(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                     thread: Any) -> None:
    info = channel_info_from_discord(thread)
    service.spawn(service.handle_channel_created(info), "thread_create")


def on_guild_channel_delete(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                            channel: Any) -> None:
    if isinstance(channel, discord.Thread):
        return  # handled by on_thread_delete
    service.spawn(service.handle_channel_deleted(channel.guild.id, channel.id), "channel_delete")


def on_thread_delete(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                     thread: Any) -> None:
    service.spawn(service.handle_channel_deleted(thread.guild.id, thread.id), "thread_delete")


def on_guild_channel_update(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                            before: Any, after: Any) -> None:
    if isinstance(after, (discord.Thread, discord.CategoryChannel)):
        if not isinstance(after, discord.Thread):
            return
    renamed = getattr(before, "name", None) != getattr(after, "name", None)
    overwrites_changed = overwrite_signature(before) != overwrite_signature(after)
    if not renamed and not overwrites_changed:
        return
    before_info = channel_info_from_discord(before)
    after_info = channel_info_from_discord(after)
    service.spawn(service.handle_channel_updated(before_info, after_info, overwrites_changed),
                  "channel_update")


async def on_message(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                     message: discord.Message) -> None:
    if message.guild is None or message.author.bot or getattr(message, "webhook_id", None):
        return
    if service.message_sync is None:
        return
    mapped = _is_mapped_channel(service, message.channel.id)
    channel_info = None
    if not mapped:
        # A message can arrive before the channel-create handler saved the mapping.
        # Replicate the source ticker first, then sync this message instead of dropping it.
        if service.channel_manager is None or message.channel.guild is None:
            return
        channel_info = channel_info_from_discord(message.channel)
        if (channel_info.guild_id != service.runtime.source_guild_id
                or channel_info.category_id != service.runtime.source_category_id
                or (not channel_info.is_thread and channel_info.channel_type != "text")):
            return
    info = await message_info_from_discord(
        message, download=True, max_bytes=service.runtime.max_attachment_bytes)
    service.note_received_message(info)
    if mapped:
        service.spawn(service.handle_message(info), "message")
        return

    async def replicate_then_sync() -> None:
        await service.handle_channel_created(channel_info)
        await service.handle_message(info)

    service.spawn(replicate_then_sync(), "message_replicate")


async def on_message_edit(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                          before: discord.Message, after: discord.Message) -> None:
    if after.guild is None or getattr(after.author, "bot", False) or getattr(after, "webhook_id", None):
        return
    if service.message_sync is None or not _is_mapped_channel(service, after.channel.id):
        return
    if not service.message_sync.has_counterpart(after.id):
        return
    info = await message_info_from_discord(after, download=False)
    if not service.claim_event(_edit_key(after.id, info.content, info.embeds)):
        return
    service.spawn(
        service.handle_message_edit(after.guild.id, after.channel.id, after.id,
                                    info.content, info.embeds),
        "message_edit",
    )


async def on_message_delete(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                            message: discord.Message) -> None:
    if message.guild is None or service.message_sync is None:
        return
    if not _is_mapped_channel(service, message.channel.id):
        return
    if not service.message_sync.has_counterpart(message.id):
        return
    if not service.claim_event(f"delete:{message.id}"):
        return
    service.spawn(
        service.handle_message_delete(message.guild.id, message.channel.id, message.id),
        "message_delete",
    )


async def on_raw_message_edit(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                              payload: discord.RawMessageUpdateEvent) -> None:
    if service.message_sync is None or payload.guild_id is None:
        return
    if not _is_mapped_channel(service, payload.channel_id):
        return
    if not service.message_sync.has_counterpart(payload.message_id):
        return
    info = await gateway.get_message(payload.guild_id, payload.channel_id, payload.message_id)
    if info is None or info.is_bot or info.is_webhook:
        return
    if not service.claim_event(_edit_key(payload.message_id, info.content, info.embeds)):
        return
    service.spawn(
        service.handle_message_edit(payload.guild_id, payload.channel_id, payload.message_id,
                                    info.content, info.embeds),
        "message_edit",
    )


async def on_raw_message_delete(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                                payload: discord.RawMessageDeleteEvent) -> None:
    if service.message_sync is None or payload.guild_id is None:
        return
    if not _is_mapped_channel(service, payload.channel_id):
        return
    if not service.message_sync.has_counterpart(payload.message_id):
        return
    if not service.claim_event(f"delete:{payload.message_id}"):
        return
    service.spawn(
        service.handle_message_delete(payload.guild_id, payload.channel_id, payload.message_id),
        "message_delete",
    )


async def on_raw_bulk_message_delete(bot: discord.Client, service: SyncService,
                                     gateway: DiscordGateway,
                                     payload: discord.RawBulkMessageDeleteEvent) -> None:
    if service.message_sync is None or payload.guild_id is None:
        return
    if not _is_mapped_channel(service, payload.channel_id):
        return
    for message_id in payload.message_ids:
        if not service.message_sync.has_counterpart(message_id):
            continue
        if not service.claim_event(f"delete:{message_id}"):
            continue
        service.spawn(
            service.handle_message_delete(payload.guild_id, payload.channel_id, message_id),
            "message_delete",
        )


def on_disconnect(bot: discord.Client, service: SyncService, gateway: DiscordGateway) -> None:
    if service is not None:
        service.spawn(service.on_disconnect("Gateway connection lost; discord.py will reconnect."),
                      "disconnect")


def on_resumed(bot: discord.Client, service: SyncService, gateway: DiscordGateway) -> None:
    if service is not None:
        service.spawn(service.on_resumed(), "resumed")


def on_guild_remove(bot: discord.Client, service: SyncService, gateway: DiscordGateway,
                    guild: discord.Guild) -> None:
    if service is not None:
        service.log.error("guild", f"The bot was removed from server {guild.name} ({guild.id}).")
        service.log.sync("sync_failed", f"Bot removed from server {guild.name} ({guild.id})")
