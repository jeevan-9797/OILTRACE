"""Explicit Local-Only Jury Demonstration Runner (No Production Supabase Writes).

Starts BOTH:
  1. Local FastAPI backend (real YOLO11n-seg TRAIN2 + authoritative 596-row DARTIS metadata
     + deterministic oc-0001 synthetic demo scenario) backed by an isolated in-memory store.
  2. Local static HTTP server serving the OILTRACE dashboard (`index.html` + `public/demo/oc-0001.jpg`)
     pointed automatically at the local FastAPI instance.

NEVER silently used in production; intended strictly for local jury demonstrations
when Render or Supabase connectivity is unavailable or slow.
"""

import argparse
import functools
import http.server
import os
from pathlib import Path
import sys
import threading

os.environ.setdefault("SUPABASE_URL", "https://local-demo.supabase.invalid")
os.environ.setdefault("SUPABASE_KEY", "local-demo-only-not-production")

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "Backend"
SCRIPT_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import uvicorn

import app.core.database as db_mod
import app.api.routes.attribution as attr_route
import app.api.routes.drift as drift_route
import app.api.routes.health as health_route
import app.api.routes.spill_details as details_route
import app.api.routes.vessels as vessels_route
import app.services.spill_detection_service as detect_svc
from app.main import app
from in_memory_store import InMemorySupabaseStore


def make_ui_handler(root_dir: Path, api_port: int):
    class LocalDemoHandler(http.server.SimpleHTTPRequestHandler):
        def translate_path(self, path: str) -> str:
            clean = path.split("?", 1)[0].split("#", 1)[0]
            if clean.startswith("/demo/"):
                return str(root_dir / "public" / clean.lstrip("/"))
            return super().translate_path(path)

        def do_GET(self):
            clean = self.path.split("?", 1)[0]
            if clean in ("/", "/index.html"):
                html_path = root_dir / "index.html"
                html = html_path.read_text(encoding="utf-8")
                inject = f"<script>window.__OILTRACE_API_BASE_URL__ = 'http://127.0.0.1:{api_port}';</script>"
                html = html.replace("</head>", f"  {inject}\n</head>", 1)
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def log_message(self, format, *args):
            pass

    return functools.partial(LocalDemoHandler, directory=str(root_dir))


def main():
    parser = argparse.ArgumentParser(description="Run OILTRACE local-only demo fallback server.")
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--ui-port", type=int, default=5173)
    args = parser.parse_args()

    # Bind isolated in-memory store strictly inside this explicit local demo script
    store = InMemorySupabaseStore()
    for mod in (db_mod, detect_svc, details_route, attr_route, drift_route, vessels_route, health_route):
        mod.supabase = store

    handler_cls = make_ui_handler(REPO_ROOT, args.api_port)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", args.ui_port), handler_cls)
    ui_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    ui_thread.start()

    print("============================================================")
    print("OILTRACE 2.0 LOCAL-ONLY DEMONSTRATION MODE (ISOLATED STORE)")
    print(f"Dashboard URL : http://127.0.0.1:{args.ui_port}/")
    print(f"Backend API   : http://127.0.0.1:{args.api_port}/health")
    print("Persistence   : Isolated in-memory store (no prod DB writes)")
    print("============================================================")

    try:
        uvicorn.run(app, host="127.0.0.1", port=args.api_port, log_level="info")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()
