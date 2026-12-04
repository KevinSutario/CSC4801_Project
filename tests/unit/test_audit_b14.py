"""Regression coverage for listing ownership and stable applicant order."""

from app.applications.review_service import list_applicants


def test_applicant_ties_break_by_candidate_id(
    conn, make_candidate, make_employer, make_job, make_application,
):
    employer = make_employer()
    job = make_job(employer, skills=("python",))
    first = make_candidate(name="Alex Lee", skills=("python",))
    second = make_candidate(name="alex lee", skills=("python",))
    make_application(second, job)
    make_application(first, job)

    rows = list_applicants(conn, employer, job)

    assert [row["score"] for row in rows] == [100, 100]
    assert [row["candidate_id"] for row in rows] == [first, second]


def test_my_applications_shows_only_its_owner(
    client, make_candidate, make_employer, make_job, make_application, login_as,
):
    employer = make_employer()
    first_job = make_job(employer, title="First Candidate Listing")
    second_job = make_job(employer, title="Second Candidate Listing")
    first = make_candidate()
    second = make_candidate()
    make_application(first, first_job)
    make_application(second, second_job)

    for owner, visible, hidden in (
        (first, b"First Candidate Listing", b"Second Candidate Listing"),
        (second, b"Second Candidate Listing", b"First Candidate Listing"),
    ):
        login_as(client, owner, "candidate")
        response = client.get("/candidate/applications")
        assert response.status_code == 200
        assert visible in response.data
        assert hidden not in response.data


def test_my_jobs_shows_only_its_owner(client, make_employer, make_job, login_as):
    first = make_employer()
    second = make_employer()
    make_job(first, title="First Employer Listing", skills=("python",))
    make_job(second, title="Second Employer Listing", skills=("rust",))

    for owner, visible, hidden, skill in (
        (first, b"First Employer Listing", b"Second Employer Listing", b"python"),
        (second, b"Second Employer Listing", b"First Employer Listing", b"rust"),
    ):
        login_as(client, owner, "employer")
        response = client.get("/employer/jobs")
        assert response.status_code == 200
        assert visible in response.data
        assert hidden not in response.data
        assert skill in response.data
