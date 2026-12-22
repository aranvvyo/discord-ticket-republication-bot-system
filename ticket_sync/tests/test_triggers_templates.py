"""Trigger matching, limits, priorities, targets and initial ticket messages."""
from __future__ import annotations

import asyncio

from ticket_sync.bot.trigger_engine import TriggerEngine
from ticket_sync.database import models as M


def run(coro):
    return asyncio.run(coro)


def rule(keyword="rgb", mode="partial", case_sensitive=False, **extra):
    data = {"keyword": keyword, "match_mode": mode, "case_sensitive": case_sensitive}
    data.update(extra)
    return data


def test_trigger_matching_modes_and_case():
    matches = TriggerEngine.matches
    assert matches(rule("rgb"), "rgb-12345") is True
    assert matches(rule("rgb"), "w") is False
    assert matches(rule("w", "exact"), "w") is True
    assert matches(rule("w", "exact"), "w-1") is False
    assert matches(rule("rgb", "starts_with"), "rgb-1") is True
    assert matches(rule("rgb", "starts_with"), "my-rgb") is False
    assert matches(rule(r"^rgb-\d+$", "regex"), "rgb-12345") is True
    assert matches(rule(r"^rgb-\d+$", "regex"), "rgb-abc") is False
    assert matches(rule("[", "regex"), "anything") is False  # invalid regex never matches
    assert matches(rule("RGB", case_sensitive=True), "rgb-1") is False
    assert matches(rule("RGB", case_sensitive=False), "rgb-1") is True
    assert matches(rule("", "partial"), "rgb") is False
    assert matches(rule("rgb", "partial", case_sensitive=True), "RGB-1") is False


def _ticket(gateway, service, name="rgb-12345"):
    source = gateway.add_channel(1001, name, 1002)
    mapping = run(service.handle_channel_created(source))
    return source, gateway.channels[mapping["dest_channel_id"]], mapping


def test_trigger_runs_once_per_ticket_creation_then_skips(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service)
    # The seeded rgb trigger is disabled; enable it through the database like the panel does.
    seeded = db.list_triggers()[0]
    db.update_trigger(seeded["id"], enabled=True, delay_seconds=0)
    before_source = len(gateway.messages_in(source.channel_id))
    before_dest = len(gateway.messages_in(dest.channel_id))

    results = run(service.trigger_engine.evaluate(mapping))
    assert results[0]["status"] == "executed"
    assert [m.content for m in gateway.messages_in(source.channel_id)][before_source:] == ["Hii", "Hi"]
    assert [m.content for m in gateway.messages_in(dest.channel_id)][before_dest:] == ["Hii", "Hi"]
    assert db.count_trigger_executions(seeded["id"], source.channel_id) == 1
    assert len(db.list_sync_logs(event_type=M.EVENT_TRIGGER_EXECUTED)) == 1

    # Evaluating again for the same ticket must not send anything: the limit is 1.
    source_after = len(gateway.messages_in(source.channel_id))
    results = run(service.trigger_engine.evaluate(mapping))
    assert results[0]["status"] == "skipped"
    assert len(gateway.messages_in(source.channel_id)) == source_after
    assert len(db.list_sync_logs(event_type=M.EVENT_TRIGGER_SKIPPED)) == 1
    rows = db.list_trigger_executions()
    assert {row["status"] for row in rows} == {"executed", "skipped"}
    assert db.count_trigger_executions(seeded["id"], source.channel_id) == 1


def test_execution_limit_can_be_raised(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service)
    trigger = db.create_trigger(name="Twice", keyword="rgb", responses=["Ping"], delay_seconds=0,
                                enabled=True, priority=10, execution_limit=2, target="source")
    first = run(service.trigger_engine.evaluate(mapping))
    second = run(service.trigger_engine.evaluate(mapping))
    third = run(service.trigger_engine.evaluate(mapping))
    assert [r[0]["status"] for r in (first, second, third)] == ["executed", "executed", "skipped"]
    assert db.count_trigger_executions(trigger["id"], source.channel_id) == 2
    assert gateway.texts_in(source.channel_id).count("Ping") == 2


def test_triggers_run_in_priority_order_and_non_matching_are_skipped(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service)
    db.create_trigger(name="Later", keyword="rgb", responses=["Second"], enabled=True, priority=50,
                      delay_seconds=0, target="both")
    db.create_trigger(name="Earlier", keyword="12345", responses=["First"], enabled=True, priority=5,
                      delay_seconds=0, target="both")
    db.create_trigger(name="No match", keyword="vip", responses=["Never"], enabled=True, priority=1,
                      delay_seconds=0, target="both")
    run(service.trigger_engine.evaluate(mapping))
    source_texts = gateway.texts_in(source.channel_id)
    assert source_texts[-2:] == ["First", "Second"]
    assert "Never" not in source_texts
    dest_texts = gateway.texts_in(dest.channel_id)
    assert dest_texts[-2:] == ["First", "Second"]


def test_trigger_targets_source_or_destination(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service)
    db.create_trigger(name="Source only", keyword="rgb", responses=["For source"], enabled=True,
                      priority=1, delay_seconds=0, target="source")
    run(service.trigger_engine.evaluate(mapping))
    assert gateway.texts_in(source.channel_id)[-1] == "For source"
    assert "For source" not in gateway.texts_in(dest.channel_id)

    source2, dest2, mapping2 = _ticket(gateway, service, name="rgb-second")
    db.create_trigger(name="Dest only", keyword="second", responses=["For destination"], enabled=True,
                      priority=2, delay_seconds=0, target="destination")
    run(service.trigger_engine.evaluate(mapping2))
    assert "For destination" in gateway.texts_in(dest2.channel_id)
    assert "For destination" not in gateway.texts_in(source2.channel_id)


def test_trigger_with_empty_responses_is_skipped_and_failures_do_not_stop_others(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service)
    empty = db.create_trigger(name="Empty", keyword="rgb", responses=[], enabled=True, priority=1,
                              delay_seconds=0, target="both")
    db.create_trigger(name="Failing", keyword="rgb", responses=["Fails"], enabled=True, priority=2,
                      delay_seconds=0, target="destination")
    db.create_trigger(name="Working", keyword="rgb", responses=["Works"], enabled=True, priority=3,
                      delay_seconds=0, target="source")
    gateway.fail_send_channels.add(dest.channel_id)  # destination trigger fails

    results = run(service.trigger_engine.evaluate(mapping))
    statuses = {r["name"]: r["status"] for r in results}
    assert statuses == {"Empty": "skipped", "Failing": "failed", "Working": "executed"}
    assert db.count_trigger_executions(empty["id"], source.channel_id) == 0
    assert "Works" in gateway.texts_in(source.channel_id)
    assert len(db.list_error_logs(category="trigger")) == 1
    assert any(row["status"] == "failed" for row in db.list_trigger_executions())


def test_seeded_disabled_trigger_does_not_run_and_initial_templates_apply(db, gateway, service):
    source, dest, mapping = _ticket(gateway, service, name="w")
    assert gateway.texts_in(source.channel_id) == ["Hii", "Hi"]
    assert db.list_sync_logs(event_type=M.EVENT_TRIGGER_EXECUTED) == []

    # Disable "Hii", add a third message and reorder so "Hi" comes before it
    templates = db.list_templates()
    db.update_template(templates[0]["id"], enabled=False)
    third = db.create_template("Third", delay_seconds=0)
    db.move_template(third["id"], "up")
    source2, dest2, mapping2 = _ticket(gateway, service, name="new-ticket")
    assert gateway.texts_in(source2.channel_id) == ["Third", "Hi"] or gateway.texts_in(source2.channel_id) == ["Hi", "Third"]
    # Both messages were mirrored into the destination after the ticket embed
    dest_texts = gateway.texts_in(dest2.channel_id)
    assert "Third" in dest_texts and "Hi" in dest_texts and "Hii" not in dest_texts

    # Turning initial messages off disables the whole sequence
    service.runtime.update({"send_initial_messages": False})
    source3, dest3, mapping3 = _ticket(gateway, service, name="quiet-ticket")
    assert gateway.texts_in(source3.channel_id) == []


def test_initial_delays_are_awaited_between_messages(db, gateway, service, monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    source = gateway.add_channel(1001, "delayed", 1002)
    run(service.handle_channel_created(source))
    # Seed: "Hii" (delay 0.5) then "Hi" (delay 0)
    assert sleeps == [0.5]
    assert gateway.texts_in(source.channel_id) == ["Hii", "Hi"]


def test_trigger_delay_between_responses(db, gateway, service, monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    source, dest, mapping = _ticket(gateway, service, name="delayed-trigger")
    db.create_trigger(name="Delayed", keyword="delayed", responses=["One", "Two", "Three"],
                      enabled=True, priority=1, delay_seconds=1.25, target="both")
    run(service.trigger_engine.evaluate(mapping))
    assert sleeps == [0.5, 1.25, 1.25]  # 0.5 is the seeded initial-message delay
    assert gateway.texts_in(source.channel_id)[-3:] == ["One", "Two", "Three"]
