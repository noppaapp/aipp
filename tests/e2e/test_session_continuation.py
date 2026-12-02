import base64
import json
import os
import subprocess
import sys

from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aipp_authority import proposal_id, signing_message


ROOT = __import__("pathlib").Path(__file__).resolve().parents[2]
RUNNER = ROOT / "aipp_runner.py"


def run(command, workspace, task=None, check=True):
    args = [sys.executable, str(RUNNER), command, "--workspace", str(workspace)]
    if task:
        args += ["--task", task]
    return subprocess.run(args, cwd=workspace, text=True, capture_output=True, check=check)


def write_boot(path):
    (path / "AIPP.md").write_text("# AIPP\n", encoding="utf-8")
    (path / "PROJECT_BOOT.md").write_text(
        "# PROJECT_BOOT: AIPP\n\n"
        "**Workspace Status:** ACTIVE\n"
        "**Active State:** [READY]\n\n"
        "| Task ID | Task Description | Status | Dependency / Reason |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| **SESSION-001** | `Cross-session continuation proof` | `FUTURE` | - |\n",
        encoding="utf-8",
    )


def test_session_restart_does_not_restore_ephemeral_authority_state(tmp_path, monkeypatch):
    """A fresh process must not recover approval from discarded runtime memory."""
    write_boot(tmp_path)

    bootstrap = run("BAŞLA", tmp_path)
    monkeypatch.setenv("AIPP_SESSION_STATE_B64", base64.b64encode(bootstrap.stdout.encode()).decode())
    first = run("REQUEST_APPROVAL", tmp_path, "SESSION-001")
    first_state = json.loads(first.stdout)
    assert first_state["status"] == "AWAITING_AUTHORITY"
    assert first_state["authority_gate"]["pending_approval"] == "SESSION-001"
    assert not (tmp_path / "aipp_state.json").exists()

    public_key = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    second = run("APPROVE", tmp_path, "SESSION-001", check=False)
    assert second.returncode != 0
    assert "Canonical Authority Gate approval not found" in second.stderr
    assert not (tmp_path / "aipp_state.json").exists()


def test_session_restart_reloads_canonical_project_boot(tmp_path):
    """A new process can re-bootstrap from the canonical PROJECT_BOOT.md source."""
    write_boot(tmp_path)

    first = run("BAŞLA", tmp_path)
    first_state = json.loads(first.stdout)
    assert first_state["active_project"] == "AIPP"
    assert first_state["task_lifecycle"]["FUTURE"][0]["id"] == "SESSION-001"

    second = run("BAŞLA", tmp_path)
    second_state = json.loads(second.stdout)
    assert second_state["active_project"] == "AIPP"
    assert second_state["task_lifecycle"]["FUTURE"][0]["id"] == "SESSION-001"
    assert not (tmp_path / "aipp_state.json").exists()

    print("SESSION_CONTINUATION_PROOF: canonical PROJECT_BOOT reloaded; ephemeral authority state was not restored")


def test_runner_continuation_consumes_canonical_approval(tmp_path, monkeypatch):
    """The real runner must consume canonical approval before bounded continuation."""
    write_boot(tmp_path)
    bootstrap = run("BAŞLA", tmp_path)
    monkeypatch.setenv("AIPP_SESSION_STATE_B64", base64.b64encode(bootstrap.stdout.encode()).decode())
    task = {
        "id": "SESSION-001",
        "title": "Cross-session continuation proof",
        "status": "FUTURE",
        "dependency_reason": "-",
    }
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    timestamp = datetime.now(timezone.utc).isoformat()
    approver = "test-operator"
    signature = base64.b64encode(key.sign(
        signing_message(proposal_id(task), "SESSION-001", "APPROVED", timestamp, approver)
    )).decode("ascii")
    approval = (
        "| Proposal ID | Task ID | Decision | Timestamp | Approver | Signature |\\n"
        f"| {proposal_id(task)} | SESSION-001 | APPROVED | {timestamp} | {approver} | {signature} |\\n"
    )
    previous = os.environ.get("AIPP_AUTHORITY_LOG_B64")
    os.environ["AIPP_AUTHORITY_LOG_B64"] = base64.b64encode(approval.encode("utf-8")).decode("ascii")
    try:
        result = run("CONTINUE", tmp_path, "SESSION-001")
    finally:
        if previous is None:
            os.environ.pop("AIPP_AUTHORITY_LOG_B64", None)
        else:
            os.environ["AIPP_AUTHORITY_LOG_B64"] = previous

    state = json.loads(result.stdout)
    assert state["status"] == "AWAITING_COMPLETION_AUTHORITY"
    assert state["authority_gate"]["last_action"] == "VERIFICATION_PASSED_AWAITING_COMPLETION_AUTHORITY"
    assert state["task_lifecycle"]["NOW"]["id"] == "SESSION-001"
    assert state["task_lifecycle"]["NOW"]["status"] == "VERIFIED"
    assert state["task_lifecycle"]["COMPLETED"] == []
    assert (tmp_path / "artifacts" / "SESSION-001-execution.json").exists()
    assert not (tmp_path / "aipp_state.json").exists()
