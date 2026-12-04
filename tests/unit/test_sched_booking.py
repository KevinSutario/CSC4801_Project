"""Booking requirement tests (FP-SCHED-2, FP-SCHED-3). Owned by T16, then T17.

Rule (brief section 6, FP-SCHED-2 "Booking eligibility"): a candidate may book a
slot if and only if they own the application, the slot belongs to the employer
of the application's job, the application status is interviewing, the slot is
in the future and unbooked, and the application has no booking yet. A failed
booking writes nothing. A booking survives the application later leaving
interviewing, and the slot stays unavailable.

Rule (brief section 6, FP-SCHED-3 "Atomic concurrency"): when two eligible
candidates attempt the same slot, exactly one booking exists afterward and the
loser gets HTTP 409 with the exact message "Slot already booked" plus a
booking.conflict audit row. A synchronized multi-client test is not required.
"""

import re
import sqlite3

import pytest

from app.db import now_iso
from app.errors import Conflict, Forbidden, NotFound
from app.scheduling import booking as service
from app.scheduling import slots


def _count_bookings(conn) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM bookings").fetchone()["n"]


def _confirmation_form(response) -> dict[str, str]:
    assert response.status_code == 200
    start = re.search(rb'name="starts_at" value="([^"]+)"', response.data)
    assert start is not None
    return {"starts_at": start[1].decode()}


@pytest.fixture()
def world(conn, make_candidate, make_employer, make_job, make_application, make_slot):
    """A small scheduling world: two employers, two candidates, jobs and slots."""
    cand_a = make_candidate()
    cand_b = make_candidate(email="cand-b@example.com")
    emp_a = make_employer()
    emp_b = make_employer(email="emp-b@example.com")
    job_a = make_job(emp_a, title="Data Analyst")
    job_a2 = make_job(emp_a, title="Backend Engineer")
    return {
        "cand_a": cand_a,
        "cand_b": cand_b,
        "emp_a": emp_a,
        "emp_b": emp_b,
        "job_a": job_a,
        "app_a": make_application(cand_a, job_a, status="interviewing"),
        "app_a_pending": make_application(cand_a, job_a2, status="pending"),
        "app_b": make_application(cand_b, job_a, status="interviewing"),
        "slot_a": make_slot(emp_a, "2030-01-07T02:00:00Z", "2030-01-07T02:30:00Z",
                            created_tz="UTC"),
        "slot_c": make_slot(emp_a, "2030-01-08T02:00:00Z", "2030-01-08T02:30:00Z",
                            created_tz="UTC"),
        "slot_other": make_slot(emp_b, "2030-01-07T06:00:00Z", "2030-01-07T06:30:00Z",
                                created_tz="UTC"),
        "slot_past": make_slot(emp_a, "2020-01-07T02:00:00Z", "2020-01-07T02:30:00Z",
                               created_tz="UTC"),
    }


def test_out_of_range_local_display_falls_back_to_utc(client, conn, world, login_as, csrf_post):
    slot = slots.create_slot(conn, world["emp_a"], "9999-12-31", "23:00", "23:30", "UTC")
    slots.create_slot(conn, world["emp_a"], "2030-01-09", "09:00", "09:30", "Asia/Hong_Kong")
    conn.execute(
        "UPDATE candidate_profiles SET timezone = 'Asia/Hong_Kong' WHERE user_id = ?",
        (world["cand_a"],),
    )
    fallback = "Fri 31 Dec 9999, 23:00 – 23:30 (UTC)"
    login_as(client, world["emp_a"], "employer")
    response = client.get("/employer/slots")
    assert response.status_code == 200 and fallback in response.get_data(as_text=True)

    login_as(client, world["cand_a"], "candidate")
    detail = f"/candidate/applications/{world['app_a']}"
    confirmation = f"{detail}/book/{slot}"
    for path in (detail, confirmation):
        response = client.get(path)
        assert response.status_code == 200 and fallback in response.get_data(as_text=True)
    assert csrf_post(client, confirmation, _confirmation_form(response)).status_code == 302
    response = client.get(detail)
    assert response.status_code == 200 and fallback in response.get_data(as_text=True)


def test_fp_sched_2_eligible_booking(client, conn, world, login_as, csrf_post):
    w = world
    # The candidate's profile zone is Hong Kong; the slot was entered in UTC.
    conn.execute(
        "UPDATE candidate_profiles SET timezone = 'Asia/Hong_Kong' WHERE user_id = ?",
        (w["cand_a"],),
    )
    login_as(client, w["cand_a"], "candidate")

    # Detail page: the employer's open slots, in the candidate's zone.
    resp = client.get(f"/candidate/applications/{w['app_a']}")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Asia/Hong_Kong" in body       # the zone name is shown
    assert "10:00" in body                # 02:00 UTC = 10:00 Asia/Hong_Kong

    # Confirm page: the range in the candidate's zone and the entry zone.
    resp = client.get(f"/candidate/applications/{w['app_a']}/book/{w['slot_a']}")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "10:00" in body and "Asia/Hong_Kong" in body
    assert "02:00" in body and "(UTC)" in body

    # POST books and redirects to the detail page.
    form = _confirmation_form(resp)
    resp = csrf_post(client, f"/candidate/applications/{w['app_a']}/book/{w['slot_a']}", form)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/candidate/applications/{w['app_a']}")

    row = conn.execute("SELECT * FROM bookings").fetchone()
    assert row["application_id"] == w["app_a"]
    assert row["slot_id"] == w["slot_a"]

    # The booking.create audit row exists (written in the same transaction).
    audited = conn.execute(
        "SELECT 1 FROM audit_log WHERE action = 'booking.create' AND actor_id = ?",
        (w["cand_a"],),
    ).fetchone()
    assert audited is not None

    # The booked slot is no longer bookable; the same employer's other slot is.
    bookable = service.list_bookable_slots(conn, w["cand_a"], w["app_a"])
    assert [s["id"] for s in bookable] == [w["slot_c"]]

    # Detail page shows the booked time in the candidate's zone.
    resp = client.get(f"/candidate/applications/{w['app_a']}")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "10:00" in body and "Asia/Hong_Kong" in body

    # Leaving interviewing keeps the booking and the slot unavailable.
    conn.execute("UPDATE applications SET status = 'accepted' WHERE id = ?", (w["app_a"],))
    row = conn.execute(
        "SELECT slot_id FROM bookings WHERE application_id = ?", (w["app_a"],)
    ).fetchone()
    assert row is not None and row["slot_id"] == w["slot_a"]
    bookable = service.list_bookable_slots(conn, w["cand_a"], w["app_a"])
    assert [s["id"] for s in bookable] == [w["slot_c"]]


@pytest.mark.parametrize(
    "application_key,slot_key,expected,pre_booking",
    [
        ("app_a_pending", "slot_a", Forbidden, None),        # status not interviewing
        ("app_b", "slot_a", Forbidden, None),                # another candidate's application
        ("app_a", "slot_other", Forbidden, None),            # slot of another employer
        ("app_a", "slot_a", Forbidden, ("app_a", "slot_c")),  # already booked (other slot)
        ("app_a", "slot_past", Forbidden, None),             # slot in the past
        ("app_a", "slot_a", Conflict, ("app_b", "slot_a")),  # slot already booked
        ("app_a", "missing", NotFound, None),                # missing slot
        ("missing", "slot_a", NotFound, None),               # missing application
    ],
)
def test_fp_sched_2_ineligible_booking(conn, world, make_booking, application_key, slot_key,
                                       expected, pre_booking):
    w = world
    if pre_booking is not None:
        make_booking(w[pre_booking[0]], w[pre_booking[1]])
    application_id = w.get(application_key, 999999)
    slot_id = w.get(slot_key, 999999)
    before = _count_bookings(conn)
    with pytest.raises(expected):
        service.book_slot(conn, w["cand_a"], application_id, slot_id)
    assert _count_bookings(conn) == before   # no new booking row on failure


def test_interview_note_and_booked_candidate_are_visible_to_owners(
    client, conn, world, login_as, csrf_post
):
    w = world
    slots = "/employer/slots"
    detail = f"/candidate/applications/{w['app_a']}"
    applicants = f"/employer/jobs/{w['job_a']}/applicants"
    location = "Room <301>, East Wing"
    meeting_url = "https://meet.example.com/interview"
    invalid_links = ("https:///", "https://user@meet.example.com", "https://meet.example.com:bad")
    note = "\n".join((location, meeting_url, *invalid_links, "javascript:alert(1)"))

    login_as(client, w["emp_a"], "employer")
    assert b'name="interview_note"' in client.get(slots).data
    response = csrf_post(client, slots, {
        "date": "2030-01-09", "start": "10:00", "end": "10:30", "timezone": "UTC",
        "interview_note": f"  {note}  ",
    })
    assert response.status_code == 302
    new_slot = conn.execute(
        "SELECT id, interview_note FROM interview_slots WHERE starts_at = ?",
        ("2030-01-09T10:00:00Z",),
    ).fetchone()
    assert new_slot["interview_note"] == note
    confirm = f"{detail}/book/{new_slot['id']}"
    assert b"Mei Lin Tan" not in client.get(slots).data

    login_as(client, w["cand_a"], "candidate")
    for page in (detail, confirm):
        response = client.get(page)
        assert response.status_code == 200
        assert meeting_url.encode() not in response.data
    assert csrf_post(client, confirm, _confirmation_form(response)).status_code == 302
    response = client.get(detail)
    assert b"Room &lt;301&gt;, East Wing" in response.data
    assert location.encode() not in response.data
    assert f'href="{meeting_url}"'.encode() in response.data
    assert b'href="javascript:' not in response.data
    for invalid_link in invalid_links:
        assert invalid_link.encode() in response.data
        assert f'href="{invalid_link}"'.encode() not in response.data
    assert b"Interview details" in client.get("/candidate/applications").data

    login_as(client, w["cand_b"], "candidate")
    assert client.get(detail).status_code == 403
    assert meeting_url.encode() not in client.get(f"/candidate/applications/{w['app_b']}").data
    login_as(client, w["emp_b"], "employer")
    assert client.get(applicants).status_code == 403
    response = client.get(slots)
    assert b"Mei Lin Tan" not in response.data and meeting_url.encode() not in response.data

    login_as(client, w["emp_a"], "employer")
    for page in (slots, applicants):
        response = client.get(page)
        assert response.status_code == 200
        assert b"Booked" in response.data and b"Mei Lin Tan" in response.data
        assert f'href="{meeting_url}"'.encode() in response.data
    assert b"Data Analyst" in client.get(slots).data
    assert f'href="{applicants}"'.encode() in client.get(slots).data


def test_employer_get_application_detail_is_403(client, world, login_as):
    """The candidate detail page is candidate-only: an employer gets 403."""
    login_as(client, world["emp_a"], "employer")
    resp = client.get(f"/candidate/applications/{world['app_a']}")
    assert resp.status_code == 403


def test_other_candidate_get_application_detail_is_403(client, world, login_as):
    """Another candidate's application detail is Forbidden (get_own_application)."""
    login_as(client, world["cand_b"], "candidate")
    resp = client.get(f"/candidate/applications/{world['app_a']}")
    assert resp.status_code == 403


def test_missing_application_detail_is_404(client, world, login_as):
    login_as(client, world["cand_a"], "candidate")
    resp = client.get("/candidate/applications/999999")
    assert resp.status_code == 404


def test_fp_sched_3_conflict_contract(client, conn, world, login_as, csrf_post):
    """Two eligible candidates contend for one slot (brief FP-SCHED-3).

    A books slot_a successfully; B POSTs the same slot: HTTP 409 with the exact
    message "Slot already booked"; still exactly one booking row, still A's; a
    booking.conflict audit row exists for B's failed attempt.
    """
    w = world
    confirm_a = f"/candidate/applications/{w['app_a']}/book/{w['slot_a']}"
    confirm_b = f"/candidate/applications/{w['app_b']}/book/{w['slot_a']}"
    login_as(client, w["cand_b"], "candidate")
    form_b = _confirmation_form(client.get(confirm_b))

    login_as(client, w["cand_a"], "candidate")
    resp = csrf_post(client, confirm_a, _confirmation_form(client.get(confirm_a)))
    assert resp.status_code == 302

    login_as(client, w["cand_b"], "candidate")
    resp = csrf_post(client, confirm_b, form_b)
    assert resp.status_code == 409
    body = resp.data.decode()
    assert "Slot already booked" in body

    # Exactly one booking for the slot, still A's application; B has none.
    rows = conn.execute("SELECT * FROM bookings WHERE slot_id = ?", (w["slot_a"],)).fetchall()
    assert len(rows) == 1
    assert rows[0]["application_id"] == w["app_a"]
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM bookings WHERE application_id = ?", (w["app_b"],)
    ).fetchone()["n"] == 0

    # The failed attempt left a booking.conflict audit row (after the rollback).
    conflict = conn.execute(
        "SELECT 1 FROM audit_log WHERE action = 'booking.conflict' AND actor_id = ?",
        (w["cand_b"],),
    ).fetchone()
    assert conflict is not None


def test_fp_sched_3_conflict_from_second_connection(app, world):
    """A booking committed by a second connection to the same file is seen by
    book_slot, which raises Conflict and does not double-book.

    Not a synchronized concurrency stress test (the brief does not require
    one): the second connection commits before book_slot runs.
    """
    w = world
    with app.app_context():
        from app.db import get_db

        conn = get_db()
        # A second connection to the same database file, per the task card.
        other = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "INSERT INTO bookings (slot_id, application_id, booked_at) VALUES (?, ?, ?)",
                (w["slot_a"], w["app_a"], now_iso()),
            )
            other.execute("COMMIT")
        finally:
            other.close()

        # Now book_slot from the first connection sees the slot taken.
        with pytest.raises(Conflict):
            service.book_slot(conn, w["cand_b"], w["app_b"], w["slot_a"])

        n = conn.execute(
            "SELECT COUNT(*) AS n FROM bookings WHERE slot_id = ?", (w["slot_a"],)
        ).fetchone()["n"]
        assert n == 1   # no double booking
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM bookings WHERE application_id = ?", (w["app_b"],)
        ).fetchone()["n"] == 0


@pytest.mark.parametrize("first", ["booking", "deletion"])
def test_booking_and_slot_deletion_have_one_winner(conn, world, monkeypatch, first):
    w = world
    args = (conn, w["cand_a"], w["app_a"], w["slot_a"])
    delete_args = (conn, w["emp_a"], w["slot_a"])
    if first == "booking":
        transaction = slots.transaction

        def before_delete(connection, immediate=False):
            service.book_slot(*args)
            return transaction(connection, immediate=immediate)

        monkeypatch.setattr(slots, "transaction", before_delete)
        with pytest.raises(Conflict):
            slots.delete_slot(*delete_args)
        assert _count_bookings(conn) == 1
    else:
        transaction = service.transaction

        def before_booking(connection, immediate=False):
            if immediate:
                slots.delete_slot(*delete_args)
            return transaction(connection, immediate=immediate)

        monkeypatch.setattr(service, "transaction", before_booking)
        with pytest.raises(NotFound):
            service.book_slot(*args)
        assert _count_bookings(conn) == 0


@pytest.mark.parametrize("contended_slot", ["same_slot", "other_slot"])
def test_fp_sched_3_overlap_same_application_is_forbidden(app, monkeypatch, world,
                                                          contended_slot):
    """Regression (T17): a second overlapping request for the SAME application.

    A second connection commits its booking right before the first connection's
    BEGIN IMMEDIATE. The waiting request must detect the application booking
    and return Forbidden (D14), with no booking.conflict audit, whether it
    targets the same or a different slot.
    """
    w = world
    aimed_slot = w["slot_a"] if contended_slot == "same_slot" else w["slot_c"]

    real_transaction = service.transaction

    def racing_transaction(conn, immediate=False):
        # The other request commits before the booking transaction begins.
        if immediate:
            other = sqlite3.connect(app.config["DATABASE"], isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute(
                    "INSERT INTO bookings (slot_id, application_id, booked_at)"
                    " VALUES (?, ?, ?)",
                    (w["slot_a"], w["app_a"], now_iso()),
                )
                other.execute("COMMIT")
            finally:
                other.close()
        return real_transaction(conn, immediate=immediate)

    with app.app_context():
        from app.db import get_db

        conn = get_db()
        monkeypatch.setattr(service, "transaction", racing_transaction)
        before = _count_bookings(conn)
        with pytest.raises(Forbidden):
            service.book_slot(conn, w["cand_a"], w["app_a"], aimed_slot)
        assert _count_bookings(conn) == before + 1   # only the other request's row
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM bookings WHERE application_id = ?", (w["app_a"],)
        ).fetchone()["n"] == 1
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'booking.conflict'"
        ).fetchone()["n"] == 0


@pytest.mark.parametrize("form", [{}, {"starts_at": ""}])
def test_booking_requires_reviewed_start_time(client, conn, world, login_as, csrf_post, form):
    login_as(client, world["cand_a"], "candidate")
    confirm = f"/candidate/applications/{world['app_a']}/book/{world['slot_a']}"
    response = csrf_post(client, confirm, form)
    assert response.status_code == 403
    assert b"Please pick a slot again" in response.data
    assert _count_bookings(conn) == 0
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'booking.create'"
    ).fetchone()["n"] == 0


@pytest.mark.parametrize("legacy_id_reuse", [False, True], ids=["new-id", "legacy-reused-id"])
def test_stale_confirmation_for_replaced_slot_is_rejected(
    client, conn, make_candidate, make_employer, make_job, make_application, make_slot,
    login_as, csrf_post, legacy_id_reuse,
):
    """Refuse stale forms after deletion, including a legacy replacement with the same ID."""
    emp = make_employer()
    job = make_job(emp)
    cand = make_candidate()
    app_id = make_application(cand, job, status="interviewing")
    old_slot = make_slot(emp, "2030-01-07T02:00:00Z", "2030-01-07T02:30:00Z")
    login_as(client, cand, "candidate")
    confirm = f"/candidate/applications/{app_id}/book/{old_slot}"
    old_form = _confirmation_form(client.get(confirm))

    slots.delete_slot(conn, emp, old_slot)
    if legacy_id_reuse:
        # Insert directly to model a replacement created before ID reuse was prevented.
        replacement = make_slot(emp, "2030-01-07T12:00:00Z", "2030-01-07T12:30:00Z")
        assert replacement == old_slot
    else:
        replacement = slots.create_slot(conn, emp, "2030-01-07", "12:00", "12:30", "UTC")
        assert replacement > old_slot

    stale = csrf_post(client, confirm, old_form)
    if legacy_id_reuse:
        assert stale.status_code == 403
        assert b"has changed" in stale.data
    else:
        assert stale.status_code == 404
    assert _count_bookings(conn) == 0
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'booking.create'"
    ).fetchone()["n"] == 0

    fresh_confirm = f"/candidate/applications/{app_id}/book/{replacement}"
    fresh = csrf_post(client, fresh_confirm, _confirmation_form(client.get(fresh_confirm)))
    assert fresh.status_code == 302
    row = conn.execute("SELECT slot_id, application_id FROM bookings").fetchone()
    assert row["slot_id"] == replacement
    assert row["application_id"] == app_id


@pytest.mark.parametrize("status", ["pending", "rejected", "accepted"])
def test_confirmation_get_withholds_form_when_not_eligible(
    client, conn, world, login_as, status,
):
    """B10 (#48): once the application leaves Interviewing, a fresh GET of the
    confirmation URL must not offer the booking form (403, like the POST)."""
    w = world
    conn.execute("UPDATE applications SET status = ? WHERE id = ?", (status, w["app_a"]))
    login_as(client, w["cand_a"], "candidate")
    resp = client.get(f"/candidate/applications/{w['app_a']}/book/{w['slot_a']}")
    assert resp.status_code == 403
    assert b"Confirm booking" not in resp.data


def test_confirmation_get_withholds_form_when_already_booked(
    client, conn, world, make_booking, login_as,
):
    """B10 (#48): an application that already has a booking gets no second
    confirmation form either."""
    w = world
    make_booking(w["app_a"], w["slot_c"])
    login_as(client, w["cand_a"], "candidate")
    resp = client.get(f"/candidate/applications/{w['app_a']}/book/{w['slot_a']}")
    assert resp.status_code == 403
    assert b"Confirm booking" not in resp.data


def test_fp_sched_3_same_candidate_twice_is_forbidden_not_conflict(conn, world, make_booking):
    """The same application re-POSTing after booking is Forbidden (D14,
    FP-SCHED-2 no-existing-booking), not the FP-SCHED-3 conflict — even though
    the slot is also occupied. The original booking is unchanged and the
    refusal is not recorded as booking.conflict."""
    w = world
    make_booking(w["app_a"], w["slot_a"])   # this application already booked slot_a
    before = _count_bookings(conn)
    with pytest.raises(Forbidden):
        service.book_slot(conn, w["cand_a"], w["app_a"], w["slot_a"])
    assert _count_bookings(conn) == before
    row = conn.execute(
        "SELECT slot_id, application_id FROM bookings WHERE application_id = ?", (w["app_a"],)
    ).fetchone()
    assert row["slot_id"] == w["slot_a"]
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = 'booking.conflict'"
    ).fetchone()["n"] == 0
