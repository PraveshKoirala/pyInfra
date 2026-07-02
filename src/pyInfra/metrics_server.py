"""Prometheus-compatible /metrics HTTP endpoint.

Exposes pyInfra runtime state as Prometheus text format (exposition format 0.0.4).
Start with ``infra.start_metrics_server(port=9090)``.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .admin_server import bearer_authorized


def _sanitize(name: str) -> str:
    """Convert arbitrary string to a valid Prometheus metric name."""
    out = []
    for ch in name:
        out.append(ch if ch.isalnum() or ch == "_" else "_")
    return "".join(out)


def _labels(tags: dict) -> str:
    if not tags:
        return ""
    parts = [f'{_sanitize(k)}="{v}"' for k, v in sorted(tags.items())]
    return "{" + ",".join(parts) + "}"


def _build_text(infra) -> str:
    lines: list[str] = []

    def emit(name: str, help_text: str, type_: str, samples: list[tuple]):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {type_}")
        for label_str, value in samples:
            lines.append(f"{name}{label_str} {value}")

    # --- queue depths ---
    queue_samples = [
        (_labels({"queue": q}), depth)
        for q, depth in infra._queue_depths().items()
    ]
    emit("pyinfra_queue_depth", "Queued jobs by queue.", "gauge", queue_samples)

    # --- job counts by status ---
    from .domains.jobs.records import QUEUED, CLAIMED, SUCCEEDED, FAILED, DEAD, CANCELLED
    all_jobs = infra.jobs.list(limit=100_000)
    status_counts: dict[str, int] = {}
    for job in all_jobs:
        status_counts[job.status] = status_counts.get(job.status, 0) + 1
    emit(
        "pyinfra_jobs_total",
        "Total job count by status.",
        "gauge",
        [(_labels({"status": s}), status_counts.get(s, 0)) for s in [QUEUED, CLAIMED, SUCCEEDED, FAILED, DEAD, CANCELLED]],
    )

    # --- outbox ---
    outbox_pending = len(infra.outbox.list(status="pending", limit=100_000))
    emit("pyinfra_outbox_pending", "Outbox items pending delivery.", "gauge", [("", outbox_pending)])

    # --- flush lag ---
    flush_status = infra.flush_status()
    emit(
        "pyinfra_pending_writes",
        "Eventual writes not yet flushed to SQLite.",
        "gauge",
        [("", flush_status["pending_writes"])],
    )

    # --- storage ---
    storage = infra.storage_status()
    emit("pyinfra_db_bytes", "SQLite database file size in bytes.", "gauge", [("", storage["db_bytes"])])
    emit("pyinfra_wal_bytes", "SQLite WAL file size in bytes.", "gauge", [("", storage["wal_bytes"])])

    # --- schedules ---
    emit("pyinfra_schedules", "Defined schedules.", "gauge", [("", len(infra.scheduler.list()))])

    # --- workflows ---
    workflows = infra.workflows.list(limit=100_000)
    wf_counts: dict[str, int] = {}
    for run in workflows:
        wf_counts[run.status] = wf_counts.get(run.status, 0) + 1
    from .domains.workflows.records import RUNNING, SLEEPING, WAITING, COMPLETED, FAILED as WF_FAILED
    emit(
        "pyinfra_workflow_runs",
        "Workflow runs by status.",
        "gauge",
        [(_labels({"status": s}), wf_counts.get(s, 0)) for s in [RUNNING, SLEEPING, WAITING, COMPLETED, WF_FAILED]],
    )

    # --- feature flags ---
    try:
        all_flags = infra.flags.list()
        flags_total = len(all_flags)
        flags_enabled = sum(1 for f in all_flags if f["enabled"])
        emit("pyinfra_flags_total", "Total feature flags defined.", "gauge", [("", flags_total)])
        emit("pyinfra_flags_enabled_total", "Feature flags currently enabled.", "gauge", [("", flags_enabled)])
    except Exception:
        pass

    # --- sessions ---
    try:
        emit("pyinfra_sessions_active_total", "Active (non-expired) sessions.", "gauge",
             [("", infra.sessions.count_active())])
    except Exception:
        pass

    # --- counters ---
    try:
        counters_total = len(infra.counters._values)
        emit("pyinfra_counters_total", "Number of named counters.", "gauge", [("", counters_total)])
    except Exception:
        pass

    # --- leaderboard ---
    try:
        boards = infra.ranks.boards()
        emit("pyinfra_leaderboard_boards_total", "Number of leaderboard boards.", "gauge", [("", len(boards))])
    except Exception:
        pass

    # --- app config ---
    try:
        appconfig_keys = len(infra.appconfig._cache)
        emit("pyinfra_appconfig_keys_total", "Number of app config keys.", "gauge", [("", appconfig_keys)])
    except Exception:
        pass

    # --- vault ---
    try:
        row = infra._store.execute("SELECT COUNT(*) as cnt FROM vault_entries").fetchone()
        vault_entries = row["cnt"] if row else 0
        emit("pyinfra_vault_entries_total", "Number of encrypted vault entries.", "gauge",
             [("", vault_entries)])
    except Exception:
        pass

    # --- search ---
    try:
        with infra._orchestrator.command():
            rows = infra._store.execute(
                "SELECT collection, COUNT(*) as cnt FROM search_docs GROUP BY collection"
            ).fetchall()
        collections = {row["collection"]: row["cnt"] for row in rows}
        emit("pyinfra_search_collections_total", "Number of search collections.", "gauge",
             [("", len(collections))])
        for coll, cnt in collections.items():
            emit("pyinfra_search_docs", "Documents in a search collection.", "gauge",
                 [(_labels({"collection": coll}), cnt)])
    except Exception:
        pass

    # --- docs (document store) ---
    try:
        with infra._orchestrator.command():
            rows = infra._store.execute(
                "SELECT collection, COUNT(*) as cnt FROM documents GROUP BY collection"
            ).fetchall()
        collections = {row["collection"]: row["cnt"] for row in rows}
        emit("pyinfra_docs_collections_total", "Number of document collections.", "gauge",
             [("", len(collections))])
        for coll, cnt in collections.items():
            emit("pyinfra_docs", "Documents in a collection.", "gauge",
                 [(_labels({"collection": coll}), cnt)])
    except Exception:
        pass

    # --- changes (CDC feed) ---
    try:
        emit("pyinfra_changes_seq", "Latest assigned change-feed sequence.", "gauge",
             [("", infra.changes.latest_seq())])
        emit("pyinfra_changes_subscribers", "Live change-feed subscribers.", "gauge",
             [("", infra.changes.subscriber_count())])
    except Exception:
        pass

    # --- circuit breaker ---
    try:
        from .domains.circuit.api import CLOSED, OPEN, HALF_OPEN
        _state_map = {CLOSED: 0, OPEN: 1, HALF_OPEN: 2}
        for circuit_name, state_dict in infra.circuit._circuits.items():
            label_str = _labels({"circuit": circuit_name})
            emit("pyinfra_circuit_state",
                 "Circuit state: 0=closed 1=open 2=half_open.", "gauge",
                 [(label_str, _state_map.get(state_dict["state"], 0))])
            emit("pyinfra_circuit_failures_total",
                 "Circuit breaker failure count.", "gauge",
                 [(label_str, state_dict["failures"])])
    except Exception:
        pass

    # --- user metrics from infra.metrics ---
    from .domains.metrics.api import COUNTER, GAUGE, OBSERVATION
    for name, rollup_list in infra.metrics.snapshot().items():
        safe_name = "pyinfra_app_" + _sanitize(name)
        for rollup in rollup_list:
            kind = rollup["kind"]
            label_str = _labels(rollup.get("tags") or {})
            if kind == COUNTER:
                emit(safe_name + "_total", f"User counter: {name}.", "counter",
                     [(label_str, rollup["value"] or 0)])
            elif kind == GAUGE:
                emit(safe_name, f"User gauge: {name}.", "gauge",
                     [(label_str, rollup["value"] or 0)])
            elif kind == OBSERVATION:
                emit(safe_name + "_count", f"User observation count: {name}.", "gauge",
                     [(label_str, rollup["count"])])
                emit(safe_name + "_sum", f"User observation sum: {name}.", "gauge",
                     [(label_str, rollup["total"] or 0)])
                if rollup["min"] is not None:
                    emit(safe_name + "_min", f"User observation min: {name}.", "gauge",
                         [(label_str, rollup["min"])])
                if rollup["max"] is not None:
                    emit(safe_name + "_max", f"User observation max: {name}.", "gauge",
                         [(label_str, rollup["max"])])

    lines.append("")  # trailing newline
    return "\n".join(lines)


class MetricsHTTPServer:
    """Serve Prometheus metrics on a dedicated port."""

    def __init__(self, infra, *, host: str = "0.0.0.0", port: int = 9090,
                 token: str | None = None) -> None:
        self._infra = infra
        self._host = host
        self._port = port
        self._token = token
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.running:
            return
        infra = self._infra
        token = self._token

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if token is not None and not bearer_authorized(
                    self.headers.get("Authorization"), token
                ):
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", "Bearer")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path not in {"/metrics", "/"}:
                    self.send_error(404)
                    return
                try:
                    body = _build_text(infra).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as exc:
                    self.send_error(500, str(exc))

            def log_message(self, *args) -> None:
                return

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        address = self._server.server_address
        self._host, self._port = str(address[0]), int(address[1])
        self._thread = threading.Thread(
            name="pyInfra-metrics-http",
            target=self._server.serve_forever,
            daemon=True,
        )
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
