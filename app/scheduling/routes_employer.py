"""Employer scheduling routes. Owned by T12.

/employer/slots shows the add-slot form and the employer's slot list; POST
creates a slot. /employer/slots/<id>/delete deletes an unbooked slot. Both are
employer-only; every POST form carries csrf_field().
"""

import re
from urllib.parse import urlsplit

from flask import abort, flash, g, redirect, render_template, request

from app import timeutil
from app.db import get_db
from app.errors import Conflict, Forbidden, NotFound, ValidationError
from app.security import role_required

from . import bp
from . import slots as slots_service


@bp.app_template_test("interview_url")
def is_interview_url(line: str) -> bool:
    """Check a standalone meeting URL before it becomes clickable in a note."""
    if not line.isprintable() or "\\" in line or any(char.isspace() for char in line):
        return False
    try:
        url = urlsplit(line)
        host = url.hostname
        if url.scheme != "https" or not host or url.username is not None:
            return False
        _ = url.port  # Access validates the numeric port and its range.
        if ":" in host:  # urlsplit validates bracketed IP literals.
            return re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", url.netloc) is not None
        labels = host.encode("idna").decode("ascii").removesuffix(".").split(".")
    except ValueError:
        return False
    return all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels)


def zone_options(last_used: str | None = None) -> list[tuple[str, str]]:
    """(value, label) pairs for the time zone select (components/forms.html).

    The employer's last-used zone is appended when it is not one of the common
    zones (audit #99): otherwise the browser selects the first option (UTC) and
    the next slot silently changes zone.
    """
    zones = [(zone, zone) for zone in timeutil.COMMON_TIMEZONES]
    if last_used and last_used not in timeutil.COMMON_TIMEZONES:
        zones.append((last_used, last_used))
    return zones


def _last_used_zone(conn) -> str:
    """The employer's most recently created slot's zone, or UTC."""
    row = conn.execute(
        "SELECT created_tz FROM interview_slots WHERE employer_id = ?"
        " ORDER BY id DESC LIMIT 1",
        (g.user["id"],),
    ).fetchone()
    if row is None:
        return "UTC"
    try:
        return timeutil.validate_tz(row["created_tz"])
    except ValueError:
        return "UTC"


@bp.route("/employer/slots", methods=["GET", "POST"])
@role_required("employer")
def slots():
    conn = get_db()
    if request.method == "POST":
        values = {
            "date": request.form.get("date", ""),
            "start": request.form.get("start", ""),
            "end": request.form.get("end", ""),
            "timezone": request.form.get("timezone", ""),
            "start_fold": request.form.get("start_fold", "0"),
            "end_fold": request.form.get("end_fold", "0"),
            "interview_note": request.form.get("interview_note", ""),
        }
        folds = {"0": 0, "1": 1}
        try:
            slots_service.create_slot(
                conn, g.user["id"], values["date"], values["start"], values["end"],
                values["timezone"], interview_note=values["interview_note"],
                start_fold=folds.get(values["start_fold"], -1),
                end_fold=folds.get(values["end_fold"], -1),
            )
        except ValidationError as exc:
            listed = slots_service.list_slots_for_employer(conn, g.user["id"])
            display_zone = _last_used_zone(conn) if "timezone" in exc.errors else values["timezone"]
            return render_template("scheduling/slots.html", errors=exc.errors,
                                   form=values, slot_list=listed,
                                   zones=zone_options(_last_used_zone(conn)),
                                   display_zone=display_zone,
                                   format_slot_range=timeutil.format_slot_range), 400
        flash("Slot added", "success")
        return redirect("/employer/slots")
    listed = slots_service.list_slots_for_employer(conn, g.user["id"])
    zone = _last_used_zone(conn)
    return render_template("scheduling/slots.html", errors={},
                           form={"date": "", "start": "", "end": "", "timezone": zone,
                                 "start_fold": "0", "end_fold": "0", "interview_note": ""},
                           slot_list=listed, zones=zone_options(zone),
                           display_zone=zone, format_slot_range=timeutil.format_slot_range)


@bp.post("/employer/slots/<int:slot_id>/delete")
@role_required("employer")
def delete_slot(slot_id: int):
    conn = get_db()
    try:
        slots_service.delete_slot(conn, g.user["id"], slot_id)
    except NotFound:
        abort(404)
    except Forbidden:
        abort(403)
    except Conflict as exc:
        raise exc  # handled by the 409 error handler
    flash("Slot deleted", "success")
    return redirect("/employer/slots")
