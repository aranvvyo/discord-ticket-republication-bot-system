"""Announcement formats (image / text / YouTube), schema 4, settings cache and the new parsers."""
import asyncio
import sqlite3

import pytest

import announce_format as af
import database as dbmod
import validators as v
from database import SCHEMA_VERSION, Database

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ YouTube links
@pytest.mark.parametrize("text", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "http://youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&index=2",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?si=abc",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://www.youtube.com/live/dQw4w9WgXcQ",
    "https://www.youtube.com/embed/dQw4w9WgXcQ",
    "youtube.com/watch?v=dQw4w9WgXcQ",
    "<https://youtu.be/dQw4w9WgXcQ>",
])
def test_youtube_links_are_normalised(text):
    assert v.parse_youtube_url(text) == YT


def test_youtube_start_time_is_kept():
    assert v.parse_youtube_url("https://youtu.be/dQw4w9WgXcQ?t=90") == YT + "&t=90s"
    assert v.parse_youtube_url("https://youtu.be/dQw4w9WgXcQ?t=90s") == YT + "&t=90s"


@pytest.mark.parametrize("text", [
    "", "   ", "hello", "https://example.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/playlist?list=PL123", "https://www.youtube.com/@channel",
    "https://www.youtube.com/watch?v=short", "https://youtu.be/", "https://www.youtube.com/watch",
])
def test_non_video_links_are_rejected(text):
    with pytest.raises(v.ValidationError):
        v.parse_youtube_url(text)


def test_find_youtube_url_inside_text():
    assert v.find_youtube_url("New video out! https://youtu.be/dQw4w9WgXcQ, enjoy") == YT
    assert v.find_youtube_url("see https://example.com first, then https://youtu.be/dQw4w9WgXcQ.") == YT
    assert v.find_youtube_url("no link here") is None
    assert v.find_youtube_url(None) is None


def test_announcement_link_is_optional_and_must_be_web():
    assert v.parse_announcement_url("") is None
    assert v.parse_announcement_url("   ") is None
    assert v.parse_announcement_url("https://discord.com/channels/1/2/3") == "https://discord.com/channels/1/2/3"
    assert v.parse_announcement_url("discord.com/channels/1/2/3") == "https://discord.com/channels/1/2/3"
    for bad in ("javascript:alert(1)", "ftp://example.com/x", "https://localhost/x", "not a link"):
        with pytest.raises(v.ValidationError):
            v.parse_announcement_url(bad)
    with pytest.raises(v.ValidationError):
        v.parse_announcement_url("https://example.com/" + "a" * 500)


# ------------------------------------------------------------------ durations, purge
@pytest.mark.parametrize("text,seconds", [
    ("10s", 10), ("30m", 1800), ("1h", 3600), ("2h30m", 9000), ("1d", 86400), ("1w", 604800),
    ("28d", 28 * 86400), ("1H", 3600), ("1d12h", 129600),
])
def test_parse_duration(text, seconds):
    assert v.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "5", "h1", "9s", "29d", "5w", "-1h", "1h 30m x"])
def test_bad_durations_are_rejected(text):
    with pytest.raises(v.ValidationError):
        v.parse_duration(text)


def test_is_duration_and_format_duration():
    assert v.is_duration("1h") and v.is_duration("2h30m")
    assert not v.is_duration("spamming") and not v.is_duration("")
    assert v.format_duration(9000) == "2h 30m"
    assert v.format_duration(86400 + 5) == "1d 5s"


def test_parse_purge_amount():
    assert v.parse_purge_amount("1") == 1
    assert v.parse_purge_amount("1000") == 1000
    assert v.parse_purge_amount("ALL") is None
    assert v.parse_purge_amount("max") is None
    for bad in ("0", "-5", "1001", "abc", "", None, "1.5"):
        with pytest.raises(v.ValidationError):
            v.parse_purge_amount(bad)


# ------------------------------------------------------------------ mass argument parsing
MEMBERS = {"<@111>": "A", "111111111111111111": "A", "alice": "A", "<@222>": "B", "bob": "B"}


def mass(text):
    return v.parse_mass_args(text, MEMBERS.get)


def test_mass_target_then_message_asks_for_amount():
    parsed = mass("<@111> hello there")
    assert (parsed.target, parsed.amount, parsed.message) == ("A", None, "hello there")


def test_mass_username_and_id_work_like_a_mention():
    assert mass("alice hi").target == "A"
    parsed = mass("111111111111111111 hi")
    assert (parsed.target, parsed.amount, parsed.message) == ("A", None, "hi")
    assert mass("123 hi").amount == 123  # short numbers are always the amount


def test_mass_message_only_asks_for_target_and_amount():
    parsed = mass("Hi everyone")
    assert (parsed.target, parsed.amount, parsed.message) == (None, None, "Hi everyone")


def test_mass_amount_only_asks_for_the_rest():
    parsed = mass("100")
    assert (parsed.target, parsed.amount, parsed.message) == (None, 100, "")


def test_mass_amount_and_target_in_either_order():
    for text in ("<@222> 5 ping", "5 <@222> ping", "bob 5 ping", "5 bob ping"):
        parsed = mass(text)
        assert (parsed.target, parsed.amount, parsed.message) == ("B", 5, "ping"), text


def test_mass_numbers_after_the_second_word_stay_in_the_message():
    parsed = mass("<@111> 3 apples 4 pears")
    assert (parsed.amount, parsed.message) == (3, "apples 4 pears")


def test_mass_empty_input():
    parsed = mass("")
    assert (parsed.target, parsed.amount, parsed.message) == (None, None, "")


# ------------------------------------------------------------------ text builders
def test_plain_text_layout_and_limit():
    text = af.build_plain_text("Title", "Body", None, "Guild")
    assert text.startswith("**Title**") and "Body" in text and text.endswith("Official announcement · Guild")
    assert af.build_plain_text("T", "B", "Staff", "G", "PING").splitlines()[0] == "PING"
    assert af.fits_in_message("x" * 2000) and not af.fits_in_message("x" * 2001)


def test_youtube_content_puts_the_link_on_its_own_line():
    assert af.youtube_content(YT) == YT
    assert af.youtube_content(YT, "PING") == "PING\n" + YT
    assert af.format_name("text") == "Plain text" and af.format_name(None) == "Image card"


# ------------------------------------------------------------------ database: formats
def _draft(db, **extra):
    return db.create_draft(guild_id=1, admin_id=2, audience="everyone", role_id=None, title="T",
                           message="M", footer=None, color="#20C879", delay_seconds=5,
                           member_ids=[10, 11], **extra)


def test_new_drafts_default_to_the_image_format(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        row = await db.get_campaign(1, await _draft(db))
        assert row["format"] == "image" and row["youtube_url"] is None and row["announcement_url"] is None
        await db.close()
    run(go())


def test_text_and_youtube_drafts_store_their_fields_and_need_no_image(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        text_id = await _draft(db, format="text")
        yt_id = await _draft(db, format="youtube", youtube_url=YT, announcement_url="https://discord.com/channels/1/2/3")
        assert await db.activate_draft(1, text_id, None) and await db.activate_draft(1, yt_id, None)
        text, yt = await db.get_campaign(1, text_id), await db.get_campaign(1, yt_id)
        assert text["format"] == "text" and text["image_path"] is None and text["status"] == "queued"
        assert yt["youtube_url"] == YT and yt["announcement_url"].endswith("/1/2/3")
        await db.close()
    run(go())


def test_invalid_formats_are_rejected(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        for kwargs in ({"format": "video"}, {"format": "youtube"}):
            try:
                await _draft(db, **kwargs)
            except ValueError:
                pass
            else:
                raise AssertionError(f"accepted {kwargs}")
        await db.close()
    run(go())


def test_fingerprint_keeps_old_hashes_and_separates_formats():
    old = dbmod.content_fingerprint("Hello", "World", None)
    assert old == dbmod.content_fingerprint("Hello", "World", None, format="image")
    text = dbmod.content_fingerprint("Hello", "World", None, format="text")
    yt1 = dbmod.content_fingerprint("Hello", "World", None, format="youtube", youtube_url=YT)
    yt2 = dbmod.content_fingerprint("Hello", "World", None, format="youtube", youtube_url=YT + "&t=5s")
    assert len({old, text, yt1, yt2}) == 4


def test_editing_a_draft_updates_links_and_the_dedup_hash(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        cid = await _draft(db, format="youtube", youtube_url=YT)
        before = (await db.get_campaign(1, cid))["content_hash"]
        assert await db.update_draft(1, cid, youtube_url=YT + "&t=5s", announcement_url="https://example.com/a")
        after = await db.get_campaign(1, cid)
        assert after["content_hash"] != before and after["announcement_url"] == "https://example.com/a"
        assert after["content_hash"] == dbmod.content_fingerprint(
            "T", "M", None, format="youtube", youtube_url=YT + "&t=5s", announcement_url="https://example.com/a")
        await db.close()
    run(go())


def test_same_text_in_another_format_is_not_skipped_as_a_duplicate(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        first = await _draft(db)
        assert await db.activate_draft(1, first, "/x.png")
        claim = await db.claim_next_recipient(first)
        await db.finish_recipient(first, claim.user_id, "sent", None)
        second = await _draft(db, format="text")
        assert await db.activate_draft(1, second, None)
        assert (await db.claim_next_recipient(second)).kind == "claimed"  # not skipped
        await db.close()
    run(go())


def test_schema_3_database_is_migrated_to_4(tmp_path):
    path = tmp_path / "v3.sqlite3"
    con = sqlite3.connect(path)
    for statement in dbmod._SCHEMA_V1 + dbmod._SCHEMA_V2 + dbmod._SCHEMA_V3:
        con.execute(statement)
    con.execute("INSERT INTO campaigns (guild_id, admin_id, audience, title, message, content_hash, status, "
                "created_at, updated_at) VALUES (1, 2, 'everyone', 'T', 'M', 'h', 'completed', 'x', 'x')")
    con.execute("PRAGMA user_version=3")
    con.commit()
    con.close()

    async def go():
        db = Database(path)
        await db.open()
        assert db.schema_version() == SCHEMA_VERSION == 4
        row = await db.get_campaign(1, 1)
        assert row["title"] == "T" and row["format"] == "image" and row["youtube_url"] is None
        await db.close()
    run(go())


# ------------------------------------------------------------------ settings cache and ping
def test_guild_settings_are_cached_and_stay_correct_after_updates(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        first = await db.get_guild_settings(5, ",", [1])
        first["admin_role_ids"].append(999)  # callers cannot corrupt the cache
        assert (await db.get_guild_settings(5, ",", [1]))["admin_role_ids"] == [1]
        updated = await db.update_guild_settings(5, ",", [1], prefix="!", owner_role_ids=[7])
        assert updated["prefix"] == "!"
        again = await db.get_guild_settings(5, ",", [1])
        assert again["prefix"] == "!" and again["owner_role_ids"] == [7]
        raw = sqlite3.connect(tmp_path / "a.sqlite3")
        assert raw.execute("SELECT prefix FROM guild_settings WHERE guild_id=5").fetchone()[0] == "!"
        await db.close()
    run(go())


def test_cached_settings_do_not_touch_the_database(tmp_path, monkeypatch):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        await db.get_guild_settings(5, ",", [1])

        def boom(*a, **k):
            raise AssertionError("database was queried for cached settings")
        monkeypatch.setattr(db, "_get_settings_sync", boom)
        assert (await db.get_guild_settings(5, ",", [1]))["prefix"] == ","
        await db.close()
    run(go())


def test_database_ping_returns_milliseconds(tmp_path):
    async def go():
        db = Database(tmp_path / "a.sqlite3")
        await db.open()
        value = await db.ping()
        assert 0 <= value < 1000
        await db.close()
    run(go())
