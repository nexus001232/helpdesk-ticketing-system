# KB-03: SQLite Write Lock Contention (500) and Stale Edit Conflicts (409)

## Symptom
- **Failure A:** Ticket creation or updates (`POST /tickets/new` or `POST /tickets/<id>`) fail with HTTP `500` during concurrent database activity.
- **Failure B:** An operator saving changes to a ticket receives HTTP `409` with the message `This ticket changed. Review the current values before editing.`

## Diagnostic Commands
```bash
# Inspect recent application logs for SQLite lock errors
grep -E "OperationalError|database is locked" /path/to/app.log

# Check database integrity and current busy timeout
sqlite3 "$HELPDESK_DATABASE" "PRAGMA integrity_check;"
echo "HELPDESK_DB_BUSY_TIMEOUT_MS=${HELPDESK_DB_BUSY_TIMEOUT_MS:-5000}"

# Take an online SQLite backup and verify the restored copy
python3 -c '
import sqlite3
src = sqlite3.connect("helpdesk.sqlite3")
dst = sqlite3.connect("backup.sqlite3")
src.backup(dst)
print(dst.execute("PRAGMA integrity_check").fetchone()[0])
src.close(); dst.close()
'
```

## Root Cause
- **Failure A:** An external connection held an uncommitted `BEGIN IMMEDIATE` write transaction while Helpdesk ran with a short busy timeout (`HELPDESK_DB_BUSY_TIMEOUT_MS=50`). SQLite timed out waiting for the lock and raised `sqlite3.OperationalError: database is locked`.
- **Failure B:** Optimistic concurrency control detected that the submitted form `version` (`1`) was older than the stored ticket `version` (`2`) after another update had already committed, preventing a silent overwrite.

## Remediation
1. Identify and release or terminate the external process holding the open SQLite write transaction.
2. Run `PRAGMA integrity_check` to confirm database health (`ok`).
3. Restore `HELPDESK_DB_BUSY_TIMEOUT_MS=5000` (default) and restart the service so brief write contention waits cleanly instead of failing immediately.
4. Perform an online SQLite backup (`sqlite3.Connection.backup`) and verify the restored copy matches the primary ticket count and passes `PRAGMA integrity_check`.
5. For HTTP `409` conflicts, reload the ticket detail page to pick up the latest `version` and resubmit the update.

## Recovery Verification
Verified in disposable run (`INC-03`):
- Under an external `BEGIN IMMEDIATE` lock with `HELPDESK_DB_BUSY_TIMEOUT_MS=50`, `POST /tickets/new` returned HTTP `500` and logged `sqlite3.OperationalError: database is locked`.
- After a concurrent update bumped `version=1` to `version=2` (`303`), submitting a stale `version=1` edit returned HTTP `409`.
- After releasing the lock, `PRAGMA integrity_check` returned `ok` on both the primary database (`tickets=1`) and a backup-and-restored copy (`tickets=1`).
- Restarting with `HELPDESK_DB_BUSY_TIMEOUT_MS=5000` and submitting a fresh edit against `version=2` succeeded with HTTP `303`, advancing the ticket to `status=Resolved`, `version=3`.

## Customer-Facing Resolution Note
Temporary ticket save errors were caused by a stuck background database write lock combined with a too-short wait timeout. We cleared the lock, confirmed the database passed integrity checks and backup verification, and restored the standard wait timeout. Separate edit-conflict warnings occurred when two updates touched the same ticket at once; reloading the ticket and saving again now works normally without losing prior updates.
