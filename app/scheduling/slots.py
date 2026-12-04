"""Interview slot service (FP-SCHED-1). Owned by T12.

Slots belong to the employer (no job_id, D13), are exactly 30 minutes, start in
the future, are stored in UTC with the entry zone recorded, and never overlap
another slot of the same employer (overlap rule is DEFAULT, not in brief).
Booked slots cannot be deleted and are listed with booked=True so pages never
show them as available. Writes are audited (slot.create / slot.delete).
"""

import sqlite3
from datetime import datetime, timedelta

from app import audit, timeutil
from app.db import now_iso, transaction
from app.errors import Conflict, Forbidden, NotFound, ValidationError


def create_slot(conn: sqlite3.Connection, employer_id: int, date_str: str, start_str: str,
                end_str: str, tz_name: str, *, interview_note: str = "",
                start_fold: int = 0, end_fold: int = 0) -> int:
    """Create a slot with explicit occurrences for repeated local times."""
    errors: dict[str, str] = {}

    try:
        timeutil.validate_tz(tz_name)
    except ValueError:
        errors["timezone"] = "Choose a valid time zone."
        tz_name = "UTC"  # placeholder; never used when errors is non-empty

    if start_fold not in (0, 1):
        errors["start_fold"] = "Choose a start time occurrence."
    if end_fold not in (0, 1):
        errors["end_fold"] = "Choose an end time occurrence."

    starts_at = ends_at = None
    if not errors:
        try:
            start_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            errors["date"] = "Enter a valid date (YYYY-MM-DD)."
        if "date" not in errors:
            try:
                starts_at = timeutil.local_to_utc(date_str, start_str, tz_name, fold=start_fold)
            except ValueError:
                errors["start"] = "Enter a valid start time (the time must exist)."
            try:
                end_time = datetime.strptime(end_str.strip(), "%H:%M").time()
                end_date = start_date
                if starts_at is not None:
                    start_time = timeutil.utc_to_local(starts_at, tz_name).time()
                    if end_time < start_time:
                        end_date += timedelta(days=1)
                        if end_fold > start_fold:
                            # The clock may have moved back within the same date.
                            try:
                                same_day = timeutil.local_to_utc(
                                    start_date.isoformat(), end_str, tz_name, fold=end_fold,
                                )
                            except ValueError:
                                pass
                            else:
                                if same_day > starts_at:
                                    end_date = start_date
                ends_at = timeutil.local_to_utc(
                    end_date.isoformat(), end_str, tz_name, fold=end_fold,
                )
            except (ValueError, OverflowError):
                errors["end"] = "Enter a valid end time (the time must exist)."

    if starts_at is not None and ends_at is not None:
        if ends_at <= starts_at:
            errors["end"] = "End must be after start."
        elif (timeutil.parse_iso(ends_at) - timeutil.parse_iso(starts_at)).total_seconds() != 1800:
            errors["end"] = "A slot must be exactly 30 minutes."
    if errors:
        raise ValidationError(errors)

    with transaction(conn, immediate=True):
        # The future check runs after the write lock is acquired (B10, audit
        # #46): if another writer held the lock past the slot's start, the
        # commit-time clock rejects the slot instead of saving it expired.
        if starts_at <= now_iso():
            raise ValidationError({"start": "Start must be in the future."})
        overlap = conn.execute(
            "SELECT 1 FROM interview_slots WHERE employer_id = ? AND starts_at < ?"
            " AND ends_at > ?",
            (employer_id, ends_at, starts_at),
        ).fetchone()
        if overlap is not None:
            raise ValidationError({"start": "This overlaps another of your slots."})
        # Deleted slots keep their ID in the audit log (audit #85, same rule as
        # B13's job fix): never let a stale confirmation act on a replacement
        # slot that would otherwise reuse the freed INTEGER PRIMARY KEY.
        slot_id = conn.execute(
            "SELECT MAX(COALESCE((SELECT MAX(id) FROM interview_slots), 0),"
            " COALESCE((SELECT MAX(object_id) FROM audit_log"
            " WHERE action = 'slot.delete'), 0)) + 1"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO interview_slots (id, employer_id, starts_at, ends_at, created_tz,"
            " created_at, interview_note) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (slot_id, employer_id, starts_at, ends_at, tz_name, now_iso(),
             interview_note.strip()),
        )
        audit.log_event(conn, employer_id, "slot.create", "slot", slot_id,
                        f"{starts_at}/{ends_at} {tz_name}")
    return slot_id


def delete_slot(conn: sqlite3.Connection, employer_id: int, slot_id: int) -> None:
    """Delete the employer's own, unbooked slot.

    NotFound if missing; Forbidden if another employer's (D9); Conflict if booked
    (409 is DEFAULT, not in brief).
    """
    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT id, employer_id FROM interview_slots WHERE id = ?", (slot_id,)
        ).fetchone()
        if row is None:
            raise NotFound()
        if row["employer_id"] != employer_id:
            raise Forbidden()
        booked = conn.execute(
            "SELECT 1 FROM bookings WHERE slot_id = ?", (slot_id,)
        ).fetchone()
        if booked is not None:
            raise Conflict("This slot is booked and cannot be deleted.")
        conn.execute("DELETE FROM interview_slots WHERE id = ?", (slot_id,))
        audit.log_event(conn, employer_id, "slot.delete", "slot", slot_id)


def list_slots_for_employer(conn: sqlite3.Connection, employer_id: int) -> list[dict]:
    """List the employer's slots with expiry, notes, and booking details, start ascending."""
    rows = conn.execute(
        "SELECT s.id, s.starts_at, s.ends_at, s.created_tz, s.created_at, s.interview_note,"
        " (b.id IS NOT NULL) AS booked, u.display_name AS candidate_name,"
        " j.id AS job_id, j.title AS job_title"
        " FROM interview_slots s LEFT JOIN bookings b ON b.slot_id = s.id"
        " LEFT JOIN applications a ON a.id = b.application_id"
        " LEFT JOIN jobs j ON j.id = a.job_id"
        " LEFT JOIN users u ON u.id = a.candidate_id"
        " WHERE s.employer_id = ? ORDER BY s.starts_at ASC, s.id ASC",
        (employer_id,),
    ).fetchall()
    current_time = now_iso()
    result = []
    for row in rows:
        slot = dict(row)
        slot["booked"] = bool(slot["booked"])
        slot["expired"] = slot["starts_at"] <= current_time
        result.append(slot)
    return result
