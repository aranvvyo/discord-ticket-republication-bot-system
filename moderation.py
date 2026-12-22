"""Moderation and messaging commands: purge, mute, unmute, kick, ban, dm, mass and ping.

All commands are prefix commands (default ``,``). Moderation commands require the matching Discord
permission from the person running them, and the bot checks its own permissions and role position
before it acts. ``dm`` and ``mass`` need announcement-admin access, like the rest of the bot.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Optional, Union

import discord
from discord.ext import commands

from emojis import emoji
from ui import BaseView, _button, member_level
from validators import (
    ValidationError, format_duration, is_duration, parse_duration, parse_mass_args, parse_purge_amount,
)

if TYPE_CHECKING:  # pragma: no cover
    from bot import AnnouncementBot

log = logging.getLogger("announcement.moderation")

DM_TEXT_LIMIT = 1900            # leaves room for the "sent from" line inside Discord's 2000 limit
MASS_DELAY_SECONDS = 1.5        # pause between repeated DMs; keeps the bot well under Discord's limits
MASS_PROGRESS_EVERY = 5
PURGE_CONFIRM_ABOVE = 100       # larger purges ask for a button confirmation first
FILTERED_SCAN_LIMIT = 5000      # most messages read when purging one member's messages
BULK_DELETE_WINDOW = timedelta(days=13, hours=23)  # Discord refuses bulk deletes older than 14 days
ASK_TIMEOUT = 45
DEFAULT_MUTE = "1h"
_MENTION_RE = re.compile(r"^<@!?(\d{15,25})>$")


# ---------------------------------------------------------------- helpers
async def admin_only(ctx: commands.Context) -> bool:
    """Announcement-admin access (same rule as the announcement commands)."""
    if ctx.guild is None or not isinstance(ctx.author, discord.Member):
        return False
    return await member_level(ctx.bot, ctx.guild, ctx.author) is not None  # type: ignore[arg-type]


def find_member(guild: discord.Guild, word: str) -> Optional[discord.Member]:
    """Resolve @mention, user ID, or an exact username / display name from the member cache.

    No network calls, so a plain word in a message never causes a lookup delay."""
    word = (word or "").strip()
    match = _MENTION_RE.match(word)
    if match:
        return guild.get_member(int(match.group(1)))
    if word.isdigit() and len(word) >= 15:
        return guild.get_member(int(word))
    word = word.lstrip("@")
    if not word:
        return None
    member = guild.get_member_named(word)
    if member is not None:
        return member
    lowered = word.lower()
    for candidate in guild.members:
        if lowered in (candidate.name.lower(), candidate.display_name.lower(),
                       (candidate.global_name or "").lower()):
            return candidate
    return None


async def replied_member(ctx: commands.Context) -> Optional[discord.Member]:
    """The author of the message this command replied to, if it is a server member."""
    ref = ctx.message.reference
    if ref is None or ref.message_id is None:
        return None
    message = ref.cached_message
    if message is None:
        try:
            message = await ctx.channel.fetch_message(ref.message_id)
        except discord.HTTPException:
            return None
    return ctx.guild.get_member(message.author.id) if ctx.guild else None


def hierarchy_problem(ctx: commands.Context, target: discord.Member, verb: str) -> Optional[str]:
    """Why this member cannot be acted on, or None when it is fine."""
    guild = ctx.guild
    assert guild is not None
    if target.id == ctx.author.id:
        return f"You cannot {verb} yourself."
    if target.id == ctx.bot.user.id:  # type: ignore[union-attr]
        return f"I cannot {verb} myself."
    if target.id == guild.owner_id:
        return f"I cannot {verb} the server owner."
    if ctx.author.id != guild.owner_id and target.top_role >= ctx.author.top_role:  # type: ignore[union-attr]
        return f"Their highest role is not below yours, so you cannot {verb} them."
    if target.top_role >= guild.me.top_role:
        return f"Their highest role is not below mine. Move my role above theirs to {verb} them."
    return None


def audit_reason(ctx: commands.Context, reason: str) -> str:
    return f"{ctx.author} ({ctx.author.id}): {reason or 'No reason given'}"[:500]


class ConfirmView(BaseView):
    """Yes / No buttons that only the command author can press."""

    def __init__(self, author_id: int):
        super().__init__(timeout=25)
        self.author_id = author_id
        self.answer: Optional[bool] = None
        self.add_item(_button("Yes, do it", discord.ButtonStyle.danger, self.yes, emoji=emoji("yes")))
        self.add_item(_button("Cancel", discord.ButtonStyle.secondary, self.no, emoji=emoji("no")))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who ran the command can answer.",
                                                    ephemeral=True)
            return False
        return True

    async def yes(self, interaction: discord.Interaction) -> None:
        self.answer = True
        await interaction.response.defer()
        self.stop()

    async def no(self, interaction: discord.Interaction) -> None:
        self.answer = False
        await interaction.response.defer()
        self.stop()


async def confirm(ctx: commands.Context, text: str) -> bool:
    view = ConfirmView(ctx.author.id)
    prompt = await ctx.reply(f"{emoji('alert')} {text}", view=view, mention_author=False)
    await view.wait()
    try:
        await prompt.delete()
    except discord.HTTPException:
        pass
    return view.answer is True


class StopView(BaseView):
    """A Stop button for a running ``mass`` job."""

    def __init__(self, author_id: int, stop: asyncio.Event):
        super().__init__(timeout=None)
        self.author_id = author_id
        self.stop_event = stop
        self.add_item(_button("Stop", discord.ButtonStyle.danger, self.press, emoji=emoji("no")))

    async def press(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who started this can stop it.",
                                                    ephemeral=True)
            return
        self.stop_event.set()
        await interaction.response.send_message("Stopping after the current message.", ephemeral=True)


# ---------------------------------------------------------------- cog
class ModerationCog(commands.Cog, name="Moderation"):
    def __init__(self, bot: AnnouncementBot):
        self.bot = bot
        self._mass_running: set[int] = set()

    # ---------- ping ----------
    @commands.command(name="ping", aliases=["latency"])
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def ping(self, ctx: commands.Context) -> None:
        """Gateway, API and database latency."""
        gateway = self.bot.latency
        gateway_text = "n/a" if math.isnan(gateway) or math.isinf(gateway) else f"{gateway * 1000:.0f} ms"
        started = time.perf_counter()
        message = await ctx.reply(f"{emoji('loading')} Pinging…", mention_author=False)
        api_ms = (time.perf_counter() - started) * 1000
        db_ms = await self.bot.db.ping()
        await message.edit(content=(f"{emoji('ping')} **Pong!**\n"
                                    f"{emoji('thunder')} Gateway: **{gateway_text}**\n"
                                    f"{emoji('announcement')} Discord API: **{api_ms:.0f} ms**\n"
                                    f"{emoji('grow')} Database: **{db_ms:.1f} ms**"))

    # ---------- purge ----------
    @commands.command(name="purge", aliases=["clear", "clean"])
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True, read_message_history=True)
    async def purge(self, ctx: commands.Context, amount: Optional[str] = None,
                    member: Optional[discord.Member] = None) -> None:
        """,purge <1-1000 | all> [@user]: delete recent messages (pinned ones are kept)."""
        if amount is None:
            await ctx.reply(f"Usage: `{ctx.prefix}purge <1-1000 | all> [@user]`", mention_author=False)
            return
        try:
            count = parse_purge_amount(amount)
        except ValidationError as exc:
            await ctx.reply(str(exc), mention_author=False)
            return
        channel = ctx.channel
        if not hasattr(channel, "purge"):
            await ctx.reply("I cannot purge messages in this kind of channel.", mention_author=False)
            return
        if count is None or count > PURGE_CONFIRM_ABOVE:
            what = "everything that can be deleted" if count is None else f"up to **{count:,}** messages"
            who = f" from {member.mention}" if member else ""
            if not await confirm(ctx, f"Delete {what}{who} in {channel.mention}? Messages older than "  # type: ignore[union-attr]
                                      "14 days and pinned messages are kept."):
                await ctx.send("Purge cancelled.", delete_after=5)
                return
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        reason = f"Purge by {ctx.author} ({ctx.author.id})"
        try:
            doomed = await self._collect(channel, count, member)  # type: ignore[arg-type]
            deleted = await self._delete(channel, doomed, reason)  # type: ignore[arg-type]
        except discord.Forbidden:
            await ctx.send("I do not have permission to delete messages here.", delete_after=8)
            return
        except discord.HTTPException:
            log.exception("Purge failed in channel %s", channel.id)
            await ctx.send("Discord rejected the purge. Please try again.", delete_after=8)
            return
        log.info("Purge by %s in channel %s: %s message(s)", ctx.author.id, channel.id, deleted)
        await ctx.send(f"{emoji('yes')} Deleted **{deleted:,}** message(s).", delete_after=5)

    @staticmethod
    async def _collect(channel, count: Optional[int], member: Optional[discord.Member]) -> list[discord.Message]:
        """Newest-first messages to delete: not pinned, from ``member`` when given, at most ``count``
        of them, and never older than Discord's 14-day bulk-delete window. Reading stops at that
        window, so ``all`` never walks the whole history of an old channel."""
        cutoff = discord.utils.utcnow() - BULK_DELETE_WINDOW
        found: list[discord.Message] = []
        scan = FILTERED_SCAN_LIMIT if member is not None else None
        async for message in channel.history(limit=scan, oldest_first=False):
            if message.created_at < cutoff:
                break
            if message.pinned or (member is not None and message.author.id != member.id):
                continue
            found.append(message)
            if count is not None and len(found) >= count:
                break
        return found

    @staticmethod
    async def _delete(channel, messages: list[discord.Message], reason: str) -> int:
        """Bulk-delete in batches of 100 (Discord's maximum). Returns how many were deleted."""
        deleted = 0
        for start in range(0, len(messages), 100):
            batch = messages[start:start + 100]
            if len(batch) == 1:
                await batch[0].delete()
            else:
                await channel.delete_messages(batch, reason=reason)
            deleted += len(batch)
        return deleted

    # ---------- mute / unmute ----------
    @commands.command(name="mute", aliases=["timeout"])
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def mute(self, ctx: commands.Context, member: discord.Member, *, rest: str = "") -> None:
        """,mute @user [1h] [reason]: time a member out (10s to 28d, default 1h)."""
        first, _, reason = rest.strip().partition(" ")
        if first and is_duration(first):
            duration_text = first
        else:
            duration_text, reason = DEFAULT_MUTE, rest.strip()
        try:
            seconds = parse_duration(duration_text)
        except ValidationError as exc:
            await ctx.reply(str(exc), mention_author=False)
            return
        problem = hierarchy_problem(ctx, member, "mute")
        if problem is None and member.guild_permissions.administrator:
            problem = "Discord does not allow muting administrators."
        if problem:
            await ctx.reply(problem, mention_author=False)
            return
        try:
            await member.timeout(timedelta(seconds=seconds), reason=audit_reason(ctx, reason.strip()))
        except discord.Forbidden:
            await ctx.reply("Discord would not let me mute that member.", mention_author=False)
            return
        log.info("%s muted %s for %s", ctx.author.id, member.id, format_duration(seconds))
        await ctx.reply(f"{emoji('yes')} {member.mention} is muted for **{format_duration(seconds)}**.",
                        mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="unmute", aliases=["untimeout"])
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def unmute(self, ctx: commands.Context, member: discord.Member, *, reason: str = "") -> None:
        """,unmute @user: remove a member's timeout."""
        if not member.is_timed_out():
            await ctx.reply(f"{member.mention} is not muted.", mention_author=False,
                            allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            await member.timeout(None, reason=audit_reason(ctx, reason.strip()))
        except discord.Forbidden:
            await ctx.reply("Discord would not let me unmute that member.", mention_author=False)
            return
        log.info("%s unmuted %s", ctx.author.id, member.id)
        await ctx.reply(f"{emoji('yes')} {member.mention} is unmuted.", mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none())

    # ---------- kick / ban ----------
    @commands.command(name="kick")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @commands.bot_has_permissions(kick_members=True)
    async def kick(self, ctx: commands.Context, member: discord.Member, *, reason: str = "") -> None:
        """,kick @user [reason]"""
        problem = hierarchy_problem(ctx, member, "kick")
        if problem:
            await ctx.reply(problem, mention_author=False)
            return
        try:
            await member.kick(reason=audit_reason(ctx, reason.strip()))
        except discord.Forbidden:
            await ctx.reply("Discord would not let me kick that member.", mention_author=False)
            return
        log.info("%s kicked %s", ctx.author.id, member.id)
        await ctx.reply(f"{emoji('yes')} **{discord.utils.escape_markdown(str(member))}** was kicked.",
                        mention_author=False)

    @commands.command(name="ban")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def ban(self, ctx: commands.Context, target: Union[discord.Member, discord.User], *,
                  reason: str = "") -> None:
        """,ban @user|id [reason]: members and users who already left can both be banned."""
        if isinstance(target, discord.Member):
            problem = hierarchy_problem(ctx, target, "ban")
            if problem:
                await ctx.reply(problem, mention_author=False)
                return
        elif target.id == ctx.author.id:
            await ctx.reply("You cannot ban yourself.", mention_author=False)
            return
        try:
            await ctx.guild.ban(target, reason=audit_reason(ctx, reason.strip()),  # type: ignore[union-attr]
                                delete_message_seconds=0)
        except discord.Forbidden:
            await ctx.reply("Discord would not let me ban that user.", mention_author=False)
            return
        log.info("%s banned %s", ctx.author.id, target.id)
        await ctx.reply(f"{emoji('yes')} **{discord.utils.escape_markdown(str(target))}** was banned.",
                        mention_author=False)

    # ---------- dm ----------
    @commands.command(name="dm")
    @commands.guild_only()
    @commands.check(admin_only)
    async def dm(self, ctx: commands.Context, *, text: str = "") -> None:
        """,dm <userid | username | @user> <message>: or reply to a member's message with ,dm <message>."""
        first, _, rest = text.strip().partition(" ")
        target = find_member(ctx.guild, first) if first else None  # type: ignore[arg-type]
        message = rest.strip()
        if target is None:
            target = await replied_member(ctx)
            message = text.strip()
        if target is None:
            await ctx.reply(f"Usage: `{ctx.prefix}dm <userid | username | @user> <message>`, or reply to "
                            f"someone's message with `{ctx.prefix}dm <message>`.", mention_author=False)
            return
        if not message:
            await ctx.reply("Write the message after the user.", mention_author=False)
            return
        error = self._dm_problem(target, message)
        if error:
            await ctx.reply(error, mention_author=False)
            return
        try:
            await target.send(f"{message}\n-# Sent from **{ctx.guild.name}**",  # type: ignore[union-attr]
                              allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            await ctx.reply(f"{emoji('alert')} I could not DM {target.mention}: their DMs are closed.",
                            mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return
        except discord.HTTPException:
            log.exception("DM to %s failed", target.id)
            await ctx.reply("Discord rejected that DM. Please try again.", mention_author=False)
            return
        log.info("%s sent a DM to %s", ctx.author.id, target.id)
        await ctx.reply(f"{emoji('yes')} Sent to {target.mention}.", mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _dm_problem(target: discord.Member, message: str) -> Optional[str]:
        if target.bot:
            return "Bots cannot receive DMs from bots."
        if len(message) > DM_TEXT_LIMIT:
            return f"That message is too long. The limit is {DM_TEXT_LIMIT:,} characters."
        return None

    # ---------- mass ----------
    async def _ask(self, ctx: commands.Context, prompt: str) -> Optional[str]:
        """Ask a question in the channel and wait for the same person's answer. None = cancelled."""
        await ctx.send(f"{emoji('announcement')} {ctx.author.mention} {prompt} *(type `cancel` to stop)*",
                       allowed_mentions=discord.AllowedMentions(users=[ctx.author]))
        try:
            answer = await self.bot.wait_for(
                "message", timeout=ASK_TIMEOUT,
                check=lambda m: m.author.id == ctx.author.id and m.channel.id == ctx.channel.id)
        except asyncio.TimeoutError:
            await ctx.send("Timed out. Nothing was sent.")
            return None
        if answer.content.strip().lower() in ("cancel", "stop", "exit"):
            await ctx.send("Cancelled. Nothing was sent.")
            return None
        return answer.content.strip()

    @commands.command(name="mass")
    @commands.guild_only()
    @commands.check(admin_only)
    async def mass(self, ctx: commands.Context, *, text: str = "") -> None:
        """,mass [user] [amount] [message]: DM one member the same message several times.

        Whatever is missing is asked for. The user can be an @mention, an ID, a username, or the
        author of the message you replied to."""
        guild = ctx.guild
        assert guild is not None
        limit = self.bot.settings.mass_max_amount
        if guild.id in self._mass_running:
            await ctx.reply("A mass DM is already running in this server. Stop it first.", mention_author=False)
            return
        parsed = parse_mass_args(text, lambda word: find_member(guild, word))
        target: Optional[discord.Member] = parsed.target  # type: ignore[assignment]
        amount, message = parsed.amount, parsed.message
        if target is None:
            target = await replied_member(ctx)  # reply-ping: the replied-to member is the target
        self._mass_running.add(guild.id)
        try:
            if target is None:
                for _ in range(3):
                    answer = await self._ask(ctx, "Who should receive it? Send a username, user ID or @mention.")
                    if answer is None:
                        return
                    target = find_member(guild, answer)
                    if target is not None:
                        break
                    await ctx.send("I could not find that member in this server.")
                else:
                    return
            if target.bot:
                await ctx.reply("Bots cannot receive DMs from bots.", mention_author=False)
                return
            if not message:
                answer = await self._ask(ctx, f"What should the message to **{target.display_name}** say?")
                if answer is None:
                    return
                message = answer
            problem = self._dm_problem(target, message)
            if problem:
                await ctx.reply(problem, mention_author=False)
                return
            tries = 0
            while amount is None or not 1 <= amount <= limit:
                if tries == 3:
                    await ctx.send("No valid amount given. Nothing was sent.")
                    return
                if amount is not None:
                    await ctx.send(f"The amount must be between 1 and {limit}.")
                answer = await self._ask(ctx, f"How many times? (1–{limit})")
                if answer is None:
                    return
                amount = int(answer) if answer.isdigit() else None
                tries += 1
            await self._run_mass(ctx, target, message, amount)
        finally:
            self._mass_running.discard(guild.id)

    async def _run_mass(self, ctx: commands.Context, target: discord.Member, message: str, amount: int) -> None:
        stop = asyncio.Event()
        status = await ctx.send(f"{emoji('loading')} Sending to {target.mention}: **0/{amount}**",
                                view=StopView(ctx.author.id, stop),
                                allowed_mentions=discord.AllowedMentions.none())
        text = f"{message}\n-# Sent from **{ctx.guild.name}**"  # type: ignore[union-attr]
        sent, problem = 0, None
        while sent < amount and not stop.is_set():
            try:
                await target.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                problem = "their DMs are closed or they blocked the bot"
                break
            except discord.HTTPException as exc:
                problem = f"Discord returned an error ({exc.status})"
                break
            sent += 1
            if sent % MASS_PROGRESS_EVERY == 0 and sent < amount:
                try:
                    await status.edit(content=f"{emoji('loading')} Sending to {target.mention}: **{sent}/{amount}**")
                except discord.HTTPException:
                    pass
            if sent < amount:
                await asyncio.sleep(MASS_DELAY_SECONDS)
        log.info("Mass DM by %s to %s: %s/%s sent (%s)", ctx.author.id, target.id, sent, amount,
                 problem or ("stopped" if stop.is_set() else "done"))
        icon = emoji("yes") if sent == amount else emoji("alert")
        summary = f"{icon} Sent **{sent}/{amount}** to {target.mention}."
        if problem:
            summary += f" Stopped because {problem}."
        elif stop.is_set():
            summary += " Stopped by you."
        try:
            await status.edit(content=summary, view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            await ctx.send(summary, allowed_mentions=discord.AllowedMentions.none())
