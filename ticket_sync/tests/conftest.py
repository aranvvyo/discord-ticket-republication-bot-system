"""Shared fixtures for the ticket sync tests."""
from __future__ import annotations

import pytest

from ticket_sync.config.settings import TicketSettings
from ticket_sync.database import TicketDatabase
from ticket_sync.database.models import seed_from_settings
from ticket_sync.services.sync_service import SyncService
from ticket_sync.tests.fakes import FakeGateway

TEST_TOKEN = "test-bot-token-abcdefghijklmnop.qrst.uvwxyzabcdefghijklmnop"
TEST_PASSWORD = "panel-secret-pw-123"


@pytest.fixture
def ticket_settings(tmp_path):
    return TicketSettings(
        bot_token=TEST_TOKEN,
        source_guild_id=1001, source_category_id=1002,
        dest_guild_id=2001, dest_category_id=2002,
        owner_user_id=5005, owner_display_name="Owner (Arnav)", default_ticket_name="w",
        database_path=tmp_path / "tickets.sqlite3",
        log_file=tmp_path / "ticket_sync.log",
        generated_images_dir=tmp_path / "images",
        dashboard_host="127.0.0.1", dashboard_port=3000,
        dashboard_password=TEST_PASSWORD, secret_key="s" * 40, session_hours=12,
        retry_max_attempts=3, retry_base_delay=0.0, retry_max_delay=0.0, max_attachment_mb=8,
    )


@pytest.fixture
def db(ticket_settings):
    database = TicketDatabase(ticket_settings.database_path)
    database.open(seed_from_settings(ticket_settings))
    yield database
    database.close()


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def service(db, ticket_settings, gateway):
    return SyncService(db, ticket_settings, gateway)


async def no_sleep(_seconds):
    return None


@pytest.fixture
def instant_sleep(monkeypatch):
    """Make asyncio.sleep instant so delay tests stay fast."""
    import asyncio
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args, **kwargs):
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
