"""Auth service: register, authenticate, get_user. Owned by T05 (T06 may extend).

All writes run inside a single transaction(). Passwords are hashed with Werkzeug
and never returned or logged. Rule limits are DEFAULT (not in brief), see T05 card.
"""

import sqlite3

from werkzeug.security import check_password_hash, generate_password_hash

from app import audit
from app.db import now_iso, transaction
from app.email_identity import email_identity, has_ascii_controls
from app.errors import ValidationError

_ROLES = ("candidate", "employer")
_PW_MIN, _PW_MAX = 8, 128
_NAME_MIN, _NAME_MAX = 1, 80
_DUMMY_PASSWORD_HASH = generate_password_hash("unused-password")


def _validate(email: str, password: str, role: str, display_name: str) -> tuple[str, str, dict]:
    """Return (clean_email, clean_name, errors). errors is empty when all valid."""
    errors: dict[str, str] = {}

    clean_email = email_identity(email or "")
    if not (email or "").strip():
        errors["email"] = "Enter your email."
    elif clean_email is None:
        errors["email"] = "Enter a valid email."

    if not password or not (_PW_MIN <= len(password) <= _PW_MAX):
        errors["password"] = f"Password must be {_PW_MIN} to {_PW_MAX} characters."
    elif "\r" in password or "\n" in password:
        errors["password"] = "Password must fit on one line."

    clean_name = (display_name or "").strip()
    if not (_NAME_MIN <= len(clean_name) <= _NAME_MAX):
        errors["display_name"] = f"Name must be {_NAME_MIN} to {_NAME_MAX} characters."

    if role not in _ROLES:
        errors["role"] = "Choose a role."

    return clean_email or "", clean_name, errors


def register(conn: sqlite3.Connection, email: str, password: str, role: str,
             display_name: str) -> int:
    """Create a user (and a candidate profile for candidates). Returns the user id.

    Raises ValidationError (with a field->message dict) for any invalid field or a
    duplicate email. Everything runs in one transaction.
    """
    clean_email, clean_name, errors = _validate(email, password, role, display_name)
    if errors:
        raise ValidationError(errors)

    password_hash = generate_password_hash(password)
    try:
        with transaction(conn, immediate=True):
            existing = conn.execute(
                "SELECT 1 FROM users WHERE email_key = ? LIMIT 1", (clean_email,)
            ).fetchone()
            if existing is not None:
                raise ValidationError({"email": "That email cannot be used."})
            cursor = conn.execute(
                "INSERT INTO users"
                " (email, email_key, password_hash, role, display_name, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (clean_email, clean_email, password_hash, role, clean_name, now_iso()),
            )
            user_id = cursor.lastrowid
            if role == "candidate":
                conn.execute(
                    "INSERT INTO candidate_profiles (user_id, timezone, updated_at)"
                    " VALUES (?, 'UTC', ?)",
                    (user_id, now_iso()),
                )
            audit.log_event(conn, user_id, "user.register", "user", user_id)
    except sqlite3.IntegrityError as exc:
        # Unique email (case-insensitive). Generic message: do not reveal existence.
        raise ValidationError({"email": "That email cannot be used."}) from exc
    return user_id


def authenticate(conn: sqlite3.Connection, email: str, password: str) -> dict | None:
    """Return the user dict (without password_hash) for valid credentials, else None."""
    email = email or ""
    prior_spelling = email.strip().lower()
    row = None
    if not has_ascii_controls(email):
        rows = conn.execute(
            "SELECT id, email, password_hash, role, display_name FROM users"
            " WHERE email_key = ? OR (email_key IS NULL AND email = ?)",
            (email_identity(email), prior_spelling),
        ).fetchall()
        if len(rows) == 1:
            row = rows[0]
        elif rows:
            # Preserve each old account's own spelling when aliases collide.
            row = next((account for account in rows if account["email"] == prior_spelling), None)
    password_hash = row["password_hash"] if row is not None else _DUMMY_PASSWORD_HASH
    password_matches = check_password_hash(password_hash, password or "")
    if row is None or not password_matches:
        return None
    user = dict(row)
    user.pop("password_hash", None)
    return user


def get_user(conn: sqlite3.Connection, user_id: int) -> dict | None:
    """Return the user dict (without password_hash) by id, or None."""
    row = conn.execute(
        "SELECT id, email, role, display_name FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return dict(row) if row else None
