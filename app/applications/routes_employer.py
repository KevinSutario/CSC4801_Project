"""Employer applicant routes (FP-EMP-3). Owned by T15.

The employer views applicants for their own job and moves an application between
the four statuses via a confirm screen. Ownership is enforced in the service.
"""

from flask import abort, flash, g, redirect, render_template, request, send_file

from app.db import get_db, transaction
from app.errors import Forbidden, NotFound, ValidationError
from app.security import role_required

from . import bp, review_service
from .statuses import LABELS, STATUSES

_BADGE_TONES = {
    "pending": "pending",
    "interviewing": "info",
    "rejected": "danger",
    "accepted": "success",
}


@bp.get("/employer/jobs/<int:job_id>/applicants")
@role_required("employer")
def applicants(job_id: int):
    conn = get_db()
    # One read transaction for the whole table (audit #89): the applicant rows,
    # their skills and booking state must come from one database snapshot, or a
    # mid-read change pairs e.g. a Pending status with a Booked badge.
    with transaction(conn):
        try:
            rows = review_service.list_applicants(conn, g.user["id"], job_id)
        except NotFound:
            abort(404)
        except Forbidden:
            abort(403)
        cv_candidate_ids = review_service.candidates_with_resume_file(conn, job_id)
        # B10 (audit #51): the apply confirmation promises the cover note is shared;
        # fetch it here (the list_applicants dict stays frozen, 07-CONTRACTS/D11).
        cover_notes = {
            row["id"]: row["cover_note"]
            for row in conn.execute(
                "SELECT id, cover_note FROM applications WHERE job_id = ?",
                (job_id,),
            )
            if row["cover_note"]
        }
        interview_notes = {
            row["application_id"]: row["interview_note"]
            for row in conn.execute(
                "SELECT b.application_id, s.interview_note"
                " FROM bookings b JOIN interview_slots s ON s.id = b.slot_id"
                " JOIN applications a ON a.id = b.application_id"
                " WHERE a.job_id = ? AND s.employer_id = ? AND s.interview_note <> ''",
                (job_id, g.user["id"]),
            )
        }
    return render_template(
        "applications/applicants.html", job_id=job_id, applicants=rows,
        labels=LABELS, badge_tones=_BADGE_TONES, statuses=STATUSES,
        cv_candidate_ids=cv_candidate_ids, interview_notes=interview_notes,
        cover_notes=cover_notes,
    )


def _load_application_for_owner(conn, application_id: int) -> dict:
    row = conn.execute(
        "SELECT a.id, a.status, a.candidate_id, a.job_id, u.display_name AS candidate_name,"
        " j.title AS job_title, c.owner_id AS owner_id FROM applications a"
        " JOIN jobs j ON j.id = a.job_id JOIN companies c ON c.id = j.company_id"
        " JOIN users u ON u.id = a.candidate_id WHERE a.id = ?",
        (application_id,),
    ).fetchone()
    if row is None:
        abort(404)
    if row["owner_id"] != g.user["id"]:
        abort(403)
    return dict(row)


@bp.get("/employer/applications/<int:application_id>/status")
@role_required("employer")
def confirm_status(application_id: int):
    conn = get_db()
    app_row = _load_application_for_owner(conn, application_id)
    to = request.args.get("to", "")
    if to not in STATUSES or to == app_row["status"]:
        abort(400)
    return render_template(
        "applications/confirm_status.html", application=app_row, to=to, labels=LABELS,
    )


@bp.post("/employer/applications/<int:application_id>/status")
@role_required("employer")
def set_status(application_id: int):
    conn = get_db()
    app_row = _load_application_for_owner(conn, application_id)
    to = request.form.get("to", "")
    try:
        review_service.set_status(
            conn, g.user["id"], application_id, to,
            expected_status=request.form.get("expected_status", ""),
        )
    except Forbidden:
        abort(403)
    except NotFound:
        abort(404)
    except ValidationError:
        abort(400)
    flash(f"Status changed to {LABELS.get(to, to)}", "success")
    return redirect(f"/employer/jobs/{app_row['job_id']}/applicants")


@bp.get("/employer/applications/<int:application_id>/resume")
@role_required("employer")
def applicant_resume(application_id: int):
    """Stream an applicant's CV to the employer who owns the applied-to job.

    Encouraged/ungraded (D23). Ownership (403) and existence (404) come from
    review_service.resolve_applicant_resume; this does not touch the owner-only
    direct resume route (T23).
    """
    conn = get_db()
    try:
        resume_file = review_service.resolve_applicant_resume(
            conn, g.user["id"], application_id
        )
    except Forbidden:
        abort(403)
    except NotFound:
        abort(404)
    return send_file(
        resume_file["path"],
        mimetype=resume_file["content_type"],
        as_attachment=False,
        download_name=resume_file["original_name"],
    )
