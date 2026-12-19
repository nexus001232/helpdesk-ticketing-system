import csv
import io
import re

import pytest

from helpdesk import create_app
from helpdesk.db import get_db, init_db
from helpdesk.demo import DEMO_TICKETS

NOW = 1_800_000_000
VPN = "VPN connects, then drops after sign-in"
PRINTER = "Shared printer shows Offline on one laptop"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("helpdesk.tickets.time", lambda: NOW)
    app = create_app({"TESTING": True, "DATABASE": tmp_path / "test.sqlite3"})
    with app.app_context():
        init_db()
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def seeded(app):
    result = app.test_cli_runner().invoke(args=["seed-demo"])
    assert result.exit_code == 0, result.output
    return app.test_client()


def hidden_field(response, name):
    match = re.search(rb'name="' + name.encode() + rb'" value="([^"]+)"', response.data)
    assert match is not None, f"Missing form field {name}"
    return match[1].decode()


def create_ticket(client, **overrides):
    page = client.get("/tickets/new")
    return client.post("/tickets/new", data={
        "csrf_token": hidden_field(page, "csrf_token"),
        "title": "Headset audio cuts out",
        "description": "Audio stops after three minutes in the training lab.",
        "category": "Hardware",
        "priority": "High",
        **overrides,
    })


def update_ticket(client, path, **overrides):
    page = client.get(path)
    return client.post(path, data={
        "csrf_token": hidden_field(page, "csrf_token"),
        "version": hidden_field(page, "version"),
        "assignee": "2",
        "status": "In Progress",
        "resolution_notes": "",
        **overrides,
    })


def read_ticket(app, ticket_id=1):
    with app.app_context():
        return get_db().execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()


def csv_rows(response):
    return list(csv.DictReader(io.StringIO(response.get_data(as_text=True), newline="")))


def test_create_assign_resolve_and_close(app, client, monkeypatch):
    response = create_ticket(client)
    assert response.status_code == 303
    path = response.location
    assert client.get(path).status_code == 200
    ticket = read_ticket(app)
    assert (ticket["status"], ticket["assignee_id"]) == ("Open", None)
    assert ticket["created_at"] == NOW
    assert ticket["due_at"] == NOW + 4 * 3600

    assert update_ticket(client, path).status_code == 303
    assert read_ticket(app)["status"] == "In Progress"
    assert read_ticket(app)["assignee_id"] == 2

    monkeypatch.setattr("helpdesk.tickets.time", lambda: NOW + 300)
    notes = "Replaced the USB adapter and verified a test call."
    assert update_ticket(client, path, status="Resolved", resolution_notes=notes).status_code == 303
    ticket = read_ticket(app)
    assert ticket["resolved_at"] == ticket["updated_at"] == NOW + 300
    assert ticket["closed_at"] is None

    monkeypatch.setattr("helpdesk.tickets.time", lambda: NOW + 600)
    assert update_ticket(client, path, status="Closed", resolution_notes=notes).status_code == 303
    ticket = read_ticket(app)
    assert ticket["resolved_at"] == NOW + 300
    assert ticket["closed_at"] == ticket["updated_at"] == NOW + 600
    assert ticket["status"] == "Closed"
    detail = client.get(path)
    assert b"Closed" in detail.data
    assert notes.encode() in detail.data
    assert b"Save changes" not in detail.data
    assert client.post(path, data={"csrf_token": hidden_field(client.get("/tickets/new"), "csrf_token"),
                                  "version": str(ticket["version"])}).status_code == 409


@pytest.mark.parametrize(("data", "message"), [
    ({"title": "  "}, b"Enter the title"),
    ({"description": ""}, b"Enter the issue description"),
    ({"title": "a" * 101}, b"Use up to 100 characters"),
    ({"description": "a" * 3001}, b"Use up to 3,000 characters"),
    ({"title": "null\x00byte"}, b"Use up to 100 characters"),
    ({"category": "Payroll"}, b"Choose a category"),
    ({"priority": "Urgent"}, b"Choose a priority"),
])
def test_create_validation(app, client, data, message):
    response = create_ticket(client, **data)
    assert response.status_code == 422
    assert message in response.data
    assert read_ticket(app) is None


def test_invalid_update_leaves_ticket_unchanged(app, client):
    path = create_ticket(client).location
    assert update_ticket(client, path, status="Resolved").status_code == 422
    assert update_ticket(client, path, assignee="99").status_code == 422
    assert read_ticket(app)["status"] == "Open"
    assert update_ticket(client, path).status_code == 303
    response = update_ticket(client, path, status="Resolved", resolution_notes="  ")
    assert response.status_code == 422
    assert b"Enter the resolution note" in response.data
    assert update_ticket(client, path, status="Open").status_code == 422
    assert read_ticket(app)["status"] == "In Progress"
    assert read_ticket(app)["resolved_at"] is None


def test_stale_update_cannot_overwrite_new_assignment(app, client):
    path = create_ticket(client).location
    old_version = hidden_field(client.get(path), "version")
    assert update_ticket(client, path).status_code == 303
    response = update_ticket(client, path, version=old_version, assignee="3")
    assert response.status_code == 409
    assert b"This ticket changed" in response.data
    assert read_ticket(app)["assignee_id"] == 2


def test_missing_or_invalid_csrf_and_missing_ticket(app, client):
    assert client.post("/tickets/new").status_code == 400
    assert create_ticket(client, csrf_token="invalid").status_code == 400
    assert read_ticket(app) is None
    assert client.get("/tickets/999").status_code == 404
    assert client.post("/tickets/new", data={"title": "x" * 70_000}).status_code == 413


def test_search_combined_filters_and_assignments(seeded):
    combined = {"q": "CONNECTS", "category": "Connectivity", "priority": "High",
                "status": "In Progress", "assignee": "1"}
    result = seeded.get("/", query_string=combined)
    assert result.status_code == 200
    assert b'<option selected>In Progress</option>' in result.data
    assert b'<option >Closed</option>' in result.data
    assert VPN.encode() in result.data
    assert PRINTER.encode() not in result.data
    for field, other in (("q", "missing"), ("category", "Printing"), ("priority", "Low"),
                         ("status", "Closed"), ("assignee", "2")):
        assert b"No tickets match" in seeded.get("/", query_string={**combined, field: other}).data
    assert VPN.encode() in seeded.get("/", query_string={"q": "hd-0001"}).data
    assert PRINTER.encode() in seeded.get("/", query_string={"q": "two jobs"}).data
    assert VPN.encode() not in seeded.get("/", query_string={"assignee": "unassigned"}).data
    assert b"No tickets match" in seeded.get("/", query_string={"q": "' OR 1=1 --"}).data
    assert b"No tickets match" in seeded.get("/", query_string={"q": "%"}).data


def test_metrics_and_exact_due_boundary(client, monkeypatch):
    path = create_ticket(client).location
    monkeypatch.setattr("helpdesk.tickets.time", lambda: NOW + 4 * 3600 - 1)
    assert csv_rows(client.get("/tickets.csv"))[0]["Overdue"] == "No"
    monkeypatch.setattr("helpdesk.tickets.time", lambda: NOW + 4 * 3600)
    queue = client.get("/")
    assert re.findall(rb"<dd>(\d+)</dd>", queue.data) == [b"1", b"1", b"1", b"0"]
    assert b'class="overdue-label"' in queue.data
    assert b">Overdue</span>" in client.get(path).data
    assert update_ticket(client, path).status_code == 303
    assert update_ticket(client, path, status="Resolved", resolution_notes="Verified audio.").status_code == 303
    assert re.findall(rb"<dd>(\d+)</dd>", client.get("/").data) == [b"1", b"0", b"0", b"1"]
    assert csv_rows(client.get("/tickets.csv"))[0]["Overdue"] == "No"


def test_seed_is_repeatable_and_preserves_updates(app, seeded):
    assert re.findall(rb"<dd>(\d+)</dd>", seeded.get("/").data) == [b"9", b"6", b"2", b"3"]
    assert update_ticket(seeded, "/tickets/1", assignee="3").status_code == 303
    for command in ("init-db", "seed-demo"):
        result = app.test_cli_runner().invoke(args=[command])
        assert result.exit_code == 0, result.output
    assert "Added 0" in result.output
    assert read_ticket(app)["assignee_id"] == 3
    assert len(csv_rows(seeded.get("/tickets.csv"))) == len(DEMO_TICKETS)


def test_csv_matches_filters_and_escapes_spreadsheet_formulas(seeded):
    assert create_ticket(seeded, title="=2+2", description='Data with "quotes", comma\nand newline.').status_code == 303
    response = seeded.get("/tickets.csv", query_string={"q": "=2+2"})
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert response.headers["Content-Disposition"] == 'attachment; filename="helpdesk-tickets.csv"'
    rows = csv_rows(response)
    assert len(rows) == 1
    assert rows[0]["Title"] == "'=2+2"
    assert rows[0]["Issue description"] == 'Data with "quotes", comma\nand newline.'
    assert rows[0]["Created (UTC)"].endswith("Z")
    assert rows[0]["Resolved (UTC)"] == ""
    assert csv_rows(seeded.get("/tickets.csv", query_string={"status": "In Progress", "assignee": "1"}))[0]["Title"] == VPN


def test_empty_queue_and_escaped_html(client):
    assert b"No tickets yet" in client.get("/").data
    assert csv_rows(client.get("/tickets.csv")) == []
    path = create_ticket(client, title="<script>example</script>").location
    assert b"&lt;script&gt;example&lt;/script&gt;" in client.get(path).data
    assert b"<script>example</script>" not in client.get("/").data
