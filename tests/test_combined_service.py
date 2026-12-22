from werkzeug.test import Client
from werkzeug.wrappers import Response

import combined_service


def test_combined_service_serves_panel_at_root():
    response = Client(combined_service.app, Response).get("/health")

    assert response.status_code == 200
    assert response.json["panel"] == "AIPP Control Panel"


def test_combined_service_mounts_runtime_without_public_proxy():
    response = Client(combined_service.app, Response).get("/runtime/health")

    assert response.status_code == 200
    assert response.json["ok"] is True
