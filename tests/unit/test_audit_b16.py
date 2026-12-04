"""Audit regressions for candidate and employer application confirmations."""

import re


def test_job_already_applied_hides_confirmation_form(
    client, make_candidate, make_employer, make_job, make_application, login_as,
):
    candidate = make_candidate()
    other = make_candidate()
    job = make_job(make_employer())
    application = make_application(candidate, job)
    path = f"/jobs/{job}"
    login_as(client, candidate, "candidate")
    detail = client.get(path)
    assert b"Apply to this job" not in detail.data
    assert f'/candidate/applications/{application}'.encode() in detail.data
    confirmation = client.get(f"{path}/apply")
    assert confirmation.status_code == 409
    assert b"Submit application" not in confirmation.data

    login_as(client, other, "candidate")
    assert b"Apply to this job" in client.get(path).data
    assert client.get(f"{path}/apply").status_code == 200


def test_apply_preview_discloses_profile_headline(
    client, conn, make_candidate, make_employer, make_job, login_as,
):
    candidate = make_candidate()
    conn.execute("UPDATE candidate_profiles SET headline=? WHERE user_id=?",
                 ("Logistics & planning", candidate))
    job = make_job(make_employer())
    login_as(client, candidate, "candidate")
    response = client.get(f"/jobs/{job}/apply")
    assert b"profile headline" in response.data
    assert b"Logistics &amp; planning" in response.data


def test_stale_status_form_cannot_overwrite_a_later_decision(
    client, conn, make_candidate, make_employer, make_job, make_application, login_as, csrf_post,
):
    employer = make_employer()
    application = make_application(make_candidate(), make_job(employer))
    login_as(client, employer, "employer")
    path = f"/employer/applications/{application}/status"
    reviewed = {}
    for target in ("accepted", "rejected"):
        page = client.get(f"{path}?to={target}")
        assert page.status_code == 200
        start = re.search(rb'name="expected_status" value="([^"]+)"', page.data)
        reviewed[target] = {"to": target}
        if start:
            reviewed[target]["expected_status"] = start[1].decode()
    assert csrf_post(client, path, reviewed["rejected"]).status_code == 302
    assert csrf_post(client, path, reviewed["accepted"]).status_code == 409
    assert reviewed["accepted"]["expected_status"] == "pending"
    row = conn.execute("SELECT status FROM applications WHERE id=?", (application,)).fetchone()
    assert row["status"] == "rejected"
    audits = conn.execute("SELECT count(*) FROM audit_log WHERE action='application.status'")
    assert audits.fetchone()[0] == 1


def test_same_name_applicants_show_distinct_references(
    client, make_candidate, make_employer, make_job, make_application, login_as,
):
    employer = make_employer()
    job = make_job(employer)
    ids = [make_application(make_candidate(name="Alex Lee"), job) for _ in range(2)]
    login_as(client, employer, "employer")
    table = client.get(f"/employer/jobs/{job}/applicants")
    for identifier in ids:
        reference = f"Application #{identifier}".encode()
        assert reference in table.data
        confirmation = client.get(f"/employer/applications/{identifier}/status?to=accepted")
        assert reference in confirmation.data
