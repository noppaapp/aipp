"""Acceptance tests for runtime_service against an in-memory Drive."""
import base64
import shutil
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import runtime_service
from tests.fakes.fake_drive import FakeDrive

ROOT = Path(runtime_service.__file__).resolve().parent
ARTIFACT = ROOT / "artifacts" / "TASK-10-execution.json"

BOOT = (
    "# PROJECT_BOOT: Demo\n\n"
    "**Workspace Status:** ACTIVE\n"
    "**Active State:** [READY]\n\n"
    "| Task ID | Task Description | Status | Dependency / Reason |\n"
    "| :--- | :--- | :--- | :--- |\n"
    "| **TASK-10** | Fix docs typo | **FUTURE** | - |\n"
)


@pytest.fixture
def service(tmp_path, monkeypatch):
    drive = FakeDrive().install(monkeypatch)
    drive.add("PROJECT_BOOT.md", BOOT)
    sub = drive.folder("proje-a")
    drive.add("notlar.md", "# Notlar\nBu bir referans notudur.\n", parent=sub)
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "test-runtime-token")
    monkeypatch.delenv("AIPP_AUTHORITY_PUBKEY", raising=False)
    monkeypatch.setattr(runtime_service, "SESSION_STATE_PATH", tmp_path / "session.json")
    runtime_service.RUNTIME_JOBS.clear()
    monkeypatch.setattr(runtime_service, "analyze_with_ai",
                        lambda docs, cache_key=None, max_batches=None: {"enabled": False, "available": False, "proposals": [], "findings": []})
    had_artifacts = (ROOT / "artifacts").exists()
    client = runtime_service.app.test_client()
    try:
        yield client, drive
    finally:
        ARTIFACT.unlink(missing_ok=True)
        if not had_artifacts:
            shutil.rmtree(ROOT / "artifacts", ignore_errors=True)


def make_signing_key(monkeypatch):
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    return key


def call(client, command, task=None, **extra):
    body = {"command": command}
    if task:
        body["task"] = task
    body.update(extra)
    headers = {"X-AIPP-Runtime-Token": "test-runtime-token"}
    if command == "BAŞLA" and not body.get("preflight_id"):
        preflight = client.get("/api/preflight", headers=headers)
        assert preflight.status_code == 200, preflight.get_json()
        body["preflight_id"] = preflight.get_json()["preflight_id"]
    response = client.post("/api/run", json=body, headers=headers)
    data = response.get_json()
    if command == "BAŞLA" and response.status_code == 202 and data.get("job_id"):
        for _ in range(500):
            time.sleep(0.01)
            poll = client.get(f"/api/jobs/{data['job_id']}", headers=headers)
            state = poll.get_json()
            if poll.status_code != 200:
                return poll.status_code, state
            if state.get("status") == "RUNNING":
                continue
            if state.get("status") == "COMPLETED":
                return 200, state.get("data")
            return 500, state
        raise AssertionError("Background workspace scan did not finish in test time.")
    return response.status_code, data


def signed_decision(client, command, task, private_key):
    code, challenge_response = call(client, command, task)
    assert code == 428, challenge_response
    challenge = challenge_response["authority_challenge"]
    signature = base64.b64encode(private_key.sign(challenge["message"].encode("utf-8"))).decode("ascii")
    return call(
        client, command, task,
        approver=challenge["approver"],
        timestamp=challenge["timestamp"],
        signature=signature,
    )


def test_full_cycle_against_fake_drive(service, monkeypatch):
    client, drive = service
    key = make_signing_key(monkeypatch)
    code, data = call(client, "BAŞLA")
    assert code == 200, data
    state = data["result"]
    assert state["active_project"] == "Demo"
    assert "TASK-10" in [t["id"] for t in state["task_lifecycle"]["FUTURE"]]
    assert state["project_intelligence"]["documents_scanned"] >= 2
    code, data = call(client, "REQUEST_APPROVAL", "TASK-10")
    assert code == 200, data
    assert data["result"]["status"] == "AWAITING_AUTHORITY"
    code, data = signed_decision(client, "APPROVE", "TASK-10", key)
    assert code == 200, data
    assert data["result"]["status"] == "NOW"
    assert "| APPROVED |" in drive.text("AUTHORITY_LOG.md")
    code, data = call(client, "EXECUTE_APPROVED", "TASK-10")
    assert code == 200, data
    assert data["result"]["status"] == "EXECUTED"
    code, data = call(client, "VERIFY", "TASK-10")
    assert code == 200, data
    assert data["result"]["status"] == "AWAITING_COMPLETION_AUTHORITY"
    assert data["result"]["task_lifecycle"]["NOW"]["id"] == "TASK-10"
    assert data["result"]["task_lifecycle"]["NOW"]["status"] == "VERIFIED"
    assert data["result"]["task_lifecycle"]["COMPLETED"] == []
    persisted = client.get("/api/status", headers={"X-AIPP-Runtime-Token": "test-runtime-token"}).get_json()
    assert persisted["ok"] and persisted["task_lifecycle"]["NOW"]["status"] == "VERIFIED"
    assert persisted["status"] == "AWAITING_COMPLETION_AUTHORITY"
    assert drive.text("AIPP_SESSION_STATE.json")
    code, data = signed_decision(client, "COMPLETE", "TASK-10", key)
    assert code == 200, data
    assert data["result"]["status"] == "COMPLETED"


def test_runtime_rejects_unsigned_approval_when_public_key_is_missing(service):
    client, drive = service
    assert call(client, "BAŞLA")[0] == 200
    assert call(client, "REQUEST_APPROVAL", "TASK-10")[0] == 200
    code, data = call(client, "APPROVE", "TASK-10")
    assert code == 500
    assert "AIPP_AUTHORITY_PUBKEY is not configured" in data["error"]
    assert drive.text("AUTHORITY_LOG.md") is None
    assert drive.writes_to("AUTHORITY_LOG.md") == []


def test_signed_approval_is_written_only_after_valid_browser_signature(service, monkeypatch):
    client, drive = service
    key = make_signing_key(monkeypatch)
    assert call(client, "BAŞLA")[0] == 200
    code, data = call(client, "REQUEST_APPROVAL", "TASK-10")
    assert code == 200, data
    code, challenge = call(client, "APPROVE", "TASK-10")
    assert code == 428
    assert challenge["authority_challenge"]["decision"] == "APPROVED"
    assert drive.text("AUTHORITY_LOG.md") is None
    code, data = signed_decision(client, "APPROVE", "TASK-10", key)
    assert code == 200, data
    assert data["result"]["status"] == "NOW"
    assert "Signature" in drive.text("AUTHORITY_LOG.md")
