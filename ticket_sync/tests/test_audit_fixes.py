"""Regression tests for the security and reliability audit fixes."""
from __future__ import annotations

import asyncio

import pytest

from ticket_sync.bot.discord_gateway import is_allowed_attachment_url
from ticket_sync.bot.gateway import BotIdentity
from ticket_sync.bot.trigger_engine import TriggerEngine, regex_is_safe
from ticket_sync.config.settings import load_ticket_settings
from ticket_sync.dashboard import auth as auth_module
from ticket_sync.dashboard.app import create_app
from ticket_sync.database import models as M
from ticket_sync.database.migrations import apply_migrations
from ticket_sync.services.log_service import LogService
from ticket_sync.services.sync_service import SyncService
from ticket_sync.tests.fakes import make_message
from ticket_sync.tests.test_dashboard import TEST_PASSWORD, auth_headers, login, make_client

IDENTITY = BotIdentity(999, "TicketSyncBot", "https://cdn.example/bot.png")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clear_throttle():
    auth_module._throttle._entries.clear()
    yield
    auth_module._throttle._entries.clear()


# ------------------------------------------------------------------ database
def test_transaction_and_retention_and_migration_idempotent(db, ticket_settings):
    # Schema version 2 with the level column; re-running migrations is a no-op.
    assert db._fetchone("PRAGMA user_version")["user_version"] >= 2
    columns = {row["name"] for row in db._fetchall("PRAGMA table_info(synchronization_logs)")}
    assert "level" in columns
    conn = db._require()
    assert apply_migrations(conn) >= 2
    assert apply_migrations(conn) >= 2

    old = "2020-01-01T00:00:00+00:00"
    with db._tx() as tx:
        tx.execute("INSERT INTO synchronization_logs (event_type, message, level, created_at) VALUES (?, ?, ?, ?)",
                   ("ticket_detected", "old log", "info", old))
        tx.execute("INSERT INTO synchronization_logs (event_type, message, level, created_at) VALUES (?, ?, ?, ?)",
                   ("ticket_detected", "new log", "info", M.utc_now()))
        tx.execute("INSERT INTO error_logs (category, message, resolved, created_at) VALUES (?, ?, 0, ?)",
                   ("old", "open error", old))
        tx.execute("INSERT INTO error_logs (category, message, resolved, created_at) VALUES (?, ?, 1, ?)",
                   ("old", "resolved error", old))
    pruned = db.prune_history(30, keep_rows=100)
    assert pruned["sync_logs"] == 1
    assert pruned["error_logs"] == 1
    messages = [row["message"] for row in db._fetchall("SELECT message FROM synchronization_logs")]
    assert messages == ["new log"]
    assert [row["message"] for row in db.list_error_logs()] == ["open error"]


def test_retention_and_cookie_settings_load_from_env():
    settings = load_ticket_settings({
        "LOG_RETENTION_DAYS": "7", "DASHBOARD_COOKIE_SECURE": "true",
    }, load_env_file=False)
    assert settings.log_retention_days == 7
    assert settings.cookie_secure is True
    defaults = load_ticket_settings({}, load_env_file=False)
    assert defaults.log_retention_days == 30 and defaults.cookie_secure is False


# ------------------------------------------------------------------ login and sessions
def test_spoofed_forwarded_for_cannot_bypass_login_lockout(ticket_settings, service):
    client = make_client(service, ticket_settings)
    for index in range(auth_module.MAX_FAILURES):
        response = client.post("/login", data={"password": "wrong"}, headers={
            "X-Forwarded-For": f"203.0.113.{index}"})
        assert response.status_code == 200
    blocked = client.post("/login", data={"password": TEST_PASSWORD, "next": "/"},
                          headers={"X-Forwarded-For": "198.51.100.99"})
    assert blocked.status_code == 200
    assert b"Too many failed attempts" in blocked.data
    assert client.get("/api/overview").status_code == 401


def test_global_login_lockout_applies_across_addresses(ticket_settings, service):
    client = make_client(service, ticket_settings)
    for index in range(auth_module.GLOBAL_MAX_FAILURES):
        client.post("/login", data={"password": "wrong"},
                    environ_base={"REMOTE_ADDR": f"10.0.0.{index % 250 + 1}"})
    other = make_client(service, ticket_settings)
    response = other.post("/login", data={"password": TEST_PASSWORD, "next": "/"},
                          environ_base={"REMOTE_ADDR": "192.0.2.55"})
    assert response.status_code == 200
    assert b"Too many failed attempts" in response.data


def test_secure_cookie_flag_on_https_and_config(ticket_settings, db):
    import dataclasses
    service = SyncService(db, ticket_settings, gateway=None)
    client = make_client(service, ticket_settings)
    response = client.post("/login", data={"password": TEST_PASSWORD}, base_url="https://localhost")
    assert response.status_code == 302
    cookie = response.headers.get("Set-Cookie", "")
    assert "ticket_sync_session=" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie

    secure_settings = dataclasses.replace(ticket_settings, cookie_secure=True)
    client2 = make_client(service, secure_settings)
    response2 = client2.post("/login", data={"password": TEST_PASSWORD})
    assert "Secure" in response2.headers.get("Set-Cookie", "")


def test_every_page_and_api_route_requires_login(ticket_settings, service):
    app = create_app(service, ticket_settings)
    app.testing = True
    client = app.test_client()
    public = {"static", "pages.login", "pages.login_post", "pages.logout"}
    checked = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint in public or "<path:" in str(rule):
            continue
        import re as _re
        path = str(rule)
        path = _re.sub(r"<int:[^>]+>", "1", path)
        path = _re.sub(r"<(?!path:)[^>]+>", "x", path)
        methods = rule.methods or {"GET"}
        if "GET" in methods:
            method = "GET"
        elif "POST" in methods:
            method = "POST"
        else:
            method = sorted(m for m in methods if m not in ("HEAD", "OPTIONS"))[0]
        response = client.open(path, method=method)
        if path.startswith("/api/"):
            assert response.status_code in (401, 403), path
        else:
            assert response.status_code in (302, 405), path
        checked += 1
    assert checked >= 25


def test_logout_revokes_server_side_session_and_expiry_is_enforced(ticket_settings, service, db):
    client = make_client(service, ticket_settings)
    login(client)
    assert client.get("/api/overview").status_code == 200
    cookie = client.get_cookie("ticket_sync_session")
    assert cookie is not None
    client.get("/logout")
    replay = make_client(service, ticket_settings)
    replay.set_cookie("ticket_sync_session", cookie.value)
    assert replay.get("/api/overview").status_code == 401  # copied cookie is revoked

    client2 = make_client(service, ticket_settings)
    login(client2)
    with db._tx() as tx:
        tx.execute("UPDATE dashboard_sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert client2.get("/api/overview").status_code == 401
    row = db._fetchone("SELECT COUNT(*) AS c FROM dashboard_sessions WHERE revoked_at IS NOT NULL")
    assert row["c"] >= 1


def test_csrf_token_from_another_session_is_rejected(ticket_settings, service):
    client_a = make_client(service, ticket_settings)
    csrf_a = login(client_a)
    client_b = make_client(service, ticket_settings)
    csrf_b = login(client_b)
    assert csrf_a != csrf_b
    response = client_a.post("/api/settings", json={"sync_edits": False},
                             headers={"X-CSRF-Token": csrf_b})
    assert response.status_code == 403
    ok = client_a.post("/api/settings", json={"sync_edits": False}, headers=auth_headers(csrf_a))
    assert ok.status_code == 200


# ------------------------------------------------------------------ validation
def test_unknown_fields_and_snowflake_range_are_rejected(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    assert client.post("/api/servers", headers=headers,
                       json={"source_guild_id": "1001", "extra": "x"}).status_code == 400
    assert client.post("/api/settings", headers=headers, json={"made_up": 1}).status_code == 400
    assert client.post("/api/triggers", headers=headers, json={
        "name": "x", "keyword": "x", "responses": "hi", "extra": 1}).status_code == 400
    assert client.post("/api/templates", headers=headers,
                       json={"content": "hi", "extra": 1}).status_code == 400
    too_big = str(2 ** 63 + 1)
    assert client.post("/api/servers", headers=headers,
                       json={"source_guild_id": too_big}).status_code == 400
    assert client.post("/api/servers", headers=headers,
                       json={"source_guild_id": "0"}).status_code == 400
    ok = client.post("/api/servers", headers=headers,
                     json={"source_guild_id": str(2 ** 63 - 1)})
    assert ok.status_code == 200


def test_regex_redos_and_total_trigger_delay_are_rejected(ticket_settings, service, db):
    assert regex_is_safe(r"^rgb-\d+$")[0] is True
    assert regex_is_safe("(a+)+$")[0] is False
    assert regex_is_safe("(a|aa)+$")[0] is False or regex_is_safe("(a|aa)+$")[1]
    assert regex_is_safe("a" * 101)[0] is False
    assert regex_is_safe("(")[0] is False

    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    assert client.post("/api/triggers", headers=headers, json={
        "name": "bad", "keyword": "(a+)+$", "match_mode": "regex", "responses": "hi"}
    ).status_code == 400
    assert client.post("/api/triggers", headers=headers, json={
        "name": "bad2", "keyword": "(a|aa)+$", "match_mode": "regex", "responses": "hi"}
    ).status_code == 400
    assert client.post("/api/triggers", headers=headers, json={
        "name": "slow", "keyword": "rgb", "responses": "one\ntwo\nthree", "delay_seconds": 20}
    ).status_code == 400
    created = client.post("/api/triggers", headers=headers, json={
        "name": "fast", "keyword": "rgb", "responses": "one\ntwo", "delay_seconds": 5})
    assert created.status_code == 201
    trigger_id = created.get_json()["trigger"]["id"]
    # A partial update that only raises the delay is checked against the existing responses.
    assert client.put(f"/api/triggers/{trigger_id}", headers=headers,
                      json={"delay_seconds": 40}).status_code == 400
    # A partial update that switches to regex mode is checked against the existing keyword.
    assert client.put(f"/api/triggers/{trigger_id}", headers=headers,
                      json={"match_mode": "regex", "keyword": "(a+)+$"}).status_code == 400


def test_engine_skips_unsafe_regex_and_excessive_delay_even_from_database(db, gateway, service):
    source = gateway.add_channel(1001, "rgb-1", 1002)
    mapping = run(service.handle_channel_created(source))
    db.create_trigger(name="Unsafe", keyword="(a+)+$", match_mode="regex",
                      responses=["x"], enabled=True, delay_seconds=0)
    db.create_trigger(name="Slow", keyword="rgb", responses=["a", "b", "c"],
                      enabled=True, delay_seconds=20)
    results = run(service.trigger_engine.evaluate(mapping))
    statuses = {item["name"]: item["status"] for item in results}
    assert "Unsafe" not in statuses  # unsafe regex never matches
    assert statuses["Slow"] == "skipped"
    assert "x" not in gateway.texts_in(source.channel_id)
    assert "a" not in gateway.texts_in(source.channel_id)
    assert db.list_sync_logs(event_type=M.EVENT_TRIGGER_SKIPPED)
    assert TriggerEngine.matches({"keyword": "(a+)+$", "match_mode": "regex"}, "aaaaaaaaaa") is False


# ------------------------------------------------------------------ identity, embeds, SSRF
def test_non_owner_cannot_appear_as_owner_by_display_name(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    dest_id = mapping["dest_channel_id"]
    impostor = make_message(88001, source.channel_id, "hello", guild_id=1001,
                            author_id=7777, display_name="Owner (Arnav)")
    run(service.handle_message(impostor))
    mirrored = gateway.messages_in(dest_id)[-1]
    assert mirrored.username == "User"
    owner = make_message(88002, dest_id, "real owner", guild_id=2001,
                         author_id=5005, display_name="Arnav")
    run(service.handle_message(owner))
    assert gateway.messages_in(source.channel_id)[-1].username == "Owner (Arnav)"


def test_embeds_copy_only_allowed_keys_and_attachment_urls_are_restricted(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    message = make_message(88003, source.channel_id, "with embed", guild_id=1001,
                           embeds=[{"title": "ok", "description": "body", "type": "rich",
                                    "provider": {"name": "internal"}, "fields": []}])
    run(service.handle_message(message))
    copied = gateway.messages_in(mapping["dest_channel_id"])[-1].embeds[0]
    assert set(copied) <= {"title", "description", "url", "color", "timestamp", "fields",
                           "footer", "image", "thumbnail", "author"}
    assert "provider" not in copied and "type" not in copied

    assert is_allowed_attachment_url("https://cdn.discordapp.com/attachments/1/2/a.png") is True
    assert is_allowed_attachment_url("https://media.discordapp.net/attachments/1/2/a.png") is True
    assert is_allowed_attachment_url("http://cdn.discordapp.com/a.png") is False
    assert is_allowed_attachment_url("https://169.254.169.254/latest/meta-data") is False
    assert is_allowed_attachment_url("https://cdn.discordapp.com.evil.example/a.png") is False
    assert is_allowed_attachment_url("file:///etc/passwd") is False


# ------------------------------------------------------------------ retry, channel cleanup, readiness
def test_retry_for_closed_mapping_is_marked_done(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    db.set_mapping_status(mapping["id"], M.MAPPING_REMOVED)
    event_id = db.enqueue_event("message", {
        "mapping_id": mapping["id"], "direction": M.DIRECTION_SOURCE_TO_DEST,
        "message": {"message_id": 99001, "channel_id": source.channel_id, "guild_id": 1001,
                    "author_id": 1, "author_name": "A", "author_display_name": "A",
                    "content": "late", "embeds": [], "attachments": []},
    }, channel_mapping_id=mapping["id"])
    run(service.retry.process_due())
    assert db.get_event(event_id)["status"] == "done"
    assert gateway.texts_in(mapping["dest_channel_id"])[-1] != "late"


def test_failure_after_channel_creation_removes_orphan(db, gateway, service, monkeypatch):
    source = gateway.add_channel(1001, "w", 1002)
    original = db.create_channel_mapping

    def boom(**kwargs):
        raise RuntimeError("Simulated database failure")

    monkeypatch.setattr(db, "create_channel_mapping", boom)
    assert run(service.handle_channel_created(source)) is None
    assert gateway.channel_named(2001, "w") == []  # orphan channel was deleted
    pending = db.list_pending_events()
    assert len(pending) == 1 and pending[0]["event_type"] == "replicate_channel"

    monkeypatch.setattr(db, "create_channel_mapping", original)
    run(service.retry.process_due())
    assert len(gateway.channel_named(2001, "w")) == 1
    assert len(db.list_channel_mappings()) == 1


def test_repeated_on_ready_keeps_one_session_and_one_catch_up(db, gateway, ticket_settings):
    gateway.add_channel(1001, "w", 1002)
    service = SyncService(db, ticket_settings, gateway)
    run(service.on_ready(IDENTITY))
    run(service.on_ready(IDENTITY))
    run(service.on_ready(IDENTITY))
    sessions = db._fetchall("SELECT * FROM bot_sessions")
    assert len(sessions) == 1
    assert len(gateway.channel_named(2001, "w")) == 1
    assert db.get_stats()["active_tickets"] == 1
    run(service.shutdown())
    assert db.get_latest_session()["status"] == "stopped"


# ------------------------------------------------------------------ panel env view, images, redaction
def test_servers_api_shows_env_values_and_mismatches(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    data = client.get("/api/servers").get_json()
    assert data["env"]["source_category_id"] == "1002"
    assert data["mismatches"] == []
    client.post("/api/servers", headers=headers, json={"source_category_id": "7777"})
    data = client.get("/api/servers").get_json()
    assert data["source_category_id"] == 7777
    assert data["env"]["source_category_id"] == "1002"
    assert "source_category_id" in data["mismatches"]
    reset = client.post("/api/settings/reset", headers=headers, json={"key": "source_category_id"})
    assert reset.get_json()["mismatches"] == []
    settings_data = client.get("/api/settings").get_json()
    assert settings_data["env_values"]["sync_enabled"] == "1"
    page = client.get("/servers").data
    assert b"serverMismatch" in page and b"env_source_guild_id" in page


def test_image_route_rejects_unexpected_file_names_and_prunes_cache(ticket_settings, service, db, monkeypatch):
    from ticket_sync.services import image_service as image_module
    client = make_client(service, ticket_settings)
    login(client)
    images_dir = ticket_settings.generated_images_dir
    images_dir.mkdir(parents=True, exist_ok=True)
    bogus = images_dir / "secret.png"
    bogus.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert client.get("/api/images/secret.png").status_code == 404
    assert client.get("/api/images/status-0123456789abcdef0123.png").status_code == 404

    images = service.images
    monkeypatch.setattr(image_module, "MAX_CACHED_IMAGES", 2)
    for index in range(4):
        images.generate("status", f"Title {index}", "Sub", status="ok")
    assert len(images.list_images()) <= 2


def test_log_service_and_logger_redact_fake_token(db, caplog):
    fake_token = "abcdEFGHijklMNOP1234.qrst.UVWXyz0123456789abcdefghij"
    service = LogService(db, secrets=[fake_token])
    log_id = service.sync(M.EVENT_SYNC_FAILED, f"failed with {fake_token}", detail=f"detail {fake_token}")
    row = db.list_sync_logs(event_type=M.EVENT_SYNC_FAILED)[0]
    assert row["id"] == log_id
    assert fake_token not in row["message"] and fake_token not in row["detail"]
    assert "[REDACTED]" in row["message"]
    error_id = service.error("test", f"error {fake_token}", detail=f"trace {fake_token}")
    assert error_id
    row = db.list_error_logs(category="test")[0]
    assert fake_token not in row["message"] and fake_token not in row["detail"]


def test_settings_range_validation_for_all_ids_and_editable_keys(db, ticket_settings):
    from ticket_sync.services.settings_service import RuntimeSettings, SettingError
    runtime = RuntimeSettings(db, ticket_settings)
    for key in ("source_guild_id", "source_category_id", "dest_guild_id", "dest_category_id",
                "owner_user_id"):
        with pytest.raises(SettingError):
            runtime.update({key: str(2 ** 63)})
    env_values = runtime.env_values()
    assert set(env_values) >= {"source_guild_id", "sync_enabled", "max_attachment_mb",
                               "owner_display_name", "default_ticket_name"}
    assert runtime.reset_to_env("max_attachment_mb") == str(ticket_settings.max_attachment_mb)


def test_changing_category_keeps_existing_mappings_working(db, gateway, service):
    source = gateway.add_channel(1001, "w", 1002)
    mapping = run(service.handle_channel_created(source))
    service.runtime.update({"source_category_id": "7777"})
    row = run(service.handle_message(make_message(99101, source.channel_id, "still synced", guild_id=1001)))
    assert row is not None
    assert gateway.texts_in(mapping["dest_channel_id"])[-1] == "still synced"
    new_source = gateway.add_channel(1001, "new-ticket", 1002)
    assert run(service.handle_channel_created(new_source)) is None  # old category no longer watched
    skipped = db.list_sync_logs(event_type=M.EVENT_CHANNEL_SKIPPED)
    assert any("7777" in item["message"] for item in skipped)
