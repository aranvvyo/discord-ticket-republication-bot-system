"""SQLite persistence for the ticket replication system.

* One connection guarded by a re-entrant lock. Methods are synchronous and short; async callers
  run them directly (SQLite on local disk is fast) or through ``asyncio.to_thread``.
* Every write runs inside ``BEGIN IMMEDIATE`` so a crash never leaves half a change.
* Schema changes are numbered SQL migrations tracked in ``PRAGMA user_version``.
* Importing this module has no side effects. ``TicketDatabase.open()`` creates the file,
  applies migrations, and writes the seed rows on first use.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from . import models as M
from .migrations import apply_migrations

_CHANNEL_FIELDS = {
    "source_channel_name", "dest_channel_name", "dest_channel_id", "status", "is_thread",
    "parent_mapping_id", "last_activity_at", "deleted_at", "last_error", "channel_type",
    "source_guild_id", "dest_guild_id",
}
_MESSAGE_FIELDS = {
    "dest_message_id", "status", "content_preview", "error", "channel_mapping_id",
    "sender_name", "event_type",
}
_TRIGGER_FIELDS = {
    "name", "keyword", "match_mode", "case_sensitive", "responses", "delay_seconds",
    "enabled", "priority", "execution_limit", "target",
}
_TEMPLATE_FIELDS = {"content", "position", "enabled", "delay_seconds"}


class TicketDatabaseError(RuntimeError):
    pass


class TicketDatabase:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ lifecycle
    def open(self, seed: Optional[dict[str, Any]] = None) -> None:
        """Create or open the database, apply migrations, and seed defaults once."""
        with self._lock:
            if self._conn is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._conn = conn
            try:
                apply_migrations(conn)
                self._seed(seed)
            except BaseException:
                conn.close()
                self._conn = None
                raise

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise TicketDatabaseError("Database is not open. Call open() first.")
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        # The lock covers the whole transaction: Flask and bot threads share one connection.
        with self._lock:
            conn = self._require()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _fetchall(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self._require().execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def _fetchone(self, sql: str, params: tuple = ()) -> Optional[dict]:
        with self._lock:
            row = self._require().execute(sql, params).fetchone()
            return dict(row) if row else None

    def _seed(self, seed: Optional[dict[str, Any]]) -> None:
        now = M.utc_now()
        with self._tx() as conn:
            already = conn.execute("SELECT value FROM settings WHERE key = 'seeded'").fetchone()
            if already:
                return
            for key, value in (seed or {}).items():
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, str(value), now),
                )
            for key, value in M.DEFAULT_BEHAVIOUR_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, value, now),
                )
            if conn.execute("SELECT COUNT(*) FROM message_templates").fetchone()[0] == 0:
                for position, item in enumerate(M.DEFAULT_INITIAL_MESSAGES, start=1):
                    conn.execute(
                        "INSERT INTO message_templates (kind, content, position, enabled, delay_seconds, "
                        "created_at, updated_at) VALUES ('initial', ?, ?, 1, ?, ?, ?)",
                        (item["content"], position, item["delay_seconds"], now, now),
                    )
            if conn.execute("SELECT COUNT(*) FROM trigger_rules").fetchone()[0] == 0:
                for rule in M.DEFAULT_TRIGGERS:
                    conn.execute(
                        "INSERT INTO trigger_rules (name, keyword, match_mode, case_sensitive, responses, "
                        "delay_seconds, enabled, priority, execution_limit, target, created_by, created_at, "
                        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                        (rule["name"], rule["keyword"], rule["match_mode"], rule["case_sensitive"],
                         json.dumps(rule["responses"]), rule["delay_seconds"], rule["enabled"],
                         rule["priority"], rule["execution_limit"], rule["target"], now, now),
                    )
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES ('seeded', '1', ?)", (now,)
            )

    # ------------------------------------------------------------------ settings
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._fetchone("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def get_setting_int(self, key: str, default: int) -> int:
        raw = self.get_setting(key)
        try:
            return int(str(raw).strip()) if raw is not None else default
        except (TypeError, ValueError):
            return default

    def get_setting_float(self, key: str, default: float) -> float:
        raw = self.get_setting(key)
        try:
            return float(str(raw).strip()) if raw is not None else default
        except (TypeError, ValueError):
            return default

    def get_setting_bool(self, key: str, default: bool) -> bool:
        raw = self.get_setting(key)
        return default if raw is None else M.as_bool(raw)

    def all_settings(self) -> dict[str, str]:
        rows = self._fetchall("SELECT key, value FROM settings ORDER BY key")
        return {row["key"]: row["value"] for row in rows}

    def set_setting(self, key: str, value: Any) -> None:
        self.set_settings({key: value})

    def set_settings(self, values: dict[str, Any]) -> None:
        now = M.utc_now()
        with self._tx() as conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (str(key), str(value), now),
                )

    def touch_last_sync(self) -> str:
        now = M.utc_now()
        self.set_setting("last_successful_sync_at", now)
        with self._tx() as conn:
            conn.execute("UPDATE bot_sessions SET last_sync_at = ? WHERE status = 'running'", (now,))
        return now

    # ------------------------------------------------------------------ guild config
    def upsert_guild_config(self, role: str, guild_id: int, guild_name: Optional[str] = None,
                            category_id: Optional[int] = None, category_name: Optional[str] = None,
                            connected: Optional[bool] = None) -> None:
        if role not in ("source", "destination"):
            raise ValueError("role must be 'source' or 'destination'")
        row_id = 1 if role == "source" else 2
        now = M.utc_now()
        with self._tx() as conn:
            existing = conn.execute("SELECT * FROM guild_config WHERE id = ?", (row_id,)).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO guild_config (id, role, guild_id, guild_name, category_id, category_name, "
                    "connected, last_checked_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row_id, role, guild_id, guild_name, category_id, category_name,
                     int(bool(connected)), now, now),
                )
            else:
                conn.execute(
                    "UPDATE guild_config SET guild_id = ?, guild_name = COALESCE(?, guild_name), "
                    "category_id = COALESCE(?, category_id), category_name = COALESCE(?, category_name), "
                    "connected = COALESCE(?, connected), last_checked_at = ?, updated_at = ? WHERE id = ?",
                    (guild_id, guild_name, category_id, category_name,
                     None if connected is None else int(bool(connected)), now, now, row_id),
                )

    def get_guild_configs(self) -> dict[str, Optional[dict]]:
        rows = self._fetchall("SELECT * FROM guild_config ORDER BY id")
        by_role = {row["role"]: row for row in rows}
        return {"source": by_role.get("source"), "destination": by_role.get("destination")}

    # ------------------------------------------------------------------ channel mappings
    def create_channel_mapping(self, *, source_guild_id: int, source_channel_id: int,
                               source_channel_name: str, dest_guild_id: int,
                               dest_channel_id: Optional[int] = None,
                               dest_channel_name: Optional[str] = None,
                               channel_type: str = "text", is_thread: bool = False,
                               parent_mapping_id: Optional[int] = None,
                               status: str = M.MAPPING_ACTIVE) -> dict:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO channel_mappings (source_guild_id, source_channel_id, source_channel_name, "
                "dest_guild_id, dest_channel_id, dest_channel_name, channel_type, is_thread, "
                "parent_mapping_id, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (source_guild_id, source_channel_id, source_channel_name, dest_guild_id, dest_channel_id,
                 dest_channel_name, channel_type, int(bool(is_thread)), parent_mapping_id, status, now, now),
            )
            new_id = cur.lastrowid
        return self.get_channel_mapping(new_id)

    def get_channel_mapping(self, mapping_id: int) -> Optional[dict]:
        return self._fetchone("SELECT * FROM channel_mappings WHERE id = ?", (mapping_id,))

    def get_mapping_by_source(self, source_channel_id: int) -> Optional[dict]:
        return self._fetchone(
            "SELECT * FROM channel_mappings WHERE source_channel_id = ?", (source_channel_id,)
        )

    def get_mapping_by_dest(self, dest_channel_id: int) -> Optional[dict]:
        return self._fetchone(
            "SELECT * FROM channel_mappings WHERE dest_channel_id = ?", (dest_channel_id,)
        )

    def get_latest_channel_mapping(self) -> Optional[dict]:
        return self._fetchone(
            "SELECT * FROM channel_mappings "
            "ORDER BY COALESCE(last_activity_at, updated_at) DESC, id DESC LIMIT 1"
        )

    def list_channel_mappings(self, search: Optional[str] = None, status: Optional[str] = None,
                              limit: int = 200, offset: int = 0) -> list[dict]:
        sql = "SELECT * FROM channel_mappings WHERE 1 = 1"
        params: list[Any] = []
        if search:
            sql += " AND (source_channel_name LIKE ? OR dest_channel_name LIKE ? OR CAST(source_channel_id AS TEXT) LIKE ? OR CAST(dest_channel_id AS TEXT) LIKE ?)"
            needle = f"%{search}%"
            params += [needle, needle, needle, needle]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        return self._fetchall(sql, tuple(params))

    def update_channel_mapping(self, mapping_id: int, **fields: Any) -> Optional[dict]:
        data = {key: value for key, value in fields.items() if key in _CHANNEL_FIELDS}
        if not data:
            return self.get_channel_mapping(mapping_id)
        data["updated_at"] = M.utc_now()
        assignments = ", ".join(f"{key} = ?" for key in data)
        with self._tx() as conn:
            conn.execute(
                f"UPDATE channel_mappings SET {assignments} WHERE id = ?",
                (*data.values(), mapping_id),
            )
        return self.get_channel_mapping(mapping_id)

    def set_mapping_status(self, mapping_id: int, status: str, error: Optional[str] = None) -> Optional[dict]:
        fields: dict[str, Any] = {"status": status, "last_error": error}
        if status in (M.MAPPING_DELETED_SOURCE, M.MAPPING_DELETED_DEST, M.MAPPING_REMOVED):
            fields["deleted_at"] = M.utc_now()
        return self.update_channel_mapping(mapping_id, **fields)

    def touch_mapping(self, mapping_id: int) -> None:
        now = M.utc_now()
        with self._tx() as conn:
            conn.execute(
                "UPDATE channel_mappings SET last_activity_at = ?, updated_at = ? WHERE id = ?",
                (now, now, mapping_id),
            )

    # ------------------------------------------------------------------ message mappings
    def create_message_mapping(self, *, channel_mapping_id: Optional[int], source_message_id: Optional[int],
                               dest_message_id: Optional[int], source_channel_id: int,
                               dest_channel_id: Optional[int], direction: str, event_type: str = "message",
                               status: str = M.MESSAGE_STATUS_SYNCED, sender_id: Optional[int] = None,
                               sender_name: Optional[str] = None,
                               content_preview: Optional[str] = None) -> dict:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO message_mappings (channel_mapping_id, source_message_id, dest_message_id, "
                "source_channel_id, dest_channel_id, direction, event_type, status, sender_id, sender_name, "
                "content_preview, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (channel_mapping_id, source_message_id, dest_message_id, source_channel_id,
                 dest_channel_id, direction, event_type, status, sender_id, sender_name,
                 (content_preview or "")[:300], now, now),
            )
            new_id = cur.lastrowid
        return self.get_message_mapping(new_id)

    def get_message_mapping(self, mapping_id: int) -> Optional[dict]:
        return self._fetchone("SELECT * FROM message_mappings WHERE id = ?", (mapping_id,))

    def get_message_by_source_id(self, source_message_id: int) -> Optional[dict]:
        return self._fetchone(
            "SELECT * FROM message_mappings WHERE source_message_id = ?", (source_message_id,)
        )

    def get_message_by_dest_id(self, dest_message_id: int) -> Optional[dict]:
        return self._fetchone(
            "SELECT * FROM message_mappings WHERE dest_message_id = ?", (dest_message_id,)
        )

    def update_message_mapping(self, mapping_id: int, **fields: Any) -> Optional[dict]:
        data = {key: value for key, value in fields.items() if key in _MESSAGE_FIELDS}
        if not data:
            return self.get_message_mapping(mapping_id)
        data["updated_at"] = M.utc_now()
        assignments = ", ".join(f"{key} = ?" for key in data)
        with self._tx() as conn:
            conn.execute(
                f"UPDATE message_mappings SET {assignments} WHERE id = ?",
                (*data.values(), mapping_id),
            )
        return self.get_message_mapping(mapping_id)

    def mark_message_deleted(self, mapping_id: int) -> Optional[dict]:
        return self.update_message_mapping(mapping_id, status=M.MESSAGE_STATUS_DELETED)

    def list_message_mappings(self, channel_mapping_id: Optional[int] = None, limit: int = 100,
                              offset: int = 0) -> list[dict]:
        sql = ("SELECT m.*, COALESCE(c.source_channel_name, '') AS ticket_name, "
               "c.status AS ticket_status FROM message_mappings m "
               "LEFT JOIN channel_mappings c ON c.id = m.channel_mapping_id WHERE 1 = 1")
        params: list[Any] = []
        if channel_mapping_id is not None:
            sql += " AND m.channel_mapping_id = ?"
            params.append(channel_mapping_id)
        sql += " ORDER BY m.id DESC LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        return self._fetchall(sql, tuple(params))

    def get_message_with_ticket(self, mapping_id: int) -> Optional[dict]:
        return self._fetchone(
            "SELECT m.*, COALESCE(c.source_channel_name, '') AS ticket_name, "
            "c.status AS ticket_status FROM message_mappings m "
            "LEFT JOIN channel_mappings c ON c.id = m.channel_mapping_id WHERE m.id = ?",
            (mapping_id,),
        )

    def recent_messages_after(self, after_id: int, limit: int = 100) -> list[dict]:
        rows = self._fetchall(
            "SELECT m.*, COALESCE(c.source_channel_name, '') AS ticket_name, "
            "c.status AS ticket_status FROM message_mappings m "
            "LEFT JOIN channel_mappings c ON c.id = m.channel_mapping_id "
            "WHERE m.id > ? ORDER BY m.id ASC LIMIT ?",
            (int(after_id), int(limit)),
        )
        return rows

    # ------------------------------------------------------------------ triggers
    @staticmethod
    def _trigger_row(row: Optional[dict]) -> Optional[dict]:
        if row is None:
            return None
        data = dict(row)
        try:
            data["responses"] = [str(item) for item in json.loads(data.get("responses") or "[]")]
        except (TypeError, ValueError):
            data["responses"] = []
        data["case_sensitive"] = bool(data.get("case_sensitive"))
        data["enabled"] = bool(data.get("enabled"))
        return data

    def list_triggers(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM trigger_rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY priority ASC, id ASC"
        return [self._trigger_row(row) for row in self._fetchall(sql)]

    def get_trigger(self, trigger_id: int) -> Optional[dict]:
        return self._trigger_row(
            self._fetchone("SELECT * FROM trigger_rules WHERE id = ?", (trigger_id,))
        )

    def create_trigger(self, *, name: str, keyword: str, match_mode: str = "partial",
                       case_sensitive: bool = False, responses: list[str] | str | None = None,
                       delay_seconds: float = 0, enabled: bool = True, priority: int = 100,
                       execution_limit: int = 1, target: str = "both",
                       created_by: Optional[int] = None) -> dict:
        if match_mode not in M.TRIGGER_MATCH_MODES:
            raise ValueError(f"match_mode must be one of {', '.join(M.TRIGGER_MATCH_MODES)}")
        if target not in M.TRIGGER_TARGETS:
            raise ValueError(f"target must be one of {', '.join(M.TRIGGER_TARGETS)}")
        response_list = self._normalise_responses(responses)
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO trigger_rules (name, keyword, match_mode, case_sensitive, responses, "
                "delay_seconds, enabled, priority, execution_limit, target, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, keyword, match_mode, int(bool(case_sensitive)), json.dumps(response_list),
                 float(delay_seconds), int(bool(enabled)), int(priority), max(1, int(execution_limit)),
                 target, created_by, now, now),
            )
            trigger_id = cur.lastrowid
        return self.get_trigger(trigger_id)

    @staticmethod
    def _normalise_responses(responses: list[str] | str | None) -> list[str]:
        if responses is None:
            return []
        if isinstance(responses, str):
            items = [line for line in responses.splitlines()]
        else:
            items = list(responses)
        return [str(item) for item in items if str(item).strip() != ""]

    def update_trigger(self, trigger_id: int, **fields: Any) -> Optional[dict]:
        if "match_mode" in fields and fields["match_mode"] not in M.TRIGGER_MATCH_MODES:
            raise ValueError("Invalid match_mode")
        if "target" in fields and fields["target"] not in M.TRIGGER_TARGETS:
            raise ValueError("Invalid target")
        data: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in _TRIGGER_FIELDS:
                continue
            if key == "responses":
                value = json.dumps(self._normalise_responses(value))
            elif key in ("case_sensitive", "enabled"):
                value = int(bool(value))
            elif key == "delay_seconds":
                value = max(0.0, float(value))
            elif key in ("priority", "execution_limit"):
                value = int(value)
                if key == "execution_limit":
                    value = max(1, value)
            data[key] = value
        if not data:
            return self.get_trigger(trigger_id)
        data["updated_at"] = M.utc_now()
        assignments = ", ".join(f"{key} = ?" for key in data)
        with self._tx() as conn:
            conn.execute(
                f"UPDATE trigger_rules SET {assignments} WHERE id = ?",
                (*data.values(), trigger_id),
            )
        return self.get_trigger(trigger_id)

    def delete_trigger(self, trigger_id: int) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM trigger_rules WHERE id = ?", (trigger_id,))
            return cur.rowcount > 0

    def count_active_triggers(self) -> int:
        row = self._fetchone("SELECT COUNT(*) AS total FROM trigger_rules WHERE enabled = 1")
        return int(row["total"]) if row else 0

    def count_trigger_executions(self, trigger_id: int, source_channel_id: int) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS total FROM trigger_executions WHERE trigger_id = ? AND source_channel_id = ? "
            "AND status = 'executed'",
            (trigger_id, source_channel_id),
        )
        return int(row["total"]) if row else 0

    def record_trigger_execution(self, trigger_id: int, channel_mapping_id: Optional[int],
                                 source_channel_id: int, ticket_name: Optional[str], status: str,
                                 detail: Optional[str] = None) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO trigger_executions (trigger_id, channel_mapping_id, source_channel_id, "
                "ticket_name, status, detail, executed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (trigger_id, channel_mapping_id, source_channel_id, ticket_name, status,
                 (detail or "")[:500], M.utc_now()),
            )
            return cur.lastrowid

    def list_trigger_executions(self, limit: int = 100, trigger_id: Optional[int] = None) -> list[dict]:
        sql = ("SELECT e.*, COALESCE(t.name, '(deleted trigger)') AS trigger_name "
               "FROM trigger_executions e LEFT JOIN trigger_rules t ON t.id = e.trigger_id")
        params: list[Any] = []
        if trigger_id is not None:
            sql += " WHERE e.trigger_id = ?"
            params.append(trigger_id)
        sql += " ORDER BY e.id DESC LIMIT ?"
        params.append(int(limit))
        return self._fetchall(sql, tuple(params))

    # ------------------------------------------------------------------ templates
    def list_templates(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM message_templates"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY position ASC, id ASC"
        rows = self._fetchall(sql)
        for row in rows:
            row["enabled"] = bool(row["enabled"])
        return rows

    def get_template(self, template_id: int) -> Optional[dict]:
        row = self._fetchone("SELECT * FROM message_templates WHERE id = ?", (template_id,))
        if row:
            row["enabled"] = bool(row["enabled"])
        return row

    def create_template(self, content: str, enabled: bool = True, delay_seconds: float = 0,
                        position: Optional[int] = None) -> dict:
        now = M.utc_now()
        with self._tx() as conn:
            if position is None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(position), 0) AS top FROM message_templates"
                ).fetchone()
                position = int(row["top"]) + 1
            cur = conn.execute(
                "INSERT INTO message_templates (kind, content, position, enabled, delay_seconds, "
                "created_at, updated_at) VALUES ('initial', ?, ?, ?, ?, ?, ?)",
                (content, int(position), int(bool(enabled)), max(0.0, float(delay_seconds)), now, now),
            )
            template_id = cur.lastrowid
        return self.get_template(template_id)

    def update_template(self, template_id: int, **fields: Any) -> Optional[dict]:
        data: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in _TEMPLATE_FIELDS:
                continue
            if key == "enabled":
                value = int(bool(value))
            elif key == "position":
                value = int(value)
            elif key == "delay_seconds":
                value = max(0.0, float(value))
            data[key] = value
        if not data:
            return self.get_template(template_id)
        data["updated_at"] = M.utc_now()
        assignments = ", ".join(f"{key} = ?" for key in data)
        with self._tx() as conn:
            conn.execute(
                f"UPDATE message_templates SET {assignments} WHERE id = ?",
                (*data.values(), template_id),
            )
        return self.get_template(template_id)

    def delete_template(self, template_id: int) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM message_templates WHERE id = ?", (template_id,))
        self._renumber_templates()
        return cur.rowcount > 0

    def move_template(self, template_id: int, direction: str) -> bool:
        if direction not in ("up", "down"):
            raise ValueError("direction must be 'up' or 'down'")
        rows = self.list_templates()
        ids = [row["id"] for row in rows]
        if template_id not in ids:
            return False
        index = ids.index(template_id)
        target = index - 1 if direction == "up" else index + 1
        if target < 0 or target >= len(ids):
            return False
        ids[index], ids[target] = ids[target], ids[index]
        now = M.utc_now()
        with self._tx() as conn:
            for position, item_id in enumerate(ids, start=1):
                conn.execute(
                    "UPDATE message_templates SET position = ?, updated_at = ? WHERE id = ?",
                    (position, now, item_id),
                )
        return True

    def _renumber_templates(self) -> None:
        rows = self.list_templates()
        now = M.utc_now()
        with self._tx() as conn:
            for position, row in enumerate(rows, start=1):
                conn.execute(
                    "UPDATE message_templates SET position = ?, updated_at = ? WHERE id = ?",
                    (position, now, row["id"]),
                )

    # ------------------------------------------------------------------ logs
    def log_sync(self, event_type: str, message: str, *, channel_mapping_id: Optional[int] = None,
                 source_channel_id: Optional[int] = None, dest_channel_id: Optional[int] = None,
                 message_mapping_id: Optional[int] = None, detail: Optional[Any] = None,
                 level: Optional[str] = None) -> int:
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, default=str, ensure_ascii=False)
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO synchronization_logs (event_type, channel_mapping_id, source_channel_id, "
                "dest_channel_id, message_mapping_id, message, detail, level, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_type, channel_mapping_id, source_channel_id, dest_channel_id,
                 message_mapping_id, (message or "")[:1000], (detail or "")[:4000] if detail else None,
                 level or "info", M.utc_now()),
            )
            return cur.lastrowid

    def list_sync_logs(self, limit: int = 100, offset: int = 0, event_type: Optional[str] = None,
                       mapping_id: Optional[int] = None, search: Optional[str] = None,
                       level: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM synchronization_logs WHERE 1 = 1"
        params: list[Any] = []
        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        if level:
            sql += " AND level = ?"
            params.append(level)
        if mapping_id is not None:
            sql += " AND channel_mapping_id = ?"
            params.append(mapping_id)
        if search:
            sql += " AND (message LIKE ? OR detail LIKE ?)"
            needle = f"%{search}%"
            params += [needle, needle]
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        return self._fetchall(sql, tuple(params))

    def log_error(self, category: str, message: str, detail: Optional[str] = None,
                  channel_mapping_id: Optional[int] = None) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO error_logs (category, channel_mapping_id, message, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (category, channel_mapping_id, (message or "")[:1000], (detail or "")[:8000] or None,
                 M.utc_now()),
            )
            return cur.lastrowid

    def list_error_logs(self, limit: int = 100, offset: int = 0, resolved: Optional[bool] = None,
                        category: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM error_logs WHERE 1 = 1"
        params: list[Any] = []
        if resolved is not None:
            sql += " AND resolved = ?"
            params.append(int(bool(resolved)))
        if category:
            sql += " AND category = ?"
            params.append(category)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        rows = self._fetchall(sql, tuple(params))
        for row in rows:
            row["resolved"] = bool(row["resolved"])
        return rows

    def resolve_error(self, error_id: int) -> bool:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE error_logs SET resolved = 1, resolved_at = ? WHERE id = ?", (now, error_id)
            )
            return cur.rowcount > 0

    def resolve_all_errors(self) -> int:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE error_logs SET resolved = 1, resolved_at = ? WHERE resolved = 0", (now,)
            )
            return cur.rowcount

    # ------------------------------------------------------------------ bot sessions
    def start_session(self, bot_user_id: Optional[int], bot_username: Optional[str]) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO bot_sessions (bot_user_id, bot_username, started_at, status) "
                "VALUES (?, ?, ?, 'running')",
                (bot_user_id, bot_username, M.utc_now()),
            )
            return cur.lastrowid

    def end_session(self, session_id: int, status: str = "stopped", last_error: Optional[str] = None) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE bot_sessions SET ended_at = ?, status = ?, last_error = ? WHERE id = ?",
                (M.utc_now(), status, last_error, session_id),
            )

    def close_stale_sessions(self) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE bot_sessions SET status = 'crashed', ended_at = COALESCE(ended_at, ?) "
                "WHERE status = 'running'",
                (M.utc_now(),),
            )
            return cur.rowcount

    def get_latest_session(self) -> Optional[dict]:
        return self._fetchone("SELECT * FROM bot_sessions ORDER BY id DESC LIMIT 1")

    # ------------------------------------------------------------------ admin panel sessions
    def create_dashboard_session(self, token_hash: str, expires_at: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO dashboard_sessions (token_hash, created_at, expires_at) VALUES (?, ?, ?)",
                (token_hash, M.utc_now(), expires_at),
            )

    def dashboard_session_valid(self, token_hash: str) -> bool:
        row = self._fetchone(
            "SELECT id FROM dashboard_sessions WHERE token_hash = ? AND revoked_at IS NULL "
            "AND expires_at > ?", (token_hash, M.utc_now()),
        )
        return row is not None

    def revoke_dashboard_session(self, token_hash: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE dashboard_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                (M.utc_now(), token_hash),
            )

    # ------------------------------------------------------------------ retry queue
    def enqueue_event(self, event_type: str, payload: dict, channel_mapping_id: Optional[int] = None,
                      max_attempts: int = 5, delay_seconds: float = 0.0) -> int:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO pending_events (event_type, channel_mapping_id, payload, attempts, "
                "max_attempts, next_attempt_at, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 0, ?, ?, 'pending', ?, ?)",
                (event_type, channel_mapping_id, json.dumps(payload, default=str),
                 max(1, int(max_attempts)), M.utc_after(delay_seconds), now, now),
            )
            return cur.lastrowid

    @staticmethod
    def _event_row(row: Optional[dict]) -> Optional[dict]:
        if row is None:
            return None
        data = dict(row)
        try:
            data["payload"] = json.loads(data.get("payload") or "{}")
        except (TypeError, ValueError):
            data["payload"] = {}
        return data

    def get_event(self, event_id: int) -> Optional[dict]:
        return self._event_row(self._fetchone("SELECT * FROM pending_events WHERE id = ?", (event_id,)))

    def due_events(self, now: Optional[str] = None, limit: int = 20) -> list[dict]:
        rows = self._fetchall(
            "SELECT * FROM pending_events WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY id ASC LIMIT ?",
            (now or M.utc_now(), int(limit)),
        )
        return [self._event_row(row) for row in rows]

    def mark_event_done(self, event_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE pending_events SET status = 'done', updated_at = ? WHERE id = ?",
                (M.utc_now(), event_id),
            )

    def mark_event_retry(self, event_id: int, attempts: int, next_attempt_at: str,
                         error: Optional[str]) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE pending_events SET attempts = ?, next_attempt_at = ?, last_error = ?, "
                "updated_at = ? WHERE id = ?",
                (attempts, next_attempt_at, (error or "")[:1000], M.utc_now(), event_id),
            )

    def mark_event_dead(self, event_id: int, attempts: int, error: Optional[str]) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE pending_events SET status = 'dead', attempts = ?, last_error = ?, updated_at = ? "
                "WHERE id = ?",
                (attempts, (error or "")[:1000], M.utc_now(), event_id),
            )

    def retry_events_for_mapping(self, channel_mapping_id: int) -> int:
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE pending_events SET status = 'pending', attempts = 0, next_attempt_at = ?, "
                "updated_at = ?, last_error = NULL "
                "WHERE channel_mapping_id = ? AND status IN ('pending', 'dead')",
                (now, now, channel_mapping_id),
            )
            conn.execute(
                "UPDATE message_mappings SET status = 'failed', updated_at = ? "
                "WHERE channel_mapping_id = ? AND status = 'failed'",
                (now, channel_mapping_id),
            )
            return cur.rowcount

    def retry_all_failed_events(self) -> int:
        """Re-queue every pending and dead event (the panel's Retry failed events button)."""
        now = M.utc_now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE pending_events SET status = 'pending', attempts = 0, next_attempt_at = ?, "
                "updated_at = ?, last_error = NULL WHERE status IN ('pending', 'dead')",
                (now, now),
            )
            return cur.rowcount

    def cancel_events_for_mapping(self, channel_mapping_id: int) -> int:
        """Stop retrying events of a ticket whose mapping was removed."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE pending_events SET status = 'done', updated_at = ? "
                "WHERE channel_mapping_id = ? AND status IN ('pending', 'dead')",
                (M.utc_now(), channel_mapping_id),
            )
            return cur.rowcount

    def list_pending_events(self, status: Optional[str] = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM pending_events"
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return [self._event_row(row) for row in self._fetchall(sql, tuple(params))]

    def count_pending_events(self, include_dead: bool = True) -> int:
        sql = "SELECT COUNT(*) AS total FROM pending_events WHERE status = 'pending'"
        if include_dead:
            sql += " OR status = 'dead'"
        row = self._fetchone(sql)
        return int(row["total"]) if row else 0

    # ------------------------------------------------------------------ retention
    def prune_history(self, retention_days: int = 30, keep_rows: int = 1000) -> dict[str, int]:
        """Delete old logs, resolved errors, finished events and old trigger records so the
        database cannot grow forever. Open tickets and message mappings are never deleted."""
        days = max(1, int(retention_days))
        keep = max(100, int(keep_rows))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self._tx() as conn:
            logs = conn.execute(
                "DELETE FROM synchronization_logs WHERE created_at < ?", (cutoff,)
            ).rowcount
            logs += conn.execute(
                "DELETE FROM synchronization_logs WHERE id NOT IN "
                "(SELECT id FROM synchronization_logs ORDER BY id DESC LIMIT ?)", (keep,)
            ).rowcount
            errors = conn.execute(
                "DELETE FROM error_logs WHERE resolved = 1 AND created_at < ?", (cutoff,)
            ).rowcount
            events = conn.execute(
                "DELETE FROM pending_events WHERE status = 'done' AND updated_at < ?", (cutoff,)
            ).rowcount
            executions = conn.execute(
                "DELETE FROM trigger_executions WHERE executed_at < ?", (cutoff,)
            ).rowcount
            executions += conn.execute(
                "DELETE FROM trigger_executions WHERE id NOT IN "
                "(SELECT id FROM trigger_executions ORDER BY id DESC LIMIT ?)", (keep,)
            ).rowcount
            dashboard_sessions = conn.execute(
                "DELETE FROM dashboard_sessions WHERE expires_at < ?", (cutoff,)
            ).rowcount
        return {"sync_logs": logs, "error_logs": errors, "pending_events": events,
                "trigger_executions": executions, "dashboard_sessions": dashboard_sessions}

    # ------------------------------------------------------------------ statistics
    def get_stats(self) -> dict[str, Any]:
        def scalar(sql: str, params: tuple = ()) -> int:
            row = self._fetchone(sql, params)
            return int(list(row.values())[0]) if row else 0

        last_log = self._fetchone("SELECT MAX(created_at) AS value FROM synchronization_logs")
        last_message = self._fetchone("SELECT MAX(updated_at) AS value FROM message_mappings")
        last_sync = self.get_setting("last_successful_sync_at")
        candidates = [value for value in (
            last_log["value"] if last_log else None,
            last_message["value"] if last_message else None,
            last_sync,
        ) if value]
        return {
            "active_tickets": scalar(
                "SELECT COUNT(*) FROM channel_mappings WHERE status = 'active'"),
            "total_replicated": scalar(
                "SELECT COUNT(*) FROM channel_mappings WHERE status IN "
                "('active', 'paused', 'deleted_source', 'deleted_dest')"),
            "synchronized_messages": scalar(
                "SELECT COUNT(*) FROM message_mappings WHERE status IN ('synced', 'deleted')"),
            "active_triggers": self.count_active_triggers(),
            "failed_syncs": scalar(
                "SELECT COUNT(*) FROM pending_events WHERE status IN ('pending', 'dead')")
                + scalar("SELECT COUNT(*) FROM message_mappings WHERE status = 'failed'"),
            "duplicates_prevented": scalar(
                "SELECT COUNT(*) FROM synchronization_logs WHERE event_type = 'duplicate_prevented'"),
            "pending_retries": scalar(
                "SELECT COUNT(*) FROM pending_events WHERE status = 'pending'"),
            "unresolved_errors": scalar("SELECT COUNT(*) FROM error_logs WHERE resolved = 0"),
            "last_activity": max(candidates) if candidates else None,
            "last_successful_sync_at": last_sync,
        }
