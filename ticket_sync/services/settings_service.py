"""Runtime settings stored in SQLite and editable from the Admin Panel.

The values are seeded from the environment on first start. After that the database is the
source of truth, so the owner can change guild IDs, the owner display name or sync
behaviour from the dashboard without editing files. Invalid values are rejected.
"""
from __future__ import annotations

from typing import Any, Optional

from ticket_sync.config.settings import TicketSettings
from ticket_sync.database import models as M
from ticket_sync.database.db import TicketDatabase


class SettingError(ValueError):
    pass


# Discord snowflake IDs are positive signed 64-bit integers.
MAX_SNOWFLAKE = 9223372036854775807

# key -> (type, minimum, maximum)
_NUMERIC = {
    "source_guild_id": (int, 1, MAX_SNOWFLAKE),
    "source_category_id": (int, 1, MAX_SNOWFLAKE),
    "dest_guild_id": (int, 1, MAX_SNOWFLAKE),
    "dest_category_id": (int, 1, MAX_SNOWFLAKE),
    "owner_user_id": (int, 1, MAX_SNOWFLAKE),
    "max_attachment_mb": (int, 1, 100),
    "retry_max_attempts": (int, 1, 20),
    "retry_base_delay": (float, 0.0, 3600.0),
    "retry_max_delay": (float, 0.0, 86400.0),
}
_BOOLEAN = ("sync_enabled", "mirror_deletions", "sync_edits", "sync_deletes",
            "send_initial_messages", "use_webhooks")
_TEXT = {
    "owner_display_name": 80,
    "default_ticket_name": 90,
}

EDITABLE_KEYS = tuple(_NUMERIC) + _BOOLEAN + tuple(_TEXT)


class RuntimeSettings:
    def __init__(self, db: TicketDatabase, defaults: TicketSettings):
        self.db = db
        self.defaults = defaults

    def _raw(self, key: str) -> Optional[str]:
        return self.db.get_setting(key)

    def get(self, key: str) -> Optional[str]:
        return self._raw(key)

    def all(self) -> dict[str, str]:
        return self.db.all_settings()

    # integers
    @property
    def source_guild_id(self) -> int:
        return self.db.get_setting_int("source_guild_id", self.defaults.source_guild_id)

    @property
    def source_category_id(self) -> int:
        return self.db.get_setting_int("source_category_id", self.defaults.source_category_id)

    @property
    def dest_guild_id(self) -> int:
        return self.db.get_setting_int("dest_guild_id", self.defaults.dest_guild_id)

    @property
    def dest_category_id(self) -> int:
        return self.db.get_setting_int("dest_category_id", self.defaults.dest_category_id)

    @property
    def owner_user_id(self) -> int:
        return self.db.get_setting_int("owner_user_id", self.defaults.owner_user_id)

    @property
    def owner_display_name(self) -> str:
        return (self._raw("owner_display_name") or self.defaults.owner_display_name).strip() \
            or self.defaults.owner_display_name

    @property
    def default_ticket_name(self) -> str:
        return (self._raw("default_ticket_name") or self.defaults.default_ticket_name).strip() \
            or self.defaults.default_ticket_name

    @property
    def max_attachment_bytes(self) -> int:
        return self.db.get_setting_int("max_attachment_mb", self.defaults.max_attachment_mb) * 1024 * 1024

    @property
    def retry_max_attempts(self) -> int:
        return self.db.get_setting_int("retry_max_attempts", self.defaults.retry_max_attempts)

    @property
    def retry_base_delay(self) -> float:
        return self.db.get_setting_float("retry_base_delay", self.defaults.retry_base_delay)

    @property
    def retry_max_delay(self) -> float:
        return self.db.get_setting_float("retry_max_delay", self.defaults.retry_max_delay)

    # booleans
    @property
    def sync_enabled(self) -> bool:
        return self.db.get_setting_bool("sync_enabled", True)

    @property
    def mirror_deletions(self) -> bool:
        return self.db.get_setting_bool("mirror_deletions", True)

    @property
    def sync_edits(self) -> bool:
        return self.db.get_setting_bool("sync_edits", True)

    @property
    def sync_deletes(self) -> bool:
        return self.db.get_setting_bool("sync_deletes", True)

    @property
    def send_initial_messages(self) -> bool:
        return self.db.get_setting_bool("send_initial_messages", True)

    @property
    def use_webhooks(self) -> bool:
        return self.db.get_setting_bool("use_webhooks", True)

    def env_values(self) -> dict[str, str]:
        """The value each editable key gets from .env (the original TicketSettings defaults)."""
        d = self.defaults
        values = {
            "source_guild_id": str(d.source_guild_id),
            "source_category_id": str(d.source_category_id),
            "dest_guild_id": str(d.dest_guild_id),
            "dest_category_id": str(d.dest_category_id),
            "owner_user_id": str(d.owner_user_id),
            "owner_display_name": d.owner_display_name,
            "default_ticket_name": d.default_ticket_name,
            "max_attachment_mb": str(d.max_attachment_mb),
            "retry_max_attempts": str(d.retry_max_attempts),
            "retry_base_delay": str(d.retry_base_delay),
            "retry_max_delay": str(d.retry_max_delay),
        }
        for key in _BOOLEAN:
            values[key] = M.DEFAULT_BEHAVIOUR_SETTINGS.get(key, "1")
        return values

    def reset_to_env(self, key: str) -> str:
        """Put one setting back to its .env value. Raises SettingError for unknown keys."""
        if key not in EDITABLE_KEYS:
            raise SettingError("Unknown setting key.")
        value = self.env_values()[key]
        self.db.set_settings({key: value})
        return value

    def update(self, values: dict[str, Any]) -> dict[str, str]:
        """Validate and store the given keys. Raises SettingError on bad input."""
        clean: dict[str, str] = {}
        for key, raw in values.items():
            if key not in EDITABLE_KEYS:
                continue
            if key in _NUMERIC:
                kind, minimum, maximum = _NUMERIC[key]
                try:
                    number = kind(str(raw).strip())
                except (TypeError, ValueError):
                    raise SettingError(f"{key} must be a number.") from None
                if minimum is not None and number < minimum:
                    raise SettingError(f"{key} must be at least {minimum}.")
                if maximum is not None and number > maximum:
                    raise SettingError(f"{key} must be at most {maximum}.")
                clean[key] = str(number)
            elif key in _BOOLEAN:
                clean[key] = "1" if M.as_bool(raw) else "0"
            elif key in _TEXT:
                text = " ".join(str(raw).split())
                if not text:
                    raise SettingError(f"{key} must not be empty.")
                clean[key] = text[: _TEXT[key]]
        if not clean:
            return {}
        self.db.set_settings(clean)
        return clean
