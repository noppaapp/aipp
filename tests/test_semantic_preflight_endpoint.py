import runtime_service


def test_preflight_reads_drive_but_never_calls_ai_or_writes(monkeypatch):
    documents_by_folder = {
        "aipp-folder": [{"name": "large.txt", "text": "A" * 15000}],
        "noppa-folder": [{"name": "small.txt", "text": "B" * 200}],
    }
    monkeypatch.setattr(runtime_service, "_require_runtime_token", lambda body=None: None)
    monkeypatch.setattr(runtime_service, "get_access_token", lambda: "test-drive-token")
    monkeypatch.setattr(runtime_service, "list_workspace_tree", lambda token, folder: [])
    monkeypatch.setattr(
        runtime_service,
        "discover_task_candidates",
        lambda token, folder, include_content, files, cache: (
            [], documents_by_folder[folder],
            {"files_scanned": len(documents_by_folder[folder]),
             "documents_read": len(documents_by_folder[folder]),
             "documents_unreadable": 0},
        ),
    )
    monkeypatch.setattr(runtime_service, "analyze_with_ai", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("AI must not run")))
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "aipp-folder")
    monkeypatch.setenv("NOPPA_GDRIVE_FOLDER_ID", "noppa-folder")
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "configured")
    monkeypatch.setenv("GROQ_API_KEY", "configured")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    response = runtime_service.app.test_client().get("/api/preflight")

    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert data["mode"] == "READ_ONLY_DRIVE_CONTENT_PREFLIGHT"
    assert data["ai_provider_requests_sent"] == 0
    assert data["drive_writes_performed"] is False
    assert data["document_content_persisted"] is False
    assert len(data["provider_candidates"]) == 3
    assert [item["chunk_count"] for item in data["workspaces"]] == [2, 1]
    assert data["totals"]["logical_model_calls"] == 5
    assert isinstance(data["preflight_id"], str) and data["preflight_id"]
    assert data["preflight_id"] in runtime_service._SEMANTIC_PREFLIGHTS
    assert "A" * 50 not in response.get_data(as_text=True)


def test_pilot_preflight_is_one_batch_per_workspace_and_binds_token_mode(monkeypatch):
    documents_by_folder = {
        "aipp-folder": [{"name": "large.txt", "text": "A" * 25000}],
        "noppa-folder": [{"name": "large.txt", "text": "B" * 25000}],
    }
    monkeypatch.setattr(runtime_service, "_require_runtime_token", lambda body=None: None)
    monkeypatch.setattr(runtime_service, "get_access_token", lambda: "test-drive-token")
    monkeypatch.setattr(runtime_service, "list_workspace_tree", lambda token, folder: [])
    monkeypatch.setattr(
        runtime_service, "discover_task_candidates",
        lambda token, folder, include_content, files, cache: (
            [], documents_by_folder[folder],
            {"files_scanned": 1, "documents_read": 1, "documents_unreadable": 0},
        ),
    )
    monkeypatch.setattr(runtime_service, "analyze_with_ai", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("AI must not run during preflight")))
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "aipp-folder")
    monkeypatch.setenv("NOPPA_GDRIVE_FOLDER_ID", "noppa-folder")
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "configured")
    monkeypatch.setenv("GROQ_API_KEY", "configured")
    runtime_service._SEMANTIC_PREFLIGHTS.clear()

    response = runtime_service.app.test_client().get("/api/preflight?mode=PILOT")

    assert response.status_code == 200
    data = response.get_json()
    assert data["preflight_purpose"] == "PILOT"
    assert data["pilot_max_batches"] == 1
    assert data["ai_provider_requests_sent"] == 0
    assert data["drive_writes_performed"] is False
    assert data["totals"]["logical_model_calls"] == 2
    expected_upper_bound = runtime_service.build_semantic_pilot_call_plan(3, len(data["provider_candidates"]))["provider_attempt_upper_bound"] * 2
    assert data["totals"]["provider_attempt_upper_bound"] == expected_upper_bound
    assert all(item["plan"]["pilot_batch_count"] == 1 for item in data["workspaces"])
    record = runtime_service._SEMANTIC_PREFLIGHTS[data["preflight_id"]]
    assert record["mode"] == "PILOT"


def test_preflight_requires_runtime_authentication(monkeypatch):
    monkeypatch.setattr(
        runtime_service,
        "_require_runtime_token",
        lambda body=None: (runtime_service.jsonify({"ok": False, "error": "unauthorized"}), 401),
    )

    response = runtime_service.app.test_client().get("/api/preflight")

    assert response.status_code == 401
    assert response.get_json()["ok"] is False


def test_execute_run_blocks_basta_without_preflight_before_runner(monkeypatch):
    monkeypatch.setattr(runtime_service, "_load_session_state", lambda: None)
    monkeypatch.setattr(
        runtime_service,
        "_run_aipp",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("AI runner must not start without preflight")
        ),
    )

    with runtime_service.app.test_request_context("/api/run", method="POST"):
        response, status_code = runtime_service._execute_run({"command": "BAŞLA"})

    assert status_code == 409
    assert response.get_json()["status"] == "PREFLIGHT_REQUIRED"
    assert response.get_json()["ai_provider_requests_sent"] == 0


def test_semantic_preflight_token_is_single_use_and_fingerprint_bound(monkeypatch):
    import time
    import pytest

    documents = [{"name": "spec.md", "text": "approved source snapshot"}]
    token = "one-time-token"
    monkeypatch.setenv("GEMINI_API_KEY", "configured")
    monkeypatch.setattr(runtime_service, "_SEMANTIC_PREFLIGHTS", {
        token: {
            "created_at": time.time(),
            "model_signature": runtime_service._semantic_model_signature(),
            "workspace_fingerprints": {
                "AIPP": runtime_service._documents_fingerprint(documents)
            },
        }
    })

    claimed = runtime_service._claim_semantic_preflight(token)
    assert claimed["workspace_fingerprints"]["AIPP"] == runtime_service._documents_fingerprint(documents)

    with pytest.raises(runtime_service.SemanticPreflightRequired):
        runtime_service._claim_semantic_preflight(token)

    with pytest.raises(runtime_service.SemanticPreflightRequired):
        runtime_service._validate_preflight_documents(
            claimed, "AIPP", [{"name": "spec.md", "text": "changed after preflight"}]
        )


def test_preflight_token_cannot_be_reused_across_full_and_pilot_modes(monkeypatch):
    import time
    import pytest

    token = "mode-bound-token"
    monkeypatch.setenv("GEMINI_API_KEY", "configured")
    monkeypatch.setattr(runtime_service, "_SEMANTIC_PREFLIGHTS", {
        token: {
            "created_at": time.time(),
            "mode": "PILOT",
            "model_signature": runtime_service._semantic_model_signature(),
            "workspace_fingerprints": {},
        }
    })

    with pytest.raises(runtime_service.SemanticPreflightRequired, match="modu"):
        runtime_service._claim_semantic_preflight(token, expected_mode="FULL")

    claimed = runtime_service._claim_semantic_preflight(token, expected_mode="PILOT")
    assert claimed["mode"] == "PILOT"


def test_pilot_command_is_non_persistent_and_requires_pilot_preflight(monkeypatch):
    captured = {}
    monkeypatch.setattr(runtime_service, "_claim_semantic_preflight", lambda token, expected_mode="FULL": {"mode": expected_mode})
    monkeypatch.setattr(runtime_service, "_run_aipp", lambda *args, **kwargs: (
        captured.update(kwargs) or 0,
        {"status": "PILOT_PARTIAL", "task_lifecycle": {"NOW": None, "FUTURE": []}},
        '{"status":"PILOT_PARTIAL"}',
        "",
    ))
    monkeypatch.setattr(runtime_service, "_save_session_state", lambda payload: (_ for _ in ()).throw(AssertionError("pilot must not save local session state")))
    monkeypatch.setattr(runtime_service, "write_session_state", lambda *args: (_ for _ in ()).throw(AssertionError("pilot must not write Drive session state")))
    monkeypatch.setattr(runtime_service, "_oauth_client_fingerprint", lambda: "test")

    with runtime_service.app.test_request_context("/api/run", method="POST"):
        response, status_code = runtime_service._execute_run({
            "command": "PILOT",
            "preflight_id": "pilot-token",
        })

    data = response.get_json()
    assert status_code == 200
    assert data["pilot_only"] is True
    assert data["drive_writes_performed"] is False
    assert captured["semantic_pilot"] is True
    assert captured["reset_session_state"] is True
    assert captured["preflight_record"]["mode"] == "PILOT"


def test_drive_context_fails_closed_before_drive_access_without_preflight(monkeypatch):
    import pytest

    monkeypatch.setattr(
        runtime_service,
        "get_access_token",
        lambda: (_ for _ in ()).throw(AssertionError("Drive must not be read")),
    )

    with pytest.raises(runtime_service.SemanticPreflightRequired):
        runtime_service._drive_context(include_ai=True)


def test_preflight_token_expires_and_model_registry_change_invalidates_it(monkeypatch):
    import time
    import pytest

    monkeypatch.setattr(runtime_service, "_SEMANTIC_PREFLIGHTS", {
        "expired": {
            "created_at": time.time() - runtime_service._SEMANTIC_PREFLIGHT_TTL_SECONDS - 1,
            "model_signature": runtime_service._semantic_model_signature(),
            "workspace_fingerprints": {},
        }
    })
    with pytest.raises(runtime_service.SemanticPreflightRequired, match="süresi doldu"):
        runtime_service._claim_semantic_preflight("expired")

    monkeypatch.setenv("GEMINI_API_KEY", "configured-after-preflight")
    monkeypatch.setattr(runtime_service, "_SEMANTIC_PREFLIGHTS", {
        "changed-models": {
            "created_at": time.time(),
            "model_signature": runtime_service._semantic_model_signature(models=()),
            "workspace_fingerprints": {},
        }
    })
    with pytest.raises(runtime_service.SemanticPreflightRequired, match="yapılandırması"):
        runtime_service._claim_semantic_preflight("changed-models")

def test_runtime_restart_invalidates_in_memory_preflight_and_requires_refresh(monkeypatch):
    import pytest

    # A fresh Runtime process starts with an empty in-memory token registry.
    # Simulate that boundary without writing any token or document data.
    monkeypatch.setattr(runtime_service, "_SEMANTIC_PREFLIGHTS", {})

    with pytest.raises(
        runtime_service.SemanticPreflightRequired,
        match="Runtime yeniden başladı",
    ):
        runtime_service._claim_semantic_preflight("pre-restart-token", expected_mode="PILOT")
\n