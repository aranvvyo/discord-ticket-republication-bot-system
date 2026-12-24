# Ticket Sync — Test Report

Date: 2026-12-23
Environment: Python 3.12.3 (Linux), discord.py 2.7.1, Pillow 13.0.0, Flask 3.1.3, pytest 9.2.0,
ruff 0.17.8, pip-audit 2.10.1.
Commands: `python -m pytest ticket_sync/tests -q`, `python -m pytest -q`,
`python -m compileall -q ticket_sync run.py`, `ruff check ticket_sync run.py --select E4,E7,E9,F`.

## Result: **131 ticket sync tests passed, 0 failed, 0 skipped**

- 265 existing tests of the announcement bot in this repository still pass (388 total).
- 89 tests covered the ticket replication system before the audit; 21 regression tests were added
  in `test_audit_fixes.py` during the security and reliability audit, 13 real-time event,
  monitor and restart-recovery tests were added in `test_realtime_events.py`, and 8 tests were
  added in `test_debug_fixes.py` for message ordering, delete retries, uncached channel/thread
  deletion by ID, structured log tags and `,` admin prefix commands.

| File | Tests | What is covered |
|---|---|---|
| `ticket_sync/tests/test_config_database.py` | 13 | Default config values, env overrides, token hidden from `repr`, invalid config errors, all tables and WAL mode, idempotent seeding, unique constraints on channel and message mappings, settings validation, trigger CRUD, template order/toggle, log/error persistence across reopen, statistics, retry queue lifecycle, sessions, guild config |
| `ticket_sync/tests/test_channel_sync.py` | 15 | New ticket replication with exact name (`w`, `rgb-12345`), destination category placement, channel type, mapping record, ticket embed with generated PNG, initial `Hii` / `Hi` sequence, duplicate create events, restart recovery and catch-up, crash between channel creation and mapping, rename both ways, permission copy and failure, deletion both ways, mirror-deletion switch, threads, pause, creation failure → queue → retry, give-up after max attempts, default name fallback |
| `ticket_sync/tests/test_message_sync.py` | 13 | Source → destination content, author display name, avatar, embeds, attachments, oversize links; owner reply destination → source shown as `Owner (Arnav)`; panel reply with quote; reply references; bot/webhook loop prevention; duplicate event prevention; edits and deletes both ways with switches; master switch; failed send → queue → retry exactly once; duplicate guard on retry; failed edit/delete retry; webhook failure fallback embed; untracked channel ignored |
| `ticket_sync/tests/test_triggers_templates.py` | 9 | Match modes (partial, exact, starts_with, regex), case sensitivity, invalid regex, once-per-ticket limit, raised limit, priority order, non-matching rules, targets, empty responses skipped, failure isolation, seeded trigger stays off, template order/enable/delays, trigger delays |
| `ticket_sync/tests/test_dashboard.py` | 17 | Login redirect, API 401, wrong password, correct login, locked panel without password, logout, all 10 pages render, responsive CSS markers, CSRF on writes, overview data, no token/password in any API response, image route and traversal block, auth status, permission reporting, missing guild, ticket pause/resume/detail/reply/retry/remove, trigger CRUD and validation, template CRUD and reorder, settings and server config API validation, logs and errors API, live messages API, SSE stream, dashboard-only mode reply block |
| `ticket_sync/tests/test_lifecycle.py` | 8 | Bot start session, catch-up, graceful shutdown, crashed session recovery, disconnect/resume logs, guild check errors, full restart without duplicate channels or messages, intents, Pillow image generation and caching, embed identity and length limits |
| `ticket_sync/tests/test_audit_fixes.py` | 21 | Migration idempotency and retention cleanup; env values for retention/cookie; spoofed `X-Forwarded-For` lockout; global lockout across addresses; Secure cookie on HTTPS/config; every page/API route requires login; CSRF token from another session rejected; logout revokes server-side session and expiry enforced; unknown fields and snowflake bounds; ReDoS and total-delay rejection on create and partial update; engine skips unsafe regex/excess delay from database; non-owner owner-name spoofing; embed key allow-list; attachment URL allow-list; closed-mapping retry marked done; orphan channel deleted after mapping failure; repeated `on_ready` keeps one session and one catch-up; server API shows `.env` values and mismatches; image name pattern and cache cap; log redaction with a fake token; settings ID ranges and reset to `.env`; changing category keeps existing mappings and ignores the old category |
| `ticket_sync/tests/test_debug_fixes.py` | 8 | Concurrent messages keep source order; an edit waits for its message mapping; failed mirror deletion is queued and retried; uncached channel and thread deletion work by ID and are idempotent; the raw delete hook captures uncached payloads; structured tags `[SOURCE_CONNECTED]`, `[TICKET_DETECTED]`, `[DESTINATION_CREATED]`, `[MESSAGE_REPUBLISHED]`, `[SOURCE_TICKET_DELETED]`, `[DESTINATION_DELETED]` are emitted; `,status`, `,check` and `,errors` are registered, report real data and reject non-admins |
| `ticket_sync/tests/test_realtime_events.py` | 13 | Required bot handlers and intents; first message arriving before mapping is replicated then synced; source message and destination owner reply through the event layer; edit and delete with raw + non-raw dedupe (one sync); duplicate event prevented; real `/api/monitor` data (heartbeat, latency, intents, category access, last event/message/ticket/error, real console tags, no secrets); monitor login protection and page render; catch-up repairs deleted destination channel in place; startup discovers existing source tickets; missing category and create permission errors; mirror webhook reuse after restart (no duplicate webhook) and heartbeat status; `service.call` runs on the configured bot loop |

## Checks outside the unit tests

- `python -m compileall -q ticket_sync run.py`: passed.
- `ruff check . --select E4,E7,E9,F --exclude .venv,data`: zero errors.
- `pip-audit -r requirements.txt`: 1 reported Pillow advisory with no fixed release (accepted risk; the project never parses untrusted images).
- Admin Panel started with `python run.py --dashboard-only`: login page loads, unauthenticated
  `/api/overview` returns 401.
- `python run.py` with a fake token in `.env`: clear startup error, no traceback.
- Generated PNG files were opened with Pillow and checked for size (1200×420) and valid PNG signature.

## Not verified (requires a live Discord bot token)

The tests use an in-memory fake gateway that implements the full gateway interface. These
items follow the discord.py 2.7 API but were **not exercised against live Discord**:

- Real gateway connection, intents and privileged intent settings in the Developer Portal.
- Real webhook creation and sending with author names/avatars.
- Real channel creation, permission overwrite copying, thread creation and deletion.
- Real rate limits, HTTP 429 handling and API errors.
- Message edit/delete events from the live gateway (event handlers, raw dedupe and sync logic are tested with fakes).
- Live gateway heartbeat values and the Real-Time Monitor against a real Discord connection.
- Running the bot with a real `BOT_TOKEN` (no token was available).

Run the bot in a private test server first. See README → "Ticket Sync — first run checklist".
