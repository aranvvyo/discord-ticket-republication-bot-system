"""Delivery engine behaviour using fake send functions. No Discord connection is ever made."""
import asyncio

import pytest

from database import Database
from delivery import PreSendError, DeliveryWorker, classify_error


class FakeHTTPError(Exception):
    def __init__(self, status, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status = status
        if retry_after is not None:
            self.retry_after = retry_after


class RateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__("rate limited")
        self.retry_after = retry_after


def run(coro):
    return asyncio.run(coro)


async def new_db(tmp_path):
    db = Database(tmp_path / "announcements.sqlite3")
    await db.open()
    return db


async def campaign(db, members, *, guild=100, delay=5, message="Body", title="Title"):
    cid = await db.create_draft(
        guild_id=guild, admin_id=1, audience="everyone", role_id=None, title=title, message=message,
        footer=None, color="#20C879", delay_seconds=delay, member_ids=members,
    )
    await db.activate_draft(guild, cid, "img.png")
    return cid


async def drain(worker, max_steps=500):
    for _ in range(max_steps):
        delay = await worker.run_once()
        if delay is None:
            return
    raise AssertionError("worker did not go idle")


# ------------------------------------------------------------------ classification
@pytest.mark.parametrize("exc, kind, server_side", [
    (FakeHTTPError(403), "failed", False),
    (FakeHTTPError(404), "failed", False),
    (FakeHTTPError(400), "failed", False),
    (FakeHTTPError(500), "uncertain", True),
    (FakeHTTPError(503), "uncertain", True),
    (FakeHTTPError(401), "halt", False),
    (FakeHTTPError(429, retry_after=2.5), "rate_limited", False),
    (RateLimited(4.0), "rate_limited", False),
    (TimeoutError(), "uncertain", True),
    (ConnectionResetError(), "uncertain", True),
    (PreSendError("image missing"), "failed", False),
    (ValueError("boom"), "uncertain", False),
])
def test_error_classification(exc, kind, server_side):
    outcome = classify_error(exc)
    assert outcome.kind == kind
    assert outcome.server_side is server_side


def test_retry_after_is_carried_through():
    assert classify_error(FakeHTTPError(429, retry_after=2.5)).retry_after == 2.5
    assert classify_error(RateLimited(4.0)).retry_after == 4.0


# ------------------------------------------------------------------ happy path
def test_all_recipients_are_sent_in_order_and_campaign_completes(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [3, 1, 2], delay=10)
        sent = []

        async def send(camp, uid):
            sent.append(uid)

        worker = DeliveryWorker(db, send, poll_interval=0.01)
        delays = []
        for _ in range(10):
            d = await worker.run_once()
            if d is None:
                break
            delays.append(d)
        assert sent == [1, 2, 3]
        assert delays[:3] == [10.0, 10.0, 10.0]
        counts = await db.campaign_counts(cid)
        assert counts["sent"] == 3 and counts["pending"] == 0
        assert (await db.get_campaign(100, cid))["status"] == "completed"
        await db.close()
    run(scenario())


def test_forbidden_dm_is_failed_and_worker_continues(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2, 3])

        async def send(camp, uid):
            if uid == 1:
                raise FakeHTTPError(403)

        worker = DeliveryWorker(db, send)
        await drain(worker)
        counts = await db.campaign_counts(cid)
        assert counts["failed"] == 1 and counts["sent"] == 2
        reasons = await db.failure_reasons(cid)
        assert reasons[0][0].startswith("DMs are closed")
        await db.close()
    run(scenario())


def test_presend_error_fails_without_contacting_discord(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1])

        async def send(camp, uid):
            raise PreSendError("Announcement image is missing from disk.")

        await drain(DeliveryWorker(db, send))
        assert (await db.campaign_counts(cid))["failed"] == 1
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ failure and uncertainty
def test_network_timeout_is_uncertain_and_never_resent(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2])
        attempts = []

        async def send(camp, uid):
            attempts.append(uid)
            if uid == 1:
                raise TimeoutError()

        worker = DeliveryWorker(db, send)
        await drain(worker)
        assert attempts == [1, 2]
        counts = await db.campaign_counts(cid)
        assert counts["uncertain"] == 1 and counts["sent"] == 1
        # A later identical campaign must not retry member 1.
        other = await campaign(db, [1])
        await drain(worker)
        assert attempts == [1, 2]
        assert (await db.campaign_counts(other))["skipped"] == 1
        await db.close()
    run(scenario())


def test_unexpected_exception_is_uncertain_and_worker_survives(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2])

        async def send(camp, uid):
            if uid == 1:
                raise RuntimeError("programming error")

        await drain(DeliveryWorker(db, send))
        counts = await db.campaign_counts(cid)
        assert counts["uncertain"] == 1 and counts["sent"] == 1
        await db.close()
    run(scenario())


def test_rate_limit_is_retried_then_succeeds(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1])
        calls = {"n": 0}

        async def send(camp, uid):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FakeHTTPError(429, retry_after=1.0)

        worker = DeliveryWorker(db, send)
        first = await worker.run_once()
        assert first == 1.0                                   # waits the advised time
        assert (await db.campaign_counts(cid))["pending"] == 1  # not failed, not uncertain
        await drain(worker)
        assert (await db.campaign_counts(cid))["sent"] == 1
        assert calls["n"] == 2
        await db.close()
    run(scenario())


def test_persistent_rate_limit_eventually_fails_without_looping(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1])

        async def send(camp, uid):
            raise FakeHTTPError(429, retry_after=1.0)

        worker = DeliveryWorker(db, send)
        await drain(worker, max_steps=20)
        counts = await db.campaign_counts(cid)
        assert counts["failed"] == 1 and counts["pending"] == 0
        await db.close()
    run(scenario())


def test_rejected_token_pauses_campaign(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2])

        async def send(camp, uid):
            raise FakeHTTPError(401)

        await drain(DeliveryWorker(db, send))
        assert (await db.get_campaign(100, cid))["status"] == "paused"
        counts = await db.campaign_counts(cid)
        assert counts["pending"] == 2 and counts["sending"] == 0 and counts["sent"] == 0
        await db.close()
    run(scenario())


def test_repeated_server_errors_auto_pause_campaign(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, list(range(1, 11)))

        async def send(camp, uid):
            raise FakeHTTPError(503)

        worker = DeliveryWorker(db, send, error_threshold=3)
        await drain(worker)
        assert (await db.get_campaign(100, cid))["status"] == "paused"
        counts = await db.campaign_counts(cid)
        assert counts["uncertain"] == 3 and counts["pending"] == 7
        await db.close()
    run(scenario())


def test_member_level_failures_reset_the_outage_counter(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2, 3, 4])
        plan = {1: FakeHTTPError(503), 2: FakeHTTPError(403), 3: FakeHTTPError(503), 4: None}

        async def send(camp, uid):
            if plan[uid]:
                raise plan[uid]

        worker = DeliveryWorker(db, send, error_threshold=2)
        await drain(worker)
        assert (await db.get_campaign(100, cid))["status"] == "completed"
        assert worker.consecutive_errors == 0
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ pause / cancel mid-run
def test_paused_campaign_stops_and_resumes_without_duplicates(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2, 3])
        sent = []

        async def send(camp, uid):
            sent.append(uid)

        worker = DeliveryWorker(db, send)
        await worker.run_once()
        await db.transition(100, cid, "pause")
        assert await worker.run_once() is None
        assert sent == [1]
        await db.transition(100, cid, "resume")
        await drain(worker)
        assert sent == [1, 2, 3]
        await db.close()
    run(scenario())


def test_cancel_mid_run_stops_further_dms(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2, 3])
        sent = []

        async def send(camp, uid):
            sent.append(uid)
            if uid == 1:
                await db.transition(100, cid, "cancel")

        await drain(DeliveryWorker(db, send))
        assert sent == [1]
        counts = await db.campaign_counts(cid)
        assert counts["sent"] == 1 and counts["skipped"] == 2
        await db.close()
    run(scenario())


# ------------------------------------------------------------------ lifecycle
def test_graceful_stop_lets_the_current_send_finish(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2, 3], delay=5)
        started = asyncio.Event()

        async def send(camp, uid):
            started.set()
            await asyncio.sleep(0.2)

        worker = DeliveryWorker(db, send, poll_interval=0.01)
        worker.start()
        await asyncio.wait_for(started.wait(), 2)
        await worker.stop(timeout=5)
        counts = await db.campaign_counts(cid)
        assert counts["sent"] == 1
        assert counts["sending"] == 0           # nothing left half-finished
        assert counts["pending"] == 2           # the rest waits for the next start
        await db.close()
    run(scenario())


def test_stop_cancels_a_stuck_send_and_marks_it_uncertain_on_restart(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        cid = await campaign(db, [1, 2])
        started = asyncio.Event()

        async def send(camp, uid):
            started.set()
            await asyncio.sleep(60)

        worker = DeliveryWorker(db, send, poll_interval=0.01)
        worker.start()
        await asyncio.wait_for(started.wait(), 2)
        await worker.stop(timeout=0.05)
        assert not worker.running
        assert (await db.campaign_counts(cid))["sending"] == 1  # crash-equivalent state

        await db.recover_interrupted()
        assert (await db.campaign_counts(cid))["uncertain"] == 1

        resent = []

        async def send_ok(camp, uid):
            resent.append(uid)

        await drain(DeliveryWorker(db, send_ok))
        assert resent == [2]                    # member 1 was not resent
        await db.close()
    run(scenario())


def test_worker_start_is_idempotent(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        worker = DeliveryWorker(db, lambda c, u: asyncio.sleep(0), poll_interval=0.01)
        worker.start()
        task = worker._task
        worker.start()
        assert worker._task is task
        await worker.stop(timeout=1)
        await db.close()
    run(scenario())


def test_database_error_inside_worker_does_not_crash_loop(tmp_path, monkeypatch):
    async def scenario():
        db = await new_db(tmp_path)
        await campaign(db, [1])
        calls = {"n": 0}
        original = db.next_runnable_campaign

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return await original()

        monkeypatch.setattr(db, "next_runnable_campaign", flaky)
        import delivery
        monkeypatch.setattr(delivery, "FAILURE_DELAY", 0.01)
        sent = []

        async def send(camp, uid):
            sent.append(uid)

        worker = DeliveryWorker(db, send, poll_interval=0.01)
        worker.start()
        for _ in range(200):
            if sent:
                break
            await asyncio.sleep(0.01)
        await worker.stop(timeout=2)
        assert sent == [1] and worker.running is False
        await db.close()
    run(scenario())


def test_cross_campaign_duplicate_prevention_end_to_end(tmp_path):
    async def scenario():
        db = await new_db(tmp_path)
        first = await campaign(db, [1, 2, 3], message="Same text")
        sent = []

        async def send(camp, uid):
            sent.append((camp["id"], uid))

        worker = DeliveryWorker(db, send)
        await drain(worker)
        second = await campaign(db, [1, 2, 3], message="Same text")
        await drain(worker)
        assert len(sent) == 3
        assert all(cid == first for cid, _ in sent)
        assert (await db.campaign_counts(second))["skipped"] == 3
        await db.close()
    run(scenario())
