#!/usr/bin/env python3
"""Reproducible disposable incident harness for the Helpdesk Technical Support Lab.

Runs three real operational incidents against disposable environments and captures
genuine HTTP status codes, SQLite errors, logs, remediation steps, and recovery
verification into lab/evidence/incidents-report.json and
lab/evidence/incidents-transcript.txt.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from werkzeug.security import generate_password_hash

REPO_ROOT = Path(__file__).resolve().parent.parent
EVIDENCE_DIR = REPO_ROOT / "lab" / "evidence"
DOCKER_IMAGE = os.environ.get("HELPDESK_DOCKER_IMAGE", "jarvis-os:local")


def _resolve_pydeps_dir() -> Path:
    env_dir = os.environ.get("HELPDESK_PYDEPS_DIR")
    if env_dir:
        return Path(env_dir)
    venv_site = (
        REPO_ROOT
        / ".venv"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if venv_site.is_dir():
        return venv_site
    return Path(sysconfig.get_path("purelib"))


PYDEPS_DIR = _resolve_pydeps_dir()


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def wait_for_http(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            http_request(f"http://127.0.0.1:{port}/healthz", timeout=1.0)
            return
        except (OSError, urllib.error.URLError, ConnectionError):
            time.sleep(0.15)
    raise TimeoutError(f"Service on 127.0.0.1:{port} did not answer HTTP within {timeout}s")


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    if opener is None:
        opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", errors="replace")


def make_cookie_opener() -> urllib.request.OpenerDirector:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect())


def extract_hidden_field(html: str, name: str) -> str:
    match = re.search(rf'name="{re.escape(name)}" value="([^"]+)"', html)
    if not match:
        raise RuntimeError(f"Missing hidden field {name!r} in HTML response")
    return match.group(1)


def init_sqlite_db(db_path: Path) -> None:
    schema = (REPO_ROOT / "helpdesk" / "schema.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(schema)
        conn.commit()
    finally:
        conn.close()


def start_local_server(
    *,
    port: int,
    db_path: Path,
    password_hash: str | None = None,
    webhook_secret: str | None = None,
    busy_timeout_ms: int | None = None,
) -> tuple[subprocess.Popen[str], Path]:
    log_file = db_path.parent / f"server-{port}-{secrets.token_hex(4)}.log"
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("HELPDESK_"):
            del env[key]
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["HELPDESK_DATABASE"] = str(db_path)
    if password_hash is not None:
        env["HELPDESK_PASSWORD_HASH"] = password_hash
    if webhook_secret is not None:
        env["HELPDESK_WEBHOOK_SECRET"] = webhook_secret
    if busy_timeout_ms is not None:
        env["HELPDESK_DB_BUSY_TIMEOUT_MS"] = str(busy_timeout_ms)

    cmd = [
        sys.executable,
        "-B",
        "-m",
        "flask",
        "--app",
        "helpdesk:create_app",
        "run",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-debugger",
        "--no-reload",
    ]
    handle = log_file.open("w+", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    handle.close()
    wait_for_http(port)
    return proc, log_file


def stop_local_server(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def extract_error_lines(log_text: str) -> list[str]:
    interesting = []
    for line in log_text.splitlines():
        if any(
            token in line
            for token in (
                "OperationalError",
                "readonly database",
                "database is locked",
                "Exception on",
                "ERROR in app",
            )
        ):
            interesting.append(line.strip())
    return interesting[-6:]


def run_inc01_docker(transcript: list[str]) -> dict:
    transcript.append("=== INC-01: Linux Service / Container Fail-Closed & Read-Only DB (Docker) ===")
    password = f"inc01-{secrets.token_hex(8)}"
    password_hash = generate_password_hash(password)
    auth_hdr = {"Authorization": basic_auth_header("operator", password)}
    containers: list[str] = []
    tmpdir = Path(tempfile.mkdtemp(prefix="helpdesk-inc01-"))

    def start_container(
        label: str,
        *,
        data_dir: Path,
        mount_mode: str,
        include_password_hash: bool,
    ) -> tuple[str, int]:
        name = f"helpdesk-inc01-{label}-{secrets.token_hex(4)}"
        port = pick_free_port()
        cmd = [
            "docker",
            "run",
            "--pull=never",
            "-d",
            "--name",
            name,
            "-p",
            f"127.0.0.1:{port}:5198",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{PYDEPS_DIR}:/opt/pydeps:ro",
            "-v",
            f"{data_dir}:/data:{mount_mode}",
            "-w",
            "/app",
            "-e",
            "PYTHONPATH=/opt/pydeps:/app",
            "-e",
            "HELPDESK_DATABASE=/data/helpdesk.sqlite3",
            "-e",
            "HELPDESK_DB_BUSY_TIMEOUT_MS=5000",
        ]
        if include_password_hash:
            cmd.extend(["-e", f"HELPDESK_PASSWORD_HASH={password_hash}"])
        cmd.extend([
            "--entrypoint",
            "python3",
            DOCKER_IMAGE,
            "-B",
            "-m",
            "flask",
            "--app",
            "helpdesk:create_app",
            "run",
            "--host",
            "0.0.0.0",
            "--port",
            "5198",
            "--no-debugger",
            "--no-reload",
        ])
        containers.append(name)
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        sanitized_cmd = (
            f"docker run -d --name {name} -p 127.0.0.1:{port}:5198 "
            f"-v <repo>:/app:ro -v <pydeps>:/opt/pydeps:ro -v <data>:/data:{mount_mode} "
            f"{'-e HELPDESK_PASSWORD_HASH=<redacted> ' if include_password_hash else ''}"
            f"{DOCKER_IMAGE} python3 -B -m flask --app helpdesk:create_app run --host 0.0.0.0 --port 5198"
        )
        transcript.append(f"$ {sanitized_cmd}")
        transcript.append(f"container_id={res.stdout.strip()[:12]}")
        wait_for_http(port)
        return name, port

    try:
        # Failure A: missing HELPDESK_PASSWORD_HASH -> fail-closed 503
        data_a = tmpdir / "data_a"
        data_a.mkdir()
        init_sqlite_db(data_a / "helpdesk.sqlite3")
        os.chmod(data_a, 0o777)
        os.chmod(data_a / "helpdesk.sqlite3", 0o666)
        cname_a, port_a = start_container("fail-a", data_dir=data_a, mount_mode="rw", include_password_hash=False)
        status_a_root, _, body_a_root = http_request(f"http://127.0.0.1:{port_a}/")
        status_a_health, _, body_a_health = http_request(f"http://127.0.0.1:{port_a}/healthz")
        transcript.append(f"GET / -> HTTP {status_a_root} ({body_a_root.strip()})")
        transcript.append(f"GET /healthz -> HTTP {status_a_health} ({body_a_health.strip()})")

        # Failure B: read-only mounted DB dir (:ro) -> read succeeds, ticket write fails with 500 + readonly database
        data_b = tmpdir / "data_b"
        data_b.mkdir()
        init_sqlite_db(data_b / "helpdesk.sqlite3")
        os.chmod(data_b, 0o755)
        os.chmod(data_b / "helpdesk.sqlite3", 0o644)
        cname_b, port_b = start_container("fail-b", data_dir=data_b, mount_mode="ro", include_password_hash=True)
        opener_b = make_cookie_opener()
        status_b_health, _, body_b_health = http_request(
            f"http://127.0.0.1:{port_b}/healthz", headers=auth_hdr, opener=opener_b
        )
        status_b_form, _, body_b_form = http_request(
            f"http://127.0.0.1:{port_b}/tickets/new", headers=auth_hdr, opener=opener_b
        )
        csrf_b = extract_hidden_field(body_b_form, "csrf_token")
        form_data = urllib.parse.urlencode({
            "csrf_token": csrf_b,
            "title": "INC-01 readonly mount probe",
            "description": "Verifying write failure on read-only DB volume.",
            "category": "Software",
            "priority": "High",
        }).encode("utf-8")
        status_b_post, _, _ = http_request(
            f"http://127.0.0.1:{port_b}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=form_data,
            opener=opener_b,
        )
        logs_b = subprocess.run(
            ["docker", "logs", cname_b], capture_output=True, text=True, check=True
        )
        err_lines_b = extract_error_lines(logs_b.stdout + "\n" + logs_b.stderr)
        transcript.append(f"GET /healthz (ro mount) -> HTTP {status_b_health} {body_b_health.strip()}")
        transcript.append(f"GET /tickets/new (ro mount) -> HTTP {status_b_form}")
        transcript.append(f"POST /tickets/new (ro mount) -> HTTP {status_b_post}")
        for line in err_lines_b:
            transcript.append(f"  log: {line}")

        # Remediation & Recovery: valid password hash + writable DB dir
        data_c = tmpdir / "data_c"
        data_c.mkdir()
        init_sqlite_db(data_c / "helpdesk.sqlite3")
        os.chmod(data_c, 0o777)
        os.chmod(data_c / "helpdesk.sqlite3", 0o666)
        cname_c, port_c = start_container("recover", data_dir=data_c, mount_mode="rw", include_password_hash=True)
        opener_c = make_cookie_opener()
        status_c_health_before, _, body_c_health_before = http_request(
            f"http://127.0.0.1:{port_c}/healthz", headers=auth_hdr, opener=opener_c
        )
        _, _, body_c_form = http_request(
            f"http://127.0.0.1:{port_c}/tickets/new", headers=auth_hdr, opener=opener_c
        )
        csrf_c = extract_hidden_field(body_c_form, "csrf_token")
        form_c = urllib.parse.urlencode({
            "csrf_token": csrf_c,
            "title": "INC-01 recovery verification ticket",
            "description": "Created after restoring writable database volume and operator hash.",
            "category": "Access",
            "priority": "Medium",
        }).encode("utf-8")
        status_c_post, headers_c_post, _ = http_request(
            f"http://127.0.0.1:{port_c}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=form_c,
            opener=opener_c,
        )
        ticket_loc = headers_c_post.get("Location", "/tickets/1")
        status_c_detail, _, _ = http_request(
            f"http://127.0.0.1:{port_c}{ticket_loc}", headers=auth_hdr, opener=opener_c
        )
        status_c_health_after, _, body_c_health_after = http_request(
            f"http://127.0.0.1:{port_c}/healthz", headers=auth_hdr, opener=opener_c
        )
        transcript.append(f"Recovery GET /healthz (before) -> HTTP {status_c_health_before} {body_c_health_before.strip()}")
        transcript.append(f"Recovery POST /tickets/new -> HTTP {status_c_post} Location={ticket_loc}")
        transcript.append(f"Recovery GET {ticket_loc} -> HTTP {status_c_detail}")
        transcript.append(f"Recovery GET /healthz (after) -> HTTP {status_c_health_after} {body_c_health_after.strip()}")
        transcript.append("")

        assert status_a_root == 503 and status_a_health == 503
        assert status_b_post == 500
        assert any("readonly database" in line for line in err_lines_b)
        assert status_c_health_before == 200
        assert status_c_post == 303
        assert status_c_detail == 200
        assert status_c_health_after == 200
        assert json.loads(body_c_health_after)["tickets"] == 1

        return {
            "id": "INC-01",
            "title": "Service fail-closed without password hash and read-only SQLite mount failure",
            "execution_mode": "docker",
            "image": DOCKER_IMAGE,
            "failure_a": {
                "scenario": "Container started without HELPDESK_PASSWORD_HASH",
                "root_status": status_a_root,
                "healthz_status": status_a_health,
                "body": body_a_health.strip(),
            },
            "failure_b": {
                "scenario": "Container started with read-only mounted DB directory (/data:ro)",
                "healthz_status": status_b_health,
                "create_post_status": status_b_post,
                "log_excerpt": err_lines_b,
            },
            "remediation_and_recovery": {
                "healthz_before_status": status_c_health_before,
                "healthz_before_body": json.loads(body_c_health_before),
                "create_post_status": status_c_post,
                "detail_get_status": status_c_detail,
                "healthz_after_status": status_c_health_after,
                "healthz_after_body": json.loads(body_c_health_after),
            },
            "passed": True,
        }
    finally:
        for cname in containers:
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True, text=True)
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_inc01_local(transcript: list[str]) -> dict:
    transcript.append("=== INC-01: Linux Service Fail-Closed & Read-Only DB (Local --no-docker mode) ===")
    password = f"inc01-{secrets.token_hex(8)}"
    password_hash = generate_password_hash(password)
    auth_hdr = {"Authorization": basic_auth_header("operator", password)}
    tmpdir = Path(tempfile.mkdtemp(prefix="helpdesk-inc01-local-"))
    procs: list[subprocess.Popen[str]] = []

    try:
        # Failure A: missing HELPDESK_PASSWORD_HASH
        dir_a = tmpdir / "a"
        dir_a.mkdir()
        db_a = dir_a / "helpdesk.sqlite3"
        init_sqlite_db(db_a)
        port_a = pick_free_port()
        proc_a, _ = start_local_server(port=port_a, db_path=db_a, password_hash=None)
        procs.append(proc_a)
        status_a_root, _, body_a_root = http_request(f"http://127.0.0.1:{port_a}/")
        status_a_health, _, body_a_health = http_request(f"http://127.0.0.1:{port_a}/healthz")
        stop_local_server(proc_a)
        transcript.append(f"GET / -> HTTP {status_a_root} ({body_a_root.strip()})")
        transcript.append(f"GET /healthz -> HTTP {status_a_health} ({body_a_health.strip()})")

        # Failure B: read-only SQLite file & directory
        dir_b = tmpdir / "b"
        dir_b.mkdir()
        db_b = dir_b / "helpdesk.sqlite3"
        init_sqlite_db(db_b)
        os.chmod(db_b, 0o444)
        port_b = pick_free_port()
        proc_b, log_b = start_local_server(port=port_b, db_path=db_b, password_hash=password_hash)
        procs.append(proc_b)
        opener_b = make_cookie_opener()
        status_b_health, _, body_b_health = http_request(
            f"http://127.0.0.1:{port_b}/healthz", headers=auth_hdr, opener=opener_b
        )
        _, _, body_b_form = http_request(
            f"http://127.0.0.1:{port_b}/tickets/new", headers=auth_hdr, opener=opener_b
        )
        csrf_b = extract_hidden_field(body_b_form, "csrf_token")
        form_b = urllib.parse.urlencode({
            "csrf_token": csrf_b,
            "title": "INC-01 readonly file probe",
            "description": "Verifying write failure on read-only SQLite DB.",
            "category": "Software",
            "priority": "High",
        }).encode("utf-8")
        status_b_post, _, _ = http_request(
            f"http://127.0.0.1:{port_b}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=form_b,
            opener=opener_b,
        )
        stop_local_server(proc_b)
        err_lines_b = extract_error_lines(log_b.read_text(encoding="utf-8", errors="replace"))
        transcript.append(f"GET /healthz (ro db) -> HTTP {status_b_health} {body_b_health.strip()}")
        transcript.append(f"POST /tickets/new (ro db) -> HTTP {status_b_post}")
        for line in err_lines_b:
            transcript.append(f"  log: {line}")

        # Remediation & Recovery
        dir_c = tmpdir / "c"
        dir_c.mkdir()
        db_c = dir_c / "helpdesk.sqlite3"
        init_sqlite_db(db_c)
        port_c = pick_free_port()
        proc_c, _ = start_local_server(port=port_c, db_path=db_c, password_hash=password_hash)
        procs.append(proc_c)
        opener_c = make_cookie_opener()
        status_c_health_before, _, body_c_health_before = http_request(
            f"http://127.0.0.1:{port_c}/healthz", headers=auth_hdr, opener=opener_c
        )
        _, _, body_c_form = http_request(
            f"http://127.0.0.1:{port_c}/tickets/new", headers=auth_hdr, opener=opener_c
        )
        csrf_c = extract_hidden_field(body_c_form, "csrf_token")
        form_c = urllib.parse.urlencode({
            "csrf_token": csrf_c,
            "title": "INC-01 recovery verification ticket",
            "description": "Created after restoring writable database and operator hash.",
            "category": "Access",
            "priority": "Medium",
        }).encode("utf-8")
        status_c_post, headers_c_post, _ = http_request(
            f"http://127.0.0.1:{port_c}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=form_c,
            opener=opener_c,
        )
        ticket_loc = headers_c_post.get("Location", "/tickets/1")
        status_c_detail, _, _ = http_request(
            f"http://127.0.0.1:{port_c}{ticket_loc}", headers=auth_hdr, opener=opener_c
        )
        status_c_health_after, _, body_c_health_after = http_request(
            f"http://127.0.0.1:{port_c}/healthz", headers=auth_hdr, opener=opener_c
        )
        stop_local_server(proc_c)
        transcript.append(f"Recovery GET /healthz (before) -> HTTP {status_c_health_before} {body_c_health_before.strip()}")
        transcript.append(f"Recovery POST /tickets/new -> HTTP {status_c_post} Location={ticket_loc}")
        transcript.append(f"Recovery GET {ticket_loc} -> HTTP {status_c_detail}")
        transcript.append(f"Recovery GET /healthz (after) -> HTTP {status_c_health_after} {body_c_health_after.strip()}")
        transcript.append("")

        assert status_a_root == 503 and status_a_health == 503
        assert status_b_post == 500
        assert any("readonly database" in line for line in err_lines_b)
        assert status_c_health_before == 200
        assert status_c_post == 303
        assert status_c_detail == 200
        assert json.loads(body_c_health_after)["tickets"] == 1

        return {
            "id": "INC-01",
            "title": "Service fail-closed without password hash and read-only SQLite mount failure",
            "execution_mode": "local-no-docker",
            "failure_a": {
                "scenario": "Service started without HELPDESK_PASSWORD_HASH",
                "root_status": status_a_root,
                "healthz_status": status_a_health,
                "body": body_a_health.strip(),
            },
            "failure_b": {
                "scenario": "Service started with read-only SQLite database file (0444)",
                "healthz_status": status_b_health,
                "create_post_status": status_b_post,
                "log_excerpt": err_lines_b,
            },
            "remediation_and_recovery": {
                "healthz_before_status": status_c_health_before,
                "healthz_before_body": json.loads(body_c_health_before),
                "create_post_status": status_c_post,
                "detail_get_status": status_c_detail,
                "healthz_after_status": status_c_health_after,
                "healthz_after_body": json.loads(body_c_health_after),
            },
            "passed": True,
        }
    finally:
        for proc in procs:
            stop_local_server(proc)
        for path in (tmpdir / "b" / "helpdesk.sqlite3",):
            if path.exists():
                os.chmod(path, 0o644)
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_inc02(transcript: list[str]) -> dict:
    transcript.append("=== INC-02: API / Webhook Delivery, Signature, Validation & Idempotency ===")
    password = f"inc02-{secrets.token_hex(8)}"
    password_hash = generate_password_hash(password)
    webhook_secret = f"whsec-{secrets.token_hex(12)}"
    tmpdir = Path(tempfile.mkdtemp(prefix="helpdesk-inc02-"))
    db_path = tmpdir / "helpdesk.sqlite3"
    init_sqlite_db(db_path)
    procs: list[subprocess.Popen[str]] = []

    def sign(body: bytes) -> str:
        return "sha256=" + hmac.new(webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    try:
        # Failure A: missing HELPDESK_WEBHOOK_SECRET -> 503
        port_a = pick_free_port()
        proc_a, _ = start_local_server(port=port_a, db_path=db_path, password_hash=password_hash, webhook_secret=None)
        procs.append(proc_a)
        valid_payload = json.dumps({
            "title": "VPN concentrator alert on branch gateway",
            "description": "Automated alert: packet loss exceeded 12% for 5 minutes.",
            "category": "Connectivity",
            "priority": "High",
        }).encode("utf-8")
        status_a, _, body_a = http_request(
            f"http://127.0.0.1:{port_a}/api/webhooks/intake",
            method="POST",
            headers={"Content-Type": "application/json", "X-Delivery-Id": "inc02-unconfigured"},
            body=valid_payload,
        )
        stop_local_server(proc_a)
        transcript.append(f"Failure A (missing secret) POST /api/webhooks/intake -> HTTP {status_a} {body_a.strip()}")

        # Start server with webhook secret configured
        port_b = pick_free_port()
        proc_b, _ = start_local_server(
            port=port_b, db_path=db_path, password_hash=password_hash, webhook_secret=webhook_secret
        )
        procs.append(proc_b)

        # Failure B: invalid signature -> 401
        status_b, _, body_b = http_request(
            f"http://127.0.0.1:{port_b}/api/webhooks/intake",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Delivery-Id": "inc02-bad-sig",
                "X-Helpdesk-Signature": "sha256=" + ("0" * 64),
            },
            body=valid_payload,
        )
        transcript.append(f"Failure B (invalid signature) POST /api/webhooks/intake -> HTTP {status_b} {body_b.strip()}")

        # Failure C: invalid category / missing title -> 422
        bad_payload = json.dumps({
            "title": "",
            "description": "Alert missing title and using unsupported category.",
            "category": "Billing",
            "priority": "High",
        }).encode("utf-8")
        status_c, _, body_c = http_request(
            f"http://127.0.0.1:{port_b}/api/webhooks/intake",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Delivery-Id": "inc02-invalid-fields",
                "X-Helpdesk-Signature": sign(bad_payload),
            },
            body=bad_payload,
        )
        transcript.append(f"Failure C (invalid fields) POST /api/webhooks/intake -> HTTP {status_c} {body_c.strip()}")

        # Remediation & Recovery: valid signed delivery -> 201, duplicate retry -> 200 replayed: true
        status_ok, _, body_ok = http_request(
            f"http://127.0.0.1:{port_b}/api/webhooks/intake",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Delivery-Id": "inc02-delivery-001",
                "X-Helpdesk-Signature": sign(valid_payload),
            },
            body=valid_payload,
        )
        status_replay, _, body_replay = http_request(
            f"http://127.0.0.1:{port_b}/api/webhooks/intake",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Delivery-Id": "inc02-delivery-001",
                "X-Helpdesk-Signature": sign(valid_payload),
            },
            body=valid_payload,
        )
        stop_local_server(proc_b)

        conn = sqlite3.connect(db_path)
        try:
            ticket_count = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
            delivery_count = conn.execute("SELECT COUNT(*) FROM webhook_deliveries").fetchone()[0]
        finally:
            conn.close()

        transcript.append(f"Recovery (valid delivery) POST /api/webhooks/intake -> HTTP {status_ok} {body_ok.strip()}")
        transcript.append(f"Recovery (duplicate retry) POST /api/webhooks/intake -> HTTP {status_replay} {body_replay.strip()}")
        transcript.append(f"SQLite verification: tickets={ticket_count}, webhook_deliveries={delivery_count}")
        transcript.append("")

        assert status_a == 503
        assert status_b == 401
        assert status_c == 422
        assert status_ok == 201 and json.loads(body_ok) == {"replayed": False, "ticket_id": 1}
        assert status_replay == 200 and json.loads(body_replay) == {"replayed": True, "ticket_id": 1}
        assert ticket_count == 1 and delivery_count == 1

        return {
            "id": "INC-02",
            "title": "Webhook intake misconfiguration, signature rejection, payload validation, and idempotent replay",
            "failure_a": {"scenario": "Missing HELPDESK_WEBHOOK_SECRET", "status": status_a, "body": json.loads(body_a)},
            "failure_b": {"scenario": "Invalid X-Helpdesk-Signature", "status": status_b, "body": json.loads(body_b)},
            "failure_c": {"scenario": "Missing title and invalid category", "status": status_c, "body": json.loads(body_c)},
            "remediation_and_recovery": {
                "first_delivery_status": status_ok,
                "first_delivery_body": json.loads(body_ok),
                "duplicate_retry_status": status_replay,
                "duplicate_retry_body": json.loads(body_replay),
                "sqlite_ticket_count": ticket_count,
                "sqlite_delivery_count": delivery_count,
            },
            "passed": True,
        }
    finally:
        for proc in procs:
            stop_local_server(proc)
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_inc03(transcript: list[str]) -> dict:
    transcript.append("=== INC-03: SQLite Write Lock & Optimistic Concurrency Recovery ===")
    password = f"inc03-{secrets.token_hex(8)}"
    password_hash = generate_password_hash(password)
    auth_hdr = {"Authorization": basic_auth_header("operator", password)}
    tmpdir = Path(tempfile.mkdtemp(prefix="helpdesk-inc03-"))
    db_path = tmpdir / "helpdesk.sqlite3"
    backup_path = tmpdir / "backup.sqlite3"
    restored_path = tmpdir / "restored.sqlite3"
    init_sqlite_db(db_path)
    procs: list[subprocess.Popen[str]] = []
    locker: sqlite3.Connection | None = None

    try:
        # Start with low busy timeout (50 ms)
        port_a = pick_free_port()
        proc_a, log_a = start_local_server(
            port=port_a, db_path=db_path, password_hash=password_hash, busy_timeout_ms=50
        )
        procs.append(proc_a)
        opener = make_cookie_opener()

        # Seed initial ticket via UI (version=1)
        _, _, create_html = http_request(f"http://127.0.0.1:{port_a}/tickets/new", headers=auth_hdr, opener=opener)
        csrf = extract_hidden_field(create_html, "csrf_token")
        init_form = urllib.parse.urlencode({
            "csrf_token": csrf,
            "title": "Database lock triage ticket",
            "description": "Baseline ticket for lock and optimistic concurrency verification.",
            "category": "Software",
            "priority": "Medium",
        }).encode("utf-8")
        seed_status, _, _ = http_request(
            f"http://127.0.0.1:{port_a}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=init_form,
            opener=opener,
        )
        assert seed_status == 303

        # Failure A: hold BEGIN IMMEDIATE lock from external connection
        locker = sqlite3.connect(db_path, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        locked_form = urllib.parse.urlencode({
            "csrf_token": csrf,
            "title": "Blocked write during lock",
            "description": "Should fail with database is locked at 50ms timeout.",
            "category": "Hardware",
            "priority": "High",
        }).encode("utf-8")
        status_locked, _, _ = http_request(
            f"http://127.0.0.1:{port_a}/tickets/new",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=locked_form,
            opener=opener,
        )
        locker.execute("ROLLBACK")
        locker.close()
        locker = None
        # Give stderr a brief moment to flush
        time.sleep(0.2)
        err_lines_a = extract_error_lines(log_a.read_text(encoding="utf-8", errors="replace"))
        transcript.append(f"Failure A (50ms busy_timeout under BEGIN IMMEDIATE lock) POST /tickets/new -> HTTP {status_locked}")
        for line in err_lines_a:
            transcript.append(f"  log: {line}")

        # Failure B: stale optimistic concurrency edit (version=1 after update bumped version=2)
        _, _, detail_v1 = http_request(f"http://127.0.0.1:{port_a}/tickets/1", headers=auth_hdr, opener=opener)
        stale_version = extract_hidden_field(detail_v1, "version")
        csrf_detail = extract_hidden_field(detail_v1, "csrf_token")
        update_v1 = urllib.parse.urlencode({
            "csrf_token": csrf_detail,
            "version": stale_version,
            "assignee": "1",
            "status": "In Progress",
            "resolution_notes": "",
        }).encode("utf-8")
        status_bump, _, _ = http_request(
            f"http://127.0.0.1:{port_a}/tickets/1",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=update_v1,
            opener=opener,
        )
        stale_post = urllib.parse.urlencode({
            "csrf_token": csrf_detail,
            "version": stale_version,
            "assignee": "2",
            "status": "In Progress",
            "resolution_notes": "",
        }).encode("utf-8")
        status_conflict, _, body_conflict = http_request(
            f"http://127.0.0.1:{port_a}/tickets/1",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=stale_post,
            opener=opener,
        )
        stop_local_server(proc_a)
        transcript.append(f"Concurrent update (version={stale_version}) -> HTTP {status_bump}")
        transcript.append(f"Failure B (stale version={stale_version} edit) POST /tickets/1 -> HTTP {status_conflict}")

        # Remediation & Recovery: integrity_check, backup + restore, restart with 5000ms timeout, fresh edit v2 -> v3
        src_conn = sqlite3.connect(db_path)
        try:
            integrity_primary = src_conn.execute("PRAGMA integrity_check").fetchone()[0]
            primary_count = src_conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
            bkp_conn = sqlite3.connect(backup_path)
            try:
                src_conn.backup(bkp_conn)
            finally:
                bkp_conn.close()
        finally:
            src_conn.close()

        bkp_read = sqlite3.connect(backup_path)
        try:
            rst_conn = sqlite3.connect(restored_path)
            try:
                bkp_read.backup(rst_conn)
                integrity_restored = rst_conn.execute("PRAGMA integrity_check").fetchone()[0]
                restored_count = rst_conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
            finally:
                rst_conn.close()
        finally:
            bkp_read.close()

        port_b = pick_free_port()
        proc_b, _ = start_local_server(
            port=port_b, db_path=db_path, password_hash=password_hash, busy_timeout_ms=5000
        )
        procs.append(proc_b)
        opener_b = make_cookie_opener()
        _, _, detail_v2 = http_request(f"http://127.0.0.1:{port_b}/tickets/1", headers=auth_hdr, opener=opener_b)
        current_version = extract_hidden_field(detail_v2, "version")
        csrf_v2 = extract_hidden_field(detail_v2, "csrf_token")
        fresh_edit = urllib.parse.urlencode({
            "csrf_token": csrf_v2,
            "version": current_version,
            "assignee": "2",
            "status": "Resolved",
            "resolution_notes": "Lock cleared, busy timeout restored to 5000ms, backup verified.",
        }).encode("utf-8")
        status_recovered, _, _ = http_request(
            f"http://127.0.0.1:{port_b}/tickets/1",
            method="POST",
            headers={**auth_hdr, "Content-Type": "application/x-www-form-urlencoded"},
            body=fresh_edit,
            opener=opener_b,
        )
        stop_local_server(proc_b)

        verify_conn = sqlite3.connect(db_path)
        try:
            final_row = verify_conn.execute("SELECT status, version FROM tickets WHERE id = 1").fetchone()
        finally:
            verify_conn.close()

        transcript.append(f"PRAGMA integrity_check (primary) -> {integrity_primary} (tickets={primary_count})")
        transcript.append(f"Backup & restore PRAGMA integrity_check -> {integrity_restored} (tickets={restored_count})")
        transcript.append(
            f"Recovery (5000ms timeout, version={current_version} edit) POST /tickets/1 -> "
            f"HTTP {status_recovered}, final status={final_row[0]}, version={final_row[1]}"
        )
        transcript.append("")

        assert status_locked == 500
        assert any("database is locked" in line for line in err_lines_a)
        assert status_bump == 303
        assert status_conflict == 409 and "This ticket changed" in body_conflict
        assert integrity_primary == "ok" and integrity_restored == "ok"
        assert primary_count == restored_count == 1
        assert status_recovered == 303 and final_row == ("Resolved", 3)

        return {
            "id": "INC-03",
            "title": "SQLite write lock contention, optimistic concurrency 409, and backup/restore recovery",
            "failure_a": {
                "scenario": "External BEGIN IMMEDIATE lock with HELPDESK_DB_BUSY_TIMEOUT_MS=50",
                "create_post_status": status_locked,
                "log_excerpt": err_lines_a,
            },
            "failure_b": {
                "scenario": "Stale edit submitting version=1 after update bumped version=2",
                "concurrent_update_status": status_bump,
                "stale_edit_status": status_conflict,
            },
            "remediation_and_recovery": {
                "primary_integrity_check": integrity_primary,
                "restored_integrity_check": integrity_restored,
                "primary_ticket_count": primary_count,
                "restored_ticket_count": restored_count,
                "busy_timeout_ms": 5000,
                "fresh_edit_status": status_recovered,
                "final_ticket_status": final_row[0],
                "final_ticket_version": final_row[1],
            },
            "passed": True,
        }
    finally:
        if locker is not None:
            try:
                locker.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            locker.close()
        for proc in procs:
            stop_local_server(proc)
        shutil.rmtree(tmpdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Helpdesk Support Lab incident simulations.")
    parser.add_argument(
        "--no-docker",
        action="store_true",
        help="Run INC-01 against a local loopback server instead of Docker (for CI runners without Docker).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=EVIDENCE_DIR,
        help="Directory to write incidents-report.json and incidents-transcript.txt.",
    )
    args = parser.parse_args(argv)

    transcript: list[str] = [
        f"Helpdesk Support Lab Incident Run ({datetime.now(timezone.utc).isoformat()})",
        f"Mode: {'no-docker' if args.no_docker else 'docker'}",
        "",
    ]

    inc01 = run_inc01_local(transcript) if args.no_docker else run_inc01_docker(transcript)
    inc02 = run_inc02(transcript)
    inc03 = run_inc03(transcript)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "no-docker" if args.no_docker else "docker",
        "incidents": [inc01, inc02, inc03],
        "all_passed": all(item["passed"] for item in (inc01, inc02, inc03)),
    }

    args.output_dir.mkdir(parents=True, exist_ok=True)
    report_path = args.output_dir / "incidents-report.json"
    transcript_path = args.output_dir / "incidents-transcript.txt"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    transcript_path.write_text("\n".join(transcript) + "\n", encoding="utf-8")

    print(f"All 3 incidents passed ({report['mode']}). Evidence written to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
