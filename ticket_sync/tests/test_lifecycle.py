"""Bot lifecycle, restart recovery, images and embeds."""
from __future__ import annotations

import asyncio

from PIL import Image

from ticket_sync.bot import embeds, events
from ticket_sync.bot.gateway import BotIdentity
from ticket_sync.database import models as M
from ticket_sync.database.models import seed_from_settings
from ticket_sync.services.image_service import ImageService
from ticket_sync.services.sync_service import SyncService
from ticket_sync.tests.fakes import make_message

IDENTITY = BotIdentity(999, "TicketSyncBot", "https://cdn.example/bot.png")


def run(coro):
    return asyncio.run(coro)


def events_of(db, event_type):
    return db.list_sync_logs(event_type=event_type, limit=200)


def test_on_ready_starts_session_catches_up_and_shutdown_ends_it(db, gateway, ticket_settings):
    existing = gateway.add_channel(1001, "w", 1002)
    missed = gateway.add_channel(1001, "rgb-77", 1002)
    service = SyncService(db, ticket_settings, gateway)

    async def scenario():
        await service.on_ready(IDENTITY)
        assert service.connected is True
        assert service.session_id is not None
        session = db.get_latest_session()
        assert session["status"] == "running"
        assert session["bot_username"] == "TicketSyncBot"
        assert session["bot_user_id"] == 999
        assert len(events_of(db, M.EVENT_BOT_RECONNECTED)) == 1
        # Catch-up replicates every channel in the source category, including the missed one
        assert len(gateway.channel_named(2001, "w")) == 1
        assert len(gateway.channel_named(2001, "rgb-77")) == 1
        configs = db.get_guild_configs()
        assert configs["source"]["connected"] == 1 and configs["destination"]["connected"] == 1
        await service.shutdown()

    run(scenario())
    assert service.connected is False
    assert db.get_latest_session()["status"] == "stopped"


def test_stale_running_session_is_marked_crashed_on_next_start(db, gateway, ticket_settings, service):
    db.start_session(111, "OldBot")  # simulates a process that died without shutdown
    run(service.on_ready(IDENTITY))
    sessions = db._fetchall("SELECT * FROM bot_sessions ORDER BY id")
    assert sessions[0]["status"] == "crashed"
    assert sessions[1]["status"] == "running"
    run(service.shutdown())


def test_disconnect_and_resume_are_logged(db, gateway, service):
    async def scenario():
        await service.on_ready(IDENTITY)
        await service.on_disconnect("Gateway connection lost")
        assert service.connected is False
        disconnected = len(events_of(db, M.EVENT_BOT_DISCONNECTED))
        await service.on_resumed()
        assert service.connected is True
        await service.shutdown()
        return disconnected

    assert run(scenario()) == 1
    assert len(events_of(db, M.EVENT_BOT_DISCONNECTED)) == 1
    assert len(events_of(db, M.EVENT_BOT_RECONNECTED)) == 2


def test_check_guilds_reports_missing_server(db, gateway, service, ticket_settings):
    gateway.fail_guilds.add(1001)
    result = run(service.check_guilds())
    assert result["source"]["connected"] is False
    assert result["destination"]["connected"] is True
    configs = db.get_guild_configs()
    assert configs["source"]["connected"] == 0
    assert configs["destination"]["connected"] == 1
    assert db.list_error_logs(category="guild_check")


def test_restart_continues_without_duplicate_channels_or_messages(db, gateway, ticket_settings, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    message = make_message(91001, source.channel_id, "before restart", guild_id=1001)
    run(service.handle_message(message))
    dest_messages_before = len(gateway.messages_in(mapping["dest_channel_id"]))
    source_messages_before = len(gateway.messages_in(source.channel_id))
    db.close()

    from ticket_sync.database import TicketDatabase
    db2 = TicketDatabase(ticket_settings.database_path)
    db2.open(seed_from_settings(ticket_settings))
    restarted = SyncService(db2, ticket_settings, gateway)

    async def scenario():
        await restarted.on_ready(IDENTITY)
        await restarted.channel_manager.catch_up()
        # Replayed events from the Discord gateway after reconnect
        await restarted.handle_channel_created(source)
        await restarted.handle_message(make_message(91001, source.channel_id, "before restart", guild_id=1001))
        # A new message still syncs through the restored mapping
        await restarted.handle_message(make_message(91002, source.channel_id, "after restart", guild_id=1001))
        await restarted.shutdown()

    run(scenario())
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(gateway.messages_in(mapping["dest_channel_id"])) == dest_messages_before + 1
    assert len(gateway.messages_in(source.channel_id)) == source_messages_before
    assert gateway.texts_in(mapping["dest_channel_id"])[-1] == "after restart"
    # Replayed channel + replayed message were both detected as duplicates
    duplicate_logs = events_of(db2, M.EVENT_DUPLICATE_PREVENTED)
    assert len(duplicate_logs) >= 2
    assert db2.get_stats()["active_tickets"] == 1
    db2.close()


def test_startup_diagnostics_logs_each_check_and_warns_on_db_env_mismatch(db, gateway, service, caplog):
    import logging as _logging
    with caplog.at_level(_logging.INFO, logger="ticket_sync.service"):
        run(service.startup_diagnostics())
    messages = [record.getMessage() for record in caplog.records]
    assert any("bot is a member of source server" in m for m in messages)
    assert any("bot is a member of destination server" in m for m in messages)
    assert any("source category 1002 permissions OK" in m for m in messages)
    assert any("destination category 2002 permissions OK" in m for m in messages)
    assert any("effective source_category_id: database=1002 .env=1002" in m for m in messages)
    assert any("sync_enabled is ON" in m for m in messages)
    assert db.list_error_logs(category="config") == []

    # Change the database category so it differs from .env: the warning must show both values.
    service.runtime.update({"source_category_id": "7777"})
    caplog.clear()
    with caplog.at_level(_logging.INFO, logger="ticket_sync.service"):
        run(service.startup_diagnostics())
    messages = [record.getMessage() for record in caplog.records]
    assert any("source_category_id differs from .env: database=7777, .env=1002" in m for m in messages)
    errors = db.list_error_logs(category="config")
    assert len(errors) == 1 and "7777" in errors[0]["message"]


def test_startup_diagnostics_reports_missing_membership_permissions_and_sync_off(db, gateway, service, caplog):
    import logging as _logging
    gateway.fail_guilds.add(1001)
    gateway.missing_permissions = {"manage_channels"}
    service.runtime.update({"sync_enabled": False})
    with caplog.at_level(_logging.INFO, logger="ticket_sync.service"):
        run(service.startup_diagnostics())
    messages = [record.getMessage() for record in caplog.records]
    assert any("NOT a member of the source server 1001" in m for m in messages)
    assert any("destination category 2002 is missing permissions: Manage Channels" in m for m in messages)
    assert any("sync_enabled is OFF" in m for m in messages)
    assert db.list_error_logs(category="guild_check")
    assert db.list_error_logs(category="permissions")
    assert db.list_error_logs(category="config")


def test_intents_request_required_events():
    intents = events.build_intents()
    assert intents.guilds is True
    assert intents.guild_messages is True
    assert intents.message_content is True
    assert intents.members is True
    assert intents.dm_messages is False


def test_image_service_generates_png_and_caches(tmp_path):
    images = ImageService(tmp_path / "images")
    first = images.generate("status", "Bot connected", "Session active", status="connected",
                            metrics={"Tickets": 2})
    assert first.is_file() and first.suffix == ".png"
    mtime = first.stat().st_mtime_ns
    again = images.generate("status", "Bot connected", "Session active", status="connected",
                            metrics={"Tickets": 2})
    assert again == first
    assert again.stat().st_mtime_ns == mtime  # reused from cache, not rendered again
    with Image.open(first) as image:
        assert image.size == (1200, 420) and image.format == "PNG"

    other = images.generate("status", "Bot connected", "Session active", status="connected",
                            metrics={"Tickets": 3})
    assert other != first
    for kind, status in (("ticket", "created"), ("sync", "synced"), ("error", "failed"), ("stats", "ok")):
        path = images.generate(kind, f"{kind} title", "Subtitle", status=status,
                               metrics={"A": 1, "B": 2, "C": 3, "D": 4})
        assert path.is_file()
        with Image.open(path) as image:
            assert image.size == (1200, 420)
    assert len(images.list_images()) == 6
    # Unknown kind falls back to the status template
    fallback = images.generate("mystery", "Fallback", "Text")
    assert fallback.name.startswith("status-")


def test_embeds_have_identity_footer_timestamp_and_limits():
    embed = embeds.ticket_created_embed(
        ticket_name="w", source_channel_id=10, dest_channel_id=20,
        image_filename="ticket-abc.png", server_name="Source Server",
    )
    assert embed["color"] == embeds.BRAND_COLOR
    assert embed["footer"]["text"] == embeds.FOOTER_TEXT
    assert embed["timestamp"]
    assert embed["image"]["url"] == "attachment://ticket-abc.png"
    names = [field["name"] for field in embed["fields"]]
    assert "Source channel" in names and "Destination channel" in names and "Status" in names
    assert all(len(field["value"]) <= 1024 for field in embed["fields"])

    error = embeds.error_embed(title="Sync failed", message="x" * 5000,
                               fields=[("Reason", "y" * 2000, False)])
    assert error["color"] == embeds.ERR_COLOR
    assert error["title"].startswith("⚠")
    assert len(error["description"]) == 4096
    assert len(error["fields"][0]["value"]) == 1024

    warn = embeds.sync_status_embed(title="Paused", description="Ticket paused", status="paused")
    assert warn["color"] == embeds.WARN_COLOR
    ok = embeds.sync_status_embed(title="Synced", description="All good", status="synced")
    assert ok["color"] == embeds.OK_COLOR
