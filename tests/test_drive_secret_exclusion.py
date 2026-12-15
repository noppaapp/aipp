import io
import zipfile

import aipp_drive_runtime as drive


def test_sensitive_drive_filename_is_skipped_before_download(monkeypatch):
    calls = []
    monkeypatch.setattr(drive, "_download_binary", lambda *args, **kwargs: calls.append(args) or b"must not be read")
    result = drive.read_file_text(
        "fake-token",
        {"id": "secret-file", "name": "credentials.json", "mimeType": "application/json"},
    )
    assert result is None
    assert calls == []


def test_sensitive_names_are_skipped_before_any_supported_content_request(monkeypatch):
    calls = []
    monkeypatch.setattr(drive, "_request", lambda *args, **kwargs: calls.append(args) or b"must not be exported")
    monkeypatch.setattr(drive, "_download_binary", lambda *args, **kwargs: calls.append(args) or b"must not be downloaded")
    for mime in ("application/json", "text/plain", "application/pdf", drive.GOOGLE_DOC_MIME):
        assert drive.read_file_text(
            "fake-token",
            {"id": "secret-file", "name": "oauth-client-secret.json", "mimeType": mime, "size": "100"},
        ) is None
    assert calls == []


def test_zip_reader_excludes_sensitive_member_names_but_keeps_project_docs():
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, "w") as archive:
        archive.writestr("credentials.json", '{"client_secret":"do-not-read"}')
        archive.writestr("docs/brief.md", "Project brief content")
    extracted = drive._read_zip(archive_bytes.getvalue())
    assert "client_secret" not in extracted
    assert "credentials.json" not in extracted
    assert "Project brief content" in extracted



def test_project_boot_safe_diagnostics_reports_structure_without_content():
    result = drive.project_boot_safe_diagnostics(
        "# PROJECT_BOOT: Noppa\n"
        "**Workspace Status:** ACTIVE\n"
        "**Active State:** [READY]\n"
        "| Task ID | Title | Status | Dependency |\n"
        "| TASK-01 | Example | NOW | None |\n"
    )
    assert result == {
        "line_count": 5,
        "character_count": 154,
        "project_heading": True,
        "workspace_status_field": True,
        "active_state_field": True,
        "task_table_rows": 2,
    }


def test_project_boot_safe_diagnostics_does_not_emit_source_content(capsys):
    source = "# AIPP RUNTIME BOOT\nPrivate project wording must not appear in logs."
    drive.log_project_boot_safe_diagnostics(source)
    output = capsys.readouterr().out
    assert "DRIVE_PROJECT_BOOT_STRUCTURE" in output
    assert "Private project wording" not in output
    assert "AIPP RUNTIME BOOT" not in output

def test_drive_runtime_main_publishes_discovery_and_project_intelligence(monkeypatch):
    calls = {"discover": 0, "tasks": [], "intelligence": []}
    boot_info = {"id": "boot-id", "name": "PROJECT_BOOT.md"}
    candidates = [{"id": "task-file", "name": "tasks.md", "task_ids": ["TASK-01"]}]
    documents = [{"id": "doc-1", "name": "brief.md", "text": "Next step: verify."}]
    scan_summary = {"files_scanned": 1, "documents_read": 1}
    deterministic = {"findings": [], "proposals": []}
    semantic = {"enabled": True, "available": False, "status": "UNAVAILABLE", "complete": False}

    monkeypatch.setenv("GDRIVE_FOLDER_ID", "folder")
    monkeypatch.setattr(drive, "get_access_token", lambda: "access")
    monkeypatch.setattr(drive, "find_project_boot", lambda *_: boot_info)
    monkeypatch.setattr(drive, "read_file_text", lambda *_: "# PROJECT_BOOT: AIPP")
    monkeypatch.setattr(drive, "publish_boot_to_runtime_env", lambda _text: None)
    monkeypatch.setattr(drive, "find_authority_log", lambda *_: None)
    monkeypatch.setattr(drive, "publish_authority_to_runtime_env", lambda _text: None)

    def discover(*_args, **kwargs):
        calls["discover"] += 1
        assert kwargs.get("include_documents") is True
        return candidates, documents, scan_summary

    monkeypatch.setattr(drive, "discover_task_candidates", discover)
    monkeypatch.setattr(drive, "analyze_documents", lambda value: deterministic)
    monkeypatch.setattr(drive, "analyze_with_ai", lambda value, cache_key=None: semantic)
    monkeypatch.setattr(drive, "build_project_boot_structure_review_proposal", lambda *_: None)
    monkeypatch.setattr(
        drive,
        "publish_task_candidates_to_runtime_env",
        lambda value: calls["tasks"].append(value),
    )
    monkeypatch.setattr(
        drive,
        "publish_project_intelligence_to_runtime_env",
        lambda value: calls["intelligence"].append(value),
    )

    drive.main()

    assert calls["discover"] == 1
    assert calls["tasks"] == [candidates]
    assert len(calls["intelligence"]) == 1
    assert calls["intelligence"][0]["drive_scan"] == scan_summary
    assert calls["intelligence"][0]["semantic"] == semantic
    assert calls["intelligence"][0]["project_scopes"]["AIPP"]["documents_scanned"] == 1
    assert calls["intelligence"][0]["project_scopes"]["NOPPA"]["status"] == "NOT_CONFIGURED"
