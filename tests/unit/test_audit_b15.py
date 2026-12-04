"""Audit regressions for login admission and browser credentials."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.auth import routes, service
from app.errors import ValidationError
from app.security import login_key, record_failed_login


def test_pending_verification_uses_last_login_attempt(app, csrf_post, monkeypatch):
    email = "audit-login@example.test"
    checking = Event()
    release = Event()

    def authenticate(conn, submitted_email, password):
        if password == "first":
            checking.set()
            assert release.wait(5)
        return None

    monkeypatch.setattr(routes.service, "authenticate", authenticate)
    with app.app_context():
        for _ in range(4):
            record_failed_login(login_key(email, ""))

    def submit(password):
        with app.test_client() as client:
            return csrf_post(client, "/auth/login", {
                "email": email, "password": password,
            }).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, "first")
        try:
            assert checking.wait(5)
            second = pool.submit(submit, "second").result(timeout=5)
        finally:
            release.set()
        assert first.result(timeout=5) == 400
    assert second == 429


def test_login_restores_status_confirmation_query(
    client, make_employer, make_job, make_candidate, make_application, csrf_post,
):
    email = "status-review@example.test"
    employer = make_employer(email=email)
    application = make_application(make_candidate(), make_job(employer))
    target = f"/employer/applications/{application}/status?to=interviewing"
    signed_out = client.get(target)
    assert signed_out.status_code == 302
    authenticated = csrf_post(client, signed_out.headers["Location"], {
        "email": email, "password": "Passw0rd!",
    })
    assert authenticated.headers["Location"] == target
    assert client.get(target).status_code == 200


def test_register_rejects_control_characters_in_email(conn):
    with pytest.raises(ValidationError, match="email"):
        service.register(conn, "control\x00name@example.test", "Passw0rd!", "candidate", "Test")


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n"])
def test_register_rejects_password_line_breaks(conn, separator):
    with pytest.raises(ValidationError, match="password"):
        service.register(conn, "line@example.test", f"Business{separator}Demo", "candidate", "Test")
