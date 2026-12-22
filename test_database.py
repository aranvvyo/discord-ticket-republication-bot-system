"""Database initialisation, campaign lifecycle, atomic claiming, recovery and migration."""
import asyncio
import sqlite3
from pathlib import Path

import pytest

import database as dbmod
from database import SCHEMA_VERSION, Database


def run(coro):
    return asyncio.run(coro)


async def open_db(path: Path) -> Database:
    db = Database(path)
    await db.open()
    return db


async def make_campaign(db, members=(1, 2, 3), *, guild=100, title="Hello", message="World",
                        footer=None, delay=5, activate=True):
    cid = await db.create_draft(
        guild_id=guild, admin_id=9, audience="everyone", role_id=None, title=title,
        message=message, footer=footer, color="#20C879", delay_seconds=delay,
        member_ids=list(members),
    )
    if activate:
        assert await db.activate_draft(guild, cid, f"/tmp/fake-{cid}.png")
    return cid


@pytest.fixture
def tmp_db_path(tmp_path):
    return tmp_path / "data" / "announcements.sqlite3"


# ------------------------------------------------------------------ initialisation
def test_initialize_creates_schema_wal_and_version(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        assert db.schema_version() == SCHEMA_VERSION
        raw = sqlite3.connect(tmp_db_path)
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"campaigns", "recipients", "delivery_dedup"} <= tables
        raw.close()
        await db.close()
    run(scenario())


def test_reopen_is_idempotent(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db)
        await db.close()
        db = await open_db(tmp_db_path)
        assert (await db.get_campaign(100, cid))["status"] == "queued"
        await db.close()
    run(scenario())


def test_newer_schema_is_refused(tmp_db_path):
    tmp_db_path.parent.mkdir(parents=True)
    raw = sqlite3.connect(tmp_db_path)
    raw.execute(f"PRAGMA user_version={SCHEMA_VERSION + 5}")
    raw.commit()
    raw.close()

    async def scenario():
        with pytest.raises(RuntimeError, match="newer"):
            await open_db(tmp_db_path)
    run(scenario())


# ------------------------------------------------------------------ campaign creation
def test_create_draft_is_invisible_until_activated(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, activate=False)
        assert await db.next_runnable_campaign() is None
        assert await db.list_campaigns(100) == []
        assert (await db.get_campaign(100, cid))["status"] == "draft"
        assert await db.activate_draft(100, cid, "x.png") is True
        assert await db.activate_draft(100, cid, "x.png") is False  # only drafts activate
        assert (await db.next_runnable_campaign())["id"] == cid
        await db.close()
    run(scenario())


def test_duplicate_member_ids_are_collapsed(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[5, 5, 6, 6, 6], activate=False)
        counts = await db.campaign_counts(cid)
        assert counts["pending"] == 2
        assert (await db.get_campaign(100, cid))["total_recipients"] == 2
        await db.close()
    run(scenario())


def test_recipient_primary_key_blocks_duplicate_rows(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1])
        await db.close()
        raw = sqlite3.connect(tmp_db_path)
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute("INSERT INTO recipients (campaign_id, user_id, status) VALUES (?, 1, 'pending')", (cid,))
        raw.close()
    run(scenario())


def test_foreign_key_cascade_removes_recipients_of_deleted_draft(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1, 2], activate=False)
        assert await db.delete_draft(100, cid) is True
        raw = sqlite3.connect(tmp_db_path)
        assert raw.execute("SELECT COUNT(*) FROM recipients WHERE campaign_id=?", (cid,)).fetchone()[0] == 0
        raw.close()
        await db.close()
    run(scenario())


def test_content_fingerprint_is_stable_and_case_insensitive():
    a = dbmod.content_fingerprint("Hello", "World", None)
    assert a == dbmod.content_fingerprint("  hello ", "world", "")
    assert a != dbmod.content_fingerprint("Hello", "World", "footer")


# ------------------------------------------------------------------ claiming
def test_claims_are_sequential_and_each_member_is_claimed_once(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[30, 10, 20])
        seen = []
        while True:
            claim = await db.claim_next_recipient(cid)
            if claim.kind != "claimed":
                break
            seen.append(claim.user_id)
            await db.finish_recipient(cid, claim.user_id, "sent", None)
        assert seen == [10, 20, 30]
        assert claim.kind == "empty"
        assert (await db.get_campaign(100, cid))["status"] == "completed"
        await db.close()
    run(scenario())


def test_claim_marks_sending_and_counts_attempts(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[7])
        claim = await db.claim_next_recipient(cid)
        assert (claim.kind, claim.user_id, claim.attempts) == ("claimed", 7, 1)
        assert (await db.campaign_counts(cid))["sending"] == 1
        assert (await db.get_campaign(100, cid))["status"] == "running"
        await db.close()
    run(scenario())


def test_finish_only_applies_to_sending_rows(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[7])
        assert await db.finish_recipient(cid, 7, "sent", None) is False  # still pending
        await db.claim_next_recipient(cid)
        assert await db.finish_recipient(cid, 7, "failed", "closed") is True
        assert await db.finish_recipient(cid, 7, "sent", None) is False  # cannot be re-finished
        counts = await db.campaign_counts(cid)
        assert counts["failed"] == 1 and counts["sent"] == 0
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ duplicate prevention across campaigns
def test_identical_content_is_not_resent_to_members_already_reached(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        first = await make_campaign(db, members=[1, 2])
        while (claim := await db.claim_next_recipient(first)).kind == "claimed":
            await db.finish_recipient(first, claim.user_id, "sent", None)

        second = await make_campaign(db, members=[1, 2, 3])
        while (claim := await db.claim_next_recipient(second)).kind == "claimed":
            await db.finish_recipient(second, claim.user_id, "sent", None)

        counts = await db.campaign_counts(second)
        assert counts["sent"] == 1          # only member 3 is new
        assert counts["skipped"] == 2
        assert (await db.failure_reasons(second))[0][1] == 2
        await db.close()
    run(scenario())


def test_different_content_is_not_blocked(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        first = await make_campaign(db, members=[1], message="one")
        while (c := await db.claim_next_recipient(first)).kind == "claimed":
            await db.finish_recipient(first, c.user_id, "sent", None)
        second = await make_campaign(db, members=[1], message="two")
        claim = await db.claim_next_recipient(second)
        assert claim.kind == "claimed" and claim.user_id == 1
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ pause / resume / cancel
def test_pause_stops_claiming_and_resume_continues(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1, 2])
        await db.claim_next_recipient(cid)
        await db.finish_recipient(cid, 1, "sent", None)
        assert await db.transition(100, cid, "pause") == "paused"
        assert await db.next_runnable_campaign() is None
        assert (await db.claim_next_recipient(cid)).kind == "stopped"
        assert await db.transition(100, cid, "pause") is None  # already paused
        assert await db.transition(100, cid, "resume") == "queued"
        claim = await db.claim_next_recipient(cid)
        assert (claim.kind, claim.user_id) == ("claimed", 2)
        await db.close()
    run(scenario())


def test_cancel_skips_pending_and_keeps_history(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1, 2, 3])
        await db.claim_next_recipient(cid)
        await db.finish_recipient(cid, 1, "sent", None)
        assert await db.transition(100, cid, "cancel") == "cancelled"
        counts = await db.campaign_counts(cid)
        assert counts["sent"] == 1 and counts["skipped"] == 2 and counts["pending"] == 0
        assert (await db.get_campaign(100, cid))["cancelled_at"] is not None
        assert await db.transition(100, cid, "resume") is None
        assert (await db.claim_next_recipient(cid)).kind == "stopped"
        await db.close()
    run(scenario())


def test_actions_are_scoped_to_their_guild(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1])
        assert await db.transition(999, cid, "pause") is None
        assert await db.set_delay(999, cid, 10) is False
        assert await db.get_campaign(999, cid) is None
        assert (await db.get_campaign(100, cid))["status"] == "queued"
        await db.close()
    run(scenario())


def test_invalid_action_is_rejected(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        with pytest.raises(ValueError):
            await db.transition(100, 1, "explode")
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ speed
def test_sending_speed_can_change_while_active(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1])
        for seconds in (5, 10, 15):
            assert await db.set_delay(100, cid, seconds) is True
            assert (await db.get_campaign(100, cid))["delay_seconds"] == seconds
        with pytest.raises(ValueError):
            await db.set_delay(100, cid, 7)
        await db.claim_next_recipient(cid)
        await db.finish_recipient(cid, 1, "sent", None)
        assert await db.set_delay(100, cid, 5) is True   # still running until the queue drains
        assert (await db.claim_next_recipient(cid)).kind == "empty"
        assert await db.set_delay(100, cid, 5) is False  # completed campaigns are fixed
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ recovery
def test_restart_marks_in_flight_delivery_uncertain_and_never_resends(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1, 2])
        claim = await db.claim_next_recipient(cid)
        assert claim.user_id == 1
        await db.close()  # simulated crash: the DM may or may not have been delivered

        db = await open_db(tmp_db_path)
        summary = await db.recover_interrupted()
        assert summary == {"recipients": 1, "campaigns": 1}
        counts = await db.campaign_counts(cid)
        assert counts["uncertain"] == 1 and counts["pending"] == 1
        assert (await db.get_campaign(100, cid))["status"] == "queued"

        claim = await db.claim_next_recipient(cid)
        assert claim.user_id == 2  # member 1 is never claimed again
        await db.finish_recipient(cid, 2, "sent", None)
        assert (await db.claim_next_recipient(cid)).kind == "empty"
        assert (await db.campaign_counts(cid))["uncertain"] == 1

        # A later campaign with identical content must not resend to the uncertain member.
        other = await make_campaign(db, members=[1])
        assert (await db.claim_next_recipient(other)).kind == "empty"
        assert (await db.campaign_counts(other))["skipped"] == 1
        await db.close()
    run(scenario())


def test_restart_keeps_paused_campaigns_paused(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1])
        await db.transition(100, cid, "pause")
        await db.close()
        db = await open_db(tmp_db_path)
        await db.recover_interrupted()
        assert (await db.get_campaign(100, cid))["status"] == "paused"
        await db.close()
    run(scenario())


def test_requeue_returns_member_to_pending(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[4])
        await db.claim_next_recipient(cid)
        assert await db.requeue_recipient(cid, 4, "rate limited") is True
        assert (await db.campaign_counts(cid))["pending"] == 1
        claim = await db.claim_next_recipient(cid)
        assert (claim.user_id, claim.attempts) == (4, 2)
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ queries and backup
def test_history_status_and_report_queries(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        a = await make_campaign(db, members=[1, 2], message="a")
        b = await make_campaign(db, members=[3], message="b")
        for _ in range(2):
            c = await db.claim_next_recipient(a)
            if c.kind == "claimed":
                await db.finish_recipient(a, c.user_id, "failed", "DMs are closed")
        history = await db.list_campaigns(100)
        assert [h["id"] for h in history] == [b, a]
        assert (await db.active_campaign(100))["id"] == b or (await db.active_campaign(100))["id"] == a
        assert await db.failure_reasons(a) == [("DMs are closed", 2)]
        assert await db.list_campaigns(555) == []
        await db.close()
    run(scenario())


def test_backup_writes_consistent_copy_and_prunes(tmp_db_path, tmp_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        await make_campaign(db, members=[1, 2])
        backups = tmp_path / "backups"
        paths = []
        for _ in range(3):
            paths.append(await db.backup(backups, keep=2))
            await asyncio.sleep(1.1)  # distinct second-resolution names
        remaining = sorted(backups.glob("announcements-*.sqlite3"))
        assert len(remaining) == 2
        copy = sqlite3.connect(remaining[-1])
        assert copy.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 2
        copy.close()
        await db.close()
    run(scenario())


def test_operations_fail_cleanly_when_closed(tmp_db_path):
    async def scenario():
        db = Database(tmp_db_path)
        with pytest.raises(RuntimeError, match="not open"):
            await db.list_campaigns(1)
    run(scenario())


# ------------------------------------------------------------------ legacy migration
LEGACY_SCHEMA = """
CREATE TABLE campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, created_by INTEGER NOT NULL,
    audience TEXT NOT NULL, role_id INTEGER, title TEXT NOT NULL, message TEXT NOT NULL,
    content_hash TEXT NOT NULL, image_path TEXT NOT NULL, color TEXT NOT NULL DEFAULT '#20C879',
    delay_seconds INTEGER NOT NULL DEFAULT 5, state TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE recipients (
    campaign_id INTEGER NOT NULL, user_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    attempted_at TEXT, completed_at TEXT, error TEXT, PRIMARY KEY (campaign_id, user_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE);
CREATE TABLE delivery_dedup (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, content_hash TEXT NOT NULL,
    campaign_id INTEGER NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id, content_hash));
"""


def test_legacy_database_is_migrated_in_place_with_backup(tmp_db_path):
    tmp_db_path.parent.mkdir(parents=True)
    raw = sqlite3.connect(tmp_db_path)
    raw.executescript(LEGACY_SCHEMA)
    raw.execute("INSERT INTO campaigns VALUES (7, 100, 9, 'everyone', NULL, 'Old', 'Body', 'h1', "
                "'img.png', '#20C879', 10, 'completed', '2026-01-01T00:00:00+00:00', "
                "'2026-01-02T00:00:00+00:00')")
    raw.execute("INSERT INTO campaigns VALUES (8, 100, 9, 'role', 55, 'Live', 'Body', 'h2', "
                "'img2.png', '#20C879', 5, 'paused', '2026-01-03T00:00:00+00:00', "
                "'2026-01-03T00:00:00+00:00')")
    raw.execute("INSERT INTO recipients VALUES (7, 1, 'sent', '2026-01-01T00:01:00+00:00', "
                "'2026-01-01T00:01:01+00:00', NULL)")
    raw.execute("INSERT INTO recipients VALUES (7, 2, 'sending', '2026-01-01T00:02:00+00:00', NULL, NULL)")
    raw.execute("INSERT INTO recipients VALUES (8, 3, 'pending', NULL, NULL, NULL)")
    raw.execute("INSERT INTO delivery_dedup VALUES (100, 1, 'h1', 7, 'sent', '2026-01-01T00:01:01+00:00')")
    raw.commit()
    raw.close()

    async def scenario():
        db = await open_db(tmp_db_path)
        assert db.schema_version() == SCHEMA_VERSION
        old = await db.get_campaign(100, 7)
        assert old["title"] == "Old" and old["status"] == "completed"
        assert old["admin_id"] == 9 and old["total_recipients"] == 2
        assert old["completed_at"] == "2026-01-02T00:00:00+00:00"
        live = await db.get_campaign(100, 8)
        assert live["audience"] == "role" and live["role_id"] == 55 and live["status"] == "paused"
        assert (await db.campaign_counts(7))["sent"] == 1
        assert (await db.campaign_counts(8))["pending"] == 1
        await db.recover_interrupted()
        assert (await db.campaign_counts(7))["uncertain"] == 1
        await db.close()

        backup = tmp_db_path.with_name(tmp_db_path.stem + ".pre-v1.bak.sqlite3")
        assert backup.exists()
        legacy_copy = sqlite3.connect(backup)
        assert legacy_copy.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0] == 2
        legacy_copy.close()
    run(scenario())


def test_draft_edits_recompute_fingerprint_and_only_touch_drafts(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1], activate=False)
        assert await db.update_draft(100, cid, title="New", delay_seconds=10) is True
        draft = await db.get_campaign(100, cid)
        assert draft["title"] == "New" and draft["delay_seconds"] == 10
        assert draft["content_hash"] == dbmod.content_fingerprint("New", "World", None)
        assert await db.update_draft(999, cid, title="X") is False
        with pytest.raises(ValueError):
            await db.update_draft(100, cid, status="queued")
        with pytest.raises(ValueError):
            await db.update_draft(100, cid, delay_seconds=3)
        await db.activate_draft(100, cid, "x.png")
        assert await db.update_draft(100, cid, title="Late") is False
        await db.close()
    run(scenario())


def test_stale_drafts_are_purged_but_activated_campaigns_survive(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        stale = await make_campaign(db, members=[1], activate=False)
        live = await make_campaign(db, members=[1], message="other")  # activated, queued
        raw = sqlite3.connect(tmp_db_path)
        raw.execute("UPDATE campaigns SET created_at='2000-01-01T00:00:00+00:00'")
        raw.commit()
        raw.close()
        assert await db.purge_stale_drafts(24) == 1
        assert await db.get_campaign(100, stale) is None
        assert await db.get_campaign(100, live) is not None
        await db.close()
    run(scenario())


def test_guild_settings_are_created_with_defaults_and_persist(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        assert db.schema_version() == SCHEMA_VERSION
        first = await db.get_guild_settings(100, ",", [11, 12, 12])
        assert first == {"guild_id": 100, "prefix": ",", "admin_role_ids": [11, 12], "owner_role_ids": []}
        again = await db.get_guild_settings(100, "!", [99])   # defaults ignored once the row exists
        assert again["prefix"] == "," and again["admin_role_ids"] == [11, 12]
        updated = await db.update_guild_settings(100, ",", [], prefix="?", owner_role_ids=[7, 7])
        assert updated["prefix"] == "?" and updated["owner_role_ids"] == [7]
        other = await db.get_guild_settings(200, ",", [])
        assert other["prefix"] == ","                        # settings are per server
        await db.close()
        db = await open_db(tmp_db_path)                       # survives a restart
        assert (await db.get_guild_settings(100, ",", []))["prefix"] == "?"
        await db.close()
    run(scenario())


def test_guild_settings_reject_bad_input(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        with pytest.raises(ValueError):
            await db.update_guild_settings(1, ",", [], prefix="")
        with pytest.raises(ValueError):
            await db.update_guild_settings(1, ",", [], campaign="x")
        await db.close()
    run(scenario())


def test_v1_database_upgrades_to_latest_without_losing_campaigns(tmp_db_path):
    async def scenario():
        db = await open_db(tmp_db_path)
        cid = await make_campaign(db, members=[1, 2])
        await db.close()
        raw = sqlite3.connect(tmp_db_path)
        raw.execute("DROP TABLE guild_settings")
        raw.execute("PRAGMA user_version=1")
        raw.commit()
        raw.close()
        db = await open_db(tmp_db_path)
        assert db.schema_version() == SCHEMA_VERSION
        assert (await db.get_campaign(100, cid))["total_recipients"] == 2
        await db.close()
    run(scenario())
