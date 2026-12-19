from werkzeug.security import generate_password_hash

from helpdesk import create_app


def test_operator_access(tmp_path):
    app = create_app({"DATABASE": tmp_path / "demo.sqlite3", "PASSWORD_HASH": None})
    client = app.test_client()
    assert client.get("/").status_code == 503
    app.config["PASSWORD_HASH"] = generate_password_hash("fictional-test")
    assert client.get("/").status_code == 401
    assert client.post("/tickets/new").status_code == 401
    assert client.get("/", auth=("operator", "wrong")).status_code == 401
    assert app.test_cli_runner().invoke(args=["seed-demo"]).exit_code == 0
    response = client.get("/", auth=("operator", "fictional-test"))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    for path in ("/tickets.csv", "/tickets/1", "/tickets/new"):
        assert client.get(path).status_code == 401
