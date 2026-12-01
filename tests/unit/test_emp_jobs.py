"""Employer jobs requirement tests (FP-EMP-2). Owned by T10."""

import pytest

from app.errors import Conflict, Forbidden, NotFound, ValidationError
from app.jobs import service


def _count_jobs(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]


def _mk_employer_with_company(conn, make_employer, make_company, email="e@example.com"):
    emp = make_employer(email=email)
    make_company(emp)
    return emp


@pytest.mark.parametrize(
    "field,kwargs",
    [
        ("title", {"title": ""}),
        ("title", {"title": "   "}),
        ("title", {"title": "x" * 121}),
        ("description", {"description": ""}),
        ("description", {"description": "x" * 5001}),
        ("employment_type", {"employment_type": "freelance"}),
        ("salary_min", {"salary_min": "notnum"}),
        ("salary_max", {"salary_max": "-5"}),
        ("salary_max", {"salary_min": "100", "salary_max": "50"}),
    ],
)
def test_fp_emp_2_invalid_inputs(conn, make_employer, make_company, field, kwargs):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    base = dict(title="Data Analyst", description="Do data.", location="Remote",
                employment_type="full-time", salary_min="", salary_max="", skills_text="python")
    base.update(kwargs)
    before = _count_jobs(conn)
    with pytest.raises(ValidationError) as exc:
        service.create_job(conn, emp, **base)
    assert field in exc.value.errors
    assert _count_jobs(conn) == before


def test_create_requires_company(conn, make_employer):
    emp = make_employer()  # no company
    with pytest.raises(ValidationError) as exc:
        service.create_job(conn, emp, "T", "D", "", "full-time", "", "", "python")
    assert "company" in exc.value.errors


def test_create_valid_job_normalises_skills(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "Data Analyst", "Do data.", "Remote",
                             "full-time", "50000", "90000", " Python , SQL ,python ")
    job = service.get_job(conn, jid)
    assert job["title"] == "Data Analyst"
    assert job["company_name"]
    assert set(job["skills"]) == {"python", "sql"}  # normalised + deduped


def test_empty_skills_list_allowed(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "No Skills Job", "Desc", "", "contract", "", "", "")
    assert service.get_job(conn, jid)["skills"] == []


def test_delete_job_with_no_applications(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "Gone", "Desc", "", "full-time", "", "", "")
    service.delete_job(conn, emp, jid)
    with pytest.raises(NotFound):
        service.get_job(conn, jid)


def test_delete_job_with_application_is_409_and_changes_nothing(
    conn, make_employer, make_company, make_candidate, make_application
):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "Busy", "Desc", "", "full-time", "", "", "python")
    cand = make_candidate()
    make_application(cand, jid)
    with pytest.raises(Conflict):
        service.delete_job(conn, emp, jid)
    # job and its application unchanged
    assert service.get_job(conn, jid)["title"] == "Busy"
    assert conn.execute("SELECT COUNT(*) AS n FROM applications WHERE job_id = ?",
                        (jid,)).fetchone()["n"] == 1


def test_employer_b_cannot_delete_employer_a_job(conn, make_employer, make_company):
    emp_a = _mk_employer_with_company(conn, make_employer, make_company, email="a@example.com")
    jid = service.create_job(conn, emp_a, "A's job", "Desc", "", "full-time", "", "", "")
    emp_b = _mk_employer_with_company(conn, make_employer, make_company, email="b@example.com")
    with pytest.raises(Forbidden):
        service.delete_job(conn, emp_b, jid)
    assert service.get_job(conn, jid)["title"] == "A's job"  # not deleted


def test_get_owned_job_missing_is_404(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    with pytest.raises(NotFound):
        service.get_owned_job(conn, emp, 999999)


@pytest.mark.parametrize(
    ("target", "expected_error"),
    [("missing", NotFound), ("foreign", Forbidden), ("owned", ValidationError)],
)
def test_invalid_job_edit_preserves_ownership_errors(
    conn, make_employer, make_company, target, expected_error,
):
    owner = _mk_employer_with_company(conn, make_employer, make_company)
    job_id = service.create_job(conn, owner, "Original", "Description", "", "full-time",
                                "", "", "python")
    editor = make_employer(email="editor@example.com") if target == "foreign" else owner
    target_id = job_id + 1 if target == "missing" else job_id

    with pytest.raises(expected_error) as exc:
        service.update_job(conn, editor, target_id, "", "Description", "", "full-time",
                           "", "", "")

    if target == "owned":
        assert "title" in exc.value.errors
    job = service.get_job(conn, job_id)
    assert (job["title"], job["skills"]) == ("Original", ["python"])
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = 'job.update'"
    ).fetchone()[0] == 0


def test_list_jobs_includes_every_job_and_skills(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    service.create_job(conn, emp, "J1", "D", "", "full-time", "", "", "python,sql")
    service.create_job(conn, emp, "J2", "D", "", "part-time", "", "", "")
    jobs = service.list_jobs(conn)
    assert len(jobs) == 2
    by_title = {j["title"]: j for j in jobs}
    assert set(by_title["J1"]["skills"]) == {"python", "sql"}
    assert by_title["J2"]["skills"] == []


def test_list_jobs_uses_fixed_query_count(conn, make_employer, make_company):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    for i in range(50):
        service.create_job(conn, emp, f"Job {i}", "D", "", "full-time", "", "", "python")
    seen = []
    conn.set_trace_callback(lambda stmt: seen.append(stmt))
    try:
        jobs = service.list_jobs(conn)
    finally:
        conn.set_trace_callback(None)
    assert len(jobs) == 50
    selects = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 3  # no query-per-job


def test_detail_route_any_signed_in_user_and_404(client, conn, make_employer, make_company,
                                                 make_candidate, login_as):
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "Visible", "Desc", "", "full-time", "", "", "python")
    cand = make_candidate()
    login_as(client, cand, "candidate")
    assert client.get(f"/jobs/{jid}").status_code == 200
    assert client.get("/jobs/999999").status_code == 404


@pytest.mark.parametrize("job_id", [str(2**63), "9" * 4500], ids=["sqlite-overflow", "long-id"])
def test_unrepresentable_job_ids_are_not_found(client, make_candidate, login_as, job_id):
    login_as(client, make_candidate(), "candidate")

    assert client.get(f"/jobs/{job_id}").status_code == 404


def test_candidate_cannot_post_new_job(client, make_candidate, login_as, csrf_post):
    cand = make_candidate()
    login_as(client, cand, "candidate")
    resp = csrf_post(client, "/employer/jobs/new", {
        "title": "x", "description": "y", "location": "", "employment_type": "full-time",
        "salary_min": "", "salary_max": "", "skills": "",
    })
    assert resp.status_code == 403


def test_my_jobs_links_to_applicants_for_each_job(client, conn, make_employer,
                                                  make_company, login_as):
    """T26: each owned job card links to its own applicant list page."""
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid_a = service.create_job(conn, emp, "Job A", "D", "", "full-time", "", "", "python")
    jid_b = service.create_job(conn, emp, "Job B", "D", "", "contract", "", "", "")
    login_as(client, emp, "employer")
    resp = client.get("/employer/jobs")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert f"/employer/jobs/{jid_a}/applicants" in body
    assert f"/employer/jobs/{jid_b}/applicants" in body


def test_applicants_link_destination_empty_state(client, conn, make_employer,
                                                 make_company, login_as):
    """T26: the linked applicants page loads for the owner and reuses the
    existing empty state when the job has no applications."""
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    jid = service.create_job(conn, emp, "Quiet job", "D", "", "full-time", "", "", "")
    login_as(client, emp, "employer")
    resp = client.get(f"/employer/jobs/{jid}/applicants")
    assert resp.status_code == 200
    assert "No one has applied to this job yet." in resp.get_data(as_text=True)


def test_edit_racing_deletion_reports_missing_job(app, conn, make_employer, make_company,
                                                  monkeypatch):
    """B10 (#49): the edit's ownership read and its UPDATE run inside one
    BEGIN IMMEDIATE transaction. When the delete commits first, the edit is the
    ordinary stale edit — NotFound, no job.update audit row, no 500 — with or
    without skills (the job_skills FK path)."""
    import sqlite3

    emp = _mk_employer_with_company(conn, make_employer, make_company)
    edit_args = None
    real_transaction = service.transaction

    def race_the_delete(connection, immediate=False):
        if edit_args is None:   # create_job's own transaction: no race to run
            return real_transaction(connection, immediate=immediate)
        # The delete's write wins first: another connection commits it while
        # this transaction waits for the write lock (its ownership read has
        # already seen the old job row).
        other = sqlite3.connect(app.config["DATABASE"], isolation_level=None,
                                detect_types=0)
        try:
            other.execute("PRAGMA foreign_keys = ON")
            other.execute("BEGIN IMMEDIATE")
            other.execute("DELETE FROM job_skills WHERE job_id = ?", (edit_args[2],))
            other.execute("DELETE FROM jobs WHERE id = ?", (edit_args[2],))
            other.execute("COMMIT")
        finally:
            other.close()
        return real_transaction(connection, immediate=immediate)

    monkeypatch.setattr(service, "transaction", race_the_delete)
    for skill_text in ("", "qa-race-skill"):
        edit_args = None
        jid = service.create_job(conn, emp, f"Race {skill_text}", "D", "", "full-time",
                                 "", "", skill_text)
        edit_args = (conn, emp, jid, "Edited", "D", "", "full-time", "", "", skill_text)
        with pytest.raises(NotFound):
            service.update_job(*edit_args)
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE id = ?", (jid,)
        ).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'job.update'"
            " AND object_id = ?", (jid,)
        ).fetchone()["n"] == 0
    # No job_skills row outlived the deleted jobs (the global skills registry
    # may keep the name; only the job link matters here).
    assert conn.execute("SELECT COUNT(*) AS n FROM job_skills").fetchone()["n"] == 0


def test_job_rejects_skill_candidate_cannot_save(
    conn, client, make_employer, make_company, make_candidate, login_as, csrf_post
):
    """B10 (#50): the shared post-normalisation 1–40 limit applies to the job
    form too. `İ`.lower() expands to two code points, so a 40-code-point raw
    skill normalises to 41: the job form must reject it exactly like the
    candidate profile; the 39-code-point boundary control publishes and the
    same text saves verbatim in the profile and scores 100%."""
    emp = _mk_employer_with_company(conn, make_employer, make_company)
    too_long = "İ" + "x" * 39          # 40 code points raw, 41 normalised
    boundary = "İ" + "x" * 37          # 38 code points raw, 39 normalised

    with pytest.raises(ValidationError) as exc:
        service.create_job(conn, emp, "T", "D", "", "full-time", "", "", too_long)
    assert "skills" in exc.value.errors
    assert _count_jobs(conn) == 0

    jid = service.create_job(conn, emp, "Fleet Migration", "D", "", "full-time", "", "",
                             boundary)
    assert service.get_job(conn, jid)["skills"] == [boundary.lower()]

    # The same normalised skill is savable by the candidate and matches exactly.
    cand = make_candidate()
    login_as(client, cand, "candidate")
    resp = csrf_post(client, "/candidate/profile", {
        "display_name": "Sofia", "headline": "", "location": "", "timezone": "UTC",
        "summary": "", "skills_text": boundary,
    })
    assert resp.status_code == 302
    from app.matching.engine import score
    assert score({boundary.lower()}, {boundary.lower()})["score"] == 100


def test_fp_emp_2_job_validation_and_deletion(
    conn, make_employer, make_company, make_candidate, make_application
):
    """Template-named FP-EMP-2 test: validation, empty skills, delete rules, ownership.

    The behaviours are also covered in finer-grained tests above; this function carries the
    exact name the course requirement mapping (01-REQUIREMENTS.md) expects.
    """
    emp = make_employer()
    make_company(emp)

    # invalid: whitespace-only title and bad employment type each raise, nothing written
    before = _count_jobs(conn)
    with pytest.raises(ValidationError) as exc:
        service.create_job(conn, emp, "   ", "Desc", "", "full-time", "", "", "python")
    assert "title" in exc.value.errors
    with pytest.raises(ValidationError) as exc:
        service.create_job(conn, emp, "Ok", "Desc", "", "freelance", "", "", "python")
    assert "employment_type" in exc.value.errors
    assert _count_jobs(conn) == before

    # valid job with normalised skills; empty skills list allowed
    jid = service.create_job(conn, emp, "Data Analyst", "Do data.", "Remote",
                             "full-time", "50000", "90000", " Python , SQL ,python ")
    assert set(service.get_job(conn, jid)["skills"]) == {"python", "sql"}
    jid_empty = service.create_job(conn, emp, "No Skills", "Desc", "", "contract", "", "", "")
    assert service.get_job(conn, jid_empty)["skills"] == []

    # a job with no applications deletes
    service.delete_job(conn, emp, jid_empty)
    with pytest.raises(NotFound):
        service.get_job(conn, jid_empty)

    # a job with an application: delete refused with Conflict (409), nothing changed
    make_application(make_candidate(), jid)
    with pytest.raises(Conflict):
        service.delete_job(conn, emp, jid)
    assert service.get_job(conn, jid)["title"] == "Data Analyst"
    assert conn.execute("SELECT COUNT(*) AS n FROM applications WHERE job_id = ?",
                        (jid,)).fetchone()["n"] == 1

    # another employer deleting this job: Forbidden (403), nothing deleted
    other = make_employer(email="other@example.com")
    make_company(other)
    with pytest.raises(Forbidden):
        service.delete_job(conn, other, jid)
    assert service.get_job(conn, jid)["title"] == "Data Analyst"
