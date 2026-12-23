#!/usr/bin/env python3
"""Start the Discord Ticket Replication bot and the Admin Panel.

Usage:
    python run.py                  # bot + Admin Panel
    python run.py --dashboard-only # Admin Panel only (no Discord connection)
    python run.py --host 127.0.0.1 --port 3000

The existing announcement bot (``bot.py``) is separate and is not started by this script.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord  # noqa: E402

from logging_config import configure_logging  # noqa: E402
from ticket_sync.bot.discord_gateway import DiscordGateway  # noqa: E402
from ticket_sync.bot.main import TicketSyncBot  # noqa: E402
from ticket_sync.config.settings import (  # noqa: E402
    TicketSettings, TicketSettingsError, load_ticket_settings,
)
from ticket_sync.dashboard.app import create_app, serve_dashboard  # noqa: E402
from ticket_sync.database import TicketDatabase  # noqa: E402
from ticket_sync.database.models import seed_from_settings  # noqa: E402
from ticket_sync.services.sync_service import SyncService  # noqa: E402

log = logging.getLogger("ticket_sync.run")


def build_service(settings: TicketSettings, dashboard_only: bool = False):
    """Open the database and build the sync service (and bot client when needed)."""
    db = TicketDatabase(settings.database_path)
    db.open(seed_from_settings(settings))
    bot: Optional[TicketSyncBot] = None
    if dashboard_only:
        service = SyncService(db, settings, gateway=None)
        return db, service, None
    bot = TicketSyncBot(settings)
    gateway = DiscordGateway(bot)
    service = SyncService(db, settings, gateway)
    gateway.webhooks_enabled = lambda: service.runtime.use_webhooks
    bot.attach(service, gateway)
    return db, service, bot


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Discord Ticket Replication & Live Sync")
    parser.add_argument("--dashboard-only", action="store_true",
                        help="Start only the Admin Panel (no Discord connection).")
    parser.add_argument("--host", help="Dashboard bind address (overrides DASHBOARD_HOST).")
    parser.add_argument("--port", type=int, help="Dashboard port (overrides DASHBOARD_PORT).")
    args = parser.parse_args(argv)

    try:
        settings = load_ticket_settings()
    except TicketSettingsError as exc:
        print(f"Configuration error: {exc}")
        return 2

    configure_logging(
        settings.log_file,
        secrets=[value for value in (settings.bot_token, settings.dashboard_password) if value],
    )

    if not args.dashboard_only and not settings.bot_token:
        print("BOT_TOKEN (or TICKET_SYNC_BOT_TOKEN) is not set in .env.\n"
              "Set it, or run 'python run.py --dashboard-only' to open the Admin Panel without the bot.")
        return 2
    if not settings.dashboard_password:
        log.warning("DASHBOARD_PASSWORD is not set. The Admin Panel login is locked until you set it in .env.")
    elif len(settings.dashboard_password) < 16:
        log.warning("DASHBOARD_PASSWORD is shorter than 16 characters. Use a long random password.")

    host = args.host or settings.dashboard_host
    port = args.port or settings.dashboard_port
    db, service, bot = build_service(settings, dashboard_only=args.dashboard_only)
    app = create_app(service, settings)
    server, thread = serve_dashboard(app, host, port)
    log.info("Admin Panel: http://%s:%s", host, port)
    if host == "0.0.0.0":
        log.info("Admin Panel listens on all network interfaces (0.0.0.0). "
                 "Use a strong DASHBOARD_PASSWORD or set DASHBOARD_HOST=127.0.0.1.")

    if args.dashboard_only:
        try:
            thread.join()
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            db.close()
        return 0

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        service.set_loop(loop)  # Admin Panel requests must run on the bot event loop
        current = asyncio.current_task()

        def _stop(*_args) -> None:
            if current is not None and not current.done():
                current.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _stop)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            async with bot:  # type: ignore[union-attr]
                await bot.start(settings.bot_token)  # type: ignore[union-attr]
        except asyncio.CancelledError:
            log.info("Shutdown requested")
        except discord.PrivilegedIntentsRequired as exc:
            message = ("Discord rejected the login: the privileged intents Server Members and "
                       "Message Content are not enabled in the Discord Developer Portal. "
                       "Open the bot application -> Bot -> Privileged Gateway Intents, enable "
                       "Server Members Intent and Message Content Intent, save, then restart.")
            log.error("%s (%s)", message, exc)
            if bot is not None and bot.service is not None:
                bot.service.log.error("intents", message, detail=str(exc))
        except discord.LoginFailure:
            message = "Discord rejected the bot token. Check TICKET_SYNC_BOT_TOKEN in .env."
            log.error(message)
            if bot is not None and bot.service is not None:
                bot.service.log.error("auth", message)
        except Exception as exc:
            log.error("Bot stopped with an error: %s", exc)

    try:
        asyncio.run(runner())
    finally:
        server.shutdown()
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
