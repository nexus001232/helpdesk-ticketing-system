# IT Help Desk Ticketing System

A local portfolio project that demonstrates how an entry-level service desk captures, prioritizes, assigns, and closes support requests. The queue makes ticket ownership and overdue work visible, while resolution notes record the fix and how it was verified.

The project uses fictional support scenarios and technician identities. It has no organizational affiliation and is intended for local demonstrations with sample data.

## Run locally

Use Python 3.11 or later. The example uses a POSIX shell. On Windows, activate the environment with `.\.venv\Scripts\Activate.ps1` in PowerShell.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python demo.py
```

Open `http://127.0.0.1:5198` with username `operator` and the temporary password you chose at the prompt. The launcher creates a disposable SQLite database with nine fictional tickets and three technicians. Stop with Ctrl+C to discard the demo and close the private browser session to clear cached Basic credentials. The separate Flask CLI uses the instance database. Normal HTTP access fails closed without a Werkzeug password hash in `HELPDESK_PASSWORD_HASH`. Use a private loopback environment. A shared deployment requires TLS, rate limits, individual access controls and audit logging.

## How it works

- New tickets start Open and unassigned. A technician can be selected at any point before closure.
- Tickets move from Open to In Progress to Resolved to Closed. Resolving requires a note. Closing preserves the original resolution timestamp and makes the record read-only.
- The queue combines title, description, or ticket ID search with category, priority, status, and assignee filters. Metrics always describe the full queue. Active includes Open and In Progress. Completed includes Resolved and Closed.
- The target is 4 elapsed hours for High, 24 for Medium, and 72 for Low. Active tickets become overdue when they reach their UTC target. The queue sorts overdue tickets first, then by priority and most recent creation.
- Export CSV downloads the full set of matching rows with notes and timestamps. The exporter quotes CSV fields and prefixes formula-like text so the included sample records can be opened as spreadsheet data.

## Technical Support Lab

[Watch the incident investigation](docs/incident-walkthrough.webm) or [read the scrubbed transcript](docs/incident-walkthrough-transcript.txt). A read-only database can pass a health check and still reject a ticket. The walkthrough follows the failed write through Docker logs, mount repair, a successful browser submission and a retried monitoring alert.

- [KB-01 · Startup and read-only SQLite](docs/kb/KB-01-service-fail-closed-and-readonly-db.md) covers missing operator configuration and write failures. Use operator Basic auth for `GET /healthz`. It reports database reachability and ticket count. Verify writes separately with a synthetic ticket.
- [KB-02 · Webhook signatures and retries](docs/kb/KB-02-webhook-signature-and-idempotency.md) covers `POST /api/webhooks/intake`. Set `HELPDESK_WEBHOOK_SECRET` and sign the exact JSON bytes with HMAC-SHA256. Send `X-Helpdesk-Signature: sha256=<hex>` and a unique `X-Delivery-Id`. An identical retry returns the original ticket ID with HTTP 200. Changing the body under that ID returns 409.
- [KB-03 · Lock recovery](docs/kb/KB-03-sqlite-lock-and-recovery.md) shows how to diagnose a blocked writer. Set `HELPDESK_DB_BUSY_TIMEOUT_MS` to a positive integer to tune SQLite's lock wait (default 5000 ms).

With the development requirements installed, run all three exercises locally and inspect the generated report and transcript.

```bash
python -B lab/run_incidents.py --no-docker --output-dir "$(mktemp -d)"
```

For an offline Docker run, omit `--no-docker`. Run `bash lab/run_container_offline.sh` for a separate smoke test. Both require a cached Linux image with compatible Python (`HELPDESK_DOCKER_IMAGE`, default `jarvis-os:local`) and matching installed packages. Override the mounted site-packages directory with `HELPDESK_PYDEPS_DIR`. The smoke script uses `HELPDESK_VENV_PYTHON`, then `.venv/bin/python`, then `python3`.

For an interactive container, stop the local demo first. Compose builds the app and serves it on loopback port 5198. Its temporary database disappears when the container stops.

```bash
export HELPDESK_PASSWORD_HASH="$(python -c 'from getpass import getpass; from werkzeug.security import generate_password_hash; print(generate_password_hash(getpass("Temporary operator password: ")))')"
docker compose up --build
```

[CI](.github/workflows/ci.yml) runs pytest and the three local incidents, validates Compose and the Dockerfile health probe, and checks tracked text for machine-specific paths.

## Architecture

Flask routes handle requests and validate input. Jinja templates render the queue and forms with a single CSS file. SQLite stores tickets, technicians and webhook deliveries. SQL binds user values as parameters. The schema checks ticket states and timestamps. Form tokens protect browser writes, and a version check prevents stale forms from overwriting newer updates.

| Path | Purpose |
| --- | --- |
| `helpdesk/__init__.py` | Flask app factory, configuration, and error pages |
| `helpdesk/tickets.py` | Ticket forms, workflow, queue, and CSV export |
| `helpdesk/db.py` and `helpdesk/schema.sql` | SQLite connections, schema, and CLI commands |
| `helpdesk/demo.py` | Fictional tickets with dates relative to seeding |
| `helpdesk/templates/` and `helpdesk/static/` | Server-rendered pages and styles |
| `tests/` | pytest suite using isolated SQLite files and Flask's test client |

## Tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

The suite exercises ticket creation, assignment, resolution, closure, validation, stale updates, search, filtering, overdue boundaries, demo seeding, and CSV handling. Tests use temporary databases and require no external services.

## Screenshots

### Seeded ticket queue

![Seeded ticket queue with four metrics, filters, and overdue tickets](docs/ticket-queue.png)

### Ticket detail

![VPN ticket detail with assignment, resolution notes, and timestamps](docs/ticket-detail.png)

## 60-second demo

[Open the timed demo script](docs/demo-script.md) or [watch the recorded workflow](workflow.webm).

## Limitations

This is a single-process local demo. It has one operator account and lacks per-user roles, email integration and audit history. Each ticket holds one current resolution note. Due times use elapsed hours around the clock, with no business-hours calendar or pause rules. The queue and CSV load all matching rows and are designed for a small demo database. Treat all form fields and exports as fictional demo data.

## Portfolio notes

- Built a Flask and SQLite service desk with authenticated access, overdue triage and optimistic concurrency checks.
- Verified the ticket lifecycle in Chrome, including assignment, resolution notes and read-only closure.

Discuss how a version mismatch protects a technician's newer edits and why elapsed-hour deadlines differ from business-hour targets. See the [mobile queue](docs/mobile.png).

## Distribution

See [LICENSE](LICENSE) for the project license and [THIRD_PARTY.md](THIRD_PARTY.md) for the licenses of separately installed dependencies.
