"""Regression coverage for browser-compatible email identifiers."""

import re

import pytest

from app import create_app
from app.auth import service
from app.errors import ValidationError


@pytest.mark.parametrize(("supplied", "alias"), [
    ("ΑΣ@example.test", "ασ@example.test"),
    ("idn@münchen.example", "idn@xn--mnchen-3ya.example"),
])
def test_email_aliases_log_in_to_one_account(conn, supplied, alias):
    user = service.register(conn, supplied, "Passw0rd!", "candidate", "Candidate")
    resolved = service.authenticate(conn, alias, "Passw0rd!")
    assert resolved is not None and resolved["id"] == user
    with pytest.raises(ValidationError, match="email"):
        service.register(conn, alias, "Passw0rd!", "candidate", "Duplicate")


@pytest.mark.parametrize("path", ["/auth/register", "/auth/login"])
def test_browser_email_fields_support_non_ascii_local_parts(client, path):
    page = client.get(path)
    field = re.search(rb'<input id="email"[^>]*>', page.data)
    assert field is not None
    assert b'type="text"' in field[0]


def test_existing_email_aliases_are_indexed_without_merging_accounts(
    app, conn, make_candidate,
):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if "email_key" in columns:
        conn.execute("DROP INDEX ix_users_email_key")
        conn.execute("ALTER TABLE users DROP COLUMN email_key")

    first = make_candidate(email="ας@example.test")
    second = make_candidate(email="ασ@example.test")
    idn = make_candidate(email="legacy@münchen.example")
    config = {key: app.config[key] for key in ("TESTING", "SECRET_KEY", "DATABASE", "UPLOAD_DIR")}
    create_app(config)
    create_app(config)

    assert service.authenticate(conn, "ας@example.test", "Passw0rd!")["id"] == first
    assert service.authenticate(conn, "ασ@example.test", "Passw0rd!")["id"] == second
    assert service.authenticate(conn, "legacy@xn--mnchen-3ya.example", "Passw0rd!")["id"] == idn
    with pytest.raises(ValidationError, match="email"):
        service.register(conn, "ΑΣ@example.test", "LongPassword", "candidate", "Duplicate")
