"""Flask application factory and threaded server helper for the Admin Panel."""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server

from ticket_sync.config.settings import TicketSettings
from ticket_sync.dashboard.auth import init_auth
from ticket_sync.dashboard.routes.api import bp as api_bp
from ticket_sync.dashboard.routes.pages import bp as pages_bp

log = logging.getLogger("ticket_sync.dashboard")

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(service, settings: TicketSettings) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(TEMPLATES_DIR),
        static_folder=str(STATIC_DIR),
        static_url_path="/static",
    )
    app.config["OWNER_ID"] = settings.owner_user_id
    app.service = service
    app.ticket_settings = settings
    init_auth(app, settings)
    app.register_blueprint(pages_bp)
    app.register_blueprint(api_bp)

    @app.errorhandler(HTTPException)
    def handle_http_error(error: HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"error": error.description or error.name}), error.code or 500
        return error

    @app.errorhandler(Exception)
    def handle_unexpected(error: Exception):
        log.exception("Unhandled dashboard error")
        if request.path.startswith("/api/"):
            return jsonify({"error": "Internal server error."}), 500
        return "Internal server error", 500

    return app


def serve_dashboard(app: Flask, host: str, port: int):
    """Start the dashboard on a daemon thread. Returns (server, thread)."""
    server = make_server(host, int(port), app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, name="ticket-sync-dashboard", daemon=True)
    thread.start()
    return server, thread
