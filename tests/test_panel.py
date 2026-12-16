import panel.server as panel_server


def test_panel_delegates_commands_to_runtime_without_disk_state(monkeypatch, tmp_path):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        return {
            "ok": True,
            "status": "PROPOSAL_READY",
            "task_lifecycle": {"FUTURE": []},
        }

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    panel_server.JOBS.clear()

    client = panel_server.app.test_client()
    response = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"command": "BAŞLA", "preflight_id": "preflight-test-token"},
    )

    assert response.status_code == 202
    job_id = response.get_json()["job_id"]
    status = client.get(f"/api/jobs/{job_id}", headers={"X-AIPP-Panel-Token": "test-panel-token"})
    assert status.status_code == 200
    assert status.get_json()["data"]["status"] == "PROPOSAL_READY"
    assert calls == [
        (
            "/api/run",
            "POST",
            {"command": "BAŞLA", "task": None, "max_attempts": 3, "force_refresh": False, "preflight_id": "preflight-test-token"},
        )
    ]
    assert not (tmp_path / "aipp_state.json").exists()


def test_panel_forwards_force_refresh_flag(monkeypatch):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        return {"ok": True, "status": "PROPOSAL_READY"}

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    panel_server.JOBS.clear()

    client = panel_server.app.test_client()
    response = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"command": "BAŞLA", "force_refresh": True},
    )

    assert response.status_code == 202
    assert calls[0][2]["force_refresh"] is True


def test_panel_preserves_runtime_error_status(monkeypatch):
    def fake_runtime_request(path, method="GET", payload=None):
        raise panel_server.RuntimeRequestError(
            409,
            {"ok": False, "error": "No task in NOW state"},
        )

    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")

    client = panel_server.app.test_client()
    response = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"command": "CONTINUE", "task": "TASK-01"},
    )

    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "error": "No task in NOW state",
    }


def test_panel_config_status_exposes_configuration_without_secrets(monkeypatch):
    monkeypatch.setattr(panel_server, "RUNTIME_URL", "https://runtime.example")
    monkeypatch.setattr(panel_server, "RUNTIME_TOKEN", "test-runtime-token")
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")

    client = panel_server.app.test_client()
    response = client.get("/api/config-status", headers={"X-AIPP-Panel-Token": "test-panel-token"})

    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert data["runtime_url_configured"] is True
    assert data["runtime_token_configured"] is True
    assert data["panel_token_configured"] is True
    assert data["runtime_token_fingerprint"] == panel_server.fingerprint("test-runtime-token")
    assert "test-runtime-token" not in response.get_data(as_text=True)


def test_operator_api_fails_closed_when_panel_token_is_missing(monkeypatch):
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "")
    client = panel_server.app.test_client()

    status = client.get("/api/status")
    command = client.post("/api/command", json={"command": "BAŞLA"})
    config = client.get("/api/config-status")

    assert status.status_code == 503
    assert command.status_code == 503
    assert config.status_code == 503
    assert "not configured" in status.get_json()["error"]


def test_operator_api_rejects_missing_or_invalid_panel_token(monkeypatch):
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "expected-secret")
    client = panel_server.app.test_client()

    missing = client.get("/api/status")
    invalid = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "wrong-secret"},
        json={"command": "BAŞLA"},
    )

    assert missing.status_code == 401
    assert invalid.status_code == 401

def test_panel_surfaces_runtime_job_failure_reason(monkeypatch):
    import time

    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method))
        if path == "/api/run":
            return {"ok": True, "job_id": "runtime-job-1", "status": "RUNNING"}
        if path == "/api/jobs/runtime-job-1":
            return {
                "ok": False,
                "job_id": "runtime-job-1",
                "status": "FAILED",
                "data": {"ok": False, "error": "Drive state write failed"},
            }
        raise AssertionError(f"Unexpected runtime request: {path}")

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    panel_server.JOBS.clear()

    client = panel_server.app.test_client()
    started = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"command": "BAŞLA"},
    )
    job_id = started.get_json()["job_id"]
    status = client.get(
        f"/api/jobs/{job_id}",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
    )

    assert started.status_code == 202
    assert status.status_code == 502
    assert status.get_json()["error"] == "Drive state write failed"
    assert calls == [("/api/run", "POST"), ("/api/jobs/runtime-job-1", "GET")]


def test_panel_groq_provider_test_proxies_one_request_and_requires_auth(monkeypatch):
    calls = []
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        return {"ok": True, "provider": "groq", "status": "CONNECTED"}

    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    client = panel_server.app.test_client()
    denied = client.post("/api/provider-test/groq", json={})
    allowed = client.post(
        "/api/provider-test/groq",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={},
    )

    assert denied.status_code == 401
    assert allowed.status_code == 200
    assert allowed.get_json()["status"] == "CONNECTED"
    assert calls == [("/api/diagnostics/provider-test/groq", "POST", {})]


def test_panel_inventory_requires_panel_authentication(monkeypatch):
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    response = panel_server.app.test_client().get("/api/inventory")
    assert response.status_code == 401


def test_panel_inventory_proxies_runtime_and_returns_download(monkeypatch):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method))
        return {"ok": True, "mode": "READ_ONLY_METADATA", "total_items": 3}

    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    response = panel_server.app.test_client().get(
        "/api/inventory",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
    )

    assert response.status_code == 200
    assert response.get_json()["mode"] == "READ_ONLY_METADATA"
    assert "attachment" in response.headers["Content-Disposition"]
    assert calls == [("/api/inventory", "GET")]



def test_panel_has_read_only_drive_inventory_download_control():
    from pathlib import Path

    html = (Path(panel_server.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    assert 'id="driveInventoryCard"' in html
    assert 'onclick="downloadInventory()"' in html
    assert 'id="providerTestCard"' in html
    assert 'onclick="testGroq()"' in html
    assert "api/provider-test/groq" in html
    assert "api/inventory" in html


def test_panel_blocks_approval_for_review_only_project_boot_proposals():
    from pathlib import Path

    html = (Path(panel_server.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    assert "function isReviewOnlyProposal(p)" in html
    assert "actionable_untracked_idea" in html
    assert "p?.change_action" in html
    assert "intel.project_semantic?.NOPPA" in html
    assert "YAPAY ZEKÂ ANALİZİ TAMAMLANMADI" in html
    assert "if(isReviewOnlyProposal(currentProposal)){showReview();return;}" in html
    assert "AIPP bu kaydı onaylatmaz veya otomatik değiştirmez." in html
    assert "İNCELEME GEREKİYOR" in html


def test_panel_exposes_separate_non_actionable_pilot_controls():
    from pathlib import Path

    html = (Path(panel_server.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    assert 'id="pilotPreflightBtn"' in html
    assert 'onclick="runPreflight(\'PILOT\')"' in html
    assert 'id="pilotStartBtn"' in html
    assert 'onclick="run(\'PILOT\')"' in html
    assert "currentPilotPreflightId" in html
    assert "drive_writes_performed" in html or "Drive oturum kaydı yazılmayacak" in html
    assert "function renderPilotOutcome(data)" in html
    assert "PİLOT KISMEN BAŞARILI" in html
    assert "PİLOT SONUCU DOĞRULANAMADI" in html
    assert "document.getElementById('status').textContent='PİLOT TAMAMLANDI';" not in html


def test_panel_readiness_uses_truthful_drive_and_authority_labels():
    from pathlib import Path

    html = (Path(panel_server.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    assert "readiness.aipp_drive_configured" in html
    assert "readiness.noppa_drive_configured" in html
    assert "readiness.authority_gate_configured" in html
    assert "AIPP Drive tanımlı" in html
    assert "Noppa Drive tanımlı" in html
    assert "Yetki anahtarı tanımlı" in html
    assert "Noppa Drive bağlı" not in html


def test_panel_routes_pilot_preflight_to_runtime_pilot_mode(monkeypatch):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        return {"ok": True, "preflight_purpose": "PILOT", "preflight_id": "pilot-token"}

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    panel_server.JOBS.clear()

    client = panel_server.app.test_client()
    response = client.post(
        "/api/preflight",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"mode": "PILOT"},
    )
    job_id = response.get_json()["job_id"]
    completed = client.get(
        f"/api/jobs/{job_id}",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
    )

    assert response.status_code == 202
    assert completed.status_code == 200
    assert completed.get_json()["data"]["preflight_purpose"] == "PILOT"
    assert calls == [("/api/preflight?mode=PILOT", "GET", None)]


def test_panel_routes_pilot_command_as_background_job(monkeypatch):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        if path == "/api/run":
            return {"ok": True, "job_id": "runtime-pilot-job", "status": "RUNNING"}
        if path == "/api/jobs/runtime-pilot-job":
            return {"ok": True, "status": "COMPLETED", "data": {"ok": True, "pilot_only": True}}
        raise AssertionError(f"Unexpected runtime request: {path}")

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    panel_server.JOBS.clear()

    client = panel_server.app.test_client()
    response = client.post(
        "/api/command",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
        json={"command": "PILOT", "preflight_id": "pilot-token"},
    )

    assert response.status_code == 202
    assert calls[0][0:2] == ("/api/run", "POST")
    assert calls[0][2]["command"] == "PILOT"
    assert calls[0][2]["preflight_id"] == "pilot-token"


def test_panel_preflight_requires_auth_and_runs_as_background_job(monkeypatch):
    calls = []

    def fake_runtime_request(path, method="GET", payload=None):
        calls.append((path, method, payload))
        return {
            "ok": True,
            "mode": "READ_ONLY_DRIVE_CONTENT_PREFLIGHT",
            "ai_provider_requests_sent": 0,
        }

    class ImmediateThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(panel_server.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(panel_server, "runtime_request", fake_runtime_request)
    monkeypatch.setattr(panel_server, "PANEL_TOKEN", "test-panel-token")
    panel_server.JOBS.clear()
    client = panel_server.app.test_client()

    unauthorized = client.post("/api/preflight")
    authorized = client.post(
        "/api/preflight",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
    )

    assert unauthorized.status_code == 401
    assert authorized.status_code == 202
    job_id = authorized.get_json()["job_id"]
    completed = client.get(
        f"/api/jobs/{job_id}",
        headers={"X-AIPP-Panel-Token": "test-panel-token"},
    )
    assert completed.status_code == 200
    assert completed.get_json()["data"]["ai_provider_requests_sent"] == 0
    assert calls == [("/api/preflight", "GET", None)]
