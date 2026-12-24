# Discord Announcement Bot

> **New in this repository:** a complete Discord Ticket Replication & Live Sync system
> (`ticket_sync/`, started with `python run.py`) is documented at the end of this README:
> **Discord Ticket Replication & Live Sync**. The announcement bot below is unchanged.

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
---

# Discord Ticket Replication & Live Sync (`ticket_sync`)

This repository now also contains a complete ticket replication system, added **on top of** the
existing announcement bot. The announcement bot files are unchanged (except `requirements.txt`,
`.env.example` and this README), and all 265 of its tests still pass.

Run it with `python run.py`. The announcement bot still runs with `python bot.py`.

## What it does

- Watches the **source category** for new text channels (tickets). When one appears, it creates a
  channel with the **exact same name** in the **destination category** and stores a permanent mapping.
- Copies permission overwrites by matching `@everyone`, members and roles that exist in the
  destination server. Unknown roles are skipped, never guessed.
- Syncs messages in real time both ways using Discord webhooks, so the **author display name and
  avatar** are shown. The owner is always shown transparently as `Owner (Arnav)` — the bot never
  uses the owner's account and never acts as a self-bot.
- Preserves content, embeds, attachments (within a size limit; larger files become links), message
  timestamps in the dashboard, and reply references as a quote line (`Replying to Author: …`).
- Syncs edits and deletions, handles renames, permission changes, threads and channel deletion
  (closing a ticket on either side closes the other side).
- Sends a **configurable initial message sequence** (`Hii`, `Hi` by default) when a ticket is created.
- Keyword **trigger automation** on ticket creation (name matching, once per ticket by default).
- Owner replies through the destination ticket **or** the Admin Panel.
- Persistent duplicate prevention with SQLite unique constraints plus event guards.
- Persistent retry queue with exponential backoff; failed events are never silently dropped.
- A dark navy / red responsive **Admin Panel** with ten sections and a live message stream (SSE).
- **Pillow** graphics for bot status, ticket creation, sync status, errors and dashboard statistics,
  cached by content hash so a graphic is never rendered twice.

## Default configuration (from the brief)

| Setting | Default |
|---|---|
| Source guild / category | `1570423192294522930` / `1570424592655188079` |
| Destination guild / category | `1576631655337037886` / `1576631656171835475` |
| Owner Discord user ID | `1366824047534542910` |
| Owner display name | `Owner (Arnav)` |
| Default ticket name (empty source name only) | `w` |
| Initial messages | `Hii` (delay 0.5s), `Hi` |
| Seeded trigger | `rgb` → `Hii`, `Hi` (seeded **disabled**, enable it in Trigger Management) |

All values can be changed in `.env` or from the Admin Panel. The panel stores overrides in the
database, so the owner ID stays configurable.

## Discord setup

1. Create a bot at https://discord.com/developers/applications and invite it to **both** servers.
2. Enable both privileged intents in the Developer Portal: **Server Members Intent** and
   **Message Content Intent**.
3. Required permissions in both servers (checked on the configured category):
   View Channels, Send Messages, Manage Channels, Manage Messages, Read Message History,
   Manage Webhooks, Manage Threads, Embed Links, Attach Files.
4. Put the bot role above the roles it should manage in both servers.

The **Bot Authentication** page checks the connection and lists every permission with a green or
red indicator for each server.

## Installation and run

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env                 # set TICKET_SYNC_BOT_TOKEN (or BOT_TOKEN) and DASHBOARD_PASSWORD
python run.py                        # bot + Admin Panel on http://localhost:3000
```

Other start modes:

```bash
python run.py --dashboard-only        # panel only, no Discord connection
python run.py --host 127.0.0.1 --port 3000
```

Environment variables for this system (full list in `.env.example`):

- `TICKET_SYNC_BOT_TOKEN` (falls back to `BOT_TOKEN`), `SOURCE_GUILD_ID`, `SOURCE_CATEGORY_ID`,
  `DESTINATION_GUILD_ID`, `DESTINATION_CATEGORY_ID`, `OWNER_USER_ID`, `OWNER_DISPLAY_NAME`,
  `DEFAULT_TICKET_NAME`.
- `DASHBOARD_PASSWORD` (required for panel login; the panel stays locked while empty),
  `DASHBOARD_SECRET_KEY`, `DASHBOARD_HOST`, `DASHBOARD_PORT`, `DASHBOARD_SESSION_HOURS`.
- `TICKET_DATABASE_PATH` (default `data/ticket_sync.sqlite3`), `TICKET_LOG_FILE` (default
  `ticket_sync.log`),   `TICKET_IMAGES_DIR`, `MAX_ATTACHMENT_MB`, `RETRY_MAX_ATTEMPTS`,
  `RETRY_BASE_DELAY`, `RETRY_MAX_DELAY`, `LOG_RETENTION_DAYS` (default `30`).
- `DASHBOARD_COOKIE_SECURE` (default `false`; cookies also get `Secure` automatically when the
  request arrives over HTTPS).
- The Admin Panel binds to `0.0.0.0` by default so it is reachable on a server. Use a long random
  `DASHBOARD_PASSWORD` (at least 16 characters; a shorter value logs a warning at startup) or set
  `DASHBOARD_HOST=127.0.0.1` to listen only on the local machine.

Secrets live only in `.env`. They are never returned by any API route, never rendered in the
panel, never written to logs (a redacting log filter masks tokens), and never sent to the browser.
The token field in the settings object is excluded from `repr`.

If you run `bot.py` (announcement bot) and `run.py` (ticket sync) **at the same time**, use two
separate bot applications (`BOT_TOKEN` and `TICKET_SYNC_BOT_TOKEN`). One bot token should have one
gateway session.

## Admin Panel

Eleven sections, responsive from desktop down to phone width:

1. **Overview** — bot status, source and destination servers, active tickets, replicated channels,
   synchronized messages, active triggers, failed synchronizations, duplicates prevented, last
   activity, generated statistics graphic, recent activity and open errors.
2. **Bot Authentication** — connected/disconnected, bot username and ID, session, per-server
   connection, all nine required permissions per server, last successful sync, status graphic.
3. **Server Configuration** — edit guild IDs, category IDs, owner ID, owner display name and the
   default ticket name; shows verified server and category names, the `.env` value under each
   field, and a warning when a database value differs from `.env`. **Reset to .env value** works
   for every field.
4. **Ticket Management** — search, filter, view source/destination IDs, pause, resume, retry failed
   events, remove a mapping, view activity, send an owner reply.
5. **Live Messages** — real-time table (ticket, sender, message, side, timestamp, status) fed by a
   Server-Sent Events stream, with automatic reconnection.
6. **Real-Time Monitor** — bot connection, gateway heartbeat and latency, Message Content Intent,
   source and destination server/category access, last received event and message, last
   synchronized ticket, last synchronization error, and a live console of real gateway and sync
   events.
7. **Trigger Management** — full visual editor: name, keyword, match mode (partial, exact,
   starts_with, regex), case sensitivity, target, responses (one per line), delay, priority,
   execution limit, enable/disable; plus recent executions.
8. **Message Templates** — add, edit, delete, reorder, enable/disable the initial ticket messages.
9. **Synchronization Logs** — filter by event type, search, auto-refresh.
10. **Error Logs** — open/resolved filters, technical details, resolve one or all.
11. **Advanced Settings** — sync master switch, mirror deletions, sync edits, sync deletes, initial
    messages, webhook mode, retry limits, attachment size limit; environment status without secrets.

Security: single owner login with `DASHBOARD_PASSWORD` (hashed constant-time compare, rate limited
after 5 failures per client address and after 20 failures globally; `X-Forwarded-For` is not
trusted), signed HttpOnly SameSite=Lax session cookie (`Secure` on HTTPS) tied to a server-side
`dashboard_sessions` row so logout and expiry revoke it immediately, CSRF token header on every
write, strict Content-Security-Policy, `X-Frame-Options: DENY`, `nosniff`, no-referrer. All
`/api/*` routes require login; every page requires login. Live stream connections close when the
session expires or logs out, and image serving accepts only generator file names.

Changing a guild or category ID does not close active tickets: existing mappings keep syncing
through the stored channel IDs. New source channels are detected only in the new category (or new
source guild), and new destination channels are created in the new destination category/guild.

## Discord admin commands (prefix `,`)

The ticket sync bot also accepts prefix commands in Discord. Only the configured owner, an
Administrator or a member with Manage Server can use them:

| Command | What it shows |
|---|---|
| `,status` (aliases `,syncstatus`, `,ticketstatus`) | Bot connection, source and destination server/category, missing permissions, active tickets, synced messages, queued retries and open errors |
| `,check` (alias `,synccheck`) | Runs the server/category/permission check again and reports the result |
| `,errors` (alias `,syncerrors`) | The 8 most recent open errors from the Error Logs |

The web Admin Panel already shows the same information in more detail. The ticket sync system
uses the official Discord bot API only; it never uses a user token or self-bot account.

## Architecture

```
run.py                          starts the bot and the Admin Panel (or the panel alone)
ticket_sync/
  bot/
    main.py                     Discord client (commands.Bot), event wiring
    events.py                   discord.py events -> SyncService calls (filters bots/webhooks)
    discord_gateway.py          the only file that calls discord.py; implements Gateway
    gateway.py                  Gateway interface + data classes (used by tests with a fake)
    channel_manager.py          replication, renames, permissions, threads, deletion, catch-up
    message_sync.py             messages, edits, deletes, attachments, quotes, loop guards
    trigger_engine.py           keyword triggers + initial message sequence
    owner_reply.py              owner identity, panel replies, transparent naming
    embeds.py                   Discord embed builders (shared red / navy identity)
  dashboard/
    app.py, auth.py, routes/    Flask app, login/CSRF, pages + JSON API + SSE
    templates/                  11 section pages, base layout, login
    static/css/dashboard.css    navy/red responsive theme (no external assets)
    static/js/dashboard.js      vanilla JS for every section, EventSource live stream
  database/
    db.py, models.py            SQLite access, unique constraints, retry queue, stats
    migrations/001..003_*.sql  versioned schema (PRAGMA user_version)
  services/
    sync_service.py             orchestrator; the panel and events call only this
    retry_service.py            persistent retry queue with exponential backoff
    settings_service.py         runtime settings stored in SQLite and validated
    log_service.py              persistent logs + redaction + dashboard events
    image_service.py            Pillow graphics with on-disk cache
    event_bus.py                in-process pub/sub for the live dashboard
  config/settings.py            env /.env configuration (no side effects on import)
  storage/                      logs and generated images (gitignored)
  tests/                        fake gateway + 123 tests
docs/TICKET_SYNC_TEST_REPORT.md test report
```

### Data flow

- `events.py` receives Discord events, filters bot/webhook messages and unmapped channels, and hands
  work to `SyncService` background tasks so the gateway is not blocked.
- `ChannelManager` checks `channel_mappings.source_channel_id` (unique) before creating anything.
  New channels get a topic marker `[tsync:<source channel id>]`; if the bot stopped after creating
  the destination channel but before saving the mapping, the existing channel is reused, never
  duplicated. On startup, `catch_up()` runs once and replicates unmapped **live text** channels in
  the source category. Closed, removed or deleted mappings are skipped, so old tickets are never
  recreated. A repeated ready event after a reconnect keeps the same session and does not run
  catch-up again.
- `MessageSync` stores every mirrored message in `message_mappings` with unique `source_message_id`
  and `dest_message_id`. A message ID that already exists is never sent back or sent twice. Bot and
  webhook messages are ignored by the event layer, and mapped IDs are ignored in the sync layer, so
  a mirrored message can never loop.
- Owner replies from the destination channel are ordinary owner messages (`DEST → SOURCE`) sent to
  the source ticket through the bot's webhook with username `Owner (Arnav)`. Panel replies do the
  same without posting anything in the destination. The owner's account is never automated.
- Reply references: Discord webhooks cannot set a native reply pointer, so the mirrored message
  starts with a quote line `> **Replying to Author:** snippet` taken from the message mapping or
  fetched from Discord. Reply text itself is unchanged.
- Timestamps: Discord does not allow setting a message timestamp for webhooks, so mirrored messages
  carry Discord's send time; the original timestamp is stored in the database and shown in the
  dashboard and live view.

### Database tables

`settings`, `guild_config`, `channel_mappings`, `message_mappings`, `trigger_rules`,
`trigger_executions`, `synchronization_logs`, `error_logs`, `message_templates`, `bot_sessions`,
`dashboard_sessions`, plus `pending_events` for the retry queue. WAL mode, foreign keys on, every
write in `BEGIN IMMEDIATE` under one connection lock, schema created automatically on first start.

Retention: at startup, logs and trigger executions older than `LOG_RETENTION_DAYS` are deleted
(at least the newest 1,000 rows are kept), resolved error logs and finished retry events older than
that are deleted, and expired panel sessions are removed. Open tickets, mappings and open errors
are never deleted.

### Logged events

`ticket_detected`, `channel_replicated`, `channel_updated`, `channel_deleted`,
`message_synchronized`, `message_edited`, `message_deleted`, `trigger_executed`,
`trigger_skipped`, `duplicate_prevented`, `sync_failed`, `channel_skipped`, `ticket_setup`, `bot_disconnected`,
`bot_reconnected`, `owner_reply`, `retry_executed`. Logs are stored in SQLite, so they survive
restarts, and are also written to the rotating log file.

### Reliability

- discord.py reconnects automatically; disconnect and resume are logged.
- Graceful shutdown (SIGINT/SIGTERM) stops the retry loop, drains or cancels pending sync tasks
  (5 second limit), closes the bot session row, closes the gateway session and the database.
- On start, sessions left `running` by a crash are marked `crashed`; mappings and pending events are
  restored from SQLite.
- Missing channel, missing permission and API errors become error logs, plus a queue entry where a
  retry makes sense (message, edit, delete, channel replication, rename). Backoff: base delay × 2ⁿ,
  capped at the maximum, then the event becomes `dead` and is shown under Error Logs and Ticket
  Management → Retry.
- Webhook permission problems fall back to a bot message with an embed that shows the author name.
  If webhooks are turned off in Advanced Settings, the same fallback is always used.
- A retry whose ticket mapping was closed, removed or deleted is marked done instead of retried.
- Attachment downloads accept only Discord CDN URLs (`cdn.discordapp.com`, `media.discordapp.net`,
  `images-ext-1/2.discordapp.net`), with redirects disabled and `MAX_ATTACHMENT_MB` enforced.
- If a failure happens after the destination channel was created but before the mapping was saved,
  the orphan channel is deleted; the queued retry creates it again safely.

## Ticket Sync — first run checklist

1. `pip install -r requirements.txt`
2. Fill `.env`: `TICKET_SYNC_BOT_TOKEN`, `DASHBOARD_PASSWORD` (long random string), check the guild
   and category IDs.
3. `python run.py`, open the panel, sign in, open **Bot Authentication** and confirm all permissions
   are green in both servers.
4. Create a test channel named `w` in the source category. The destination category should get `w`
   with the ticket embed, and the source ticket should receive `Hii` then `Hi`.
5. Write a message in the source ticket: it must appear in the destination ticket with the author's
   display name. Reply from the destination as the owner: it must appear in the source ticket as
   `Owner (Arnav)`.
6. Edit and delete a message and watch the **Live Messages**, **Real-Time Monitor** and
   **Synchronization Logs** pages.
7. Restart `run.py` and confirm no duplicate channel or message is created.
8. Create a ticket named `rgb-12345`; enable the seeded `rgb` trigger in Trigger Management first if
   you want the keyword-triggered greeting.

## Testing

```bash
python -m pytest -q              # all tests: announcement bot + ticket sync (388)
python -m pytest ticket_sync/tests -q   # ticket sync only (123)
```

See `docs/TICKET_SYNC_TEST_REPORT.md` for details and the list of items that need a live Discord
connection to verify.

## Known limitations of the ticket sync system

- Live Discord behaviour (gateway events, webhooks, channel/permission/thread operations) was not
  tested because no bot token was available. All of it goes through the `Gateway` interface and is
  covered by an in-memory fake; run the first-run checklist in a private test server.
- Reply references are shown as a quote line, not a native Discord reply pointer, because webhooks
  cannot set one.
- Permission overwrites for roles or members that do not exist in the destination server are
  skipped (logged at WARNING). They are never mapped by name.
- Messages larger than `MAX_ATTACHMENT_MB` total attachments are synced as links instead of files.
- Forum channels are not replicated as tickets (text channels and threads are). Thread channels in
  mapped tickets are replicated where Discord allows thread creation.
- A mirrored webhook message keeps the webhook identity ("TicketSync" app tag); the display name and
  avatar are the original author's, and the owner is always labelled `Owner (Arnav)`.
- If the destination message is deleted outside the bot and the ticket is later edited, the edit
  fails and lands in the retry queue/error log rather than recreating the message.
