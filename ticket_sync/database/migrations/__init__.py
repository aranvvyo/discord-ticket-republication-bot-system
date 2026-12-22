"""SQL migrations for the ticket replication database.

Each ``NNN_name.sql`` file is applied once, in numeric order. The applied version is stored in
``PRAGMA user_version``. Files use one statement per line, ending with ';'.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent


def available_migrations() -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        prefix = path.name.split("_", 1)[0]
        if prefix.isdigit():
            found.append((int(prefix), path))
    return found


def _statements(sql: str) -> list[str]:
    lines: list[str] = []
    for raw in sql.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(raw)
    joined = "\n".join(lines)
    return [part.strip() for part in joined.split(";\n") if part.strip()]


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Returns the schema version after the call."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for version, path in available_migrations():
        if version <= current:
            continue
        sql = path.read_text(encoding="utf-8")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {version}")
        current = version
    return current
