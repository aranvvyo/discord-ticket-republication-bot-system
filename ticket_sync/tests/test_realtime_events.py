"""Real-time gateway event layer, monitor, restart recovery and webhook reuse tests."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord

from ticket_sync.bot import events
from ticket_sync.bot.discord_gateway import DiscordGateway
from ticket_sync.bot.gateway import BotIdentity, channel_marker
from ticket_sync.bot.main import TicketSyncBot
from ticket_sync.dashboard.app import create_app
from ticket_sync.database import models as M
from ticket_sync.tests.fakes import make_message

TEST_TOKEN = "test-bot-token-abcdefghijklmnop.qrst.uvwxyzabcdefghijklmnop"
TEST_PASSWORD = "panel-secret-pw-123"
IDENTITY = BotIdentity(999, "TicketSyncBot", "https://cdn.example/bot.png")
OWNER_ID = 5005


def run(coro):
    return asyncio.run(coro)


def make_client(service, settings):
    app = create_app(service, settings)
    app.testing = True
    return app.test_client()


def login(client):
    response = client.post("/login", data={"password": TEST_PASSWORD})
    assert response.status_code == 302
    with client.session_transaction() as sess:
        return sess["csrf"]


def fake_discord_message(guild_id: int, channel_id: int, message_id: int, *, bot: bool = False,
                         webhook: bool = False):
    return SimpleNamespace(
        id=message_id, guild=SimpleNamespace(id=guild_id), author=SimpleNamespace(bot=bot),
        webhook_id="hook" if webhook else None,
        channel=SimpleNamespace(id=channel_id, guild=SimpleNamespace(id=guild_id)),
    )


def setup_ticket(service, gateway, name="w"):
    source = gateway.add_channel(1001, name, 1002)
    mapping = run(service.handle_channel_created(source))
    return source, gateway.channels[mapping["dest_channel_id"]], mapping


# ------------------------------------------------------------------ 1. detection / intents / wiring
def test_bot_registers_required_event_handlers_and_intents():
    for name in ("on_ready", "on_guild_channel_create", "on_guild_channel_update",
                 "on_guild_channel_delete", "on_message", "on_message_edit", "on_message_delete",
                 "on_raw_message_edit", "on_raw_message_delete", "on_raw_bulk_message_delete",
                 "on_thread_create", "on_thread_delete", "on_socket_event_type"):
        assert callable(getattr(TicketSyncBot, name)), name
    intents = events.build_intents()
    assert intents.guilds and intents.guild_messages and intents.message_content and intents.members


# ------------------------------------------------------------------ 2. first message race
def test_first_message_before_mapping_is_not_lost(db, gateway, service, monkeypatch):
    source = gateway.add_channel(1001, "new-ticket", 1002)
    info = make_message(90001, source.channel_id, "first message", guild_id=1001, display_name="Alice")
    message = fake_discord_message(1001, source.channel_id, 90001)
    monkeypatch.setattr(events, "channel_info_from_discord", lambda _channel: source)

    async def fake_info(_message, **_kwargs):
        return info

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)

    async def scenario():
        await events.on_message(None, service, gateway, message)
        await service.drain()

    run(scenario())
    mapping = db.get_mapping_by_source(source.channel_id)
    assert mapping is not None and mapping["status"] == M.MAPPING_ACTIVE
    assert mapping["source_channel_name"] == "new-ticket"
    dest = gateway.channels[mapping["dest_channel_id"]]
    assert dest.name == "new-ticket" and dest.guild_id == 2001 and dest.category_id == 2002
    assert "first message" in gateway.texts_in(dest.channel_id)
    assert db.get_message_by_source_id(90001)["dest_message_id"] is not None
    assert service.last_received_message["content_preview"] == "first message"


# ------------------------------------------------------------------ 3. bidirectional event delivery
def test_event_layer_delivers_source_message_and_owner_reply_both_ways(db, gateway, service, monkeypatch):
    source, dest, mapping = setup_ticket(service, gateway)
    holder = {"info": make_message(90101, source.channel_id, "hello from user", guild_id=1001,
                                   display_name="Alice")}

    async def fake_info(_message, **_kwargs):
        return holder["info"]

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)

    async def scenario():
        await events.on_message(None, service, gateway,
                                fake_discord_message(1001, source.channel_id, 90101))
        await service.drain()
        holder["info"] = make_message(90102, dest.channel_id, "owner answer", guild_id=2001,
                                      author_id=OWNER_ID, display_name="Arnav")
        await events.on_message(None, service, gateway,
                                fake_discord_message(2001, dest.channel_id, 90102))
        await service.drain()

    run(scenario())
    dest_record = next(record for record in gateway.messages_in(dest.channel_id)
                       if record.content == "hello from user")
    assert dest_record.username == "Alice"
    source_record = gateway.messages_in(source.channel_id)[-1]
    assert source_record.content == "owner answer"
    assert source_record.username == "Owner (Arnav)"  # transparent label, no impersonation
    assert db.get_message_by_dest_id(90102)["direction"] == M.DIRECTION_DEST_TO_SOURCE
    assert db.list_sync_logs(event_type=M.EVENT_OWNER_REPLY)


# ------------------------------------------------------------------ 4. edits with raw + non-raw dedupe
def test_message_edit_and_raw_edit_sync_once(db, gateway, service, monkeypatch):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(90201, source.channel_id, "v1", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    edited = make_message(90201, source.channel_id, "v2 edited", guild_id=1001)
    gateway.known_messages[(source.channel_id, 90201)] = edited

    async def fake_info(_message, **_kwargs):
        return edited

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)
    payload = SimpleNamespace(guild_id=1001, channel_id=source.channel_id, message_id=90201)
    after = fake_discord_message(1001, source.channel_id, 90201)

    async def scenario():
        await events.on_message_edit(None, service, gateway, after, after)
        await events.on_raw_message_edit(None, service, gateway, payload)
        await service.drain()

    run(scenario())
    record = gateway.messages[dest.channel_id][dest_message_id]
    assert record.edited_content == "v2 edited"
    # The same edit arrives as on_message_edit and on_raw_message_edit: one sync only.
    assert len(db.list_sync_logs(event_type=M.EVENT_MESSAGE_EDITED)) == 1


# ------------------------------------------------------------------ 5. deletes with raw + non-raw dedupe
def test_message_delete_and_raw_delete_sync_once(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.handle_message(make_message(90301, source.channel_id, "delete me", guild_id=1001)))
    dest_message_id = gateway.messages_in(dest.channel_id)[-1].message_id
    message = fake_discord_message(1001, source.channel_id, 90301)
    payload = SimpleNamespace(guild_id=1001, channel_id=source.channel_id, message_id=90301)

    async def scenario():
        await events.on_message_delete(None, service, gateway, message)
        await events.on_raw_message_delete(None, service, gateway, payload)
        await service.drain()

    run(scenario())
    assert dest_message_id not in gateway.messages.get(dest.channel_id, {})
    assert db.get_message_by_source_id(90301)["status"] == M.MESSAGE_STATUS_DELETED
    assert len(db.list_sync_logs(event_type=M.EVENT_MESSAGE_DELETED)) == 1


def test_duplicate_message_event_and_replay_do_not_duplicate_delivery(db, gateway, service, monkeypatch):
    source, dest, mapping = setup_ticket(service, gateway)
    info = make_message(90401, source.channel_id, "once only", guild_id=1001)

    async def fake_info(_message, **_kwargs):
        return info

    monkeypatch.setattr(events, "message_info_from_discord", fake_info)
    message = fake_discord_message(1001, source.channel_id, 90401)

    async def scenario():
        await events.on_message(None, service, gateway, message)
        await events.on_message(None, service, gateway, message)
        await service.drain()

    run(scenario())
    copies = [record for record in gateway.messages_in(dest.channel_id)
              if record.content == "once only"]
    assert len(copies) == 1
    assert db.list_sync_logs(event_type=M.EVENT_DUPLICATE_PREVENTED)
    stored = db.get_message_by_source_id(90401)
    assert stored["source_message_id"] == 90401 and stored["dest_message_id"] == copies[0].message_id


# ------------------------------------------------------------------ 6. monitor page and API
def test_monitor_api_reports_real_connection_events_and_console(ticket_settings, service, gateway, db):
    source, dest, mapping = setup_ticket(service, gateway)
    run(service.check_guilds())
    run(service.handle_message(make_message(90501, source.channel_id, "monitor text", guild_id=1001,
                                            display_name="Alice")))
    service.connected = True
    service.bot_identity = IDENTITY
    service.note_gateway_event("MESSAGE_CREATE", "2026-01-01T00:00:00+00:00")
    service.note_received_message(make_message(90501, source.channel_id, "monitor text", guild_id=1001,
                                               display_name="Alice"))
    client = make_client(service, ticket_settings)
    login(client)

    response = client.get("/api/monitor")
    assert response.status_code == 200
    data = response.get_json()
    assert data["bot"]["connected"] is True and data["bot"]["username"] == "TicketSyncBot"
    assert data["gateway"]["heartbeat_status"] == "ok"
    assert data["gateway"]["latency_ms"] == 42
    assert data["source"]["connected"] is True and data["source"]["category_access"] is True
    assert data["destination"]["connected"] is True and data["destination"]["category_access"] is True
    assert data["last_received_event"]["type"] == "MESSAGE_CREATE"
    assert data["last_received_message"]["content_preview"] == "monitor text"
    assert data["last_synchronized_ticket"]["id"] == mapping["id"]
    assert data["last_sync_error"] is None
    tags = {entry["tag"] for entry in data["console"]}
    assert {"TICKET", "SYNC", "MESSAGE"} <= tags
    assert all(entry["message"] for entry in data["console"])
    assert TEST_TOKEN not in response.get_data(as_text=True)
    assert TEST_PASSWORD not in response.get_data(as_text=True)

    # Real error appears as the last synchronization error.
    db.log_error("message_sync", "boom from Discord")
    data = client.get("/api/monitor").get_json()
    assert data["last_sync_error"]["message"] == "boom from Discord"

    # Missing View Channels removes category access and shows the missing permission.
    gateway.missing_permissions = {"view_channel"}
    data = client.get("/api/monitor").get_json()
    assert data["source"]["category_access"] is False
    assert "View Channels" in data["source"]["missing_permissions"]

    page = client.get("/monitor")
    assert page.status_code == 200 and b"Live event console" in page.data
    assert b"/static/js/dashboard.js" in page.data


def test_monitor_page_and_api_require_login(ticket_settings, service):
    client = make_client(service, ticket_settings)
    assert client.get("/monitor").status_code == 302
    assert client.get("/api/monitor").status_code == 401


# ------------------------------------------------------------------ 7. restart recovery
def test_catch_up_repairs_mapping_whose_destination_channel_was_deleted(db, gateway, service):
    source, dest, mapping = setup_ticket(service, gateway)
    old_dest_id = mapping["dest_channel_id"]
    run(gateway.delete_channel(2001, old_dest_id))

    async def scenario():
        return await service.channel_manager.catch_up()

    created = run(scenario())
    assert created == 1
    updated = db.get_channel_mapping(mapping["id"])
    assert updated["status"] == M.MAPPING_ACTIVE
    assert updated["dest_channel_id"] != old_dest_id
    restored = gateway.channels[updated["dest_channel_id"]]
    assert restored.guild_id == 2001 and restored.category_id == 2002 and restored.name == "w"
    assert channel_marker(source.channel_id) in restored.topic
    assert len(db.list_channel_mappings()) == 1  # repaired in place, no duplicate mapping
    logs = db.list_sync_logs(event_type=M.EVENT_CHANNEL_REPLICATED)
    assert any("destination restored" in row["message"] for row in logs)


def test_startup_catch_up_finds_existing_ticket_channels(db, gateway, ticket_settings):
    gateway.add_channel(1001, "existing-one", 1002)
    gateway.add_channel(1001, "w", 1002)
    from ticket_sync.services.sync_service import SyncService

    restarted = SyncService(db, ticket_settings, gateway)
    run(restarted.on_ready(IDENTITY))
    try:
        assert len(gateway.channel_named(2001, "existing-one")) == 1
        assert len(gateway.channel_named(2001, "w")) == 1
        assert len(db.list_channel_mappings(status="active")) == 2
    finally:
        run(restarted.shutdown())


# ------------------------------------------------------------------ 8. permission failures
def test_missing_category_and_create_permission_errors_are_clear(db, gateway, service):
    gateway.channels.pop(2002)  # destination category not visible
    result = run(service.check_guilds())
    assert result["destination"]["connected"] is False
    errors = db.list_error_logs(category="guild_check")
    assert errors and "category 2002 is not visible" in errors[0]["message"]
    assert "View Channels" in errors[0]["message"]

    source = gateway.add_channel(1001, "blocked-ticket", 1002)
    gateway.fail_create_channels = True
    assert run(service.handle_channel_created(source)) is None
    assert db.list_error_logs(category="channel_replication")
    pending = db.list_pending_events()
    assert len(pending) == 1 and pending[0]["event_type"] == "replicate_channel"
    assert db.list_sync_logs(event_type=M.EVENT_SYNC_FAILED)


# ------------------------------------------------------------------ 9. webhook reuse after restart + heartbeat
class _FakeWebhook:
    def __init__(self):
        self.token = "webhook-token"
        self.name = "TicketSync"
        self.channel_id = 55
        self.edited = []
        self.deleted = []

    async def edit_message(self, message_id, **kwargs):
        self.edited.append((message_id, kwargs))
        return True

    async def delete_message(self, message_id):
        self.deleted.append(message_id)
        return True


class _FakeChannel:
    def __init__(self):
        self.id = 55
        self.guild = SimpleNamespace(id=2001)
        self.hook = _FakeWebhook()
        self.created_webhooks = 0

    async def webhooks(self):
        return [self.hook]

    async def create_webhook(self, **_kwargs):
        self.created_webhooks += 1
        return self.hook

    async def fetch_message(self, _message_id):
        raise AssertionError("webhook should edit the mirrored message")

    def get_partial_message(self, _message_id):
        raise AssertionError("webhook should be used when the bot cannot delete directly")


class _FakeForbiddenPartial:
    async def delete(self):
        exc = discord.Forbidden.__new__(discord.Forbidden)
        BaseException.__init__(exc)
        raise exc


def test_discord_gateway_reuses_webhook_after_restart_and_reports_heartbeat():
    channel = _FakeChannel()
    channel.get_partial_message = lambda _message_id: _FakeForbiddenPartial()
    client = SimpleNamespace(
        ws=object(),
        intents=SimpleNamespace(guilds=True, guild_messages=True, message_content=True, members=True),
        gateway_event_type="MESSAGE_UPDATE", gateway_event_at="2026-01-01T00:00:00+00:00",
        latency=0.123,
        get_channel=lambda channel_id: channel if int(channel_id) == channel.id else None,
        is_closed=lambda: False,
    )
    # A new gateway instance simulates a process restart: _webhooks cache is empty.
    gateway = DiscordGateway(client)

    async def scenario():
        status = await gateway.connection_status()
        edited = await gateway.edit_message(2001, 55, 777, "new text")
        deleted = await gateway.delete_message(2001, 55, 777)
        return status, edited, deleted

    status, edited, deleted = run(scenario())
    assert status["connected"] is True and status["heartbeat_status"] == "ok"
    assert status["latency_ms"] == 123
    assert status["last_event_type"] == "MESSAGE_UPDATE"
    assert status["intents"]["message_content"] is True
    assert edited is True and deleted is True
    assert channel.hook.edited and channel.hook.edited[0][0] == 777
    assert channel.hook.edited[0][1]["content"] == "new text"
    assert channel.hook.deleted == [777]
    assert channel.created_webhooks == 0  # existing webhook found, no duplicate created


# ------------------------------------------------------------------ 10. service.call uses the bot loop
def test_service_call_runs_on_the_configured_loop(db, gateway, ticket_settings):
    import threading

    from ticket_sync.services.sync_service import SyncService

    service = SyncService(db, ticket_settings, gateway)
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def run_loop():
        asyncio.set_event_loop(loop)
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()
    started.wait(5)
    service.set_loop(loop)
    try:
        async def where_am_i():
            return asyncio.get_running_loop() is loop

        assert service.call(where_am_i(), timeout=5.0) is True
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
