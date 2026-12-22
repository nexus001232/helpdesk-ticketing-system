# KB-01: Service Fail-Closed (503) and Read-Only Database Writes (500)

## Symptom
- **Failure A:** All operator routes (`GET /`, `GET /healthz`) return HTTP `503` with body `Operator access is not configured.` immediately after container startup.
- **Failure B:** Operator login and reads work (`GET /healthz` returns `200`, `GET /tickets/new` returns `200`), but submitting a new ticket (`POST /tickets/new`) fails with HTTP `500`.

## Diagnostic Commands
```bash
# Check container health and environment presence (never print secret values)
docker inspect --format '{{.State.Status}}' <container>
docker exec <container> /bin/sh -c 'test -n "$HELPDESK_PASSWORD_HASH" && echo "hash=set" || echo "hash=missing"'

# Probe /healthz with operator credentials
curl -i -u operator http://127.0.0.1:5198/healthz

# Inspect volume mount mode and application logs
docker inspect --format '{{range .Mounts}}{{.Destination}} rw={{.RW}} {{end}}' <container>
docker logs --tail 50 <container>
```

## Root Cause
- **Failure A:** `HELPDESK_PASSWORD_HASH` was unset in the container environment. Helpdesk intentionally fails closed (`503`) rather than allowing unauthenticated operator access.
- **Failure B:** The SQLite data directory (`/data`) was mounted read-only (`:ro`) or lacked write permissions for container UID `10001`. Reads succeeded, while write transactions raised `sqlite3.OperationalError: attempt to write a readonly database`.

## Remediation
1. Generate a Werkzeug password hash and pass it via `HELPDESK_PASSWORD_HASH` (environment file or secret store; never commit or echo in logs).
2. Mount the SQLite data directory read-write (`:rw`) with write permissions for container UID `10001:10001`.
3. Restart the container cleanly so the app opens the writable database path.

## Recovery Verification
Verified in disposable Docker run (`INC-01`, `jarvis-os:local`):
- `GET /healthz` returned HTTP `200` with `{"database":"reachable","status":"ok","tickets":0}`.
- `POST /tickets/new` returned HTTP `303` (`Location: /tickets/1`).
- `GET /tickets/1` returned HTTP `200`.
- Follow-up `GET /healthz` returned HTTP `200` with `{"database":"reachable","status":"ok","tickets":1}`.

## Customer-Facing Resolution Note
We identified two configuration issues during service startup: operator sign-in protection was not yet initialized, and the ticket storage volume was mounted in read-only mode. We restored the sign-in configuration, switched the storage volume to writable access, and restarted the service. Ticket viewing and new ticket creation are verified and operating normally.
