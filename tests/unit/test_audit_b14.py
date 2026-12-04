"""Regression coverage for the B14 audit repairs (third audit round, #69-#99).

One test per report in docs/tasks/B14.md. The #73/#93 outcome matrix is
covered by test_booking_confirmation_status_codes (GET rows 5-8) and
test_ineligible_booking_cannot_enumerate_slots (POST row 9).
"""

import io
import re

import pytest

from app import timeutil
from app.applications import review_service
from app.db import get_db
from app.jobs import service as jobs
from app.scheduling import slots as slots_service


def _pdf(size: int) -> bytes:
    """A minimal PDF body of exactly `size` bytes (only the %PDF- magic is checked)."""
    assert size >= 9
    return b"%PDF-1.4" + b"%" + b" " * (size - 9 - 1) + b"\n"


def _csrf_token(client) -> str:
    with client.session_transaction() as sess:
        return sess["csrf"]


def _filename_star_request(token: str, encoded_name: str, pdf: bytes) -> dict:
    """kwargs for client.post: a file part whose name comes from filename*=.

    Werkzeug's own encoder refuses LF/NUL in the plain filename parameter, so
    the regression goes through the extended parameter, exactly like the audit
    probe for issue #69.
    """
    boundary = "----b14probe"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="csrf_token"\r\n\r\n'
        f"{token}\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; '
        f"filename*=UTF-8''{encoded_name}\r\n"
        "Content-Type: application/pdf\r\n\r\n"
    ).encode() + pdf + f"\r\n--{boundary}--\r\n".encode()
    return {"data": body, "content_type": f"multipart/form-data; boundary={boundary}"}


# ---------------------------------------------------------------- #69


@pytest.mark.parametrize("encoded_name", ["cv%0Aa.pdf", "cv%0Da.pdf", "cv%00a.pdf"])
def test_cv_filename_control_characters_rejected(
    client, conn, make_candidate, login_as, encoded_name
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    token = _csrf_token(client)

    response = client.post(
        "/candidate/resume/file",
        **_filename_star_request(token, encoded_name, _pdf(64)),
    )

    assert response.status_code == 400
    assert b"field-error" in response.data
    assert conn.execute("SELECT COUNT(*) AS n FROM resume_files").fetchone()["n"] == 0


def test_clean_cv_filename_still_uploads_and_opens(
    client, conn, make_candidate, login_as
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    token = _csrf_token(client)

    upload = client.post(
        "/candidate/resume/file",
        **_filename_star_request(token, "cv.pdf", _pdf(64)),
    )
    assert upload.status_code == 302

    opened = client.get(f"/candidates/{candidate}/resume/file")
    assert opened.status_code == 200


# ---------------------------------------------------------------- #70


@pytest.mark.parametrize("bad_zone", ["America", "Etc", "A" * 300, "Mars/Base"])
def test_timezone_directory_names_rejected(
    client, conn, make_employer, login_as, csrf_post, bad_zone
):
    login_as(client, make_employer(), "employer")

    response = csrf_post(client, "/employer/slots", {
        "date": "2031-03-04", "start": "09:00", "end": "09:30", "timezone": bad_zone,
    })

    assert response.status_code == 400
    assert b'id="timezone-error"' in response.data
    assert b"Choose a valid time zone." in response.data
    assert conn.execute("SELECT COUNT(*) AS n FROM interview_slots").fetchone()["n"] == 0


@pytest.mark.parametrize("bad_zone", ["America", "Etc", "A" * 300])
def test_validate_tz_wraps_oserror_in_value_error(monkeypatch, bad_zone):
    """validate_tz must never leak OSError (the Python 3.12 failure mode of #70).

    On Python 3.12.11 ZoneInfo('America') raises IsADirectoryError, an OSError
    subclass; ZoneInfo('A'*300) can raise OSError(ENAMETOOLONG). The wrapper is
    simulated here so the contract holds on every interpreter.
    """
    from zoneinfo import ZoneInfo

    def boom(name):
        raise OSError(21, "Is a directory")

    monkeypatch.setattr(timeutil, "ZoneInfo", boom)
    with pytest.raises(ValueError):
        timeutil.validate_tz(bad_zone)
    # sanity: the monkeypatched constructor is the one in use
    monkeypatch.setattr(timeutil, "ZoneInfo", ZoneInfo)


# ---------------------------------------------------------------- #73 / #93


def _bookable_world(conn, make_candidate, make_employer, make_job, make_application,
                    make_slot):
    employer = make_employer()
    other_employer = make_employer(email="other-emp@example.com")
    job = make_job(employer)
    candidate = make_candidate()
    application = make_application(candidate, job, status="interviewing")
    own_slot = make_slot(employer, "2031-01-01T09:00:00Z", "2031-01-01T09:30:00Z")
    foreign_slot = make_slot(other_employer, "2031-01-01T10:00:00Z",
                             "2031-01-01T10:30:00Z")
    past_slot = make_slot(employer, "2020-01-01T09:00:00Z", "2020-01-01T09:30:00Z")
    return {
        "employer": employer, "job": job, "candidate": candidate,
        "application": application, "own_slot": own_slot, "foreign_slot": foreign_slot,
        "past_slot": past_slot,
    }


def test_booking_confirmation_status_codes(
    app, client, conn, make_candidate, make_employer, make_job, make_application,
    make_slot, make_booking, login_as
):
    world = _bookable_world(conn, make_candidate, make_employer, make_job,
                            make_application, make_slot)
    candidate_client = app.test_client()
    login_as(candidate_client, world["candidate"], "candidate")
    app_id, own_slot = world["application"], world["own_slot"]
    url = f"/candidate/applications/{app_id}/book/"

    # Control: the bookable own slot confirms fine.
    assert candidate_client.get(f"{url}{own_slot}").status_code == 200

    # Foreign employer's existing slot: 403 (was 404).
    assert candidate_client.get(f"{url}{world['foreign_slot']}").status_code == 403

    # Own employer's slot in the past: 403 (was 404).
    assert candidate_client.get(f"{url}{world['past_slot']}").status_code == 403

    # Own employer's slot already booked by another candidate: 409 with the
    # conflict message (was 404), matching the POST.
    rival = make_candidate(email="rival@example.com")
    rival_application = make_application(rival, world["job"], status="interviewing")
    make_booking(rival_application, own_slot)
    booked = candidate_client.get(f"{url}{own_slot}")
    assert booked.status_code == 409
    assert b"Slot already booked" in booked.data

    # A truly missing slot stays 404.
    assert candidate_client.get(f"{url}999999").status_code == 404


def test_ineligible_booking_cannot_enumerate_slots(
    client, conn, make_candidate, make_employer, make_job, make_application,
    make_slot, login_as, csrf_post
):
    """POST row 9 of the B14 matrix: an ineligible application gets 403 whether
    the slot exists or not (was 404 for a missing slot — slot-id enumeration)."""
    world = _bookable_world(conn, make_candidate, make_employer, make_job,
                            make_application, make_slot)
    pending_candidate = make_candidate(email="p@example.com")
    rejected_candidate = make_candidate(email="r@example.com")
    pending = make_application(pending_candidate, world["job"], status="pending")
    rejected = make_application(rejected_candidate, world["job"], status="rejected")

    for applicant, app_id in ((pending_candidate, pending),
                              (rejected_candidate, rejected)):
        login_as(client, applicant, "candidate")
        for slot_id in (world["foreign_slot"], 999999):
            response = csrf_post(
                client, f"/candidate/applications/{app_id}/book/{slot_id}", {})
            assert response.status_code == 403, (app_id, slot_id)


# ---------------------------------------------------------------- #78


def test_resume_save_preserves_indentation_and_blank_lines(
    client, conn, make_candidate, login_as, csrf_post
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    submitted = "    Synthetic Candidate\n    Software Engineer\n\nExperience\n"

    response = csrf_post(client, "/candidate/resume", {"body": submitted})

    assert response.status_code == 302
    stored = conn.execute("SELECT body FROM resumes").fetchone()["body"]
    assert stored == submitted
    editor = client.get("/candidate/resume").get_data(as_text=True)
    assert "    Software Engineer" in editor


def test_resume_save_still_rejects_blank_resume(
    client, conn, make_candidate, login_as, csrf_post
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    response = csrf_post(client, "/candidate/resume", {"body": "   \n  \n"})
    assert response.status_code == 400
    assert conn.execute("SELECT COUNT(*) AS n FROM resumes").fetchone()["n"] == 0


# ---------------------------------------------------------------- #80


def test_company_description_multiline_at_limit_saves(
    client, conn, make_employer, login_as, csrf_post
):
    employer = make_employer()
    login_as(client, employer, "employer")
    start = "x" * 3998

    response = csrf_post(client, "/employer/company", {
        "name": "Keystone Co", "industry": "Software", "location": "HK",
        "website": "", "description": start + "\r\ny",
    })

    assert response.status_code == 302
    stored = conn.execute("SELECT description FROM companies WHERE owner_id = ?",
                          (employer,)).fetchone()["description"]
    assert stored == start + "\ny"

    over = csrf_post(client, "/employer/company", {
        "name": "Keystone Co", "industry": "Software", "location": "HK",
        "website": "", "description": start + "\r\nyz",
    })
    assert over.status_code == 400


# ---------------------------------------------------------------- #85


@pytest.mark.parametrize("cross_employer", [False, True])
def test_stale_slot_delete_after_id_reuse_returns_404(
    app, client, conn, make_employer, login_as, csrf_post, cross_employer
):
    owner = make_employer()
    login_as(client, owner, "employer")
    slot_a = slots_service.create_slot(conn, owner, "2030-05-01", "09:00", "09:30", "UTC")
    assert csrf_post(client, f"/employer/slots/{slot_a}/delete", {}).status_code == 302

    # A replacement slot would reuse the freed rowid (SQLite INTEGER PRIMARY KEY).
    if cross_employer:
        other_client = app.test_client()
        other = make_employer(email="other@example.com")
        login_as(other_client, other, "employer")
        replacement = slots_service.create_slot(conn, other, "2030-05-02", "14:00",
                                                "14:30", "UTC")
    else:
        replacement = slots_service.create_slot(conn, owner, "2030-05-02", "14:00",
                                                "14:30", "UTC")

    stale = csrf_post(client, f"/employer/slots/{slot_a}/delete", {})

    assert stale.status_code == 404
    assert conn.execute("SELECT COUNT(*) AS n FROM interview_slots WHERE id = ?",
                        (replacement,)).fetchone()["n"] == 1


def test_slot_ids_stay_above_deleted_audit_floor(conn, make_employer):
    """Same-class check for #85: a fresh slot id is allocated above the highest
    slot.delete audit row even when that id was never reused in the table."""
    owner = make_employer()
    first = slots_service.create_slot(conn, owner, "2030-06-01", "09:00", "09:30", "UTC")
    slots_service.delete_slot(conn, owner, first)
    second = slots_service.create_slot(conn, owner, "2030-06-02", "09:00", "09:30", "UTC")
    assert second > first


# ---------------------------------------------------------------- #89


def _set_wal(conn):
    conn.execute("PRAGMA journal_mode = WAL")


def test_applicants_render_from_one_snapshot(
    app, client, conn, make_employer, make_candidate, make_job, make_application,
    make_slot, make_booking, login_as, monkeypatch
):
    """#89 case 2: a booking committed between the applications query and the
    bookings query must not render a Pending applicant as simultaneously Booked."""
    employer = make_employer()
    candidate = make_candidate(skills=("python",), name="Tear Probe")
    job = make_job(employer, title="Snapshot Job", skills=("python",))
    application = make_application(candidate, job, status="pending")
    slot = make_slot(employer)
    login_as(client, employer, "employer")
    _set_wal(conn)
    changed = False

    def insert_booking_before_bookings_query(sql):
        nonlocal changed
        if changed or not sql.startswith("SELECT a.id AS application_id"):
            return
        # A second connection commits a booking mid-render (WAL).
        import sqlite3
        other = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
        try:
            other.execute("PRAGMA foreign_keys = ON")
            other.execute(
                "INSERT INTO bookings (slot_id, application_id, booked_at)"
                " VALUES (?, ?, '2031-01-01T00:00:00Z')",
                (slot, application),
            )
        finally:
            other.close()
        changed = True

    def watched_db():
        reader = get_db()
        reader.set_trace_callback(insert_booking_before_bookings_query)
        return reader

    monkeypatch.setattr("app.applications.routes_employer.get_db", watched_db)
    html = client.get(f"/employer/jobs/{job}/applicants").get_data(as_text=True)
    assert changed
    # One snapshot: the pending application is rendered as not booked — never
    # the Pending badge paired with a Booked badge.
    assert ">Pending<" in html
    assert ">Booked<" not in html


def test_application_detail_not_torn(
    app, client, conn, make_employer, make_candidate, make_job, make_application,
    make_slot, login_as, monkeypatch
):
    employer = make_employer()
    job = make_job(employer)
    candidate = make_candidate()
    application = make_application(candidate, job, status="interviewing")
    make_slot(employer)
    login_as(client, candidate, "candidate")
    _set_wal(conn)
    changed = False

    def change_status_before_slot_query(sql):
        nonlocal changed
        if changed or not sql.startswith("SELECT s.id, s.starts_at"):
            return
        with app.app_context():
            review_service.set_status(get_db(), employer, application, "rejected")
        changed = True

    def watched_db():
        reader = get_db()
        reader.set_trace_callback(change_status_before_slot_query)
        return reader

    monkeypatch.setattr("app.scheduling.routes_candidate.get_db", watched_db)
    html = client.get(f"/candidate/applications/{application}").get_data(as_text=True)
    assert changed
    # The page renders one snapshot: the Interviewing badge (status read before
    # the mid-request rejection) can never be paired with the "already booked"
    # message derived from a later read of the rejected status.
    assert ">Interviewing<" in html  # the snapshot opened before the change
    assert "already has an interview booked" not in html


def test_job_detail_renders_from_one_snapshot(
    app, client, conn, make_employer, make_job, login_as, monkeypatch
):
    employer = make_employer()
    job = make_job(employer, title="Snapshot Before", skills=("python",))
    login_as(client, employer, "employer")
    _set_wal(conn)
    changed = False

    def change_job_before_skill_query(sql):
        nonlocal changed
        if changed or not sql.startswith("SELECT s.name FROM job_skills"):
            return
        with app.app_context():
            jobs.update_job(get_db(), employer, job, "Snapshot After", "Work", "",
                            "full-time", "", "", "rust")
        changed = True

    def watched_db():
        reader = get_db()
        reader.set_trace_callback(change_job_before_skill_query)
        return reader

    monkeypatch.setattr("app.jobs.routes.get_db", watched_db)
    html = client.get(f"/jobs/{job}").get_data(as_text=True)
    assert changed
    assert "Snapshot Before" in html
    assert "rust" not in html


def test_my_jobs_renders_from_one_snapshot(
    app, client, conn, make_employer, make_job, login_as, monkeypatch
):
    employer = make_employer()
    job = make_job(employer, title="Snapshot Before", skills=("python",))
    login_as(client, employer, "employer")
    _set_wal(conn)
    changed = False

    def change_job_before_skill_query(sql):
        nonlocal changed
        if changed or not sql.startswith("SELECT js.job_id, s.name"):
            return
        with app.app_context():
            jobs.update_job(get_db(), employer, job, "Snapshot After", "Work", "",
                            "full-time", "", "", "rust")
        changed = True

    def watched_db():
        reader = get_db()
        reader.set_trace_callback(change_job_before_skill_query)
        return reader

    monkeypatch.setattr("app.jobs.routes.get_db", watched_db)
    html = client.get("/employer/jobs").get_data(as_text=True)
    assert changed
    assert "Snapshot Before" in html
    assert "rust" not in html


# ---------------------------------------------------------------- #97


def _upload_via_route(client, token: str, name: str, pdf: bytes):
    return client.post(
        "/candidate/resume/file",
        data={"csrf_token": token, "file": (io.BytesIO(pdf), name, "application/pdf")},
        content_type="multipart/form-data",
    )


def test_cv_upload_at_exact_file_limit_succeeds(
    app, client, conn, make_candidate, login_as
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    max_bytes = int(app.config["MAX_UPLOAD_MB"]) * 1024 * 1024
    token = _csrf_token(client)

    response = _upload_via_route(client, token, "boundary.pdf", _pdf(max_bytes))

    assert response.status_code == 302
    assert conn.execute("SELECT size_bytes FROM resume_files").fetchone()[
        "size_bytes"] == max_bytes


def test_cv_upload_one_byte_over_file_limit_still_rejected(
    app, client, conn, make_candidate, login_as
):
    candidate = make_candidate(skills=())
    login_as(client, candidate, "candidate")
    max_bytes = int(app.config["MAX_UPLOAD_MB"]) * 1024 * 1024
    token = _csrf_token(client)

    response = _upload_via_route(client, token, "over.pdf", _pdf(max_bytes + 1))

    assert response.status_code == 400
    assert b"too large" in response.data


# ---------------------------------------------------------------- #99


def test_saved_timezone_stays_selected(client, conn, make_employer, login_as,
                                       csrf_post):
    employer = make_employer()
    login_as(client, employer, "employer")
    response = csrf_post(client, "/employer/slots", {
        "date": "2032-06-10", "start": "09:00", "end": "09:30", "timezone": "Asia/Tokyo",
    })
    assert response.status_code == 302

    page = client.get("/employer/slots")

    # The zone stays present and selected in the selector...
    selector = re.search(
        rb'<select id="timezone"[^>]*>(.*?)</select>', page.data, re.S)
    assert selector is not None
    assert re.search(rb'<option value="Asia/Tokyo" selected>', selector.group(1))
    # ...and the inventory heading still shows it.
    assert b"shown in Asia/Tokyo" in page.data
