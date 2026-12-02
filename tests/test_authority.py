from aipp_authority import is_approved, is_completion_approved, proposal_id


def task():
    return {
        "id": "TASK-01",
        "title": "Execution proof",
        "status": "FUTURE",
        "dependency_reason": "-",
    }


def authority_text(pid):
    return (
        "# AUTHORITY_LOG\n\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Note |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        f"| {pid} | TASK-01 | APPROVED | 2026-08-25T00:00:00Z | human |\n"
    )


def test_proposal_id_is_deterministic():
    assert proposal_id(task()) == proposal_id(task())


def test_proposal_id_changes_when_proposal_changes():
    changed = task()
    changed["title"] = "Changed proposal"
    assert proposal_id(task()) != proposal_id(changed)


def test_authority_requires_exact_task_and_proposal(tmp_path):
    current = task()
    pid = proposal_id(current)
    log = tmp_path / "AUTHORITY_LOG.md"
    log.write_text(authority_text(pid), encoding="utf-8")
    assert is_approved(log, current)


def test_authority_can_be_verified_from_canonical_drive_text():
    current = task()
    pid = proposal_id(current)
    assert is_approved(authority_text(pid), current)


def test_old_approval_does_not_authorize_changed_proposal(tmp_path):
    current = task()
    pid = proposal_id(current)
    changed = task()
    changed["dependency_reason"] = "TASK-00"
    log = tmp_path / "AUTHORITY_LOG.md"
    log.write_text(authority_text(pid), encoding="utf-8")
    assert not is_approved(log, changed)



def test_completion_requires_matching_completed_decision():
    current = task()
    pid = proposal_id(current)
    current["proposal_id"] = pid
    current["status"] = "VERIFIED"
    log = (
        "# AUTHORITY_LOG\n\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Note |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        f"| {pid} | TASK-01 | COMPLETED | 2026-10-18T00:00:00Z | human |\n"
    )
    assert is_completion_approved(log, current)


def test_approval_does_not_authorize_completion():
    current = task()
    pid = proposal_id(current)
    current["proposal_id"] = pid
    current["status"] = "VERIFIED"
    assert not is_completion_approved(authority_text(pid), current)


def test_signed_authority_requires_valid_ed25519_signature(monkeypatch):
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from aipp_authority import signing_message

    current = task()
    pid = proposal_id(current)
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    timestamp = "2026-12-02T12:00:00+00:00"
    approver = "operator"
    message = signing_message(pid, current["id"], "APPROVED", timestamp, approver)
    signature = base64.b64encode(private_key.sign(message)).decode("ascii")
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    signed_log = (
        "# AUTHORITY_LOG\\n"
        "| Proposal ID | Task ID | Decision | Timestamp | Approver | Signature |\\n"
        f"| {pid} | TASK-01 | APPROVED | {timestamp} | {approver} | {signature} |\\n"
    )
    assert is_approved(signed_log, current)
    assert not is_approved(signed_log.replace(signature, "invalid"), current)


def test_unsigned_authority_row_is_rejected_when_public_key_is_configured(monkeypatch):
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    current = task()
    pid = proposal_id(current)
    public_key = Ed25519PrivateKey.generate().public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", base64.b64encode(public_key).decode("ascii"))
    assert not is_approved(authority_text(pid), current)
