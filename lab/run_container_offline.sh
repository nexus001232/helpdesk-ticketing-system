#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -n "${HELPDESK_VENV_PYTHON:-}" ]]; then
    VENV_PY="$HELPDESK_VENV_PYTHON"
elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    VENV_PY="$REPO_ROOT/.venv/bin/python"
else
    VENV_PY="$(command -v python3)"
fi
PYDEPS_DIR="${HELPDESK_PYDEPS_DIR:-$("$VENV_PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')}"
IMAGE="${HELPDESK_DOCKER_IMAGE:-jarvis-os:local}"
CONTAINER_NAME="helpdesk-offline-smoke-$$-$RANDOM"
TMP_DATA_DIR="$(mktemp -d -t helpdesk-smoke-XXXXXX)"

cleanup() {
    docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
    rm -rf "$TMP_DATA_DIR"
}
trap cleanup EXIT

chmod 0777 "$TMP_DATA_DIR"

HOST_PORT="$("$VENV_PY" -B -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
OPERATOR_PASS="$("$VENV_PY" -B -c 'import secrets; print("smoke-" + secrets.token_hex(8))')"
PASSWORD_HASH="$("$VENV_PY" -B -c 'import sys; from werkzeug.security import generate_password_hash; print(generate_password_hash(sys.argv[1]))' "$OPERATOR_PASS")"
WEBHOOK_SECRET="$("$VENV_PY" -B -c 'import secrets; print("whsec-" + secrets.token_hex(12))')"

docker run --pull=never -d \
    --name "$CONTAINER_NAME" \
    --read-only \
    --cap-drop ALL \
    --security-opt no-new-privileges:true \
    --tmpfs /tmp \
    -p "127.0.0.1:${HOST_PORT}:5198" \
    -v "${REPO_ROOT}:/app:ro" \
    -v "${PYDEPS_DIR}:/opt/pydeps:ro" \
    -v "${TMP_DATA_DIR}:/data:rw" \
    -w /app \
    -e PYTHONPATH=/opt/pydeps:/app \
    -e HELPDESK_DATABASE=/data/helpdesk.sqlite3 \
    -e HELPDESK_DB_BUSY_TIMEOUT_MS=5000 \
    -e "HELPDESK_PASSWORD_HASH=${PASSWORD_HASH}" \
    -e "HELPDESK_WEBHOOK_SECRET=${WEBHOOK_SECRET}" \
    --entrypoint /bin/sh \
    "$IMAGE" \
    -c "python3 -B -m flask --app helpdesk:create_app init-db && exec python3 -B -m flask --app helpdesk:create_app run --host 0.0.0.0 --port 5198 --no-debugger --no-reload" \
    >/dev/null

"$VENV_PY" -B - "$HOST_PORT" "$OPERATOR_PASS" "$WEBHOOK_SECRET" <<'PY'
import base64
import hashlib
import hmac
import json
import socket
import sys
import time
import urllib.error
import urllib.request

port = int(sys.argv[1])
password = sys.argv[2]
webhook_secret = sys.argv[3]

deadline = time.monotonic() + 15.0
while time.monotonic() < deadline:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1.0)
        break
    except urllib.error.HTTPError:
        break
    except (OSError, urllib.error.URLError, ConnectionError):
        time.sleep(0.15)
else:
    raise SystemExit("Container did not answer HTTP in time")

def req(path, method="GET", headers=None, body=None):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")

auth = {"Authorization": "Basic " + base64.b64encode(f"operator:{password}".encode()).decode()}

code_unauth, _ = req("/healthz")
assert code_unauth == 401, f"Expected 401 unauth /healthz, got {code_unauth}"

code_health, body_health = req("/healthz", headers=auth)
assert code_health == 200 and json.loads(body_health) == {"database": "reachable", "status": "ok", "tickets": 0}, (
    code_health, body_health
)

payload = json.dumps({
    "title": "Offline container smoke ticket",
    "description": "Verified via HMAC webhook against jarvis-os:local container.",
    "category": "Access",
    "priority": "Low",
}).encode("utf-8")
sig = "sha256=" + hmac.new(webhook_secret.encode(), payload, hashlib.sha256).hexdigest()
code_wh, body_wh = req(
    "/api/webhooks/intake",
    method="POST",
    headers={
        "Content-Type": "application/json",
        "X-Delivery-Id": "offline-smoke-001",
        "X-Helpdesk-Signature": sig,
    },
    body=payload,
)
assert code_wh == 201 and json.loads(body_wh) == {"replayed": False, "ticket_id": 1}, (code_wh, body_wh)

code_health2, body_health2 = req("/healthz", headers=auth)
assert code_health2 == 200 and json.loads(body_health2)["tickets"] == 1, (code_health2, body_health2)

print(
    f"Offline container smoke passed: unauth=/healthz->{code_unauth}, "
    f"auth=/healthz->{code_health} (tickets=0), webhook->{code_wh} (ticket_id=1), "
    f"auth=/healthz->{code_health2} (tickets=1)."
)
PY
