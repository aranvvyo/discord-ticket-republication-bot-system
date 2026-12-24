"""Persistent synchronization and error logging.

Every entry goes to SQLite (so logs survive restarts), to the rotating log file, and to the
dashboard event bus. Configured secrets and Discord-token-shaped strings are redacted.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from ticket_sync.database.db import TicketDatabase
from ticket_sync.services.event_bus import EventBus

REDACTED = "[REDACTED]"
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}")

# Structured log tags requested for debugging. One event type maps to one stable tag.
LOG_TAGS = {
    "ticket_detected": "TICKET_DETECTED",
    "channel_replicated": "DESTINATION_CREATED",
    "channel_skipped": "CHANNEL_SKIPPED",
    "channel_updated": "CHANNEL_UPDATED",
    "channel_deleted": "TICKET_DELETED",
    "message_synchronized": "MESSAGE_REPUBLISHED",
    "message_edited": "MESSAGE_EDITED",
    "message_deleted": "MESSAGE_DELETED",
    "trigger_executed": "TRIGGER_EXECUTED",
    "trigger_skipped": "TRIGGER_SKIPPED",
    "ticket_setup": "TICKET_SETUP",
    "duplicate_prevented": "DUPLICATE_PREVENTED",
    "sync_failed": "SYNC_FAILED",
    "bot_disconnected": "SOURCE_DISCONNECTED",
    "bot_reconnected": "SOURCE_CONNECTED",
    "owner_reply": "OWNER_REPLY",
    "retry_executed": "RETRY_SUCCEEDED",
}

log = logging.getLogger("ticket_sync.events")


class LogService:
    def __init__(self, db: TicketDatabase, bus: Optional[EventBus] = None,
                 secrets: Iterable[str] = ()):
        self.db = db
        self.bus = bus
        self._secrets = [secret for secret in secrets if secret and len(secret) >= 8]

    def redact(self, text: Any) -> str:
        out = "" if text is None else str(text)
        for secret in self._secrets:
            out = out.replace(secret, REDACTED)
        return _TOKEN_RE.sub(REDACTED, out)

    @staticmethod
    def preview(text: Optional[str], limit: int = 160) -> str:
        value = " ".join((text or "").split())
        return value if len(value) <= limit else value[: limit - 1] + "…"

    @staticmethod
    def level_for(event_type: str) -> str:
        if event_type == "sync_failed":
            return "error"
        if event_type in ("duplicate_prevented", "trigger_skipped", "channel_skipped"):
            return "warning"
        return "info"

    def sync(self, event_type: str, message: str, *, channel_mapping_id: Optional[int] = None,
             source_channel_id: Optional[int] = None, dest_channel_id: Optional[int] = None,
             message_mapping_id: Optional[int] = None, detail: Any = None,
             level: Optional[str] = None) -> int:
        safe_message = self.redact(message)
        safe_detail = self.redact(detail) if detail is not None else None
        safe_level = level or self.level_for(event_type)
        log_id = self.db.log_sync(
            event_type, safe_message, channel_mapping_id=channel_mapping_id,
            source_channel_id=source_channel_id, dest_channel_id=dest_channel_id,
            message_mapping_id=message_mapping_id, detail=safe_detail, level=safe_level,
        )
        tag = LOG_TAGS.get(event_type, event_type.upper())
        log.info("[%s] event_type=%s %s", tag, event_type, safe_message)
        if self.bus is not None:
            self.bus.publish({
                "type": "log", "id": log_id, "event_type": event_type, "level": safe_level,
                "message": safe_message, "channel_mapping_id": channel_mapping_id,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
        return log_id

    def error(self, category: str, message: str, detail: Optional[str] = None,
              channel_mapping_id: Optional[int] = None) -> int:
        safe_message = self.redact(message)
        safe_detail = self.redact(detail) if detail else None
        error_id = self.db.log_error(category, safe_message, safe_detail, channel_mapping_id)
        log.error("[SYNC_FAILED] category=%s %s", category, safe_message)
        if self.bus is not None:
            self.bus.publish({
                "type": "error", "id": error_id, "category": category, "message": safe_message,
                "event_type": "sync_failed", "level": "error",
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
        return error_id
