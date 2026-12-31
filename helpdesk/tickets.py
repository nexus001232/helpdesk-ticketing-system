import csv
import hashlib
import hmac
import io
import json
import os
import re
from datetime import datetime, timezone
from hmac import compare_digest
from secrets import token_hex
from time import time

from flask import (
    Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request,
    session, url_for,
)

from .db import get_db

bp = Blueprint("tickets", __name__)
CATEGORIES = ("Access", "Connectivity", "Hardware", "Software", "Printing")
PRIORITIES = ("High", "Medium", "Low")
STATUSES = ("Open", "In Progress", "Resolved", "Closed")
NEXT_STATUS = dict(zip(STATUSES[:-1], STATUSES[1:]))
DUE_HOURS = {"High": 4, "Medium": 24, "Low": 72}
ACTIVE = "status IN ('Open', 'In Progress')"
DELIVERY_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")

TICKET_SELECT = """
    SELECT t.*, COALESCE(technicians.name, 'Unassigned') AS assignee
    FROM tickets t LEFT JOIN technicians ON t.assignee_id = technicians.id
"""


@bp.app_context_processor
def form_options():
    return dict(categories=CATEGORIES, priorities=PRIORITIES, statuses=STATUSES,
                csrf_token=csrf_token)


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = token_hex(32)
    return session["csrf_token"]


@bp.before_request
def protect_forms():
    if request.method == "POST":
        if request.path == "/api/webhooks/intake":
            return None
        expected = session.get("csrf_token", "")
        submitted = request.form.get("csrf_token", "")
        if not expected or not compare_digest(expected.encode(), submitted.encode()):
            abort(400)


def now_seconds():
    return int(time())


def technicians():
    return get_db().execute("SELECT id, name FROM technicians ORDER BY name").fetchall()


def list_tickets(filters, people, now):
    clauses = []
    params = {"now": now}
    for field, choices in (("category", CATEGORIES), ("priority", PRIORITIES), ("status", STATUSES)):
        if filters[field] in choices:
            clauses.append(f"t.{field} = :{field}")
            params[field] = filters[field]
    if filters["assignee"] == "unassigned":
        clauses.append("t.assignee_id IS NULL")
    elif filters["assignee"] in {str(person["id"]) for person in people}:
        clauses.append("t.assignee_id = :assignee")
        params["assignee"] = filters["assignee"]
    if filters["q"]:
        clauses.append("""
            (instr(lower(t.title), lower(:q)) > 0
             OR instr(lower(t.description), lower(:q)) > 0
             OR lower('HD-' || printf('%04d', t.id)) = lower(:q))
        """)
        params["q"] = filters["q"]

    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return get_db().execute(
        TICKET_SELECT + where + f"""
        ORDER BY ({ACTIVE} AND t.due_at <= :now) DESC,
                 CASE t.priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END,
                 t.created_at DESC, t.id DESC
        """, params,
    ).fetchall()


def query_filters():
    return {key: request.args.get(key, "").strip()[:100]
            for key in ("q", "category", "priority", "status", "assignee")}


def is_overdue(ticket, now):
    return ticket["status"] in STATUSES[:2] and ticket["due_at"] <= now


@bp.get("/")
def queue():
    now = now_seconds()
    people = technicians()
    filters = query_filters()
    rows = list_tickets(filters, people, now)
    metrics = get_db().execute(f"""
        SELECT COUNT(*) AS total,
               COUNT(CASE WHEN {ACTIVE} THEN 1 END) AS active,
               COUNT(CASE WHEN {ACTIVE} AND due_at <= ? THEN 1 END) AS overdue,
               COUNT(CASE WHEN status IN ('Resolved', 'Closed') THEN 1 END) AS completed
        FROM tickets
    """, (now,)).fetchone()
    return render_template("queue.html", tickets=rows, people=people, filters=filters,
                           metrics=metrics, now=now, is_overdue=is_overdue)


@bp.route("/tickets/new", methods=("GET", "POST"))
def create():
    values = {"title": "", "description": "", "category": "", "priority": "Medium"}
    errors = {}
    if request.method == "POST":
        values = {field: request.form.get(field, "").strip() for field in values}
        validate_text(values, errors, "title", "title", 100, required=True)
        validate_text(values, errors, "description", "issue description", 3000, required=True)
        if values["category"] not in CATEGORIES:
            errors["category"] = "Choose a category."
        if values["priority"] not in PRIORITIES:
            errors["priority"] = "Choose a priority."
        if not errors:
            now = now_seconds()
            due = now + DUE_HOURS[values["priority"]] * 3600
            db = get_db()
            with db:
                cursor = db.execute("""
                    INSERT INTO tickets (title, description, category, priority, created_at, updated_at, due_at)
                    VALUES (:title, :description, :category, :priority, :now, :now, :due)
                """, {**values, "now": now, "due": due})
            flash("Ticket created.")
            return redirect(url_for("tickets.detail", ticket_id=cursor.lastrowid), code=303)
    return render_template("create.html", values=values, errors=errors), 422 if errors else 200


def validate_text(values, errors, key, label, limit, *, required=False):
    value = values[key]
    if required and not value:
        errors[key] = f"Enter the {label}."
    elif len(value) > limit or "\x00" in value:
        errors[key] = f"Use up to {limit:,} characters of text for the {label}."
    else:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            errors[key] = f"Use valid Unicode text for the {label}."


def get_ticket(ticket_id):
    ticket = get_db().execute(TICKET_SELECT + " WHERE t.id = ?", (ticket_id,)).fetchone()
    if ticket is None:
        abort(404)
    return ticket


@bp.route("/tickets/<int:ticket_id>", methods=("GET", "POST"))
def detail(ticket_id):
    ticket = get_ticket(ticket_id)
    people = technicians()
    values = {"assignee": str(ticket["assignee_id"] or ""), "status": ticket["status"],
              "resolution_notes": ticket["resolution_notes"]}
    errors = {}
    status_code = 200
    if request.method == "POST":
        if request.form.get("version") != str(ticket["version"]):
            errors["form"] = "This ticket changed. Review the current values before editing."
            status_code = 409
        elif ticket["status"] == "Closed":
            errors["form"] = "This ticket is closed."
            status_code = 409
        else:
            values = {field: request.form.get(field, "").strip() for field in values}
            if values["assignee"] not in {"", *(str(person["id"]) for person in people)}:
                errors["assignee"] = "Choose a listed technician or Unassigned."
            if values["status"] not in (ticket["status"], NEXT_STATUS[ticket["status"]]):
                errors["status"] = "Choose the current status or the next workflow step."
            validate_text(values, errors, "resolution_notes", "resolution note", 3000,
                          required=values["status"] in STATUSES[2:])
            if errors:
                status_code = 422
            else:
                return save_update(ticket, values)
    return render_template("detail.html", ticket=ticket, people=people, values=values,
                           errors=errors, next_status=NEXT_STATUS.get(ticket["status"]),
                           overdue=is_overdue(ticket, now_seconds())), status_code


def save_update(ticket, values):
    now = now_seconds()
    db = get_db()
    with db:
        result = db.execute("""
            UPDATE tickets
            SET assignee_id = :assignee_id, status = :status, resolution_notes = :resolution_notes,
                updated_at = :now, resolved_at = :resolved_at, closed_at = :closed_at, version = version + 1
            WHERE id = :id AND version = :version
        """, {
            **values,
            "assignee_id": values["assignee"] or None,
            "now": now,
            "resolved_at": now if ticket["status"] == "In Progress" and values["status"] == "Resolved"
            else ticket["resolved_at"],
            "closed_at": now if values["status"] == "Closed" else None,
            "id": ticket["id"],
            "version": ticket["version"],
        })
    if result.rowcount == 1:
        flash("Ticket updated.")
    else:
        flash("This ticket changed before your update could be saved. Review the current values.")
    return redirect(url_for("tickets.detail", ticket_id=ticket["id"]), code=303)


def csv_safe(value):
    # CSV quoting handles separators; this prefix also neutralizes spreadsheet formulas.
    if isinstance(value, str) and (
        value.lstrip("\ufeff \t\r\n").startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def iso_utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value is not None else ""


@bp.get("/tickets.csv")
def export():
    now = now_seconds()
    rows = list_tickets(query_filters(), technicians(), now)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Ticket", "Title", "Issue description", "Category", "Priority", "Status", "Assignee",
        "Resolution notes", "Created (UTC)", "Updated (UTC)", "Due (UTC)", "Resolved (UTC)",
        "Closed (UTC)", "Overdue",
    ])
    for row in rows:
        writer.writerow([
            f"HD-{row['id']:04d}", csv_safe(row["title"]), csv_safe(row["description"]),
            row["category"], row["priority"], row["status"], csv_safe(row["assignee"]),
            csv_safe(row["resolution_notes"]), iso_utc(row["created_at"]), iso_utc(row["updated_at"]),
            iso_utc(row["due_at"]), iso_utc(row["resolved_at"]), iso_utc(row["closed_at"]),
            "Yes" if is_overdue(row, now) else "No",
        ])
    return Response(output.getvalue(), content_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="helpdesk-tickets.csv"',
        "Cache-Control": "no-store",
    })


def _webhook_secret():
    if "WEBHOOK_SECRET" in current_app.config:
        secret = current_app.config["WEBHOOK_SECRET"]
    else:
        secret = os.environ.get("HELPDESK_WEBHOOK_SECRET")
    if secret is None or isinstance(secret, bool):
        return None
    text = str(secret)
    return text.encode("utf-8") if text else None


@bp.post("/api/webhooks/intake")
def webhook_intake():
    secret = _webhook_secret()
    if secret is None:
        return jsonify({"error": "Webhook intake is not configured."}), 503

    raw_body = request.get_data(cache=True)
    sig_header = request.headers.get("X-Helpdesk-Signature", "")
    if not sig_header.startswith("sha256="):
        return jsonify({"error": "Invalid or missing webhook signature."}), 401
    provided_sig = sig_header[7:]
    expected_sig = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", provided_sig) or not compare_digest(
        expected_sig, provided_sig.lower()
    ):
        return jsonify({"error": "Invalid or missing webhook signature."}), 401

    delivery_id = request.headers.get("X-Delivery-Id", "")
    if not DELIVERY_ID_RE.fullmatch(delivery_id):
        return jsonify({"error": "Valid X-Delivery-Id header is required."}), 400

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return jsonify({"error": "Request body must be valid JSON."}), 400
    if not isinstance(payload, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    values = {}
    errors = {}
    for field in ("title", "description", "category", "priority"):
        raw = payload.get(field, "")
        if not isinstance(raw, str):
            values[field] = ""
            errors[field] = f"Invalid {field}."
        else:
            values[field] = raw.strip()

    if "title" not in errors:
        validate_text(values, errors, "title", "title", 100, required=True)
    if "description" not in errors:
        validate_text(values, errors, "description", "issue description", 3000, required=True)
    if "category" not in errors and values["category"] not in CATEGORIES:
        errors["category"] = "Choose a category."
    if "priority" not in errors and values["priority"] not in PRIORITIES:
        errors["priority"] = "Choose a priority."
    if errors:
        return jsonify({"error": "Invalid ticket payload.", "fields": errors}), 422

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()
    now = now_seconds()
    due = now + DUE_HOURS[values["priority"]] * 3600
    db = get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT ticket_id, payload_sha256 FROM webhook_deliveries WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        if existing is not None:
            if not compare_digest(existing["payload_sha256"], payload_sha256):
                return jsonify({"error": "Delivery ID already used with a different payload."}), 409
            return jsonify({"ticket_id": existing["ticket_id"], "replayed": True}), 200
        cursor = db.execute("""
            INSERT INTO tickets (title, description, category, priority, created_at, updated_at, due_at)
            VALUES (:title, :description, :category, :priority, :now, :now, :due)
        """, {**values, "now": now, "due": due})
        ticket_id = cursor.lastrowid
        db.execute("""
            INSERT INTO webhook_deliveries (delivery_id, ticket_id, payload_sha256, created_at)
            VALUES (?, ?, ?, ?)
        """, (delivery_id, ticket_id, payload_sha256, now))

    return jsonify({"ticket_id": ticket_id, "replayed": False}), 201
