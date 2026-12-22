"""Environment-driven settings. Importing this module has no side effects (no files, no network)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from database import DELAY_CHOICES
from validators import MASS_HARD_LIMIT

DEFAULT_PREFIX = ","
# Roles that may open the panel and use every command, seeded into each server on first use.
DEFAULT_ADMIN_ROLE_IDS = (1552998371269017681, 1539827114239336586, 1539827114239336587)
# Global owners: full access in every server. Not editable from the panel.
DEFAULT_OWNER_USER_IDS = (975637404344004639, 1366824047534542910)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)  # never printed, never logged
    guild_id: int | None
    owner_ids: frozenset[int]
    default_prefix: str
    default_admin_role_ids: frozenset[int]
    default_delay: int
    max_campaign_members: int
    sqlite_path: Path
    generated_dir: Path
    backup_dir: Path
    backup_keep: int
    log_file: Path
    custom_emoji: bool
    mass_max_amount: int = 25


def _int(env: dict, key: str, default: int, minimum: int | None = None) -> int:
    raw = (env.get(key) or "").strip()
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be a whole number.") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} must be at least {minimum}.")
    return value


def _id_list(raw: str | None) -> list[int]:
    return [int(part) for part in (raw or "").split(",") if part.strip().isdigit()]


def load_settings(env: dict | None = None, *, load_env_file: bool = True) -> Settings:
    if load_env_file:
        load_dotenv()
    env = dict(os.environ if env is None else env)

    delay = _int(env, "DEFAULT_DELAY", 5)
    if delay not in DELAY_CHOICES:
        raise ConfigError("DEFAULT_DELAY must be one of 5, 10 or 15.")

    prefix = (env.get("DEFAULT_PREFIX") or DEFAULT_PREFIX).strip() or DEFAULT_PREFIX
    if len(prefix) > 5 or any(ch.isspace() for ch in prefix):
        raise ConfigError("DEFAULT_PREFIX must be 1–5 characters without spaces.")

    admin_roles = _id_list(env.get("DEFAULT_ADMIN_ROLE_IDS")) or list(DEFAULT_ADMIN_ROLE_IDS)
    owners = set(_id_list(env.get("OWNER_IDS"))) | set(DEFAULT_OWNER_USER_IDS)
    data_dir = Path(env.get("DATA_DIR") or "data")
    sqlite_path = Path(env.get("SQLITE_PATH") or data_dir / "announcements.sqlite3")
    guild_id = _int(env, "GUILD_ID", 0)

    return Settings(
        bot_token=(env.get("BOT_TOKEN") or "").strip(),
        guild_id=guild_id or None,
        owner_ids=frozenset(owners),
        default_prefix=prefix,
        default_admin_role_ids=frozenset(admin_roles),
        default_delay=delay,
        max_campaign_members=_int(env, "MAX_CAMPAIGN_MEMBERS", 5000, minimum=1),
        sqlite_path=sqlite_path,
        generated_dir=data_dir / "generated",
        backup_dir=Path(env.get("BACKUP_DIR") or data_dir / "backups"),
        backup_keep=_int(env, "BACKUP_KEEP", 14, minimum=1),
        log_file=Path(env.get("LOG_FILE") or "bot.log"),
        custom_emoji=(env.get("USE_CUSTOM_EMOJI") or "true").strip().lower() not in ("0", "false", "no", "off"),
        mass_max_amount=min(_int(env, "MASS_MAX_AMOUNT", 25, minimum=1), MASS_HARD_LIMIT),
    )
