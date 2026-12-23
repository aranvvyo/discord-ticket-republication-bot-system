"""Configuration, schema, persistence and settings tests."""
from __future__ import annotations

import sqlite3

import pytest

from ticket_sync.config.settings import (
    DEFAULTS, TicketSettingsError, load_ticket_settings,
)
from ticket_sync.database import TicketDatabase, models as M
from ticket_sync.database.models import seed_from_settings
from ticket_sync.services.settings_service import RuntimeSettings, SettingError

REQUIRED_TABLES = {
    "settings", "guild_config", "channel_mappings", "message_mappings", "trigger_rules",
    "trigger_executions", "synchronization_logs", "error_logs", "message_templates",
    "bot_sessions", "pending_events",
}


def test_settings_defaults_match_brief():
    settings = load_ticket_settings({}, load_env_file=False)
    assert settings.source_guild_id == 1570423192294522930
    assert settings.source_category_id == 1570424592655188079
    assert settings.dest_guild_id == 1576631655337037886
    assert settings.dest_category_id == 1576631656171835475
    assert settings.owner_user_id == 1366824047534542910
    assert settings.owner_display_name == "Owner (Arnav)"
    assert settings.default_ticket_name == "w"
    assert settings.bot_token == ""
    assert settings.database_path.name == "ticket_sync.sqlite3"
    assert settings.dashboard_port == 3000


def test_settings_env_overrides_and_token_is_hidden():
    token = "super-secret-token-1234567890.abcdef.ghijklmnopqrstuvwxyz123456"
    settings = load_ticket_settings({
        "TICKET_SYNC_BOT_TOKEN": token, "SOURCE_GUILD_ID": "1", "SOURCE_CATEGORY_ID": "2",
        "DESTINATION_GUILD_ID": "3", "DESTINATION_CATEGORY_ID": "4", "OWNER_USER_ID": "5",
        "DASHBOARD_PASSWORD": "pw-value", "DASHBOARD_PORT": "3210",
        "RETRY_MAX_ATTEMPTS": "7", "RETRY_BASE_DELAY": "2.5",
    }, load_env_file=False)
    assert settings.bot_token == token
    assert (settings.source_guild_id, settings.source_category_id) == (1, 2)
    assert (settings.dest_guild_id, settings.dest_category_id) == (3, 4)
    assert settings.owner_user_id == 5
    assert settings.dashboard_password == "pw-value"
    assert settings.dashboard_port == 3210
    assert settings.retry_max_attempts == 7
    assert settings.retry_base_delay == 2.5
    assert token not in repr(settings)
    assert "pw-value" not in repr(settings)


def test_settings_reject_bad_values():
    with pytest.raises(TicketSettingsError):
        load_ticket_settings({"SOURCE_GUILD_ID": "abc"}, load_env_file=False)
    with pytest.raises(TicketSettingsError):
        load_ticket_settings({"DASHBOARD_PORT": "0"}, load_env_file=False)
    with pytest.raises(TicketSettingsError):
        load_ticket_settings({"RETRY_BASE_DELAY": "nope"}, load_env_file=False)


def test_schema_creates_all_tables_and_version(db):
    rows = db._fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    names = {row["name"] for row in rows}
    assert REQUIRED_TABLES <= names
    assert db._fetchone("PRAGMA user_version")["user_version"] >= 1
    mode = db._fetchone("PRAGMA journal_mode")["journal_mode"]
    assert mode.lower() == "wal"


def test_seed_is_idempotent(db, ticket_settings):
    assert db.get_setting("source_guild_id") == str(ticket_settings.source_guild_id)
    assert db.get_setting("owner_user_id") == str(ticket_settings.owner_user_id)
    assert db.get_setting("default_ticket_name") == "w"
    templates = db.list_templates()
    assert [t["content"] for t in templates] == ["Hii", "Hi"]
    assert all(t["enabled"] for t in templates)
    triggers = db.list_triggers()
    assert len(triggers) == 1
    assert triggers[0]["keyword"] == "rgb"
    assert triggers[0]["responses"] == ["Hii", "Hi"]
    assert triggers[0]["enabled"] is False  # seeded off to avoid double greeting

    db.close()
    again = TicketDatabase(ticket_settings.database_path)
    again.open(seed_from_settings(ticket_settings))
    assert len(again.list_templates()) == 2
    assert len(again.list_triggers()) == 1
    again.close()


def test_channel_mapping_unique_constraints_and_persistence(db, ticket_settings):
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    assert mapping["status"] == M.MAPPING_ACTIVE
    with pytest.raises(sqlite3.IntegrityError):
        db.create_channel_mapping(
            source_guild_id=1001, source_channel_id=10, source_channel_name="w",
            dest_guild_id=2001, dest_channel_id=21, dest_channel_name="w",
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.create_channel_mapping(
            source_guild_id=1001, source_channel_id=11, source_channel_name="x",
            dest_guild_id=2001, dest_channel_id=20, dest_channel_name="x",
        )
    db.close()
    reopened = TicketDatabase(ticket_settings.database_path)
    reopened.open(seed_from_settings(ticket_settings))
    found = reopened.get_mapping_by_source(10)
    assert found["dest_channel_id"] == 20
    assert reopened.get_mapping_by_dest(20)["source_channel_name"] == "w"
    reopened.close()


def test_message_mapping_uniqueness_lookup_and_update(db):
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    row = db.create_message_mapping(
        channel_mapping_id=mapping["id"], source_message_id=100, dest_message_id=200,
        source_channel_id=10, dest_channel_id=20, direction=M.DIRECTION_SOURCE_TO_DEST,
        sender_id=7, sender_name="Alice", content_preview="hello",
    )
    assert row["status"] == M.MESSAGE_STATUS_SYNCED
    with pytest.raises(sqlite3.IntegrityError):
        db.create_message_mapping(
            channel_mapping_id=mapping["id"], source_message_id=100, dest_message_id=201,
            source_channel_id=10, dest_channel_id=20, direction=M.DIRECTION_SOURCE_TO_DEST,
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.create_message_mapping(
            channel_mapping_id=mapping["id"], source_message_id=101, dest_message_id=200,
            source_channel_id=10, dest_channel_id=20, direction=M.DIRECTION_SOURCE_TO_DEST,
        )
    assert db.get_message_by_source_id(100)["dest_message_id"] == 200
    assert db.get_message_by_dest_id(200)["source_message_id"] == 100
    updated = db.update_message_mapping(row["id"], content_preview="edited")
    assert updated["content_preview"] == "edited"
    db.mark_message_deleted(row["id"])
    assert db.get_message_mapping(row["id"])["status"] == M.MESSAGE_STATUS_DELETED
    with_ticket = db.get_message_with_ticket(row["id"])
    assert with_ticket["ticket_name"] == "w"
    recent = db.recent_messages_after(0)
    assert recent and recent[0]["id"] == row["id"]


def test_runtime_settings_update_and_validation(db, ticket_settings):
    runtime = RuntimeSettings(db, ticket_settings)
    assert runtime.owner_user_id == 5005
    assert runtime.sync_enabled is True
    changed = runtime.update({
        "owner_display_name": "  Owner   (Arnav) ", "owner_user_id": "5006",
        "sync_edits": False, "default_ticket_name": "w", "unknown_key": "ignored",
    })
    assert changed["owner_display_name"] == "Owner (Arnav)"
    assert runtime.owner_user_id == 5006
    assert runtime.sync_edits is False
    with pytest.raises(SettingError):
        runtime.update({"owner_user_id": "not-a-number"})
    with pytest.raises(SettingError):
        runtime.update({"owner_display_name": "   "})
    with pytest.raises(SettingError):
        runtime.update({"retry_max_attempts": "999"})
    assert runtime.owner_user_id == 5006  # invalid update left the value alone


def test_trigger_crud_and_validation(db):
    trigger = db.create_trigger(name="Test", keyword="vip", match_mode="starts_with",
                                case_sensitive=True, responses=["a", "b"], delay_seconds=1.5,
                                enabled=True, priority=5, execution_limit=2, target="source")
    assert trigger["responses"] == ["a", "b"]
    assert trigger["case_sensitive"] is True
    updated = db.update_trigger(trigger["id"], responses="x\ny\n", enabled=False)
    assert updated["responses"] == ["x", "y"]
    assert updated["enabled"] is False
    assert db.count_active_triggers() == 0  # seeded rgb trigger is disabled
    with pytest.raises(ValueError):
        db.create_trigger(name="bad", keyword="k", match_mode="fuzzy")
    with pytest.raises(ValueError):
        db.update_trigger(trigger["id"], target="somewhere")
    assert db.delete_trigger(trigger["id"]) is True
    assert db.get_trigger(trigger["id"]) is None


def test_template_crud_order_and_toggle(db):
    templates = db.list_templates()
    first, second = templates
    third = db.create_template("Third", delay_seconds=1)
    assert [t["content"] for t in db.list_templates()] == ["Hii", "Hi", "Third"]
    assert db.move_template(third["id"], "up") is True
    assert [t["content"] for t in db.list_templates()] == ["Hii", "Third", "Hi"]
    assert db.move_template(third["id"], "up") is True
    assert [t["content"] for t in db.list_templates()] == ["Third", "Hii", "Hi"]
    assert db.move_template(third["id"], "up") is False
    db.update_template(first["id"], enabled=False)
    assert [t["content"] for t in db.list_templates(enabled_only=True)] == ["Third", "Hi"]
    db.update_template(first["id"], content="Edited")
    assert db.get_template(first["id"])["content"] == "Edited"
    assert db.delete_template(second["id"]) is True
    assert [t["content"] for t in db.list_templates()] == ["Third", "Edited"]
    assert [t["position"] for t in db.list_templates()] == [1, 2]


def test_log_levels_are_stored_and_filterable(db):
    db.log_sync(M.EVENT_SYNC_FAILED, "failed sync", level="error")
    db.log_sync(M.EVENT_TICKET_DETECTED, "ticket seen", level="info")
    db.log_sync(M.EVENT_DUPLICATE_PREVENTED, "dup blocked", level="warning")
    from ticket_sync.services.log_service import LogService
    assert LogService.level_for(M.EVENT_SYNC_FAILED) == "error"
    assert LogService.level_for(M.EVENT_DUPLICATE_PREVENTED) == "warning"
    assert LogService.level_for(M.EVENT_TICKET_DETECTED) == "info"
    assert len(db.list_sync_logs(level="warning")) == 1
    assert len(db.list_sync_logs(level="info")) == 1
    assert len(db.list_sync_logs(level="error")) == 1
    # A raw database call without a level stores info.
    db.log_sync(M.EVENT_SYNC_FAILED, "raw call")
    assert len(db.list_sync_logs(level="info")) == 2
    assert db.list_sync_logs(event_type=M.EVENT_DUPLICATE_PREVENTED, level="warning")[0]["message"] == "dup blocked"
    assert M.EVENT_SYNC_FAILED == "sync_failed"


def test_reset_setting_to_env_value(db, ticket_settings):
    runtime = RuntimeSettings(db, ticket_settings)
    runtime.update({"source_category_id": "7777", "sync_edits": False,
                    "owner_display_name": "Someone Else", "retry_max_attempts": 9})
    assert runtime.source_category_id == 7777
    assert runtime.reset_to_env("source_category_id") == "1002"
    assert runtime.source_category_id == 1002
    assert runtime.reset_to_env("sync_edits") == "1"
    assert runtime.sync_edits is True
    assert runtime.reset_to_env("owner_display_name") == "Owner (Arnav)"
    assert runtime.owner_display_name == "Owner (Arnav)"
    assert runtime.reset_to_env("retry_max_attempts") == str(ticket_settings.retry_max_attempts)
    with pytest.raises(SettingError):
        runtime.reset_to_env("not_a_setting")


def test_retry_all_failed_events_requeues_dead_and_pending(db):
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    first = db.enqueue_event("message", {"a": 1}, channel_mapping_id=mapping["id"])
    second = db.enqueue_event("message", {"a": 2}, channel_mapping_id=mapping["id"])
    db.mark_event_dead(first, 3, "gave up")
    db.mark_event_retry(second, 2, M.utc_after(3600), "later")
    assert db.retry_all_failed_events() == 2
    for event_id in (first, second):
        event = db.get_event(event_id)
        assert event["status"] == "pending" and event["attempts"] == 0 and event["last_error"] is None
    assert len(db.due_events()) == 2


def test_logs_errors_and_stats_survive_reopen(db, ticket_settings):
    log_id = db.log_sync(M.EVENT_DUPLICATE_PREVENTED, "blocked duplicate", detail={"id": 1})
    error_id = db.log_error("message_sync", "boom", "traceback text")
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    db.create_message_mapping(
        channel_mapping_id=mapping["id"], source_message_id=100, dest_message_id=200,
        source_channel_id=10, dest_channel_id=20, direction=M.DIRECTION_SOURCE_TO_DEST,
    )
    db.enqueue_event("message", {"x": 1}, channel_mapping_id=mapping["id"])
    stats = db.get_stats()
    assert stats["active_tickets"] == 1
    assert stats["total_replicated"] == 1
    assert stats["synchronized_messages"] == 1
    assert stats["duplicates_prevented"] == 1
    assert stats["failed_syncs"] == 1
    assert stats["unresolved_errors"] == 1
    assert stats["last_activity"] is not None
    assert log_id and error_id

    db.close()
    reopened = TicketDatabase(ticket_settings.database_path)
    reopened.open(seed_from_settings(ticket_settings))
    logs = reopened.list_sync_logs(event_type=M.EVENT_DUPLICATE_PREVENTED)
    assert len(logs) == 1 and logs[0]["message"] == "blocked duplicate"
    assert reopened.list_error_logs()[0]["resolved"] is False
    assert reopened.resolve_error(error_id) is True
    assert reopened.list_error_logs(resolved=False) == []
    assert reopened.get_stats()["unresolved_errors"] == 0
    reopened.close()


def test_retry_queue_lifecycle(db):
    mapping = db.create_channel_mapping(
        source_guild_id=1001, source_channel_id=10, source_channel_name="w",
        dest_guild_id=2001, dest_channel_id=20, dest_channel_name="w",
    )
    event_id = db.enqueue_event("message", {"hello": "world"}, channel_mapping_id=mapping["id"])
    due = db.due_events()
    assert len(due) == 1 and due[0]["payload"] == {"hello": "world"}
    db.mark_event_retry(event_id, 1, M.utc_after(0), "first failure")
    event = db.get_event(event_id)
    assert event["attempts"] == 1 and event["last_error"] == "first failure"
    db.mark_event_dead(event_id, 3, "gave up")
    assert db.get_event(event_id)["status"] == "dead"
    assert db.count_pending_events() == 1
    assert db.retry_events_for_mapping(mapping["id"]) == 1
    reset = db.get_event(event_id)
    assert reset["status"] == "pending" and reset["attempts"] == 0
    db.mark_event_done(event_id)
    assert db.due_events() == []
    second = db.enqueue_event("edit", {"a": 1}, channel_mapping_id=mapping["id"])
    assert db.cancel_events_for_mapping(mapping["id"]) == 1
    assert db.get_event(second)["status"] == "done"


def test_sessions_and_guild_config(db):
    first = db.start_session(999, "Bot")
    db.close_stale_sessions()
    assert db.get_latest_session()["status"] == "crashed"
    db.end_session(first, "stopped")
    second = db.start_session(999, "Bot")
    assert db.get_latest_session()["status"] == "running"
    db.end_session(second, "stopped")
    assert db.get_latest_session()["status"] == "stopped"
    db.close_stale_sessions()
    assert db.get_latest_session()["status"] == "stopped"  # ended sessions are untouched

    db.upsert_guild_config("source", 1001, "Source Server", 1002, "Tickets", connected=True)
    db.upsert_guild_config("destination", 2001, "Dest Server", 2002, "Tickets", connected=False)
    configs = db.get_guild_configs()
    assert configs["source"]["connected"] == 1
    assert configs["destination"]["category_name"] == "Tickets"
    db.upsert_guild_config("destination", 2001, connected=True)
    assert db.get_guild_configs()["destination"]["connected"] == 1
    assert DEFAULTS["default_ticket_name"] == "w"
