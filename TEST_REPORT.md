# Test report

## 2.4.0 addendum

Run in an environment **without discord.py or network access**, using a small offline test runner and a stub
`discord` module (neither is shipped). Result: **256 passed, 0 failed** across 13 files
(new: `test_formats.py` 61, `test_moderation.py` 10, `test_send_formats.py` 8; `test_database_v3.py` now follows `SCHEMA_VERSION`).

- **Not run:** `test_emojis.py` (its three embed/view tests need real discord.py). Run `python -m pytest -v` yourself before deploying.
- `test_moderation.py` and `test_send_formats.py` ran against the stub only, not real discord.py.
- Static check for undefined names across all modules: no findings.
- **Never run against live Discord:** purge, mute, kick, ban, `,dm`, `,mass`, YouTube link buttons and the format picker.
  Test on a private server first.

---

(Original 2.3 report follows.)

Run: `python -m pytest -v` on Python 3.13.18 (Linux), Pillow 12.3.0, pytest 9.1.1.
Date: 2026-11-29.

## Result: **186 passed, 0 failed, 0 skipped**

| File | Passed | Failed |
|---|---|---|
| `test_access.py` | 23 | 0 |
| `test_banner.py` | 8 | 0 |
| `test_database.py` | 30 | 0 |
| `test_database_v3.py` | 2 | 0 |
| `test_delivery.py` | 30 | 0 |
| `test_emojis.py` | 9 | 0 |
| `test_formatting.py` | 8 | 0 |
| `test_images.py` | 25 | 0 |
| `test_message_link.py` | 10 | 0 |
| `test_source_files.py` | 3 | 0 |
| `test_validators.py` | 38 | 0 |

## What is covered by the tests

- Database: initialisation and WAL, schema version, newer-schema refusal, draft lifecycle,
  duplicate recipient rows blocked by the primary key, cascade deletes, atomic claiming, sequential ordering,
  finish-only-from-sending, cross-campaign duplicate prevention, pause / resume / cancel, guild isolation,
  sending-speed changes, restart recovery (in-flight → uncertain, never resent), restart keeps pauses,
  requeue, history and report queries, backup and pruning, draft edits, stale-draft purge, and in-place
  migration of the original schema with a pre-migration backup.
- Delivery: error classification table, all-sent happy path, 403 continues, pre-send errors,
  timeouts and unexpected exceptions as uncertain (never resent), 429 retry then success, 429 persistent
  failure after 3 attempts, 401 pausing, auto-pause after repeated 5xx, member-level failures resetting the
  outage counter, pause/cancel mid-run, graceful stop, stop timeout cancelling a stuck send, idempotent start,
  database errors not killing the worker, end-to-end cross-campaign dedup.
- Images: emoji and control-character removal, Unicode preservation, measured wrapping, overlong-word
  breaking, paragraph preservation, ellipsis fitting, minimum and maximum heights, 80-line messages not clipped,
  wrap-heavy messages shrinking the font, long and unbreakable titles, empty optional fields, font fallback
  to Pillow's built-in font, unique campaign-based filenames.
- Validation and configuration: title, message (characters and lines), footer, colour, delay and campaign-ID
  parsing, the admin permission matrix, settings defaults and fail-fast errors, token hidden from repr, and
  log redaction (configured secret, Discord token shape, and tracebacks).
- Emoji: all 18 custom emoji present with exact IDs, animated flag kept, per-emoji Unicode fallback, global switch,
  status labels and select-menu icons, and every embed and view built against the real discord.py (field/length limits).
- Formatting: progress maths, progress bar bounds, duration estimate, status labels, timestamps.

## Checks run outside the test suite

- Syntax compile of every module and test file: passed.
- AST check for undefined names across all modules: no findings (one checker false positive on `__file__`).
- `bot.py` and `ui.py` import cleanly against discord.py 2.x; embeds and views are constructed in `test_emojis.py`.
- Visual check of two rendered samples (normal and 60-line / long-title). Both were inspected: no clipping,
  no overlap, footer inside the card.

## Not verified

- **Live Discord behaviour** was not tested: the bot has not connected to a real server. Custom emoji rendering depends on the bot
  being in the server that owns them. Run the bot against a test server first.
- No real DMs were sent, and no Discord API was contacted.
- Real 429 and Discord outage responses were simulated with fake exceptions. Actual header and exception shapes may differ.
- Concurrent multi-process access to one database is not supported and was not tested.
- Font coverage for scripts beyond Latin, Greek, Cyrillic and CJK was not checked.
