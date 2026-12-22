"""Run the AIPP panel and runtime in one Render web service.

The panel calls the runtime through loopback, avoiding a public cross-service
request and keeping the runtime token server-side.
"""
import importlib
import os

from werkzeug.middleware.dispatcher import DispatcherMiddleware

port = os.environ.get("PORT", "10000")
local_runtime_url = f"http://127.0.0.1:{port}/runtime"
os.environ["AIPP_RUNTIME_URL"] = local_runtime_url

runtime_app = importlib.import_module("runtime_service").app
panel_module = importlib.import_module("panel.server")
panel_module.RUNTIME_URL = local_runtime_url
panel_app = panel_module.app

app = DispatcherMiddleware(panel_app, {"/runtime": runtime_app})
