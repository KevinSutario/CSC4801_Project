"""Audit regressions for startup and conditional requests."""

from email import utils

from app import create_app


def test_startup_creates_parent_of_configured_database(tmp_path):
    db = tmp_path / "new" / "nested" / "keystone.sqlite3"
    app = create_app({
        "TESTING": True, "DATABASE": str(db), "UPLOAD_DIR": str(tmp_path / "uploads"),
    })
    assert db.is_file()
    init = app.test_cli_runner().invoke(args=["init-db"])
    assert init.exit_code == 0


def test_static_response_ignores_unrepresentable_date(client, monkeypatch):
    original = utils.parsedate_to_datetime

    def decode(value):
        if value == "unrepresentable":
            raise OverflowError("date cannot be represented")
        return original(value)

    monkeypatch.setattr(utils, "parsedate_to_datetime", decode)
    path = "/static/css/app.css"
    response = client.get(path, headers={"If-Modified-Since": "unrepresentable"})
    assert response.status_code == 200
    cached = client.get(path, headers={"If-Modified-Since": response.headers["Last-Modified"]})
    assert cached.status_code == 304


def test_normal_slash_redirect_uses_the_requested_host(client):
    response = client.get("/employer", base_url="http://example.test:8080")
    assert response.status_code == 308
    assert response.headers["Location"] == "http://example.test:8080/employer/"
