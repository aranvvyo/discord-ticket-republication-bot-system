"""SQLite persistence for announcement campaigns and per-recipient delivery state.

Design notes
------------
* One connection, guarded by a lock. Async methods run the blocking SQLite call in
  a worker thread (``asyncio.to_thread``), so the Discord event loop never waits on disk.
* Every state change runs inside ``BEGIN IMMEDIATE``. Claiming a recipient is therefore
  atomic: two workers cannot claim the same row, and a crash never leaves half a change.
* A recipient row is the unit of delivery. ``(campaign_id, user_id)`` is the primary key,
  so one campaign cannot produce two rows for one member.
* Schema changes are numbered migrations tracked in ``PRAGMA user_version``. The original
  (version 0) schema is migrated in place and a backup file is written first.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

log = logging.getLogger("announcement.database")

SCHEMA_VERSION = 4
CAMPAIGN_STATES = ("draft", "queued", "running", "paused", "completed", "cancelled")
RECIPIENT_STATES = ("pending", "sending", "sent", "failed", "uncertain", "skipped")
DELAY_CHOICES = (5, 10, 15)
# A recipient whose content was already sent, is being sent, or is uncertain is never sent again.
ALREADY_ATTEMPTED = ("sent", "sending", "uncertain")
INTERRUPTED_REASON = "Bot stopped during this delivery attempt. Not resent to avoid a duplicate DM."
CANCELLED_REASON = "Campaign cancelled by an administrator."
DUPLICATE_REASON = "Identical announcement was already delivered or attempted for this member."

_SCHEMA_V1 = (
    """CREATE TABLE campaigns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        admin_id INTEGER NOT NULL,
        audience TEXT NOT NULL CHECK (audience IN ('everyone', 'role')),
        role_id INTEGER,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        footer TEXT,
        color TEXT NOT NULL DEFAULT '#20C879',
        image_path TEXT,
        content_hash TEXT NOT NULL,
        delay_seconds INTEGER NOT NULL DEFAULT 5 CHECK (delay_seconds IN (5, 10, 15)),
        status TEXT NOT NULL CHECK (status IN ('draft', 'queued', 'running', 'paused', 'completed', 'cancelled')),
        total_recipients INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        started_at TEXT,
        completed_at TEXT,
        cancelled_at TEXT,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX idx_campaigns_guild ON campaigns(guild_id, id DESC)",
    "CREATE INDEX idx_campaigns_status ON campaigns(status, id)",
    """CREATE TABLE recipients (
        campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped')),
        attempts INTEGER NOT NULL DEFAULT 0,
        attempted_at TEXT,
        completed_at TEXT,
        failure_reason TEXT,
        PRIMARY KEY (campaign_id, user_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX idx_recipients_pending ON recipients(campaign_id, status, user_id)",
    """CREATE TABLE delivery_dedup (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (guild_id, user_id, content_hash)
    ) WITHOUT ROWID""",
)

_SCHEMA_V2 = (
    """CREATE TABLE guild_settings (
        guild_id INTEGER PRIMARY KEY,
        prefix TEXT NOT NULL DEFAULT ',' CHECK (length(prefix) BETWEEN 1 AND 5),
        admin_role_ids TEXT NOT NULL DEFAULT '[]',
        owner_role_ids TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL
    )""",
)

# Additive: ping toggle, copied-message attachments (JSON list of file paths) and the source link.
_SCHEMA_V3 = (
    "ALTER TABLE campaigns ADD COLUMN ping INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE campaigns ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE campaigns ADD COLUMN source_url TEXT",
)

# Additive: announcement format ('image' | 'text' | 'youtube') and the two link-button URLs.
_SCHEMA_V4 = (
    "ALTER TABLE campaigns ADD COLUMN format TEXT NOT NULL DEFAULT 'image'",
    "ALTER TABLE campaigns ADD COLUMN youtube_url TEXT",
    "ALTER TABLE campaigns ADD COLUMN announcement_url TEXT",
)

ANNOUNCEMENT_FORMATS = ("image", "text", "youtube")

# Copies the original (version 0) tables into the version 1 layout.
_LEGACY_COPY = (
    """INSERT INTO campaigns (id, guild_id, admin_id, audience, role_id, title, message, footer, color,
        image_path, content_hash, delay_seconds, status, total_recipients, created_at, started_at,
        completed_at, cancelled_at, updated_at)
    SELECT c.id, c.guild_id, c.created_by,
        CASE WHEN c.audience IN ('everyone', 'role') THEN c.audience ELSE 'everyone' END,
        c.role_id, c.title, c.message, NULL, COALESCE(c.color, '#20C879'), c.image_path, c.content_hash,
        CASE WHEN c.delay_seconds IN (5, 10, 15) THEN c.delay_seconds ELSE 5 END,
        CASE WHEN c.state IN ('queued', 'running', 'paused', 'completed', 'cancelled') THEN c.state ELSE 'completed' END,
        (SELECT COUNT(*) FROM legacy_recipients r WHERE r.campaign_id = c.id),
        c.created_at, NULL,
        CASE WHEN c.state = 'completed' THEN c.updated_at END,
        CASE WHEN c.state = 'cancelled' THEN c.updated_at END,
        c.updated_at
    FROM legacy_campaigns c""",
    """INSERT INTO recipients (campaign_id, user_id, status, attempts, attempted_at, completed_at, failure_reason)
    SELECT r.campaign_id, r.user_id,
        CASE WHEN r.status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped') THEN r.status ELSE 'uncertain' END,
        CASE WHEN r.attempted_at IS NULL THEN 0 ELSE 1 END,
        r.attempted_at, r.completed_at, r.error
    FROM legacy_recipients r JOIN campaigns c ON c.id = r.campaign_id""",
    """INSERT INTO delivery_dedup (guild_id, user_id, content_hash, campaign_id, status, updated_at)
    SELECT d.guild_id, d.user_id, d.content_hash, d.campaign_id, d.status, d.updated_at
    FROM legacy_delivery_dedup d JOIN campaigns c ON c.id = d.campaign_id""",
)

# action -> (allowed current states, new state)
_TRANSITIONS = {
    "pause": (("queued", "running"), "paused"),
    "resume": (("paused",), "queued"),
    "cancel": (("queued", "running", "paused"), "cancelled"),
}


def _campaign_dict(row) -> dict:
    data = dict(row)
    try:
        data["attachments"] = [str(p) for p in json.loads(data.get("attachments") or "[]")]
    except (TypeError, ValueError):
        data["attachments"] = []
    data["ping"] = bool(data.get("ping"))
    return data


def _settings_row(row) -> dict:
    return {
        "guild_id": row["guild_id"],
        "prefix": row["prefix"],
        "admin_role_ids": json.loads(row["admin_role_ids"]),
        "owner_role_ids": json.loads(row["owner_role_ids"]),
    }


def _copy_settings(settings: dict) -> dict:
    return {**settings, "admin_role_ids": list(settings["admin_role_ids"]),
            "owner_role_ids": list(settings["owner_role_ids"])}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def content_fingerprint(title: str, message: str, footer: Optional[str], *, format: str = "image",
                        youtube_url: Optional[str] = None, announcement_url: Optional[str] = None) -> str:
    """Stable fingerprint of the announcement, used for cross-campaign duplicate checks.

    Image announcements keep the original three-part fingerprint, so existing hashes stay valid.
    Other formats add their own parts, so the same text sent as plain text or with a different
    YouTube link is a different announcement.
    """
    parts = [title, message, footer or ""]
    if format != "image":
        parts += [format, youtube_url or "", announcement_url or ""]
    normalized = "\0".join(unicodedata.normalize("NFC", p).strip().casefold() for p in parts)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ClaimResult:
    kind: str  # "claimed" | "empty" | "stopped"
    user_id: Optional[int] = None
    attempts: int = 0


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = threading.RLock()
        # Guild settings are read on every prefix check, so they are served from memory.
        # Safe because exactly one process owns the database (see README).
        self._settings_cache: dict[int, dict] = {}

    # ----------------------------------------------------------------- lifecycle
    async def open(self) -> None:
        await asyncio.to_thread(self._open_sync)

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _open_sync(self) -> None:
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
                self._migrate()
            except BaseException:
                conn.close()
                self._conn = None
                raise

    def _close_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not open. Call open() first.")
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._require()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    async def _run(self, fn, /, *args: Any, **kwargs: Any) -> Any:
        def call():
            with self._lock:
                return fn(*args, **kwargs)
        return await asyncio.to_thread(call)

    # ----------------------------------------------------------------- migrations
    def _migrate(self) -> None:
        version = self._require().execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than this bot ({SCHEMA_VERSION})."
            )
        if version == 0:
            self._migrate_to_v1()
            version = 1
        if version == 1:
            self._migrate_to_v2()
            version = 2
        if version == 2:
            self._migrate_to_v3()
            version = 3
        if version == 3:
            self._migrate_to_v4()
        log.info("Database schema is at version %s", self.schema_version())

    def _migrate_to_v1(self) -> None:
        conn = self._require()
        legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='campaigns'"
        ).fetchone() is not None
        if legacy:
            self._write_pre_migration_backup()
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self._tx() as tx:
                if legacy:
                    tx.execute("ALTER TABLE campaigns RENAME TO legacy_campaigns")
                    tx.execute("ALTER TABLE recipients RENAME TO legacy_recipients")
                    tx.execute("ALTER TABLE delivery_dedup RENAME TO legacy_delivery_dedup")
                for statement in _SCHEMA_V1:
                    tx.execute(statement)
                if legacy:
                    for statement in _LEGACY_COPY:
                        tx.execute(statement)
                    tx.execute("DROP TABLE legacy_recipients")
                    tx.execute("DROP TABLE legacy_delivery_dedup")
                    tx.execute("DROP TABLE legacy_campaigns")
                tx.execute("PRAGMA user_version=1")
        finally:
            conn.execute("PRAGMA foreign_keys=ON")
        log.info("Migrated to schema 1 (legacy data copied: %s)", legacy)

    def _migrate_to_v2(self) -> None:
        """Additive only: adds the guild_settings table, existing rows are untouched."""
        with self._tx() as tx:
            for statement in _SCHEMA_V2:
                tx.execute(statement)
            tx.execute("PRAGMA user_version=2")
        log.info("Migrated to schema 2 (guild settings)")

    def _migrate_to_v3(self) -> None:
        """Additive only: new campaign columns with safe defaults."""
        with self._tx() as tx:
            existing = {row[1] for row in tx.execute("PRAGMA table_info(campaigns)")}
            for statement in _SCHEMA_V3:
                column = statement.split("ADD COLUMN ")[1].split()[0]
                if column not in existing:  # safe to re-run after a partial or simulated downgrade
                    tx.execute(statement)
            tx.execute("PRAGMA user_version=3")
        log.info("Migrated to schema 3 (ping, attachments, source link)")

    def _migrate_to_v4(self) -> None:
        """Additive only: announcement format and link-button columns with safe defaults."""
        with self._tx() as tx:
            existing = {row[1] for row in tx.execute("PRAGMA table_info(campaigns)")}
            for statement in _SCHEMA_V4:
                column = statement.split("ADD COLUMN ")[1].split()[0]
                if column not in existing:
                    tx.execute(statement)
            tx.execute("PRAGMA user_version=4")
        log.info("Migrated to schema 4 (announcement formats, YouTube and announcement links)")

    def _write_pre_migration_backup(self) -> None:
        target = self.path.with_name(self.path.stem + ".pre-v1.bak.sqlite3")
        if target.exists():
            return
        dst = sqlite3.connect(str(target))
        try:
            self._require().backup(dst)
        finally:
            dst.close()
        log.info("Wrote pre-migration backup to %s", target.name)

    async def ping(self) -> float:
        """Round-trip time of one trivial query, in milliseconds (used by the ping command)."""
        def probe() -> float:
            started = time.perf_counter()
            self._require().execute("SELECT 1").fetchone()
            return (time.perf_counter() - started) * 1000
        return await self._run(probe)

    def schema_version(self) -> int:
        return self._require().execute("PRAGMA user_version").fetchone()[0]

    # ----------------------------------------------------------------- guild settings
    async def get_guild_settings(self, guild_id: int, default_prefix: str,
                                 default_admin_roles: Iterable[int]) -> dict:
        """Settings for one server. The row is created with defaults on first use."""
        cached = self._settings_cache.get(guild_id)
        if cached is not None:
            return _copy_settings(cached)
        settings = await self._run(self._get_settings_sync, guild_id, default_prefix,
                                   sorted(set(default_admin_roles)))
        self._settings_cache[guild_id] = settings
        return _copy_settings(settings)

    def _get_settings_sync(self, guild_id, default_prefix, default_admin_roles) -> dict:
        row = self._require().execute(
            "SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)
        ).fetchone()
        if row is None:
            with self._tx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO guild_settings (guild_id, prefix, admin_role_ids, owner_role_ids, updated_at) "
                    "VALUES (?, ?, ?, '[]', ?)",
                    (guild_id, default_prefix, json.dumps(default_admin_roles), utc_now()),
                )
            row = self._require().execute(
                "SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)
            ).fetchone()
        return _settings_row(row)

    async def update_guild_settings(self, guild_id: int, default_prefix: str,
                                    default_admin_roles: Iterable[int], **fields: Any) -> dict:
        """Change prefix, admin_role_ids or owner_role_ids for one server."""
        allowed = {"prefix", "admin_role_ids", "owner_role_ids"}
        if not set(fields) <= allowed:
            raise ValueError(f"Unsupported settings: {set(fields) - allowed}")
        if "prefix" in fields and not (1 <= len(fields["prefix"]) <= 5):
            raise ValueError("prefix must be 1-5 characters")
        await self.get_guild_settings(guild_id, default_prefix, default_admin_roles)  # ensure row exists
        settings = await self._run(self._update_settings_sync, guild_id, fields)
        self._settings_cache[guild_id] = settings
        return _copy_settings(settings)

    def _update_settings_sync(self, guild_id, fields) -> dict:
        values = {}
        for key, value in fields.items():
            values[key] = json.dumps(sorted({int(v) for v in value})) if key.endswith("_role_ids") else value
        with self._tx() as conn:
            assignments = ", ".join(f"{column}=?" for column in values)
            conn.execute(
                f"UPDATE guild_settings SET {assignments}, updated_at=? WHERE guild_id=?",
                (*values.values(), utc_now(), guild_id),
            )
        row = self._require().execute("SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,)).fetchone()
        return _settings_row(row)

    # ----------------------------------------------------------------- campaigns
    async def create_draft(self, *, guild_id: int, admin_id: int, audience: str,
                           role_id: Optional[int], title: str, message: str,
                           footer: Optional[str], color: str, delay_seconds: int,
                           member_ids: list[int], ping: bool = False,
                           source_url: Optional[str] = None, format: str = "image",
                           youtube_url: Optional[str] = None,
                           announcement_url: Optional[str] = None) -> int:
        return await self._run(
            self._create_draft_sync, guild_id=guild_id, admin_id=admin_id, audience=audience,
            role_id=role_id, title=title, message=message, footer=footer, color=color,
            delay_seconds=delay_seconds, member_ids=member_ids, ping=ping, source_url=source_url,
            format=format, youtube_url=youtube_url, announcement_url=announcement_url,
        )

    def _create_draft_sync(self, *, guild_id, admin_id, audience, role_id, title, message,
                           footer, color, delay_seconds, member_ids, ping=False, source_url=None,
                           format="image", youtube_url=None, announcement_url=None) -> int:
        if delay_seconds not in DELAY_CHOICES:
            raise ValueError(f"delay_seconds must be one of {DELAY_CHOICES}")
        if format not in ANNOUNCEMENT_FORMATS:
            raise ValueError(f"format must be one of {ANNOUNCEMENT_FORMATS}")
        if format == "youtube" and not youtube_url:
            raise ValueError("A YouTube announcement needs a youtube_url")
        members = sorted({int(m) for m in member_ids})
        now = utc_now()
        with self._tx() as conn:
            cursor = conn.execute(
                """INSERT INTO campaigns (guild_id, admin_id, audience, role_id, title, message, footer,
                   color, image_path, content_hash, delay_seconds, status, total_recipients,
                   created_at, updated_at, ping, source_url, format, youtube_url, announcement_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (guild_id, admin_id, audience, role_id, title, message, footer, color,
                 content_fingerprint(title, message, footer, format=format, youtube_url=youtube_url,
                                     announcement_url=announcement_url),
                 delay_seconds, len(members), now, now,
                 1 if ping else 0, source_url, format, youtube_url, announcement_url),
            )
            campaign_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT INTO recipients (campaign_id, user_id, status) VALUES (?, ?, 'pending')",
                [(campaign_id, member) for member in members],
            )
        return campaign_id

    async def activate_draft(self, guild_id: int, campaign_id: int, image_path: Optional[str]) -> bool:
        """Attach the rendered image (None for text and YouTube formats) and queue the draft."""
        return await self._run(self._activate_draft_sync, guild_id, campaign_id, image_path)

    def _activate_draft_sync(self, guild_id, campaign_id, image_path) -> bool:
        now = utc_now()
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE campaigns SET status='queued', image_path=?, updated_at=? "
                "WHERE id=? AND guild_id=? AND status='draft'",
                (image_path, now, campaign_id, guild_id),
            )
            return cursor.rowcount == 1

    async def delete_draft(self, guild_id: int, campaign_id: int) -> bool:
        return await self._run(self._delete_draft_sync, guild_id, campaign_id)

    def _delete_draft_sync(self, guild_id, campaign_id) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM campaigns WHERE id=? AND guild_id=? AND status='draft'",
                (campaign_id, guild_id),
            )
            return cursor.rowcount == 1

    async def get_campaign(self, guild_id: int, campaign_id: int) -> Optional[dict]:
        return await self._run(self._get_campaign_sync, guild_id, campaign_id)

    def _get_campaign_sync(self, guild_id, campaign_id) -> Optional[dict]:
        row = self._require().execute(
            "SELECT * FROM campaigns WHERE id=? AND guild_id=?", (campaign_id, guild_id)
        ).fetchone()
        return _campaign_dict(row) if row else None

    async def list_campaigns(self, guild_id: int, limit: int = 10) -> list[dict]:
        return await self._run(self._list_campaigns_sync, guild_id, limit)

    def _list_campaigns_sync(self, guild_id, limit) -> list[dict]:
        rows = self._require().execute(
            "SELECT * FROM campaigns WHERE guild_id=? AND status<>'draft' ORDER BY id DESC LIMIT ?",
            (guild_id, int(limit)),
        ).fetchall()
        return [_campaign_dict(r) for r in rows]

    async def active_campaign(self, guild_id: int) -> Optional[dict]:
        return await self._run(self._active_campaign_sync, guild_id)

    def _active_campaign_sync(self, guild_id) -> Optional[dict]:
        row = self._require().execute(
            "SELECT * FROM campaigns WHERE guild_id=? AND status IN ('queued','running','paused') "
            "ORDER BY id DESC LIMIT 1",
            (guild_id,),
        ).fetchone()
        return _campaign_dict(row) if row else None

    async def campaign_counts(self, campaign_id: int) -> dict[str, int]:
        return await self._run(self._campaign_counts_sync, campaign_id)

    def _campaign_counts_sync(self, campaign_id) -> dict[str, int]:
        counts = {state: 0 for state in RECIPIENT_STATES}
        rows = self._require().execute(
            "SELECT status, COUNT(*) AS n FROM recipients WHERE campaign_id=? GROUP BY status",
            (campaign_id,),
        ).fetchall()
        for row in rows:
            counts[row["status"]] = row["n"]
        return counts

    async def failure_reasons(self, campaign_id: int, limit: int = 5) -> list[tuple[str, int]]:
        return await self._run(self._failure_reasons_sync, campaign_id, limit)

    def _failure_reasons_sync(self, campaign_id, limit) -> list[tuple[str, int]]:
        rows = self._require().execute(
            "SELECT failure_reason, COUNT(*) AS n FROM recipients "
            "WHERE campaign_id=? AND status IN ('failed','uncertain','skipped') "
            "AND failure_reason IS NOT NULL GROUP BY failure_reason ORDER BY n DESC LIMIT ?",
            (campaign_id, int(limit)),
        ).fetchall()
        return [(r["failure_reason"], r["n"]) for r in rows]

    async def transition(self, guild_id: int, campaign_id: int, action: str) -> Optional[str]:
        """Apply pause / resume / cancel. Returns the new status, or None if not allowed."""
        if action not in _TRANSITIONS:
            raise ValueError(f"Unknown action: {action}")
        return await self._run(self._transition_sync, guild_id, campaign_id, action)

    def _transition_sync(self, guild_id, campaign_id, action) -> Optional[str]:
        allowed_from, new_status = _TRANSITIONS[action]
        now = utc_now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT status FROM campaigns WHERE id=? AND guild_id=?", (campaign_id, guild_id)
            ).fetchone()
            if row is None or row["status"] not in allowed_from:
                return None
            cancelled_at = now if new_status == "cancelled" else None
            conn.execute(
                "UPDATE campaigns SET status=?, updated_at=?, cancelled_at=COALESCE(?, cancelled_at) "
                "WHERE id=?",
                (new_status, now, cancelled_at, campaign_id),
            )
            if new_status == "cancelled":
                conn.execute(
                    "UPDATE recipients SET status='skipped', completed_at=?, failure_reason=? "
                    "WHERE campaign_id=? AND status='pending'",
                    (now, CANCELLED_REASON, campaign_id),
                )
            return new_status

    async def update_draft(self, guild_id: int, campaign_id: int, **fields) -> bool:
        """Edit a draft's text, colour or delay. Only drafts can be edited."""
        allowed = {"title", "message", "footer", "color", "delay_seconds", "ping", "attachments",
                   "youtube_url", "announcement_url"}
        if not set(fields) <= allowed:
            raise ValueError(f"Unsupported draft fields: {set(fields) - allowed}")
        if "delay_seconds" in fields and fields["delay_seconds"] not in DELAY_CHOICES:
            raise ValueError(f"delay_seconds must be one of {DELAY_CHOICES}")
        fields = dict(fields)
        if "ping" in fields:
            fields["ping"] = 1 if fields["ping"] else 0
        if "attachments" in fields:
            fields["attachments"] = json.dumps([str(p) for p in fields["attachments"]])
        return await self._run(self._update_draft_sync, guild_id, campaign_id, fields)

    def _update_draft_sync(self, guild_id, campaign_id, fields) -> bool:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT title, message, footer, format, youtube_url, announcement_url FROM campaigns "
                "WHERE id=? AND guild_id=? AND status='draft'",
                (campaign_id, guild_id),
            ).fetchone()
            if row is None:
                return False
            merged = {key: row[key] for key in ("title", "message", "footer", "format",
                                                "youtube_url", "announcement_url")}
            merged.update({k: v for k, v in fields.items() if k in merged})
            assignments = ", ".join(f"{column}=?" for column in fields)
            conn.execute(
                f"UPDATE campaigns SET {assignments}, content_hash=?, updated_at=? WHERE id=?",
                (*fields.values(),
                 content_fingerprint(merged["title"], merged["message"], merged["footer"],
                                     format=merged["format"], youtube_url=merged["youtube_url"],
                                     announcement_url=merged["announcement_url"]),
                 utc_now(), campaign_id),
            )
            return True

    async def existing_campaign_ids(self, ids: Iterable[int]) -> set[int]:
        """Which of these campaign IDs still exist (used to sweep orphaned copied attachments)."""
        wanted = sorted({int(i) for i in ids})
        if not wanted:
            return set()
        return await self._run(self._existing_ids_sync, wanted)

    def _existing_ids_sync(self, wanted) -> set[int]:
        marks = ",".join("?" for _ in wanted)
        rows = self._require().execute(f"SELECT id FROM campaigns WHERE id IN ({marks})", wanted).fetchall()
        return {int(r["id"]) for r in rows}

    async def purge_stale_drafts(self, older_than_hours: int = 24) -> int:
        """Remove drafts abandoned before confirmation. Drafts are never delivered."""
        return await self._run(self._purge_drafts_sync, older_than_hours)

    def _purge_drafts_sync(self, older_than_hours) -> int:
        cutoff = datetime.now(timezone.utc).timestamp() - older_than_hours * 3600
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
        with self._tx() as conn:
            return conn.execute(
                "DELETE FROM campaigns WHERE status='draft' AND created_at < ?", (cutoff_iso,)
            ).rowcount

    async def set_delay(self, guild_id: int, campaign_id: int, seconds: int) -> bool:
        if seconds not in DELAY_CHOICES:
            raise ValueError(f"seconds must be one of {DELAY_CHOICES}")
        return await self._run(self._set_delay_sync, guild_id, campaign_id, seconds)

    def _set_delay_sync(self, guild_id, campaign_id, seconds) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE campaigns SET delay_seconds=?, updated_at=? WHERE id=? AND guild_id=? "
                "AND status IN ('queued','running','paused')",
                (seconds, utc_now(), campaign_id, guild_id),
            )
            return cursor.rowcount == 1

    # ----------------------------------------------------------------- delivery
    async def next_runnable_campaign(self) -> Optional[dict]:
        return await self._run(self._next_runnable_sync)

    def _next_runnable_sync(self) -> Optional[dict]:
        row = self._require().execute(
            "SELECT * FROM campaigns WHERE status IN ('queued','running') ORDER BY id LIMIT 1"
        ).fetchone()
        return _campaign_dict(row) if row else None

    async def claim_next_recipient(self, campaign_id: int) -> ClaimResult:
        """Atomically pick the next pending member and mark them as being sent.

        Members whose identical content was already attempted are marked skipped in the
        same transaction. When nothing is left, the campaign is completed.
        """
        return await self._run(self._claim_sync, campaign_id)

    def _claim_sync(self, campaign_id: int) -> ClaimResult:
        with self._tx() as conn:
            campaign = conn.execute(
                "SELECT guild_id, content_hash, status FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
            if campaign is None or campaign["status"] not in ("queued", "running"):
                return ClaimResult("stopped")
            now = utc_now()
            while True:
                row = conn.execute(
                    "SELECT user_id FROM recipients WHERE campaign_id=? AND status='pending' "
                    "ORDER BY user_id LIMIT 1",
                    (campaign_id,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "UPDATE campaigns SET status='completed', completed_at=?, updated_at=? "
                        "WHERE id=? AND status IN ('queued','running')",
                        (now, now, campaign_id),
                    )
                    return ClaimResult("empty")
                user_id = row["user_id"]
                previous = conn.execute(
                    "SELECT status FROM delivery_dedup WHERE guild_id=? AND user_id=? AND content_hash=?",
                    (campaign["guild_id"], user_id, campaign["content_hash"]),
                ).fetchone()
                if previous is not None and previous["status"] in ALREADY_ATTEMPTED:
                    conn.execute(
                        "UPDATE recipients SET status='skipped', completed_at=?, failure_reason=? "
                        "WHERE campaign_id=? AND user_id=? AND status='pending'",
                        (now, DUPLICATE_REASON, campaign_id, user_id),
                    )
                    continue
                conn.execute(
                    "INSERT INTO delivery_dedup (guild_id, user_id, content_hash, campaign_id, status, updated_at) "
                    "VALUES (?, ?, ?, ?, 'sending', ?) "
                    "ON CONFLICT(guild_id, user_id, content_hash) DO UPDATE SET "
                    "campaign_id=excluded.campaign_id, status='sending', updated_at=excluded.updated_at",
                    (campaign["guild_id"], user_id, campaign["content_hash"], campaign_id, now),
                )
                cursor = conn.execute(
                    "UPDATE recipients SET status='sending', attempts=attempts+1, attempted_at=?, "
                    "failure_reason=NULL WHERE campaign_id=? AND user_id=? AND status='pending'",
                    (now, campaign_id, user_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Recipient changed state during claim; transaction aborted.")
                conn.execute(
                    "UPDATE campaigns SET status='running', started_at=COALESCE(started_at, ?), updated_at=? "
                    "WHERE id=? AND status='queued'",
                    (now, now, campaign_id),
                )
                attempts = conn.execute(
                    "SELECT attempts FROM recipients WHERE campaign_id=? AND user_id=?",
                    (campaign_id, user_id),
                ).fetchone()["attempts"]
                return ClaimResult("claimed", user_id, attempts)

    async def finish_recipient(self, campaign_id: int, user_id: int, status: str,
                               reason: Optional[str]) -> bool:
        """Record the final outcome of an attempt. Only a row in 'sending' can be finished."""
        if status not in ("sent", "failed", "uncertain"):
            raise ValueError(f"Invalid final status: {status}")
        return await self._run(self._finish_sync, campaign_id, user_id, status, reason)

    def _finish_sync(self, campaign_id, user_id, status, reason) -> bool:
        now = utc_now()
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE recipients SET status=?, completed_at=?, failure_reason=? "
                "WHERE campaign_id=? AND user_id=? AND status='sending'",
                (status, now, reason, campaign_id, user_id),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "UPDATE delivery_dedup SET status=?, updated_at=? WHERE campaign_id=? AND user_id=?",
                (status, now, campaign_id, user_id),
            )
            return True

    async def requeue_recipient(self, campaign_id: int, user_id: int, reason: str) -> bool:
        """Return a recipient to pending after a rate-limit rejection (Discord did not accept it)."""
        return await self._run(self._requeue_sync, campaign_id, user_id, reason)

    def _requeue_sync(self, campaign_id, user_id, reason) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE recipients SET status='pending', failure_reason=? "
                "WHERE campaign_id=? AND user_id=? AND status='sending'",
                (reason, campaign_id, user_id),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "UPDATE delivery_dedup SET status='failed', updated_at=? WHERE campaign_id=? AND user_id=?",
                (utc_now(), campaign_id, user_id),
            )
            return True

    async def recover_interrupted(self) -> dict[str, int]:
        """Run once at startup. Attempts left 'sending' by a crash become 'uncertain' and
        are never resent; running campaigns return to the queue and keep their progress."""
        return await self._run(self._recover_sync)

    def _recover_sync(self) -> dict[str, int]:
        now = utc_now()
        with self._tx() as conn:
            recipients = conn.execute(
                "UPDATE recipients SET status='uncertain', completed_at=?, failure_reason=? "
                "WHERE status='sending'",
                (now, INTERRUPTED_REASON),
            ).rowcount
            conn.execute(
                "UPDATE delivery_dedup SET status='uncertain', updated_at=? WHERE status='sending'",
                (now,),
            )
            campaigns = conn.execute(
                "UPDATE campaigns SET status='queued', updated_at=? WHERE status='running'", (now,)
            ).rowcount
        if recipients or campaigns:
            log.warning("Startup recovery: %s uncertain recipient(s), %s campaign(s) re-queued",
                        recipients, campaigns)
        return {"recipients": recipients, "campaigns": campaigns}

    # ----------------------------------------------------------------- backups
    async def backup(self, directory: str | Path, keep: int = 14) -> Path:
        return await self._run(self._backup_sync, Path(directory), keep)

    def _backup_sync(self, directory: Path, keep: int) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = directory / f"announcements-{stamp}.sqlite3"
        dst = sqlite3.connect(str(target))
        try:
            self._require().backup(dst)
        finally:
            dst.close()
        existing = sorted(directory.glob("announcements-*.sqlite3"))
        for old in existing[:-keep] if keep > 0 else []:
            old.unlink(missing_ok=True)
        log.info("Database backup written: %s", target.name)
        return target
