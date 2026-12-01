"""Interview slot requirement tests (FP-SCHED-1). Owned by T12.

Rule (brief section 6, FP-SCHED-1 "Availability"): employers create and delete
future, 30-minute slots; invalid durations, end-before-start and deletion of a
booked slot are rejected; booked slots are never shown as available.
"""

import pytest

from app.db import get_db
from app.errors import Conflict, Forbidden, NotFound, ValidationError
from app.scheduling import slots as service


def _count_slots(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM interview_slots").fetchone()["n"]


def test_fp_sched_1_slot_creation_timezones_and_deletion(conn, make_employer, make_company,
                                                         make_candidate):
    emp = make_employer()
    # Create 2030-01-07 10:00-10:30 Hong Kong time -> 02:00-02:30 UTC, stored UTC.
    slot_id = service.create_slot(conn, emp, "2030-01-07", "10:00", "10:30",
                                  "Asia/Hong_Kong")
    row = conn.execute("SELECT * FROM interview_slots WHERE id = ?", (slot_id,)).fetchone()
    assert row["starts_at"] == "2030-01-07T02:00:00Z"
    assert row["ends_at"] == "2030-01-07T02:30:00Z"
    assert row["created_tz"] == "Asia/Hong_Kong"

    listed = service.list_slots_for_employer(conn, emp)
    assert len(listed) == 1
    assert listed[0]["id"] == slot_id
    assert listed[0]["booked"] is False

    # Delete works on an unbooked slot.
    service.delete_slot(conn, emp, slot_id)
    assert _count_slots(conn) == 0
    with pytest.raises(NotFound):
        service.delete_slot(conn, emp, slot_id)  # now missing

    # A booked slot cannot be deleted (Conflict).
    slot2 = service.create_slot(conn, emp, "2030-02-01", "09:00", "09:30",
                                "Asia/Hong_Kong")
    cand = make_candidate()
    company_id = make_company(emp)
    with conn:  # direct SQL, as the card says: insert a booking with SQL
        job = conn.execute(
            "INSERT INTO jobs (company_id, title, description, created_at, updated_at)"
            " VALUES (?, 'J', 'D', '2030-01-01T00:00:00Z', '2030-01-01T00:00:00Z')",
            (company_id,),
        ).lastrowid
        app_id = conn.execute(
            "INSERT INTO applications (job_id, candidate_id, status, created_at, updated_at)"
            " VALUES (?, ?, 'interviewing', '2030-01-01T00:00:00Z', '2030-01-01T00:00:00Z')",
            (job, cand),
        ).lastrowid
        conn.execute(
            "INSERT INTO bookings (slot_id, application_id, booked_at)"
            " VALUES (?, ?, '2030-01-01T00:00:00Z')",
            (slot2, app_id),
        )
    with pytest.raises(Conflict):
        service.delete_slot(conn, emp, slot2)
    # and the slot is listed as booked, not available
    listed = service.list_slots_for_employer(conn, emp)
    assert listed[0]["booked"] is True

    # Another employer's slot cannot be deleted (Forbidden, D9).
    emp_b = make_employer(email="emp-b@example.com")
    slot_b = service.create_slot(conn, emp_b, "2030-03-01", "09:00", "09:30",
                                 "Asia/Hong_Kong")
    with pytest.raises(Forbidden):
        service.delete_slot(conn, emp, slot_b)
    assert conn.execute("SELECT COUNT(*) AS n FROM interview_slots WHERE id = ?",
                        (slot_b,)).fetchone()["n"] == 1


@pytest.mark.parametrize(
    "date,start,end,tz,field",
    [
        ("2030-13-01", "10:00", "10:30", "UTC", "date"),          # bad date
        ("2030-01-07", "25:00", "25:30", "UTC", "start"),         # bad time
        ("2030-01-07", "10:30", "10:00", "UTC", "end"),           # end before start
        ("2030-01-07", "10:00", "10:29", "UTC", "end"),           # 29 minutes
        ("2030-01-07", "10:00", "10:31", "UTC", "end"),           # 31 minutes
        ("2020-01-07", "10:00", "10:30", "UTC", "start"),         # in the past
        ("2030-01-07", "10:00", "10:30", "Mars/Base", "timezone"),  # unknown zone
    ],
)
def test_fp_sched_1_invalid_slots(conn, make_employer, date, start, end, tz, field):
    emp = make_employer()
    before = _count_slots(conn)
    with pytest.raises(ValidationError) as exc:
        service.create_slot(conn, emp, date, start, end, tz)
    assert field in exc.value.errors
    assert _count_slots(conn) == before


def test_invalid_slot_overlapping_own_slot(conn, make_employer):
    emp = make_employer()
    service.create_slot(conn, emp, "2030-01-07", "10:00", "10:30", "UTC")
    before = _count_slots(conn)
    with pytest.raises(ValidationError) as exc:
        service.create_slot(conn, emp, "2030-01-07", "10:15", "10:45", "UTC")
    assert "start" in exc.value.errors or "end" in exc.value.errors
    assert _count_slots(conn) == before


def test_overlapping_slot_creation_has_one_winner(app, conn, make_employer, monkeypatch):
    employer = make_employer()
    args = (employer, "2030-01-07", "10:00", "10:30", "UTC")
    transaction = service.transaction

    def before_begin(connection, immediate=False):
        monkeypatch.setattr(service, "transaction", transaction)
        with app.app_context():
            service.create_slot(get_db(), *args)
        return transaction(connection, immediate=immediate)

    monkeypatch.setattr(service, "transaction", before_begin)
    with pytest.raises(ValidationError) as exc:
        service.create_slot(conn, *args)
    assert "start" in exc.value.errors
    assert _count_slots(conn) == 1


def test_overlap_with_other_employer_is_fine(conn, make_employer):
    emp_a = make_employer()
    emp_b = make_employer(email="emp-b@example.com")
    service.create_slot(conn, emp_a, "2030-01-07", "10:00", "10:30", "UTC")
    service.create_slot(conn, emp_b, "2030-01-07", "10:00", "10:30", "UTC")
    assert _count_slots(conn) == 2


def test_candidate_post_to_slots_page_is_403(client, make_candidate, login_as, csrf_post):
    cand = make_candidate()
    login_as(client, cand, "candidate")
    resp = csrf_post(client, "/employer/slots", {
        "date": "2030-01-07", "start": "10:00", "end": "10:30", "timezone": "UTC",
    })
    assert resp.status_code == 403


def test_employer_can_see_slots_page(client, conn, make_employer, login_as):
    emp = make_employer()
    service.create_slot(conn, emp, "2030-01-07", "10:00", "10:30", "Asia/Hong_Kong")
    login_as(client, emp, "employer")
    resp = client.get("/employer/slots")
    assert resp.status_code == 200
    assert b"2030-01-07T02:00:00Z" not in resp.data  # list is shown in the chosen zone
    assert "10:00".encode() in resp.data


def test_bad_date_error_shown_under_date_field(client, conn, make_employer, login_as,
                                               csrf_post):
    """An invalid date reports on the date field and renders under the date box,
    not under the start-time box."""
    emp = make_employer()
    login_as(client, emp, "employer")
    resp = csrf_post(client, "/employer/slots", {
        "date": "2030-13-01", "start": "10:00", "end": "10:30", "timezone": "UTC",
    })
    assert resp.status_code == 400
    body = resp.data.decode()
    assert 'id="date-error"' in body          # the date box has an error
    assert 'id="start-error"' not in body     # the start box does not


def test_invalid_timezone_keeps_existing_slot_visible(
    client, conn, make_employer, login_as, csrf_post
):
    employer = make_employer()
    service.create_slot(conn, employer, "2030-01-07", "10:00", "10:30", "Asia/Hong_Kong")
    login_as(client, employer, "employer")

    response = csrf_post(client, "/employer/slots", {
        "date": "2030-01-08", "start": "10:00", "end": "10:30", "timezone": "Unknown/Zone",
    })
    assert response.status_code == 400
    assert b"Choose a valid time zone." in response.data
    assert b"Your slots (shown in Asia/Hong_Kong)" in response.data
    assert _count_slots(conn) == 1


@pytest.mark.parametrize(("date", "start", "end", "zone"), [
    ("0001-01-01", "00:00", "00:30", "Asia/Hong_Kong"),
    ("9999-12-31", "23:00", "23:30", "America/New_York"),
])
def test_slot_conversion_bounds_return_validation_error(
    client, conn, make_employer, login_as, csrf_post, date, start, end, zone
):
    login_as(client, make_employer(), "employer")
    response = csrf_post(client, "/employer/slots", {
        "date": date, "start": start, "end": end, "timezone": zone,
    })
    assert response.status_code == 400
    assert b'id="start-error"' in response.data
    assert _count_slots(conn) == 0


def test_employer_post_valid_slot_creates_and_stores_utc(client, conn, make_employer,
                                                         login_as, csrf_post):
    """The success path: a real employer POST creates the slot (302 back to the
    page) and it is stored owned by that employer in UTC."""
    emp = make_employer()
    login_as(client, emp, "employer")
    resp = csrf_post(client, "/employer/slots", {
        "date": "2030-01-07", "start": "10:00", "end": "10:30",
        "timezone": "Asia/Hong_Kong",
    })
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/employer/slots")
    row = conn.execute("SELECT * FROM interview_slots").fetchone()
    assert row is not None                    # exactly one slot was created
    assert row["employer_id"] == emp
    assert row["starts_at"] == "2030-01-07T02:00:00Z"   # 10:00 HK = 02:00 UTC
    assert row["ends_at"] == "2030-01-07T02:30:00Z"     # 10:30 HK = 02:30 UTC
    assert row["created_tz"] == "Asia/Hong_Kong"


def test_employer_slot_expires_at_its_start_time(
    client, conn, make_employer, make_candidate, make_job, make_application, make_slot,
    make_booking, login_as, monkeypatch,
):
    current_time = "2030-01-07T10:59:59Z"
    monkeypatch.setattr(service, "now_iso", lambda: current_time)
    employer = make_employer()
    slot_id = service.create_slot(conn, employer, "2030-01-07", "11:00", "11:30", "UTC")
    booked_slot_id = make_slot(employer, "2030-01-07T10:00:00Z", "2030-01-07T10:30:00Z")
    application = make_application(make_candidate(), make_job(employer), status="interviewing")
    make_booking(application, booked_slot_id)
    login_as(client, employer, "employer")

    response = client.get("/employer/slots")
    assert response.status_code == 200
    assert response.data.count(b">Available<") == 1
    assert b">Expired<" not in response.data

    for current_time in ("2030-01-07T11:00:00Z", "2030-01-07T11:00:01Z"):
        response = client.get("/employer/slots")
        assert response.status_code == 200
        assert b">Available<" not in response.data, current_time
        assert response.data.count(b">Expired<") == 1
        assert response.data.count(b">Booked<") == 1
        assert f'action="/employer/slots/{slot_id}/delete"'.encode() in response.data
        assert f'action="/employer/slots/{booked_slot_id}/delete"'.encode() not in response.data


def test_slot_start_expiring_during_write_lock_is_rejected(conn, make_employer, monkeypatch):
    """B10 (#46): the future check runs inside BEGIN IMMEDIATE, after the write
    lock is acquired. A slot whose start passes while the request waits on
    another writer is rejected with the ordinary past-start error, not saved as
    an already-expired slot."""
    employer = make_employer()
    clock = {"now": "2030-01-07T09:59:58Z"}
    monkeypatch.setattr(service, "now_iso", lambda: clock["now"])
    real_transaction = service.transaction

    def after_lock_acquired(connection, immediate=False):
        # The lock is only acquired now: another connection held it past the
        # slot's start, so the commit-time clock is past the start.
        clock["now"] = "2030-01-07T10:00:05Z"
        return real_transaction(connection, immediate=immediate)

    monkeypatch.setattr(service, "transaction", after_lock_acquired)
    with pytest.raises(ValidationError) as exc:
        service.create_slot(conn, employer, "2030-01-07", "10:00", "10:30", "UTC")
    assert "start" in exc.value.errors
    assert _count_slots(conn) == 0
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'slot.create'"
    ).fetchone()["n"] == 0


@pytest.mark.parametrize(("zone", "starts_at", "ends_at"), [
    ("UTC", "2035-04-08T23:45:00Z", "2035-04-09T00:15:00Z"),
    ("Asia/Hong_Kong", "2035-04-08T15:45:00Z", "2035-04-08T16:15:00Z"),
])
def test_employer_can_create_overnight_slot(
    client, conn, make_employer, login_as, csrf_post, zone, starts_at, ends_at,
):
    employer = make_employer()
    login_as(client, employer, "employer")
    response = csrf_post(client, "/employer/slots", {
        "date": "2035-04-08", "start": "23:45", "end": "00:15", "timezone": zone,
    })
    assert response.status_code == 302
    assert _count_slots(conn) == 1
    row = conn.execute(
        "SELECT starts_at, ends_at, created_tz FROM interview_slots WHERE employer_id = ?",
        (employer,),
    ).fetchone()
    assert tuple(row) == (starts_at, ends_at, zone)
    assert "09 Apr 2035, 00:15" in client.get("/employer/slots").get_data(as_text=True)
