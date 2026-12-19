import sqlite3
from pathlib import Path

import click
from flask import current_app, g
from flask.cli import with_appcontext


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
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
