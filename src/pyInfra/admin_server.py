"""Optional read-only HTTP admin server."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


INDEX_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>pyInfra Admin</title>
  <style>
    body { font-family: ui-monospace, Consolas, monospace; margin: 2rem; background: #f7f3ea; color: #1d2521; }
    h1 { font-size: 2rem; }
    pre { background: #101815; color: #d6f5df; padding: 1rem; border-radius: 10px; overflow: auto; }
    button { padding: .5rem .8rem; margin-right: .5rem; border: 1px solid #1d2521; background: #e7c66b; }
  </style>
</head>
<body>
  <h1>pyInfra Admin</h1>
  <p>Read-only single-node runtime snapshot.</p>
  <button onclick="load('/snapshot')">Snapshot</button>
  <button onclick="load('/health')">Health</button>
  <button onclick="load('/queues')">Queues</button>
  <button onclick="load('/outbox')">Outbox</button>
  <button onclick="load('/schedules')">Schedules</button>
  <pre id="output">loading...</pre>
  <script>
    async function load(path) {
      const response = await fetch(path);
      document.getElementById('output').textContent = JSON.stringify(await response.json(), null, 2);
    }
    load('/snapshot');
  </script>
</body>
</html>
"""


def _jsonable(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


class AdminHTTPServer:
    """Manage one read-only admin HTTP server for an Infra instance."""

    def __init__(self, infra, *, host: str = "127.0.0.1", port: int = 8765) -> None:
        self._infra = infra
        self._host = host
        self._port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.running:
            return
        infra = self._infra

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                try:
                    if parsed.path in {"/", "/ui"}:
                        payload = INDEX_HTML.encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    body = self._route(parsed.path, query)
                    payload = json.dumps(_jsonable(body), sort_keys=True).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except KeyError:
                    self.send_error(404, "Not found")
                except Exception as exc:
                    payload = json.dumps({"error": repr(exc)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            def log_message(self, format: str, *args) -> None:
                return

            def _route(self, path: str, query: dict[str, list[str]]):
                if path == "/health":
                    return infra.health()
                if path == "/snapshot":
                    return infra.admin.snapshot()
                if path == "/queues":
                    return {"queues": infra.admin.list_queues()}
                if path == "/jobs":
                    queue = query.get("queue", [None])[0]
                    status = query.get("status", [None])[0]
                    limit = int(query.get("limit", ["100"])[0])
                    return {"jobs": infra.admin.list_jobs(queue=queue, status=status, limit=limit)}
                if path == "/outbox":
                    status = query.get("status", [None])[0]
                    limit = int(query.get("limit", ["100"])[0])
                    return {"outbox": infra.admin.list_outbox(status=status, limit=limit)}
                if path == "/schedules":
                    return {"schedules": infra.admin.list_schedules()}
                if path == "/exports":
                    return {
                        "domains": [
                            "kv",
                            "jobs",
                            "outbox",
                            "idempotency",
                            "scheduler",
                            "event_log",
                            "audit",
                            "metrics",
                            "rate_limits",
                        ]
                    }
                raise KeyError(path)

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._host, self._port = self._server.server_address
        self._thread = threading.Thread(name="pyInfra-admin-http", target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self._server = None
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, object]:
        return {"running": self.running, "host": self._host, "port": self._port}
