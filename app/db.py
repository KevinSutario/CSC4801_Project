"""Database helpers. Owned by T01 (frozen afterwards).

Connections are in autocommit mode (isolation_level=None): every write must
happen inside ``with transaction(conn):`` or it commits immediately.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

from flask import current_app, g

from .email_identity import email_identity

# Every table in docs/plan/03-DATA-MODEL.md, in schema.sql order.
REQUIRED_TABLES: tuple[str, ...] = (
    "users",
    "auth_sessions",
    "candidate_profiles",
    "skills",
    "candidate_skills",
    "resumes",
    "resume_files",
    "companies",
    "jobs",
    "job_skills",
    "applications",
    "interview_slots",
    "bookings",
    "audit_log",
)


def get_db() -> sqlite3.Connection:
    """One connection per request, stored on flask.g."""
    if "db" not in g:
        g.db = sqlite3.connect(
            current_app.config["DATABASE"], isolation_level=None, detect_types=0
        )
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(e: BaseException | None = None) -> None:
    """Close the connection if it is open (registered as a teardown)."""
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    """Run schema.sql on the configured database, exactly as written."""
    db = get_db()
    with current_app.open_resource("schema.sql") as f:
        db.executescript(f.read().decode("utf-8"))


def missing_tables(db: sqlite3.Connection) -> list[str]:
    """Return the REQUIRED_TABLES that do not exist in this database, in order."""
    present = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    return [table for table in REQUIRED_TABLES if table not in present]


def user_tables(db: sqlite3.Connection) -> list[str]:
    """Return every user-created table (SQLite-internal sqlite_* tables excluded)."""
    return [
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def upgrade_existing_schema() -> None:
    """Apply the additive schema changes to a database with the core tables."""
    conn = get_db()
    missing = set(missing_tables(conn))
    has_note = (
        "SELECT 1 FROM pragma_table_info('interview_slots') WHERE name = 'interview_note'"
    )
    has_email_key = "SELECT 1 FROM pragma_table_info('users') WHERE name = 'email_key'"
    if missing - {"auth_sessions", "resume_files"}:
        return
    if (not missing and conn.execute(has_note).fetchone() is not None
            and conn.execute(has_email_key).fetchone() is not None):
        return

    with transaction(conn, immediate=True):
        if conn.execute(has_email_key).fetchone() is None:
            conn.execute("ALTER TABLE users ADD COLUMN email_key TEXT")
            rows = conn.execute("SELECT id, email FROM users").fetchall()
            conn.executemany(
                "UPDATE users SET email_key = ? WHERE id = ?",
                ((email_identity(row["email"]), row["id"]) for row in rows),
            )
            conn.execute("CREATE INDEX ix_users_email_key ON users (email_key)")
        if "auth_sessions" in missing:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS auth_sessions ("
                " token_hash TEXT PRIMARY KEY NOT NULL,"
                " user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
                " expires_at INTEGER NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_auth_sessions_expires ON auth_sessions (expires_at)"
            )
        if "resume_files" in missing:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS resume_files ("
                " owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,"
                " stored_name TEXT NOT NULL, original_name TEXT NOT NULL,"
                " content_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,"
                " updated_at TEXT NOT NULL)"
            )
        if conn.execute(has_note).fetchone() is None:
            conn.execute(
                "ALTER TABLE interview_slots ADD COLUMN interview_note TEXT NOT NULL DEFAULT ''"
            )


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """BEGIN (or BEGIN IMMEDIATE); COMMIT on success, ROLLBACK and re-raise on error."""
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def now_iso() -> str:
    """UTC now as "YYYY-MM-DDTHH:MM:SSZ"."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
