"""Sequential DM delivery engine.

The worker knows nothing about discord.py. It receives a ``send`` coroutine and an error
classifier, which keeps the duplicate-prevention and recovery logic testable with fakes.

Outcome rules (the core of the duplicate-DM protection):

* ``sent``       Discord confirmed the message. Final.
* ``failed``     Discord rejected the request (closed DMs, blocked bot, unknown user). Final.
* ``uncertain``  The request may have reached Discord (timeouts, dropped connections,
                 HTTP 5xx, unexpected exceptions). Final and never retried automatically.
* ``rate_limited`` Discord refused the request with HTTP 429, so it was not delivered.
                 The member is returned to the queue after the advised wait.
* ``halt``       Credentials rejected (HTTP 401). The member is returned to the queue and
                 the campaign is paused so nothing else is attempted with a bad token.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from database import Database

log = logging.getLogger("announcement.delivery")

MAX_RATE_LIMIT_ATTEMPTS = 3
MAX_RETRY_WAIT = 300.0
POLL_INTERVAL = 2.0
ERROR_PAUSE_THRESHOLD = 5          # consecutive uncertain results before the campaign auto-pauses
FAILURE_DELAY = 3.0                # pause after an unexpected worker-level error

SendFunc = Callable[[dict[str, Any], int], Awaitable[None]]


class PreSendError(Exception):
    """Raised before any request reaches Discord (for example, the image file is missing).

    Nothing was sent, so the recipient is safely marked failed.
    """


@dataclass(frozen=True)
class Outcome:
    kind: str  # "sent" | "failed" | "uncertain" | "rate_limited" | "halt"
    reason: Optional[str] = None
    retry_after: float = 0.0
    server_side: bool = False


SENT = Outcome("sent")


def classify_error(exc: BaseException) -> Outcome:
    """Map an exception raised by a send attempt to a delivery outcome.

    Works on duck-typed attributes (``status``, ``retry_after``) so it needs no discord import.
    """
    if isinstance(exc, PreSendError):
        return Outcome("failed", str(exc)[:300])

    name = type(exc).__name__
    module = type(exc).__module__ or ""
    status = getattr(exc, "status", None)

    if name == "RateLimited" or status == 429:
        retry_after = float(getattr(exc, "retry_after", 0.0) or 0.0)
        return Outcome("rate_limited", "Discord rate limit reached.", retry_after)
    if status == 401:
        return Outcome("halt", "Discord rejected the bot token (401).")
    if status == 403:
        return Outcome("failed", "DMs are closed or the bot is blocked by this member.")
    if status == 404:
        return Outcome("failed", "Discord user was not found.")
    if isinstance(status, int) and 500 <= status < 600:
        return Outcome("uncertain", f"Discord server error ({status}). Delivery may have happened.",
                       server_side=True)
    if isinstance(status, int) and 400 <= status < 500:
        return Outcome("failed", f"Discord rejected the request ({status}).")
    if isinstance(exc, (TimeoutError, OSError)) or module.startswith("aiohttp"):
        return Outcome("uncertain", "Network interruption. Delivery may have happened.",
                       server_side=True)
    return Outcome("uncertain", f"Unexpected error ({name}). Delivery may have happened.")


class DeliveryWorker:
    def __init__(self, db: Database, send: SendFunc, *,
                 classify: Callable[[BaseException], Outcome] = classify_error,
                 poll_interval: float = POLL_INTERVAL,
                 error_threshold: int = ERROR_PAUSE_THRESHOLD):
        self._db = db
        self._send = send
        self._classify = classify
        self._poll_interval = poll_interval
        self._error_threshold = error_threshold
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self.consecutive_errors = 0

    # ----------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="announcement-delivery")

    async def stop(self, timeout: float = 20.0) -> None:
        """Stop after the current attempt finishes. Cancel only if it overruns ``timeout``."""
        self._stop.set()
        task = self._task
        if task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            log.warning("Delivery attempt did not finish within %.0fs; cancelling it. "
                        "It will be marked uncertain on the next start.", timeout)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _loop(self) -> None:
        log.info("Delivery worker started")
        while not self._stop.is_set():
            try:
                delay = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Delivery worker error; retrying shortly")
                delay = FAILURE_DELAY
            if delay is None:
                await self._sleep(self._poll_interval)
            elif delay > 0:
                await self._sleep(delay)
        log.info("Delivery worker stopped")

    # ----------------------------------------------------------------- one step
    async def run_once(self) -> Optional[float]:
        """Process at most one recipient. Returns seconds to wait, or None when idle."""
        if self._stop.is_set():
            return None
        campaign = await self._db.next_runnable_campaign()
        if campaign is None:
            return None
        campaign_id = campaign["id"]
        claim = await self._db.claim_next_recipient(campaign_id)
        if claim.kind != "claimed":
            return 0.0  # campaign completed or changed state; re-evaluate immediately
        user_id = claim.user_id

        try:
            await self._send(campaign, user_id)
            outcome = SENT
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # classified below; never propagates out of the worker
            outcome = self._classify(exc)
            if outcome.kind == "uncertain":
                log.warning("Campaign %s: delivery uncertain (%s)", campaign_id, exc.__class__.__name__)
            elif outcome.kind not in ("rate_limited", "halt"):
                log.info("Campaign %s: delivery failed (%s)", campaign_id, exc.__class__.__name__)

        if outcome.kind == "rate_limited":
            if claim.attempts < MAX_RATE_LIMIT_ATTEMPTS:
                wait = min(max(outcome.retry_after, 1.0), MAX_RETRY_WAIT)
                await self._db.requeue_recipient(
                    campaign_id, user_id, f"Rate limited by Discord; retrying (attempt {claim.attempts})."
                )
                log.info("Campaign %s: rate limited, retrying after %.1fs", campaign_id, wait)
                return wait
            outcome = Outcome("failed", "Discord rate limit persisted after several retries.")

        if outcome.kind == "halt":
            await self._db.requeue_recipient(campaign_id, user_id, outcome.reason or "Token rejected.")
            await self._db.transition(campaign["guild_id"], campaign_id, "pause")
            log.error("Campaign %s paused: Discord rejected the bot token", campaign_id)
            self.consecutive_errors = 0
            return 0.0

        await self._db.finish_recipient(campaign_id, user_id, outcome.kind, outcome.reason)
        log.info("Campaign %s: recipient outcome=%s", campaign_id, outcome.kind)

        if outcome.kind == "uncertain" and outcome.server_side:
            self.consecutive_errors += 1
            if self.consecutive_errors >= self._error_threshold:
                await self._db.transition(campaign["guild_id"], campaign_id, "pause")
                log.error("Campaign %s auto-paused after %s consecutive Discord/network errors",
                          campaign_id, self.consecutive_errors)
                self.consecutive_errors = 0
                return 0.0
        elif outcome.kind in ("sent", "failed"):
            self.consecutive_errors = 0

        return float(campaign["delay_seconds"])
