"""Discord client for the ticket replication system.

Start it through ``run.py`` (it also starts the Admin Panel). Configuration is read from the
environment / ``.env`` and stored in SQLite on first start.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands

from ticket_sync.config.settings import TicketSettings
from ticket_sync.services.sync_service import SyncService

from . import events
from .discord_gateway import DiscordGateway

log = logging.getLogger("ticket_sync.bot")


class TicketSyncBot(commands.Bot):
    def __init__(self, settings: TicketSettings):
        super().__init__(
            command_prefix="!tsync ", intents=events.build_intents(),
            help_command=None, max_messages=200,
        )
        self.ticket_settings = settings
        self.service: SyncService | None = None
        self.gateway: DiscordGateway | None = None
        self.gateway_event_type: str | None = None
        self.gateway_event_at: str | None = None

    def attach(self, service: SyncService, gateway: DiscordGateway) -> None:
        self.service = service
        self.gateway = gateway

    def _ready(self) -> bool:
        return self.service is not None and self.gateway is not None

    async def setup_hook(self) -> None:
        log.info("Ticket sync bot starting")
        intents = self.intents
        log.info(
            "Intents requested: guilds=%s guild_messages=%s message_content=%s members=%s",
            intents.guilds, intents.guild_messages, intents.message_content, intents.members,
        )

    async def on_ready(self) -> None:
        if self._ready():
            await events.on_ready(self, self.service, self.gateway)

    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if self._ready():
            events.on_guild_channel_create(self, self.service, self.gateway, channel)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self._ready():
            events.on_guild_channel_delete(self, self.service, self.gateway, channel)

    async def on_guild_channel_update(self, before: discord.abc.GuildChannel,
                                      after: discord.abc.GuildChannel) -> None:
        if self._ready():
            events.on_guild_channel_update(self, self.service, self.gateway, before, after)

    async def on_thread_create(self, thread: discord.Thread) -> None:
        if self._ready():
            events.on_thread_create(self, self.service, self.gateway, thread)

    async def on_thread_delete(self, thread: discord.Thread) -> None:
        if self._ready():
            events.on_thread_delete(self, self.service, self.gateway, thread)

    def on_socket_event_type(self, event: str) -> None:
        """Record the last gateway event for the Real-Time Monitor."""
        self.gateway_event_type = event
        self.gateway_event_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if self._ready():
            self.service.note_gateway_event(event, self.gateway_event_at)

    async def on_message(self, message: discord.Message) -> None:
        if self._ready():
            await events.on_message(self, self.service, self.gateway, message)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if self._ready():
            await events.on_message_edit(self, self.service, self.gateway, before, after)

    async def on_message_delete(self, message: discord.Message) -> None:
        if self._ready():
            await events.on_message_delete(self, self.service, self.gateway, message)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if self._ready():
            await events.on_raw_message_edit(self, self.service, self.gateway, payload)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if self._ready():
            await events.on_raw_message_delete(self, self.service, self.gateway, payload)

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if self._ready():
            await events.on_raw_bulk_message_delete(self, self.service, self.gateway, payload)

    async def on_disconnect(self) -> None:
        if self._ready():
            events.on_disconnect(self, self.service, self.gateway)

    async def on_resumed(self) -> None:
        if self._ready():
            events.on_resumed(self, self.service, self.gateway)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if self._ready():
            events.on_guild_remove(self, self.service, self.gateway, guild)

    async def close(self) -> None:
        if self.service is not None:
            await self.service.shutdown()
        if self.gateway is not None:
            await self.gateway.close()
        await super().close()
        log.info("Ticket sync bot stopped")
