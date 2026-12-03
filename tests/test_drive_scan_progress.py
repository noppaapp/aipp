import threading

import aipp_drive_runtime as drive


def test_drive_scan_reports_progress_and_isolates_one_file_failure(monkeypatch, capsys):
    files = [
        {"id": "one", "name": "one.md", "mimeType": "text/markdown"},
        {"id": "two", "name": "two.md", "mimeType": "text/markdown"},
        {"id": "three", "name": "three.md", "mimeType": "text/markdown"},
    ]
    second_started = threading.Event()

    monkeypatch.setattr(drive, "list_workspace_tree", lambda *_: files)

    def read(_token, item):
        if item["id"] == "one":
            assert second_started.wait(timeout=2)
            return "TASK-01 is an active proposal"
        if item["id"] == "two":
            second_started.set()
            raise RuntimeError("simulated parser failure")
        return "TASK-03 is another active proposal"

    monkeypatch.setattr(drive, "read_file_text", read)

    candidates, documents, summary = drive.discover_task_candidates(
        "fake-token", "root", include_documents=True
    )

    output = capsys.readouterr().out
    progress = [
        line for line in output.splitlines()
        if line.startswith("DRIVE_READ_PROGRESS ")
    ]

    assert len(progress) == 3
    assert sorted(int(line.split("completed=")[1].split()[0]) for line in progress) == [1, 2, 3]
    assert {line.split("name=")[1].split(" readable=")[0] for line in progress} == {
        "'one.md'", "'two.md'", "'three.md'"
    }
    assert "DRIVE_FILE_READ_ERROR name='two.md' type=RuntimeError" in output

    # Results remain in Drive listing order even when reads finish out of order.
    assert [item["id"] for item in candidates] == ["one", "three"]
    assert [item["name"] for item in documents] == ["one.md", "three.md"]
    assert [item["name"] for item in summary["files"]] == ["one.md", "two.md", "three.md"]
    assert summary["files_scanned"] == 3
    assert summary["documents_read"] == 2
    assert summary["documents_unreadable"] == 1


def test_unchanged_drive_documents_are_frozen_and_only_changed_file_is_reread(monkeypatch):
    files = [
        {
            "id": "one", "name": "one.md", "mimeType": "text/markdown",
            "modifiedTime": "2026-12-01T10:00:00Z", "version": "1",
        },
        {
            "id": "two", "name": "two.md", "mimeType": "text/markdown",
            "modifiedTime": "2026-12-01T10:00:00Z", "version": "1",
        },
    ]
    contents = {
        "one": "TASK-01 is active in the first source.",
        "two": "TASK-02 is active in the second source.",
    }
    calls = []
    cache = {"inventory": {}, "inventory_initialized": False, "documents": {}}

    def read(_token, item):
        calls.append(item["id"])
        return contents[item["id"]]

    monkeypatch.setattr(drive, "read_file_text", read)

    first = drive.discover_task_candidates("token", "root", True, files, cache)
    assert set(calls) == {"one", "two"}
    assert first[2]["discovery_state"] == "INITIALIZED"
    assert first[2]["documents_reread"] == 2

    calls.clear()
    second = drive.discover_task_candidates("token", "root", True, files, cache)
    assert calls == []
    assert second[2]["discovery_state"] == "FROZEN"
    assert second[2]["document_read_state"] == "FROZEN"
    assert second[2]["documents_reused"] == 2
    assert second[2]["documents_reread"] == 0

    files[1]["version"] = "2"
    files[1]["modifiedTime"] = "2026-12-02T10:00:00Z"
    contents["two"] = "TASK-02 is now updated in the second source."
    calls.clear()
    third = drive.discover_task_candidates("token", "root", True, files, cache)
    assert calls == ["two"]
    assert third[2]["discovery_state"] == "UPDATED"
    assert third[2]["files_changed"] == 1
    assert third[2]["documents_reused"] == 1
    assert third[2]["documents_reread"] == 1
    assert next(doc for doc in third[1] if doc["id"] == "two")["text"] == contents["two"]

    files.pop(0)
    calls.clear()
    fourth = drive.discover_task_candidates("token", "root", True, files, cache)
    assert calls == []
    assert fourth[2]["files_removed"] == 1
    assert "one" not in cache["documents"]
