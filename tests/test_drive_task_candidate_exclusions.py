import aipp_drive_runtime as drive


def test_protocol_authority_and_session_files_do_not_create_task_candidates(monkeypatch):
    files = [
        {"id": "authority", "name": drive.AUTHORITY_LOG, "mimeType": "text/markdown"},
        {"id": "protocol", "name": "AIPP.md", "mimeType": "text/markdown"},
        {"id": "session", "name": drive.SESSION_STATE, "mimeType": "application/json"},
        {"id": "boot", "name": drive.PROJECT_BOOT, "mimeType": "text/markdown"},
        {"id": "notes", "name": "notes.md", "mimeType": "text/markdown"},
    ]
    contents = {
        "authority": "TASK-01 was approved by the operator.",
        "protocol": "Example protocol text refers to TASK-02.",
        "session": '{"task_id":"TASK-03","status":"ACTIVE"}',
        "boot": "Canonical project task: TASK-04 is NOW.",
        "notes": "A new work item TASK-05 needs review.",
    }

    monkeypatch.setattr(drive, "list_workspace_tree", lambda *_: files)
    monkeypatch.setattr(
        drive, "read_file_text", lambda _token, item: contents[item["id"]]
    )

    candidates, documents, _summary = drive.discover_task_candidates(
        "fake-token", "root", include_documents=True
    )

    assert [item["name"] for item in candidates] == [
        drive.PROJECT_BOOT,
        "notes.md",
    ]
    # Exclusion affects task creation only; readable source files remain
    # available to the evidence/semantic analysis pipeline.
    assert [item["name"] for item in documents] == [
        drive.AUTHORITY_LOG,
        "AIPP.md",
        drive.SESSION_STATE,
        drive.PROJECT_BOOT,
        "notes.md",
    ]
