"""Regression coverage for malformed signed webhook requests."""
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path

from helpdesk import create_app
from helpdesk.db import get_db, init_db


class WebhookInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.secret = b"synthetic-test-secret"
        self.app = create_app({
            "TESTING": True,
            "DATABASE": Path(self.tmp.name) / "test.sqlite",
            "WEBHOOK_SECRET": self.secret.decode(),
        })
        with self.app.app_context():
            init_db()
        self.client = self.app.test_client()

    def send(self, payload=None, signature=None, delivery="test-1"):
        body = json.dumps(payload if payload is not None else {
            "title": "Synthetic ticket", "description": "Test only",
            "category": "Software", "priority": "Medium",
        }).encode()
        if signature is None:
            signature = "sha256=" + hmac.new(self.secret, body, hashlib.sha256).hexdigest()
        return self.client.post("/api/webhooks/intake", data=body, headers={
            "Content-Type": "application/json", "X-Delivery-Id": delivery,
            "X-Helpdesk-Signature": signature,
        })

    def counts(self):
        with self.app.app_context():
            db = get_db()
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("tickets", "webhook_deliveries"))

    def test_invalid_signature_returns_401_without_writes(self):
        for value in ("sha256=é", "sha256=" + "g" * 64, "sha256=abc", "sha256=" + "0" * 64):
            with self.subTest(signature=value):
                self.assertEqual(self.send(signature=value).status_code, 401)
        self.assertEqual(self.counts(), (0, 0))

    def test_invalid_unicode_returns_422_without_writes(self):
        payload = {"title": "\ud800", "description": "Test only",
                   "category": "Software", "priority": "Medium"}
        response = self.send(payload)
        self.assertEqual(response.status_code, 422)
        self.assertIn("title", response.get_json()["fields"])
        self.assertEqual(self.counts(), (0, 0))

    def test_valid_signature_and_replay(self):
        first = self.send()
        self.assertEqual(first.status_code, 201)
        replay = self.send()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(first.get_json()["ticket_id"], replay.get_json()["ticket_id"])
        self.assertEqual(self.counts(), (1, 1))
