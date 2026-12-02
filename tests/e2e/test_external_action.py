import base64
import json
import os
from pathlib import Path

from aipp_authority import proposal_id
from aipp_runner import approve_task, continue_execution, default_state, initialize_state, request_approval
from aipp_sign_approval import sign
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "external_action_task.json"


def test_runner_executes_real_external_github_action(tmp_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    (tmp_path / "AIPP.md").write_text("# AIPP\n", encoding="utf-8")
    (tmp_path / "PROJECT_BOOT.md").write_text(
        "# PROJECT_BOOT: AIPP\n\n"
        "**Workspace Status:** ACTIVE\n"
        "**Active State:** [READY]\n\n"
        "| Task ID | Task Description | Status | Dependency / Reason |\n"
        "| :--- | :--- | :--- | :--- |\n"
        f"| **{fixture['id']}** | `{fixture['title']}` | `FUTURE` | - |\n",
        encoding="utf-8",
    )

    state = initialize_state(default_state(), tmp_path)
    task = state["task_lifecycle"]["FUTURE"][0]
    task["external_action"] = fixture["external_action"]

    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    private_key = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    approval = "# AUTHORITY_LOG\\n" + sign(proposal_id(task), task["id"], "APPROVED", "ci-operator")
    env = os.environ.copy()
    env["AIPP_AUTHORITY_LOG_B64"] = base64.b64encode(approval.encode("utf-8")).decode("ascii")
    old_env = os.environ.get("AIPP_AUTHORITY_LOG_B64")
    old_pub = os.environ.get("AIPP_AUTHORITY_PUBKEY")
    old_priv = os.environ.get("AIPP_APPROVER_PRIVATE_KEY")
    os.environ["AIPP_AUTHORITY_LOG_B64"] = env["AIPP_AUTHORITY_LOG_B64"]
    os.environ["AIPP_AUTHORITY_PUBKEY"] = base64.b64encode(public_key).decode("ascii")
    os.environ["AIPP_APPROVER_PRIVATE_KEY"] = base64.b64encode(private_key).decode("ascii")
    try:
        state = request_approval(state, task["id"])
        state = approve_task(state, task["id"])
        state = continue_execution(state, tmp_path)
    finally:
        if old_env is None:
            os.environ.pop("AIPP_AUTHORITY_LOG_B64", None)
        else:
            os.environ["AIPP_AUTHORITY_LOG_B64"] = old_env
        if old_pub is None:
            os.environ.pop("AIPP_AUTHORITY_PUBKEY", None)
        else:
            os.environ["AIPP_AUTHORITY_PUBKEY"] = old_pub
        if old_priv is None:
            os.environ.pop("AIPP_APPROVER_PRIVATE_KEY", None)
        else:
            os.environ["AIPP_APPROVER_PRIVATE_KEY"] = old_priv

    assert state["status"] == "AWAITING_COMPLETION_AUTHORITY"
    verified = state["task_lifecycle"]["NOW"]
    assert verified["id"] == task["id"]
    assert verified["status"] == "VERIFIED"
    assert state["task_lifecycle"]["COMPLETED"] == []
    artifact = json.loads((tmp_path / verified["artifact"]).read_text(encoding="utf-8"))
    assert artifact["external_result"]["action"] == "GITHUB_PROOF_BRANCH"
    assert artifact["external_result"]["verified"] is True
    assert not (tmp_path / "aipp_state.json").exists()
