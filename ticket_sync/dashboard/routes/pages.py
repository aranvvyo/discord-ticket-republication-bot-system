"""HTML pages of the Admin Panel."""
from __future__ import annotations

from flask import Blueprint, current_app, redirect, render_template, request, session, url_for

from ticket_sync.dashboard import auth

bp = Blueprint("pages", __name__)

NAV = (
    ("overview", "Overview", "/", "overview"),
    ("authentication", "Bot Authentication", "/authentication", "authentication"),
    ("servers", "Server Configuration", "/servers", "servers"),
    ("tickets", "Ticket Management", "/tickets", "tickets"),
    ("live", "Live Messages", "/live", "live"),
    ("monitor", "Real-Time Monitor", "/monitor", "monitor"),
    ("triggers", "Trigger Management", "/triggers", "triggers"),
    ("templates", "Message Templates", "/templates", "templates"),
    ("logs", "Synchronization Logs", "/logs", "logs"),
    ("errors", "Error Logs", "/errors", "errors"),
    ("settings", "Advanced Settings", "/settings", "settings"),
)


def _render(page: str, title: str, subtitle: str):
    return render_template(f"{page}.html", active=page, page_title=title, page_subtitle=subtitle,
                           nav=NAV)


@bp.get("/login")
def login():
    if auth.is_authenticated():
        return redirect("/")
    return render_template("login.html", error=None, next=request.args.get("next") or "/",
                           password_configured=bool(current_app.ticket_settings.dashboard_password))


@bp.post("/login")
def login_post():
    if auth.is_authenticated():
        return redirect("/")
    password = request.form.get("password") or ""
    ok, message = auth.attempt_login(password, current_app.ticket_settings.dashboard_password)
    if ok:
        runtime = current_app.service.runtime
        auth.login_session(runtime.owner_user_id, runtime.owner_display_name)
        session["owner_name"] = runtime.owner_display_name
        next_url = request.form.get("next") or "/"
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"
        return redirect(next_url)
    return render_template("login.html", error=message, next=request.form.get("next") or "/",
                           password_configured=bool(current_app.ticket_settings.dashboard_password))


@bp.get("/logout")
@bp.post("/logout")
def logout():
    auth.logout_session()
    return redirect(url_for("pages.login"))


@bp.get("/")
@auth.login_required
def overview():
    return _render("overview", "Overview", "Live status of the ticket replication system")


@bp.get("/authentication")
@auth.login_required
def authentication():
    return _render("authentication", "Bot Authentication", "Bot connection, servers and permissions")


@bp.get("/servers")
@auth.login_required
def servers():
    return _render("servers", "Server Configuration", "Source and destination servers, categories and owner")


@bp.get("/tickets")
@auth.login_required
def tickets():
    return _render("tickets", "Ticket Management", "Mapped tickets, pause, resume, retry and owner replies")


@bp.get("/live")
@auth.login_required
def live():
    return _render("live", "Live Messages", "Real-time view of synchronized messages")


@bp.get("/monitor")
@auth.login_required
def monitor():
    return _render("monitor", "Real-Time Monitor", "Live connection status and event console")


@bp.get("/triggers")
@auth.login_required
def triggers():
    return _render("triggers", "Trigger Management", "Keyword triggers that run once when a ticket is created")


@bp.get("/templates")
@auth.login_required
def templates():
    return _render("templates", "Message Templates", "Automatic messages sent when a new ticket is created")


@bp.get("/logs")
@auth.login_required
def logs():
    return _render("logs", "Synchronization Logs", "Persistent record of every sync event")


@bp.get("/errors")
@auth.login_required
def errors():
    return _render("errors", "Error Logs", "Failed operations and their details")


@bp.get("/settings")
@auth.login_required
def settings():
    return _render("settings", "Advanced Settings", "Synchronization behaviour, retries and security")
