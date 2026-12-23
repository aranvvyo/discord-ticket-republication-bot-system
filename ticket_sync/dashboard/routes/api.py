"""JSON API of the Admin Panel. Every route requires the owner session (and CSRF on writes)."""
from __future__ import annotations

import json
import queue
import re
import time
from collections import Counter
from typing import Any, Optional

from flask import (
    Blueprint, Response, current_app, jsonify, request, send_from_directory, session, stream_with_context,
)

from ticket_sync.bot.owner_reply import OwnerReplyError
from ticket_sync.bot.trigger_engine import regex_is_safe
from ticket_sync.database import models as M
from ticket_sync.dashboard import auth
from ticket_sync.dashboard.auth import api_login_required
from ticket_sync.services.settings_service import EDITABLE_KEYS, SettingError
from ticket_sync.services.sync_service import TestTicketError

bp = Blueprint("api", __name__, url_prefix="/api")

MAX_TEXT = 2000
_BOOL_KEYS = {"sync_enabled", "mirror_deletions", "sync_edits", "sync_deletes",
              "send_initial_messages", "use_webhooks"}
_SERVER_KEYS = ("source_guild_id", "source_category_id", "dest_guild_id", "dest_category_id",
                "owner_user_id", "owner_display_name", "default_ticket_name")
_TRIGGER_KEYS = ("name", "keyword", "match_mode", "case_sensitive", "responses", "delay_seconds",
                 "priority", "execution_limit", "target", "enabled")
_TEMPLATE_KEYS = ("content", "delay_seconds", "enabled")
_IMAGE_NAME_RE = re.compile(r"^(status|ticket|sync|error|stats)-[0-9a-f]{20}\.png$")
SSE_MAX_SECONDS = 3600


def _unknown_keys(body: dict[str, Any], allowed: tuple[str, ...] | set[str]) -> list[str]:
    return sorted(key for key in body if key not in allowed)


def _svc():
    return current_app.service


def _settings():
    return current_app.ticket_settings


def _body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict()


def _error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _owner_session() -> bool:
    """True only when the signed-in session belongs to the configured OWNER_USER_ID."""
    svc = _svc()
    try:
        return int(session.get("owner_id")) == int(svc.runtime.owner_user_id)
    except (TypeError, ValueError):
        return False


def _owner_only_error():
    return _error("Only the owner can create, edit, enable or disable triggers.", 403)


def _settings_payload(svc) -> dict[str, Any]:
    runtime = svc.runtime
    return {
        "source_guild_id": runtime.source_guild_id,
        "source_category_id": runtime.source_category_id,
        "dest_guild_id": runtime.dest_guild_id,
        "dest_category_id": runtime.dest_category_id,
        "owner_user_id": runtime.owner_user_id,
        "owner_display_name": runtime.owner_display_name,
        "default_ticket_name": runtime.default_ticket_name,
        "sync_enabled": runtime.sync_enabled,
        "mirror_deletions": runtime.mirror_deletions,
        "sync_edits": runtime.sync_edits,
        "sync_deletes": runtime.sync_deletes,
        "send_initial_messages": runtime.send_initial_messages,
        "use_webhooks": runtime.use_webhooks,
        "max_attachment_mb": svc.db.get_setting_int("max_attachment_mb", _settings().max_attachment_mb),
        "retry_max_attempts": runtime.retry_max_attempts,
        "retry_base_delay": runtime.retry_base_delay,
        "retry_max_delay": runtime.retry_max_delay,
    }


def _env_comparison(svc) -> tuple[dict[str, str], list[str]]:
    """Effective database values next to the .env values, plus the keys that differ."""
    env_values = svc.runtime.env_values()
    current = _settings_payload(svc)
    mismatches = []
    for key in EDITABLE_KEYS:
        db_value = current.get(key)
        if isinstance(db_value, bool):
            db_text = "1" if db_value else "0"
        else:
            db_text = str(db_value)
        if db_text != str(env_values.get(key, "")):
            mismatches.append(key)
    return env_values, mismatches


def _servers_payload(svc) -> dict[str, Any]:
    configs = svc.db.get_guild_configs()
    payload = _settings_payload(svc)
    env_values, mismatches = _env_comparison(svc)
    return {
        "source_guild_id": payload["source_guild_id"],
        "source_category_id": payload["source_category_id"],
        "dest_guild_id": payload["dest_guild_id"],
        "dest_category_id": payload["dest_category_id"],
        "owner_user_id": payload["owner_user_id"],
        "owner_display_name": payload["owner_display_name"],
        "default_ticket_name": payload["default_ticket_name"],
        "source": configs.get("source"),
        "destination": configs.get("destination"),
        "env": env_values,
        "mismatches": mismatches,
    }


# ------------------------------------------------------------------ overview
@bp.get("/overview")
@api_login_required
def overview():
    svc = _svc()
    db = svc.db
    stats = db.get_stats()
    configs = db.get_guild_configs()
    identity = svc.bot_identity
    image = svc.images.generate(
        "stats", "Live replication overview",
        f"Bot {'connected' if svc.connected else 'disconnected'} • "
        f"{stats['active_tickets']} active ticket(s) • {stats['synchronized_messages']} synced message(s)",
        status="ok" if svc.connected else "warning",
        metrics={
            "Active tickets": stats["active_tickets"],
            "Messages": stats["synchronized_messages"],
            "Triggers": stats["active_triggers"],
            "Prevented": stats["duplicates_prevented"],
        },
    )
    def _side(role: str, guild_id: int, category_id: int) -> dict:
        return configs.get(role) or {
            "role": role, "guild_id": guild_id, "category_id": category_id,
            "guild_name": None, "category_name": None, "connected": 0,
        }

    return jsonify({
        "stats": stats,
        "bot": {
            "connected": bool(svc.connected),
            "username": identity.username if identity else None,
            "user_id": identity.user_id if identity else None,
            "dashboard_only": svc.gateway is None,
        },
        "source": _side("source", svc.runtime.source_guild_id, svc.runtime.source_category_id),
        "destination": _side("destination", svc.runtime.dest_guild_id, svc.runtime.dest_category_id),
        "server_ids": {
            "source": {"guild_id": svc.runtime.source_guild_id, "category_id": svc.runtime.source_category_id},
            "destination": {"guild_id": svc.runtime.dest_guild_id, "category_id": svc.runtime.dest_category_id},
        },
        "stats_image": f"/api/images/{image.name}",
        "recent_logs": db.list_sync_logs(limit=8),
        "recent_errors": db.list_error_logs(limit=5, resolved=False),
    })


# ------------------------------------------------------------------ authentication
@bp.get("/auth/status")
@api_login_required
def auth_status():
    svc = _svc()
    return jsonify(svc.call(svc.auth_status()))


@bp.get("/monitor")
@api_login_required
def monitor():
    svc = _svc()
    return jsonify(svc.call(svc.monitor_status()))


@bp.post("/auth/recheck")
@api_login_required
def auth_recheck():
    svc = _svc()
    if svc.gateway is not None:
        svc.call(svc.check_guilds())
    return jsonify(svc.call(svc.auth_status()))


# ------------------------------------------------------------------ server configuration
@bp.get("/servers")
@api_login_required
def servers_get():
    return jsonify(_servers_payload(_svc()))


@bp.post("/servers")
@api_login_required
def servers_update():
    svc = _svc()
    body = _body()
    unknown = _unknown_keys(body, _SERVER_KEYS)
    if unknown:
        return _error(f"Unknown field(s): {', '.join(unknown)}")
    try:
        svc.runtime.update({key: body[key] for key in _SERVER_KEYS if key in body})
    except SettingError as exc:
        return _error(str(exc))
    if svc.gateway is not None:
        svc.call(svc.check_guilds())
    svc.bus.publish({"type": "log", "event_type": M.EVENT_CHANNEL_UPDATED,
                     "message": "Server configuration updated from the Admin Panel"})
    return jsonify(_servers_payload(svc))


# ------------------------------------------------------------------ tickets
@bp.get("/tickets")
@api_login_required
def tickets_list():
    svc = _svc()
    search = (request.args.get("search") or "").strip() or None
    status = (request.args.get("status") or "").strip() or None
    if status and status not in ("active", "paused", "deleted_source", "deleted_dest", "removed", "failed"):
        return _error("Unknown status filter.")
    tickets = svc.db.list_channel_mappings(search=search, status=status, limit=300)
    events = svc.db.list_pending_events(limit=1000)
    counts = Counter(event["channel_mapping_id"] for event in events if event["status"] != "done")
    dead = Counter(event["channel_mapping_id"] for event in events if event["status"] == "dead")
    for ticket in tickets:
        ticket["pending_events"] = counts.get(ticket["id"], 0)
        ticket["dead_events"] = dead.get(ticket["id"], 0)
    return jsonify({"tickets": tickets})


@bp.get("/tickets/<int:mapping_id>")
@api_login_required
def ticket_detail(mapping_id: int):
    svc = _svc()
    mapping = svc.db.get_channel_mapping(mapping_id)
    if mapping is None:
        return _error("Ticket mapping not found.", 404)
    events = [event for event in svc.db.list_pending_events(limit=1000)
              if event["channel_mapping_id"] == mapping_id]
    return jsonify({
        "ticket": mapping,
        "messages": svc.db.list_message_mappings(channel_mapping_id=mapping_id, limit=25),
        "logs": svc.db.list_sync_logs(mapping_id=mapping_id, limit=50),
        "pending_events": events,
    })


@bp.post("/tickets/<int:mapping_id>/pause")
@api_login_required
def ticket_pause(mapping_id: int):
    return _set_ticket_status(mapping_id, M.MAPPING_PAUSED, "paused")


@bp.post("/tickets/<int:mapping_id>/resume")
@api_login_required
def ticket_resume(mapping_id: int):
    return _set_ticket_status(mapping_id, M.MAPPING_ACTIVE, "resumed")


def _set_ticket_status(mapping_id: int, status: str, verb: str):
    svc = _svc()
    mapping = svc.db.get_channel_mapping(mapping_id)
    if mapping is None:
        return _error("Ticket mapping not found.", 404)
    if status == M.MAPPING_PAUSED and mapping["status"] != M.MAPPING_ACTIVE:
        return _error("Only an active ticket can be paused.")
    if status == M.MAPPING_ACTIVE and mapping["status"] != M.MAPPING_PAUSED:
        return _error("Only a paused ticket can be resumed.")
    updated = svc.db.set_mapping_status(mapping_id, status, error=None)
    svc.log.sync(
        M.EVENT_CHANNEL_UPDATED, f"Synchronization {verb} for ticket #{mapping['source_channel_name']} from Admin Panel",
        channel_mapping_id=mapping_id, source_channel_id=mapping["source_channel_id"],
        dest_channel_id=mapping["dest_channel_id"],
    )
    return jsonify({"ticket": updated})


@bp.post("/tickets/<int:mapping_id>/retry")
@api_login_required
def ticket_retry(mapping_id: int):
    svc = _svc()
    try:
        count = svc.call(svc.retry_failed_for_mapping(mapping_id))
    except ValueError as exc:
        return _error(str(exc), 404)
    return jsonify({"queued": count, "message": f"{count} failed event(s) queued for retry."})


@bp.post("/tickets/<int:mapping_id>/remove")
@api_login_required
def ticket_remove(mapping_id: int):
    svc = _svc()
    mapping = svc.db.get_channel_mapping(mapping_id)
    if mapping is None:
        return _error("Ticket mapping not found.", 404)
    updated = svc.db.set_mapping_status(mapping_id, M.MAPPING_REMOVED, error=None)
    cancelled = svc.db.cancel_events_for_mapping(mapping_id)
    svc.log.sync(
        M.EVENT_CHANNEL_DELETED,
        f"Mapping removed for ticket #{mapping['source_channel_name']} from Admin Panel; "
        f"synchronization stopped ({cancelled} pending event(s) cancelled)",
        channel_mapping_id=mapping_id, source_channel_id=mapping["source_channel_id"],
        dest_channel_id=mapping["dest_channel_id"],
    )
    return jsonify({"ticket": updated})


@bp.post("/tickets/<int:mapping_id>/reply")
@api_login_required
def ticket_reply(mapping_id: int):
    svc = _svc()
    body = _body()
    content = str(body.get("content") or "").strip()
    reply_to = body.get("reply_to_message_id")
    try:
        reply_to_int: Optional[int] = int(reply_to) if reply_to not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        return _error("reply_to_message_id must be a number.")
    try:
        row = svc.call(svc.panel_owner_reply(mapping_id, content, reply_to_int))
    except OwnerReplyError as exc:
        return _error(str(exc))
    return jsonify({"message": row})


# ------------------------------------------------------------------ live messages
@bp.get("/live/messages")
@api_login_required
def live_messages():
    svc = _svc()
    try:
        limit = min(200, max(1, int(request.args.get("limit") or 50)))
        after_id = int(request.args.get("after_id") or 0)
    except ValueError:
        return _error("limit and after_id must be numbers.")
    if after_id > 0:
        messages = svc.db.recent_messages_after(after_id, limit=limit)
    else:
        messages = svc.db.list_message_mappings(limit=limit)
    return jsonify({"messages": messages, "server_time": M.utc_now()})


@bp.get("/live/stream")
@api_login_required
def live_stream():
    svc = _svc()

    def generate():
        subscriber = svc.bus.subscribe()
        deadline = time.time() + SSE_MAX_SECONDS
        try:
            yield "event: ready\ndata: {\"ok\": true}\n\n"
            while time.time() < deadline and auth.is_authenticated():
                try:
                    event = subscriber.get(timeout=15)
                except queue.Empty:
                    yield ": heartbeat\n\n"
                    continue
                if event.get("type") in ("message", "message_edit", "message_delete", "log", "error"):
                    yield f"data: {json.dumps(event, default=str)}\n\n"
        except GeneratorExit:
            return
        finally:
            svc.bus.unsubscribe(subscriber)

    return Response(
        stream_with_context(generate()), mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# ------------------------------------------------------------------ triggers
def _check_trigger_consistency(effective: dict[str, Any]) -> Optional[str]:
    """Checks that span several fields: regex safety and the total delay cap."""
    mode = str(effective.get("match_mode") or "partial")
    keyword = str(effective.get("keyword") or "")
    if mode == "regex" and keyword:
        ok, reason = regex_is_safe(keyword)
        if not ok:
            return reason
    responses = effective.get("responses") or []
    if isinstance(responses, str):
        responses = [item for item in responses.splitlines() if item.strip()]
    try:
        delay = max(0.0, float(effective.get("delay_seconds") or 0))
    except (TypeError, ValueError):
        delay = 0.0
    total = delay * max(0, len(responses) - 1)
    if total > M.MAX_TRIGGER_TOTAL_DELAY:
        return (f"Total trigger delay ({total:.1f}s) exceeds the maximum of "
                f"{M.MAX_TRIGGER_TOTAL_DELAY:.0f} seconds.")
    return None


def _validate_trigger(body: dict[str, Any], *, partial: bool = False) -> tuple[dict[str, Any], Optional[str]]:
    data: dict[str, Any] = {}
    unknown = _unknown_keys(body, _TRIGGER_KEYS)
    if unknown:
        return {}, f"Unknown field(s): {', '.join(unknown)}"
    if not partial or "name" in body:
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 80:
            return {}, "Trigger name must be 1-80 characters."
        data["name"] = name
    if not partial or "keyword" in body:
        keyword = str(body.get("keyword") or "").strip()
        if not keyword or len(keyword) > 100:
            return {}, "Keyword must be 1-100 characters."
        data["keyword"] = keyword
    if not partial or "match_mode" in body:
        mode = str(body.get("match_mode") or "partial").strip()
        if mode not in M.TRIGGER_MATCH_MODES:
            return {}, "Match mode must be partial, exact, starts_with or regex."
        data["match_mode"] = mode
    mode = data.get("match_mode", body.get("match_mode"))
    keyword = data.get("keyword", body.get("keyword"))
    if mode == "regex" and keyword:
        ok, reason = regex_is_safe(str(keyword))
        if not ok:
            return {}, reason
    if not partial or "responses" in body:
        raw = body.get("responses")
        if isinstance(raw, str):
            items = raw.splitlines()
        elif isinstance(raw, list):
            items = raw
        else:
            items = []
        responses = [str(item).strip() for item in items if str(item).strip()]
        if not responses:
            return {}, "Add at least one response message."
        if len(responses) > 20:
            return {}, "At most 20 response messages are allowed."
        if any(len(item) > MAX_TEXT for item in responses):
            return {}, f"Each response must be at most {MAX_TEXT} characters."
        data["responses"] = responses
    if not partial or "delay_seconds" in body:
        try:
            delay = float(body.get("delay_seconds") or 0)
        except (TypeError, ValueError):
            return {}, "Delay must be a number."
        if delay < 0 or delay > 60:
            return {}, "Delay must be between 0 and 60 seconds."
        data["delay_seconds"] = delay
    if not partial or "priority" in body:
        try:
            priority = int(body.get("priority") if body.get("priority") not in (None, "") else 100)
        except (TypeError, ValueError):
            return {}, "Priority must be a whole number."
        if priority < 1 or priority > 1000:
            return {}, "Priority must be between 1 and 1000."
        data["priority"] = priority
    if not partial or "execution_limit" in body:
        try:
            limit = int(body.get("execution_limit") if body.get("execution_limit") not in (None, "") else 1)
        except (TypeError, ValueError):
            return {}, "Execution limit must be a whole number."
        if limit < 1 or limit > 100:
            return {}, "Execution limit must be between 1 and 100."
        data["execution_limit"] = limit
    if not partial or "target" in body:
        target = str(body.get("target") or "both").strip()
        if target not in M.TRIGGER_TARGETS:
            return {}, "Target must be source, destination or both."
        data["target"] = target
    if not partial or "case_sensitive" in body:
        data["case_sensitive"] = M.as_bool(body.get("case_sensitive", False))
    if not partial or "enabled" in body:
        data["enabled"] = M.as_bool(body.get("enabled", True))
    return data, None


@bp.get("/triggers")
@api_login_required
def triggers_list():
    db = _svc().db
    return jsonify({
        "triggers": db.list_triggers(),
        "executions": db.list_trigger_executions(limit=25),
        "limit": 100,
    })


@bp.post("/triggers")
@api_login_required
def trigger_create():
    svc = _svc()
    if not _owner_session():
        return _owner_only_error()
    db = svc.db
    data, problem = _validate_trigger(_body())
    if problem:
        return _error(problem)
    problem = _check_trigger_consistency(data)
    if problem:
        return _error(problem)
    trigger = db.create_trigger(created_by=svc.runtime.owner_user_id, **data)
    return jsonify({"trigger": trigger}), 201


@bp.put("/triggers/<int:trigger_id>")
@api_login_required
def trigger_update(trigger_id: int):
    if not _owner_session():
        return _owner_only_error()
    db = _svc().db
    existing = db.get_trigger(trigger_id)
    if existing is None:
        return _error("Trigger not found.", 404)
    data, problem = _validate_trigger(_body(), partial=True)
    if problem:
        return _error(problem)
    problem = _check_trigger_consistency({**existing, **data})
    if problem:
        return _error(problem)
    trigger = db.update_trigger(trigger_id, **data)
    return jsonify({"trigger": trigger})


@bp.delete("/triggers/<int:trigger_id>")
@api_login_required
def trigger_delete(trigger_id: int):
    if not _owner_session():
        return _owner_only_error()
    db = _svc().db
    if not db.delete_trigger(trigger_id):
        return _error("Trigger not found.", 404)
    return jsonify({"deleted": True})


@bp.post("/triggers/<int:trigger_id>/toggle")
@api_login_required
def trigger_toggle(trigger_id: int):
    if not _owner_session():
        return _owner_only_error()
    db = _svc().db
    trigger = db.get_trigger(trigger_id)
    if trigger is None:
        return _error("Trigger not found.", 404)
    body = _body()
    unknown = _unknown_keys(body, ("enabled",))
    if unknown:
        return _error(f"Unknown field(s): {', '.join(unknown)}")
    enabled = M.as_bool(body.get("enabled", not trigger["enabled"]))
    return jsonify({"trigger": db.update_trigger(trigger_id, enabled=enabled)})


# ------------------------------------------------------------------ templates
@bp.get("/templates")
@api_login_required
def templates_list():
    return jsonify({"templates": _svc().db.list_templates(),
                    "send_initial_messages": _svc().runtime.send_initial_messages})


def _validate_template(body: dict[str, Any], *, partial: bool = False) -> tuple[dict[str, Any], Optional[str]]:
    unknown = _unknown_keys(body, _TEMPLATE_KEYS)
    if unknown:
        return {}, f"Unknown field(s): {', '.join(unknown)}"
    data: dict[str, Any] = {}
    if not partial or "content" in body:
        content = str(body.get("content") or "").strip()
        if not content or len(content) > MAX_TEXT:
            return {}, f"Message text must be 1-{MAX_TEXT} characters."
        data["content"] = content
    if not partial or "delay_seconds" in body:
        try:
            delay = float(body.get("delay_seconds") or 0)
        except (TypeError, ValueError):
            return {}, "Delay must be a number."
        if delay < 0 or delay > 60:
            return {}, "Delay must be between 0 and 60 seconds."
        data["delay_seconds"] = delay
    if not partial or "enabled" in body:
        data["enabled"] = M.as_bool(body.get("enabled", True))
    return data, None


@bp.post("/templates")
@api_login_required
def template_create():
    data, problem = _validate_template(_body())
    if problem:
        return _error(problem)
    return jsonify({"template": _svc().db.create_template(**data)}), 201


@bp.put("/templates/<int:template_id>")
@api_login_required
def template_update(template_id: int):
    db = _svc().db
    if db.get_template(template_id) is None:
        return _error("Template not found.", 404)
    data, problem = _validate_template(_body(), partial=True)
    if problem:
        return _error(problem)
    return jsonify({"template": db.update_template(template_id, **data)})


@bp.delete("/templates/<int:template_id>")
@api_login_required
def template_delete(template_id: int):
    if not _svc().db.delete_template(template_id):
        return _error("Template not found.", 404)
    return jsonify({"deleted": True})


@bp.post("/templates/<int:template_id>/move")
@api_login_required
def template_move(template_id: int):
    direction = str(_body().get("direction") or "").strip()
    if direction not in ("up", "down"):
        return _error("Direction must be up or down.")
    moved = _svc().db.move_template(template_id, direction)
    return jsonify({"moved": moved, "templates": _svc().db.list_templates()})


@bp.post("/templates/<int:template_id>/toggle")
@api_login_required
def template_toggle(template_id: int):
    db = _svc().db
    template = db.get_template(template_id)
    if template is None:
        return _error("Template not found.", 404)
    enabled = M.as_bool(_body().get("enabled", not template["enabled"]))
    return jsonify({"template": db.update_template(template_id, enabled=enabled)})


# ------------------------------------------------------------------ logs
@bp.get("/logs")
@api_login_required
def logs_list():
    db = _svc().db
    try:
        limit = min(300, max(1, int(request.args.get("limit") or 100)))
        offset = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        return _error("limit and offset must be numbers.")
    event_type = (request.args.get("event_type") or "").strip() or None
    search = (request.args.get("search") or "").strip() or None
    level = (request.args.get("level") or "").strip().lower() or None
    if level is not None and level not in ("info", "warning", "error"):
        return _error("level must be info, warning or error.")
    return jsonify({
        "logs": db.list_sync_logs(limit=limit, offset=offset, event_type=event_type,
                                  search=search, level=level),
        "event_types": list(M.SYNC_LOG_EVENT_TYPES),
        "levels": ["info", "warning", "error"],
    })


@bp.get("/errors")
@api_login_required
def errors_list():
    db = _svc().db
    resolved_arg = (request.args.get("resolved") or "").strip()
    resolved: Optional[bool] = None
    if resolved_arg in ("0", "false"):
        resolved = False
    elif resolved_arg in ("1", "true"):
        resolved = True
    category = (request.args.get("category") or "").strip() or None
    try:
        limit = min(300, max(1, int(request.args.get("limit") or 100)))
    except ValueError:
        return _error("limit must be a number.")
    return jsonify({
        "errors": db.list_error_logs(limit=limit, resolved=resolved, category=category),
        "unresolved": db.get_stats()["unresolved_errors"],
    })


@bp.post("/errors/<int:error_id>/resolve")
@api_login_required
def error_resolve(error_id: int):
    if not _svc().db.resolve_error(error_id):
        return _error("Error entry not found.", 404)
    return jsonify({"resolved": True})


@bp.post("/errors/resolve-all")
@api_login_required
def errors_resolve_all():
    count = _svc().db.resolve_all_errors()
    return jsonify({"resolved": count})


# ------------------------------------------------------------------ advanced settings
@bp.get("/settings")
@api_login_required
def settings_get():
    svc = _svc()
    settings = _settings()
    env_values, mismatches = _env_comparison(svc)
    return jsonify({
        "settings": _settings_payload(svc),
        "env_values": env_values,
        "mismatches": mismatches,
        "environment": {
            "bot_token_configured": bool(settings.bot_token),
            "dashboard_password_configured": bool(settings.dashboard_password),
            "database_path": str(settings.database_path),
            "log_file": str(settings.log_file),
            "images_dir": str(settings.generated_images_dir),
            "editable_keys": list(EDITABLE_KEYS),
        },
    })


@bp.post("/settings")
@api_login_required
def settings_update():
    svc = _svc()
    body = _body()
    unknown = _unknown_keys(body, EDITABLE_KEYS)
    if unknown:
        return _error(f"Unknown field(s): {', '.join(unknown)}")
    values = {key: body[key] for key in EDITABLE_KEYS if key in body}
    try:
        svc.runtime.update(values)
    except SettingError as exc:
        return _error(str(exc))
    return jsonify({"settings": _settings_payload(svc)})


@bp.post("/settings/reset")
@api_login_required
def settings_reset():
    svc = _svc()
    key = str(_body().get("key") or "").strip()
    try:
        value = svc.runtime.reset_to_env(key)
    except SettingError as exc:
        return _error(str(exc))
    if key in ("source_guild_id", "source_category_id", "dest_guild_id", "dest_category_id") \
            and svc.gateway is not None:
        svc.call(svc.check_guilds())
    svc.log.sync(M.EVENT_CHANNEL_UPDATED,
                 f"Setting {key} was reset to the .env value from the Admin Panel")
    payload = _servers_payload(svc)
    payload.update({
        "key": key, "value": value, "settings": _settings_payload(svc),
        "environment": {
            "bot_token_configured": bool(_settings().bot_token),
            "dashboard_password_configured": bool(_settings().dashboard_password),
            "database_path": str(_settings().database_path),
            "log_file": str(_settings().log_file),
            "images_dir": str(_settings().generated_images_dir),
            "editable_keys": list(EDITABLE_KEYS),
        },
    })
    return jsonify(payload)


@bp.post("/test-ticket")
@api_login_required
def test_ticket():
    svc = _svc()
    body = _body()
    name = str(body.get("name") or "").strip() or None if isinstance(body, dict) else None
    try:
        result = svc.call(svc.send_test_ticket(name), timeout=60.0)
    except TestTicketError as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error(f"Test ticket failed: {exc}")
    return jsonify(result)


@bp.post("/retry-failed")
@api_login_required
def retry_failed():
    svc = _svc()
    count = svc.db.retry_all_failed_events()
    if svc.retry is not None:
        svc.retry.wake()
    svc.log.sync(M.EVENT_RETRY_EXECUTED,
                 f"Manual retry requested from the Admin Panel for {count} failed event(s)")
    return jsonify({"queued": count, "message": f"{count} failed event(s) queued for retry."})


# ------------------------------------------------------------------ images
@bp.get("/images/<path:filename>")
@api_login_required
def images(filename: str):
    # Only serve files that the image generator itself could have produced.
    if not _IMAGE_NAME_RE.fullmatch(filename or ""):
        return _error("Image not found.", 404)
    return send_from_directory(str(_svc().images.directory), filename, max_age=3600)
