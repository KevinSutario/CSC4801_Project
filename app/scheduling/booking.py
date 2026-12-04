"""Interview booking service (FP-SCHED-2, FP-SCHED-3). Owned by T16, then T17.

A candidate may book a slot if and only if: they own the application; the slot
belongs to the employer who owns the application's job (slots are employer-owned,
D13, so any future unbooked slot of that employer qualifies); the application
status is interviewing; the slot is in the future and unbooked; and the
application has no booking yet. Eligibility and the INSERT run inside
BEGIN IMMEDIATE, with the unique index on slot_id as the backstop. The loser
of two racing bookings gets Conflict("Slot already booked") (FP-SCHED-3) and a
booking.conflict audit row in a separate transaction after the rollback.
"""

import sqlite3

from app import audit
from app.applications.service import get_own_application
from app.db import now_iso, transaction
from app.errors import Conflict, Forbidden, NotFound


class StaleBookingConfirmation(Forbidden):
    """The browser confirmation no longer identifies the reviewed start time."""


def is_eligible(conn: sqlite3.Connection, candidate_id: int, application_id: int) -> bool:
    """True only if the application is the candidate's, interviewing and unbooked.

    get_own_application raises NotFound if the application is missing and
    Forbidden if it belongs to another candidate.
    """
    application = get_own_application(conn, candidate_id, application_id)
    return application["status"] == "interviewing" and application["booking"] is None


def list_bookable_slots(conn: sqlite3.Connection, candidate_id: int,
                        application_id: int) -> list[dict]:
    """Future, unbooked slots of the employer owning the application's job,
    start ascending. Same ownership errors as is_eligible."""
    application = get_own_application(conn, candidate_id, application_id)
    employer = conn.execute(
        "SELECT c.owner_id FROM jobs AS j JOIN companies AS c ON c.id = j.company_id"
        " WHERE j.id = ?",
        (application["job_id"],),
    ).fetchone()
    rows = conn.execute(
        "SELECT s.id, s.starts_at, s.ends_at, s.created_tz"
        " FROM interview_slots AS s"
        " LEFT JOIN bookings AS b ON b.slot_id = s.id"
        " WHERE s.employer_id = ? AND b.id IS NULL AND s.starts_at > ?"
        " ORDER BY s.starts_at ASC, s.id ASC",
        (employer["owner_id"], now_iso()),
    ).fetchall()
    return [dict(row) for row in rows]


def get_slot_for_confirmation(conn: sqlite3.Connection, application: dict,
                              slot_id: int) -> dict:
    """Classify a slot for the GET confirmation screen, mirroring book_slot.

    The caller has already loaded and eligibility-checked the application
    (audit #73). Forbidden for a slot of another employer or a past slot;
    Conflict("Slot already booked") for a booked slot; NotFound only when the
    slot id matches no row — the same outcomes the POST produces, so the two
    halves of the workflow agree.
    """
    slot = conn.execute(
        "SELECT id, starts_at, ends_at, created_tz, employer_id FROM interview_slots"
        " WHERE id = ?",
        (slot_id,),
    ).fetchone()
    if slot is None:
        raise NotFound()
    employer = conn.execute(
        "SELECT c.owner_id FROM jobs AS j JOIN companies AS c ON c.id = j.company_id"
        " WHERE j.id = ?",
        (application["job_id"],),
    ).fetchone()
    if employer is None or slot["employer_id"] != employer["owner_id"]:
        raise Forbidden()
    if slot["starts_at"] <= now_iso():
        raise Forbidden()
    booked = conn.execute(
        "SELECT 1 FROM bookings WHERE slot_id = ?", (slot_id,)
    ).fetchone()
    if booked is not None:
        raise Conflict("Slot already booked")
    return dict(slot)


def book_slot(conn: sqlite3.Connection, candidate_id: int, application_id: int,
              slot_id: int, *, expected_starts_at: str | None = None) -> int:
    """Book a slot for the application. Returns the booking id.

    NotFound if the application or slot is missing. Forbidden if the application
    is another candidate's, or the status is not interviewing, or the application
    already has a booking, or the slot belongs to another employer, or the slot
    is in the past. The application checks run before the slot lookup (audit
    #93): an ineligible application is Forbidden whether the slot exists or not,
    so slot ids cannot be enumerated. After those checks,
    StaleBookingConfirmation if the browser submitted no reviewed start or it
    differs from the slot's current start.
    Internal callers may omit expected_starts_at. Conflict if the slot is booked.
    All checks run inside BEGIN IMMEDIATE to serialize against other slot writes.
    No booking row is written on any failure; on Conflict a
    booking.conflict audit row is written in its own transaction after the
    rollback, and only the Conflict path is audited that way.
    """
    try:
        with transaction(conn, immediate=True):
            application = get_own_application(conn, candidate_id, application_id)
            employer = conn.execute(
                "SELECT c.owner_id FROM jobs AS j JOIN companies AS c ON c.id = j.company_id"
                " WHERE j.id = ?",
                (application["job_id"],),
            ).fetchone()
            if application["status"] != "interviewing" or application["booking"] is not None:
                raise Forbidden()
            slot = conn.execute(
                "SELECT employer_id, starts_at FROM interview_slots WHERE id = ?", (slot_id,)
            ).fetchone()
            if slot is None:
                raise NotFound()
            if employer is None or slot["employer_id"] != employer["owner_id"]:
                raise Forbidden()
            if slot["starts_at"] <= now_iso():
                raise Forbidden()
            if expected_starts_at is not None and slot["starts_at"] != expected_starts_at:
                raise StaleBookingConfirmation()
            booked = conn.execute(
                "SELECT 1 FROM bookings WHERE slot_id = ?", (slot_id,)
            ).fetchone()
            if booked is not None:
                raise Conflict("Slot already booked")
            try:
                cursor = conn.execute(
                    "INSERT INTO bookings (slot_id, application_id, booked_at)"
                    " VALUES (?, ?, ?)",
                    (slot_id, application_id, now_iso()),
                )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
                raise Conflict("Slot already booked") from exc
            booking_id = cursor.lastrowid
            audit.log_event(conn, candidate_id, "booking.create", "booking", booking_id,
                            f"slot {slot_id}")
    except Conflict:
        # The booking transaction has rolled back above; record the failed
        # attempt in its own small transaction, then let the Conflict reach
        # the route. Never audited inside the rolled-back transaction.
        # A Forbidden (the application already booked) is not a conflict and
        # is not audited here.
        with transaction(conn):
            audit.log_event(conn, candidate_id, "booking.conflict", "booking", None,
                            f"slot {slot_id}")
        raise
    return booking_id
