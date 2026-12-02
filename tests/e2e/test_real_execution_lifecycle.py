import base64
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import aipp_runner
from aipp_authority import proposal_id, signing_message


def authority_text(pid, task_id, private_key):
    timestamp = datetime.now(timezone.utc).isoformat()
    approver = "test-operator"
    signature = base64.b64encode(private_key.sign(
        signing_message(pid, task_id, "APPROVED", timestamp, approver)
    )).decode("ascii")
    return (
        "# AUTHORITY_LOG\\n\\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Approver | Signature |\\n"
        f"| {pid} | {task_id} | APPROVED | {timestamp} | {approver} | {signature} |\\n"
    )


def test_real_execution_lifecycle_is_deterministic_and_ephemeral(tmp_path, monkeypatch):
    (tmp_path / "AIPP.md").write_text("# AIPP\\n", encoding="utf-8")
    (tmp_path / "PROJECT_BOOT.md").write_text(
        "# PROJECT_BOOT: AIPP\\n\\n"
        "**Workspace Status:** ACTIVE\\n"
        "**Active State:** [READY]\\n\\n"
        "| Task ID | Task Description | Status | Dependency / Reason |\\n"
        "| :--- | :--- | :--- | :--- |\\n"
        "| **EXECUTION-001** | `Real execution lifecycle proof` | `FUTURE` | - |\\n",
        encoding="utf-8",
    )

    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))

    state = aipp_runner.initialize_state(aipp_runner.default_state(), str(tmp_path))
    state = aipp_runner.request_approval(state, "EXECUTION-001")

    task = next(task for task in state["task_lifecycle"]["FUTURE"] if task["id"] == "EXECUTION-001")
    pid = proposal_id(task)
    state = aipp_runner.approve_task(state, "EXECUTION-001", authority_text(pid, "EXECUTION-001", key))

    assert state["status"] == "NOW"
    assert state["task_lifecycle"]["NOW"]["status"] == "APPROVED"

    state = aipp_runner.execute_task(state, tmp_path)
    artifact = tmp_path / state["task_lifecycle"]["NOW"]["artifact"]
    assert artifact.exists()
    assert state["status"] == "EXECUTED"

    state = aipp_runner.verify_task(state, tmp_path)
    assert state["status"] == "AWAITING_COMPLETION_AUTHORITY"
    assert state["task_lifecycle"]["NOW"]["status"] == "VERIFIED"
    assert state["task_lifecycle"]["NOW"]["id"] == "EXECUTION-001"
    assert state["task_lifecycle"]["COMPLETED"] == []
    assert not (tmp_path / "aipp_state.json").exists()
