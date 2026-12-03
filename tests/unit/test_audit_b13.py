"""Regression coverage for the B13 audit repairs."""

import re
import sqlite3

import pytest

from app.applications import review_service
from app.auth import routes as auth_routes
from app.db import get_db
from app.errors import ValidationError
from app.jobs import service as jobs


def test_successful_login_resets_only_the_account_bucket(client, make_candidate, csrf_post,
                                                        monkeypatch):
    email = "valid-b13@example.com"
    make_candidate(email=email)
    reset_keys = []
    monkeypatch.setattr(auth_routes, "reset_login_failures", reset_keys.append)

    response = csrf_post(client, "/auth/login", {"email": email, "password": "Passw0rd!"})

    assert response.status_code == 302
    assert reset_keys == [auth_routes.login_key(email, "")]


@pytest.mark.parametrize("action", ["apply", "delete"])
def test_deleted_job_confirmations_cannot_act_on_a_new_job(
    app, client, conn, make_candidate, make_employer, make_company, login_as, csrf_post, action
):
    employer = make_employer()
    candidate = make_candidate()
    make_company(employer)
    old_job = jobs.create_job(conn, employer, "Original", "Work", "", "full-time", "", "", "")
    apply_url = f"/jobs/{old_job}/apply"
    delete_url = f"/employer/jobs/{old_job}/delete"
    employer_client = app.test_client()
    login_as(client, candidate, "candidate")
    login_as(employer_client, employer, "employer")
    assert client.get(apply_url).status_code == 200
    assert employer_client.get(delete_url).status_code == 200
    assert csrf_post(employer_client, delete_url, {}).status_code == 302
    replacement = jobs.create_job(conn, employer, "Replacement", "New work", "", "full-time",
                                  "", "", "")

    if action == "apply":
        stale = csrf_post(client, apply_url, {"cover_note": "For the original"})
    else:
        stale = csrf_post(employer_client, delete_url, {})
    assert stale.status_code == 404
    assert jobs.get_job(conn, replacement)["title"] == "Replacement"
    assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0


@pytest.mark.parametrize(("start", "end", "start_fold", "end_fold", "expected_start",
                          "expected_end"), [
    ("01:45", "02:15", "1", "0", "06:45", "07:15"),
    ("01:10", "01:40", "1", "1", "06:10", "06:40"),
    ("01:45", "01:15", "0", "1", "05:45", "06:15"),
])
def test_create_slot_during_fallback(
    client, conn, make_employer, login_as, csrf_post,
    start, end, start_fold, end_fold, expected_start, expected_end,
):
    login_as(client, make_employer(), "employer")
    page = client.get("/employer/slots")
    response = csrf_post(client, "/employer/slots", {
        "date": "2030-11-03", "start": start, "end": end, "timezone": "America/New_York",
        "start_fold": start_fold, "end_fold": end_fold,
    })

    assert response.status_code == 302
    assert b'name="start_fold"' in page.data
    assert b'name="end_fold"' in page.data
    row = conn.execute("SELECT starts_at, ends_at, created_tz FROM interview_slots").fetchone()
    assert tuple(row) == (f"2030-11-03T{expected_start}:00Z", f"2030-11-03T{expected_end}:00Z",
                          "America/New_York")


def test_invalid_slot_occurrence_is_rejected(client, conn, make_employer, login_as, csrf_post):
    login_as(client, make_employer(), "employer")
    response = csrf_post(client, "/employer/slots", {
        "date": "2030-11-03", "start": "01:45", "end": "02:15", "timezone": "America/New_York",
        "start_fold": "2",
    })

    assert response.status_code == 400
    assert b'id="start_fold-error"' in response.data
    assert conn.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0] == 0


@pytest.mark.parametrize(("field", "limit"), [
    ("summary", 2000), ("body", 20000), ("description", 5000), ("cover_note", 2000),
])
def test_multiline_fields_accept_the_character_limit(
    client, conn, make_candidate, make_employer, make_job, login_as, csrf_post, field, limit
):
    candidate = make_candidate()
    employer = make_employer()
    job = make_job(employer)
    paths = {
        "summary": ("/candidate/profile", "SELECT summary FROM candidate_profiles", "candidate"),
        "body": ("/candidate/resume", "SELECT body FROM resumes", "candidate"),
        "description": (f"/employer/jobs/{job}/edit", "SELECT description FROM jobs", "employer"),
        "cover_note": (f"/jobs/{job}/apply", "SELECT cover_note FROM applications", "candidate"),
    }
    url, query, role = paths[field]
    login_as(client, employer if role == "employer" else candidate, role)
    start = "x" * (limit - 2)
    values = {"display_name": "Mei Lin", "title": "Job", "employment_type": "full-time"}

    response = csrf_post(client, url, {**values, field: start + "\r\ny"})

    assert response.status_code == 302
    assert conn.execute(query).fetchone()[0] == start + "\ny"
    assert csrf_post(client, url, {**values, field: start + "\r\nyz"}).status_code == 400


def test_recommendation_response_uses_one_snapshot(
    app, client, conn, make_employer, make_candidate, make_job, login_as, monkeypatch
):
    employer = make_employer()
    candidate = make_candidate(skills=("python",))
    job = make_job(employer, title="Snapshot Before", skills=("python",))
    login_as(client, candidate, "candidate")
    assert conn.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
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

    monkeypatch.setattr("app.matching.routes.get_db", watched_db)
    old = client.get("/candidate/recommendations").get_data(as_text=True)
    assert changed
    assert "Snapshot Before" in old and "Match score: 100%" in old
    assert "rust" not in old
    new = client.get("/candidate/recommendations").get_data(as_text=True)
    assert "Snapshot After" in new and "Match score: 0%" in new
    assert ">rust<" in new


def test_concurrent_status_changes_log_one_transition(
    app, conn, make_candidate, make_employer, make_job, make_application, monkeypatch
):
    employer = make_employer()
    job = make_job(employer)
    application = make_application(make_candidate(), job)
    transaction = review_service.transaction

    def let_the_other_request_write_first(connection, immediate=False):
        if connection is conn:
            other = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
            try:
                other.row_factory = sqlite3.Row
                review_service.set_status(other, employer, application, "interviewing")
            finally:
                other.close()
        return transaction(connection, immediate=immediate)

    monkeypatch.setattr(review_service, "transaction", let_the_other_request_write_first)
    with pytest.raises(ValidationError, match="status"):
        review_service.set_status(conn, employer, application, "interviewing")
    events = conn.execute(
        "SELECT detail FROM audit_log WHERE action = 'application.status' AND object_id = ?",
        (application,),
    ).fetchall()
    assert [row["detail"] for row in events] == ["pending -> interviewing"]


def test_invalid_job_edit_renders_leading_blank_lines(
    client, make_employer, make_job, login_as, csrf_post
):
    employer = make_employer()
    job = make_job(employer)
    login_as(client, employer, "employer")
    draft = "\n\nQA heading"
    for _ in range(2):
        response = csrf_post(client, f"/employer/jobs/{job}/edit", {
            "title": "Job", "description": draft.replace("\n", "\r\n"),
            "employment_type": "full-time", "salary_min": "30000", "salary_max": "20000",
        })
        assert response.status_code == 400
        html = response.get_data(as_text=True).replace("\r\n", "\n")
        rendered = re.search(r'<textarea id="description"[^>]*>(.*?)</textarea>', html, re.S)
        assert rendered is not None
        # The HTML parser discards the first LF immediately following the opening tag.
        draft = rendered[1].removeprefix("\n")
        assert draft == "\n\nQA heading"


def test_applicants_table_has_a_focusable_scroll_region(
    client, make_employer, make_job, make_candidate, make_application, login_as
):
    employer = make_employer()
    job = make_job(employer)
    make_application(make_candidate(), job)
    login_as(client, employer, "employer")
    html = client.get(f"/employer/jobs/{job}/applicants").get_data(as_text=True)

    assert re.search(r'<div class="table-wrap"[^>]*tabindex="0"[^>]*>\s*<table', html)
    assert ">Interviewing</a>" in html


def test_apply_review_shows_the_candidate_name_and_skills(
    client, make_employer, make_job, make_candidate, login_as
):
    job = make_job(make_employer())
    candidate = make_candidate(name="Candidate For Review", skills=("rust", "go"))
    login_as(client, candidate, "candidate")
    html = client.get(f"/jobs/{job}/apply").get_data(as_text=True)

    assert "Candidate For Review" in html
    assert "go, rust" in html


def test_status_review_identifies_the_posting(
    client, make_employer, make_job, make_candidate, make_application, login_as
):
    employer = make_employer()
    candidate = make_candidate(name="Candidate For Review")
    login_as(client, employer, "employer")
    for title in ("First Posting", "Second Posting"):
        application = make_application(candidate, make_job(employer, title=title))
        response = client.get(f"/employer/applications/{application}/status?to=interviewing")
        assert response.status_code == 200
        assert title in response.get_data(as_text=True)
