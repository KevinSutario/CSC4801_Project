"""PDF media-type compatibility regression."""

import io

import pytest
from werkzeug.datastructures import FileStorage

from app.candidates.resume_service import get_resume_file, save_resume_file


@pytest.mark.parametrize("header", ["APPLICATION/PDF", "application/pdf; charset=binary"])
def test_pdf_upload_accepts_equivalent_media_types(app, conn, make_candidate, header):
    owner = make_candidate()
    pdf = b"%PDF-1.4\n%%EOF\n"
    upload = FileStorage(io.BytesIO(pdf), filename="cv.pdf", content_type=header)

    with app.app_context():
        save_resume_file(conn, owner, upload)

    saved = get_resume_file(conn, owner)
    assert saved["content_type"] == "application/pdf"
    assert saved["size_bytes"] == len(pdf)
