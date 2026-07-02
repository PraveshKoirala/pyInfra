"""KV domain.

This file intentionally contains the full KV behavior: memory state, SQLite
loading, flushing, and the public methods. Keeping the domain self-contained
makes it easy to read without bouncing through many files.
"""

from __future__ import annotations

import builtins
from typing import Any

from ...clock import now_ms, ttl_to_expires_at
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import KVEntry


class KVDomain:
    """Namespaced key/value storage with selectable durability."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._entries: dict[tuple[str, str], KVEntry] = {}
        self._dirty_keys: set[tuple[str, str]] = set()
        self._deleted_keys: set[tuple[str, str]] = set()
        self.load_from_sqlite()

    def __getitem__(self, namespace: str) -> Any:
        """Return a dict-style ``KVNamespace`` view for ``namespace``."""
        from ..._views import KVNamespace

        return KVNamespace(self, namespace)

    def set(self, namespace: str, key: str, value: Any, *, ttl: float | int | None = None, durability: str | None = None) -> None:
        durability = self._durability(durability)
        expires_at = ttl_to_expires_at(ttl)
        timestamp = now_ms()
        entry_key = self._entry_key(namespace, key)

        with self._infra._orchestrator.command():
            self._infra._enforce_payload_limit(value, "kv")
            self._infra._enforce_storage_limits()
            old = self._entries.get(entry_key)
            entry = KVEntry(
                namespace=namespace,
                key=key,
                value=value,
                expires_at=expires_at,
                created_at=old.created_at if old else timestamp,
                updated_at=timestamp,
            )

            if durability == STRICT:
                self._write_entry(entry)
                if in_strict_transaction(self._infra):
                    def _commit(entry=entry, entry_key=entry_key) -> None:
                        self._publish_set(entry_key, entry)
                        self._emit_set(entry)
                    after_strict_commit(self._infra, _commit)
                else:
                    self._publish_set(entry_key, entry)
                    self._emit_set(entry)
                return

            self._infra._enforce_dirty_write_limit()
            self._publish_set(entry_key, entry)
            self._dirty_keys.add(entry_key)
            self._deleted_keys.discard(entry_key)
            self._emit_set(entry)

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        with self._infra._orchestrator.command():
            entry_key = self._entry_key(namespace, key)
            if getattr(self._infra.config, "multiprocess", False):
                return self._get_from_sqlite(namespace, key, default)
            entry = self._entries.get(entry_key)
            if entry is None:
                return default
            if entry.expired(now_ms()):
                self._delete_in_memory(entry_key, mark_dirty=True)
                return default
            return entry.value

    def _get_from_sqlite(self, namespace: str, key: str, default: Any = None) -> Any:
        """Read directly from SQLite for multiprocess-safe reads."""
        ts = now_ms()
        row = self._infra._store.execute(
            """
            SELECT value, expires_at FROM kv_entries
            WHERE namespace = ? AND key = ?
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (namespace, key, ts),
        ).fetchone()
        if row is None:
            return default
        return self._infra._serializer.loads(row["value"])

    def delete(self, namespace: str, key: str, *, durability: str | None = None) -> None:
        durability = self._durability(durability)
        entry_key = self._entry_key(namespace, key)

        with self._infra._orchestrator.command():
            if durability == STRICT:
                self._delete_entry(namespace, key)
                if in_strict_transaction(self._infra):
                    def _commit(entry_key=entry_key, namespace=namespace, key=key) -> None:
                        self._publish_delete(entry_key)
                        self._emit_delete(namespace, key)
                    after_strict_commit(self._infra, _commit)
                else:
                    self._publish_delete(entry_key)
                    self._emit_delete(namespace, key)
                return

            self._delete_in_memory(entry_key, mark_dirty=True)
            self._emit_delete(namespace, key)

    def has(self, namespace: str, key: str) -> bool:
        missing = object()
        return self.get(namespace, key, missing) is not missing

    def list(self, namespace: str, prefix: str | None = None, limit: int | None = None) -> dict[str, Any]:
        with self._infra._orchestrator.command():
            output: dict[str, Any] = {}
            current_time = now_ms()
            for (entry_namespace, entry_key), entry in sorted(list(self._entries.items())):
                if entry_namespace != namespace:
                    continue
                if prefix is not None and not entry_key.startswith(prefix):
                    continue
                if entry.expired(current_time):
                    self._delete_in_memory((entry_namespace, entry_key), mark_dirty=True)
                    continue
                output[entry_key] = entry.value
                if limit is not None and len(output) >= limit:
                    break
            return output

    def incr(self, namespace: str, key: str, amount: int = 1, *, ttl: float | int | None = None, durability: str | None = None) -> int:
        with self._infra._orchestrator.command():
            entry_key = self._entry_key(namespace, key)
            entry = self._entries.get(entry_key)
            current = 0
            if entry is not None and not entry.expired(now_ms()):
                if not isinstance(entry.value, int):
                    raise TypeError(f"KV value {namespace}/{key} is not an integer.")
                current = entry.value
            new_value = current + amount
            self.set(namespace, key, new_value, ttl=ttl, durability=durability)
            return new_value

    def clear(self, namespace: str, *, prefix: str | None = None, durability: str | None = None) -> None:
        keys = list(self.list(namespace, prefix=prefix).keys())
        for key in keys:
            self.delete(namespace, key, durability=durability)

    def flush(self) -> int:
        """Write dirty eventual KV changes to SQLite and return rows touched."""
        with self._infra._orchestrator.command():
            dirty_entries = [self._entries[key] for key in self._dirty_keys if key in self._entries]
            deleted_keys = list(self._deleted_keys)
            if not dirty_entries and not deleted_keys:
                return 0

            self._infra._store.begin()
            try:
                self._write_entries(dirty_entries)
                self._delete_entries(deleted_keys)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise

            touched = len(dirty_entries) + len(deleted_keys)
            self._dirty_keys.clear()
            self._deleted_keys.clear()
            return touched

    def load_from_sqlite(self) -> None:
        """Load persisted rows into memory during startup."""
        current_time = now_ms()
        rows = self._infra._store.execute(
            """
            SELECT namespace, key, value, serializer, expires_at, created_at, updated_at
            FROM kv_entries
            WHERE expires_at IS NULL OR expires_at > ?
            """,
            (current_time,),
        ).fetchall()
        for row in rows:
            value = self._infra._serializer.loads(row["value"])
            entry = KVEntry(
                namespace=row["namespace"],
                key=row["key"],
                value=value,
                expires_at=row["expires_at"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            self._entries[(entry.namespace, entry.key)] = entry
        self._infra._store.execute("DELETE FROM kv_entries WHERE expires_at IS NOT NULL AND expires_at <= ?", (current_time,))

    def dirty_count(self) -> int:
        return len(self._dirty_keys) + len(self._deleted_keys)

    def _durability(self, durability: str | None) -> str:
        default = STRICT if in_strict_transaction(self._infra) else self.default_durability
        return normalize_durability(durability, default)

    def _entry_key(self, namespace: str, key: str) -> tuple[str, str]:
        if not namespace:
            raise ValueError("namespace is required.")
        if not key:
            raise ValueError("key is required.")
        return namespace, key

    def _publish_set(self, entry_key: tuple[str, str], entry: KVEntry) -> None:
        self._entries[entry_key] = entry
        self._dirty_keys.discard(entry_key)
        self._deleted_keys.discard(entry_key)

    def _publish_delete(self, entry_key: tuple[str, str]) -> None:
        self._entries.pop(entry_key, None)
        self._dirty_keys.discard(entry_key)
        self._deleted_keys.discard(entry_key)

    def _emit_set(self, entry: KVEntry) -> None:
        """CDC: record a kv ``set`` (called after the in-memory publish so the feed
        order equals commit order). Guarded by ``changes.active``."""
        if self._infra.changes.active:
            self._infra.changes._record("set", "kv", entry.namespace, entry.key, entry.value)

    def _emit_delete(self, namespace: str, key: str) -> None:
        """CDC: record a kv ``delete`` (called after the in-memory publish)."""
        if self._infra.changes.active:
            self._infra.changes._record("delete", "kv", namespace, key, None)

    def _delete_in_memory(self, entry_key: tuple[str, str], *, mark_dirty: bool) -> None:
        self._entries.pop(entry_key, None)
        self._dirty_keys.discard(entry_key)
        if mark_dirty:
            self._deleted_keys.add(entry_key)

    def _write_entry(self, entry: KVEntry) -> None:
        payload = self._infra._serializer.dumps(entry.value)
        self._infra._store.execute(
            """
            INSERT INTO kv_entries(namespace, key, value, serializer, expires_at, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, key) DO UPDATE SET
                value=excluded.value,
                serializer=excluded.serializer,
                expires_at=excluded.expires_at,
                updated_at=excluded.updated_at
            """,
            (
                entry.namespace,
                entry.key,
                payload,
                self._infra._serializer.name,
                entry.expires_at,
                entry.created_at,
                entry.updated_at,
            ),
        )

    def _write_entries(self, entries: builtins.list[KVEntry]) -> None:
        if not entries:
            return
        serializer_name = self._infra._serializer.name
        rows = [
            (
                entry.namespace,
                entry.key,
                self._infra._serializer.dumps(entry.value),
                serializer_name,
                entry.expires_at,
                entry.created_at,
                entry.updated_at,
            )
            for entry in entries
        ]
        self._infra._store.executemany(
            """
            INSERT INTO kv_entries(namespace, key, value, serializer, expires_at, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, key) DO UPDATE SET
                value=excluded.value,
                serializer=excluded.serializer,
                expires_at=excluded.expires_at,
                updated_at=excluded.updated_at
            """,
            rows,
        )

    def _delete_entry(self, namespace: str, key: str) -> None:
        self._infra._store.execute("DELETE FROM kv_entries WHERE namespace = ? AND key = ?", (namespace, key))

    def _delete_entries(self, keys: builtins.list[tuple[str, str]]) -> None:
        if keys:
            self._infra._store.executemany("DELETE FROM kv_entries WHERE namespace = ? AND key = ?", keys)
