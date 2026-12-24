"""Persistent retry queue with exponential backoff.

Failed sync events are stored in ``pending_events``. A background task runs due events
through the sync engine. Each failure doubles the wait, up to ``retry_max_delay``. After
``max_attempts`` the event becomes ``dead`` and an error log is written; it is never dropped
silently, and the owner can retry it from Ticket Management.
"""
from __future__ import annotations

import asyncio
import logging
import traceback
from typing import Awaitable, Callable, Optional

from ticket_sync.database import models as M
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

log = logging.getLogger("ticket_sync.retry")


class RetryService:
    def __init__(self, db, handler: Callable[[str, dict], Awaitable[None]], app_log: LogService,
                 runtime: RuntimeSettings, poll_seconds: float = 1.0):
        self.db = db
        self.handler = handler
        self.log = app_log
        self.runtime = runtime
        self.poll_seconds = poll_seconds
        self._task: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._stopping = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._loop(), name="ticket-sync-retry")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.process_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Retry loop error")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass

    def backoff_seconds(self, attempts: int) -> float:
        base = max(0.0, self.runtime.retry_base_delay)
        cap = max(base, self.runtime.retry_max_delay)
        return min(cap, base * (2 ** max(0, attempts - 1)))

    async def process_due(self) -> int:
        events = self.db.due_events(limit=20)
        processed = 0
        for event in events:
            event_id = int(event["id"])
            event_type = event["event_type"]
            attempts = int(event["attempts"] or 0)
            max_attempts = max(1, int(event["max_attempts"] or self.runtime.retry_max_attempts))
            if event.get("channel_mapping_id") is not None:
                mapping = self.db.get_channel_mapping(int(event["channel_mapping_id"]))
                if mapping is None or mapping["status"] not in M.MAPPING_LIVE_STATUSES:
                    self.db.mark_event_done(event_id)
                    self.log.sync(
                        M.EVENT_RETRY_EXECUTED,
                        f"Retry event '{event_type}' closed: the ticket mapping is no longer active",
                        channel_mapping_id=event.get("channel_mapping_id"),
                    )
                    processed += 1
                    continue
            log.info(
                "[RETRY_STARTED] event_id=%s event_type=%s attempt=%s/%s mapping_id=%s",
                event_id, event_type, attempts + 1, max_attempts, event.get("channel_mapping_id"),
            )
            try:
                await self.handler(event_type, event["payload"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempts += 1
                detail = traceback.format_exc(limit=4)
                if attempts >= max_attempts:
                    log.error(
                        "[SYNC_FAILED] component=retry_service operation=retry event_id=%s "
                        "event_type=%s attempt=%s/%s reason=%s will_retry=false",
                        event_id, event_type, attempts, max_attempts, exc,
                    )
                    self.db.mark_event_dead(event_id, attempts, str(exc))
                    self.log.error(
                        "retry",
                        f"Sync event '{event_type}' failed after {attempts} attempt(s) and was stopped: {exc}",
                        detail=detail, channel_mapping_id=event.get("channel_mapping_id"),
                    )
                    self.log.sync(
                        M.EVENT_SYNC_FAILED,
                        f"Retry gave up for '{event_type}' after {attempts} attempt(s): {exc}",
                        channel_mapping_id=event.get("channel_mapping_id"),
                    )
                else:
                    delay = self.backoff_seconds(attempts)
                    log.warning(
                        "[RETRY_FAILED] event_id=%s event_type=%s attempt=%s/%s "
                        "next_try_in=%.0fs reason=%s will_retry=true",
                        event_id, event_type, attempts, max_attempts, delay, exc,
                    )
                    self.db.mark_event_retry(event_id, attempts, M.utc_after(delay), str(exc))
                    self.log.error(
                        "retry",
                        f"Sync event '{event_type}' attempt {attempts}/{max_attempts} failed; "
                        f"next try in {delay:.0f}s: {exc}",
                        detail=detail, channel_mapping_id=event.get("channel_mapping_id"),
                    )
            else:
                self.db.mark_event_done(event_id)
                log.info("[RETRY_SUCCEEDED] event_id=%s event_type=%s attempts=%s",
                         event_id, event_type, attempts)
                if attempts > 0:
                    self.log.sync(
                        M.EVENT_RETRY_EXECUTED,
                        f"Retry succeeded for '{event_type}' after {attempts} failed attempt(s)",
                        channel_mapping_id=event.get("channel_mapping_id"),
                    )
            processed += 1
        return processed
