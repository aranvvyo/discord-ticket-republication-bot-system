# Discord Announcement Bot

An admin-only Discord announcement system. Admins build an announcement in a panel, review a
rendered preview and the exact recipient count, confirm, and the bot delivers it as a DM with
Pillow-generated artwork. Campaigns can be paused, resumed, cancelled and re-paced while they run.
Every recipient's outcome is stored in SQLite, and no member is ever sent the same announcement twice.

## Features

- **`/announce`** opens the dashboard: active campaign progress, recent campaigns, and buttons for
  new announcements, refresh and history.
- **Audience**: everyone in the server, or one role chosen with Discord's role picker. Bots are excluded
  and each member is counted once, even if they hold several matching roles.
- **Three formats**: image card, plain text, or a YouTube link with *Open YouTube* and *Open Announcement* buttons.
- **Moderation and messaging commands**: `,purge`, `,mute`, `,unmute`, `,kick`, `,ban`, `,dm`, `,mass`, `,ping`.
- **Compose → Preview → Confirm**: nothing is sent until you press *Confirm & start*. The preview shows
  the artwork, recipient count, estimated time, and lets you change sending speed, embed colour and text.
- **Sending speed**: 5, 10 or 15 seconds between attempts, changeable at any time.
- **Campaign control**: pause, resume, cancel (with confirmation), and per-campaign reports.
- **Reliable delivery** with explicit outcomes: `sent`, `failed`, `uncertain`, `skipped`, plus
  `pending` and `sending` while in progress.
- **Pillow artwork**: auto-height, measured word wrap, multi-paragraph text, long titles, emoji-safe
  rendering, and automatic font shrinking for very long messages. Nothing is clipped.
- **Persistence**: WAL-mode SQLite with foreign keys, a versioned schema, automatic migration from the
  previous version, and periodic online backups.
- **Logging** with timestamps and campaign IDs. The bot token is redacted from every log line, including
  tracebacks.

## Delivery guarantees

| Situation | What the bot does |
|---|---|
| DM confirmed by Discord | Marked `sent` |
| DMs closed, bot blocked, user not found | Marked `failed` with the reason; the worker continues |
| HTTP 429 (rate limited) | Discord did not accept the message, so it is retried after the advised wait (up to 3 times) |
| Timeout, dropped connection, HTTP 5xx | Marked `uncertain`. Discord may already have delivered it, so it is **never resent automatically** |
| Unexpected exception during a send | Marked `uncertain` for the same reason |
| Bot process stops mid-send | On restart the row becomes `uncertain`; the campaign resumes with the remaining members |
| HTTP 401 (token rejected) | Campaign is paused; nothing else is attempted |
| 5 consecutive server or network errors | Campaign auto-pauses so the bot does not hammer an outage |
| Same announcement text already reached a member | The member is `skipped` in later campaigns with identical text |

Recipients are claimed inside a single database transaction before any network call, so a member
cannot be claimed twice. The `(campaign_id, user_id)` primary key prevents duplicate recipient rows.

## Discord setup

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and create an application.
2. Under **Bot**, enable the **Server Members Intent** under *Privileged Gateway Intents*. The bot needs it
   to read the member list for the audience.
   Also enable **Message Content Intent**: the `,` prefix commands cannot read your messages without it.
3. Under **OAuth2 → URL Generator**, select the scopes `bot` and `applications.commands`. The bot needs no
   Administrator permission. For the moderation commands give it **Manage Messages**, **Read Message History**,
   **Moderate Members**, **Kick Members** and **Ban Members** (only the ones you plan to use), and put the
   bot's role **above** the roles it should be able to mute, kick or ban.
4. Invite the bot to your server and keep the token private. Never commit `.env`.

Members control whether they accept DMs from server members. Closed-DM members are recorded as `failed`.

## Installation (Windows / Linux / Termux)

Python 3.13 is the target. Python 3.11+ should work.

```bash
cd discord_announcement_bot
python -m venv .venv
source .venv/bin/activate            # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env                 # then set BOT_TOKEN (and GUILD_ID for fast command sync)
python bot.py
```

Set `GUILD_ID` to your test server's ID for instant command registration. Leave it `0` for global sync,
which can take up to an hour to appear.

## Pterodactyl hosting

- Upload the project files. Use a Python 3.13 (or 3.11+) egg or image.
- Install command: `pip install -r requirements.txt`
- Startup command: `python bot.py`
- Put `BOT_TOKEN` and the other settings in the panel's environment variables, or upload a private `.env`.
- Keep `data/` on persistent storage. It holds the SQLite database, generated images and backups.
- Run **one** bot process per database. Two processes writing the same SQLite file are not supported.

## Emoji

The panel, embeds, buttons, select menus and member DMs use the server's custom emoji. A custom emoji only
renders for a bot in the server that owns it. At startup the bot checks every emoji; any it cannot see are
logged and replaced by a Unicode symbol one by one, while the rest keep working. Set `USE_CUSTOM_EMOJI=false`
to always use Unicode.

| Name | Used for |
|---|---|
| `announcementxx` | titles, launcher and "New announcement" buttons, DM titles |
| `sparklesxx` (animated) | dashboard, help and review headers |
| `pingxx` (animated) | ping field and button, ping line in DMs |
| `loading` (animated) | pending counts, estimates, refresh buttons |
| `yesxx` / `noxx` | sent / failed, confirm / cancel |
| `firexx` | active campaign, queued, global owners |
| `alertxx` | final check, cancel prompt, attention and failure reasons |
| `growxx` | progress and reports |
| `eyexx` | review / preview and attachments |
| `giveawayxx` | recipients |
| `giveawayemojixx` (animated) | "campaign queued" confirmation |
| `heartxx` | Image Studio |
| `likexx` / `dislikexx` | ping On / Off, "Keep running" |
| `starxx` | timeline, footer, admin roles, help prefix |
| `trophyxx` | completed campaigns, history, owner roles |
| `thunderxx` | sending speed and delay |

To change one, edit its line in `emojis.py` (markup `<:name:id>` or `<a:name:id>` for animated).

## Commands

| Command | Purpose |
|---|---|
| `/announce` | Open the dashboard (admins only, ephemeral) |
| `/announce_role role:<role>` | Start an announcement for one role |
| `/announce_link` or `,link` | Announce an existing message (by link or reply) |
| `/image` or `,image` | Image Studio: generate a text image card (title, text, label, footer, colour) |
| `/settings` or `,settings` | Prefix, admin roles and owner roles (owners change, admins view) |
| `/help` or `,help` | Commands you can use (`,help` works for everyone and shows only what you can use) |
| `/announcement_speed seconds:<5\|10\|15>` | Change the delay of the active campaign |
| `/announcement_status` | Progress of recent campaigns |
| `/announcement_pause campaign_id:<id>` | Pause a campaign |
| `/announcement_resume campaign_id:<id>` | Resume a paused campaign |
| `/announcement_cancel campaign_id:<id>` | Cancel a campaign; pending members are skipped |
| `/announcement_history` | The 10 most recent campaigns |
| `/announcement_report campaign_id:<id>` | Outcome counts and top failure reasons |

Every announcement command checks **Administrator**, **Manage Server**, or a user ID listed in `OWNER_IDS`. Campaign
commands only ever see campaigns from the server where they are run.

### Moderation and messaging (prefix commands)

| Command | Who can use it | What it does |
|---|---|---|
| `,purge <1-1000 \| all> [@user]` | Manage Messages | Deletes recent messages. `all` and `max` mean everything that can be deleted. Amounts over 100 and `all` ask for a button confirmation. Pinned messages stay, and messages older than 14 days are skipped (Discord cannot bulk-delete them). |
| `,mute @user [1h] [reason]` | Moderate Members | Timeout from 10 seconds to 28 days. Default `1h`. Examples: `,mute @user 30m`, `,mute @user 2h30m spam`. |
| `,unmute @user` | Moderate Members | Removes the timeout. |
| `,kick @user [reason]` | Kick Members | Kicks a member. |
| `,ban @user\|id [reason]` | Ban Members | Bans a member, or a user ID that already left. |
| `,dm <userid \| username \| @user> <message>` | Announcement admins | DMs one member. You can also reply to their message with `,dm <message>`. |
| `,mass [user] [amount] [message]` | Announcement admins | DMs one member the same message several times. Missing parts are asked for (see below). |
| `,ping` | Everyone | Gateway, Discord API and database latency. |

Kick, ban and mute check that the person running them outranks the target, and that the bot's own role is
higher still. Nobody can act on themselves, the bot or the server owner. The bot needs the matching permission too
(Manage Messages and Read Message History, Moderate Members, Kick Members, Ban Members); the error message says which one is missing.

**`,mass`** takes the user and the amount in either order, then the message. Anything missing is asked for in the channel
(type `cancel` to stop):

```
,mass @user hello      → asks: how many times?
,mass Hello            → asks: who? (username, ID or @mention), then how many
,mass 10               → asks: who? and what message?
,mass @user 5 hello    → sends right away
reply to a message + ,mass 5 hello   → the replied-to author is the target
```

Only members of the server can be targeted, bots cannot be DMed, and a Stop button ends a run early. The amount is capped by
`MASS_MAX_AMOUNT` (default 25, never above 100) and messages go out 1.5 seconds apart, because Discord flags bots that
send bursts of DMs. A username that is also an ordinary word can be matched by mistake; use an @mention or an ID when it matters.

## Announcement formats

Press **New announcement** in the panel (or run `/announce_role`, `,link`) and choose:

| Format | What members get |
|---|---|
| Image card | Embed with the rendered card, as before |
| Plain text | A normal text message, no image. Over 2,000 characters it becomes a text-only embed |
| YouTube link | The video, an embed with your text, and two buttons: **Open YouTube** and **Open Announcement** |

For YouTube you enter the video link and, optionally, an announcement link (for example a link to the announcement message).
Without the second link only *Open YouTube* is shown. youtube.com, youtu.be, Shorts and live links are accepted, and a start
time (`?t=90`) is kept. With `,link` the video link is taken from the copied message, and that message becomes *Open Announcement*.

## Configuration

See `.env.example`. Key values:

- `DEFAULT_DELAY`: initial speed for new campaigns (5, 10 or 15).
- `MAX_CAMPAIGN_MEMBERS`: refuse audiences above this size.
- `BACKUP_KEEP`: how many backups to keep (one is written at startup and every 6 hours).
- `MASS_MAX_AMOUNT`: most times `,mass` may DM one member in a run (default 25, maximum 100).

Message limits: title 100 characters, message 3,500 characters and 80 lines, footer 100 characters.

## Database

File: `data/announcements.sqlite3` (WAL mode, foreign keys on, schema version in `PRAGMA user_version`).

- `campaigns`: one row per campaign. Status is `draft`, `queued`, `running`, `paused`, `completed` or `cancelled`.
- `recipients`: one row per (campaign, member). Status is `pending`, `sending`, `sent`, `failed`, `uncertain` or `skipped`,
  with attempt count, timestamps and failure reason.
- `delivery_dedup`: records which member has already been reached with which content.

**Migration.** Databases created by the previous version (schema 0) are migrated automatically on first start.
Before the migration, the bot writes `announcements.pre-v1.bak.sqlite3` next to the database. Keep that file
until you have confirmed the new version works. Campaign IDs are preserved.

**Backups.** Online, consistent copies are written to `data/backups/` at startup and every 6 hours. The newest
`BACKUP_KEEP` files are kept. To restore, stop the bot and copy a backup over the database file.

**Abandoned drafts.** Drafts that were never confirmed are removed after 24 hours. They are never delivered.

## Announce from a message link

Right-click (long-press) any message in the server, choose **Copy Message Link**, then use one of:

- `,link <message link>`, or reply to the message with `,link`
- `/announce_link link:<message link>`
- Panel → **From message link**

The bot reads the message privately (you must be able to read that channel yourself), then you choose
**Everyone** or **one role**. The first line becomes the title when more text follows; otherwise the title
is "Announcement". Mentions and custom emoji are converted to plain text. Up to 4 images (5 MB each) are
copied and sent with the DM; videos and other files are left out and the preview says how many.
You still get the preview, can edit the text, and must confirm twice.

## Ping

In the preview, **Ping: Off/On** toggles whether each DM starts with a mention of that member
(`🔔 @member new announcement from <server>`). DMs always notify the member; the mention just makes it stand out.

## Banners on every embed

Every panel embed (help, settings, history, notices, confirmations) ends with a generated banner image with
the embed's title. Titles are shortened to fit, so text never overlaps. Embeds that already carry an image
(dashboard, previews, reports, Image Studio) keep their own.

## Image Studio

Open **Image Studio** on the `/announce` dashboard, or run `/image` or `,image`. Enter a title, text, optional top label and footer, then pick a colour. The card is previewed privately; **Post in channel** shares the image, **Edit text** reopens the form. Nothing is sent to members.

## Access

Default prefix `,`. Default admin roles `1552998371269017681`, `1539827114239336586`, `1539827114239336587` get the panel and every command. Global owners `975637404344004639` and `1366824047534542910` always have full access. Owners can add or remove admin roles and owner roles and change the prefix from **Settings** in the panel.

## Using the panel

1. Run `/announce`, then **New announcement**.
2. Choose **Everyone in server** or **Choose a role** (or start from **From message link**).
3. Fill in the title, message and optional footer.
4. Review the preview. Adjust speed or colour if needed, or **Edit text**.
5. Press **Confirm & start**, then **Yes, send now** on the final check. Use `/announce` → open the campaign to pause, resume, cancel or change speed.

## Troubleshooting

- **Slash commands missing**: set `GUILD_ID` for test-server sync, restart, and check the `applications.commands` scope.
- **"I cannot read the member list"**: enable the Server Members Intent in the Developer Portal.
- **Prefix commands do nothing**: enable the Message Content Intent in the Developer Portal.
- **"Their highest role is not below mine"** (mute, kick, ban): drag the bot's role above that member's highest role in Server Settings → Roles.
- **Many `failed` results**: usually closed DMs or blocked bot. Read the report's top reasons.
- **`uncertain` results**: Discord may or may not have delivered these. They are not resent. Check with the members directly if it matters.
- **Campaign auto-paused**: check the Discord status page, then resume the campaign.
- **Image missing**: `data/generated` was removed or moved. The affected members are marked `failed` and nothing else is affected.

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest -v
```

The tests use temporary SQLite databases and fake senders. They never contact Discord and never send DMs.
See `TEST_REPORT.md` for the most recent results.

## Known limitations

- Emoji and symbol characters are removed from the **artwork** because the bundled fonts cannot draw them.
  They remain in the Discord embed text, which renders them natively.
- Members who do not share the server or have DMs closed will always fail. The bot cannot bypass DM privacy.
- A failed member is not retried by a later campaign with different text. Uncertain members are never retried
  automatically, by design.
- Identical text is blocked for members already reached, even by a deliberate repeat. The report shows these as skipped.
- The audience is a snapshot taken when the draft is created. Members who join later are not included.
- The Discord layer (`ui.py`, `bot.py`) follows the discord.py 2.x API but was not exercised against a live
  Discord connection. Run it in a test server before production use.
- Only one bot process should use a database.
