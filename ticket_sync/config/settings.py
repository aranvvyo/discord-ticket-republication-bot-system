"""Environment-driven settings for the ticket replication system.

Importing this module has no side effects (no files, no network).
The bot token is never printed: the dataclass field uses ``repr=False``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Defaults requested in the project brief. Every value can be overridden in .env
# or in the Admin Panel (the panel stores its overrides in the SQLite database).
DEFAULTS = {
    "source_guild_id": 1570423192294522930,
    "source_category_id": 1570424592655188079,
    "dest_guild_id": 1576631655337037886,
    "dest_category_id": 1576631656171835475,
    "owner_user_id": 1366824047534542910,
    "owner_display_name": "Owner (Arnav)",
    "default_ticket_name": "w",
}

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


class TicketSettingsError(RuntimeError):
    """Raised when a configuration value is invalid."""


@dataclass(frozen=True)
class TicketSettings:
    bot_token: str = field(repr=False)  # never printed, never logged
    source_guild_id: int
    source_category_id: int
    dest_guild_id: int
    dest_category_id: int
    owner_user_id: int
    owner_display_name: str
    default_ticket_name: str
    database_path: Path
    log_file: Path
    generated_images_dir: Path
    dashboard_host: str
    dashboard_port: int
    dashboard_password: str = field(repr=False)
    secret_key: str = field(repr=False)
    session_hours: int
    retry_max_attempts: int
    retry_base_delay: float
    retry_max_delay: float
    max_attachment_mb: int
    log_retention_days: int = 30
    cookie_secure: bool = False


def _int(env: dict, key: str, default: int, minimum: int | None = None) -> int:
    raw = (env.get(key) or "").strip()
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise TicketSettingsError(f"{key} must be a whole number.") from None
    if minimum is not None and value < minimum:
        raise TicketSettingsError(f"{key} must be at least {minimum}.")
    return value


def _float(env: dict, key: str, default: float, minimum: float | None = None) -> float:
    raw = (env.get(key) or "").strip()
    if raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise TicketSettingsError(f"{key} must be a number.") from None
    if minimum is not None and value < minimum:
        raise TicketSettingsError(f"{key} must be at least {minimum}.")
    return value


def _bool(env: dict, key: str, default: bool = False) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if raw == "":
        return default
    return raw in ("1", "true", "yes", "on")


def load_ticket_settings(env: dict | None = None, *, load_env_file: bool = True) -> TicketSettings:
    if load_env_file:
        load_dotenv()
    env = dict(os.environ if env is None else env)

    token = (env.get("TICKET_SYNC_BOT_TOKEN") or env.get("BOT_TOKEN") or "").strip()
    data_dir = Path(env.get("DATA_DIR") or "data")
    database_path = Path(env.get("TICKET_DATABASE_PATH") or data_dir / "ticket_sync.sqlite3")
    log_file = Path(env.get("TICKET_LOG_FILE") or "ticket_sync.log")
    images_dir = Path(env.get("TICKET_IMAGES_DIR") or PACKAGE_ROOT / "storage" / "generated_images")

    password = env.get("DASHBOARD_PASSWORD") or ""
    secret_key = env.get("DASHBOARD_SECRET_KEY") or ""
    if not secret_key:
        # Random per process: sessions survive restarts only when the key is configured.
        secret_key = os.urandom(32).hex()

    return TicketSettings(
        bot_token=token,
        source_guild_id=_int(env, "SOURCE_GUILD_ID", DEFAULTS["source_guild_id"], minimum=1),
        source_category_id=_int(env, "SOURCE_CATEGORY_ID", DEFAULTS["source_category_id"], minimum=1),
        dest_guild_id=_int(env, "DESTINATION_GUILD_ID", DEFAULTS["dest_guild_id"], minimum=1),
        dest_category_id=_int(env, "DESTINATION_CATEGORY_ID", DEFAULTS["dest_category_id"], minimum=1),
        owner_user_id=_int(env, "OWNER_USER_ID", DEFAULTS["owner_user_id"], minimum=1),
        owner_display_name=(env.get("OWNER_DISPLAY_NAME") or DEFAULTS["owner_display_name"]).strip()
        or DEFAULTS["owner_display_name"],
        default_ticket_name=(env.get("DEFAULT_TICKET_NAME") or DEFAULTS["default_ticket_name"]).strip()
        or DEFAULTS["default_ticket_name"],
        database_path=database_path,
        log_file=log_file,
        generated_images_dir=images_dir,
        dashboard_host=(env.get("DASHBOARD_HOST") or "0.0.0.0").strip(),
        dashboard_port=_int(env, "DASHBOARD_PORT", 3000, minimum=1),
        dashboard_password=password,
        secret_key=secret_key,
        session_hours=_int(env, "DASHBOARD_SESSION_HOURS", 12, minimum=1),
        retry_max_attempts=_int(env, "RETRY_MAX_ATTEMPTS", 5, minimum=1),
        retry_base_delay=_float(env, "RETRY_BASE_DELAY", 5.0, minimum=0.0),
        retry_max_delay=_float(env, "RETRY_MAX_DELAY", 300.0, minimum=0.0),
        max_attachment_mb=_int(env, "MAX_ATTACHMENT_MB", 8, minimum=1),
        log_retention_days=_int(env, "LOG_RETENTION_DAYS", 30, minimum=1),
        cookie_secure=_bool(env, "DASHBOARD_COOKIE_SECURE", False),
    )
