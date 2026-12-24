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

from . import embeds, events
from .discord_gateway import DiscordGateway

log = logging.getLogger("ticket_sync.bot")


class TicketSyncBot(commands.Bot):
    def __init__(self, settings: TicketSettings):
        super().__init__(
            command_prefix=(",", "!tsync "), intents=events.build_intents(),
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

    def _install_raw_channel_delete_hook(self) -> None:
        """Discord.py drops CHANNEL_DELETE for uncached channels. Record every raw delete by ID."""
        state = getattr(self, "_connection", None)
        original = getattr(state, "parse_channel_delete", None)
        if state is None or not callable(original) or getattr(state, "_tsync_raw_delete_hook", False):
            return

        def wrapped(data):
            result = original(data)
            try:
                guild_id = data.get("guild_id")
                channel_id = data.get("id")
                if guild_id is not None and channel_id is not None:
                    self.dispatch("raw_guild_channel_delete", int(guild_id), int(channel_id))
            except Exception:
                log.debug("Could not dispatch raw channel delete", exc_info=True)
            return result

        state.parse_channel_delete = wrapped
        state._tsync_raw_delete_hook = True

    async def setup_hook(self) -> None:
        log.info("Ticket sync bot starting (admin prefix: ,)")
        self._install_raw_channel_delete_hook()
        await self.add_cog(TicketAdminCog(self))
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

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        if self._ready():
            events.on_raw_thread_delete(self, self.service, self.gateway, payload)

    async def on_raw_guild_channel_delete(self, guild_id: int, channel_id: int) -> None:
        if self._ready():
            events.on_raw_channel_delete(self, self.service, self.gateway, guild_id, channel_id)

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


class TicketAdminCog(commands.Cog):
    """Prefix admin commands (default ',') to check bot status and recent sync errors."""

    def __init__(self, bot: TicketSyncBot):
        self.bot = bot

    def _is_admin(self, ctx: commands.Context) -> bool:
        service = self.bot.service
        if service is None or ctx.guild is None:
            return False
        try:
            if int(ctx.author.id) == int(service.runtime.owner_user_id):
                return True
        except (TypeError, ValueError):
            pass
        perms = getattr(ctx.author, "guild_permissions", None)
        return bool(perms and (getattr(perms, "administrator", False)
                               or getattr(perms, "manage_guild", False)))

    async def _require_admin(self, ctx: commands.Context) -> bool:
        if self._is_admin(ctx):
            return True
        await ctx.reply(
            "You need Administrator or Manage Server permission (or be the configured owner) for that.",
            mention_author=False,
        )
        return False

    @staticmethod
    def _embed(**kwargs) -> discord.Embed:
        return discord.Embed.from_dict(embeds.sync_status_embed(**kwargs))

    async def _status_embed(self, title: str, description: str) -> discord.Embed:
        service = self.bot.service
        status = await service.monitor_status()
        bot = status.get("bot") or {}
        source = status.get("source") or {}
        dest = status.get("destination") or {}
        stats = service.db.get_stats()
        ok = bool(bot.get("connected"))
        missing_src = ", ".join(source.get("missing_permissions") or []) or "none"
        missing_dst = ", ".join(dest.get("missing_permissions") or []) or "none"
        fields = [
            ("Bot", f"{bot.get('username') or 'unknown'} ({bot.get('user_id') or '?'}) · "
                     f"{'connected' if ok else 'disconnected'}", False),
            ("Source server/category", f"{(source.get('guild_name') or '?')} / "
                                       f"{(source.get('category_name') or '?')} "
                                       f"({source.get('guild_id')} / {source.get('category_id')}) · "
                                       f"missing: {missing_src}", False),
            ("Destination server/category", f"{(dest.get('guild_name') or '?')} / "
                                            f"{(dest.get('category_name') or '?')} "
                                            f"({dest.get('guild_id')} / {dest.get('category_id')}) · "
                                            f"missing: {missing_dst}", False),
            ("Active tickets", str(stats["active_tickets"]), True),
            ("Synced messages", str(stats["synchronized_messages"]), True),
            ("Queued retries", str(stats["pending_retries"]), True),
            ("Open errors", str(stats["unresolved_errors"]), True),
        ]
        return self._embed(title=title, description=description, status="ok" if ok else "warn",
                           fields=fields)

    @commands.command(name="status", aliases=["syncstatus", "ticketstatus"])
    @commands.guild_only()
    async def status_command(self, ctx: commands.Context) -> None:
        if not await self._require_admin(ctx):
            return
        if self.bot.service is None:
            await ctx.reply("Ticket sync is not attached to this bot yet.", mention_author=False)
            return
        connected = bool(self.bot.service.connected)
        embed = await self._status_embed(
            "Ticket Sync status",
            "Bot is connected and listening for ticket events." if connected
            else "Bot is not connected yet. Check the startup logs and the bot token.",
        )
        await ctx.reply(embed=embed, mention_author=False)

    @commands.command(name="check", aliases=["synccheck"])
    @commands.guild_only()
    async def check_command(self, ctx: commands.Context) -> None:
        if not await self._require_admin(ctx):
            return
        service = self.bot.service
        if service is None or service.gateway is None:
            await ctx.reply("Ticket sync bot is not running in this process.", mention_author=False)
            return
        await service.check_guilds()
        await service.startup_diagnostics()
        embed = await self._status_embed(
            "Ticket Sync connection check",
            "Server, category and permission check finished. Details are in the log and Error Logs page.",
        )
        await ctx.reply(embed=embed, mention_author=False)

    @commands.command(name="errors", aliases=["syncerrors"])
    @commands.guild_only()
    async def errors_command(self, ctx: commands.Context) -> None:
        if not await self._require_admin(ctx):
            return
        service = self.bot.service
        if service is None:
            await ctx.reply("Ticket sync is not attached to this bot yet.", mention_author=False)
            return
        rows = service.db.list_error_logs(resolved=False, limit=8)
        fields = [
            (f"#{row['id']} · {row['category']} · {row['created_at']}",
             (row.get("message") or "")[:1000], False)
            for row in rows
        ]
        embed = self._embed(
            title="Ticket Sync open errors",
            description=(f"{len(rows)} most recent open error(s)." if rows else "No open errors."),
            status="warn" if rows else "ok", fields=fields,
        )
        await ctx.reply(embed=embed, mention_author=False)
