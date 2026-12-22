import sqlite3
from pathlib import Path

import click
from flask import current_app, g
from flask.cli import with_appcontext


DEFAULT_BUSY_TIMEOUT_MS = 5000


def resolve_busy_timeout_ms(raw_value=None):
    if raw_value is None or raw_value == "":
        return DEFAULT_BUSY_TIMEOUT_MS
    if isinstance(raw_value, bool):
        raise ValueError("HELPDESK_DB_BUSY_TIMEOUT_MS must be a positive integer.")
    if isinstance(raw_value, int):
        value = raw_value
    elif isinstance(raw_value, str):
        stripped = raw_value.strip()
        try:
            value = int(stripped)
        except ValueError as exc:
            raise ValueError("HELPDESK_DB_BUSY_TIMEOUT_MS must be a positive integer.") from exc
    else:
        raise ValueError("HELPDESK_DB_BUSY_TIMEOUT_MS must be a positive integer.")
    if value <= 0:
        raise ValueError("HELPDESK_DB_BUSY_TIMEOUT_MS must be a positive integer.")
    return value


def get_db():
    if "db" not in g:
        timeout_ms = resolve_busy_timeout_ms(current_app.config.get("DB_BUSY_TIMEOUT_MS"))
        g.db = sqlite3.connect(
            current_app.config["DATABASE"],
            timeout=timeout_ms / 1000.0,
        )
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute(f"PRAGMA busy_timeout = {timeout_ms}")
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    get_db().executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))


@click.command("init-db")
@with_appcontext
def init_db_command():
    init_db()
    click.echo("Database initialized.")


@click.command("seed-demo")
@with_appcontext
def seed_demo_command():
    from .demo import seed_demo

    init_db()
    count = seed_demo(get_db())
    click.echo(f"Added {count} fictional demo tickets.")
