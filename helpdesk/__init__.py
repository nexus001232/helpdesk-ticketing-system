import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex

from flask import Flask, Response, jsonify, render_template, request
from werkzeug.security import check_password_hash

from .db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    close_db,
    get_db,
    init_db_command,
    resolve_busy_timeout_ms,
    seed_demo_command,
)
from .tickets import bp


def create_app(config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=Path(app.instance_path) / "helpdesk.sqlite3",
        DB_BUSY_TIMEOUT_MS=DEFAULT_BUSY_TIMEOUT_MS,
        SECRET_KEY=token_hex(32),
        MAX_CONTENT_LENGTH=64 * 1024,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    app.config.from_prefixed_env(prefix="HELPDESK")
    if config is not None:
        app.config.update(config)
    app.config["DB_BUSY_TIMEOUT_MS"] = resolve_busy_timeout_ms(
        app.config.get("DB_BUSY_TIMEOUT_MS")
    )
    os.makedirs(Path(app.config["DATABASE"]).parent, exist_ok=True)

    @app.before_request
    def require_operator():
        if request.method == "POST" and request.path == "/api/webhooks/intake":
            return None
        if app.testing and config and config.get("TESTING") and not app.config.get("PASSWORD_HASH"):
            return None
        password_hash = app.config.get("PASSWORD_HASH")
        if not password_hash:
            return Response("Operator access is not configured.", 503)
        auth = request.authorization
        if (auth and auth.type == "basic" and auth.username == "operator"
                and check_password_hash(password_hash, auth.password or "")):
            return None
        return Response("Sign in required.", 401,
                        {"WWW-Authenticate": 'Basic realm="Help Desk"'})

    @app.get("/healthz")
    def healthz():
        try:
            row = get_db().execute("SELECT COUNT(*) AS count FROM tickets").fetchone()
        except sqlite3.Error:
            return jsonify({"status": "degraded", "database": "unavailable"}), 503
        return jsonify({"status": "ok", "database": "reachable", "tickets": row["count"]}), 200

    @app.after_request
    def protect_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    app.register_blueprint(bp)
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
    app.cli.add_command(seed_demo_command)

    @app.template_filter("utc_time")
    def utc_time(value):
        if value is None:
            return "—"
        return datetime.fromtimestamp(value, timezone.utc).strftime("%d %b %Y, %H:%M UTC")

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", title="Page not found",
                               message="Check the address or return to the ticket queue."), 404

    @app.errorhandler(400)
    def invalid_request(_error):
        return render_template("error.html", title="Invalid request",
                               message="Return to the queue and open the form again."), 400

    @app.errorhandler(413)
    def request_too_large(_error):
        return render_template("error.html", title="Request too large",
                               message="Shorten the ticket text and try again."), 413

    return app
