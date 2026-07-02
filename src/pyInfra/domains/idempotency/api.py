"""Idempotency domain.

Idempotency protects important workflows from duplicate request processing.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any, Literal

from ...clock import now_ms, ttl_to_expires_at
from ...durability import STRICT, normalize_durability
from ...errors import IdempotencyConflict
from ...strict import after_strict_commit, in_strict_transaction
from .records import COMPLETED, FAILED, RESERVED, IdempotencyEntry


class IdempotencyDomain:
    """Strict-by-default idempotency key store."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._entries: dict[tuple[str, str], IdempotencyEntry] = {}
        self._dirty_keys: set[tuple[str, str]] = set()
        self.load_from_sqlite()

    def __call__(self, namespace: str, key: str, *, fingerprint: str | None = None, ttl: float | int | None = None) -> "IdempotencyContext":
        return IdempotencyContext(self, namespace, key, fingerprint=fingerprint, ttl=ttl)

    def reserve(
        self,
        namespace: str,
        key: str,
        fingerprint: str | None = None,
        *,
        ttl: float | int | None = None,
        durability: str | None = None,
    ) -> IdempotencyEntry:
        durability = normalize_durability(durability, self.default_durability)
        entry_key = self._entry_key(namespace, key)
        timestamp = now_ms()

        with self._infra._orchestrator.command():
            existing = self._entries.get(entry_key)
            if existing is not None and existing.expired(timestamp):
                existing = None
                self._entries.pop(entry_key, None)
            if existing is not None:
                self._check_reuse(existing, fingerprint)
                return existing

            entry = IdempotencyEntry(
                namespace=namespace,
                key=key,
                fingerprint=fingerprint,
                status=RESERVED,
                result=None,
                error=None,
                expires_at=ttl_to_expires_at(ttl),
                created_at=timestamp,
                updated_at=timestamp,
            )
            self._save(entry, durability)
            return entry

    def complete(self, namespace: str, key: str, result: Any = None, *, durability: str | None = None) -> IdempotencyEntry:
        durability = normalize_durability(durability, self.default_durability)
        with self._infra._orchestrator.command():
            entry = self._require_entry(namespace, key)
            updated = entry.with_changes(status=COMPLETED, result=result, error=None, updated_at=now_ms())
            self._save(updated, durability)
            return updated

    def fail(self, namespace: str, key: str, error: str | None = None, *, durability: str | None = None) -> IdempotencyEntry:
        durability = normalize_durability(durability, self.default_durability)
        with self._infra._orchestrator.command():
            entry = self._require_entry(namespace, key)
            updated = entry.with_changes(status=FAILED, error=error, updated_at=now_ms())
            self._save(updated, durability)
            return updated

    def get(self, namespace: str, key: str) -> IdempotencyEntry | None:
        with self._infra._orchestrator.command():
            entry_key = self._entry_key(namespace, key)
            entry = self._entries.get(entry_key)
            if entry is None:
                return None
            if entry.expired(now_ms()):
                self._entries.pop(entry_key, None)
                return None
            return entry

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._entries[key] for key in self._dirty_keys if key in self._entries]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for entry in dirty:
                    self._write_entry(entry)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_keys.clear()
            return touched

    def prune(self, *, older_than: int, statuses: set[str] | None = None) -> int:
        """Delete idempotency entries older than a cutoff timestamp in milliseconds."""
        statuses = statuses or {COMPLETED, FAILED}
        with self._infra._orchestrator.command():
            removable = [
                key
                for key, entry in self._entries.items()
                if entry.status in statuses and entry.updated_at <= older_than
            ]
            if not removable:
                return 0
            self._infra._store.executemany(
                "DELETE FROM idempotency_entries WHERE namespace = ? AND key = ?",
                removable,
            )
            for key in removable:
                self._entries.pop(key, None)
                self._dirty_keys.discard(key)
            return len(removable)

    def load_from_sqlite(self) -> None:
        timestamp = now_ms()
        rows = self._infra._store.execute(
            """
            SELECT namespace, key, fingerprint, status, result, serializer, error,
                   expires_at, created_at, updated_at
            FROM idempotency_entries
            WHERE expires_at IS NULL OR expires_at > ?
            """,
            (timestamp,),
        ).fetchall()
        for row in rows:
            entry = IdempotencyEntry(
                namespace=row["namespace"],
                key=row["key"],
                fingerprint=row["fingerprint"],
                status=row["status"],
                result=self._infra._serializer.loads(row["result"]),
                error=row["error"],
                expires_at=row["expires_at"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            self._entries[(entry.namespace, entry.key)] = entry
        self._infra._store.execute("DELETE FROM idempotency_entries WHERE expires_at IS NOT NULL AND expires_at <= ?", (timestamp,))

    def dirty_count(self) -> int:
        return len(self._dirty_keys)

    def _save(self, entry: IdempotencyEntry, durability: str) -> None:
        entry_key = (entry.namespace, entry.key)
        if durability == STRICT:
            self._write_entry(entry)
            if in_strict_transaction(self._infra):
                after_strict_commit(self._infra, lambda entry=entry: self._publish_clean(entry))
            else:
                self._publish_clean(entry)
            return
        self._entries[entry_key] = entry
        self._dirty_keys.add(entry_key)

    def _publish_clean(self, entry: IdempotencyEntry) -> None:
        entry_key = (entry.namespace, entry.key)
        self._entries[entry_key] = entry
        self._dirty_keys.discard(entry_key)

    def _write_entry(self, entry: IdempotencyEntry) -> None:
        self._infra._store.execute(
            """
            INSERT INTO idempotency_entries(
                namespace, key, fingerprint, status, result, serializer, error,
                expires_at, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, key) DO UPDATE SET
                fingerprint=excluded.fingerprint,
                status=excluded.status,
                result=excluded.result,
                serializer=excluded.serializer,
                error=excluded.error,
                expires_at=excluded.expires_at,
                updated_at=excluded.updated_at
            """,
            (
                entry.namespace,
                entry.key,
                entry.fingerprint,
                entry.status,
                self._infra._serializer.dumps(entry.result),
                self._infra._serializer.name,
                entry.error,
                entry.expires_at,
                entry.created_at,
                entry.updated_at,
            ),
        )

    def _check_reuse(self, entry: IdempotencyEntry, fingerprint: str | None) -> None:
        if entry.fingerprint != fingerprint:
            raise IdempotencyConflict("Idempotency key reused with a different fingerprint.")
        if entry.status == RESERVED:
            raise IdempotencyConflict("Idempotency key is already reserved.")

    def _require_entry(self, namespace: str, key: str) -> IdempotencyEntry:
        entry = self.get(namespace, key)
        if entry is None:
            raise KeyError(f"Unknown idempotency key: {namespace}/{key}")
        return entry

    def _entry_key(self, namespace: str, key: str) -> tuple[str, str]:
        if not namespace:
            raise ValueError("namespace is required.")
        if not key:
            raise ValueError("key is required.")
        return namespace, key


class IdempotencyContext:
    """Context manager used by ``with infra.idempotency(...)``."""

    def __init__(self, domain: IdempotencyDomain, namespace: str, key: str, *, fingerprint: str | None, ttl: float | int | None) -> None:
        self._domain = domain
        self._namespace = namespace
        self._key = key
        self._fingerprint = fingerprint
        self._ttl = ttl

    def __enter__(self) -> IdempotencyEntry:
        return self._domain.reserve(self._namespace, self._key, self._fingerprint, ttl=self._ttl)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        if exc_type is None:
            self._domain.complete(self._namespace, self._key)
        else:
            self._domain.fail(self._namespace, self._key, str(exc) if exc else None)
        return False
