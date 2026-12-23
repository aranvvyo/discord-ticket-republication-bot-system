"""Entry point: Discord client, slash and prefix commands, delivery sender and lifecycle.

Start with ``python bot.py``. Configuration comes from environment variables or ``.env``.
Default prefix is ``,``; each server can change it from the settings panel or with ``,prefix``.
"""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from announce_format import build_plain_text, fits_in_message, youtube_content
from config import ConfigError, Settings, load_settings
from database import Database
from delivery import DeliveryWorker, PreSendError
from emojis import custom_ids, emoji, set_custom_enabled, set_unavailable
from logging_config import configure_logging
from source_files import campaign_ids_with_files, remove_source_files
from moderation import ModerationCog
from ui import (
    DashboardView, FormatView, LauncherView, OpenButtonView, QuickActionsView, StudioModal,
    campaign_message, dashboard_message, embed_kwargs, format_picker_embed, get_settings, history_embed,
    member_level, notice, open_settings, reply, require_admin, start_link_flow,
)
from validators import (
    MessageLink, ValidationError, parse_campaign_id, parse_message_link, validate_prefix,
)

log = logging.getLogger("announcement.bot")

BACKUP_INTERVAL_SECONDS = 6 * 3600
DRAFT_RETENTION_HOURS = 24


def build_intents() -> discord.Intents:
    """Only the events the bot uses. ``Intents.default()`` also streams typing, voice, reaction,
    invite and webhook events that nothing here reads; dropping them cuts gateway traffic and CPU."""
    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True            # Server Members Intent (Developer Portal)
    intents.guild_messages = True     # prefix commands in servers
    intents.dm_messages = True        # prefix commands in DMs (help, ping)
    intents.message_content = True    # Message Content Intent, needed for ',' prefix commands
    intents.emojis_and_stickers = True  # custom emoji availability check at startup
    return intents


class AnnouncementBot(commands.Bot):
    def __init__(self, settings: Settings):
        super().__init__(command_prefix=self._prefix_for, intents=build_intents(), help_command=None,
                         max_messages=100)  # the bot never reads old messages from the cache
        self.settings = settings
        self.db = Database(settings.sqlite_path)
        self.delivery = DeliveryWorker(self.db, self._send_campaign_dm)
        self._backup_task: Optional[asyncio.Task] = None
        self._file_cache: dict[str, bytes] = {}   # image bytes of the campaign being delivered
        self._file_cache_campaign: Optional[int] = None

    async def _prefix_for(self, bot: commands.Bot, message: discord.Message) -> list[str]:
        if message.guild is None:
            prefix = self.settings.default_prefix
        else:
            prefix = (await get_settings(self, message.guild.id))["prefix"]
        mentions = [f"<@{self.user.id}> ", f"<@!{self.user.id}> "] if self.user else []
        return [prefix, *mentions]

    # ------------------------------------------------------------ lifecycle
    async def setup_hook(self) -> None:
        await self.db.open()
        await self.db.recover_interrupted()
        purged = await self.db.purge_stale_drafts(DRAFT_RETENTION_HOURS)
        if purged:
            log.info("Removed %s abandoned draft(s)", purged)
        await self._sweep_orphan_files()
        self.add_view(LauncherView(self))  # persistent: launcher buttons work after restarts
        await self.add_cog(ModerationCog(self))
        self._backup_task = asyncio.create_task(self._backup_loop(), name="database-backup")
        if self.settings.guild_id:
            guild = discord.Object(id=self.settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Synced application commands to guild %s", self.settings.guild_id)
        else:
            await self.tree.sync()
            log.info("Synced global application commands")

    async def _sweep_orphan_files(self) -> None:
        """Delete copied images whose draft no longer exists (discarded or expired)."""
        directory = self.settings.generated_dir
        ids = await asyncio.to_thread(campaign_ids_with_files, directory)
        orphans = ids - await self.db.existing_campaign_ids(ids)
        for campaign_id in orphans:
            await asyncio.to_thread(remove_source_files, directory, campaign_id)
        if orphans:
            log.info("Removed copied images of %s deleted draft(s)", len(orphans))

    async def on_ready(self) -> None:
        log.info("Connected as %s", self.user.name if self.user else "unknown")
        await self.change_presence(
            activity=discord.Activity(type=discord.ActivityType.watching, name="server announcements")
        )
        self._check_custom_emoji()
        self.delivery.start()

    def _check_custom_emoji(self) -> None:
        """Custom emoji only render in servers the bot belongs to; fall back otherwise."""
        if not self.settings.custom_emoji:
            set_custom_enabled(False)
            log.info("Custom emoji disabled by configuration")
            return
        set_custom_enabled(True)
        ids = custom_ids()
        missing = [name for name, emoji_id in ids.items() if self.get_emoji(emoji_id) is None]
        set_unavailable(missing)  # only the missing ones fall back to Unicode
        if missing:
            log.warning("Custom emoji not visible to the bot (%s); those use Unicode fallbacks. "
                        "Invite the bot to the server that owns them, or set USE_CUSTOM_EMOJI=false.",
                        ", ".join(missing))
        else:
            log.info("All %s custom emoji are available", len(ids))

    async def close(self) -> None:
        if self._backup_task is not None:
            self._backup_task.cancel()
            try:
                await self._backup_task
            except asyncio.CancelledError:
                pass
        await self.delivery.stop(timeout=20)
        await self.db.close()
        log.info("Shutdown complete")
        await super().close()

    async def _backup_loop(self) -> None:
        while True:
            try:
                await self.db.backup(self.settings.backup_dir, self.settings.backup_keep)
            except Exception:
                log.exception("Database backup failed; will retry at the next interval")
            await asyncio.sleep(BACKUP_INTERVAL_SECONDS)

    # ------------------------------------------------------------ delivery
    async def _read_files(self, campaign_id: int, paths: list[Path]) -> list[tuple[str, bytes]]:
        """File bytes for a campaign. Read once, then reused for every member, so a long campaign
        does not hit the disk on each send. The cache holds one campaign at a time."""
        if self._file_cache_campaign != campaign_id:
            self._file_cache.clear()
            self._file_cache_campaign = campaign_id
        out = []
        for path in paths:
            key = str(path)
            if key not in self._file_cache:
                self._file_cache[key] = await asyncio.to_thread(path.read_bytes)
            out.append((path.name, self._file_cache[key]))
        return out

    async def _send_campaign_dm(self, campaign: dict, user_id: int) -> None:
        """Send one DM. Raises on failure; the worker classifies the exception.

        Formats: ``image`` is an embed with the rendered card; ``text`` is a plain text message with
        no image; ``youtube`` is the video link (Discord shows the player) with an embed and two link
        buttons, Open YouTube and Open Announcement. Copied images are attached to every format. When
        the campaign has Ping on, the first line mentions the member."""
        guild = self.get_guild(campaign["guild_id"])
        if guild is None:
            raise PreSendError("The bot is no longer a member of this server.")
        fmt = campaign.get("format") or "image"
        paths = []
        if fmt == "image":
            image_path = Path(campaign["image_path"] or "")
            if not image_path.is_file():
                raise PreSendError("The announcement image is missing from disk.")
            paths.append(image_path)
        extra_paths = [Path(p) for p in campaign.get("attachments") or []]
        if any(not p.is_file() for p in extra_paths):
            raise PreSendError("A copied image is missing from disk.")
        loaded = await self._read_files(campaign["id"], paths + extra_paths)
        user = self.get_user(user_id) or await self.fetch_user(user_id)

        ping_line = f"{emoji('ping')} <@{user_id}> new announcement from **{guild.name}**" if campaign.get("ping") else None
        mentions = discord.AllowedMentions(users=[discord.Object(id=user_id)]) if ping_line \
            else discord.AllowedMentions.none()
        footer = f"{guild.name} • {campaign['footer'] or 'Official announcement'}"
        color = discord.Color.from_str(campaign["color"])

        if fmt == "text":
            text = build_plain_text(campaign["title"], campaign["message"], campaign["footer"], guild.name, ping_line)
            files = [discord.File(io.BytesIO(data), filename=name) for name, data in loaded]
            if fits_in_message(text):
                await user.send(content=text, files=files, allowed_mentions=mentions)
            else:  # too long for one message: a text-only embed holds up to 4096 characters
                embed = discord.Embed(title=campaign["title"], description=campaign["message"], color=color)
                embed.set_footer(text=footer)
                await user.send(content=ping_line, embed=embed, files=files, allowed_mentions=mentions)
            return

        embed = discord.Embed(
            title=f"{emoji('announcement')} {campaign['title']}",
            description=campaign["message"], color=color, timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name=f"{guild.name} · Official announcement",
                         icon_url=guild.icon.url if guild.icon else None)
        embed.set_footer(text=footer)

        if fmt == "youtube":
            files = [discord.File(io.BytesIO(data), filename=name) for name, data in loaded]
            await user.send(content=youtube_content(campaign["youtube_url"], ping_line), embed=embed,
                            files=files, view=LinkButtonsView(campaign["youtube_url"], campaign.get("announcement_url")),
                            allowed_mentions=mentions)
            return

        embed.set_image(url="attachment://announcement.png")
        files = [discord.File(io.BytesIO(data), filename="announcement.png" if index == 0 else name)
                 for index, (name, data) in enumerate(loaded)]
        await user.send(content=ping_line, embed=embed, files=files, allowed_mentions=mentions)


class LinkButtonsView(discord.ui.View):
    """Two link buttons under a YouTube announcement. Link buttons need no interaction handling,
    so the view never has to stay alive in memory."""

    def __init__(self, youtube_url: str, announcement_url: Optional[str]):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Open YouTube", style=discord.ButtonStyle.link,
                                        url=youtube_url, emoji="▶️"))
        if announcement_url:
            self.add_item(discord.ui.Button(label="Open Announcement", style=discord.ButtonStyle.link,
                                            url=announcement_url, emoji=emoji("announcement")))


# ---------------------------------------------------------------- helpers
def _guild_id(interaction: discord.Interaction) -> int:
    assert interaction.guild_id is not None  # callers run require_admin first
    return interaction.guild_id


async def _level_for_context(ctx: commands.Context) -> Optional[str]:
    if ctx.guild is None or not isinstance(ctx.author, discord.Member):
        return None
    return await member_level(ctx.bot, ctx.guild, ctx.author)  # type: ignore[arg-type]


async def _admin_check(ctx: commands.Context) -> bool:
    return await _level_for_context(ctx) is not None


async def _owner_check(ctx: commands.Context) -> bool:
    return await _level_for_context(ctx) == "owner"


async def _dm(ctx: commands.Context, *, embed: discord.Embed, file: discord.File | None = None) -> None:
    """Private results go to the admin's DMs, so campaign data is never posted publicly."""
    kwargs = await embed_kwargs(embed)  # adds a banner unless the embed already has an image
    if file is not None:
        kwargs["files"] = [file]
    try:
        await ctx.author.send(**kwargs)
        await ctx.reply(f"{emoji('yes')} Sent to your DMs.", mention_author=False)
    except discord.Forbidden:
        await ctx.reply(f"{emoji('alert')} I could not DM you. Enable DMs from server members, then try again.",
                        mention_author=False)
    except discord.HTTPException:
        log.exception("Could not DM %s", ctx.author.id)
        await ctx.reply("Discord rejected that DM. Please try again.", mention_author=False)


def _audience_text(campaign: dict) -> str:
    if campaign["audience"] == "role" and campaign.get("role_id"):
        return f"<@&{campaign['role_id']}>"
    return "Everyone in server"


def help_embed(prefix: str, level: Optional[str] = "admin", *, mass_max: int = 25) -> discord.Embed:
    """Commands for this person. ``level`` is 'owner', 'admin' or None (a member who only has Discord
    permissions); sections are shown only when the person can use them."""
    embed = discord.Embed(title=f"{emoji('sparkles')} Commands", color=discord.Color.from_str("#20C879"),
                          description=(f"{emoji('star')} Prefix: `{prefix}` (or mention the bot). Slash commands work too.\n"
                                       "Moderation commands need the matching Discord permission."))
    if level in ("admin", "owner"):
        embed.add_field(name=f"{emoji('announcement')} Announce", inline=False, value=(
            f"`{prefix}announce` / `{prefix}panel`: post the admin panel button\n"
            "In the panel pick a format: **image card**, **plain text** or **YouTube link** "
            "(video with *Open YouTube* and *Open Announcement* buttons)\n"
            f"`{prefix}link <message link>`: send an existing message to everyone "
            f"(or reply to a message with `{prefix}link`)\n"
            "`/announce_link`, `/announce_role`: the same as slash commands\n"
            f"`{prefix}image` / `/image`: Image Studio, turn text into an image card"))
        embed.add_field(name=f"{emoji('grow')} Reports", inline=False, value=(
            f"`{prefix}status`: dashboard image (sent to your DMs)\n"
            f"`{prefix}history`: recent campaigns (DMs)\n"
            f"`{prefix}report <id>`: detailed report image (DMs)"))
        embed.add_field(name=f"{emoji('thunder')} Campaign control", inline=False, value=(
            f"`{prefix}pause <id>` · `{prefix}resume <id>` · `{prefix}cancel <id>`\n"
            f"`{prefix}speed <5|10|15>`: change the active campaign's delay"))
        embed.add_field(name=f"{emoji('ping')} Direct messages", inline=False, value=(
            f"`{prefix}dm <userid | username | @user> <message>`: DM one member "
            f"(or reply to their message with `{prefix}dm <message>`)\n"
            f"`{prefix}mass [user] [amount] [message]`: DM one member the same message several times "
            f"(max {mass_max}). Anything missing is asked for; reply to a message to pick its author"))
    embed.add_field(name=f"{emoji('alert')} Moderation", inline=False, value=(
        f"`{prefix}purge <1-1000 | all> [@user]`: delete messages (Manage Messages)\n"
        f"`{prefix}mute @user [1h] [reason]` · `{prefix}unmute @user`: timeout (Moderate Members)\n"
        f"`{prefix}kick @user [reason]` (Kick Members) · `{prefix}ban @user [reason]` (Ban Members)"))
    embed.add_field(name=f"{emoji('loading')} Utility", inline=False, value=f"`{prefix}ping`: gateway, API and database latency")
    if level == "owner":
        embed.add_field(name=f"{emoji('trophy')} Owners", inline=False, value=(
            f"`{prefix}prefix <new>`: change the command prefix (1–5 characters)\n"
            f"`{prefix}settings` / `/settings`: prefix, admin roles and owner roles"))
    embed.set_footer(text=f"Your access: {level or 'member'}.")
    return embed


# ---------------------------------------------------------------- command wiring
def build_bot(settings: Settings) -> AnnouncementBot:
    bot = AnnouncementBot(settings)

    # ---------- slash commands ----------
    @bot.tree.command(name="announce", description="Open the private announcement panel.")
    async def announce(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        embed, file, recent = await dashboard_message(bot, interaction.guild)
        view = DashboardView(bot, _guild_id(interaction), recent)
        await interaction.response.send_message(embed=embed, file=file, view=view, ephemeral=True)
        view.message = await interaction.original_response()

    @bot.tree.command(name="announce_role", description="Create an announcement for members with one role.")
    @app_commands.describe(role="Only members with this role will receive the announcement.")
    async def announce_role(interaction: discord.Interaction, role: discord.Role):
        if not await require_admin(interaction):
            return
        if role.is_default():
            await reply(interaction, "The @everyone role is not valid here; use `/announce` instead.")
            return
        await reply(interaction, embed=format_picker_embed(), view=FormatView(bot, role_id=role.id))

    @bot.tree.command(name="announce_link", description="Send an existing message to everyone (or one role).")
    @app_commands.describe(link="Right-click a message, then Copy Message Link.")
    async def announce_link(interaction: discord.Interaction, link: str):
        if not await require_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await start_link_flow(interaction, bot, link)

    @bot.tree.command(name="settings", description="Change the command prefix and admin/owner roles.")
    async def settings_command(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        await open_settings(interaction, bot)

    @bot.tree.command(name="image", description="Open the Image Studio and generate a text image card.")
    async def image_slash(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        await interaction.response.send_modal(StudioModal())

    @bot.tree.command(name="help", description="List the commands you can use.")
    async def help_slash(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        current = await get_settings(bot, _guild_id(interaction))
        level = await member_level(bot, interaction.guild, interaction.user) or "admin"  # type: ignore[arg-type]
        await reply(interaction, embed=help_embed(current["prefix"], level, mass_max=settings.mass_max_amount),
                    view=QuickActionsView(bot, level), kicker="Help")

    @bot.tree.command(name="announcement_speed", description="Set the sending delay for the active campaign.")
    @app_commands.choices(seconds=[
        app_commands.Choice(name="5 seconds", value=5),
        app_commands.Choice(name="10 seconds", value=10),
        app_commands.Choice(name="15 seconds", value=15),
    ])
    async def announcement_speed(interaction: discord.Interaction, seconds: app_commands.Choice[int]):
        if not await require_admin(interaction):
            return
        text = await _set_speed(bot, _guild_id(interaction), seconds.value)
        await reply(interaction, text)

    @bot.tree.command(name="announcement_status", description="Show delivery progress for recent campaigns.")
    async def announcement_status(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        embed, file, _ = await dashboard_message(bot, interaction.guild)
        await interaction.response.send_message(embed=embed, file=file, ephemeral=True)

    @bot.tree.command(name="announcement_pause", description="Pause a campaign.")
    async def announcement_pause(interaction: discord.Interaction, campaign_id: int):
        if not await require_admin(interaction):
            return
        await reply(interaction, await _transition(bot, _guild_id(interaction), campaign_id, "pause", "paused"))

    @bot.tree.command(name="announcement_resume", description="Resume a paused campaign.")
    async def announcement_resume(interaction: discord.Interaction, campaign_id: int):
        if not await require_admin(interaction):
            return
        await reply(interaction, await _transition(bot, _guild_id(interaction), campaign_id, "resume", "resumed"))

    @bot.tree.command(name="announcement_cancel", description="Cancel a campaign. Pending members are not contacted.")
    async def announcement_cancel(interaction: discord.Interaction, campaign_id: int):
        if not await require_admin(interaction):
            return
        await reply(interaction, await _transition(bot, _guild_id(interaction), campaign_id, "cancel", "cancelled"))

    @bot.tree.command(name="announcement_history", description="Show recent announcement campaigns.")
    async def announcement_history(interaction: discord.Interaction):
        if not await require_admin(interaction):
            return
        campaigns = await bot.db.list_campaigns(_guild_id(interaction), 10)
        await reply(interaction, embed=history_embed(campaigns))

    @bot.tree.command(name="announcement_report", description="Show the delivery report for one campaign.")
    async def announcement_report(interaction: discord.Interaction, campaign_id: int):
        if not await require_admin(interaction):
            return
        campaign = await _find_campaign(bot, _guild_id(interaction), campaign_id)
        if campaign is None:
            await reply(interaction, "Campaign not found in this server.")
            return
        embed, file = await campaign_message(bot, interaction.guild, campaign)
        await interaction.response.send_message(embed=embed, file=file, ephemeral=True)

    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        log.exception("Slash command failed", exc_info=error)
        try:
            await reply(interaction, "Something went wrong while running that command. Check the bot log.")
        except discord.HTTPException:
            pass

    # ---------- prefix commands ----------
    @bot.command(name="help", aliases=["commands"])
    @commands.guild_only()
    async def help_prefix(ctx: commands.Context):
        current = await get_settings(bot, ctx.guild.id)
        level = await _level_for_context(ctx)  # None for members without announcement access
        kwargs = await embed_kwargs(help_embed(current["prefix"], level, mass_max=settings.mass_max_amount),
                                    kicker="Help")
        view = QuickActionsView(bot, level) if level else None
        await ctx.reply(**kwargs, **({"view": view} if view else {}), mention_author=False)

    @bot.command(name="announce", aliases=["panel"])
    @commands.check(_admin_check)
    async def announce_prefix(ctx: commands.Context):
        """Posts the launcher. The button checks access before showing any data."""
        launch = notice("Admin panel", "Admins only. Press the button to open the private panel.")
        await ctx.reply(**await embed_kwargs(launch), view=LauncherView(bot), mention_author=False)

    @bot.command(name="status")
    @commands.check(_admin_check)
    async def status_prefix(ctx: commands.Context):
        embed, file, _ = await dashboard_message(bot, ctx.guild)
        await _dm(ctx, embed=embed, file=file)

    @bot.command(name="history")
    @commands.check(_admin_check)
    async def history_prefix(ctx: commands.Context):
        await _dm(ctx, embed=history_embed(await bot.db.list_campaigns(ctx.guild.id, 10)))

    @bot.command(name="report")
    @commands.check(_admin_check)
    async def report_prefix(ctx: commands.Context, campaign_id: int):
        campaign = await _find_campaign(bot, ctx.guild.id, campaign_id)
        if campaign is None:
            await ctx.reply("Campaign not found in this server.", mention_author=False)
            return
        embed, file = await campaign_message(bot, ctx.guild, campaign)
        await _dm(ctx, embed=embed, file=file)

    @bot.command(name="pause")
    @commands.check(_admin_check)
    async def pause_prefix(ctx: commands.Context, campaign_id: int):
        await ctx.reply(await _transition(bot, ctx.guild.id, campaign_id, "pause", "paused"), mention_author=False)

    @bot.command(name="resume")
    @commands.check(_admin_check)
    async def resume_prefix(ctx: commands.Context, campaign_id: int):
        await ctx.reply(await _transition(bot, ctx.guild.id, campaign_id, "resume", "resumed"), mention_author=False)

    @bot.command(name="cancel")
    @commands.check(_admin_check)
    async def cancel_prefix(ctx: commands.Context, campaign_id: int):
        await ctx.reply(await _transition(bot, ctx.guild.id, campaign_id, "cancel", "cancelled"), mention_author=False)

    @bot.command(name="speed")
    @commands.check(_admin_check)
    async def speed_prefix(ctx: commands.Context, seconds: int):
        await ctx.reply(await _set_speed(bot, ctx.guild.id, seconds), mention_author=False)

    @bot.command(name="settings")
    @commands.check(_admin_check)
    async def settings_prefix(ctx: commands.Context):
        embed = notice("Settings", "Press the button to open the private settings panel. "
                                   "Only owners can change prefix and roles.")
        await ctx.reply(**await embed_kwargs(embed, kicker="Settings"),
                        view=OpenButtonView(bot, "settings", author_id=ctx.author.id), mention_author=False)

    @bot.command(name="image", aliases=["imagegen", "studio"])
    @commands.check(_admin_check)
    async def image_prefix(ctx: commands.Context):
        embed = notice("Image Studio", "Press the button to design an image card from your text.")
        await ctx.reply(**await embed_kwargs(embed, kicker="Image Studio"),
                        view=OpenButtonView(bot, "studio", author_id=ctx.author.id), mention_author=False)

    @bot.command(name="link", aliases=["announcelink", "broadcast"])
    @commands.check(_admin_check)
    async def link_prefix(ctx: commands.Context, *, text: str = ""):
        """Announce an existing message: ``,link <message link>`` or reply to it with ``,link``."""
        try:
            ref = ctx.message.reference
            if text.strip():
                link = parse_message_link(text)
            elif ref is not None and ref.message_id and ref.channel_id and ref.guild_id:
                link = MessageLink(ref.guild_id, ref.channel_id, ref.message_id)
            else:
                raise ValidationError(f"Give a message link: `{ctx.prefix}link <message link>`, or reply to "
                                      f"a message with `{ctx.prefix}link`.")
        except ValidationError as exc:
            await ctx.reply(str(exc), mention_author=False)
            return
        embed = notice("Message link received",
                       "Only you can continue. Press the button to preview it privately and choose who "
                       "receives it. Nothing is sent yet.")
        await ctx.reply(**await embed_kwargs(embed, kicker="Announce from a message"),
                        view=OpenButtonView(bot, "link", author_id=ctx.author.id, link=link),
                        mention_author=False)

    @bot.command(name="prefix")
    @commands.check(_owner_check)
    async def prefix_prefix(ctx: commands.Context, new_prefix: str):
        try:
            prefix = validate_prefix(new_prefix)
        except ValidationError as exc:
            await ctx.reply(str(exc), mention_author=False)
            return
        await bot.db.update_guild_settings(ctx.guild.id, settings.default_prefix,
                                           settings.default_admin_role_ids, prefix=prefix)
        log.info("Command prefix changed for guild %s via command", ctx.guild.id)
        await ctx.reply(f"Prefix changed to `{prefix}`.", mention_author=False)

    @bot.event
    async def on_command_error(ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CommandInvokeError) and isinstance(error.original, discord.Forbidden):
            error = error.original
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.reply(f"Slow down. Try again in {error.retry_after:.0f}s.", mention_author=False)
            return
        if isinstance(error, commands.MissingPermissions):
            needed = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            await ctx.reply(f"You need the **{needed}** permission for that.", mention_author=False)
            return
        if isinstance(error, commands.BotMissingPermissions):
            needed = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
            await ctx.reply(f"I am missing the **{needed}** permission here. Give it to my role and try again.",
                            mention_author=False)
            return
        if isinstance(error, commands.NoPrivateMessage):
            await ctx.reply("That command only works inside a server.", mention_author=False)
            return
        if isinstance(error, discord.Forbidden):
            await ctx.reply("Discord would not let me do that. Check my permissions and role position.",
                            mention_author=False)
            return
        if isinstance(error, commands.CheckFailure):
            await ctx.reply("You need admin or owner access for that command.", mention_author=False)
            return
        if isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
            await ctx.reply("I could not find that user. Use an @mention or their ID.", mention_author=False)
            return
        if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
            await ctx.reply(f"Check the arguments. Use `{ctx.prefix}help` for usage.", mention_author=False)
            return
        log.exception("Prefix command failed", exc_info=error)
        await ctx.reply("Something went wrong. Check the bot log.", mention_author=False)

    return bot


# ---------------------------------------------------------------- shared command logic
async def _find_campaign(bot: AnnouncementBot, guild_id: int, campaign_id: int) -> Optional[dict]:
    try:
        cid = parse_campaign_id(campaign_id)
    except ValidationError:
        return None
    campaign = await bot.db.get_campaign(guild_id, cid)
    return campaign if campaign and campaign["status"] != "draft" else None


async def _transition(bot: AnnouncementBot, guild_id: int, campaign_id: int, action: str, past: str) -> str:
    try:
        cid = parse_campaign_id(campaign_id)
    except ValidationError as exc:
        return str(exc)
    new_status = await bot.db.transition(guild_id, cid, action)
    if new_status is None:
        return "Campaign not found, or it cannot be changed in its current state."
    log.info("Campaign %s %s via command", cid, action)
    return f"Campaign #{cid} {past}."


async def _set_speed(bot: AnnouncementBot, guild_id: int, seconds: int) -> str:
    active = await bot.db.active_campaign(guild_id)
    if active is None:
        return "There is no queued, running or paused campaign."
    if seconds not in (5, 10, 15):
        return "Speed must be 5, 10 or 15 seconds."
    if not await bot.db.set_delay(guild_id, active["id"], seconds):
        return "The speed could not be changed. Check the campaign status."
    return f"Campaign #{active['id']} now sends every **{seconds} seconds**."


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN is missing. Copy .env.example to .env and add your bot token.")
    configure_logging(settings.log_file, secrets=[settings.bot_token])
    log.info("Starting announcement bot (database: %s)", settings.sqlite_path)
    bot = build_bot(settings)
    bot.run(settings.bot_token, log_handler=None)


if __name__ == "__main__":
    main()
