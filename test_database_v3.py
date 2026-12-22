"""Schema 3: ping flag, copied attachments and source link, plus migration from schema 2.

The version assertions follow SCHEMA_VERSION, so this file keeps passing as the schema grows."""
import asyncio
import sqlite3

import database as dbmod
from database import SCHEMA_VERSION, Database


def run(coro):
    return asyncio.run(coro)


def test_ping_attachments_and_source_roundtrip(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        cid = await db.create_draft(
            guild_id=1, admin_id=2, audience="everyone", role_id=None, title="T", message="M",
            footer=None, color="#20C879", delay_seconds=5, member_ids=[10, 11], ping=True,
            source_url="https://discord.com/channels/1/2/3")
        row = await db.get_campaign(1, cid)
        assert row["ping"] is True and row["attachments"] == []
        assert row["source_url"].endswith("/1/2/3")
        assert await db.update_draft(1, cid, ping=False, attachments=["/x/a.png"])
        row = await db.get_campaign(1, cid)
        assert row["ping"] is False and row["attachments"] == ["/x/a.png"]
        assert await db.existing_campaign_ids([cid, 999]) == {cid}
        await db.close()
    run(go())


def test_schema_2_database_is_migrated_without_losing_rows(tmp_path):
    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    for statement in dbmod._SCHEMA_V1 + dbmod._SCHEMA_V2:
        con.execute(statement)
    con.execute("INSERT INTO campaigns (guild_id, admin_id, audience, title, message, content_hash, status, "
                "created_at, updated_at) VALUES (1, 2, 'everyone', 'T', 'M', 'h', 'completed', 'x', 'x')")
    con.execute("PRAGMA user_version=2")
    con.commit()
    con.close()

    async def go():
        db = Database(path)
        await db.open()
        assert db.schema_version() == SCHEMA_VERSION
        row = await db.get_campaign(1, 1)
        assert row["title"] == "T" and row["ping"] is False and row["attachments"] == []
        await db.close()
        db = Database(path)  # reopening an already migrated file is a no-op
        await db.open()
        assert db.schema_version() == SCHEMA_VERSION
        await db.close()
    run(go())
