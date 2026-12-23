"""Channel replication, rename, permissions, deletion, threads, recovery and retries."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from ticket_sync.bot.gateway import BotIdentity, ChannelInfo, channel_marker
from ticket_sync.database import models as M
from ticket_sync.tests.fakes import make_message

IDENTITY = BotIdentity(999, "TicketSyncBot", "https://cdn.example/bot.png")


def run(coro):
    return asyncio.run(coro)


def _events(db, event_type):
    return db.list_sync_logs(event_type=event_type, limit=200)


def test_new_ticket_is_replicated_with_exact_name_and_welcome(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)

    async def scenario():
        mapping = await service.handle_channel_created(source)
        return mapping

    mapping = run(scenario())
    assert mapping is not None
    dest = gateway.channels[mapping["dest_channel_id"]]
    assert dest.guild_id == 2001 and dest.category_id == 2002
    assert dest.name == "w"  # exact source name preserved
    assert channel_marker(source.channel_id) in dest.topic
    assert mapping["status"] == M.MAPPING_ACTIVE
    assert mapping["source_channel_name"] == "w" and mapping["dest_channel_name"] == "w"
    dest_copies = gateway.channel_named(2001, "w")
    assert len(dest_copies) == 1

    # Ticket detected + channel replicated logs
    assert len(_events(db, M.EVENT_TICKET_DETECTED)) == 1
    assert len(_events(db, M.EVENT_CHANNEL_REPLICATED)) == 1

    # Step order: initial messages first ("Hii" then "Hi"), then the ticket-created embed.
    dest_messages = gateway.messages_in(dest.channel_id)
    assert [m.content for m in dest_messages[:2]] == ["Hii", "Hi"]
    assert all(m.username == "TicketSyncBot" for m in dest_messages[:2])
    embed_message = dest_messages[2]
    assert embed_message.embeds and embed_message.embeds[0]["title"].startswith("Ticket replicated")
    assert "attachment://" in embed_message.embeds[0]["image"]["url"]
    image_name, image_bytes = embed_message.files[0]
    assert image_name.startswith("ticket-") and image_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    # Source gets the same initial sequence as plain bot messages.
    source_texts = [m.content for m in gateway.messages_in(source.channel_id)]
    assert source_texts == ["Hii", "Hi"]
    assert all(m.username is None for m in gateway.messages_in(source.channel_id))  # plain bot messages

    # Every step logs its own result.
    setup_logs = [row["message"] for row in _events(db, M.EVENT_TICKET_SETUP)]
    assert any(text.startswith("Step 1/3 initial messages") for text in setup_logs)
    assert any(text.startswith("Step 2/3 ticket created embed") for text in setup_logs)
    assert any(text.startswith("Step 3/3 keyword triggers") for text in setup_logs)

    # Every bot message has a local mapping record
    rows = db.list_message_mappings(channel_mapping_id=mapping["id"])
    assert len(rows) == 3  # 2 initial messages + embed
    assert {row["direction"] for row in rows} == {M.DIRECTION_LOCAL}
    assert db.get_setting("last_successful_sync_at") is not None

    # Seeded rgb trigger is disabled, so it must not run for this ticket
    assert _events(db, M.EVENT_TRIGGER_EXECUTED) == []


def test_channels_outside_source_category_are_ignored(db, gateway, service):
    inside = gateway.add_channel(1001, "w", 1002)
    outside = gateway.add_channel(1001, "general", 5555)
    other_guild = gateway.add_channel(2001, "other", 2002)
    voice = gateway.add_channel(1001, "voice-room", 1002, channel_type="voice")

    async def scenario():
        assert await service.handle_channel_created(outside) is None
        assert await service.handle_channel_created(other_guild) is None
        assert await service.handle_channel_created(voice) is None

    run(scenario())
    assert db.list_channel_mappings() == []
    assert gateway.channel_named(2001, "general") == []
    assert gateway.channel_named(1001, "other") == []  # channel created in destination is not replicated
    assert len(gateway.channel_named(2001, "other")) == 1

    # Every skipped channel logs its reason, including both category IDs for a category mismatch.
    skipped = [row["message"] for row in _events(db, M.EVENT_CHANNEL_SKIPPED)]
    assert len(skipped) == 3
    category_skip = next(text for text in skipped if "#general" in text)
    assert "wrong category" in category_skip
    assert "5555" in category_skip and "1002" in category_skip
    assert any("#other" in text and "wrong guild" in text for text in skipped)
    assert any("#voice-room" in text and "not a text channel" in text for text in skipped)
    # The skip entries are warnings in the log level filter.
    assert all(row["level"] == "warning" for row in _events(db, M.EVENT_CHANNEL_SKIPPED))


def test_category_mismatch_is_skipped_and_logged(db, gateway, service):
    wrong = gateway.add_channel(1001, "ticket-outside", 9999)
    assert run(service.handle_channel_created(wrong)) is None
    assert db.list_channel_mappings() == []
    assert gateway.channel_named(2001, "ticket-outside") == []
    logs = db.list_sync_logs(event_type=M.EVENT_CHANNEL_SKIPPED, level="warning")
    assert len(logs) == 1
    assert "wrong category" in logs[0]["message"]
    assert "9999" in logs[0]["message"] and "1002" in logs[0]["message"]


def test_sync_disabled_skip_is_logged(db, gateway, service):
    service.runtime.update({"sync_enabled": False})
    source = gateway.add_channel(1001, "w", 1002)
    assert run(service.handle_channel_created(source)) is None
    logs = _events(db, M.EVENT_CHANNEL_SKIPPED)
    assert len(logs) == 1 and "sync_enabled is OFF" in logs[0]["message"]


def test_welcome_step_failure_does_not_stop_next_steps_and_retry_creates_no_duplicate(db, gateway, service, monkeypatch):
    source = gateway.add_channel(1001, "w", 1002)
    original = service.trigger_engine.send_initial_messages
    calls = {"made": False}

    async def failing_initial(mapping):
        calls["made"] = True
        raise RuntimeError("Simulated initial message failure")

    monkeypatch.setattr(service.trigger_engine, "send_initial_messages", failing_initial)
    mapping = run(service.handle_channel_created(source))
    assert calls["made"] is True
    assert mapping is not None
    # Step 1 failed and is logged, but step 2 (embed) and step 3 (triggers) still ran.
    dest_messages = gateway.messages_in(mapping["dest_channel_id"])
    assert any(m.embeds and m.embeds[0]["title"].startswith("Ticket replicated") for m in dest_messages)
    assert len(_events(db, M.EVENT_SYNC_FAILED)) == 1
    setup_logs = [row["message"] for row in _events(db, M.EVENT_TICKET_SETUP)]
    assert any(text.startswith("Step 2/3") for text in setup_logs)
    assert any(text.startswith("Step 3/3") for text in setup_logs)
    # A retry of the same ticket never creates a second channel or a second mapping.
    monkeypatch.setattr(service.trigger_engine, "send_initial_messages", original)
    retried = run(service.channel_manager.replicate_source_channel(source))
    assert retried["id"] == mapping["id"]
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(db.list_channel_mappings()) == 1


def test_duplicate_channel_event_creates_no_duplicate(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)

    async def scenario():
        first = await service.handle_channel_created(source)
        second = await service.handle_channel_created(source)
        return first, second

    first, second = run(scenario())
    assert first["id"] == second["id"]
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(db.list_channel_mappings()) == 1
    assert len(_events(db, M.EVENT_DUPLICATE_PREVENTED)) >= 1
    assert db.get_stats()["duplicates_prevented"] >= 1


def test_restart_recovery_restores_mappings_and_catches_up(db, gateway, service, ticket_settings):
    from ticket_sync.services.sync_service import SyncService

    old = gateway.add_channel(1001, "w", 1002)
    new = gateway.add_channel(1001, "rgb-12345", 1002)
    run(service.handle_channel_created(old))
    db.close()

    from ticket_sync.database import TicketDatabase
    from ticket_sync.database.models import seed_from_settings

    fresh_db = TicketDatabase(ticket_settings.database_path)
    fresh_db.open(seed_from_settings(ticket_settings))
    restarted = SyncService(fresh_db, ticket_settings, gateway)

    async def scenario():
        await restarted.on_ready(IDENTITY)
        count = await restarted.channel_manager.catch_up()
        await restarted.shutdown()
        return count

    run(scenario())
    assert len(gateway.channel_named(2001, "w")) == 1  # existing ticket untouched
    assert len(gateway.channel_named(2001, "rgb-12345")) == 1  # missed ticket caught up
    assert len(fresh_db.list_channel_mappings()) == 2
    # A replayed create event for the restored ticket is recognised as a duplicate
    restarted2 = SyncService(fresh_db, ticket_settings, gateway)
    assert run(restarted2.handle_channel_created(old))["id"] == len(fresh_db.list_channel_mappings()) - 1
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(_events(fresh_db, M.EVENT_DUPLICATE_PREVENTED)) >= 1
    fresh_db.close()


def test_crash_between_channel_create_and_mapping_reuses_existing_channel(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    orphan = gateway.add_channel(2001, "w", 2002, topic=f"Ticket sync mirror {channel_marker(source.channel_id)}")

    mapping = run(service.handle_channel_created(source))
    assert mapping["dest_channel_id"] == orphan.channel_id
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(_events(db, M.EVENT_DUPLICATE_PREVENTED)) == 1


def test_rename_and_permission_changes_are_mirrored(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))

    before = replace(source)
    source.name = "renamed-ticket"

    async def scenario():
        await service.handle_channel_updated(before, source, overwrites_changed=False)
        await service.handle_channel_updated(replace(source), source, overwrites_changed=True)

    run(scenario())
    dest = gateway.channels[mapping["dest_channel_id"]]
    assert dest.name == "renamed-ticket"
    updated = db.get_channel_mapping(mapping["id"])
    assert updated["source_channel_name"] == "renamed-ticket"
    assert updated["dest_channel_name"] == "renamed-ticket"
    assert (1001, source.channel_id, 2001, dest.channel_id) in gateway.copy_calls
    assert len(_events(db, M.EVENT_CHANNEL_UPDATED)) >= 2


def test_destination_rename_is_mirrored_to_source(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    dest = gateway.channels[mapping["dest_channel_id"]]
    before = replace(dest)
    dest.name = "owner-rename"
    run(service.handle_channel_updated(before, dest, overwrites_changed=False))
    assert source.name == "owner-rename"
    assert db.get_channel_mapping(mapping["id"])["source_channel_name"] == "owner-rename"


def test_deleting_either_side_closes_the_other(db, gateway, service):
    first = gateway.add_channel(1001, "w", 1002)
    second = gateway.add_channel(1001, "rgb-1", 1002)
    m1 = run(service.handle_channel_created(first))
    m2 = run(service.handle_channel_created(second))

    async def scenario():
        await service.handle_channel_deleted(1001, first.channel_id)      # source closed
        await service.handle_channel_deleted(2001, m2["dest_channel_id"])  # destination closed

    run(scenario())
    assert m1["dest_channel_id"] not in gateway.channels
    assert second.channel_id not in gateway.channels
    assert db.get_channel_mapping(m1["id"])["status"] == M.MAPPING_DELETED_SOURCE
    assert db.get_channel_mapping(m2["id"])["status"] == M.MAPPING_DELETED_DEST
    assert len(_events(db, M.EVENT_CHANNEL_DELETED)) == 2

    # The mirrored deletion event (now for a non-live mapping) is ignored: no ping-pong.
    run(service.handle_channel_deleted(2001, m1["dest_channel_id"]))
    assert len(_events(db, M.EVENT_CHANNEL_DELETED)) == 2


def test_mirror_deletions_can_be_disabled(db, gateway, service):
    db.set_setting("mirror_deletions", "0")
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    run(service.handle_channel_deleted(1001, source.channel_id))
    assert mapping["dest_channel_id"] in gateway.channels
    assert db.get_channel_mapping(mapping["id"])["status"] == M.MAPPING_DELETED_SOURCE


def test_thread_is_replicated_and_messages_sync(db, gateway, service):
    source = gateway.add_channel(1001, "ticket", 1002)
    mapping = run(service.handle_channel_created(source))
    thread = gateway.add_channel(1001, "side-thread", 1002, channel_type="thread", is_thread=True,
                                 parent_id=source.channel_id)
    thread_mapping = run(service.handle_channel_created(thread))
    assert thread_mapping is not None
    assert thread_mapping["is_thread"] == 1
    assert thread_mapping["parent_mapping_id"] == mapping["id"]
    dest_thread = gateway.channels[thread_mapping["dest_channel_id"]]
    assert dest_thread.is_thread and dest_thread.parent_id == mapping["dest_channel_id"]
    assert dest_thread.name == "side-thread"
    # No welcome sequence for threads
    assert gateway.messages_in(thread.channel_id) == []

    message = make_message(45001, thread.channel_id, "hello thread", guild_id=1001)
    run(service.handle_message(message))
    dest_messages = gateway.messages_in(dest_thread.channel_id)
    assert len(dest_messages) == 1 and dest_messages[0].content == "hello thread"


def test_paused_ticket_does_not_sync_messages_but_new_tickets_replicate(db, gateway, service):
    first = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(first))
    db.set_mapping_status(mapping["id"], M.MAPPING_PAUSED)
    before = len(gateway.messages_in(mapping["dest_channel_id"]))
    result = run(service.handle_message(make_message(46001, first.channel_id, "ignored", guild_id=1001)))
    assert result is None
    assert len(gateway.messages_in(mapping["dest_channel_id"])) == before
    second = gateway.add_channel(1001, "fresh", 1002)
    assert run(service.handle_channel_created(second)) is not None


def test_permission_copy_failure_is_logged_but_ticket_still_replicates(db, gateway, service):
    gateway.fail_permissions = True
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    assert mapping is not None
    errors = db.list_error_logs(category="channel_permissions")
    assert len(errors) == 1 and "Simulated" in errors[0]["message"]


def test_channel_creation_failure_is_queued_and_retried(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    gateway.fail_create_channels = True
    assert run(service.handle_channel_created(source)) is None
    assert db.list_channel_mappings() == []
    errors = db.list_error_logs(category="channel_replication")
    assert len(errors) == 1
    pending = db.list_pending_events()
    assert len(pending) == 1 and pending[0]["event_type"] == "replicate_channel"
    assert len(_events(db, M.EVENT_SYNC_FAILED)) == 1

    gateway.fail_create_channels = False
    processed = run(service.retry.process_due())
    assert processed == 1
    assert pending[0]["id"] and db.get_event(pending[0]["id"])["status"] == "done"
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(db.list_channel_mappings()) == 1
    assert len(_events(db, M.EVENT_CHANNEL_REPLICATED)) == 1
    # No second event is due
    assert run(service.retry.process_due()) == 0


def test_retry_gives_up_after_max_attempts_and_logs(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    gateway.fail_create_channels = True
    run(service.handle_channel_created(source))
    event_id = db.list_pending_events()[0]["id"]
    run(service.retry.process_due())  # attempt 1
    run(service.retry.process_due())  # attempt 2
    run(service.retry.process_due())  # attempt 3 -> dead (max_attempts=3 from settings)
    event = db.get_event(event_id)
    assert event["status"] == "dead" and event["attempts"] == 3
    assert db.list_error_logs(category="retry")
    assert any("failed after 3 attempt" in log["message"] for log in db.list_error_logs())
    assert db.get_stats()["failed_syncs"] == 1
    assert db.list_channel_mappings() == []
    assert not gateway.channel_named(2001, "w")


def test_custom_channel_name_and_default_name_fallback(db, gateway, service):
    named = gateway.add_channel(1001, "rgb-12345", 1002)
    run(service.handle_channel_created(named))
    assert gateway.channel_named(2001, "rgb-12345")

    blank = gateway.add_channel(1001, "", 1002)
    mapping = run(service.handle_channel_created(blank))
    assert mapping["source_channel_name"] == "w"  # configured default name
    assert gateway.channel_named(2001, "w")
