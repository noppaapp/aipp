import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aipp_authority import is_approved, is_completion_approved, proposal_id, signing_message


def task():
    return {
        "id": "TASK-01",
        "title": "Execution proof",
        "status": "FUTURE",
        "dependency_reason": "-",
    }


def keypair(monkeypatch):
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    return private_key


def signed_row(current, decision, private_key, timestamp="2026-12-02T12:00:00+00:00", approver="operator"):
    pid = current.get("proposal_id") or proposal_id(current)
    message = signing_message(pid, current["id"], decision, timestamp, approver)
    signature = base64.b64encode(private_key.sign(message)).decode("ascii")
    return f"| {pid} | {current['id']} | {decision} | {timestamp} | {approver} | {signature} |"


def test_proposal_id_is_deterministic():
    assert proposal_id(task()) == proposal_id(task())


def test_proposal_id_changes_when_proposal_changes():
    changed = task()
    changed["title"] = "Changed proposal"
    assert proposal_id(task()) != proposal_id(changed)


def test_authority_requires_exact_task_and_proposal(monkeypatch, tmp_path):
    private_key = keypair(monkeypatch)
    current = task()
    log = tmp_path / "AUTHORITY_LOG.md"
    log.write_text("# AUTHORITY_LOG\\n" + signed_row(current, "APPROVED", private_key), encoding="utf-8")
    assert is_approved(log, current)


def test_authority_can_be_verified_from_canonical_drive_text(monkeypatch):
    private_key = keypair(monkeypatch)
    current = task()
    assert is_approved(signed_row(current, "APPROVED", private_key), current)


def test_old_approval_does_not_authorize_changed_proposal(monkeypatch, tmp_path):
    private_key = keypair(monkeypatch)
    current = task()
    changed = task()
    changed["dependency_reason"] = "TASK-00"
    log = tmp_path / "AUTHORITY_LOG.md"
    log.write_text(signed_row(current, "APPROVED", private_key), encoding="utf-8")
    assert not is_approved(log, changed)


def test_completion_requires_matching_signed_completed_decision(monkeypatch):
    private_key = keypair(monkeypatch)
    current = task()
    current["proposal_id"] = proposal_id(current)
    current["status"] = "VERIFIED"
    assert is_completion_approved(signed_row(current, "COMPLETED", private_key), current)


def test_approval_does_not_authorize_completion(monkeypatch):
    private_key = keypair(monkeypatch)
    current = task()
    current["proposal_id"] = proposal_id(current)
    current["status"] = "VERIFIED"
    assert not is_completion_approved(signed_row(current, "APPROVED", private_key), current)


def test_unsigned_authority_is_rejected_without_public_key(monkeypatch):
    monkeypatch.delenv("AIPP_AUTHORITY_PUBKEY", raising=False)
    current = task()
    pid = proposal_id(current)
    unsigned = f"| {pid} | TASK-01 | APPROVED | 2026-12-02T12:00:00Z | human |"
    assert not is_approved(unsigned, current)


def test_invalid_signature_is_rejected(monkeypatch):
    keypair(monkeypatch)
    current = task()
    pid = proposal_id(current)
    forged = f"| {pid} | TASK-01 | APPROVED | 2026-12-02T12:00:00Z | operator | invalid |"
    assert not is_approved(forged, current)
