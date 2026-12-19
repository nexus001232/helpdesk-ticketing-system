# Each scenario is invented. Ages are relative to the first successful seed.
from .tickets import DUE_HOURS, now_seconds

DEMO_TICKETS = (
    (
        "vpn", "VPN connects, then drops after sign-in",
        "On home Wi-Fi, the VPN disconnects within a minute. Public sites load normally. "
        "The issue started after yesterday's client update.",
        "Connectivity", "High", "In Progress", 1, 6,
        "The wired connection reproduces the issue. Collected the VPN client log and recorded the disconnect time.",
    ),
    (
        "mfa", "Authenticator prompts stopped after a phone swap",
        "The demo requester still knows their password but cannot approve the sign-in prompt "
        "after moving to a replacement phone.",
        "Access", "High", "Open", None, 2, "",
    ),
    (
        "printer", "Shared printer shows Offline on one laptop",
        "Other lab devices can print to the same queue. The affected laptop shows the printer "
        "as Offline and has two jobs waiting.",
        "Printing", "Medium", "Open", None, 28, "",
    ),
    (
        "dock", "Second monitor stays blank after docking",
        "The built-in screen works. The external monitor wakes when connected directly, but "
        "shows no signal through the USB-C dock.",
        "Hardware", "Medium", "In Progress", 2, 12,
        "Confirmed the monitor and cable work when connected directly. Checking the dock firmware version.",
    ),
    (
        "spreadsheet", "Spreadsheet app freezes when opening a template",
        "A blank workbook opens normally. The fictional inventory template freezes on launch "
        "only when the reporting add-in is enabled.",
        "Software", "Medium", "Resolved", 3, 20,
        "Isolated an outdated add-in in safe mode. Updated the add-in and reopened the template twice.",
    ),
    (
        "audio", "USB headset missing from meeting audio devices",
        "The headset lights up but is absent from the meeting app's device list. Laptop "
        "speakers and microphone still work.",
        "Hardware", "Low", "Open", None, 8, "",
    ),
    (
        "folder", "Read-only training share returns Access Denied",
        "The demo requester can reach the file server. Only the read-only training folder "
        "is blocked after a change to group membership.",
        "Access", "Medium", "Closed", 1, 48,
        "Restored the fictional training-read group after checking the approved access list. "
        "Confirmed read access and verified writes were still blocked.",
    ),
    (
        "scan", "Scan to PDF saves a blank first page",
        "The scanner copies both sides successfully. A PDF from the desktop scan utility "
        "includes a blank lead page on single-sided documents.",
        "Printing", "Low", "Closed", 2, 54,
        "Changed the scan profile to single-sided and tested a two-page sample PDF with the demo requester.",
    ),
    (
        "wifi", "Laptop reconnects to guest Wi-Fi after sleep",
        "The saved lab network connects manually. After sleep, the laptop joins the guest "
        "network first and cannot reach the shared printer.",
        "Connectivity", "Low", "In Progress", 3, 18,
        "Reproduced after waking the laptop. Reviewing the saved network profiles.",
    ),
)


def seed_demo(db):
    now = now_seconds()
    count = 0
    with db:
        for key, title, description, category, priority, status, technician, age, notes in DEMO_TICKETS:
            created = now - age * 3600
            resolved = created + 2 * 3600 if status in ("Resolved", "Closed") else None
            closed = created + 3 * 3600 if status == "Closed" else None
            updated = closed or resolved or (created + 3600 if status == "In Progress" else created)
            cursor = db.execute("""
                INSERT INTO tickets (
                    demo_key, title, description, category, priority, status, assignee_id,
                    resolution_notes, created_at, updated_at, due_at, resolved_at, closed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(demo_key) DO NOTHING
            """, (key, title, description, category, priority, status, technician, notes,
                  created, updated, created + DUE_HOURS[priority] * 3600, resolved, closed))
            count += cursor.rowcount
    return count
