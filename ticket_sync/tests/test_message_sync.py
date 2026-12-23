"""Real-time message sync: content, authors, owner replies, edits, deletes, loops, retries."""
from __future__ import annotations

import asyncio

from ticket_sync.bot.gateway import AttachmentInfo
from ticket_sync.database import models as M
from ticket_sync.tests.fakes import make_message

OWNER_ID = 5005


def run(coro):
    return asyncio.run(coro)


def setup_ticket(service, gateway, name="w"):
    source = gateway.add_channel(1001, name, 1002)
    mapping = run(service.handle_channel_created(source))
    return source, gateway.channels[mapping["dest_channel_id"]], mapping


def test_source_message_reaches_destination_with_author_content_embeds_and_files(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    gateway.downloads["https://cdn.example/pic.png"] = b"PNGDATA"
    message = make_message(
        70001, source.channel_id, "Hello from source", guild_id=1001,
        author_id=7001, display_name="Alice", avatar="https://cdn.example/alice.png",
        embeds=[{"title": "Embed title", "description": "Embed body"}],
        attachments=[
            AttachmentInfo("pic.png", "https://cdn.example/pic.png", size=7, data=b"PNGDATA"),
            AttachmentInfo("big.bin", "https://cdn.example/big.bin", size=999, data=None),
        ],
    )
    row = run(service.handle_message(message))
    assert row is not None
    dest_record = gateway.messages_in(dest.channel_id)[-1]
    assert dest_record.content.startswith("Hello from source")
    assert "https://cdn.example/big.bin" in dest_record.content  # oversized file kept as link
    assert dest_record.username == "Alice"
    assert dest_record.avatar_url == "https://cdn.example/alice.png"
    assert dest_record.used_webhook is True
    assert dest_record.files == [("pic.png", b"PNGDATA")]
    assert dest_record.embeds == [{"title": "Embed title", "description": "Embed body"}]

    stored = db.get_message_by_source_id(70001)
    assert stored["dest_message_id"] == dest_record.message_id
    assert stored["direction"] == M.DIRECTION_SOURCE_TO_DEST
    assert stored["status"] == M.MESSAGE_STATUS_SYNCED
    assert stored["event_type"] == "message"
    assert stored["source_channel_id"] == source.channel_id
    assert stored["dest_channel_id"] == dest.channel_id
    assert stored["sender_name"] == "Alice"
    assert stored["content_preview"].startswith("Hello from source")
    assert len(db.list_sync_logs(event_type=M.EVENT_MESSAGE_SYNCHRONIZED)) >= 1
    assert db.get_channel_mapping(mapping["id"])["last_activity_at"] is not None
    assert db.get_stats()["synchronized_messages"] >= 3


def test_owner_reply_in_destination_reaches_source_as_owner_label(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    user_msg = make_message(70101, source.channel_id, "Hi", guild_id=1001, display_name="User")
    run(service.handle_message(user_msg))
    # Initial "Hii"/"Hi" are visible in the destination too
    dest_texts = [m.content for m in gateway.messages_in(dest.channel_id) if m.content]
    assert dest_texts == ["Hii", "Hi", "Hi"]

    owner_message = make_message(71001, dest.channel_id, "Hello", guild_id=2001, author_id=OWNER_ID,
                                 display_name="Arnav", author_name="arnav")
    row = run(service.handle_message(owner_message))
    assert row is not None
    source_record = gateway.messages_in(source.channel_id)[-1]
    assert source_record.content == "Hello"
    assert source_record.username == "Owner (Arnav)"  # transparent, not impersonation
    assert source_record.avatar_url == "https://cdn.example/owner.png"
    assert source_record.used_webhook is True
    stored = db.get_message_by_dest_id(71001)
    assert stored["direction"] == M.DIRECTION_DEST_TO_SOURCE
    assert stored["event_type"] == "owner_reply"
    assert stored["source_message_id"] == source_record.message_id
    assert stored["sender_name"] == "Owner (Arnav)"
    assert len(db.list_sync_logs(event_type=M.EVENT_OWNER_REPLY)) == 1


def test_owner_reply_from_panel_with_quote(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(70201, source.channel_id, "I need help", guild_id=1001,
                                            display_name="Bob")))
    row = run(service.panel_owner_reply(mapping["id"], "How can I help?", reply_to_message_id=70201))
    assert row["event_type"] == "panel_reply"
    assert row["direction"] == M.DIRECTION_DEST_TO_SOURCE
    assert row["dest_message_id"] is None
    source_record = gateway.messages_in(source.channel_id)[-1]
    assert source_record.username == "Owner (Arnav)"
    assert "> **Replying to Bob:** I need help" in source_record.content
    assert source_record.content.endswith("How can I help?")
    assert db.get_message_by_source_id(row["source_message_id"]) is not None


def test_reply_reference_is_preserved_for_tracked_and_untracked_messages(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(70301, source.channel_id, "Original question", guild_id=1001,
                                            display_name="Alice")))
    run(service.handle_message(make_message(70302, source.channel_id, "Follow up", guild_id=1001,
                                            display_name="Alice", reference_message_id=70301)))
    assert gateway.messages_in(dest.channel_id)[-1].content == (
        "> **Replying to Alice:** Original question\nFollow up"
    )
    # Reference to a message that predates the sync: fetched from Discord
    gateway.known_messages[(source.channel_id, 12345)] = make_message(
        12345, source.channel_id, "Very old message", guild_id=1001, display_name="OldUser")
    run(service.handle_message(make_message(70303, source.channel_id, "Reply to old", guild_id=1001,
                                            display_name="Alice", reference_message_id=12345)))
    content = gateway.messages_in(dest.channel_id)[-1].content
    assert "> **Replying to OldUser:** Very old message" in content


def test_bot_and_webhook_messages_never_loop(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    source_count = len(gateway.messages_in(source.channel_id))
    dest_count = len(gateway.messages_in(dest.channel_id))
    # Webhook and bot messages are ignored outright
    run(service.handle_message(make_message(72001, dest.channel_id, "mirrored", guild_id=2001,
                                            is_webhook=True, display_name="Alice")))
    run(service.handle_message(make_message(72002, source.channel_id, "bot text", guild_id=1001,
                                            is_bot=True, display_name="TicketSyncBot")))
    assert len(gateway.messages_in(source.channel_id)) == source_count
    assert len(gateway.messages_in(dest.channel_id)) == dest_count

    # A raw event for a mirrored message ID is ignored even without the bot/webhook flags
    run(service.handle_message(make_message(73001, source.channel_id, "hello", guild_id=1001)))
    mirrored_dest_id = db.get_message_by_source_id(73001)["dest_message_id"]
    run(service.handle_message(make_message(mirrored_dest_id, dest.channel_id, "hello", guild_id=2001)))
    assert len(gateway.messages_in(source.channel_id)) == source_count
    assert len(gateway.messages_in(dest.channel_id)) == dest_count + 1
    # The same source message arriving twice is a duplicate, not a second copy
    run(service.handle_message(make_message(73001, source.channel_id, "hello", guild_id=1001)))
    assert len(gateway.messages_in(dest.channel_id)) == dest_count + 1
    assert len(db.list_sync_logs(event_type=M.EVENT_DUPLICATE_PREVENTED)) == 1
    assert db.get_stats()["duplicates_prevented"] == 1


def test_edits_sync_in_both_directions(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(74001, source.channel_id, "first", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    assert run(service.handle_message_edit(1001, source.channel_id, 74001, "first (edited)",
                                           embeds=[{"description": "new"}])) is True
    record = gateway.messages[dest.channel_id][dest_message_id]
    assert record.edited_content == "first (edited)"
    assert record.edited_embeds == [{"description": "new"}]
    assert db.get_message_by_source_id(74001)["content_preview"] == "first (edited)"
    assert len(db.list_sync_logs(event_type=M.EVENT_MESSAGE_EDITED)) == 1

    # Owner edits their destination message -> source copy is edited
    run(service.handle_message(make_message(74002, dest.channel_id, "owner text", guild_id=2001,
                                            author_id=OWNER_ID, display_name="Arnav")))
    source_message_id = gateway.messages_in(source.channel_id)[-1].message_id
    assert run(service.handle_message_edit(2001, dest.channel_id, 74002, "owner text v2")) is True
    assert gateway.messages[source.channel_id][source_message_id].edited_content == "owner text v2"

    # Edits of mirrored bot messages are ignored
    initial_source_id = db.list_message_mappings(channel_mapping_id=mapping["id"])[-1]["source_message_id"]
    assert run(service.handle_message_edit(1001, source.channel_id, initial_source_id, "hack")) is False


def test_deletes_sync_in_both_directions(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(75001, source.channel_id, "to delete", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    assert run(service.handle_message_delete(1001, source.channel_id, 75001)) is True
    assert dest_message_id not in gateway.messages.get(dest.channel_id, {})
    assert db.get_message_by_source_id(75001)["status"] == M.MESSAGE_STATUS_DELETED
    assert len(db.list_sync_logs(event_type=M.EVENT_MESSAGE_DELETED)) == 1

    run(service.handle_message(make_message(75002, dest.channel_id, "owner to delete", guild_id=2001,
                                            author_id=OWNER_ID, display_name="Arnav")))
    source_message_id = gateway.messages_in(source.channel_id)[-1].message_id
    assert run(service.handle_message_delete(2001, dest.channel_id, 75002)) is True
    assert source_message_id not in gateway.messages.get(source.channel_id, {})
    assert db.get_message_by_dest_id(75002)["status"] == M.MESSAGE_STATUS_DELETED


def test_edit_and_delete_switches(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(76001, source.channel_id, "text", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    service.runtime.update({"sync_edits": False, "sync_deletes": False})
    assert run(service.handle_message_edit(1001, source.channel_id, 76001, "changed")) is False
    assert run(service.handle_message_delete(1001, source.channel_id, 76001)) is False
    assert gateway.messages[dest.channel_id][dest_message_id].edited_content is None
    assert dest_message_id in gateway.messages[dest.channel_id]


def test_sync_can_be_disabled(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    service.runtime.update({"sync_enabled": False})
    before = len(gateway.messages_in(dest.channel_id))
    assert run(service.handle_message(make_message(77001, source.channel_id, "off", guild_id=1001))) is None
    assert len(gateway.messages_in(dest.channel_id)) == before
    service.runtime.update({"sync_enabled": True})
    assert run(service.handle_message(make_message(77002, source.channel_id, "on", guild_id=1001))) is not None


def test_failed_send_is_queued_then_retried_once(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    gateway.fail_send_channels.add(dest.channel_id)
    message = make_message(78001, source.channel_id, "retry me", guild_id=1001, display_name="Alice")
    assert run(service.handle_message(message)) is None
    errors = db.list_error_logs(category="message_sync")
    assert len(errors) == 1
    pending = db.list_pending_events()
    assert len(pending) == 1 and pending[0]["event_type"] == "message" and pending[0]["status"] == "pending"
    assert len(db.list_sync_logs(event_type=M.EVENT_SYNC_FAILED)) == 1
    assert db.get_message_by_source_id(78001) is None

    gateway.fail_send_channels.discard(dest.channel_id)
    assert run(service.retry.process_due()) == 1
    assert db.get_event(pending[0]["id"])["status"] == "done"
    record = gateway.messages_in(dest.channel_id)[-1]
    assert record.content == "retry me" and record.username == "Alice"
    assert db.get_message_by_source_id(78001)["dest_message_id"] == record.message_id

    # If the same payload is queued again (for example after a crash), the duplicate guard skips the send.
    sent_before = len(gateway.messages_in(dest.channel_id))
    db.enqueue_event("message", {
        "mapping_id": mapping["id"], "direction": M.DIRECTION_SOURCE_TO_DEST,
        "message": {"message_id": 78001, "channel_id": source.channel_id, "guild_id": 1001,
                    "author_id": 7001, "author_name": "Alice", "author_display_name": "Alice",
                    "content": "retry me", "embeds": [], "attachments": []},
    }, channel_mapping_id=mapping["id"])
    run(service.retry.process_due())
    assert len(gateway.messages_in(dest.channel_id)) == sent_before
    assert len(db.list_sync_logs(event_type=M.EVENT_DUPLICATE_PREVENTED)) == 1


def test_failed_edit_and_delete_are_queued_and_retried(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(79001, source.channel_id, "v1", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    gateway.fail_edit_channels.add(dest.channel_id)
    assert run(service.handle_message_edit(1001, source.channel_id, 79001, "v2")) is False
    assert db.list_pending_events()[0]["event_type"] == "edit"
    gateway.fail_edit_channels.discard(dest.channel_id)
    run(service.retry.process_due())
    assert gateway.messages[dest.channel_id][dest_message_id].edited_content == "v2"

    gateway.fail_delete_channels.add(dest.channel_id)
    assert run(service.handle_message_delete(1001, source.channel_id, 79001)) is False
    assert any(item["event_type"] == "delete" for item in db.list_pending_events())
    gateway.fail_delete_channels.discard(dest.channel_id)
    run(service.retry.process_due())
    assert dest_message_id not in gateway.messages.get(dest.channel_id, {})
    assert db.get_message_by_source_id(79001)["status"] == M.MESSAGE_STATUS_DELETED
    assert run(service.retry.process_due()) == 0


def test_webhook_failure_falls_back_to_named_embed(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    gateway.fail_webhook_channels.add(dest.channel_id)
    run(service.handle_message(make_message(80001, source.channel_id, "fallback text", guild_id=1001,
                                            display_name="Carol")))
    record = gateway.messages_in(dest.channel_id)[-1]
    assert record.used_webhook is False
    assert record.embeds[0]["author"]["name"] == "Carol"
    assert record.embeds[0]["description"] == "fallback text"


def test_untracked_channel_is_ignored(db, gateway, service):
    other = gateway.add_channel(1001, "not-mapped", 1002)
    before = len(gateway.messages_in(other.channel_id))
    assert run(service.handle_message(make_message(81001, other.channel_id, "hi", guild_id=1001))) is None
    assert len(gateway.messages_in(other.channel_id)) == before
