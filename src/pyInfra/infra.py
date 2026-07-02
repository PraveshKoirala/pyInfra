"""Top-level Infra object.

Infra wires together the small pieces of pyInfra. It owns the SQLite connection,
the serializer, the orchestrator, and each domain namespace.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
import hashlib
import json
from pathlib import Path

from .admin_server import AdminHTTPServer
from .background import BackgroundLoops
from .clock import duration_to_ms, now_ms
from .config import InfraConfig
from .domains.admin import AdminDomain
from .domains.audit import AuditDomain
from .domains.audit.records import AuditRecord
from .domains.cache import CacheDomain
from .domains.events import EventLogDomain
from .domains.events.records import Event
from .domains.idempotency import IdempotencyDomain
from .domains.idempotency.records import IdempotencyEntry
from .domains.jobs import JobsDomain
from .domains.jobs.records import Job
from .domains.kv import KVDomain
from .domains.kv.records import KVEntry
from .domains.locks import LocksDomain
from .domains.metrics import MetricsDomain
from .domains.metrics.records import MetricRollup
from .domains.outbox import OutboxDomain
from .domains.outbox.records import OutboxItem
from .domains.pubsub import PubSubDomain
from .domains.ratelimits import RateLimitsDomain
from .domains.ratelimits.records import RateLimitWindow
from .domains.flags.api import FlagsDomain
from .domains.sessions.api import SessionsDomain
from .domains.circuit.api import CircuitBreakerDomain
from .domains.counters.api import CountersDomain
from .domains.ranks.api import RanksDomain
from .domains.appconfig.api import AppConfigDomain
from .domains.search.api import SearchDomain
from .domains.webhooks.api import WebhooksDomain
from .domains.apikeys.api import APIKeysDomain
from .domains.progress.api import ProgressDomain
from .domains.tenants.api import TenantsDomain
from .domains.docs.api import DocsDomain
from .domains.changes.api import ChangesDomain
from .domains.vault.api import VaultDomain
from .crypto import EncryptionConfig, crypto_available
from .errors import BackpressureError, CryptoUnavailableError
from .litestream import LitestreamConfig, LitestreamProcess
from .domains.scheduler import SchedulerDomain
from .domains.scheduler.records import Schedule
from .domains.workflows import WorkflowsDomain
from .domains.workflows.records import WorkflowEvent, WorkflowRun, WorkflowStep
from .orchestrator import Orchestrator
from .metrics_server import MetricsHTTPServer
from .persistence import SQLiteStore
from .serializer import JsonSerializer
from .strict import StrictContext
from .workers import WorkerLoops
from typing import Any, Callable


class Infra:
    """Single owner of pyInfra runtime state."""

    def __init__(
        self,
        db_path: str,
        *,
        flush_interval: float = 5.0,
        default_durability: str = "eventual",
        start_background: bool = False,
        serializer: str = "json",
        sqlite_timeout: float = 30.0,
        synchronous: str = "NORMAL",
        strict_flush_policy: str = "all",
        job_claim_timeout: float = 300.0,
        scheduler_interval: float = 1.0,
        maintenance_interval: float = 60.0,
        max_queue_depth: int | None = None,
        max_outbox_pending: int | None = None,
        max_dirty_writes: int | None = None,
        max_payload_bytes: int | None = None,
        max_db_bytes: int | None = None,
        max_wal_bytes: int | None = None,
        job_retention: int | float | str | None = None,
        outbox_retention: int | float | str | None = None,
        idempotency_retention: int | float | str | None = None,
        event_retention: int | float | str | None = None,
        audit_retention: int | float | str | None = None,
        metrics_retention: int | float | str | None = None,
        rate_limit_retention: int | float | str | None = None,
        change_log_retention: int | float | str | None = None,
        on_error: Callable[[str, Exception], None] | None = None,
        multiprocess: bool = False,
        capture_changes: bool = False,
        litestream: LitestreamConfig | None = None,
        encryption: EncryptionConfig | None = None,
    ) -> None:
        self.config = InfraConfig(
            db_path=db_path,
            flush_interval=flush_interval,
            default_durability=default_durability,
            start_background=start_background,
            serializer=serializer,
            sqlite_timeout=sqlite_timeout,
            synchronous=synchronous,
            strict_flush_policy=strict_flush_policy,
            job_claim_timeout=job_claim_timeout,
            scheduler_interval=scheduler_interval,
            maintenance_interval=maintenance_interval,
            max_queue_depth=max_queue_depth,
            max_outbox_pending=max_outbox_pending,
            max_dirty_writes=max_dirty_writes,
            max_payload_bytes=max_payload_bytes,
            max_db_bytes=max_db_bytes,
            max_wal_bytes=max_wal_bytes,
            job_retention=job_retention,
            outbox_retention=outbox_retention,
            idempotency_retention=idempotency_retention,
            event_retention=event_retention,
            audit_retention=audit_retention,
            metrics_retention=metrics_retention,
            rate_limit_retention=rate_limit_retention,
            change_log_retention=change_log_retention,
            on_error=on_error,
            multiprocess=multiprocess,
            capture_changes=capture_changes,
        )
        self.config.validate()

        self._orchestrator = Orchestrator()
        self._serializer = JsonSerializer()

        # Encryption-at-rest (optional). HARD-FAIL: if encryption is requested but
        # the optional ``cryptography`` backend is missing, raise at init — NEVER
        # silently fall back to plaintext.
        self._encryption = None
        if encryption is not None:
            if not crypto_available():
                raise CryptoUnavailableError(
                    "encryption was configured but the 'cryptography' package is "
                    "not installed. Install it with: pip install 'pyinfra-rt[crypto]'."
                )
            self._encryption = encryption.build_provider()

        # LiteStream: restore before opening connection (ordering is critical)
        self._litestream: LitestreamProcess | None = None
        if litestream is not None:
            self._litestream = LitestreamProcess(db_path, litestream)
            self._litestream.restore_if_needed()

        self._store = SQLiteStore(
            self.config.db_path,
            timeout=self.config.sqlite_timeout,
            synchronous=self.config.synchronous,
        )
        self._last_flush_at: int | None = None
        self._strict_depth = 0
        self._strict_after_commit: list[Callable[[], None]] = []
        self._background = BackgroundLoops(
            self,
            flush_interval=self.config.flush_interval,
            scheduler_interval=self.config.scheduler_interval,
            maintenance_interval=self.config.maintenance_interval,
            on_error=self.config.on_error,
        )
        self._metrics_server: MetricsHTTPServer | None = None
        self._workers = WorkerLoops(self, on_error=self.config.on_error)
        self._admin_server: AdminHTTPServer | None = None

        try:
            # Construct EARLY (before kv/docs) so their write paths can reference
            # self.changes when emitting CDC events.
            self.changes = ChangesDomain(self)
            if self.config.capture_changes:
                self.changes.enable_durable()
            self.cache = CacheDomain(self)
            self.kv = KVDomain(self)
            self.jobs = JobsDomain(self)
            self.outbox = OutboxDomain(self)
            self.idempotency = IdempotencyDomain(self)
            self.scheduler = SchedulerDomain(self)
            self.workflows = WorkflowsDomain(self)
            self.event_log = EventLogDomain(self)
            self.pub_sub = PubSubDomain(self)
            self.audit = AuditDomain(self)
            self.metrics = MetricsDomain(self)
            self.locks = LocksDomain(self)
            self.rate_limits = RateLimitsDomain(self)
            self.admin = AdminDomain(self)
            self.flags = FlagsDomain(self)
            self.sessions = SessionsDomain(self)
            self.circuit = CircuitBreakerDomain(self)
            self.counters = CountersDomain(self)
            self.ranks = RanksDomain(self)
            self.appconfig = AppConfigDomain(self)
            self.search = SearchDomain(self)
            self.webhooks = WebhooksDomain(self)
            self.apikeys = APIKeysDomain(self)
            self.progress = ProgressDomain(self)
            self.tenants = TenantsDomain(self)
            self.docs = DocsDomain(self)
            self.vault = VaultDomain(self)
        except Exception:
            self._store.close()
            raise

        if self._litestream is not None and litestream is not None and litestream.auto_start:
            try:
                self._litestream.start()
            except Exception:
                pass  # non-fatal — replication failure shouldn't prevent startup

        # Backward-compatible compact aliases.
        self.events = self.event_log
        self.pubsub = self.pub_sub
        self.ratelimits = self.rate_limits

        if self.config.start_background:
            self.start_background()

    def strict(self) -> StrictContext:
        """Return a strict transaction context manager."""
        return StrictContext(self)

    # ------------------------------------------------------------------
    # Pythonic sugar: decorators (spec Tier 3)
    # ------------------------------------------------------------------
    def every(self, interval: int | float | str, *, queue: str = "default", name: str | None = None):
        """Register a worker and an interval schedule for the decorated function.

        ``job_type`` defaults to ``func.__qualname__``; pass ``name=`` to pin it
        across renames. Returns the function unchanged.
        """
        def decorator(func: Callable):
            job_type = name or func.__qualname__
            self.jobs.worker(queue, job_type)(func)
            self.scheduler.every(job_type, interval, job_type, queue=queue)
            return func

        return decorator

    def cron(self, expression: str, *, queue: str = "default", name: str | None = None):
        """Register a worker and a cron schedule for the decorated function."""
        def decorator(func: Callable):
            job_type = name or func.__qualname__
            self.jobs.worker(queue, job_type)(func)
            self.scheduler.cron(job_type, expression, job_type, queue=queue)
            return func

        return decorator

    def job(self, *, queue: str = "default", name: str | None = None):
        """Register a worker for the decorated handler and attach ``.enqueue``."""
        def decorator(func: Callable):
            job_type = name or func.__qualname__
            self.jobs.worker(queue, job_type)(func)

            def enqueue(payload: object = None, **kwargs: object) -> str:
                if payload is not None and kwargs:
                    raise ValueError("pass either payload= or keyword payload fields, not both.")
                data = payload if payload is not None else (kwargs or None)
                return self.jobs.enqueue(queue, job_type, data)

            func.enqueue = enqueue  # type: ignore[attr-defined]
            return func

        return decorator

    def rate_limit(self, namespace: str, key: object = None, *, limit: int,
                   window: int | float | str, sliding: bool = True):
        """Rate-limit usable as a decorator or a context manager.

        Decorator form: ``@infra.rate_limit(ns, limit=.., window=.., key=callable)``
        raises ``RateLimitExceeded`` when over limit. ``key`` derives the bucket
        key from call args (defaults to the first positional argument).

        Context form: ``with infra.rate_limit(ns, key, limit=.., window=..) as ok``
        yields the boolean and never raises.
        """
        from ._rate_limit import RateLimiter

        return RateLimiter(self, namespace, key, limit=limit, window=window, sliding=sliding)

    def workflow(self, name: str):
        """Top-level alias for ``infra.workflows.workflow(name)``."""
        return self.workflows.workflow(name)

    def flush(self, domain: str = "all") -> int:
        """Flush dirty eventual state to SQLite.

        Returns the number of rows touched by domain flushers.
        """
        domain = self._normalize_domain(domain)
        touched = 0
        if domain in {"all", "cache"}:
            touched += self.cache.flush()
        if domain in {"all", "kv"}:
            touched += self.kv.flush()
        if domain in {"all", "jobs"}:
            touched += self.jobs.flush()
        if domain in {"all", "outbox"}:
            touched += self.outbox.flush()
        if domain in {"all", "idempotency"}:
            touched += self.idempotency.flush()
        if domain in {"all", "scheduler"}:
            touched += self.scheduler.flush()
        if domain in {"all", "workflows"}:
            touched += self.workflows.flush()
        if domain in {"all", "event_log"}:
            touched += self.event_log.flush()
        if domain in {"all", "pub_sub"}:
            touched += self.pub_sub.flush()
        if domain in {"all", "audit"}:
            touched += self.audit.flush()
        if domain in {"all", "metrics"}:
            touched += self.metrics.flush()
        if domain in {"all", "locks"}:
            touched += self.locks.flush()
        if domain in {"all", "rate_limits"}:
            touched += self.rate_limits.flush()
        if domain in {"all", "flags"}:
            touched += self.flags.flush()
        if domain in {"all", "counters"}:
            touched += self.counters.flush()
        if domain in {"all", "ranks"}:
            touched += self.ranks.flush()
        if domain in {"all", "webhooks"}:
            touched += self.webhooks.flush()
        if domain in {"all", "progress"}:
            touched += self.progress.flush()
        if domain in {"all", "tenants"}:
            touched += self.tenants.flush()
        if domain in {"all", "changes"}:
            touched += self.changes.flush()
        self._last_flush_at = now_ms()
        return touched

    def flush_status(self) -> dict[str, Any]:
        pending_by_domain = {
            "cache": self.cache.dirty_count(),
            "kv": self.kv.dirty_count(),
            "jobs": self.jobs.dirty_count(),
            "outbox": self.outbox.dirty_count(),
            "idempotency": self.idempotency.dirty_count(),
            "scheduler": self.scheduler.dirty_count(),
            "workflows": self.workflows.dirty_count(),
            "event_log": self.event_log.dirty_count(),
            "audit": self.audit.dirty_count(),
            "metrics": self.metrics.dirty_count(),
            "rate_limits": self.rate_limits.dirty_count(),
        }
        dirty_domains = [domain for domain, count in pending_by_domain.items() if count]
        return {
            "last_flush_at": self._last_flush_at,
            "dirty_domains": dirty_domains,
            "pending_writes": sum(pending_by_domain.values()),
            "running": False,
        }

    def health(self) -> dict[str, object]:
        warnings = self._health_warnings()
        return {
            "status": "closed" if self._orchestrator.closed else "degraded" if warnings else "ok",
            "db_path": self.config.db_path,
            "dirty_domains": self.flush_status()["dirty_domains"],
            "last_flush_at": self._last_flush_at,
            "queue_depths": self._queue_depths(),
            "outbox_pending": len(self.outbox.list(status="pending", limit=10_000)),
            "schedules": len(self.scheduler.list()),
            "workflows": len(self.workflows.list(limit=10_000)),
            "topics": self.pub_sub.list_topics(),
            "metrics": len(self.metrics.get()),
            "locks": len(self.locks.list()),
            "cache_entries": len(self.cache.list()),
            "background": self.background_status(),
            "workers": self.worker_status(),
            "storage": self.storage_status(),
            "warnings": warnings,
        }

    def drop_expired(self) -> dict[str, int]:
        """Drop expired in-memory and SQLite rows for domains with TTLs."""
        timestamp = now_ms()
        with self._orchestrator.command():
            cache_before = len(self.cache._entries)
            self.cache.list()
            cache_dropped = cache_before - len(self.cache._entries)

            kv_expired = [key for key, entry in self.kv._entries.items() if entry.expired(timestamp)]
            for key in kv_expired:
                self.kv._delete_in_memory(key, mark_dirty=False)
            self._store.execute("DELETE FROM kv_entries WHERE expires_at IS NOT NULL AND expires_at <= ?", (timestamp,))

            idem_expired = [key for key, entry in self.idempotency._entries.items() if entry.expired(timestamp)]
            for key in idem_expired:
                self.idempotency._entries.pop(key, None)
                self.idempotency._dirty_keys.discard(key)
            self._store.execute("DELETE FROM idempotency_entries WHERE expires_at IS NOT NULL AND expires_at <= ?", (timestamp,))

            locks_before = len(self.locks._leases)
            self.locks.list()
            locks_dropped = locks_before - len(self.locks._leases)

        return {
            "cache": cache_dropped,
            "kv": len(kv_expired),
            "idempotency": len(idem_expired),
            "locks": locks_dropped,
        }

    def requeue_stale_jobs(self) -> int:
        """Requeue jobs whose claim deadline has expired."""
        return self.jobs.requeue_stale()

    def requeue_stale_outbox(self) -> int:
        """Requeue outbox items whose claim deadline has expired."""
        return self.outbox.requeue_stale()

    def recover(self) -> dict[str, object]:
        """Run explicit maintenance recovery on an already-open Infra."""
        expired = self.drop_expired()
        stale_jobs = self.requeue_stale_jobs()
        stale_outbox = self.requeue_stale_outbox()
        pruned = self.prune_configured()
        return {
            "expired": expired,
            "stale_jobs_requeued": stale_jobs,
            "stale_outbox_requeued": stale_outbox,
            "pruned": pruned,
        }

    def prune_configured(self) -> dict[str, int]:
        """Run configured retention policies and return prune counts."""
        policies = {
            "jobs": self.config.job_retention,
            "outbox": self.config.outbox_retention,
            "idempotency": self.config.idempotency_retention,
            "event_log": self.config.event_retention,
            "audit": self.config.audit_retention,
            "metrics": self.config.metrics_retention,
            "rate_limits": self.config.rate_limit_retention,
            "changes": self.config.change_log_retention,
        }
        result: dict[str, int] = {}
        for domain, retention in policies.items():
            if retention is None:
                continue
            result.update(self.prune(older_than=retention, domain=domain))
        return result

    def prune(self, *, older_than: int | float | str, domain: str = "all") -> dict[str, int]:
        """Delete old terminal/append-only records and return counts by domain.

        ``older_than`` is an age, not an absolute timestamp. Use seconds or compact
        strings such as ``"7d"``, ``"12h"``, or ``"30m"``.
        """
        cutoff = now_ms() - duration_to_ms(older_than)
        domain = self._normalize_domain(domain)
        result: dict[str, int] = {}
        if domain in {"all", "jobs"}:
            result["jobs"] = self.jobs.prune(older_than=cutoff)
        if domain in {"all", "outbox"}:
            result["outbox"] = self.outbox.prune(older_than=cutoff)
        if domain in {"all", "idempotency"}:
            result["idempotency"] = self.idempotency.prune(older_than=cutoff)
        if domain in {"all", "event_log"}:
            result["event_log"] = self.event_log.prune(older_than=cutoff)
        if domain in {"all", "audit"}:
            result["audit"] = self.audit.prune(older_than=cutoff)
        if domain in {"all", "metrics"}:
            result["metrics"] = self.metrics.prune(older_than=cutoff)
        if domain in {"all", "rate_limits"}:
            result["rate_limits"] = self.rate_limits.prune(older_than=cutoff)
        if domain in {"all", "changes"}:
            result["changes"] = self.changes.prune_before_ts(cutoff)
        return result

    def backup(self, path: str) -> None:
        """Create a consistent SQLite backup at ``path``."""
        with self._orchestrator.command():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self.flush()
            self._store.backup(str(target))

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> dict[str, object]:
        """Run a SQLite WAL checkpoint and return storage status."""
        with self._orchestrator.command():
            rows = self._store.checkpoint(mode)
            return {"rows": [tuple(row) for row in rows], "storage": self.storage_status()}

    def vacuum(self) -> None:
        """Run SQLite VACUUM after flushing pending eventual writes."""
        with self._orchestrator.command():
            self.flush()
            self._store.vacuum()

    def export(self, domain: str, path: str) -> int:
        """Export a persisted domain as JSON Lines and return rows written."""
        records = self._export_records(domain)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")))
                handle.write("\n")
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        manifest = {
            "domain": self._normalize_domain(domain),
            "path": str(target),
            "records": len(records),
            "sha256": digest,
            "format": "jsonl",
            "schema": "pyinfra-export-v1",
        }
        target.with_suffix(target.suffix + ".manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return len(records)

    def import_records(self, domain: str, path: str, *, mode: str = "insert") -> int:
        """Import JSON Lines previously produced by ``export``."""
        if mode not in {"insert", "upsert", "replace"}:
            raise ValueError("mode must be insert, upsert, or replace.")
        normalized = self._normalize_domain(domain)
        records = [
            json.loads(line)
            for line in Path(path).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        with self._orchestrator.command():
            if mode == "replace":
                self._clear_import_domain(normalized)
            if mode == "insert":
                self._reject_existing_imports(normalized, records)
            for record in records:
                self._import_record(normalized, record)
        return len(records)

    def storage_status(self) -> dict[str, Any]:
        db_path = Path(self.config.db_path)
        wal_path = Path(f"{self.config.db_path}-wal")
        shm_path = Path(f"{self.config.db_path}-shm")
        return {
            "db_bytes": db_path.stat().st_size if db_path.exists() else 0,
            "wal_bytes": wal_path.stat().st_size if wal_path.exists() else 0,
            "shm_bytes": shm_path.stat().st_size if shm_path.exists() else 0,
        }

    def verify(self) -> dict[str, object]:
        """Check that core SQLite tables exist and the runtime is coherent."""
        required = {
            "pyinfra_meta", "kv_entries", "jobs", "outbox_items", "idempotency_entries",
            "schedules", "workflow_runs", "workflow_steps", "workflow_events",
            "events", "audit_records", "metric_rollups", "rate_limit_windows",
        }
        rows = self._store.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        found = {row["name"] for row in rows}
        missing = sorted(required - found)
        status = "ok" if not missing and not self._orchestrator.closed else "error"
        return {
            "status": status,
            "missing_tables": missing,
            "health": self.health(),
        }

    def start_background(self) -> None:
        """Start optional flush, scheduler, and maintenance loops."""
        self._background.start()

    def stop_background(self, timeout: float = 5.0) -> None:
        """Stop optional background loops."""
        self._background.stop(timeout=timeout)

    def background_status(self) -> dict[str, object]:
        """Return background loop status and captured errors."""
        return self._background.status()

    def start_workers(self, queue: str, *, concurrency: int = 1, idle_sleep: float = 0.1) -> None:
        """Start explicit worker loops for one queue."""
        self._workers.start(queue, concurrency=concurrency, idle_sleep=idle_sleep)

    def start_outbox_workers(self, *, concurrency: int = 1, idle_sleep: float = 0.1) -> None:
        """Start explicit outbox worker loops."""
        self._workers.start_outbox(concurrency=concurrency, idle_sleep=idle_sleep)

    def start_http_workers(self, *, concurrency: int = 1, idle_sleep: float = 0.1) -> None:
        """Register the built-in HTTP handler and start outbox worker threads for HTTP delivery."""
        self.outbox.start_http_workers(concurrency=concurrency, idle_sleep=idle_sleep)

    def stop_workers(self, timeout: float = 5.0) -> None:
        """Stop explicit worker loops."""
        self._workers.stop(timeout=timeout)

    def worker_status(self) -> dict[str, object]:
        """Return worker loop status and captured errors."""
        return self._workers.status()

    def start_admin_server(self, *, host: str = "127.0.0.1", port: int = 8765,
                           token: str | None = None) -> None:
        """Start optional read-only admin HTTP server.

        ``token`` requires ``Authorization: Bearer <token>`` on every request.
        Required if you bind beyond loopback.
        """
        if self._admin_server is None:
            self._admin_server = AdminHTTPServer(self, host=host, port=port, token=token)
        self._admin_server.start()

    def stop_admin_server(self, timeout: float = 5.0) -> None:
        """Stop optional admin HTTP server."""
        if self._admin_server is not None:
            self._admin_server.stop(timeout=timeout)
            self._admin_server = None

    def admin_server_status(self) -> dict[str, object]:
        """Return admin HTTP server status."""
        if self._admin_server is None:
            return {"running": False}
        return self._admin_server.status()

    def start_metrics_server(self, *, host: str = "0.0.0.0", port: int = 9090,
                             token: str | None = None) -> None:
        """Start Prometheus-compatible /metrics HTTP server.

        ``token`` requires ``Authorization: Bearer <token>`` (Prometheus
        ``authorization.credentials``). Recommended: the default bind is all
        interfaces per scrape convention.
        """
        if self._metrics_server is None:
            self._metrics_server = MetricsHTTPServer(self, host=host, port=port, token=token)
        self._metrics_server.start()

    def stop_metrics_server(self, timeout: float = 5.0) -> None:
        """Stop Prometheus metrics server."""
        if self._metrics_server is not None:
            self._metrics_server.stop(timeout=timeout)
            self._metrics_server = None

    def metrics_server_status(self) -> dict[str, object]:
        """Return Prometheus metrics server status."""
        if self._metrics_server is None:
            return {"running": False}
        return self._metrics_server.status()

    def start_litestream(self) -> None:
        """Start the LiteStream replication subprocess."""
        if self._litestream is None:
            raise RuntimeError("No LitestreamConfig provided at Infra init.")
        self._litestream.start()

    def stop_litestream(self) -> None:
        """Stop the LiteStream replication subprocess."""
        if self._litestream is not None:
            self._litestream.stop()

    def litestream_status(self) -> dict:
        """Return LiteStream subprocess status."""
        if self._litestream is None:
            return {"running": False, "replica_url": None, "pid": None, "started_at": None, "errors": []}
        return self._litestream.status()

    def close(self) -> None:
        if self._orchestrator.closed:
            return
        self.stop_workers()
        self.stop_background()
        self.stop_admin_server()
        self.stop_metrics_server()
        self.stop_litestream()
        with self._orchestrator.closing():
            self.flush()
            self.changes.close()
            self._store.close()

    def _queue_depths(self) -> dict[str, int]:
        queues = {job.queue for job in self.jobs.list(limit=10_000)}
        return {queue: self.jobs.queue_depth(queue) for queue in sorted(queues)}

    def _health_warnings(self) -> list[str]:
        warnings: list[str] = []
        flush_status = self.flush_status()
        pending_writes = int(flush_status["pending_writes"])
        if pending_writes > 10_000:
            warnings.append(f"pending eventual writes are high: {pending_writes}")
        if self.config.max_dirty_writes is not None and pending_writes >= self.config.max_dirty_writes:
            warnings.append(f"pending eventual writes reached configured limit: {pending_writes}")

        storage = self.storage_status()
        db_bytes = int(storage["db_bytes"])
        wal_bytes = int(storage["wal_bytes"])
        if wal_bytes > 64 * 1024 * 1024:
            warnings.append(f"SQLite WAL is large: {wal_bytes} bytes")
        if self.config.max_db_bytes is not None and db_bytes >= self.config.max_db_bytes:
            warnings.append(f"SQLite DB reached configured limit: {db_bytes} bytes")
        if self.config.max_wal_bytes is not None and wal_bytes >= self.config.max_wal_bytes:
            warnings.append(f"SQLite WAL reached configured limit: {wal_bytes} bytes")

        dead_jobs = len(self.jobs.list(status="dead", limit=10_000))
        failed_jobs = len(self.jobs.list(status="failed", limit=10_000))
        if dead_jobs:
            warnings.append(f"dead jobs need review: {dead_jobs}")
        if failed_jobs:
            warnings.append(f"failed jobs need review: {failed_jobs}")

        dead_outbox = len(self.outbox.list(status="dead", limit=10_000))
        failed_outbox = len(self.outbox.list(status="failed", limit=10_000))
        if dead_outbox:
            warnings.append(f"dead outbox items need review: {dead_outbox}")
        if failed_outbox:
            warnings.append(f"failed outbox items need review: {failed_outbox}")
        return warnings

    def _export_records(self, domain: str) -> list[dict[str, object]]:
        normalized = self._normalize_domain(domain)
        with self._orchestrator.command():
            if normalized == "kv":
                return [
                    self._record_dict(entry)
                    for _key, entry in sorted(self.kv._entries.items())
                ]
            if normalized == "jobs":
                return [self._record_dict(job) for job in self.jobs.list(limit=1_000_000)]
            if normalized == "outbox":
                return [self._record_dict(item) for item in self.outbox.list(limit=1_000_000)]
            if normalized == "idempotency":
                return [
                    self._record_dict(entry)
                    for _key, entry in sorted(self.idempotency._entries.items())
                ]
            if normalized == "scheduler":
                return [self._record_dict(schedule) for schedule in self.scheduler.list()]
            if normalized == "workflows":
                records = [self._record_dict(run) | {"record_type": "run"} for run in self.workflows.list(limit=1_000_000)]
                records.extend(
                    self._record_dict(step) | {"record_type": "step"}
                    for _key, step in sorted(self.workflows._steps.items())
                )
                records.extend(
                    self._record_dict(event) | {"record_type": "event"}
                    for _key, event in sorted(self.workflows._events.items())
                )
                return records
            if normalized == "event_log":
                return [self._record_dict(event) for event in self.event_log.read(limit=1_000_000)]
            if normalized == "audit":
                return [self._record_dict(record) for record in self.audit.list(limit=1_000_000)]
            if normalized == "metrics":
                return [self._record_dict(rollup) for rollup in self.metrics.get()]
            if normalized == "rate_limits":
                return [
                    self._record_dict(window)
                    for _key, window in sorted(self.rate_limits._windows.items())
                ]
        raise ValueError(f"domain is not exportable: {domain}")

    def _record_dict(self, record: object) -> dict[str, object]:
        if is_dataclass(record) and not isinstance(record, type):
            return asdict(record)
        if isinstance(record, dict):
            return dict(record)
        raise TypeError(f"record is not exportable: {type(record)!r}")

    def _reject_existing_imports(self, domain: str, records: list[dict[str, object]]) -> None:
        for record in records:
            if domain == "kv" and (record["namespace"], record["key"]) in self.kv._entries:
                raise ValueError("record already exists.")
            if domain == "jobs" and record["id"] in self.jobs._jobs:
                raise ValueError("record already exists.")
            if domain == "outbox" and record["id"] in self.outbox._items:
                raise ValueError("record already exists.")
            if domain == "idempotency" and (record["namespace"], record["key"]) in self.idempotency._entries:
                raise ValueError("record already exists.")
            if domain == "scheduler" and record["name"] in self.scheduler._schedules:
                raise ValueError("record already exists.")
            if domain == "workflows" and record.get("record_type") == "run" and record["id"] in self.workflows._runs:
                raise ValueError("record already exists.")

    def _clear_import_domain(self, domain: str) -> None:
        tables = {
            "kv": "kv_entries",
            "jobs": "jobs",
            "outbox": "outbox_items",
            "idempotency": "idempotency_entries",
            "scheduler": "schedules",
            "workflows": "workflow_runs",
            "event_log": "events",
            "audit": "audit_records",
            "metrics": "metric_rollups",
            "rate_limits": "rate_limit_windows",
        }
        table = tables.get(domain)
        if table is None:
            raise ValueError(f"domain is not importable: {domain}")
        self._store.execute(f"DELETE FROM {table}")
        if domain == "kv":
            self.kv._entries.clear()
            self.kv._dirty_keys.clear()
            self.kv._deleted_keys.clear()
        elif domain == "jobs":
            self.jobs._jobs.clear()
            self.jobs._dirty_ids.clear()
            self.jobs._scheduled_by_queue.clear()
            self.jobs._ready_by_queue.clear()
        elif domain == "outbox":
            self.outbox._items.clear()
            self.outbox._dirty_ids.clear()
            self.outbox._scheduled.clear()
        elif domain == "idempotency":
            self.idempotency._entries.clear()
            self.idempotency._dirty_keys.clear()
        elif domain == "scheduler":
            self.scheduler._schedules.clear()
            self.scheduler._dirty_names.clear()
            self.scheduler._deleted_names.clear()
        elif domain == "workflows":
            self.workflows._runs.clear()
            self.workflows._runs_by_key.clear()
            self.workflows._steps.clear()
            self.workflows._events.clear()
        elif domain == "event_log":
            self.event_log._events.clear()
            self.event_log._dirty_ids.clear()
            self.event_log._next_position = 1
        elif domain == "audit":
            self.audit._records.clear()
            self.audit._dirty_ids.clear()
        elif domain == "metrics":
            self.metrics._rollups.clear()
            self.metrics._dirty_keys.clear()
        elif domain == "rate_limits":
            self.rate_limits._windows.clear()
            self.rate_limits._dirty_keys.clear()

    def _import_record(self, domain: str, record: dict[str, Any]) -> None:
        if domain == "kv":
            entry = KVEntry(**record)
            self.kv._write_entry(entry)
            self.kv._publish_set((entry.namespace, entry.key), entry)
            return
        if domain == "jobs":
            job = Job(**record)
            self.jobs._write_job(job)
            self.jobs._publish_clean(job)
            return
        if domain == "outbox":
            item = OutboxItem(**record)
            self.outbox._write_item(item)
            self.outbox._publish_clean(item)
            return
        if domain == "idempotency":
            idem_entry = IdempotencyEntry(**record)
            self.idempotency._write_entry(idem_entry)
            self.idempotency._publish_clean(idem_entry)
            return
        if domain == "scheduler":
            schedule = Schedule(**record)
            self.scheduler._write_schedule(schedule)
            self.scheduler._publish_clean(schedule)
            return
        if domain == "workflows":
            record = dict(record)
            record_type = record.pop("record_type", "run")
            if record_type == "run":
                run = WorkflowRun(**record)
                self.workflows._write_run(run)
                self.workflows._publish_run(run)
                return
            if record_type == "step":
                step = WorkflowStep(**record)
                self.workflows._write_step(step)
                self.workflows._steps[(step.run_id, step.name)] = step
                return
            if record_type == "event":
                wf_event = WorkflowEvent(**record)
                self.workflows._write_event(wf_event)
                self.workflows._events[wf_event.name] = wf_event
                return
            raise ValueError(f"unknown workflow record_type: {record_type}")
        if domain == "event_log":
            event = Event(**record)
            self._store.execute("DELETE FROM events WHERE id = ?", (event.id,))
            self.event_log._events = [item for item in self.event_log._events if item.id != event.id]
            self.event_log._dirty_ids.discard(event.id)
            self.event_log._write_event(event)
            self.event_log._publish_clean(event)
            self.event_log._next_position = max(self.event_log._next_position, event.position + 1)
            return
        if domain == "audit":
            audit = AuditRecord(**record)
            self._store.execute("DELETE FROM audit_records WHERE id = ?", (audit.id,))
            self.audit._records = [item for item in self.audit._records if item.id != audit.id]
            self.audit._dirty_ids.discard(audit.id)
            self.audit._write_record(audit)
            self.audit._publish_clean(audit)
            return
        if domain == "metrics":
            rollup = MetricRollup(**record)
            self.metrics._write_rollup(rollup)
            self.metrics._rollups[(rollup.name, rollup.kind, self.metrics._tags_key(rollup.tags))] = rollup
            return
        if domain == "rate_limits":
            window = RateLimitWindow(**record)
            self.rate_limits._write_window(window)
            self.rate_limits._publish_clean(window)
            return
        raise ValueError(f"domain is not importable: {domain}")

    def _enforce_payload_limit(self, value: object, label: str) -> None:
        if self.config.max_payload_bytes is None:
            return
        size = len(self._serializer.dumps(value))
        if size > self.config.max_payload_bytes:
            raise BackpressureError(
                f"{label} payload is {size} bytes; max_payload_bytes is {self.config.max_payload_bytes}."
            )

    def _enforce_queue_limit(self, queue: str) -> None:
        if self.config.max_queue_depth is None:
            return
        depth = self.jobs.queue_depth(queue)
        if depth >= self.config.max_queue_depth:
            raise BackpressureError(
                f"queue {queue!r} depth is {depth}; max_queue_depth is {self.config.max_queue_depth}."
            )

    def _enforce_outbox_limit(self) -> None:
        if self.config.max_outbox_pending is None:
            return
        pending = len(self.outbox.list(status="pending", limit=self.config.max_outbox_pending))
        if pending >= self.config.max_outbox_pending:
            raise BackpressureError(
                f"outbox pending count is {pending}; max_outbox_pending is {self.config.max_outbox_pending}."
            )

    def _enforce_dirty_write_limit(self) -> None:
        if self.config.max_dirty_writes is None:
            return
        pending = int(self.flush_status()["pending_writes"])
        if pending >= self.config.max_dirty_writes:
            raise BackpressureError(
                f"pending eventual writes is {pending}; max_dirty_writes is {self.config.max_dirty_writes}."
            )

    def _enforce_storage_limits(self) -> None:
        if self.config.max_db_bytes is None and self.config.max_wal_bytes is None:
            return
        storage = self.storage_status()
        db_bytes = int(storage["db_bytes"])
        wal_bytes = int(storage["wal_bytes"])
        if self.config.max_db_bytes is not None and db_bytes >= self.config.max_db_bytes:
            raise BackpressureError(
                f"SQLite DB is {db_bytes} bytes; max_db_bytes is {self.config.max_db_bytes}."
            )
        if self.config.max_wal_bytes is not None and wal_bytes >= self.config.max_wal_bytes:
            raise BackpressureError(
                f"SQLite WAL is {wal_bytes} bytes; max_wal_bytes is {self.config.max_wal_bytes}."
            )

    def _normalize_domain(self, domain: str) -> str:
        aliases = {
            "events": "event_log",
            "pubsub": "pub_sub",
            "ratelimits": "rate_limits",
            "admin": "all",
        }
        normalized = aliases.get(domain, domain)
        allowed = {
            "all", "cache", "kv", "jobs", "outbox", "idempotency", "scheduler",
            "workflows", "event_log", "pub_sub", "audit", "metrics", "locks", "rate_limits",
            "flags", "counters", "ranks", "webhooks", "progress", "tenants",
            "changes",
        }
        if normalized not in allowed:
            raise ValueError(f"unknown flush domain: {domain}")
        return normalized

    def __enter__(self) -> "Infra":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()





