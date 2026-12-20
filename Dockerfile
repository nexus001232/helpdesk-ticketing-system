FROM python:3.14-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HELPDESK_DATABASE=/data/helpdesk.sqlite3 \
    HELPDESK_DB_BUSY_TIMEOUT_MS=5000

RUN groupadd --gid 10001 helpdesk \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin helpdesk \
    && mkdir -p /app /data \
    && chown -R 10001:10001 /app /data

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY helpdesk ./helpdesk
RUN chown -R 10001:10001 /app

USER 10001:10001
EXPOSE 5198

# /healthz requires operator Basic Auth (returns 401 without credentials and 503 if
# HELPDESK_PASSWORD_HASH is unset). If HELPDESK_HEALTHCHECK_PASSWORD is provided in the
# container environment, the probe authenticates without passing secrets on argv and
# requires HTTP 200; otherwise it accepts 200 or 401 and fails on 503 or connection error.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import base64, os, sys, urllib.error, urllib.request; pwd=os.environ.get('HELPDESK_HEALTHCHECK_PASSWORD'); hdrs={'Authorization': 'Basic ' + base64.b64encode(('operator:' + pwd).encode()).decode()} if pwd else {}; req=urllib.request.Request('http://127.0.0.1:5198/healthz', headers=hdrs); \
try: code=urllib.request.urlopen(req, timeout=3).status\nexcept urllib.error.HTTPError as e: code=e.code\nexcept Exception: sys.exit(1)\nsys.exit(0 if (code == 200 if pwd else code in (200, 401)) else 1)"]

CMD ["python", "-m", "flask", "--app", "helpdesk:create_app", "run", "--host", "0.0.0.0", "--port", "5198", "--no-debugger", "--no-reload"]
