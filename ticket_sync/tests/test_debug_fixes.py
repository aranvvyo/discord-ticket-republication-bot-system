"""Regression tests for message ordering, delete retries, raw deletes, logs and admin commands."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from ticket_sync.bot import events
from ticket_sync.bot.gateway import BotIdentity
from ticket_sync.bot.main import TicketSyncBot
from ticket_sync.database import models as M
from ticket_sync.tests.fakes import make_message

IDENTITY = BotIdentity(999, "TicketSyncBot", "https://cdn.example/bot.png")


def run(coro):
    return asyncio.run(coro)


def fake_discord_message(guild_id: int, channel_id: int, message_id: int, *,
                         bot: bool = False, webhook: bool = False):
    return SimpleNamespace(
        id=message_id, guild=SimpleNamespace(id=guild_id), author=SimpleNamespace(bot=bot),
        webhook_id="hook" if webhook else None,
        channel=SimpleNamespace(id=channel_id, guild=SimpleNamespace(id=guild_id)),
    )


def setup_ticket(service, gateway, name="w"):
    source = gateway.add_channel(1001, name, 1002)
    mapping = run(service.handle_channel_created(source))
    return source, gateway.channels[mapping["dest_channel_id"]], mapping


# ------------------------------------------------------------------ 1. message order
def test_concurrent_messages_keep_source_order(db, gateway, service, monkeypatch):
    source, dest, mapping = setup_ticket(service, gateway, "order-ticket")
    infos = {
        70001: make_message(70001, source.channel_id, "first", guild_id=1001),
        70002: make_message(70002, source.channel_id, "second", guild_id=1001),
    }

    async def fake_info(message, **_kwargs):
        return infos[message.id]

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)
    original_send = gateway.send_message

    async def slow_send(guild_id, channel_id, content="", **kwargs):
        # The first message is slower than the second. Without per-channel ordering the
        # second message would reach Discord first.
        if content == "first":
            await asyncio.sleep(0.05)
        return await original_send(guild_id, channel_id, content, **kwargs)

    monkeypatch.setattr(gateway, "send_message", slow_send)

    async def scenario():
        await events.on_message(None, service, gateway,
                                fake_discord_message(1001, source.channel_id, 70001))
        await events.on_message(None, service, gateway,
                                fake_discord_message(1001, source.channel_id, 70002))
        await service.drain()

    run(scenario())
    delivered = [record.content for record in gateway.messages_in(dest.channel_id)
                 if record.content in ("first", "second")]
    assert delivered == ["first", "second"]


def test_edit_after_first_message_waits_for_message_mapping(db, gateway, service, monkeypatch):
    source, dest, mapping = setup_ticket(service, gateway, "edit-race")
    info = make_message(70101, source.channel_id, "v1", guild_id=1001)
    edited = make_message(70101, source.channel_id, "v2", guild_id=1001)
    gateway.known_messages[(source.channel_id, 70101)] = edited

    async def fake_info(_message, *, download=False, **_kwargs):
        # Message creation downloads attachments first. The edit arrives during that await.
        if download:
            await asyncio.sleep(0.02)
            return info
        return edited

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)

    async def scenario():
        await events.on_message(None, service, gateway,
                                fake_discord_message(1001, source.channel_id, 70101))
        await events.on_message_edit(None, service, gateway,
                                     fake_discord_message(1001, source.channel_id, 70101),
                                     fake_discord_message(1001, source.channel_id, 70101))
        await service.drain()

    run(scenario())
    stored = db.get_message_by_source_id(70101)
    assert stored is not None and stored["dest_message_id"] is not None
    record = gateway.messages[dest.channel_id][stored["dest_message_id"]]
    assert record.content == "v1"
    assert record.edited_content == "v2"
    assert len(db.list_message_mappings(channel_mapping_id=mapping["id"])) >= 1


# ------------------------------------------------------------------ 2. failed delete retry
def test_failed_mirror_delete_is_queued_and_retried(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway, "delete-retry")
    dest_id = mapping["dest_channel_id"]
    gateway.fail_channel_deletes.add(dest_id)

    run(service.handle_channel_deleted(1001, source.channel_id))
    assert db.get_channel_mapping(mapping["id"])["status"] == M.MAPPING_DELETED_SOURCE
    assert dest_id in gateway.channels
    queued = [event for event in db.list_pending_events() if event["event_type"] == "delete_channel"]
    assert len(queued) == 1 and queued[0]["status"] == "pending"

    gateway.fail_channel_deletes.discard(dest_id)
    processed = run(service.retry.process_due())
    assert processed == 1
    assert dest_id not in gateway.channels
    assert db.get_event(queued[0]["id"])["status"] == "done"
    assert db.list_sync_logs(event_type=M.EVENT_CHANNEL_DELETED)


# ------------------------------------------------------------------ 3. uncached deletion
def test_uncached_source_channel_delete_by_id_removes_destination(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway, "raw-delete")
    dest_id = mapping["dest_channel_id"]
    gateway.channels.pop(source.channel_id, None)  # simulate an uncached channel

    async def scenario():
        events.on_raw_channel_delete(None, service, gateway, 1001, source.channel_id)
        await service.drain()

    run(scenario())
    assert db.get_channel_mapping(mapping["id"])["status"] == M.MAPPING_DELETED_SOURCE
    assert dest_id not in gateway.channels


def test_uncached_thread_delete_by_id_is_idempotent(db, gateway, service):
    source, dest, parent = setup_ticket(service, gateway, "thread-ticket")
    thread = gateway.add_channel(1001, "side-thread", 1002, channel_type="thread",
                                 is_thread=True, parent_id=source.channel_id)
    thread_mapping = run(service.channel_manager.replicate_thread(thread, from_source=True))
    assert thread_mapping is not None
    dest_thread_id = thread_mapping["dest_channel_id"]
    gateway.channels.pop(thread.channel_id, None)  # uncached thread

    payload = SimpleNamespace(guild_id=1001, thread_id=thread.channel_id)

    async def scenario():
        events.on_raw_thread_delete(None, service, gateway, payload)
        # A second identical event must not fail or create a second log.
        events.on_raw_thread_delete(None, service, gateway, payload)
        await service.drain()

    run(scenario())
    assert db.get_channel_mapping(thread_mapping["id"])["status"] == M.MAPPING_DELETED_SOURCE
    assert dest_thread_id not in gateway.channels


def test_raw_channel_delete_hook_captures_uncached_channel_payload(ticket_settings, monkeypatch):
    bot = TicketSyncBot(ticket_settings)
    dispatched = []

    class FakeState:
        def parse_channel_delete(self, data):
            return "parsed"

    state = FakeState()
    bot._connection = state
    monkeypatch.setattr(bot, "dispatch", lambda event, *args: dispatched.append((event, args)))
    bot._install_raw_channel_delete_hook()
    assert state.parse_channel_delete({"guild_id": "1001", "id": "555"}) == "parsed"
    assert dispatched == [("raw_guild_channel_delete", (1001, 555))]


# ------------------------------------------------------------------ 4. structured logs
def test_required_structured_log_tags_are_emitted(db, gateway, service, caplog):
    async def scenario():
        await events.on_ready(None, service, gateway)
        source = gateway.add_channel(1001, "log-ticket", 1002)
        await service.handle_channel_created(source)
        await service.handle_message(make_message(99101, source.channel_id, "hello", guild_id=1001))
        await service.handle_channel_deleted(1001, source.channel_id)
        await service.shutdown()

    with caplog.at_level(logging.INFO):
        run(scenario())
    text = "\n".join(record.getMessage() for record in caplog.records)
    for tag in ("[SOURCE_CONNECTED]", "[TICKET_DETECTED]", "[DESTINATION_CREATED]",
                "[MESSAGE_REPUBLISHED]", "[SOURCE_TICKET_DELETED]", "[DESTINATION_DELETED]"):
        assert tag in text, tag
    # Structured lines carry useful identifiers for tracing one ticket or message.
    assert "log-ticket" in text and "99101" in text


# ------------------------------------------------------------------ 5. admin prefix commands
class FakeCtx:
    def __init__(self, author_id: int = 5005, admin: bool = False):
        self.guild = SimpleNamespace(id=2001)
        self.author = SimpleNamespace(
            id=author_id,
            guild_permissions=SimpleNamespace(administrator=admin, manage_guild=False),
        )
        self.sent = []

    async def reply(self, content=None, *, embed=None, mention_author=False):
        self.sent.append({"content": content, "embed": embed})


def test_prefix_admin_commands_registered_and_report_status_and_errors(db, gateway, service,
                                                                       ticket_settings):
    bot = TicketSyncBot(ticket_settings)
    bot.attach(service, service.gateway)
    service.bot_identity = IDENTITY
    service.connected = True
    db.log_error("message_sync", "Discord rejected one message")

    async def scenario():
        await bot.setup_hook()
        cog = bot.get_cog("TicketAdminCog")
        assert cog is not None
        owner_ctx = FakeCtx()
        await cog.status_command.callback(cog, owner_ctx)
        await cog.errors_command.callback(cog, owner_ctx)
        await cog.check_command.callback(cog, owner_ctx)
        denied_ctx = FakeCtx(author_id=1, admin=False)
        await cog.status_command.callback(cog, denied_ctx)
        return owner_ctx, denied_ctx

    owner_ctx, denied_ctx = run(scenario())
    assert {"status", "check", "errors"} <= {command.name for command in bot.commands}
    assert "connected" in owner_ctx.sent[0]["embed"].description.lower()
    fields = {field.name: field.value for field in owner_ctx.sent[0]["embed"].fields}
    assert "Active tickets" in fields and "Open errors" in fields
    error_values = " ".join(field.value for field in owner_ctx.sent[1]["embed"].fields)
    assert "Discord rejected one message" in error_values
    assert owner_ctx.sent[2]["embed"].title == "Ticket Sync connection check"
    assert "Administrator" in denied_ctx.sent[0]["content"]
