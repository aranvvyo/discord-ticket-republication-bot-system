"""Discord admin panel: image cards, embeds, buttons, select menus and modals.

Access: owners (Administrator, server owner, global owners, owner roles) and admins
(Manage Server, admin roles) may open the panel. Only owners may change settings.
Every callback re-checks access and scopes database access to the interaction's guild.

Note: this module needs discord.py 2.x at runtime. It is not covered by the automated tests;
the pure logic it calls (database, delivery, images, validators) is. A stub-based smoke test
checks construction only.
"""
from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

import discord

from campaign_format import (
    STATUS_NAMES, delay_choice_label, estimate_duration, progress_bar, progress_percent, short_time,
    status_icon, status_label,
)
from announce_format import FORMAT_DETAILS, format_name
from banner_image import render_banner
from dashboard_image import render_campaign, render_dashboard
from database import DELAY_CHOICES
from emojis import emoji
from image_generator import render_png, save_campaign_png
from source_files import remove_source_files, save_source_files
from validators import (
    COLOR_PRESETS, MAX_FOOTER, MAX_MESSAGE, MAX_SOURCE_ATTACHMENT_BYTES, MAX_SOURCE_ATTACHMENTS,
    MAX_TITLE, MessageLink, ValidationError, access_level, clean_footer, clean_message, clean_title,
    find_youtube_url, parse_announcement_url, parse_hex_color, parse_message_link, parse_youtube_url,
    split_title_body, validate_prefix,
)

if TYPE_CHECKING:  # pragma: no cover
    from bot import AnnouncementBot

log = logging.getLogger("announcement.ui")

EMERALD = discord.Color.from_str("#20C879")
BLUE = discord.Color.from_str("#3B82F6")
AMBER = discord.Color.from_str("#F5B942")
RED = discord.Color.from_str("#EF4444")
GREY = discord.Color.from_str("#64748B")
VIEW_TIMEOUT = 900
RECENT_LIMIT = 5
PANEL_BUTTON_ID = "annc:panel"


# ---------------------------------------------------------------- access
async def get_settings(bot: AnnouncementBot, guild_id: int) -> dict:
    return await bot.db.get_guild_settings(guild_id, bot.settings.default_prefix,
                                           bot.settings.default_admin_role_ids)


async def member_level(bot: AnnouncementBot, guild: discord.Guild, member: discord.Member) -> Optional[str]:
    """'owner', 'admin' or None for this member in this server."""
    settings = await get_settings(bot, guild.id)
    perms = member.guild_permissions
    return access_level(
        administrator=perms.administrator, manage_guild=perms.manage_guild,
        user_id=member.id, role_ids=[r.id for r in member.roles], guild_owner_id=guild.owner_id,
        global_owner_ids=bot.settings.owner_ids, owner_role_ids=settings["owner_role_ids"],
        admin_role_ids=settings["admin_role_ids"],
    )


def _hex(color: object) -> str:
    value = getattr(color, "value", None)
    return "#%06X" % value if isinstance(value, int) and 0 <= value <= 0xFFFFFF else "#20C879"


async def with_banner(embed: discord.Embed, *, kicker: str = "Announcement panel"
                      ) -> tuple[discord.Embed, Optional[discord.File]]:
    """Put a banner image at the bottom of an embed that has no image of its own."""
    if embed.image and embed.image.url:
        return embed, None
    png = await asyncio.to_thread(render_banner, embed.title or "", kicker, _hex(embed.color))
    embed.set_image(url="attachment://banner.png")
    return embed, discord.File(io.BytesIO(png), filename="banner.png")


async def embed_kwargs(embed: discord.Embed, *, kicker: str = "Announcement panel") -> dict:
    """Keyword arguments (embed and files) for send/reply calls, banner included."""
    embed, file = await with_banner(embed, kicker=kicker)
    return {"embed": embed, "files": [file]} if file else {"embed": embed}


async def reply(interaction: discord.Interaction, content: str | None = None, *,
                embed: discord.Embed | None = None, view: discord.ui.View | None = None,
                kicker: str = "Announcement panel") -> None:
    """Ephemeral reply, whichever response form is still available. Embeds get a banner."""
    kwargs: dict = {"ephemeral": True}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs.update(await embed_kwargs(embed, kicker=kicker))
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def edit_embed(interaction: discord.Interaction, embed: discord.Embed, *,
                     view: discord.ui.View | None = None, kicker: str = "Announcement panel") -> None:
    """Replace the message a component sits on with a bannered embed (old attachments are cleared)."""
    embed, file = await with_banner(embed, kicker=kicker)
    await interaction.response.edit_message(embed=embed, attachments=[file] if file else [], view=view)


async def require_admin(interaction: discord.Interaction, *, owner: bool = False) -> bool:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await reply(interaction, "This panel can only be used inside a server.")
        return False
    bot: AnnouncementBot = interaction.client  # type: ignore[assignment]
    level = await member_level(bot, interaction.guild, interaction.user)
    if level is None:
        await reply(interaction, "You need **Manage Server**, an admin role, or owner access to use this.")
        return False
    if owner and level != "owner":
        await reply(interaction, "Only owners can change these settings.")
        return False
    return True


async def resolve_recipients(guild: discord.Guild, role: Optional[discord.Role], limit: int) -> list[int]:
    """Unique, non-bot member IDs. Needs the Server Members intent."""
    if not guild.chunked:
        await guild.chunk()  # one gateway request; afterwards the whole list is in memory
    ids: set[int] = set()
    for member in (role.members if role is not None else guild.members):
        if member.bot:
            continue
        ids.add(member.id)
        if len(ids) > limit:
            raise ValidationError(f"This audience exceeds the configured limit of {limit:,} members.")
    return sorted(ids)


# ---------------------------------------------------------------- view helpers
def _disable_all(view: discord.ui.View) -> None:
    for item in view.children:
        item.disabled = True  # type: ignore[attr-defined]


def _button(label: str, style: discord.ButtonStyle, handler: Callable[[discord.Interaction], Awaitable[None]],
            *, emoji: str | None = None, disabled: bool = False, custom_id: str | None = None) -> discord.ui.Button:
    button = discord.ui.Button(label=label, style=style, emoji=emoji, disabled=disabled, custom_id=custom_id)
    button.callback = handler  # type: ignore[assignment]
    return button


class BaseView(discord.ui.View):
    """Timeout handling and error reporting shared by every panel view."""

    def __init__(self, timeout: float | None = VIEW_TIMEOUT):
        super().__init__(timeout=timeout)
        self.message: Optional[discord.Message] = None

    async def on_timeout(self) -> None:
        _disable_all(self)
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass  # message deleted or token expired; nothing to update

    async def on_error(self, interaction: discord.Interaction, error: Exception,
                       item: discord.ui.Item) -> None:
        log.exception("Panel interaction failed", exc_info=error)
        try:
            await reply(interaction, "Something went wrong. The error has been logged; please try again.")
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------- embeds and images
def dashboard_embed(active: Optional[dict], counts: Optional[dict], recent: list[dict]) -> discord.Embed:
    embed = discord.Embed(
        title=f"{emoji('announcement')} Announcement Dashboard",
        description=(f"{emoji('sparkles')} Create announcements, track delivery and manage running campaigns.\n"
                      f"{emoji('thunder')} Every send is previewed and confirmed twice before it starts."),
        color=EMERALD,
        timestamp=discord.utils.utcnow(),
    )
    if active:
        pct = progress_percent(counts or {}, active["total_recipients"])
        embed.add_field(
            name=f"{emoji('fire')} Active campaign #{active['id']} · {status_label(active['status'])}",
            value=(f"{emoji('grow')} `{progress_bar(pct)}` **{pct}%**\n"
                   f"{emoji('thunder')} Speed: **{active['delay_seconds']}s** per member"),
            inline=False,
        )
    else:
        embed.add_field(name=f"{emoji('eye')} Active campaign",
                        value="None. Start a new announcement below.", inline=False)
    embed.add_field(name=f"{emoji('trophy')} Recent campaigns", value=recent_lines(recent), inline=False)
    embed.set_footer(text="Only you can see this panel")
    return embed


def recent_lines(campaigns: list[dict]) -> str:
    if not campaigns:
        return "No campaigns yet."
    return "\n".join(
        f"`#{c['id']}` {status_label(c['status'])} · **{discord.utils.escape_markdown(c['title'])[:48]}** · "
        f"{c['total_recipients']:,} recipients"
        for c in campaigns
    )


def campaign_embed(campaign: dict, counts: dict[str, int], reasons: list[tuple[str, int]]) -> discord.Embed:
    total = campaign["total_recipients"]
    pct = progress_percent(counts, total)
    embed = discord.Embed(
        title=f"Campaign #{campaign['id']} · {status_label(campaign['status'])}",
        description=f"**{discord.utils.escape_markdown(campaign['title'])}**",
        color=_status_color(campaign["status"]),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name=f"{emoji('grow')} Progress", value=f"`{progress_bar(pct)}` **{pct}%** of {total:,}", inline=False)
    embed.add_field(
        name=f"{emoji('announcement')} Delivery",
        value=(f"{emoji('yes')} Sent: **{counts['sent']:,}**\n{emoji('no')} Failed: **{counts['failed']:,}**\n"
               f"{emoji('loading')} Pending: **{counts['pending']:,}**"),
        inline=True,
    )
    embed.add_field(
        name=f"{emoji('alert')} Attention",
        value=(f"❔ Uncertain: **{counts['uncertain']:,}**\n⏭️ Skipped: **{counts['skipped']:,}**\n"
               f"{emoji('thunder')} Delay: **{campaign['delay_seconds']}s**"),
        inline=True,
    )
    if reasons:
        embed.add_field(name=f"{emoji('alert')} Top reasons",
                        value="\n".join(f"• {n:,} × {r[:120]}" for r, n in reasons[:4]), inline=False)
    if counts["pending"] and campaign["status"] in ("queued", "running", "paused"):
        embed.add_field(name=f"{emoji('loading')} Estimate", value=estimate_duration(counts["pending"], campaign["delay_seconds"]),
                        inline=True)
    embed.add_field(
        name=f"{emoji('star')} Timeline",
        value=(f"Created {short_time(campaign['created_at'])}\nStarted {short_time(campaign['started_at'])}\n"
               f"Completed {short_time(campaign['completed_at'] or campaign['cancelled_at'])}"),
        inline=False,
    )
    embed.set_footer(text="Uncertain = Discord may have delivered it; these are never resent automatically.")
    return embed


def preview_embed(draft: dict, recipients: int) -> discord.Embed:
    embed = discord.Embed(
        title=f"{emoji('eye')} Review your announcement",
        description=(f"**{discord.utils.escape_markdown(draft['title'])}**\n\n"
                     f"{discord.utils.escape_markdown(draft['message'])[:1500]}"),
        color=discord.Color.from_str(draft["color"]),
    )
    embed.add_field(name=f"{emoji('announcement')} Format", value=format_name(draft.get("format")), inline=True)
    embed.add_field(name=f"{emoji('giveaway')} Recipients", value=f"**{recipients:,}** eligible members",
                    inline=True)
    embed.add_field(name=f"{emoji('thunder')} Delay", value=f"{draft['delay_seconds']} seconds", inline=True)
    embed.add_field(name=f"{emoji('loading')} Estimated time",
                    value=estimate_duration(recipients, draft["delay_seconds"]), inline=True)
    embed.add_field(name=f"{emoji('ping')} Ping", inline=True,
                    value=f"{emoji('like')} On: each member is mentioned in their DM" if draft.get("ping")
                    else f"{emoji('dislike')} Off")
    embed.add_field(name=f"{emoji('star')} Footer", value=draft["footer"] or "Default", inline=True)
    if draft.get("format") == "youtube":
        links = f"{emoji('yes')} **Open YouTube** → {draft['youtube_url']}"
        if draft.get("announcement_url"):
            links += f"\n{emoji('yes')} **Open Announcement** → {draft['announcement_url']}"
        else:
            links += "\nNo announcement link: only the YouTube button is shown."
        embed.add_field(name=f"{emoji('eye')} Buttons", value=links[:1000], inline=False)
    if draft.get("source_url"):
        images = len(draft.get("attachments") or [])
        embed.add_field(name=f"{emoji('announcement')} Copied from a message", inline=False,
                        value=f"[Jump to original]({draft['source_url']})"
                              + (f" · {images} image(s) attached" if images else ""))
    embed.set_footer(text="Nothing is sent until you confirm twice. Bots are excluded.")
    return embed


def history_embed(campaigns: list[dict]) -> discord.Embed:
    embed = discord.Embed(title=f"{emoji('trophy')} Campaign history", color=EMERALD)
    embed.description = recent_lines(campaigns) if campaigns else "No campaigns yet."
    return embed


def settings_embed(settings: dict, owner_count: int) -> discord.Embed:
    embed = discord.Embed(title="⚙️ Panel settings", color=EMERALD)
    embed.add_field(name="Command prefix", value=f"`{settings['prefix']}`", inline=False)
    embed.add_field(name=f"{emoji('star')} Admin roles", value=_role_lines(settings["admin_role_ids"]), inline=True)
    embed.add_field(name=f"{emoji('trophy')} Owner roles", value=_role_lines(settings["owner_role_ids"]), inline=True)
    embed.add_field(name=f"{emoji('fire')} Global owners", value=f"{owner_count} configured (always have access)", inline=False)
    embed.set_footer(text="Admins can use commands. Only owners can change these settings.")
    return embed


def _role_lines(role_ids: list[int]) -> str:
    return "\n".join(f"<@&{rid}>" for rid in role_ids) if role_ids else "None"


def notice(title: str, text: str, color: discord.Color = EMERALD) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=color)


def _status_color(status: str) -> discord.Color:
    return {"running": BLUE, "queued": BLUE, "paused": AMBER, "completed": EMERALD,
            "cancelled": RED, "draft": GREY}.get(status, GREY)


def _image_embed(embed: discord.Embed, name: str) -> discord.Embed:
    return embed.set_image(url=f"attachment://{name}")


async def dashboard_payload(bot: AnnouncementBot, guild_id: int) -> tuple[discord.Embed, dict | None]:
    active = await bot.db.active_campaign(guild_id)
    counts = await bot.db.campaign_counts(active["id"]) if active else None
    recent = await bot.db.list_campaigns(guild_id, RECENT_LIMIT)
    return dashboard_embed(active, counts, recent), active


async def dashboard_message(bot: AnnouncementBot, guild: discord.Guild):
    """Embed, image file and recent rows for the dashboard."""
    active = await bot.db.active_campaign(guild.id)
    counts = await bot.db.campaign_counts(active["id"]) if active else None
    recent = await bot.db.list_campaigns(guild.id, RECENT_LIMIT)
    png = await asyncio.to_thread(render_dashboard, guild_name=guild.name, active=active,
                                  counts=counts, recent=recent)
    file = discord.File(io.BytesIO(png), filename="dashboard.png")
    embed = _image_embed(dashboard_embed(active, counts, recent), "dashboard.png")
    return embed, file, recent


async def campaign_message(bot: AnnouncementBot, guild: discord.Guild, campaign: dict):
    counts = await bot.db.campaign_counts(campaign["id"])
    reasons = await bot.db.failure_reasons(campaign["id"])
    png = await asyncio.to_thread(render_campaign, guild_name=guild.name, campaign=campaign,
                                  counts=counts, reasons=reasons)
    file = discord.File(io.BytesIO(png), filename="campaign.png")
    return _image_embed(campaign_embed(campaign, counts, reasons), "campaign.png"), file


async def preview_payload(draft: dict, guild_name: str, recipients: int, *,
                          with_image: bool = True) -> tuple[discord.Embed, list[discord.File]]:
    """Embed and files for the review screen. Only the image format has a rendered card;
    text and YouTube drafts get the panel banner. ``with_image=False`` keeps the card already on screen."""
    if draft.get("format", "image") == "image":
        embed = _image_embed(preview_embed(draft, recipients), "preview.png")
        return embed, [await render_preview_file(draft, guild_name)] if with_image else []
    embed, banner = await with_banner(preview_embed(draft, recipients), kicker="Review")
    return embed, [banner] if banner else []


async def render_preview_file(draft: dict, guild_name: str) -> discord.File:
    png = await asyncio.to_thread(
        render_png, title=draft["title"], message=draft["message"], server_name=guild_name,
        footer=draft["footer"], accent_hex=draft["color"],
    )
    return discord.File(io.BytesIO(png), filename="preview.png")


# ---------------------------------------------------------------- launcher (public, no data)
class LauncherView(BaseView):
    """Posted publicly by ,announce. Shows no campaign data; the button checks access, then
    opens the private dashboard. Registered as a persistent view in setup_hook."""

    def __init__(self, bot: AnnouncementBot):
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(_button("Open admin panel", discord.ButtonStyle.success, self.open_panel,
                              emoji=emoji("announcement"), custom_id=PANEL_BUTTON_ID))

    async def open_panel(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await open_dashboard(interaction, self.bot)


async def open_dashboard(interaction: discord.Interaction, bot: AnnouncementBot) -> None:
    embed, file, recent = await dashboard_message(bot, interaction.guild)  # type: ignore[arg-type]
    view = DashboardView(bot, interaction.guild.id, recent)  # type: ignore[union-attr]
    await interaction.response.send_message(embed=embed, file=file, view=view, ephemeral=True)
    view.message = await interaction.original_response()


# ---------------------------------------------------------------- dashboard
class DashboardView(BaseView):
    def __init__(self, bot: AnnouncementBot, guild_id: int, recent: list[dict]):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.add_item(_button("New announcement", discord.ButtonStyle.success, self.new_announcement,
                              emoji=emoji("announcement")))
        self.add_item(_button("From message link", discord.ButtonStyle.primary, self.open_link, emoji="🔗"))
        self.add_item(_button("Image Studio", discord.ButtonStyle.primary, self.open_studio, emoji="🎨"))
        self.add_item(_button("Refresh", discord.ButtonStyle.secondary, self.refresh, emoji=emoji("loading")))
        self.add_item(_button("History", discord.ButtonStyle.secondary, self.history, emoji=emoji("trophy")))
        self.add_item(_button("Settings", discord.ButtonStyle.secondary, self.open_settings, emoji="⚙️"))
        if recent:
            select = discord.ui.Select(
                placeholder="Open a campaign…", min_values=1, max_values=1,
                options=[discord.SelectOption(label=f"#{c['id']} {c['title'][:80]}",
                                              value=str(c["id"]),
                                              description=STATUS_NAMES.get(c["status"], c["status"].title()),
                                              emoji=status_icon(c["status"]) or None)
                         for c in recent],
            )
            select.callback = self.open_campaign  # type: ignore[assignment]
            self.add_item(select)

    async def new_announcement(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await reply(interaction, embed=format_picker_embed(), view=FormatView(self.bot))

    async def open_link(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await interaction.response.send_modal(LinkModal(self.bot))

    async def open_studio(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await interaction.response.send_modal(StudioModal())

    async def refresh(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        embed, file, recent = await dashboard_message(self.bot, interaction.guild)
        view = DashboardView(self.bot, self.guild_id, recent)
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
        view.message = await interaction.original_response()

    async def history(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        campaigns = await self.bot.db.list_campaigns(self.guild_id, 10)
        await reply(interaction, embed=history_embed(campaigns), kicker="Campaign history")

    async def open_settings(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        view = SettingsView(self.bot, self.guild_id, await get_settings(self.bot, self.guild_id))
        await reply(interaction, embed=settings_embed(view.settings, len(self.bot.settings.owner_ids)),
                    view=view, kicker="Settings")
        view.message = await interaction.original_response()

    async def open_campaign(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        campaign_id = int(interaction.data["values"][0])  # type: ignore[index]
        await send_campaign_panel(interaction, self.bot, self.guild_id, campaign_id)


async def send_campaign_panel(interaction: discord.Interaction, bot: AnnouncementBot,
                              guild_id: int, campaign_id: int) -> None:
    campaign = await bot.db.get_campaign(guild_id, campaign_id)
    if campaign is None or campaign["status"] == "draft":
        await reply(interaction, "That campaign was not found in this server.")
        return
    embed, file = await campaign_message(bot, interaction.guild, campaign)
    view = CampaignView(bot, guild_id, campaign)
    await interaction.response.send_message(embed=embed, file=file, view=view, ephemeral=True)
    view.message = await interaction.original_response()


# ---------------------------------------------------------------- settings (owners edit)
class PrefixModal(discord.ui.Modal):
    def __init__(self, bot: AnnouncementBot, guild_id: int, current: str):
        super().__init__(title="Command prefix", timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.prefix_input = discord.ui.TextInput(label="New prefix (1–5 characters)", max_length=5,
                                                 default=current, placeholder=",")
        self.add_item(self.prefix_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction, owner=True):
            return
        try:
            prefix = validate_prefix(str(self.prefix_input.value))
        except ValidationError as exc:
            await reply(interaction, str(exc))
            return
        await self.bot.db.update_guild_settings(self.guild_id, self.bot.settings.default_prefix,
                                                self.bot.settings.default_admin_role_ids, prefix=prefix)
        log.info("Command prefix changed for guild %s", self.guild_id)
        await reply(interaction, f"Prefix changed to `{prefix}`. Commands now start with `{prefix}`.")


class SettingsView(BaseView):
    def __init__(self, bot: AnnouncementBot, guild_id: int, settings: dict):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.bot = bot
        self.guild_id = guild_id
        self.settings = settings
        self.add_item(_button("Change prefix", discord.ButtonStyle.primary, self.change_prefix, emoji="⌨️"))
        admin_pick = discord.ui.RoleSelect(placeholder="Toggle an admin role…", min_values=1, max_values=1)
        admin_pick.callback = self._toggle("admin_role_ids")  # type: ignore[assignment]
        self.add_item(admin_pick)
        owner_pick = discord.ui.RoleSelect(placeholder="Toggle an owner role…", min_values=1, max_values=1)
        owner_pick.callback = self._toggle("owner_role_ids")  # type: ignore[assignment]
        self.add_item(owner_pick)

    def _toggle(self, field: str):
        async def callback(interaction: discord.Interaction) -> None:
            if not await require_admin(interaction, owner=True):
                return
            role = _first_role(interaction)
            if role is None or role.is_default():
                await reply(interaction, "Pick a real role (not @everyone).")
                return
            current = list(self.settings[field])
            if role.id in current:
                current.remove(role.id)
                verb = "removed from"
            else:
                current.append(role.id)
                verb = "added to"
            self.settings = await self.bot.db.update_guild_settings(
                self.guild_id, self.bot.settings.default_prefix, self.bot.settings.default_admin_role_ids,
                **{field: current},
            )
            log.info("Guild %s %s changed (%s)", self.guild_id, field, verb)
            await edit_embed(interaction, settings_embed(self.settings, len(self.bot.settings.owner_ids)),
                             view=self, kicker="Settings")
            await interaction.followup.send(f"{role.mention} {verb} {field.replace('_', ' ')}.", ephemeral=True)
        return callback

    async def change_prefix(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction, owner=True):
            return
        await interaction.response.send_modal(PrefixModal(self.bot, self.guild_id, self.settings["prefix"]))


def _first_role(interaction: discord.Interaction) -> Optional[discord.Role]:
    raw = (interaction.data or {}).get("values", [])  # type: ignore[union-attr]
    if not interaction.guild or not raw:
        return None
    return interaction.guild.get_role(int(raw[0]))


# ---------------------------------------------------------------- announcement creation
@dataclass
class SourceMessage:
    """A message copied through its link: text, images and where it came from."""
    url: str
    title: str
    body: str
    images: list[tuple[str, bytes]] = field(default_factory=list)
    skipped_files: int = 0


async def fetch_source(guild: discord.Guild, member: discord.Member, link: MessageLink) -> SourceMessage:
    """Read the linked message. The admin must be able to read that channel themselves."""
    if link.guild_id != guild.id:
        raise ValidationError("That message is from a different server. Use a link from this server.")
    channel = guild.get_channel_or_thread(link.channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(link.channel_id)
        except (discord.NotFound, discord.Forbidden):
            raise ValidationError("I cannot see that channel. Give the bot **View Channel** there.") from None
    if not hasattr(channel, "fetch_message"):
        raise ValidationError("That link does not point to a message in a text channel.")
    perms = channel.permissions_for(member)
    if not (perms.view_channel and perms.read_message_history):
        raise ValidationError("You cannot read that channel yourself, so its messages cannot be copied.")
    try:
        message = await channel.fetch_message(link.message_id)
    except discord.NotFound:
        raise ValidationError("That message no longer exists.") from None
    except discord.Forbidden:
        raise ValidationError("I cannot read that channel. Give the bot **View Channel** and "
                              "**Read Message History** there.") from None

    text = (message.clean_content or "").replace("\u200b", "").strip()
    if not text:  # embed-only announcements
        for embed in message.embeds:
            text = "\n".join(part for part in (embed.title, embed.description) if part).strip()
            if text:
                break
    images: list[tuple[str, bytes]] = []
    skipped = 0
    for attachment in message.attachments:
        usable = ((attachment.content_type or "").startswith("image/")
                  and attachment.size <= MAX_SOURCE_ATTACHMENT_BYTES
                  and len(images) < MAX_SOURCE_ATTACHMENTS)
        if not usable:
            skipped += 1
            continue
        try:
            images.append((attachment.filename, await attachment.read()))
        except discord.HTTPException:
            raise ValidationError("I could not download an image from that message. Try again.") from None
    if not text and not images:
        raise ValidationError("That message has no text or images to send.")
    title, body = split_title_body(text or "See the attached image.")
    return SourceMessage(url=message.jump_url, title=title, body=body, images=images, skipped_files=skipped)


async def start_link_flow(interaction: discord.Interaction, bot: AnnouncementBot,
                          link: MessageLink | str) -> None:
    """Read the linked message and ask who should receive it. The interaction must be deferred."""
    try:
        parsed = link if isinstance(link, MessageLink) else parse_message_link(link)
        source = await fetch_source(interaction.guild, interaction.user, parsed)  # type: ignore[arg-type]
    except ValidationError as exc:
        await reply(interaction, str(exc))
        return
    except discord.HTTPException:
        await reply(interaction, "Discord would not let me read that message. Please try again.")
        return
    embed = discord.Embed(
        title=f"{emoji('yes')} Message found", color=EMERALD,
        description=(f"**{discord.utils.escape_markdown(source.title)}**\n\n"
                     f"{discord.utils.escape_markdown(source.body)[:900]}"),
    )
    images = f"{len(source.images)} image(s) will be included"
    if source.skipped_files:
        images += f"\n{source.skipped_files} file(s) are not supported and will be left out"
    embed.add_field(name=f"{emoji('eye')} Attachments", value=images if source.images or source.skipped_files else "None",
                    inline=True)
    embed.add_field(name=f"{emoji('announcement')} Source", value=f"[Jump to message]({source.url})", inline=True)
    embed.add_field(name=f"{emoji('thunder')} Next step", value="Choose a format, then who should receive it. You will see a preview "
                                            "before anything is sent.", inline=False)
    embed.add_field(name=f"{emoji('announcement')} Format", inline=False,
                    value="Pick how it should look: image card, plain text, or YouTube link (the message must "
                          "contain a YouTube link).")
    await reply(interaction, embed=embed, view=FormatView(bot, source=source))


class LinkModal(discord.ui.Modal):
    def __init__(self, bot: AnnouncementBot):
        super().__init__(title="Announce from a message link", timeout=300)
        self.bot = bot
        self.link_input = discord.ui.TextInput(
            label="Message link", max_length=200,
            placeholder="https://discord.com/channels/… (Copy Message Link)")
        self.add_item(self.link_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await start_link_flow(interaction, self.bot, str(self.link_input.value))


class FormatView(BaseView):
    """First step of a new announcement: how should it look in the member's DM?"""

    def __init__(self, bot: AnnouncementBot, source: Optional[SourceMessage] = None,
                 role_id: Optional[int] = None):
        super().__init__(timeout=300)
        self.bot = bot
        self.source = source
        self.role_id = role_id
        self.add_item(_button("Image card", discord.ButtonStyle.success, self._pick("image"), emoji="🖼️"))
        self.add_item(_button("Plain text", discord.ButtonStyle.primary, self._pick("text"), emoji="💬"))
        self.add_item(_button("YouTube link", discord.ButtonStyle.danger, self._pick("youtube"), emoji="▶️"))

    def _pick(self, fmt: str):
        async def callback(interaction: discord.Interaction) -> None:
            if not await require_admin(interaction):
                return
            if self.role_id is not None:  # /announce_role already chose the audience
                await interaction.response.send_modal(
                    ComposeModal(self.bot, audience="role", role_id=self.role_id, fmt=fmt))
                return
            await reply(interaction, embed=notice(f"{emoji('announcement')} {format_name(fmt)}",
                                                  "Choose who should receive it."),
                        view=AudienceView(self.bot, self.source, fmt))
        return callback


def format_picker_embed() -> discord.Embed:
    embed = notice(f"{emoji('announcement')} New announcement", "Choose how it should look in each member's DM.")
    for fmt, details in FORMAT_DETAILS.items():
        embed.add_field(name=format_name(fmt), value=details, inline=False)
    return embed


def _source_links(fmt: str, source: Optional[SourceMessage]) -> tuple[Optional[str], Optional[str]]:
    """(youtube_url, announcement_url) for an announcement built from a copied message."""
    if fmt != "youtube" or source is None:
        return None, None
    youtube = find_youtube_url(f"{source.title}\n{source.body}")
    if youtube is None:
        raise ValidationError("That message has no YouTube link. Pick another format, or use "
                              "**New announcement → YouTube link** and paste the link.")
    return youtube, source.url


class AudienceView(BaseView):
    def __init__(self, bot: AnnouncementBot, source: Optional[SourceMessage] = None, fmt: str = "image"):
        super().__init__(timeout=300)
        self.bot = bot
        self.source = source
        self.fmt = fmt
        self.add_item(_button("Everyone in server", discord.ButtonStyle.success, self.everyone, emoji="🌍"))
        self.add_item(_button("Choose a role", discord.ButtonStyle.primary, self.choose_role, emoji="🎭"))

    async def everyone(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        if self.source is not None:
            try:
                youtube, link = _source_links(self.fmt, self.source)
            except ValidationError as exc:
                await reply(interaction, str(exc))
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            await create_draft_and_preview(interaction, self.bot, audience="everyone", role=None,
                                           title=self.source.title, message=self.source.body,
                                           footer=None, source=self.source, fmt=self.fmt,
                                           youtube_url=youtube, announcement_url=link)
            return
        await interaction.response.send_modal(ComposeModal(self.bot, audience="everyone", fmt=self.fmt))

    async def choose_role(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await reply(interaction, embed=notice(f"{emoji('star')} Choose a role",
                                              "Only members with this role will receive the announcement."),
                    view=RoleChooseView(self.bot, self.source, self.fmt))


class RoleChooseView(BaseView):
    def __init__(self, bot: AnnouncementBot, source: Optional[SourceMessage] = None, fmt: str = "image"):
        super().__init__(timeout=300)
        self.bot = bot
        self.source = source
        self.fmt = fmt
        select = discord.ui.RoleSelect(placeholder="Select a role…", min_values=1, max_values=1)
        select.callback = self.role_picked  # type: ignore[assignment]
        self.add_item(select)

    async def role_picked(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        role = _first_role(interaction)
        if role is None or role.is_default():
            await reply(interaction, "The @everyone role cannot be used here. Choose a different role.")
            return
        if self.source is not None:
            try:
                youtube, link = _source_links(self.fmt, self.source)
            except ValidationError as exc:
                await reply(interaction, str(exc))
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            await create_draft_and_preview(interaction, self.bot, audience="role", role=role,
                                           title=self.source.title, message=self.source.body,
                                           footer=None, source=self.source, fmt=self.fmt,
                                           youtube_url=youtube, announcement_url=link)
            return
        await interaction.response.send_modal(
            ComposeModal(self.bot, audience="role", role_id=role.id, fmt=self.fmt))


async def create_draft_and_preview(interaction: discord.Interaction, bot: AnnouncementBot, *,
                                   audience: str, role: Optional[discord.Role], title: str, message: str,
                                   footer: Optional[str], source: Optional[SourceMessage] = None,
                                   fmt: str = "image", youtube_url: Optional[str] = None,
                                   announcement_url: Optional[str] = None) -> None:
    """Resolve recipients, store the draft (and copied images), show the preview.
    The interaction must already be deferred."""
    guild = interaction.guild
    assert guild is not None  # guaranteed by require_admin
    try:
        members = await resolve_recipients(guild, role, bot.settings.max_campaign_members)
    except discord.Forbidden:
        await reply(interaction, "I cannot read the member list. Enable **Server Members Intent** in the "
                                 "Developer Portal and make sure the bot can view members.")
        return
    except ValidationError as exc:
        await reply(interaction, str(exc))
        return
    if not members:
        await reply(interaction, "No eligible human members were found for that audience.")
        return
    draft_id = await bot.db.create_draft(
        guild_id=guild.id, admin_id=interaction.user.id, audience=audience,
        role_id=role.id if role else None, title=title, message=message, footer=footer,
        color="#20C879", delay_seconds=bot.settings.default_delay, member_ids=members,
        source_url=source.url if source else None, format=fmt, youtube_url=youtube_url,
        announcement_url=announcement_url,
    )
    if source is not None and source.images:
        paths = await asyncio.to_thread(save_source_files, bot.settings.generated_dir, draft_id, source.images)
        await bot.db.update_draft(guild.id, draft_id, attachments=paths)
    log.info("Draft campaign %s created for guild %s (%s recipients)", draft_id, guild.id, len(members))
    await send_preview(interaction, bot, guild, draft_id, followup=True)


class ComposeModal(discord.ui.Modal):
    """Creates a draft (no draft given) or edits an existing draft's text."""

    def __init__(self, bot: AnnouncementBot, *, audience: str = "everyone", role_id: Optional[int] = None,
                 draft: Optional[dict] = None, fmt: str = "image"):
        super().__init__(title="Edit announcement" if draft else "Create announcement", timeout=600)
        self.bot = bot
        self.audience = audience
        self.role_id = role_id
        self.fmt = draft.get("format", "image") if draft else fmt
        self.draft_id = draft["id"] if draft else None
        self.title_input = discord.ui.TextInput(
            label="Title", max_length=MAX_TITLE, placeholder="Important server update",
            default=draft["title"] if draft else None,
        )
        self.message_input = discord.ui.TextInput(
            label="Message", style=discord.TextStyle.paragraph, max_length=MAX_MESSAGE,
            placeholder="Write the announcement…", default=draft["message"] if draft else None,
        )
        self.footer_input = discord.ui.TextInput(
            label="Footer (optional)", max_length=MAX_FOOTER, required=False,
            placeholder="Staff Team", default=(draft or {}).get("footer"),
        )
        self.youtube_input = self.link_input = None
        self.add_item(self.title_input)
        self.add_item(self.message_input)
        if self.fmt == "youtube":  # Discord allows five inputs: title, message, two links, footer
            self.youtube_input = discord.ui.TextInput(
                label="YouTube link", max_length=200, placeholder="https://youtu.be/…",
                default=(draft or {}).get("youtube_url"))
            self.link_input = discord.ui.TextInput(
                label="Announcement link (optional)", max_length=400, required=False,
                placeholder="https://discord.com/channels/… (the Open Announcement button)",
                default=(draft or {}).get("announcement_url"))
            self.add_item(self.youtube_input)
            self.add_item(self.link_input)
        self.add_item(self.footer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        youtube = link = None
        try:
            title = clean_title(str(self.title_input.value))
            message = clean_message(str(self.message_input.value))
            footer = clean_footer(str(self.footer_input.value or ""))
            if self.youtube_input is not None and self.link_input is not None:
                youtube = parse_youtube_url(str(self.youtube_input.value))
                link = parse_announcement_url(str(self.link_input.value or ""))
        except ValidationError as exc:
            await reply(interaction, str(exc))
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        assert guild is not None  # guaranteed by require_admin

        if self.draft_id is not None:
            changes = {"youtube_url": youtube, "announcement_url": link} if self.fmt == "youtube" else {}
            updated = await self.bot.db.update_draft(guild.id, self.draft_id,
                                                     title=title, message=message, footer=footer, **changes)
            if not updated:
                await interaction.followup.send("This draft is no longer editable.", ephemeral=True)
                return
            await send_preview(interaction, self.bot, guild, self.draft_id, followup=True)
            return

        role = guild.get_role(self.role_id) if self.role_id else None
        if self.audience == "role" and role is None:
            await interaction.followup.send("That role no longer exists. Please start again.", ephemeral=True)
            return
        await create_draft_and_preview(interaction, self.bot, audience=self.audience, role=role,
                                       title=title, message=message, footer=footer, fmt=self.fmt,
                                       youtube_url=youtube, announcement_url=link)


async def send_preview(interaction: discord.Interaction, bot: AnnouncementBot, guild: discord.Guild,
                       draft_id: int, *, followup: bool) -> None:
    draft = await bot.db.get_campaign(guild.id, draft_id)
    if draft is None or draft["status"] != "draft":
        await reply(interaction, "This draft no longer exists.")
        return
    counts = await bot.db.campaign_counts(draft_id)
    view = PreviewView(bot, guild.id, draft_id, draft)
    embed, files = await preview_payload(draft, guild.name, counts["pending"])
    if followup:
        message = await interaction.followup.send(embed=embed, files=files, view=view, ephemeral=True, wait=True)
    else:
        message = await interaction.original_response()
    view.message = message


class PreviewView(BaseView):
    def __init__(self, bot: AnnouncementBot, guild_id: int, draft_id: int, draft: dict):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.draft_id = draft_id
        ping = bool(draft.get("ping"))
        self.add_item(_button("Confirm & start", discord.ButtonStyle.success, self.confirm, emoji=emoji("yes")))
        self.add_item(_button("Edit text", discord.ButtonStyle.primary, self.edit_text, emoji="✏️"))
        self.add_item(_button("Ping: On" if ping else "Ping: Off",
                              discord.ButtonStyle.success if ping else discord.ButtonStyle.secondary,
                              self.toggle_ping, emoji=emoji("ping")))
        self.add_item(_button("Cancel", discord.ButtonStyle.danger, self.discard, emoji=emoji("no")))
        speed = discord.ui.Select(
            placeholder="Sending speed", min_values=1, max_values=1,
            options=[discord.SelectOption(label=delay_choice_label(s), value=str(s), emoji=emoji("thunder"),
                                          default=s == draft["delay_seconds"]) for s in DELAY_CHOICES],
        )
        speed.callback = self.set_speed  # type: ignore[assignment]
        self.add_item(speed)
        colour = discord.ui.Select(
            placeholder="Embed colour", min_values=1, max_values=1,
            options=[discord.SelectOption(label=name, value=value, default=value == draft["color"])
                     for name, value in COLOR_PRESETS.items()],
        )
        colour.callback = self.set_colour  # type: ignore[assignment]
        self.add_item(colour)

    def _guard(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and interaction.guild.id == self.guild_id

    async def _current(self) -> Optional[dict]:
        draft = await self.bot.db.get_campaign(self.guild_id, self.draft_id)
        return draft if draft and draft["status"] == "draft" else None

    async def _refresh(self, interaction: discord.Interaction, *, new_image: bool) -> None:
        draft = await self._current()
        if draft is None:
            await interaction.response.edit_message(content="This draft is no longer available.",
                                                    embed=None, view=None, attachments=[])
            return
        counts = await self.bot.db.campaign_counts(self.draft_id)
        embed, files = await preview_payload(draft, interaction.guild.name, counts["pending"],  # type: ignore[union-attr]
                                             with_image=new_image)
        view = PreviewView(self.bot, self.guild_id, self.draft_id, draft)
        view.message = self.message
        if files:
            await interaction.response.edit_message(embed=embed, attachments=files, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    async def confirm(self, interaction: discord.Interaction) -> None:
        """First press only opens a final check; nothing is queued yet."""
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        draft = await self._current()
        if draft is None:
            await reply(interaction, "This draft is no longer available.")
            return
        recipients = (await self.bot.db.campaign_counts(self.draft_id))["pending"]
        embed = discord.Embed(
            title=f"{emoji('alert')} Final check", color=AMBER,
            description=(f"**{discord.utils.escape_markdown(draft['title'])}** will be sent by DM to "
                         f"**{recipients:,}** members.\n\nOnce members have received it, it cannot be taken back."),
        )
        embed.add_field(name=f"{emoji('announcement')} Format", value=format_name(draft.get("format")), inline=True)
        embed.add_field(name=f"{emoji('ping')} Ping",
                        value=f"{emoji('like')} On" if draft["ping"] else f"{emoji('dislike')} Off", inline=True)
        embed.add_field(name=f"{emoji('thunder')} Speed", value=f"{draft['delay_seconds']}s per member",
                        inline=True)
        embed.add_field(name=f"{emoji('loading')} Estimated time",
                        value=estimate_duration(recipients, draft["delay_seconds"]), inline=True)
        await edit_embed(interaction, embed, view=ConfirmSendView(self.bot, self.guild_id, self.draft_id))

    async def edit_text(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        draft = await self._current()
        if draft is None:
            await reply(interaction, "This draft is no longer available.")
            return
        await interaction.response.send_modal(ComposeModal(self.bot, draft=draft))

    async def toggle_ping(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        draft = await self._current()
        if draft is None:
            await reply(interaction, "This draft is no longer available.")
            return
        await self.bot.db.update_draft(self.guild_id, self.draft_id, ping=not draft["ping"])
        await self._refresh(interaction, new_image=False)

    async def discard(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        await self.bot.db.delete_draft(self.guild_id, self.draft_id)
        await asyncio.to_thread(remove_source_files, self.bot.settings.generated_dir, self.draft_id)
        await edit_embed(interaction, notice(f"{emoji('no')} Draft discarded", "Nothing was sent.", GREY))

    async def set_speed(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        seconds = int(interaction.data["values"][0])  # type: ignore[index]
        await self.bot.db.update_draft(self.guild_id, self.draft_id, delay_seconds=seconds)
        await self._refresh(interaction, new_image=False)

    async def set_colour(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        value = parse_hex_color(interaction.data["values"][0])  # type: ignore[index]
        await self.bot.db.update_draft(self.guild_id, self.draft_id, color=value)
        await self._refresh(interaction, new_image=True)


class ConfirmSendView(BaseView):
    """Second, explicit confirmation before a campaign is queued."""

    def __init__(self, bot: AnnouncementBot, guild_id: int, draft_id: int):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.draft_id = draft_id
        self.add_item(_button("Yes, send now", discord.ButtonStyle.success, self.send_now, emoji=emoji("yes")))
        self.add_item(_button("Go back", discord.ButtonStyle.secondary, self.go_back, emoji="↩️"))

    def _guard(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and interaction.guild.id == self.guild_id

    async def send_now(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        draft = await self.bot.db.get_campaign(self.guild_id, self.draft_id)
        if draft is None or draft["status"] != "draft":
            await reply(interaction, "This draft was already started or discarded.")
            return
        await interaction.response.defer()
        path = None  # text and YouTube announcements have no rendered card
        if draft.get("format", "image") == "image":
            png = await asyncio.to_thread(
                render_png, title=draft["title"], message=draft["message"],
                server_name=interaction.guild.name, footer=draft["footer"], accent_hex=draft["color"],  # type: ignore[union-attr]
            )
            path = await asyncio.to_thread(save_campaign_png, self.bot.settings.generated_dir, self.draft_id, png)
        if not await self.bot.db.activate_draft(self.guild_id, self.draft_id, str(path) if path else None):
            await interaction.followup.send("This draft was already started or discarded.", ephemeral=True)
            return
        log.info("Campaign %s queued for guild %s (ping=%s)", self.draft_id, self.guild_id, draft["ping"])
        done, file = await with_banner(notice(
            f"{emoji('fire')} Campaign #{self.draft_id} queued",
            f"{emoji('giveaway_anim')} Delivery has started in the background. "
            "Open **/announce** to follow progress.", EMERALD))
        await interaction.edit_original_response(embed=done, attachments=[file] if file else [], view=None)

    async def go_back(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction) or not self._guard(interaction):
            return
        draft = await self.bot.db.get_campaign(self.guild_id, self.draft_id)
        if draft is None or draft["status"] != "draft":
            await reply(interaction, "This draft is no longer available.")
            return
        await interaction.response.defer()
        counts = await self.bot.db.campaign_counts(self.draft_id)
        embed, files = await preview_payload(draft, interaction.guild.name, counts["pending"])  # type: ignore[union-attr]
        view = PreviewView(self.bot, self.guild_id, self.draft_id, draft)
        view.message = await interaction.edit_original_response(embed=embed, attachments=files, view=view)


# ---------------------------------------------------------------- campaign control
class CampaignView(BaseView):
    def __init__(self, bot: AnnouncementBot, guild_id: int, campaign: dict):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.campaign_id = campaign["id"]
        status = campaign["status"]
        self.add_item(_button("Pause", discord.ButtonStyle.secondary, self.pause, emoji="⏸️",
                              disabled=status not in ("queued", "running")))
        self.add_item(_button("Resume", discord.ButtonStyle.success, self.resume, emoji="▶️",
                              disabled=status != "paused"))
        self.add_item(_button("Cancel", discord.ButtonStyle.danger, self.cancel, emoji=emoji("no"),
                              disabled=status not in ("queued", "running", "paused")))
        self.add_item(_button("Refresh", discord.ButtonStyle.secondary, self.refresh, emoji=emoji("loading")))
        if status in ("queued", "running", "paused"):
            speed = discord.ui.Select(
                placeholder=f"Speed: {campaign['delay_seconds']}s", min_values=1, max_values=1,
                options=[discord.SelectOption(label=delay_choice_label(s), value=str(s), emoji=emoji("thunder"),
                                              default=s == campaign["delay_seconds"]) for s in DELAY_CHOICES],
            )
            speed.callback = self.set_speed  # type: ignore[assignment]
            self.add_item(speed)

    async def _apply(self, interaction: discord.Interaction, action: str) -> None:
        if not await require_admin(interaction):
            return
        new_status = await self.bot.db.transition(self.guild_id, self.campaign_id, action)
        if new_status is None:
            await reply(interaction, "This campaign cannot be changed in its current state.")
            return
        log.info("Campaign %s %s by administrator", self.campaign_id, action)
        await self._redraw(interaction)

    async def _redraw(self, interaction: discord.Interaction) -> None:
        campaign = await self.bot.db.get_campaign(self.guild_id, self.campaign_id)
        if campaign is None:
            await interaction.response.edit_message(content="Campaign not found.", embed=None, view=None)
            return
        embed, file = await campaign_message(self.bot, interaction.guild, campaign)
        view = CampaignView(self.bot, self.guild_id, campaign)
        view.message = self.message
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)

    async def pause(self, interaction: discord.Interaction) -> None:
        await self._apply(interaction, "pause")

    async def resume(self, interaction: discord.Interaction) -> None:
        await self._apply(interaction, "resume")

    async def cancel(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await reply(interaction,
                    embed=notice(f"{emoji('alert')} Cancel campaign?",
                                 "Pending members will not be contacted. Members already reached keep their DMs.",
                                 RED),
                    view=ConfirmCancelView(self.bot, self.guild_id, self.campaign_id))

    async def refresh(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await self._redraw(interaction)

    async def set_speed(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        seconds = int(interaction.data["values"][0])  # type: ignore[index]
        if not await self.bot.db.set_delay(self.guild_id, self.campaign_id, seconds):
            await reply(interaction, "The speed can only be changed while the campaign is active.")
            return
        await self._redraw(interaction)


class ConfirmCancelView(BaseView):
    def __init__(self, bot: AnnouncementBot, guild_id: int, campaign_id: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.campaign_id = campaign_id
        self.add_item(_button("Yes, cancel campaign", discord.ButtonStyle.danger, self.confirm, emoji=emoji("no")))
        self.add_item(_button("Keep running", discord.ButtonStyle.secondary, self.keep))

    async def confirm(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        new_status = await self.bot.db.transition(self.guild_id, self.campaign_id, "cancel")
        _disable_all(self)
        if new_status is None:
            text, color = "The campaign had already finished or been cancelled.", GREY
        else:
            log.info("Campaign %s cancelled by administrator", self.campaign_id)
            text, color = f"Campaign #{self.campaign_id} cancelled. Pending members will not be contacted.", RED
        await edit_embed(interaction, notice(f"{emoji('no')} Cancellation", text, color))

    async def keep(self, interaction: discord.Interaction) -> None:
        _disable_all(self)
        await edit_embed(interaction, notice(f"{emoji('like')} Kept", "The campaign continues.", EMERALD))


# ---------------------------------------------------------------- image studio
class StudioModal(discord.ui.Modal):
    """Standalone image generator: makes a card from text. Nothing is sent to members."""

    def __init__(self, draft: Optional[dict] = None):
        super().__init__(title="Image Studio", timeout=600)
        draft = draft or {}
        self.title_input = discord.ui.TextInput(
            label="Title", max_length=MAX_TITLE, placeholder="Event night this Friday",
            default=draft.get("title"))
        self.message_input = discord.ui.TextInput(
            label="Text", style=discord.TextStyle.paragraph, max_length=MAX_MESSAGE,
            placeholder="What should the image say?", default=draft.get("message"))
        self.label_input = discord.ui.TextInput(
            label="Top label (optional)", max_length=30, required=False,
            placeholder="OFFICIAL ANNOUNCEMENT", default=draft.get("label"))
        self.footer_input = discord.ui.TextInput(
            label="Footer (optional)", max_length=MAX_FOOTER, required=False,
            placeholder="Staff Team", default=draft.get("footer"))
        for item in (self.title_input, self.message_input, self.label_input, self.footer_input):
            self.add_item(item)
        self.color = draft.get("color", "#20C879")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        try:
            draft = {
                "title": clean_title(str(self.title_input.value)),
                "message": clean_message(str(self.message_input.value)),
                "footer": clean_footer(str(self.footer_input.value or "")),
                "label": " ".join(str(self.label_input.value or "").split())[:30] or None,
                "color": self.color,
            }
        except ValidationError as exc:
            await reply(interaction, str(exc))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = StudioView(draft)
        embed, file = await studio_message(draft, interaction.guild.name)  # type: ignore[union-attr]
        view.message = await interaction.followup.send(embed=embed, file=file, view=view,
                                                       ephemeral=True, wait=True)


async def studio_message(draft: dict, guild_name: str) -> tuple[discord.Embed, discord.File]:
    png = await asyncio.to_thread(
        render_png, title=draft["title"], message=draft["message"], server_name=guild_name,
        footer=draft["footer"], accent_hex=draft["color"], label=draft.get("label"),
    )
    embed = discord.Embed(title="🎨 Image Studio", color=discord.Color.from_str(draft["color"]),
                          description=f"{emoji('heart')} Your image is ready. Change the colour, edit the text, "
                                      "or post it in this channel.")
    embed.set_image(url="attachment://studio.png")
    embed.set_footer(text="Only you can see this preview. Nothing is sent to members.")
    return embed, discord.File(io.BytesIO(png), filename="studio.png")


class StudioView(BaseView):
    def __init__(self, draft: dict):
        super().__init__()
        self.draft = draft
        self.add_item(_button("Post in channel", discord.ButtonStyle.success, self.post, emoji=emoji("announcement")))
        self.add_item(_button("Edit text", discord.ButtonStyle.primary, self.edit, emoji="✏️"))
        self.add_item(_button("Close", discord.ButtonStyle.danger, self.close, emoji=emoji("no")))
        colour = discord.ui.Select(
            placeholder="Colour", min_values=1, max_values=1,
            options=[discord.SelectOption(label=name, value=value, default=value == draft["color"])
                     for name, value in COLOR_PRESETS.items()],
        )
        colour.callback = self.set_colour  # type: ignore[assignment]
        self.add_item(colour)

    async def post(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            await reply(interaction, "I cannot post in this channel.")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        _, file = await studio_message(self.draft, interaction.guild.name)  # type: ignore[union-attr]
        try:
            await channel.send(file=file)  # type: ignore[union-attr]
        except discord.Forbidden:
            await interaction.followup.send("I do not have permission to send files in this channel.",
                                            ephemeral=True)
            return
        await interaction.followup.send(f"{emoji('yes')} Posted.", ephemeral=True)

    async def edit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        await interaction.response.send_modal(StudioModal(self.draft))

    async def close(self, interaction: discord.Interaction) -> None:
        _disable_all(self)
        await edit_embed(interaction, notice("Image Studio", "Closed.", GREY), kicker="Image Studio")

    async def set_colour(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        self.draft["color"] = parse_hex_color(interaction.data["values"][0])  # type: ignore[index]
        await interaction.response.defer()
        embed, file = await studio_message(self.draft, interaction.guild.name)  # type: ignore[union-attr]
        view = StudioView(self.draft)
        view.message = self.message
        await interaction.edit_original_response(embed=embed, attachments=[file], view=view)


class OpenButtonView(BaseView):
    """Public one-button launcher used by prefix commands (modals need an interaction).

    Only the member who ran the command can use the button, so a pasted message link or a
    private panel is never opened by someone else."""

    def __init__(self, bot: AnnouncementBot, kind: str, *, author_id: Optional[int] = None,
                 link: Optional[MessageLink] = None):
        super().__init__(timeout=600)
        self.bot = bot
        self.kind = kind
        self.author_id = author_id
        self.link = link
        label, icon = {"studio": ("Open Image Studio", "🎨"), "settings": ("Open settings", "⚙️"),
                       "link": ("Continue privately", "🔗")}[kind]
        self.add_item(_button(label, discord.ButtonStyle.primary, self.open, emoji=icon))

    async def open(self, interaction: discord.Interaction) -> None:
        if self.author_id is not None and interaction.user.id != self.author_id:
            await reply(interaction, "This button belongs to the person who ran the command.")
            return
        if not await require_admin(interaction, owner=self.kind == "settings"):
            return
        if self.kind == "studio":
            await interaction.response.send_modal(StudioModal())
        elif self.kind == "link" and self.link is not None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            await start_link_flow(interaction, self.bot, self.link)
        else:
            await open_settings(interaction, self.bot)


async def open_settings(interaction: discord.Interaction, bot: AnnouncementBot) -> None:
    current = await get_settings(bot, interaction.guild.id)  # type: ignore[union-attr]
    view = SettingsView(bot, interaction.guild.id, current)  # type: ignore[union-attr]
    await reply(interaction, embed=settings_embed(current, len(bot.settings.owner_ids)), view=view,
                kicker="Settings")
    view.message = await interaction.original_response()


class QuickActionsView(BaseView):
    """Buttons under the help embed: open the tools instead of typing commands."""

    def __init__(self, bot: AnnouncementBot, level: str):
        super().__init__(timeout=600)
        self.bot = bot
        self.add_item(_button("Open panel", discord.ButtonStyle.success, self.panel, emoji=emoji("announcement")))
        self.add_item(_button("From message link", discord.ButtonStyle.primary, self.link, emoji="🔗"))
        self.add_item(_button("Image Studio", discord.ButtonStyle.primary, self.studio, emoji="🎨"))
        if level == "owner":
            self.add_item(_button("Settings", discord.ButtonStyle.secondary, self.settings, emoji="⚙️"))

    async def panel(self, interaction: discord.Interaction) -> None:
        if await require_admin(interaction):
            await open_dashboard(interaction, self.bot)

    async def link(self, interaction: discord.Interaction) -> None:
        if await require_admin(interaction):
            await interaction.response.send_modal(LinkModal(self.bot))

    async def studio(self, interaction: discord.Interaction) -> None:
        if await require_admin(interaction):
            await interaction.response.send_modal(StudioModal())

    async def settings(self, interaction: discord.Interaction) -> None:
        if await require_admin(interaction, owner=True):
            await open_settings(interaction, self.bot)
