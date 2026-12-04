"""Audit regressions for job forms and shared textarea rendering."""

import re

from flask import render_template_string


def test_missing_company_error_explains_how_to_post(client, make_employer, login_as, csrf_post):
    login_as(client, make_employer(), "employer")
    response = csrf_post(client, "/employer/jobs/new", {
        "title": "Analyst", "description": "Analyze data", "employment_type": "full-time",
    })
    assert response.status_code == 400
    assert b"Create your company profile first." in response.data


def test_description_only_edit_preserves_a_legacy_multiline_title(
    client, conn, make_employer, make_job, login_as, csrf_post,
):
    employer = make_employer()
    title = "Senior\nAnalyst"
    job = make_job(employer, title=title)
    login_as(client, employer, "employer")
    path = f"/employer/jobs/{job}/edit"
    page = client.get(path)
    match = re.search(rb'<textarea id="title"[^>]*>(.*?)</textarea>', page.data, re.S)
    assert match is not None
    draft = match[1].decode().removeprefix("\n")
    assert draft == title
    response = csrf_post(client, path, {
        "title": draft.replace("\n", "\r\n"), "description": "Revised",
        "employment_type": "full-time",
    })
    assert response.status_code == 302
    row = conn.execute("SELECT title, description FROM jobs WHERE id=?", (job,)).fetchone()
    assert tuple(row) == (title, "Revised")


def test_textarea_compensates_for_html_initial_line_feed(app):
    with app.app_context():
        html = render_template_string(
            '{% from "components/forms.html" import textarea_field %}'
            '{{ textarea_field("summary", "Summary", value=draft) }}',
            draft="\n\nResearch < notes",
        )
    match = re.search(r'<textarea[^>]*>(.*?)</textarea>', html, re.S)
    assert match is not None
    assert match[1].removeprefix("\n") == "\n\nResearch &lt; notes"
