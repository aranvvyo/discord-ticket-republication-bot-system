"""Session authentication and CSRF protection for the Admin Panel.

* The panel has one user: the configured owner. The owner proves identity with
  ``DASHBOARD_PASSWORD`` from ``.env`` (never rendered anywhere, never sent to the browser).
* Sessions are signed cookies (HttpOnly, SameSite=Lax, Secure on HTTPS) tied to a server-side
  session row in SQLite, so logout and expiry revoke the cookie immediately. State-changing API
  calls also need the per-session CSRF token sent in the ``X-CSRF-Token`` header.
* Repeated wrong passwords from one address are rate limited.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Callable

from flask import Flask, current_app, jsonify, redirect, request, session, url_for

MAX_FAILURES = 5
GLOBAL_MAX_FAILURES = 20
LOCK_SECONDS = 300
GLOBAL_KEY = "__global__"
CSRF_HEADER = "X-CSRF-Token"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class LoginThrottle:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}

    def is_locked(self, key: str) -> int:
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return 0
            remaining = int(entry.get("locked_until", 0) - time.time())
            return remaining if remaining > 0 else 0

    def record_failure(self, key: str) -> None:
        with self._lock:
            entry = self._entries.setdefault(key, {"failures": 0, "locked_until": 0})
            entry["failures"] += 1
            if entry["failures"] >= MAX_FAILURES:
                entry["locked_until"] = time.time() + LOCK_SECONDS
                entry["failures"] = 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)


_throttle = LoginThrottle()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def check_password(candidate: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(_digest(candidate or ""), _digest(expected))


def get_csrf_token() -> str:
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_authenticated() -> bool:
    if not session.get("authenticated"):
        return False
    token = session.get("auth_token")
    if not token:
        return False
    try:
        return bool(current_app.service.db.dashboard_session_valid(_token_hash(token)))
    except Exception:
        return False


def login_session(owner_id: int, display_name: str, session_hours: int | None = None) -> None:
    session.clear()
    token = secrets.token_urlsafe(32)
    if session_hours is None:
        session_hours = int(current_app.ticket_settings.session_hours)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=max(1, int(session_hours)))).isoformat(
        timespec="seconds")
    current_app.service.db.create_dashboard_session(_token_hash(token), expires_at)
    session["auth_token"] = token
    session["authenticated"] = True
    session["owner_id"] = int(owner_id)
    session["owner_name"] = display_name
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True


def logout_session() -> None:
    token = session.get("auth_token")
    if token:
        try:
            current_app.service.db.revoke_dashboard_session(_token_hash(token))
        except Exception:
            pass
    session.clear()


def login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_authenticated():
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            return redirect(url_for("pages.login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def api_login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_authenticated():
            return jsonify({"error": "Authentication required."}), 401
        if request.method in MUTATING_METHODS:
            sent = request.headers.get(CSRF_HEADER) or request.form.get("csrf_token") or ""
            expected = session.get("csrf") or ""
            if not expected or not hmac.compare_digest(str(sent), str(expected)):
                return jsonify({"error": "Invalid or missing CSRF token. Reload the page."}), 403
        return view(*args, **kwargs)
    return wrapper


def init_auth(app: Flask, settings) -> None:
    cookie_secure = bool(getattr(settings, "cookie_secure", False))
    app.config.update(
        SECRET_KEY=settings.secret_key,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cookie_secure,
        SESSION_COOKIE_NAME="ticket_sync_session",
        PERMANENT_SESSION_LIFETIME=__import__("datetime").timedelta(hours=settings.session_hours),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )

    @app.before_request
    def mark_secure_cookie():
        # Serve Secure cookies when the request arrived over HTTPS (or when forced in .env).
        app.config["SESSION_COOKIE_SECURE"] = bool(cookie_secure or request.is_secure)

    @app.context_processor
    def inject_auth():
        return {
            "csrf_token": get_csrf_token,
            "owner_name": session.get("owner_name") or settings.owner_display_name,
            "authenticated": is_authenticated(),
        }

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        if request.path.startswith("/api/") or request.path.startswith("/login"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def client_key() -> str:
    # Never trust X-Forwarded-For here: a spoofed header must not bypass the login lockout.
    return request.remote_addr or "unknown"


def attempt_login(candidate: str, expected: str) -> tuple[bool, str]:
    key = client_key()
    locked = max(_throttle.is_locked(GLOBAL_KEY), _throttle.is_locked(key))
    if locked:
        return False, f"Too many failed attempts. Try again in {locked} seconds."
    if not expected:
        return False, "Login is locked. Set DASHBOARD_PASSWORD in .env and restart the app."
    if not check_password(candidate, expected):
        _throttle.record_failure(key)
        _throttle.record_failure(GLOBAL_KEY)
        return False, "Wrong password."
    _throttle.reset(key)
    return True, ""
