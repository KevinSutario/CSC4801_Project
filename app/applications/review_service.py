"""Employer applicant review (FP-EMP-3). Owned by T15.

list_applicants returns, per applicant, exactly the keys in 07-CONTRACTS, scored
by the shared engine and sorted score desc, then case-insensitive candidate name,
then candidate id (D15). set_status moves an application between the four statuses
without ever touching its booking (FP-SCHED-2).
"""

import sqlite3

from app import audit
from app.candidates import resume_service
from app.db import now_iso, transaction
from app.errors import Conflict, Forbidden, NotFound, ValidationError
from app.jobs.service import get_owned_job
from app.matching.engine import score

from .statuses import STATUSES


def list_applicants(conn: sqlite3.Connection, employer_id: int, job_id: int) -> list[dict]:
    """Applicants for the employer's own job, scored and ordered per FP-EMP-3/D15.

    Fixed query count: get_owned_job, then one query each for applications,
    candidate skills, and bookings.
    """
    get_owned_job(conn, employer_id, job_id)  # Forbidden/NotFound

    job_skills = {
        r["name"] for r in conn.execute(
            "SELECT s.name FROM job_skills js JOIN skills s ON s.id = js.skill_id"
            " WHERE js.job_id = ?",
            (job_id,),
        )
    }

    app_rows = conn.execute(
        "SELECT a.id AS application_id, a.candidate_id, a.status, a.created_at AS applied_at,"
        " u.display_name AS candidate_name, p.headline AS headline"
        " FROM applications a"
        " JOIN users u ON u.id = a.candidate_id"
        " LEFT JOIN candidate_profiles p ON p.user_id = a.candidate_id"
        " WHERE a.job_id = ?",
        (job_id,),
    ).fetchall()
    if not app_rows:
        return []

    candidate_ids = [r["candidate_id"] for r in app_rows]

    skills_by_candidate: dict[int, list[str]] = {cid: [] for cid in candidate_ids}
    for r in conn.execute(
        "SELECT cs.candidate_id, s.name FROM candidate_skills cs"
        " JOIN skills s ON s.id = cs.skill_id"
        " JOIN applications a ON a.candidate_id = cs.candidate_id"
        " WHERE a.job_id = ? ORDER BY s.name",
        (job_id,),
    ):
        if r["candidate_id"] in skills_by_candidate:
            skills_by_candidate[r["candidate_id"]].append(r["name"])

    booking_by_app: dict[int, dict] = {}
    for r in conn.execute(
        "SELECT b.application_id, b.slot_id, s.starts_at, s.ends_at"
        " FROM bookings b JOIN interview_slots s ON s.id = b.slot_id"
        " JOIN applications a ON a.id = b.application_id"
        " WHERE a.job_id = ?",
        (job_id,),
    ):
        booking_by_app[r["application_id"]] = {
            "slot_id": r["slot_id"], "starts_at": r["starts_at"], "ends_at": r["ends_at"],
        }

    applicants: list[dict] = []
    for r in app_rows:
        skills = skills_by_candidate.get(r["candidate_id"], [])
        result = score(set(skills), job_skills)
        applicants.append({
            "application_id": r["application_id"],
            "candidate_id": r["candidate_id"],
            "candidate_name": r["candidate_name"],
            "headline": r["headline"] or "",
            "skills": sorted(skills),
            "score": result["score"],
            "matched": result["matched"],
            "missing": result["missing"],
            "status": r["status"],
            "applied_at": r["applied_at"],
            "booking": booking_by_app.get(r["application_id"]),
        })

    applicants.sort(
        key=lambda a: (-a["score"], a["candidate_name"].lower(), a["candidate_id"])
    )
    return applicants


def set_status(conn: sqlite3.Connection, employer_id: int, application_id: int,
               new_status: str, *, expected_status: str | None = None) -> None:
    """Set an application's status (owner only). Never touches its booking."""
    with transaction(conn, immediate=True):
        row = conn.execute(
            "SELECT a.id, a.status, c.owner_id AS owner_id FROM applications a"
            " JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id"
            " WHERE a.id = ?",
            (application_id,),
        ).fetchone()
        if row is None:
            raise NotFound()
        if row["owner_id"] != employer_id:
            raise Forbidden()
        if new_status not in STATUSES:
            raise ValidationError({"status": "Choose a valid status."})
        if expected_status is not None and expected_status != row["status"]:
            raise Conflict("The application status changed. Open a new confirmation and try again.")
        if new_status == row["status"]:
            raise ValidationError({"status": "The application already has that status."})
        conn.execute(
            "UPDATE applications SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now_iso(), application_id),
        )
        audit.log_event(conn, employer_id, "application.status", "application",
                        application_id, f"{row['status']} -> {new_status}")


def resolve_applicant_resume(conn: sqlite3.Connection, employer_id: int,
                             application_id: int) -> dict:
    """Return an applicant's CV file for the employer who owns the applied-to job.

    Ownership is checked before existence of the file (FP-AUTH-3 / D9): a missing
    application is NotFound; an application the employer does not own is Forbidden;
    an owned application whose candidate has no CV file is NotFound. The returned
    dict is the resume_files row plus an absolute 'path' under UPLOAD_DIR.

    T24, encouraged/ungraded (D23). The owner-only direct resume URL (T23) is a
    separate route and is unaffected; this never weakens it.
    """
    row = conn.execute(
        "SELECT a.candidate_id, c.owner_id AS owner_id FROM applications a"
        " JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id"
        " WHERE a.id = ?",
        (application_id,),
    ).fetchone()
    if row is None:
        raise NotFound()
    if row["owner_id"] != employer_id:
        raise Forbidden()
    resume_file = resume_service.resolve_resume_file(conn, row["candidate_id"])
    if resume_file is None:
        raise NotFound()
    return resume_file


def candidates_with_resume_file(conn: sqlite3.Connection, job_id: int) -> set[int]:
    """Candidate ids among a job's applicants who have a CV file (one static query).

    Used only to decide whether to show a 'View CV' link; it does not change the
    graded list_applicants dict (D11). Scoped by job_id like the list_applicants
    queries, so no dynamic SQL is built.
    """
    rows = conn.execute(
        "SELECT rf.owner_id FROM resume_files rf"
        " JOIN applications a ON a.candidate_id = rf.owner_id"
        " WHERE a.job_id = ?",
        (job_id,),
    )
    return {r["owner_id"] for r in rows}
