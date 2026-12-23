"""Keyword trigger automation and initial ticket messages.

Triggers are evaluated once, when a ticket is created (not on every message). A rule matches
the ticket channel name with its keyword using the configured match mode and case sensitivity.
The execution limit (default 1) is checked inside per-ticket locks and recorded in
``trigger_executions``.
"""
from __future__ import annotations

import asyncio
import re
import time
import traceback

from ticket_sync.database import models as M
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

from .gateway import Gateway

# ReDoS guard: nested quantifiers / backreferences are rejected before any timing check.
_UNSAFE_REGEX_RE = re.compile(r"\([^()]*[+*}][^()]*\)\s*[+*{]|\([^()]*\|[^()]*\)\s*[+*{]|\\[1-9]")
_REGEX_MAX_LENGTH = 100
_REGEX_TIME_LIMIT = 0.05


def regex_is_safe(pattern: str) -> tuple[bool, str]:
    """Return (ok, reason). Rejects long patterns, unsafe nesting and slow patterns."""
    if not isinstance(pattern, str) or len(pattern) > _REGEX_MAX_LENGTH:
        return False, f"Regular expression must be at most {_REGEX_MAX_LENGTH} characters."
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return False, f"Invalid regular expression: {exc}"
    if _UNSAFE_REGEX_RE.search(pattern):
        return False, "Regular expression has nested quantifiers or backreferences and is not safe."
    for sample in ("a" * 100, "ab" * 50, "!" * 100):
        started = time.perf_counter()
        compiled.search(sample)
        if time.perf_counter() - started > _REGEX_TIME_LIMIT:
            return False, "Regular expression is too slow on a 100-character channel name."
    return True, ""


class TriggerEngine:
    def __init__(self, db, gateway: Gateway, log: LogService, runtime: RuntimeSettings,
                 message_sync):
        self.db = db
        self.gateway = gateway
        self.log = log
        self.runtime = runtime
        self.message_sync = message_sync
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock_for(self, mapping_id: int) -> asyncio.Lock:
        lock = self._locks.get(mapping_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[mapping_id] = lock
        return lock

    # ------------------------------------------------------------------ matching
    @staticmethod
    def matches(rule: dict, channel_name: str) -> bool:
        keyword = rule.get("keyword") or ""
        if not keyword:
            return False
        name = channel_name or ""
        mode = rule.get("match_mode") or "partial"
        case_sensitive = bool(rule.get("case_sensitive"))
        if mode == "regex":
            ok, _reason = regex_is_safe(keyword)
            if not ok:
                return False
            try:
                return re.search(keyword, name, 0 if case_sensitive else re.IGNORECASE) is not None
            except re.error:
                return False
        if not case_sensitive:
            keyword = keyword.lower()
            name = name.lower()
        if mode == "exact":
            return name == keyword
        if mode == "starts_with":
            return name.startswith(keyword)
        return keyword in name  # partial (default)

    # ------------------------------------------------------------------ initial messages
    async def send_initial_messages(self, mapping: dict) -> list[dict]:
        if not self.runtime.send_initial_messages:
            return []
        templates = self.db.list_templates(enabled_only=True)
        if not templates:
            return []
        sequence = [(tpl["content"], float(tpl.get("delay_seconds") or 0)) for tpl in templates]
        try:
            rows = await self.message_sync.send_bot_sequence(mapping, sequence, event_type="initial")
        except Exception as exc:
            self.log.error("initial_messages",
                           f"Initial messages failed for #{mapping['source_channel_name']}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            return []
        if rows:
            self.log.sync(
                M.EVENT_MESSAGE_SYNCHRONIZED,
                f"Sent {len(rows)} initial ticket message(s) in #{mapping['source_channel_name']}",
                channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"],
            )
        return rows

    # ------------------------------------------------------------------ triggers
    async def evaluate(self, mapping: dict) -> list[dict]:
        results: list[dict] = []
        rules = self.db.list_triggers(enabled_only=True)
        if not rules:
            return results
        async with self._lock_for(int(mapping["id"])):
            for rule in rules:
                if not self.matches(rule, mapping["source_channel_name"]):
                    continue
                results.append(await self._run_rule(rule, mapping))
        return results

    async def _run_rule(self, rule: dict, mapping: dict) -> dict:
        ticket = mapping["source_channel_name"]
        executed = self.db.count_trigger_executions(rule["id"], mapping["source_channel_id"])
        if executed >= max(1, int(rule.get("execution_limit") or 1)):
            self._record_skip(rule, mapping, f"execution limit reached ({executed}/{rule['execution_limit']})")
            return {"trigger_id": rule["id"], "name": rule["name"], "status": "skipped"}
        responses = [text for text in (rule.get("responses") or []) if str(text).strip()]
        if not responses:
            self._record_skip(rule, mapping, "no response messages configured")
            return {"trigger_id": rule["id"], "name": rule["name"], "status": "skipped"}

        delay = max(0.0, float(rule.get("delay_seconds") or 0))
        total_delay = delay * max(0, len(responses) - 1)
        if total_delay > M.MAX_TRIGGER_TOTAL_DELAY:
            self._record_skip(
                rule, mapping,
                f"total delay {total_delay:.1f}s exceeds the {M.MAX_TRIGGER_TOTAL_DELAY:.0f}s limit",
            )
            return {"trigger_id": rule["id"], "name": rule["name"], "status": "skipped"}
        target = rule.get("target") or "both"
        try:
            if target == "destination":
                await self._send_destination_only(mapping, rule, responses, delay)
            else:
                sequence = [(text, delay) for text in responses]
                await self.message_sync.send_bot_sequence(
                    mapping, sequence, event_type="trigger", mirror=(target == "both"),
                )
        except Exception as exc:
            self.db.record_trigger_execution(
                rule["id"], mapping["id"], mapping["source_channel_id"], ticket, "failed", str(exc)[:400],
            )
            self.log.error("trigger", f"Trigger '{rule['name']}' failed in #{ticket}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            self.log.sync(
                M.EVENT_SYNC_FAILED, f"Trigger '{rule['name']}' failed in #{ticket}: {exc}",
                channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"],
            )
            return {"trigger_id": rule["id"], "name": rule["name"], "status": "failed"}
        self.db.record_trigger_execution(
            rule["id"], mapping["id"], mapping["source_channel_id"], ticket, "executed",
            f"{len(responses)} response(s) sent to {target}",
        )
        self.db.touch_mapping(mapping["id"])
        self.log.sync(
            M.EVENT_TRIGGER_EXECUTED,
            f"Trigger '{rule['name']}' matched #{ticket} ({rule['match_mode']}) and sent {len(responses)} message(s)",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"], detail=f"keyword={rule['keyword']} target={target}",
        )
        return {"trigger_id": rule["id"], "name": rule["name"], "status": "executed"}

    def _record_skip(self, rule: dict, mapping: dict, reason: str) -> None:
        self.db.record_trigger_execution(
            rule["id"], mapping["id"], mapping["source_channel_id"],
            mapping["source_channel_name"], "skipped", reason,
        )
        self.log.sync(
            M.EVENT_TRIGGER_SKIPPED,
            f"Trigger '{rule['name']}' skipped in #{mapping['source_channel_name']}: {reason}",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"],
        )

    async def _send_destination_only(self, mapping: dict, rule: dict, responses: list[str],
                                     delay: float) -> None:
        bot_name = await self.message_sync.bot_username()
        for index, text in enumerate(responses):
            sent = await self.gateway.send_message(
                mapping["dest_guild_id"], mapping["dest_channel_id"], text,
            )
            row = self.db.create_message_mapping(
                channel_mapping_id=mapping["id"], source_message_id=None, dest_message_id=sent.message_id,
                source_channel_id=mapping["source_channel_id"], dest_channel_id=mapping["dest_channel_id"],
                direction=M.DIRECTION_LOCAL, event_type="trigger", status=M.MESSAGE_STATUS_SYNCED,
                sender_id=None, sender_name=bot_name, content_preview=self.log.preview(text),
            )
            self.message_sync._publish_message(row["id"])
            if delay > 0 and index < len(responses) - 1:
                await asyncio.sleep(delay)
