"""Launch an isolated, single-operator portfolio demonstration."""
import logging
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from werkzeug.security import generate_password_hash
from helpdesk import create_app

if __name__ == "__main__":
    password = getpass("Choose a temporary operator password (12+ characters): ")
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")
    with TemporaryDirectory() as folder:
        app = create_app({
            "DATABASE": Path(folder) / "sample.sqlite3",
            "PASSWORD_HASH": generate_password_hash(password),
            "DEBUG": False,
        })
        result = app.test_cli_runner().invoke(args=["seed-demo"])
        if result.exit_code:
            raise RuntimeError("Could not seed demo") from result.exception
        # Search terms appear in the request URL. Keep them out of the demo access log.
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        app.run(host="127.0.0.1", port=5198, debug=False, use_reloader=False)
