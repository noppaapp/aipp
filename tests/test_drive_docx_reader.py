import io
import zipfile

import aipp_drive_runtime as drive


def _docx_bytes():
    document = """<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p><w:r><w:t>NOPPA Protokol</w:t></w:r></w:p>
        <w:p><w:r><w:t>Only Us</w:t></w:r></w:p>
      </w:body>
    </w:document>"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def test_reads_docx_plain_text_without_extra_dependencies(monkeypatch):
    raw = _docx_bytes()
    monkeypatch.setattr(drive, "_download_binary", lambda token, file_id: raw)

    result = drive.read_file_text(
        "test-token",
        {
            "id": "docx-file-id",
            "name": "noppa protokol.docx",
            "mimeType": drive.DOCX_MIME,
        },
    )

    assert result == "NOPPA Protokol\nOnly Us"


def test_reads_html_text_files(monkeypatch):
    monkeypatch.setattr(
        drive,
        "_download_binary",
        lambda token, file_id: b"<html><body>Noppa workspace</body></html>",
    )

    result = drive.read_file_text(
        "test-token",
        {
            "id": "html-file-id",
            "name": "index.html",
            "mimeType": "text/html",
        },
    )

    assert result == "<html><body>Noppa workspace</body></html>"


def test_docx_reader_rejects_invalid_archives():
    assert drive._read_docx(b"not a docx archive") is None
