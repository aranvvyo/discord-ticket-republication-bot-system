"""Constants, defaults and small helpers for the ticket replication database."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ticket_sync.config.settings import TicketSettings

# --- settings keys and defaults ------------------------------------------------------------
SETTING_KEYS = (
    "source_guild_id",
    "source_category_id",
    "dest_guild_id",
    "dest_category_id",
    "owner_user_id",
    "owner_display_name",
    "default_ticket_name",
    "sync_enabled",
    "mirror_deletions",
    "sync_edits",
    "sync_deletes",
    "send_initial_messages",
    "use_webhooks",
    "max_attachment_mb",
    "retry_max_attempts",
    "retry_base_delay",
    "retry_max_delay",
    "last_successful_sync_at",
)

DEFAULT_BEHAVIOUR_SETTINGS = {
    "sync_enabled": "1",
    "mirror_deletions": "1",
    "sync_edits": "1",
    "sync_deletes": "1",
    "send_initial_messages": "1",
    "use_webhooks": "1",
}

# --- log event types -----------------------------------------------------------------------
EVENT_TICKET_DETECTED = "ticket_detected"
EVENT_CHANNEL_REPLICATED = "channel_replicated"
EVENT_CHANNEL_SKIPPED = "channel_skipped"
EVENT_CHANNEL_UPDATED = "channel_updated"
EVENT_CHANNEL_DELETED = "channel_deleted"
EVENT_MESSAGE_SYNCHRONIZED = "message_synchronized"
EVENT_MESSAGE_EDITED = "message_edited"
EVENT_MESSAGE_DELETED = "message_deleted"
EVENT_TRIGGER_EXECUTED = "trigger_executed"
EVENT_TRIGGER_SKIPPED = "trigger_skipped"
EVENT_TICKET_SETUP = "ticket_setup"
EVENT_DUPLICATE_PREVENTED = "duplicate_prevented"
EVENT_SYNC_FAILED = "sync_failed"
EVENT_BOT_DISCONNECTED = "bot_disconnected"
EVENT_BOT_RECONNECTED = "bot_reconnected"
EVENT_OWNER_REPLY = "owner_reply"
EVENT_RETRY_EXECUTED = "retry_executed"

SYNC_LOG_EVENT_TYPES = (
    EVENT_TICKET_DETECTED,
    EVENT_CHANNEL_REPLICATED,
    EVENT_CHANNEL_SKIPPED,
    EVENT_CHANNEL_UPDATED,
    EVENT_CHANNEL_DELETED,
    EVENT_MESSAGE_SYNCHRONIZED,
    EVENT_MESSAGE_EDITED,
    EVENT_MESSAGE_DELETED,
    EVENT_TRIGGER_EXECUTED,
    EVENT_TRIGGER_SKIPPED,
    EVENT_TICKET_SETUP,
    EVENT_DUPLICATE_PREVENTED,
    EVENT_SYNC_FAILED,
    EVENT_BOT_DISCONNECTED,
    EVENT_BOT_RECONNECTED,
    EVENT_OWNER_REPLY,
    EVENT_RETRY_EXECUTED,
)

# --- channel mapping statuses --------------------------------------------------------------
MAPPING_ACTIVE = "active"
MAPPING_PAUSED = "paused"
MAPPING_DELETED_SOURCE = "deleted_source"
MAPPING_DELETED_DEST = "deleted_dest"
MAPPING_REMOVED = "removed"
MAPPING_FAILED = "failed"
MAPPING_LIVE_STATUSES = (MAPPING_ACTIVE, MAPPING_PAUSED)

# --- message mapping values ----------------------------------------------------------------
DIRECTION_SOURCE_TO_DEST = "source_to_dest"
DIRECTION_DEST_TO_SOURCE = "dest_to_source"
DIRECTION_LOCAL = "local"

MESSAGE_STATUS_SYNCED = "synced"
MESSAGE_STATUS_FAILED = "failed"
MESSAGE_STATUS_DELETED = "deleted"
MESSAGE_STATUS_PREVENTED = "prevented"

TRIGGER_MATCH_MODES = ("partial", "exact", "starts_with", "regex")
TRIGGER_TARGETS = ("source", "destination", "both")
MAX_TRIGGER_TOTAL_DELAY = 30.0  # seconds between all response messages of one trigger

# --- seeded defaults (only written when the database is created for the first time) --------
DEFAULT_INITIAL_MESSAGES = (
    {"content": "Hii", "delay_seconds": 0.5},
    {"content": "Hi", "delay_seconds": 0.0},
)

DEFAULT_TRIGGERS = (
    {
        "name": "RGB greeting",
        "keyword": "rgb",
        "match_mode": "partial",
        "case_sensitive": 0,
        "responses": ["Hii", "Hi"],
        "delay_seconds": 0.5,
        # Seeded disabled: the initial-ticket-message sequence already greets with Hii/Hi.
        # Enable it in Trigger Management if you want keyword-triggered greetings as well.
        "enabled": 0,
        "priority": 10,
        "execution_limit": 1,
        "target": "both",
    },
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_after(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))).isoformat(timespec="seconds")


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def seed_from_settings(settings: TicketSettings) -> dict[str, str]:
    """Initial settings values written into an empty database."""
    return {
        "source_guild_id": str(settings.source_guild_id),
        "source_category_id": str(settings.source_category_id),
        "dest_guild_id": str(settings.dest_guild_id),
        "dest_category_id": str(settings.dest_category_id),
        "owner_user_id": str(settings.owner_user_id),
        "owner_display_name": settings.owner_display_name,
        "default_ticket_name": settings.default_ticket_name,
        "max_attachment_mb": str(settings.max_attachment_mb),
        "retry_max_attempts": str(settings.retry_max_attempts),
        "retry_base_delay": str(settings.retry_base_delay),
        "retry_max_delay": str(settings.retry_max_delay),
        **DEFAULT_BEHAVIOUR_SETTINGS,
    }
