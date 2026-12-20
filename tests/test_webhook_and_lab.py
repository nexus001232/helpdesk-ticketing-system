import hashlib
import hmac
import json
import sqlite3

import pytest
from werkzeug.security import generate_password_hash

from helpdesk import create_app
from helpdesk.db import get_db, init_db
from lab import run_incidents


def sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def make_auth_app(tmp_path, *, webhook_secret=None, busy_timeout_ms=None):
    cfg = {
        "DATABASE": tmp_path / "helpdesk.sqlite3",
        "PASSWORD_HASH": generate_password_hash("operator-test-pass"),
    }
    if webhook_secret is not None:
        cfg["WEBHOOK_SECRET"] = webhook_secret
    if busy_timeout_ms is not None:
        cfg["DB_BUSY_TIMEOUT_MS"] = busy_timeout_ms
    app = create_app(cfg)
    with app.app_context():
        init_db()
    return app


def test_healthz_auth_ok_and_degraded(tmp_path):
    # Fail-closed without PASSWORD_HASH
    unconfigured = create_app({"DATABASE": tmp_path / "unconf.sqlite3", "PASSWORD_HASH": None})
    assert unconfigured.test_client().get("/healthz").status_code == 503

    app = make_auth_app(tmp_path)
    client = app.test_client()

    assert client.get("/healthz").status_code == 401
    assert client.get("/healthz", auth=("operator", "wrong")).status_code == 401

    resp = client.get("/healthz", auth=("operator", "operator-test-pass"))
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok", "database": "reachable", "tickets": 0}
    assert resp.headers["Cache-Control"] == "no-store"

    # Break DB schema to simulate degraded database
    conn = sqlite3.connect(tmp_path / "helpdesk.sqlite3")
    try:
        conn.execute("DROP TABLE webhook_deliveries")
        conn.execute("DROP TABLE tickets")
        conn.commit()
    finally:
        conn.close()

    degraded = client.get("/healthz", auth=("operator", "operator-test-pass"))
    assert degraded.status_code == 503
    assert degraded.get_json() == {"status": "degraded", "database": "unavailable"}


def test_webhook_intake_security_validation_and_idempotency(tmp_path):
    app = make_auth_app(tmp_path, webhook_secret="")
    client = app.test_client()

    payload_bytes = json.dumps({
        "title": "Switch port flapping on floor 2",
        "description": "Monitoring detected 4 link flaps in 3 minutes.",
        "category": "Connectivity",
        "priority": "High",
    }).encode("utf-8")

    # 503 when webhook secret is not configured
    r503 = client.post("/api/webhooks/intake", data=payload_bytes, content_type="application/json")
    assert r503.status_code == 503
    assert r503.get_json() == {"error": "Webhook intake is not configured."}
    assert r503.headers["Cache-Control"] == "no-store"

    # GET /api/webhooks/intake is NOT exempted from Basic Auth
    assert client.get("/api/webhooks/intake").status_code == 401

    # Configure secret
    secret = "test-webhook-secret-value"
    app.config["WEBHOOK_SECRET"] = secret

    # 401 on missing or bad signature
    assert client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={"X-Delivery-Id": "deliv-1"},
        content_type="application/json",
    ).status_code == 401
    assert client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={
            "X-Delivery-Id": "deliv-1",
            "X-Helpdesk-Signature": "sha256=" + ("f" * 64),
        },
        content_type="application/json",
    ).status_code == 401

    # 400 on missing/invalid X-Delivery-Id
    assert client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={"X-Helpdesk-Signature": sign_payload(secret, payload_bytes)},
        content_type="application/json",
    ).status_code == 400
    assert client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={
            "X-Delivery-Id": "bad id with spaces",
            "X-Helpdesk-Signature": sign_payload(secret, payload_bytes),
        },
        content_type="application/json",
    ).status_code == 400

    # 400 on invalid JSON or non-object JSON
    for bad_raw in (b"{not-json", b'["list", "not", "object"]'):
        assert client.post(
            "/api/webhooks/intake",
            data=bad_raw,
            headers={
                "X-Delivery-Id": "deliv-bad-json",
                "X-Helpdesk-Signature": sign_payload(secret, bad_raw),
            },
            content_type="application/json",
        ).status_code == 400

    # 422 on invalid fields
    invalid_fields = json.dumps({
        "title": "   ",
        "description": "Valid description",
        "category": "Unknown",
        "priority": "Urgent",
    }).encode("utf-8")
    r422 = client.post(
        "/api/webhooks/intake",
        data=invalid_fields,
        headers={
            "X-Delivery-Id": "deliv-invalid",
            "X-Helpdesk-Signature": sign_payload(secret, invalid_fields),
        },
        content_type="application/json",
    )
    assert r422.status_code == 422
    assert set(r422.get_json()["fields"]) == {"title", "category", "priority"}

    # 201 on valid signed delivery
    r201 = client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={
            "X-Delivery-Id": "deliv-001",
            "X-Helpdesk-Signature": sign_payload(secret, payload_bytes),
        },
        content_type="application/json",
    )
    assert r201.status_code == 201
    assert r201.get_json() == {"ticket_id": 1, "replayed": False}
    assert r201.headers["Cache-Control"] == "no-store"

    # 200 idempotent replay with identical delivery_id and payload
    r200 = client.post(
        "/api/webhooks/intake",
        data=payload_bytes,
        headers={
            "X-Delivery-Id": "deliv-001",
            "X-Helpdesk-Signature": sign_payload(secret, payload_bytes),
        },
        content_type="application/json",
    )
    assert r200.status_code == 200
    assert r200.get_json() == {"ticket_id": 1, "replayed": True}

    # 409 conflicting payload for same delivery_id
    different_payload = json.dumps({
        "title": "Different ticket title",
        "description": "Different body using an already-seen delivery ID.",
        "category": "Access",
        "priority": "Low",
    }).encode("utf-8")
    r409 = client.post(
        "/api/webhooks/intake",
        data=different_payload,
        headers={
            "X-Delivery-Id": "deliv-001",
            "X-Helpdesk-Signature": sign_payload(secret, different_payload),
        },
        content_type="application/json",
    )
    assert r409.status_code == 409

    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    assert count == 1


def test_db_busy_timeout_validation_and_enforcement(tmp_path, monkeypatch):
    # Default 5000 ms
    app_default = make_auth_app(tmp_path / "default")
    with app_default.app_context():
        assert get_db().execute("PRAGMA busy_timeout").fetchone()[0] == 5000

    # Env var override
    monkeypatch.setenv("HELPDESK_DB_BUSY_TIMEOUT_MS", "250")
    app_env = create_app({"DATABASE": tmp_path / "env" / "helpdesk.sqlite3"})
    with app_env.app_context():
        assert get_db().execute("PRAGMA busy_timeout").fetchone()[0] == 250

    # Invalid values fail fast
    for bad in (0, -50, "not-an-int", True):
        with pytest.raises(ValueError):
            create_app({
                "DATABASE": tmp_path / "bad" / "helpdesk.sqlite3",
                "DB_BUSY_TIMEOUT_MS": bad,
            })


def test_incident_harness_no_docker(tmp_path):
    rc = run_incidents.main(["--no-docker", "--output-dir", str(tmp_path)])
    assert rc == 0
    report = json.loads((tmp_path / "incidents-report.json").read_text(encoding="utf-8"))
    transcript = (tmp_path / "incidents-transcript.txt").read_text(encoding="utf-8")
    assert report["all_passed"] is True
    assert report["mode"] == "no-docker"
    assert [inc["id"] for inc in report["incidents"]] == ["INC-01", "INC-02", "INC-03"]
    assert "scrypt:" not in transcript
    assert "pbkdf2:" not in transcript
