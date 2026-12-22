# KB-02: Webhook Intake Rejection (503 / 401 / 422) and Duplicate Retries

## Symptom
Automated ticket creation calls to `POST /api/webhooks/intake` fail with:
- HTTP `503` (`{"error":"Webhook intake is not configured."}`)
- HTTP `401` (`{"error":"Invalid or missing webhook signature."}`)
- HTTP `422` (`{"error":"Invalid ticket payload.","fields":{...}}`)

Or upstream retries raise concerns about duplicate ticket creation.

## Diagnostic Commands
```bash
# Confirm webhook secret is configured without printing its value
test -n "$HELPDESK_WEBHOOK_SECRET" && echo "webhook_secret=set" || echo "webhook_secret=missing"

# Verify HMAC-SHA256 signature calculation over exact raw request bytes
python3 -c '
import hashlib, hmac, os, pathlib
body = pathlib.Path("payload.json").read_bytes()
sig = hmac.new(os.environ["HELPDESK_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
print("X-Helpdesk-Signature: sha256=" + sig)
'

# Check idempotency ledger and ticket counts in SQLite
sqlite3 "$HELPDESK_DATABASE" "SELECT COUNT(*) AS tickets FROM tickets; SELECT COUNT(*) AS deliveries FROM webhook_deliveries;"
```

## Root Cause
- **503:** `HELPDESK_WEBHOOK_SECRET` was unset or empty; the endpoint fails closed.
- **401:** The sender omitted `X-Helpdesk-Signature` or computed the HMAC-SHA256 over a different byte sequence (or wrong secret) than the raw HTTP body.
- **422:** One or more required ticket fields failed validation (e.g., blank `title`, unsupported `category` outside `Access|Connectivity|Hardware|Software|Printing`, or invalid `priority` outside `High|Medium|Low`).
- **Retries:** Without idempotency tracking, network retries would create duplicate tickets. Helpdesk records `(delivery_id, ticket_id, payload_sha256)` in `webhook_deliveries` inside a `BEGIN IMMEDIATE` transaction.

## Remediation
1. Set `HELPDESK_WEBHOOK_SECRET` in the runtime environment and restart the service.
2. Configure the webhook sender to sign the exact raw UTF-8 JSON bytes with `HMAC-SHA256` and send `X-Helpdesk-Signature: sha256=<hex>` alongside a unique `X-Delivery-Id` (1–128 safe ASCII characters).
3. Map upstream alert fields to valid Helpdesk `title`, `description`, `category`, and `priority` values.
4. Keep the same `X-Delivery-Id` on network retries of the same payload (reusing an ID with a different payload returns `409`).

## Recovery Verification
Verified in disposable run (`INC-02`):
- Missing secret returned HTTP `503`; invalid signature returned HTTP `401`; missing title and invalid category (`Billing`) returned HTTP `422` with field-level errors.
- First valid signed delivery (`X-Delivery-Id: inc02-delivery-001`) returned HTTP `201` with `{"replayed":false,"ticket_id":1}`.
- Duplicate retry with the same `X-Delivery-Id` and payload returned HTTP `200` with `{"replayed":true,"ticket_id":1}`.
- Direct SQLite check confirmed `tickets=1` and `webhook_deliveries=1` (no duplicate created).

## Customer-Facing Resolution Note
Automated ticket intake was rejecting incoming alerts due to a missing webhook secret, a mismatched request signature, and an unsupported category value in the payload. After configuring the signing secret, aligning the signature header, and mapping the category field to a supported value, new alerts create tickets reliably. Retried deliveries are automatically deduplicated so duplicate tickets are not created.
