"""Change Data Capture / live change feed (``infra.changes``).

Single-node, single-writer ordered change feed for kv & docs writes. Total order
is a gift of the single orchestrator writer: ``_record`` is only ever called from
inside ``orchestrator.command()`` (or a strict after-commit action, which also
runs under the lock), so ``seq`` assignment and ordering are serialized for free.

Two delivery channels, both fed by the same ``_record`` call:

  * **Live callbacks** (always available, OFF the hot path): the write path only
    builds a ``Change`` and ``queue.put_nowait``s it; a single daemon thread drains
    the queue and invokes matching subscriber callbacks. A slow or raising callback
    can never block the writer or starve other subscribers.
  * **Durable cursor log** (opt-in): when durable capture is enabled, ``_record``
    also appends the ``Change`` to an in-memory dirty buffer that ``flush()`` (or
    ``infra.flush()`` / the background flush) writes to the ``change_log`` table.
    No fsync is added per write -- durability is at-least-once up to the last flush.

Honest limits: in-process only; live callbacks are at-most-once (lost on crash);
the durable log is at-least-once up to the last flush. The change carries the NEW
value -- do NOT stream-capture plaintext secrets through kv/docs.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable

from ...clock import now_ms
from .records import Change

# Serialized-value size cap. A value whose serialized form exceeds this is dropped
# from the Change (value=None, value_omitted=True); the consumer re-reads it.
CHANGE_VALUE_MAX_BYTES = 65536

# Sentinel pushed onto the delivery queue to stop the daemon thread cleanly.
_STOP = object()

# Default domains a subscriber listens to when none is specified.
_DEFAULT_DOMAINS = ("kv", "docs")


class _Subscriber:
    """One live subscriber: a callback, its server-side filters, and its OWN queue
    + worker thread.

    Each subscriber gets a dedicated delivery queue and daemon worker thread so a
    slow or blocked callback can only back up its own queue -- it can never block
    the writer, the central dispatcher, or any OTHER subscriber's delivery. The
    central dispatcher thread fans each Change out to matching subscribers via a
    non-blocking ``put_nowait`` onto these per-subscriber queues.
    """

    __slots__ = ("callback", "domains", "namespace", "prefix", "queue", "thread", "_on_error")

    def __init__(
        self,
        callback: Callable[[Change], None],
        domains: tuple[str, ...],
        namespace: str | None,
        prefix: str | None,
        on_error: Callable[[Exception], None],
    ) -> None:
        self.callback = callback
        self.domains = domains
        self.namespace = namespace
        self.prefix = prefix
        self._on_error = on_error
        self.queue: queue.Queue[Any] = queue.Queue()
        self.thread = threading.Thread(
            name="pyInfra-changes-subscriber",
            target=self._run,
            daemon=True,
        )
        self.thread.start()

    def matches(self, change: Change) -> bool:
        if change.domain not in self.domains:
            return False
        if self.namespace is not None and change.collection != self.namespace:
            return False
        if self.prefix is not None and not change.key.startswith(self.prefix):
            return False
        return True

    def offer(self, change: Change) -> None:
        """Hand a (already matched) change to this subscriber's queue. Never blocks."""
        self.queue.put_nowait(change)

    def _run(self) -> None:
        while True:
            change = self.queue.get()
            if change is _STOP:
                self.queue.task_done()
                return
            try:
                self.callback(change)
            except Exception as exc:  # isolate: one bad callback never affects others
                self._on_error(exc)
            self.queue.task_done()

    def stop(self, timeout: float) -> None:
        self.queue.put_nowait(_STOP)
        self.thread.join(timeout=timeout)


class ChangesDomain:
    """Ordered change feed for kv & docs writes (live callbacks + durable cursor)."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        # Global monotonic seq counter; assigned under the orchestrator lock.
        self._seq = 0
        # sub_id -> _Subscriber
        self._subscribers: dict[str, _Subscriber] = {}
        self._sub_counter = 0
        # Guards subscriber/durable mutation and thread lifecycle (NOT the hot path:
        # _record runs under the orchestrator lock already; this lock only protects
        # subscribe/unsubscribe/enable_durable/close against the delivery thread).
        self._lock = threading.Lock()
        # Live delivery queue + daemon thread (started lazily).
        self._queue: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None
        # Durable capture: dirty buffer of pending Changes awaiting flush.
        self._durable = False
        self._dirty: list[Change] = []
        # Initialize seq from any persisted change_log rows.
        self.load_from_sqlite()

    # ------------------------------------------------------------------ #
    # Activation / hot-path short-circuit
    # ------------------------------------------------------------------ #
    @property
    def active(self) -> bool:
        """True iff there is >=1 live subscriber OR durable capture is enabled.

        kv/docs guard their emits with ``if infra.changes.active:`` so an inactive
        feed costs nothing beyond this bool read.
        """
        return self._durable or bool(self._subscribers)

    # ------------------------------------------------------------------ #
    # Capture (called by kv/docs at their commit/publish points, under the lock)
    # ------------------------------------------------------------------ #
    def _record(
        self,
        op: str,
        domain: str,
        collection: str,
        key: str,
        value: Any,
    ) -> None:
        """Record one change. Called INSIDE ``orchestrator.command()`` so seq
        assignment and ordering are serialized. MUST NOT invoke user callbacks
        (only the delivery thread does); it only builds the Change, enqueues it for
        live delivery, and (when durable) appends it to the dirty buffer.
        """
        self._seq += 1
        stored_value = value
        value_omitted = False
        if value is not None:
            try:
                size = len(self._infra._serializer.dumps(value))
            except Exception:
                # An unserializable value cannot ride in the feed; omit it.
                size = CHANGE_VALUE_MAX_BYTES + 1
            if size > CHANGE_VALUE_MAX_BYTES:
                stored_value = None
                value_omitted = True

        change = Change(
            seq=self._seq,
            op=op,
            domain=domain,
            collection=collection,
            key=key,
            value=stored_value,
            value_omitted=value_omitted,
            ts=now_ms(),
        )
        # Live delivery: never call user code here.
        self._queue.put_nowait(change)
        # Durable buffer (flushed later; no fsync on the hot path).
        if self._durable:
            self._dirty.append(change)

    # ------------------------------------------------------------------ #
    # Live subscriptions
    # ------------------------------------------------------------------ #
    def subscribe(
        self,
        callback: Callable[[Change], None],
        *,
        domains: tuple[str, ...] = _DEFAULT_DOMAINS,
        namespace: str | None = None,
        prefix: str | None = None,
    ) -> str:
        """Register a live callback and return its subscription id.

        The callback runs on the delivery thread (never on the writer's thread).
        ``domains`` restricts to ``"kv"``/``"docs"``; ``namespace`` matches the
        kv namespace / docs collection exactly; ``prefix`` matches the start of the
        kv key / docs _id.
        """
        sub = _Subscriber(callback, tuple(domains), namespace, prefix, self._report_error)
        with self._lock:
            self._sub_counter += 1
            sub_id = f"sub-{self._sub_counter}"
            self._subscribers[sub_id] = sub
            self._ensure_thread()
        return sub_id

    def unsubscribe(self, sub_id: str) -> bool:
        """Remove a subscription and stop its worker thread. Returns True if it
        existed."""
        with self._lock:
            sub = self._subscribers.pop(sub_id, None)
        if sub is None:
            return False
        sub.stop(timeout=5.0)
        return True

    def subscriber_count(self) -> int:
        return len(self._subscribers)

    # ------------------------------------------------------------------ #
    # Durable capture
    # ------------------------------------------------------------------ #
    def enable_durable(self) -> None:
        """Turn on durable capture: subsequent changes are buffered for the
        ``change_log`` table and persisted on the next flush. Starts the delivery
        thread (active becomes True), matching ``Infra(capture_changes=True)``.
        """
        with self._lock:
            self._durable = True
            self._ensure_thread()

    def latest_seq(self) -> int:
        """The highest seq assigned so far (the live counter)."""
        return self._seq

    def dirty_count(self) -> int:
        """Number of durable Changes buffered but not yet flushed."""
        return len(self._dirty)

    def flush(self) -> int:
        """Write buffered durable Changes to the ``change_log`` table.

        Returns the number of rows written. A no-op (returns 0) when durable
        capture is off or the buffer is empty.
        """
        with self._infra._orchestrator.command():
            if not self._dirty:
                return 0
            pending = self._dirty
            self._dirty = []
            serializer_name = self._infra._serializer.name
            rows = []
            for change in pending:
                payload = (
                    None
                    if change.value is None
                    else self._infra._serializer.dumps(change.value)
                )
                rows.append(
                    (
                        change.seq,
                        change.op,
                        change.domain,
                        change.collection,
                        change.key,
                        payload,
                        serializer_name,
                        1 if change.value_omitted else 0,
                        change.ts,
                    )
                )
            self._infra._store.executemany(
                """
                INSERT INTO change_log(
                    seq, op, domain, collection, key, value, serializer,
                    value_omitted, ts
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(seq) DO NOTHING
                """,
                rows,
            )
            return len(rows)

    def load_from_sqlite(self) -> None:
        """Initialize the seq counter from the persisted ``change_log`` max."""
        row = self._infra._store.execute(
            "SELECT MAX(seq) AS max_seq FROM change_log"
        ).fetchone()
        max_seq = row["max_seq"] if row is not None else None
        self._seq = int(max_seq) if max_seq is not None else 0

    # ------------------------------------------------------------------ #
    # Durable cursor read (replay / catch-up / reconnect)
    # ------------------------------------------------------------------ #
    def read(
        self,
        after_seq: int = 0,
        *,
        limit: int = 100,
        domains: tuple[str, ...] | None = None,
        namespace: str | None = None,
        prefix: str | None = None,
    ) -> list[Change]:
        """Return flushed Changes with ``seq > after_seq`` in ascending seq order.

        Gap-free and dup-free (seq is the PRIMARY KEY). Filtered by ``domains``,
        ``namespace`` (exact collection), and ``prefix`` (key prefix). ``limit``
        caps the page size.
        """
        clauses = ["seq > ?"]
        params: list[Any] = [after_seq]
        if domains is not None:
            placeholders = ", ".join("?" for _ in domains)
            clauses.append(f"domain IN ({placeholders})")
            params.extend(domains)
        if namespace is not None:
            clauses.append("collection = ?")
            params.append(namespace)
        # prefix is applied in Python (LIKE escaping is fiddly; pages are bounded).
        where = " AND ".join(clauses)
        sql = (
            "SELECT seq, op, domain, collection, key, value, serializer, "
            "value_omitted, ts FROM change_log "
            f"WHERE {where} ORDER BY seq ASC"
        )
        if prefix is None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._infra._orchestrator.command():
            if prefix is None:
                rows = self._infra._store.execute(sql, tuple(params)).fetchall()
            else:
                # Scan in order, filter by prefix, stop once we have `limit`.
                cursor = self._infra._store.execute(sql, tuple(params))
                rows = []
                for row in cursor:
                    if row["key"].startswith(prefix):
                        rows.append(row)
                        if len(rows) >= limit:
                            break
        return [self._row_to_change(row) for row in rows]

    def prune(self, before_seq: int) -> int:
        """Delete persisted change_log rows with ``seq < before_seq``. Returns the
        number of rows removed."""
        with self._infra._orchestrator.command():
            cur = self._infra._store.execute(
                "DELETE FROM change_log WHERE seq < ?", (before_seq,)
            )
            return cur.rowcount

    def prune_before_ts(self, cutoff_ms: int) -> int:
        """Delete persisted change_log rows with ``ts < cutoff_ms``. Used by the
        age-based ``change_log_retention`` maintenance policy. Returns rows removed.
        """
        with self._infra._orchestrator.command():
            cur = self._infra._store.execute(
                "DELETE FROM change_log WHERE ts < ?", (cutoff_ms,)
            )
            return cur.rowcount

    def _row_to_change(self, row: Any) -> Change:
        value = None
        if row["value"] is not None:
            value = self._infra._serializer.loads(row["value"])
        return Change(
            seq=row["seq"],
            op=row["op"],
            domain=row["domain"],
            collection=row["collection"],
            key=row["key"],
            value=value,
            value_omitted=bool(row["value_omitted"]),
            ts=row["ts"],
        )

    # ------------------------------------------------------------------ #
    # Delivery thread (central dispatcher) + per-subscriber workers
    # ------------------------------------------------------------------ #
    def _ensure_thread(self) -> None:
        """Start the single daemon dispatcher thread if it is not already running.
        Caller holds ``self._lock``."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            name="pyInfra-changes-delivery",
            target=self._deliver_loop,
            daemon=True,
        )
        self._thread.start()

    def _deliver_loop(self) -> None:
        """The single daemon delivery thread: drains the central queue and fans each
        Change out to matching subscribers' OWN queues via a non-blocking offer. It
        never calls user code, so a slow/blocked subscriber can never stall the
        dispatcher or any other subscriber -- only its own queue backs up.
        """
        while True:
            change = self._queue.get()
            if change is _STOP:
                self._queue.task_done()
                return
            # Snapshot subscribers so a concurrent unsubscribe never breaks iteration.
            subscribers = list(self._subscribers.values())
            for sub in subscribers:
                try:
                    if sub.matches(change):
                        sub.offer(change)
                except Exception as exc:  # never let one subscriber stall the fan-out
                    self._report_error(exc)
            self._queue.task_done()

    def _report_error(self, exc: Exception) -> None:
        on_error = getattr(self._infra.config, "on_error", None)
        if on_error is None:
            return
        try:
            on_error("changes", exc)
        except Exception:
            pass

    def close(self, timeout: float = 5.0) -> None:
        """Stop the dispatcher and every subscriber worker cleanly (sentinel +
        bounded join)."""
        with self._lock:
            thread = self._thread
            self._thread = None
            subs = list(self._subscribers.values())
            self._subscribers.clear()
        if thread is not None and thread.is_alive():
            self._queue.put_nowait(_STOP)
            thread.join(timeout=timeout)
        for sub in subs:
            sub.stop(timeout=timeout)
