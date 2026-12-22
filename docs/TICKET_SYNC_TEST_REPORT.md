# Ticket Sync — Test Report

Date: 2026-12-22
Environment: Python 3.12.3 (Linux), discord.py 2.7.1, Pillow 12.3.0, Flask 3.1.3, pytest 9.2.0.
Command: `python -m pytest -q`

## Result: **340 passed, 0 failed**

- 265 existing tests of the announcement bot in this repository still pass.
- 75 new tests cover the ticket replication system (see table below).

| File | Tests | What is covered |
|---|---|---|
| `ticket_sync/tests/test_config_database.py` | 13 | Default config values from the brief, env overrides, token hidden from `repr`, invalid config errors, all tables and WAL mode, idempotent seeding, unique constraints on channel and message mappings, settings validation, trigger CRUD, template order/toggle, log/error persistence across reopen, statistics, retry queue lifecycle, sessions, guild config |
| `ticket_sync/tests/test_channel_sync.py` | 15 | New ticket replication with exact name (`w`, `rgb-12345`), destination category placement, channel type, mapping record, ticket embed with generated PNG, initial `Hii` / `Hi` sequence, duplicate create events, restart recovery and catch-up, crash between channel creation and mapping, rename both ways, permission copy and failure, deletion both ways, mirror-deletion switch, threads, pause, creation failure → queue → retry, give-up after max attempts, default name fallback |
| `ticket_sync/tests/test_message_sync.py` | 13 | Source → destination content, author display name, avatar, embeds, attachments, oversize links; owner reply destination → source shown as `Owner (Arnav)`; panel reply with quote; reply references (tracked and untracked); bot/webhook loop prevention; duplicate event prevention; edits both ways; deletes both ways; edits/deletes switches; master switch; failed send → queue → retry exactly once; duplicate guard on retry; failed edit/delete retry; webhook failure fallback embed; untracked channel ignored |
| `ticket_sync/tests/test_triggers_templates.py` | 9 | Match modes (partial, exact, starts_with, regex), case sensitivity, invalid regex, once-per-ticket limit, raised limit, priority order, non-matching rules, targets (source / destination / both), empty responses skipped, failure isolation, seeded trigger stays off, initial template order/enable/delays, trigger delays |
| `ticket_sync/tests/test_dashboard.py` | 17 | Login redirect, API 401, wrong password, correct login, locked panel without password, logout, all 10 pages render, responsive CSS markers, CSRF on writes, overview data, no token/password in any API response, image route and traversal block, auth status, permission reporting, missing guild, ticket pause/resume/detail/reply/retry/remove, trigger CRUD and validation, template CRUD and reorder, settings and server config API validation, logs and errors API, live messages API, SSE stream, dashboard-only mode reply block |
| `ticket_sync/tests/test_lifecycle.py` | 8 | Bot start session, catch-up, graceful shutdown, crashed session recovery, disconnect/resume logs, guild check errors, full restart without duplicate channels or messages, intents, Pillow image generation and caching, embed identity and length limits |

## Checks outside the unit tests

- `python -m compileall ticket_sync run.py`: passed.
- Module import check (`run`, bot, dashboard, database): passed.
- Admin Panel started with `python run.py --dashboard-only` and inspected in a browser preview: login page, overview, authentication, tickets, triggers, templates, logs, errors, settings; desktop and mobile widths.
- Generated PNG files were opened with Pillow and checked for size (1200×420) and valid PNG signature.

## Not verified (requires a live Discord bot token)

The tests use an in-memory fake gateway that implements the full gateway interface. These
items follow the discord.py 2.7 API but were **not exercised against live Discord**:

- Real gateway connection, intents and privileged intent settings in the Developer Portal.
- Real webhook creation and sending with author names/avatars.
- Real channel creation, permission overwrite copying, thread creation and deletion.
- Real rate limits, HTTP 429 handling (discord.py handles rate limits internally) and API errors.
- Message edit/delete raw events from the live gateway (the sync logic itself is tested).
- Running the bot with a real `BOT_TOKEN` (no token was available).

Run the bot in a private test server first. See README → "Ticket Sync — first run checklist".
