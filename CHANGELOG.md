# Changelog

## Unreleased — Ticket Sync security and reliability audit

**Real-time replication fixes**
- Fixed the Admin Panel event-loop bridge: `run.py` now calls `service.set_loop(loop)`, so test ticket,
  owner reply, permission check and monitor requests run on the bot loop instead of a new loop.
- Fixed lost first messages: a message in the source category that arrives while its new ticket is
  still being replicated now waits for the mapping and then syncs. It is no longer dropped.
- Added `on_message_edit` and `on_message_delete` handlers next to the raw handlers. A dedupe key
  makes sure the raw and non-raw event of one edit or delete sync only once.
- Mirror webhooks are looked up again after a restart, so edits and deletes of mirrored messages
  work even when the in-memory webhook cache is empty.
- Startup catch-up now detects an active mapping whose destination channel was deleted while the
  bot was offline and recreates that destination channel in place.
- Rename sync now updates both channel names in the mapping for source and destination renames.
- Guild checks now say if a server is missing from the bot or if a category is not visible (check
  the category ID and View Channels permission).
- Added **Real-Time Monitor** page (`/monitor`) and `/api/monitor`: bot connection, gateway heartbeat
  and latency, intents, source/destination server and category access, last received event, last
  received message, last synchronized ticket, last synchronization error and a live event console
  built from real gateway and synchronization logs.

**Security**
- Admin Panel login lockout ignores `X-Forwarded-For` and adds a global limit (20 failures), so a
  spoofed header cannot bypass it. `DASHBOARD_PASSWORD` shorter than 16 characters logs a warning.
- Panel sessions are now stored server-side (`dashboard_sessions`, migration 003). Logout revokes
  the cookie immediately and expired sessions are refused. Cookies get `Secure` on HTTPS (or with
  `DASHBOARD_COOKIE_SECURE=true`).
- Panel API rejects unknown fields, checks all IDs against Discord's snowflake range
  (1..9223372036854775807), and limits image serving to generator file names.
- Live stream closes when the session ends and after at most one hour.
- Attachment downloads only accept Discord CDN URLs with redirects disabled (SSRF guard).
- Non-owners whose display name matches the owner label are shown as `User`, so only `OWNER_USER_ID`
  can appear as `Owner (Arnav)`.
- Mirrored messages copy only allow-listed embed keys. Trigger regexes reject unsafe patterns
  (nested quantifiers, alternation quantifiers, backreferences, >100 characters, slow matches);
  total trigger delay between responses is capped at 30 seconds.

**Reliability**
- SQLite transactions now hold the connection lock for the whole `BEGIN IMMEDIATE`..`COMMIT`
  block, so bot and panel threads cannot interleave on the one connection.
- A retry whose ticket mapping is closed, removed or deleted is marked done instead of retried
  forever. Failed replication after destination channel creation deletes the orphan channel.
- Repeated `on_ready` after reconnect keeps one session and does not repeat catch-up or startup.
  Shutdown drains or cancels pending sync tasks (5 s limit).
- Startup retention cleanup (`LOG_RETENTION_DAYS`, default 30): old logs, trigger records, resolved
  errors, finished retry events and expired panel sessions are removed; tickets and open errors stay.
- Attachment size limit is passed from runtime settings instead of a hardcoded 8 MB.
- Generated image cache is capped at 200 files.
- Server Configuration and Advanced Settings show `.env` values and warn when database values differ;
  reset to `.env` works for every editable key.

**Dependencies and docs**
- Pillow pinned to 13.0.0 (fixes known vulnerabilities in 12.3.0). `requirements-dev.txt` now includes
  `ruff` and `pip-audit`. README, `.env.example` and the ticket sync test report are updated.

## 2.4.0 — Formats, moderation commands, speed

**Announcement formats.** *New announcement* now starts with a format step:
- **Image card**: the existing designed card.
- **Plain text**: a normal text message with no image. If it is too long for one Discord message (2,000
  characters) it is sent as a text-only embed instead, still one message per member.
- **YouTube link**: the video link (Discord shows the player) with an embed and two link buttons,
  **Open YouTube** and **Open Announcement**. The announcement link is optional; without it only the YouTube
  button is shown. From a copied message (`,link`) the YouTube link is found in the text and the message itself
  becomes the *Open Announcement* target.
- Works with the panel, `/announce_role` and the message-link flow. Copied images are attached in every format.
- Database schema 4 (additive): `format`, `youtube_url`, `announcement_url`. Existing campaigns stay `image`.
  The same text sent in another format counts as a different announcement, so it is not skipped as a duplicate.

**New commands** (prefix commands, default `,`):
- `,purge <1-1000 | all> [@user]` (Manage Messages): confirms large purges, keeps pinned messages, only touches
  messages younger than 14 days (Discord's bulk-delete limit).
- `,mute @user [1h] [reason]` / `,unmute @user` (Moderate Members): durations like `10m`, `2h30m`, `1d`; 10 seconds to 28 days.
- `,kick @user [reason]` (Kick Members), `,ban @user|id [reason]` (Ban Members). Role hierarchy is checked for
  both the person and the bot.
- `,dm <userid | username | @user> <message>` and `,mass [user] [amount] [message]` (announcement admins).
  `,mass` asks for whatever is missing, and a reply picks the target. Capped by `MASS_MAX_AMOUNT` (default 25, max 100),
  sent 1.5 seconds apart, with a Stop button.
- `,ping`: gateway, Discord API and database latency.
- `,help` now works for everyone and shows only what the person can use.

**Speed.**
- Guild settings (prefix and roles) are kept in memory. They were read from SQLite on every message the bot saw.
- The bot subscribes only to the gateway events it uses (typing, voice, reactions, invites and webhooks are off).
- Audience lookup uses the member cache instead of paging the REST API.
- Campaign images are read from disk once per campaign, not once per member.
- Message cache reduced to 100 messages.

**Fixes.** Prefix commands now report missing permissions, unknown members and cooldowns clearly.

## 2.3.0 — Emoji and embed refresh

- **13 new custom emoji** (announcement, fire, alert, grow, giveaway, eye, animated giveaway, heart, like,
  dislike, star, trophy, thunder) added next to the existing set. All are in `emojis.py`.
- **Embeds redesigned**: dashboard, campaign report, review, final check, queued, history, settings, help and
  notices now carry matching emoji on titles and fields; dashboard and campaign cards show a live timestamp.
- **Member DMs**: announcement emoji on the title, server name and icon in the author line, custom emoji in the ping line.
- **Per-emoji fallback**: an emoji the bot cannot see now falls back to Unicode on its own; the rest stay custom.
  Previously one missing emoji turned all of them off.
- Buttons and select menus (speed, campaign list) now show emoji.
- Fix: the campaign picker's description printed raw emoji markup; it now shows the plain status name plus the icon.
- Completed campaigns use the trophy instead of the check mark.
- **Flat release layout**: every file sits in the zip root (no folders). `data/` and its sub-folders are created on first start.

## 2.2.0 — Message links, ping, banners

- **Announce from a message link** (`,link`, `/announce_link`, panel button): copies the text and up to 4 images.
  Same-server links only, and the admin must be able to read the source channel.
- **Ping toggle** in the preview: each DM starts with a mention of the member.
- **Final check** step: *Confirm & start* now opens a summary; *Yes, send now* queues the campaign.
- **Banner image** at the bottom of every panel embed (help, settings, history, notices, confirmations).
- **Help** shows quick-action buttons (panel, message link, Image Studio, settings for owners).
- Database schema 3 (additive, idempotent): `ping`, `attachments`, `source_url`.
- Copied images are removed when a draft is discarded and swept at startup if orphaned.
- Fixes: confirming a campaign no longer posts a public "thinking" message in the channel; empty
  optional fields are no longer sent as `None` to Discord; the dashboard Refresh keeps its timeout handling;
  prefix-command DMs report Discord errors instead of failing silently; option menus show the current choice.

## 2.1.0 — Image Studio
- New **Image Studio** (panel button, `/image`, `,image`): standalone image card generator with colour choice, edit and post-in-channel.
- Image renderer accepts an optional top label.
- `,settings` now opens the real settings panel; `/help` and `,help` show owner-only commands only to owners.

## 2.0.0 — Announcement management rewrite

### Behaviour changes
- `/announce` opens a dashboard with buttons and select menus instead of a single "Create" button.
- Announcements are now **drafted, previewed and confirmed** before anything is queued. Previously the campaign
  started as soon as the modal was submitted.
- The "Choose a role" button now opens the role picker. It previously only told the admin to run another command.
- Pause, resume, cancel and speed are available from the dashboard as well as from slash commands.
- Message limits are now 3,500 characters **and** 80 lines. Titles are limited to 100 characters.

### Delivery and safety
- Network errors, timeouts and HTTP 5xx responses are recorded as `uncertain` rather than `failed`, so an
  accepted DM is never resent by a later campaign.
- HTTP 429 returns the member to the queue after the advised wait instead of failing them.
- HTTP 401 pauses the campaign. Five consecutive server or network errors auto-pause it.
- Graceful shutdown lets the current DM finish; the rest stays pending for the next start.
- A missing image file fails only the affected recipient. The worker keeps running.
- Member claiming, dedup checks and status changes run in single `BEGIN IMMEDIATE` transactions.
- Recipient rows can be finished only from `sending`, so a late or duplicate callback cannot overwrite a result.
- The campaign ID is part of every log line. The bot token and Discord-shaped tokens are redacted from logs.
- Every panel callback checks permissions and scopes queries to the interaction's guild.

### Database
- Versioned schema (`PRAGMA user_version = 1`) with CHECK constraints, a foreign key, indexes and a per-recipient attempt counter.
- Automatic migration of version 0 databases. A backup is written first and campaign IDs are kept.
- Online backups at startup and every 6 hours, with pruning.
- Abandoned drafts are removed after 24 hours.
- `aiosqlite` was removed. The standard library `sqlite3` runs on a single locked connection in a worker thread, so the event loop never blocks.
- `busy_timeout` is set and foreign keys are enforced on the connection.

### Images
- Rewritten renderer: text is wrapped by measured pixel width, the canvas height follows the content, and long messages shrink the font instead of being clipped.
- Emoji and control characters are removed before measuring, so no empty boxes appear.
- The gradient is drawn line by line instead of pixel by pixel. Rendering runs in a worker thread.
- Filenames are `campaign-<id>-<random>.png`.
- Custom footer and embed colour are supported.

### Emoji
- Panel buttons, status labels and key embed headers use the server's custom emoji (`emojis.py`).
- At startup the bot checks that it can see each custom emoji. If any are missing it falls back to Unicode and logs a warning.
- `USE_CUSTOM_EMOJI=false` forces Unicode.

### Structure
- Modules: `config.py`, `database.py`, `delivery.py`, `image_generator.py`, `validators.py`, `campaign_format.py`,
  `logging_config.py`, `ui.py`, `bot.py`. Kept flat, so the Pterodactyl startup command stays `python bot.py`.
- Configuration has no import-time side effects. Missing or invalid settings fail fast with a clear message.
- New environment variables: `DATA_DIR`, `BACKUP_DIR`, `BACKUP_KEEP`, `LOG_FILE`.

### Commands
- New: `/announcement_report`.
- Unchanged names: `/announce`, `/announce_role`, `/announcement_speed`, `/announcement_status`,
  `/announcement_pause`, `/announcement_resume`, `/announcement_cancel`, `/announcement_history`.

### Dependencies
- Removed `aiosqlite`. Added `requirements-dev.txt` with pytest.
