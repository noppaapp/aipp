"""Run the AIPP panel and runtime in one Render web service.

The panel calls the runtime through loopback, avoiding a public cross-service
request and keeping the runtime token server-side.
"""
import os

port = os.environ.get("PORT", "10000")
os.environ["AIPP_RUNTIME_URL"] = f"http://127.0.0.1:{port}/runtime"

from runtime_service import app as runtime_app
from panel.server import app as panel_app
from werkzeug.middleware.dispatcher import DispatcherMiddleware

app = DispatcherMiddleware(panel_app, {"/runtime": runtime_app})
