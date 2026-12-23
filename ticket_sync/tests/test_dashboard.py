"""Admin Panel: authentication, CSRF, pages, API CRUD, secrets, live stream, images."""
from __future__ import annotations

import asyncio
import json

import pytest

from ticket_sync.dashboard import auth as auth_module
from ticket_sync.dashboard.app import create_app
from ticket_sync.database import models as M
from ticket_sync.database.models import seed_from_settings
from ticket_sync.services.sync_service import SyncService
from ticket_sync.tests.fakes import make_message

TEST_TOKEN = "test-bot-token-abcdefghijklmnop.qrst.uvwxyzabcdefghijklmnop"
TEST_PASSWORD = "panel-secret-pw-123"


@pytest.fixture(autouse=True)
def clear_throttle():
    auth_module._throttle._entries.clear()
    yield
    auth_module._throttle._entries.clear()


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


def auth_headers(csrf):
    return {"X-CSRF-Token": csrf}


def replicate(service, gateway, name="w"):
    source = gateway.add_channel(1001, name, 1002)
    mapping = run(service.handle_channel_created(source))
    return source, gateway.channels[mapping["dest_channel_id"]], mapping


def test_pages_and_api_require_login(ticket_settings, service):
    client = make_client(service, ticket_settings)
    response = client.get("/")
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    assert client.get("/api/overview").status_code == 401
    assert client.post("/api/settings", json={}).status_code == 401
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert b"Owner sign in" in login_page.data


def test_login_rejects_wrong_password_and_accepts_correct(ticket_settings, service):
    client = make_client(service, ticket_settings)
    bad = client.post("/login", data={"password": "wrong-password"})
    assert bad.status_code == 200
    assert b"Wrong password" in bad.data
    assert client.get("/api/overview").status_code == 401

    good = client.post("/login", data={"password": TEST_PASSWORD, "next": "/tickets"})
    assert good.status_code == 302 and good.headers["Location"].endswith("/tickets")
    assert client.get("/api/overview").status_code == 200
    # Logout clears the session
    client.get("/logout")
    assert client.get("/api/overview").status_code == 401


def test_login_is_locked_without_configured_password(ticket_settings, service):
    import dataclasses
    settings = dataclasses.replace(ticket_settings, dashboard_password="")
    client = make_client(service, settings)
    response = client.post("/login", data={"password": "anything"})
    assert response.status_code == 200
    assert b"locked" in response.data.lower()
    assert client.get("/api/overview").status_code == 401


def test_logout_returns_to_login(ticket_settings, service):
    client = make_client(service, ticket_settings)
    login(client)
    response = client.post("/logout", headers={})
    assert response.status_code == 302
    assert client.get("/").status_code == 302


def test_all_sections_render(ticket_settings, service):
    client = make_client(service, ticket_settings)
    login(client)
    expected = {
        "/": b"Live overview graphic",
        "/authentication": b"Required permissions",
        "/servers": b"Source server",
        "/tickets": b"Mapped tickets",
        "/live": b"Real-time messages",
        "/triggers": b"Keyword triggers",
        "/templates": b"Initial sequence",
        "/logs": b"Synchronization log",
        "/errors": b"Error log",
        "/settings": b"Synchronization behaviour",
    }
    for path, needle in expected.items():
        response = client.get(path)
        assert response.status_code == 200, path
        assert needle in response.data, path
        # Navigation shows all ten sections on every page
        assert b"Ticket Management" in response.data and b"Advanced Settings" in response.data


def test_dashboard_is_responsive_and_dark_themed(ticket_settings, service):
    client = make_client(service, ticket_settings)
    login(client)
    html = client.get("/").data.decode()
    assert 'name="viewport"' in html
    assert 'id="menuBtn"' in html
    css = client.get("/static/css/dashboard.css").data.decode()
    assert "@media (max-width: 960px)" in css and "@media (max-width: 640px)" in css
    assert "--navy-950" in css and "--red: #e63946" in css
    js = client.get("/static/js/dashboard.js")
    assert js.status_code == 200
    assert b"EventSource" in js.data


def test_csrf_required_for_writes(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    assert client.post("/api/settings", json={"sync_edits": False}).status_code == 403
    assert client.post("/api/settings", json={"sync_edits": False},
                       headers={"X-CSRF-Token": "wrong"}).status_code == 403
    ok = client.post("/api/settings", json={"sync_edits": False}, headers=auth_headers(csrf))
    assert ok.status_code == 200
    assert ok.get_json()["settings"]["sync_edits"] is False


def test_overview_api_and_no_secret_leaks(ticket_settings, service, gateway):
    source, dest, mapping = replicate(service, gateway)
    run(service.handle_message(make_message(61001, source.channel_id, "visible text", guild_id=1001)))
    run(service.check_guilds())
    client = make_client(service, ticket_settings)
    csrf = login(client)

    response = client.get("/api/overview")
    assert response.status_code == 200
    data = response.get_json()
    for key in ("active_tickets", "total_replicated", "synchronized_messages", "active_triggers",
                "failed_syncs", "duplicates_prevented", "last_activity", "last_successful_sync_at"):
        assert key in data["stats"]
    assert data["stats"]["active_tickets"] == 1
    assert data["stats"]["synchronized_messages"] >= 3
    assert data["bot"]["connected"] is False
    assert data["source"]["guild_name"] == "Source Server"
    assert data["destination"]["guild_name"] == "Destination Server"
    assert data["stats_image"].startswith("/api/images/stats-")
    assert data["recent_logs"]

    # Secrets must never appear in any API response
    for path in ("/api/overview", "/api/auth/status", "/api/servers", "/api/settings",
                 "/api/tickets", "/api/triggers", "/api/templates", "/api/logs", "/api/errors",
                 "/api/live/messages"):
        body = client.get(path).data.decode()
        assert TEST_TOKEN not in body, path
        assert TEST_PASSWORD not in body, path
        assert "bot_token" not in body or '"bot_token_configured"' in body, path

    image = client.get(data["stats_image"])
    assert image.status_code == 200
    assert image.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get("/api/images/does-not-exist.png").status_code == 404
    assert client.get("/api/images/..%2F..%2Fetc%2Fpasswd").status_code == 404


def test_auth_status_reports_connection_and_permissions(ticket_settings, service, gateway):
    from ticket_sync.bot.gateway import BotIdentity
    service.connected = True
    service.bot_identity = BotIdentity(999, "TicketSyncBot", None)
    service.session_id = 1
    gateway.missing_permissions = {"manage_webhooks"}
    client = make_client(service, ticket_settings)
    login(client)
    data = client.get("/api/auth/status").get_json()
    assert data["bot"]["connected"] is True
    assert data["bot"]["username"] == "TicketSyncBot"
    assert data["bot"]["user_id"] == 999
    assert data["bot"]["dashboard_only"] is False
    assert data["source"]["connected"] is True
    assert data["destination"]["connected"] is True
    assert len(data["source"]["permissions"]) == 9
    assert "Manage Webhooks" in data["source"]["missing_permissions"]
    assert "View Channels" in [p["label"] for p in data["source"]["permissions"]]
    assert data["status_image"].startswith("/api/images/status-")

    recheck = client.post("/api/auth/recheck", json={}, headers=auth_headers(login(client)))
    assert recheck.status_code == 200 and recheck.get_json()["bot"]["username"] == "TicketSyncBot"


def test_auth_status_when_source_guild_missing(ticket_settings, service, gateway):
    gateway.fail_guilds.add(1001)
    client = make_client(service, ticket_settings)
    login(client)
    data = client.get("/api/auth/status").get_json()
    assert data["source"]["connected"] is False
    assert data["destination"]["connected"] is True
    assert all(not p["ok"] for p in data["source"]["permissions"])


def test_ticket_management_endpoints(ticket_settings, service, gateway, db):
    source, dest, mapping = replicate(service, gateway)
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    mid = mapping["id"]

    listing = client.get("/api/tickets").get_json()["tickets"]
    assert len(listing) == 1 and listing[0]["source_channel_name"] == "w"
    assert client.get("/api/tickets?search=w").get_json()["tickets"]
    assert client.get("/api/tickets?search=nothing").get_json()["tickets"] == []
    assert client.get("/api/tickets?status=active").get_json()["tickets"]
    assert client.get("/api/tickets?status=bogus").status_code == 400

    paused = client.post(f"/api/tickets/{mid}/pause", json={}, headers=headers)
    assert paused.status_code == 200 and paused.get_json()["ticket"]["status"] == "paused"
    assert client.post(f"/api/tickets/{mid}/pause", json={}, headers=headers).status_code == 400
    resumed = client.post(f"/api/tickets/{mid}/resume", json={}, headers=headers)
    assert resumed.status_code == 200 and resumed.get_json()["ticket"]["status"] == "active"

    detail = client.get(f"/api/tickets/{mid}").get_json()
    assert detail["ticket"]["id"] == mid
    assert detail["logs"] and detail["messages"]
    assert client.get("/api/tickets/99999").status_code == 404

    reply = client.post(f"/api/tickets/{mid}/reply", json={"content": "Hello from the panel"},
                        headers=headers)
    assert reply.status_code == 200
    assert gateway.messages_in(source.channel_id)[-1].username == "Owner (Arnav)"
    assert gateway.messages_in(source.channel_id)[-1].content == "Hello from the panel"
    assert reply.get_json()["message"]["event_type"] == "panel_reply"
    empty = client.post(f"/api/tickets/{mid}/reply", json={"content": "  "}, headers=headers)
    assert empty.status_code == 400

    db.enqueue_event("message", {"dummy": True}, channel_mapping_id=mid)
    retry = client.post(f"/api/tickets/{mid}/retry", json={}, headers=headers)
    assert retry.status_code == 200 and retry.get_json()["queued"] == 1
    assert client.post("/api/tickets/99999/retry", json={}, headers=headers).status_code == 404

    removed = client.post(f"/api/tickets/{mid}/remove", json={}, headers=headers)
    assert removed.status_code == 200 and removed.get_json()["ticket"]["status"] == "removed"
    assert db.get_channel_mapping(mid)["status"] == M.MAPPING_REMOVED
    # A removed mapping is not recreated by catch-up
    assert run(service.channel_manager.catch_up()) == 0
    assert len(gateway.channel_named(2001, "w")) == 1


def test_trigger_api_crud_and_validation(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)

    listing = client.get("/api/triggers").get_json()
    assert len(listing["triggers"]) == 1  # seeded rgb trigger

    created = client.post("/api/triggers", headers=headers, json={
        "name": "VIP", "keyword": "vip", "match_mode": "starts_with", "case_sensitive": True,
        "responses": "Welcome VIP\nPlease wait", "delay_seconds": 1.5, "priority": 5,
        "execution_limit": 2, "target": "source", "enabled": True,
    })
    assert created.status_code == 201
    trigger = created.get_json()["trigger"]
    assert trigger["responses"] == ["Welcome VIP", "Please wait"]
    assert trigger["case_sensitive"] is True and trigger["execution_limit"] == 2

    for bad in (
        {"name": "", "keyword": "x", "responses": "hi"},
        {"name": "x", "keyword": "", "responses": "hi"},
        {"name": "x", "keyword": "x", "responses": ""},
        {"name": "x", "keyword": "x", "responses": "hi", "match_mode": "fuzzy"},
        {"name": "x", "keyword": "[", "responses": "hi", "match_mode": "regex"},
        {"name": "x", "keyword": "x", "responses": "hi", "target": "elsewhere"},
        {"name": "x", "keyword": "x", "responses": "hi", "execution_limit": 0},
        {"name": "x", "keyword": "x", "responses": "hi", "priority": 5000},
        {"name": "x", "keyword": "x", "responses": "hi", "delay_seconds": 999},
    ):
        assert client.post("/api/triggers", headers=headers, json=bad).status_code == 400, bad

    updated = client.put(f"/api/triggers/{trigger['id']}", headers=headers,
                         json={"responses": ["Only one"], "priority": 7})
    assert updated.status_code == 200
    assert updated.get_json()["trigger"]["responses"] == ["Only one"]
    assert updated.get_json()["trigger"]["priority"] == 7
    assert client.put("/api/triggers/99999", headers=headers, json={"name": "x"}).status_code == 404

    toggled = client.post(f"/api/triggers/{trigger['id']}/toggle", headers=headers, json={"enabled": False})
    assert toggled.get_json()["trigger"]["enabled"] is False
    deleted = client.delete(f"/api/triggers/{trigger['id']}", headers=headers)
    assert deleted.status_code == 200
    assert len(client.get("/api/triggers").get_json()["triggers"]) == 1


def test_template_api_crud_and_order(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    templates = client.get("/api/templates").get_json()["templates"]
    assert [t["content"] for t in templates] == ["Hii", "Hi"]

    created = client.post("/api/templates", headers=headers,
                          json={"content": "Welcome!", "delay_seconds": 1, "enabled": True})
    assert created.status_code == 201
    new_id = created.get_json()["template"]["id"]
    assert client.post("/api/templates", headers=headers, json={"content": "   "}).status_code == 400

    moved = client.post(f"/api/templates/{new_id}/move", headers=headers, json={"direction": "up"})
    assert moved.get_json()["moved"] is True
    assert [t["content"] for t in moved.get_json()["templates"]] == ["Hii", "Welcome!", "Hi"]
    assert client.post(f"/api/templates/{new_id}/move", headers=headers,
                       json={"direction": "sideways"}).status_code == 400

    toggled = client.post(f"/api/templates/{new_id}/toggle", headers=headers, json={})
    assert toggled.get_json()["template"]["enabled"] is False
    edited = client.put(f"/api/templates/{new_id}", headers=headers,
                        json={"content": "Welcome back", "delay_seconds": 0.5, "enabled": True})
    assert edited.get_json()["template"]["content"] == "Welcome back"
    assert edited.get_json()["template"]["delay_seconds"] == 0.5
    assert client.delete(f"/api/templates/{new_id}", headers=headers).status_code == 200
    assert [t["content"] for t in client.get("/api/templates").get_json()["templates"]] == ["Hii", "Hi"]
    assert client.delete("/api/templates/99999", headers=headers).status_code == 404


def test_settings_and_servers_api(ticket_settings, service):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)

    data = client.get("/api/settings").get_json()
    assert data["settings"]["owner_user_id"] == 5005
    assert data["settings"]["source_guild_id"] == 1001
    assert data["environment"]["bot_token_configured"] is True
    assert data["environment"]["dashboard_password_configured"] is True
    assert TEST_TOKEN not in json.dumps(data) and TEST_PASSWORD not in json.dumps(data)

    saved = client.post("/api/settings", headers=headers, json={
        "mirror_deletions": False, "retry_max_attempts": 4, "retry_base_delay": 2.5,
        "max_attachment_mb": 12,
    })
    assert saved.status_code == 200
    settings = saved.get_json()["settings"]
    assert settings["mirror_deletions"] is False
    assert settings["retry_max_attempts"] == 4
    assert settings["retry_base_delay"] == 2.5
    assert settings["max_attachment_mb"] == 12

    assert client.post("/api/settings", headers=headers, json={"retry_max_attempts": 0}).status_code == 400
    assert client.post("/api/settings", headers=headers, json={"max_attachment_mb": 500}).status_code == 400

    servers = client.get("/api/servers").get_json()
    assert servers["dest_guild_id"] == 2001 and servers["owner_display_name"] == "Owner (Arnav)"
    updated = client.post("/api/servers", headers=headers, json={
        "owner_display_name": "Owner (Arnav Test)", "default_ticket_name": "w",
        "owner_user_id": "5005",
    })
    assert updated.status_code == 200
    assert updated.get_json()["owner_display_name"] == "Owner (Arnav Test)"
    assert service.runtime.owner_display_name == "Owner (Arnav Test)"
    assert client.post("/api/servers", headers=headers, json={"source_guild_id": "abc"}).status_code == 400


def test_logs_and_errors_api(ticket_settings, service, db):
    db.log_sync(M.EVENT_DUPLICATE_PREVENTED, "blocked copy")
    db.log_sync(M.EVENT_MESSAGE_SYNCHRONIZED, "message synced")
    error_id = db.log_error("message_sync", "boom", "trace")
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)

    logs = client.get("/api/logs").get_json()
    assert len(logs["logs"]) == 2
    assert "duplicate_prevented" in logs["event_types"]
    filtered = client.get("/api/logs?event_type=duplicate_prevented").get_json()["logs"]
    assert len(filtered) == 1 and filtered[0]["message"] == "blocked copy"
    assert client.get("/api/logs?search=boom").get_json()["logs"] == []
    assert client.get("/api/logs?limit=abc").status_code == 400

    errors = client.get("/api/errors?resolved=0").get_json()
    assert errors["unresolved"] == 1 and errors["errors"][0]["message"] == "boom"
    assert client.post(f"/api/errors/{error_id}/resolve", headers=headers, json={}).status_code == 200
    assert client.get("/api/errors?resolved=0").get_json()["errors"] == []
    assert client.post("/api/errors/99999/resolve", headers=headers, json={}).status_code == 404
    db.log_error("retry", "second")
    resolved_all = client.post("/api/errors/resolve-all", headers=headers, json={})
    assert resolved_all.get_json()["resolved"] == 1


def test_trigger_editing_is_owner_only(ticket_settings, service, db):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    seeded = db.list_triggers()[0]

    # The logged-in owner (OWNER_USER_ID) can create and edit triggers.
    created = client.post("/api/triggers", headers=headers, json={
        "name": "Owner rule", "keyword": "vip", "responses": "Hello"})
    assert created.status_code == 201
    trigger = created.get_json()["trigger"]
    assert trigger["created_by"] == service.runtime.owner_user_id
    assert client.put(f"/api/triggers/{trigger['id']}", headers=headers,
                      json={"responses": "Updated"}).status_code == 200

    # When the configured owner ID changes, the old session is no longer the owner.
    service.runtime.update({"owner_user_id": "6006"})
    denied = client.post("/api/triggers", headers=headers, json={
        "name": "Not allowed", "keyword": "x", "responses": "Hi"})
    assert denied.status_code == 403
    assert "owner" in denied.get_json()["error"].lower()
    assert client.put(f"/api/triggers/{trigger['id']}", headers=headers,
                      json={"responses": "Hacked"}).status_code == 403
    assert client.post(f"/api/triggers/{trigger['id']}/toggle", headers=headers,
                       json={"enabled": False}).status_code == 403
    assert client.delete(f"/api/triggers/{trigger['id']}", headers=headers).status_code == 403
    assert client.post(f"/api/triggers/{seeded['id']}/toggle", headers=headers,
                       json={"enabled": True}).status_code == 403
    # Nothing changed in the database.
    assert db.get_trigger(trigger["id"])["responses"] == ["Updated"]
    assert db.get_trigger(seeded["id"])["enabled"] is False


def test_panel_buttons_and_reset_retry_endpoints(ticket_settings, service, gateway, db):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    for path, needle in (("/authentication", b"Check permissions"),
                         ("/errors", b"Retry failed events"),
                         ("/settings", b"Reset to .env"),
                         ("/servers", b"Reset to .env value"),
                         ("/logs", b'id="logLevel"')):
        page = client.get(path)
        assert page.status_code == 200 and needle in page.data, path

    # Reset one setting to its .env value.
    assert client.post("/api/settings", headers=headers,
                       json={"sync_edits": False, "retry_max_attempts": 9}).status_code == 200
    reset = client.post("/api/settings/reset", headers=headers, json={"key": "sync_edits"})
    assert reset.status_code == 200
    assert reset.get_json()["value"] == "1"
    assert reset.get_json()["settings"]["sync_edits"] is True
    assert service.runtime.sync_edits is True
    assert client.post("/api/settings/reset", headers=headers, json={"key": "nope"}).status_code == 400

    assert client.post("/api/servers", headers=headers,
                       json={"source_category_id": "7777"}).status_code == 200
    reset_server = client.post("/api/settings/reset", headers=headers,
                               json={"key": "source_category_id"})
    assert reset_server.status_code == 200
    assert reset_server.get_json()["source_category_id"] == 1002
    assert reset_server.get_json()["source"]["category_id"] == 1002

    # Retry failed events re-queues dead and pending events.
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    event_id = db.enqueue_event("message", {"x": 1}, channel_mapping_id=mapping["id"])
    db.mark_event_dead(event_id, 3, "gave up")
    retried = client.post("/api/retry-failed", headers=headers, json={})
    assert retried.status_code == 200 and retried.get_json()["queued"] == 1
    assert db.get_event(event_id)["status"] == "pending"


def test_logs_level_filter_api(ticket_settings, service, db):
    db.log_sync(M.EVENT_SYNC_FAILED, "failed sync", level="error")
    db.log_sync(M.EVENT_CHANNEL_SKIPPED, "skipped channel", level="warning")
    db.log_sync(M.EVENT_TICKET_DETECTED, "ticket seen", level="info")
    client = make_client(service, ticket_settings)
    login(client)
    data = client.get("/api/logs?level=warning").get_json()
    assert data["levels"] == ["info", "warning", "error"]
    assert len(data["logs"]) == 1 and data["logs"][0]["message"] == "skipped channel"
    assert len(client.get("/api/logs?level=error").get_json()["logs"]) == 1
    assert len(client.get("/api/logs").get_json()["logs"]) == 3
    assert client.get("/api/logs?level=loud").status_code == 400


def test_send_test_ticket_creates_verifies_and_cleans_up(ticket_settings, service, gateway, db):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    assert b"Send test ticket" in client.get("/").data

    response = client.post("/api/test-ticket", headers=headers, json={})
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert data["name"].startswith("test-ticket-")
    assert "rgb" not in data["name"]
    # The source and destination channels are both deleted after verification.
    assert data["source_channel_id"] not in gateway.channels
    assert data["dest_channel_id"] not in gateway.channels
    mapping = db.get_channel_mapping(data["mapping_id"])
    assert mapping["status"] == M.MAPPING_DELETED_SOURCE
    assert data["messages"] >= 3  # initial messages + ticket embed
    assert data["cleaned_up"] is True
    # The replication really ran and was verified; the rgb trigger did not fire.
    assert db.list_sync_logs(event_type=M.EVENT_CHANNEL_REPLICATED)
    assert any("verified" in row["message"]
               for row in db.list_sync_logs(event_type=M.EVENT_TICKET_SETUP))
    assert db.list_sync_logs(event_type=M.EVENT_TRIGGER_EXECUTED) == []
    assert db.list_channel_mappings(status="active") == []


def test_send_test_ticket_cleans_up_when_replication_fails(ticket_settings, service, gateway, db):
    client = make_client(service, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    before = set(gateway.channels)
    gateway.fail_create_channels = True  # destination channel creation fails
    response = client.post("/api/test-ticket", headers=headers, json={})
    assert response.status_code == 400
    assert "failed verification" in response.get_json()["error"]
    # The source test channel was deleted and no test channel remains anywhere.
    assert set(gateway.channels) == before
    assert not [c for c in gateway.channels.values() if c.name.startswith("test-ticket-")]
    assert db.list_channel_mappings() == []
    assert db.list_sync_logs(event_type=M.EVENT_SYNC_FAILED)


def test_send_test_ticket_rejects_bad_name_and_dashboard_only(ticket_settings, service, db):
    dashboard_only = SyncService(db, ticket_settings, gateway=None)
    client = make_client(dashboard_only, ticket_settings)
    csrf = login(client)
    headers = auth_headers(csrf)
    response = client.post("/api/test-ticket", headers=headers, json={})
    assert response.status_code == 400
    assert "not running" in response.get_json()["error"].lower()

    client2 = make_client(service, ticket_settings)
    csrf2 = login(client2)
    rgb = client2.post("/api/test-ticket", headers=auth_headers(csrf2), json={"name": "rgb-test"})
    assert rgb.status_code == 400
    assert "rgb" in rgb.get_json()["error"].lower()
    assert client2.post("/api/test-ticket", json={}).status_code in (401, 403)


def test_live_messages_api_and_sse_stream(ticket_settings, service, gateway):
    source, dest, mapping = replicate(service, gateway)
    run(service.handle_message(make_message(62001, source.channel_id, "live text", guild_id=1001)))
    client = make_client(service, ticket_settings)
    login(client)

    data = client.get("/api/live/messages").get_json()
    assert data["messages"] and data["messages"][0]["content_preview"] == "live text"
    assert data["messages"][0]["ticket_name"] == "w"
    last_id = data["messages"][0]["id"]
    assert client.get(f"/api/live/messages?after_id={last_id}").get_json()["messages"] == []

    stream = client.get("/api/live/stream", buffered=False)
    assert stream.status_code == 200
    assert stream.mimetype == "text/event-stream"
    first = next(stream.response)
    assert b"event: ready" in first
    stream.close()


def test_dashboard_only_mode_blocks_owner_reply(ticket_settings, db, gateway):
    dashboard_only = SyncService(db, ticket_settings, gateway=None)
    client = make_client(dashboard_only, ticket_settings)
    csrf = login(client)
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    response = client.post(f"/api/tickets/{mapping['id']}/reply", json={"content": "hi"},
                           headers=auth_headers(csrf))
    assert response.status_code == 400
    assert "not connected" in response.get_json()["error"].lower()
    status = client.get("/api/auth/status").get_json()
    assert status["bot"]["dashboard_only"] is True
    assert status["bot"]["connected"] is False
