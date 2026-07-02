"""Outbox domain.

Outbox stores reliable side-effect intent. It is separate from jobs because these
items usually represent effects that must not be silently lost.
"""

from __future__ import annotations

import heapq
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

import json
import urllib.error
import urllib.parse
import urllib.request

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import CLAIMED, DEAD, FAILED, PENDING, SUCCEEDED, OutboxItem

_HTTP_KIND = "__http__"


def _require_http_url(url: str) -> None:
    """Reject non-HTTP(S) URLs. urlopen would happily open file:// or ftp://."""
    scheme = urllib.parse.urlsplit(str(url)).scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(
            f"outbox HTTP delivery requires an http:// or https:// URL, got {url!r}."
        )


class OutboxDomain:
    """Reliable side-effect queue."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._items: dict[str, OutboxItem] = {}
        self._dirty_ids: set[str] = set()
        self._scheduled: list[tuple[int, int, str]] = []
        self._workers: dict[str, Callable[[OutboxItem], Any]] = {}
        self.load_from_sqlite()

    def enqueue(
        self,
        kind: str,
        payload: Any,
        *,
        idempotency_key: str | None = None,
        run_at: int | float | datetime | None = None,
        durability: str | None = None,
        max_attempts: int = 3,
    ) -> str:
        if not kind:
            raise ValueError("kind is required.")
        durability = normalize_durability(durability, self.default_durability)
        timestamp = now_ms()
        due_at = self._run_at_ms(run_at, timestamp)

        with self._infra._orchestrator.command():
            existing = self._find_by_idempotency(idempotency_key)
            if existing is not None:
                return existing.id
            self._infra._enforce_outbox_limit()
            self._infra._enforce_payload_limit(payload, "outbox")
            self._infra._enforce_storage_limits()

            item = OutboxItem(
                id=uuid4().hex,
                kind=kind,
                payload=payload,
                status=PENDING,
                run_at=due_at,
                attempts=0,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
                worker_id=None,
                claimed_at=None,
                claim_deadline=None,
                last_error=None,
                created_at=timestamp,
                updated_at=timestamp,
            )

            if durability == STRICT:
                self._write_item(item)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda item=item: self._publish_clean(item))
                else:
                    self._publish_clean(item)
                return item.id

            self._infra._enforce_dirty_write_limit()
            self._publish_dirty(item)
            return item.id

    def enqueue_http(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        retry_on: list[int] | None = None,
        timeout: float = 30.0,
        idempotency_key: str | None = None,
        max_attempts: int = 5,
        run_at: int | float | datetime | None = None,
        durability: str | None = None,
    ) -> str:
        """Enqueue a reliable outgoing HTTP request via the outbox.

        The request is delivered by ``start_http_workers`` (or manually via
        ``run_pending``).  Failed requests are retried up to ``max_attempts``
        times with exponential backoff.

        Args:
            method:          HTTP verb (GET, POST, PUT, PATCH, DELETE).
            url:             Full URL including query string.
            body:            JSON-serializable request body (sent as application/json).
            headers:         Extra headers merged with Content-Type/Accept.
            retry_on:        HTTP status codes that trigger a retry (default [429, 500-503]).
            timeout:         Per-attempt request timeout in seconds.
            idempotency_key: Deduplicate identical enqueues.
            max_attempts:    Maximum delivery attempts before giving up.
            run_at:          Delay delivery until this time.
            durability:      Override default outbox durability (strict).
        """
        _require_http_url(url)
        payload = {
            "method": method.upper(),
            "url": url,
            "body": body,
            "headers": headers or {},
            "retry_on": retry_on if retry_on is not None else [429, 500, 502, 503, 504],
            "timeout": timeout,
        }
        return self.enqueue(
            _HTTP_KIND,
            payload,
            idempotency_key=idempotency_key,
            run_at=run_at,
            durability=durability,
            max_attempts=max_attempts,
        )

    def start_http_workers(self, *, concurrency: int = 1, idle_sleep: float = 0.1) -> None:
        """Register the built-in HTTP handler and start worker threads."""
        self._register_http_worker()
        self._infra.start_outbox_workers(concurrency=concurrency, idle_sleep=idle_sleep)

    def _register_http_worker(self) -> None:
        """Register the internal HTTP handler if not already registered."""
        if _HTTP_KIND in self._workers:
            return

        def _http_handler(item: OutboxItem) -> None:
            spec = item.payload
            method = spec["method"]
            url = spec["url"]
            # Delivery boundary: urlopen accepts file:// and ftp:// URLs, which
            # would turn a crafted payload into local file reads. HTTP only.
            _require_http_url(url)
            body_data = spec.get("body")
            headers = dict(spec.get("headers") or {})
            retry_on = set(spec.get("retry_on") or [429, 500, 502, 503, 504])
            timeout = float(spec.get("timeout") or 30.0)

            data = None
            if body_data is not None:
                data = json.dumps(body_data).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Accept", "application/json")

            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
                if status in retry_on:
                    raise RuntimeError(f"HTTP {status} from {url}") from exc
                return  # non-retryable error, consider it delivered

            if status in retry_on:
                raise RuntimeError(f"HTTP {status} from {url}")

        self._workers[_HTTP_KIND] = _http_handler

    def worker(self, kind: str):
        """Register a function as an outbox handler for one kind."""
        if not kind:
            raise ValueError("kind is required.")

        def decorator(func: Callable[[OutboxItem], Any]):
            self._workers[kind] = func
            return func

        return decorator

    def run_once(self, *, worker_id: str = "outbox-worker-1") -> OutboxItem | None:
        """Claim and run one due outbox item."""
        item = self.claim(worker_id)
        if item is None:
            return None
        handler = self._workers.get(item.kind)
        if handler is None:
            self.fail(item.id, f"No outbox worker registered for {item.kind}", retry=False)
            return item
        try:
            handler(item)
        except Exception as exc:
            self.fail(item.id, str(exc), retry=True)
            raise
        self.ack(item.id)
        return item

    def run_pending(self, *, worker_id: str = "outbox-worker-1", limit: int | None = None) -> int:
        """Run due outbox items until empty or limit is reached.

        Handler exceptions are recorded on the item (retry or fail) but do not
        stop the loop — remaining due items are still processed.
        """
        count = 0
        while limit is None or count < limit:
            try:
                item = self.run_once(worker_id=worker_id)
            except Exception:
                count += 1
                continue
            if item is None:
                break
            count += 1
        return count

    def claim(self, worker_id: str, *, now: int | None = None) -> OutboxItem | None:
        if not worker_id:
            raise ValueError("worker_id is required.")
        timestamp = now_ms() if now is None else now
        deadline = timestamp + int(self._infra.config.job_claim_timeout * 1000)

        with self._infra._orchestrator.command():
            item = self._next_claimable(timestamp)
            if item is None:
                return None
            claimed = item.with_changes(
                status=CLAIMED,
                worker_id=worker_id,
                claimed_at=timestamp,
                claim_deadline=deadline,
                updated_at=timestamp,
            )
            self._write_item(claimed)
            self._publish_clean(claimed)
            return claimed

    def ack(self, item_id: str) -> None:
        with self._infra._orchestrator.command():
            item = self._require_item(item_id)
            updated = item.with_changes(status=SUCCEEDED, updated_at=now_ms())
            self._write_item(updated)
            self._publish_clean(updated)

    def fail(self, item_id: str, error: str, *, retry: bool = True) -> None:
        with self._infra._orchestrator.command():
            item = self._require_item(item_id)
            timestamp = now_ms()
            attempts = item.attempts + 1
            if retry and attempts < item.max_attempts:
                delay_ms = min(60_000, (2 ** max(0, attempts - 1)) * 1000)
                updated = item.with_changes(
                    status=PENDING,
                    attempts=attempts,
                    run_at=timestamp + delay_ms,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    last_error=error,
                    updated_at=timestamp,
                )
            else:
                updated = item.with_changes(
                    status=DEAD if retry else FAILED,
                    attempts=attempts,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    last_error=error,
                    updated_at=timestamp,
                )
            self._write_item(updated)
            self._publish_clean(updated)

    def retry(self, item_id: str, *, run_at: int | float | datetime | None = None) -> None:
        """Move a failed or dead outbox item back to pending for manual retry."""
        with self._infra._orchestrator.command():
            item = self._require_item(item_id)
            if item.status not in {FAILED, DEAD}:
                raise ValueError("only failed or dead outbox items can be retried.")
            timestamp = now_ms()
            updated = item.with_changes(
                status=PENDING,
                run_at=self._run_at_ms(run_at, timestamp),
                worker_id=None,
                claimed_at=None,
                claim_deadline=None,
                last_error=None,
                updated_at=timestamp,
            )
            self._write_item(updated)
            self._publish_clean(updated)

    def get(self, item_id: str) -> OutboxItem | None:
        with self._infra._orchestrator.command():
            return self._items.get(item_id)

    def list(self, status: str | None = None, limit: int = 100) -> list[OutboxItem]:
        with self._infra._orchestrator.command():
            items = sorted(self._items.values(), key=lambda item: (item.created_at, item.id))
            output = []
            for item in items:
                if status is not None and item.status != status:
                    continue
                output.append(item)
                if len(output) >= limit:
                    break
            return output

    def requeue_stale(self, *, now: int | None = None) -> int:
        """Requeue claimed outbox items whose claim deadline has expired."""
        timestamp = now_ms() if now is None else now
        count = 0
        with self._infra._orchestrator.command():
            for item in list(self._items.values()):
                if item.status != CLAIMED or item.claim_deadline is None or item.claim_deadline > timestamp:
                    continue
                updated = item.with_changes(
                    status=PENDING,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    updated_at=timestamp,
                )
                self._write_item(updated)
                self._publish_clean(updated)
                count += 1
        return count

    def prune(self, *, statuses: set[str] | None = None, older_than: int) -> int:
        """Delete terminal outbox items older than a cutoff timestamp in milliseconds."""
        statuses = statuses or {SUCCEEDED, FAILED, DEAD}
        with self._infra._orchestrator.command():
            removable = [
                item_id
                for item_id, item in self._items.items()
                if item.status in statuses and item.updated_at <= older_than
            ]
            if not removable:
                return 0
            self._infra._store.executemany("DELETE FROM outbox_items WHERE id = ?", [(item_id,) for item_id in removable])
            for item_id in removable:
                self._items.pop(item_id, None)
                self._dirty_ids.discard(item_id)
            return len(removable)
    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._items[item_id] for item_id in self._dirty_ids if item_id in self._items]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for item in dirty:
                    self._write_item(item)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_ids.clear()
            return touched

    def load_from_sqlite(self) -> None:
        timestamp = now_ms()
        rows = self._infra._store.execute(
            """
            SELECT id, kind, payload, serializer, status, run_at, attempts, max_attempts,
                   idempotency_key, worker_id, claimed_at, claim_deadline, last_error,
                   created_at, updated_at
            FROM outbox_items
            """
        ).fetchall()
        for row in rows:
            item = OutboxItem(
                id=row["id"],
                kind=row["kind"],
                payload=self._infra._serializer.loads(row["payload"]),
                status=row["status"],
                run_at=row["run_at"],
                attempts=row["attempts"],
                max_attempts=row["max_attempts"],
                idempotency_key=row["idempotency_key"],
                worker_id=row["worker_id"],
                claimed_at=row["claimed_at"],
                claim_deadline=row["claim_deadline"],
                last_error=row["last_error"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            if item.status == CLAIMED and item.claim_deadline is not None and item.claim_deadline <= timestamp:
                item = item.with_changes(
                    status=PENDING,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    updated_at=timestamp,
                )
                self._write_item(item)
            self._items[item.id] = item
            self._index_item(item)

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def _publish_clean(self, item: OutboxItem) -> None:
        self._items[item.id] = item
        self._dirty_ids.discard(item.id)
        self._index_item(item)

    def _publish_dirty(self, item: OutboxItem) -> None:
        self._items[item.id] = item
        self._dirty_ids.add(item.id)
        self._index_item(item)

    def _write_item(self, item: OutboxItem) -> None:
        self._infra._store.execute(
            """
            INSERT INTO outbox_items(
                id, kind, payload, serializer, status, run_at, attempts, max_attempts,
                idempotency_key, worker_id, claimed_at, claim_deadline, last_error,
                created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                kind=excluded.kind,
                payload=excluded.payload,
                serializer=excluded.serializer,
                status=excluded.status,
                run_at=excluded.run_at,
                attempts=excluded.attempts,
                max_attempts=excluded.max_attempts,
                idempotency_key=excluded.idempotency_key,
                worker_id=excluded.worker_id,
                claimed_at=excluded.claimed_at,
                claim_deadline=excluded.claim_deadline,
                last_error=excluded.last_error,
                updated_at=excluded.updated_at
            """,
            (
                item.id,
                item.kind,
                self._infra._serializer.dumps(item.payload),
                self._infra._serializer.name,
                item.status,
                item.run_at,
                item.attempts,
                item.max_attempts,
                item.idempotency_key,
                item.worker_id,
                item.claimed_at,
                item.claim_deadline,
                item.last_error,
                item.created_at,
                item.updated_at,
            ),
        )

    def _next_claimable(self, timestamp: int) -> OutboxItem | None:
        while self._scheduled and self._scheduled[0][0] <= timestamp:
            run_at, created_at, item_id = heapq.heappop(self._scheduled)
            item = self._items.get(item_id)
            if (
                item is None
                or item.status != PENDING
                or item.run_at != run_at
                or item.created_at != created_at
            ):
                continue
            return item
        return None

    def _index_item(self, item: OutboxItem) -> None:
        if item.status == PENDING:
            heapq.heappush(self._scheduled, (item.run_at, item.created_at, item.id))

    def _find_by_idempotency(self, idempotency_key: str | None) -> OutboxItem | None:
        if idempotency_key is None:
            return None
        for item in self._items.values():
            if item.idempotency_key == idempotency_key:
                return item
        return None

    def _require_item(self, item_id: str) -> OutboxItem:
        item = self._items.get(item_id)
        if item is None:
            raise KeyError(f"Unknown outbox item id: {item_id}")
        return item

    def _run_at_ms(self, run_at: int | float | datetime | None, now: int) -> int:
        if run_at is None:
            return now
        if isinstance(run_at, datetime):
            value = run_at
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return int(value.timestamp() * 1000)
        return int(float(run_at) * 1000) if float(run_at) < 10_000_000_000 else int(run_at)

