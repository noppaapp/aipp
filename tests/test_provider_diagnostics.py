import runtime_service


def test_diagnostics_reports_only_provider_presence(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-secret")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("AIPP_SEMANTIC_ANALYSIS", "true")
    monkeypatch.setenv("NOPPA_GDRIVE_FOLDER_ID", "noppa-folder-id")

    response = runtime_service.app.test_client().get(
        "/api/diagnostics",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
    )
    data = response.get_json()

    assert response.status_code == 200
    assert data["providers"] == {
        "gemini": True, "groq": False, "openrouter": True, "claude": False
    }
    assert data["configured_provider_count"] == 2
    assert data["fallback_order"] == ["groq", "openrouter", "gemini", "claude"]
    assert data["semantic_analysis_enabled"] is True
    assert data["noppa_drive_configured"] is True
    serialized = response.get_data(as_text=True)
    for secret in ("runtime-secret", "gemini-secret", "openrouter-secret"):
        assert secret not in serialized


def test_groq_smoke_test_sends_one_small_request_without_scanning_drive(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret")
    calls = []

    class FakeAdapter:
        def execute(self, model, task):
            calls.append((model.model, task))
            return {"findings": [], "proposals": []}

    monkeypatch.setattr(runtime_service, "configured_adapter", lambda provider: FakeAdapter())
    response = runtime_service.app.test_client().post(
        "/api/diagnostics/provider-test/groq",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
        json={},
    )
    data = response.get_json()

    assert response.status_code == 200
    assert data["ok"] is True
    assert data["model"] == "openai/gpt-oss-120b"
    assert len(calls) == 1
    assert calls[0][1]["max_output_tokens"] == 128
    assert calls[0][1]["reasoning_effort"] == "low"
    assert calls[0][1]["json_output"] is True
    assert "JSON" in calls[0][1]["system"]
    assert calls[0][1]["prompt"].startswith("Return this exact empty result object:")
    assert "groq-secret" not in response.get_data(as_text=True)


def test_groq_smoke_test_classifies_permission_403_without_exposing_body(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret")

    class FakeAdapter:
        def execute(self, _model, _task):
            raise runtime_service.ProviderError(
                'AI provider HTTP 403: '
                '{"error":{"message":"Model blocked","type":"permissions_error",'
                '"code":"model_permission_blocked_org"},"secret":"must-not-leak"}'
            )

    monkeypatch.setattr(runtime_service, "configured_adapter", lambda _provider: FakeAdapter())
    response = runtime_service.app.test_client().post(
        "/api/diagnostics/provider-test/groq",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
        json={},
    )
    data = response.get_json()

    assert response.status_code == 502
    assert data["status"] == "MODEL_PERMISSION_BLOCKED"
    assert data["error_code"] == "model_permission_blocked_org"
    assert "must-not-leak" not in response.get_data(as_text=True)



def test_groq_smoke_test_classifies_transport_errors_without_exposing_details(monkeypatch):
    from urllib.error import URLError

    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.setenv("GROQ_API_KEY", "groq-secret")

    class FakeAdapter:
        def execute(self, _model, _task):
            raise runtime_service.ProviderError(
                "AI provider request failed: URLError"
            ) from URLError("private transport detail")

    monkeypatch.setattr(runtime_service, "configured_adapter", lambda _provider: FakeAdapter())
    response = runtime_service.app.test_client().post(
        "/api/diagnostics/provider-test/groq",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
        json={},
    )
    data = response.get_json()

    assert response.status_code == 502
    assert data["status"] == "NETWORK_ERROR"
    assert data["exception_type"] == "ProviderError"
    assert data["cause_type"] == "URLError"
    assert data["error_code"] == "transport_URLError"
    assert "URLError" in data["message"]
    serialized = response.get_data(as_text=True)
    assert "private transport detail" not in serialized
    assert "groq-secret" not in serialized
    assert "runtime-secret" not in serialized

def test_groq_smoke_test_fails_closed_without_runtime_token(monkeypatch):
    monkeypatch.delenv("AIPP_RUNTIME_TOKEN", raising=False)
    response = runtime_service.app.test_client().post(
        "/api/diagnostics/provider-test/groq", json={}
    )
    assert response.status_code == 503


def test_diagnostics_fails_closed_without_runtime_token(monkeypatch):
    monkeypatch.delenv("AIPP_RUNTIME_TOKEN", raising=False)
    response = runtime_service.app.test_client().get("/api/diagnostics")
    assert response.status_code == 503
    assert response.get_json()["ok"] is False


def test_diagnostics_rejects_invalid_runtime_token(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    response = runtime_service.app.test_client().get(
        "/api/diagnostics",
        headers={"X-AIPP-Runtime-Token": "wrong"},
    )
    assert response.status_code == 401


def test_diagnostics_reports_aipp_drive_and_authority_readiness_without_values(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "aipp-folder-id")
    monkeypatch.setenv("NOPPA_GDRIVE_FOLDER_ID", "noppa-folder-id")
    monkeypatch.setenv("AIPP_AUTHORITY_PUBKEY", "public-key-material")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")
    response = runtime_service.app.test_client().get(
        "/api/diagnostics",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["aipp_drive_configured"] is True
    assert data["noppa_drive_configured"] is True
    assert data["authority_gate_configured"] is True
    serialized = response.get_data(as_text=True)
    for secret in ("runtime-secret", "aipp-folder-id", "noppa-folder-id", "public-key-material", "gemini-secret"):
        assert secret not in serialized


def test_diagnostics_reports_missing_aipp_drive_and_authority_readiness(monkeypatch):
    monkeypatch.setenv("AIPP_RUNTIME_TOKEN", "runtime-secret")
    monkeypatch.delenv("GDRIVE_FOLDER_ID", raising=False)
    monkeypatch.delenv("AIPP_AUTHORITY_PUBKEY", raising=False)
    monkeypatch.delenv("NOPPA_GDRIVE_FOLDER_ID", raising=False)
    response = runtime_service.app.test_client().get(
        "/api/diagnostics",
        headers={"X-AIPP-Runtime-Token": "runtime-secret"},
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data["aipp_drive_configured"] is False
    assert data["noppa_drive_configured"] is False
    assert data["authority_gate_configured"] is False


def test_public_health_does_not_expose_oauth_client_fingerprint():
    response = runtime_service.app.test_client().get("/health")

    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    assert "oauth_client_fingerprint" not in response.get_json()
