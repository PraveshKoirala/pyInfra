"""Metrics domain.

Metrics are local rollups for introspection. They are not a Prometheus
replacement; they are deliberately small and easy to inspect.
"""

from __future__ import annotations

import json
from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, normalize_durability
from .records import MetricRollup

COUNTER = "counter"
GAUGE = "gauge"
OBSERVATION = "observation"


class MetricsDomain:
    """Memory-first metrics with eventual SQLite rollups."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._rollups: dict[tuple[str, str, str], MetricRollup] = {}
        self._dirty_keys: set[tuple[str, str, str]] = set()
        self.load_from_sqlite()

    def incr(self, name: str, amount: float = 1, tags: dict[str, str] | None = None, *, durability: str | None = None) -> None:
        self._validate_name(name)
        durability = normalize_durability(durability, self.default_durability)
        key = self._key(name, COUNTER, tags)
        with self._infra._orchestrator.command():
            old = self._rollups.get(key)
            value = (old.value if old and old.value is not None else 0) + amount
            rollup = MetricRollup(
                name=name,
                kind=COUNTER,
                tags=dict(tags or {}),
                value=value,
                count=old.count + 1 if old else 1,
                total=(old.total if old else 0) + amount,
                min=value,
                max=value,
                updated_at=now_ms(),
            )
            self._save(rollup, durability)

    def gauge(self, name: str, value: float, tags: dict[str, str] | None = None, *, durability: str | None = None) -> None:
        self._validate_name(name)
        durability = normalize_durability(durability, self.default_durability)
        key = self._key(name, GAUGE, tags)
        with self._infra._orchestrator.command():
            old = self._rollups.get(key)
            rollup = MetricRollup(
                name=name,
                kind=GAUGE,
                tags=dict(tags or {}),
                value=value,
                count=old.count + 1 if old else 1,
                total=value,
                min=value,
                max=value,
                updated_at=now_ms(),
            )
            self._save(rollup, durability)

    def observe(self, name: str, value: float, tags: dict[str, str] | None = None, *, durability: str | None = None) -> None:
        self._validate_name(name)
        durability = normalize_durability(durability, self.default_durability)
        key = self._key(name, OBSERVATION, tags)
        with self._infra._orchestrator.command():
            old = self._rollups.get(key)
            rollup = MetricRollup(
                name=name,
                kind=OBSERVATION,
                tags=dict(tags or {}),
                value=value,
                count=old.count + 1 if old else 1,
                total=(old.total if old else 0) + value,
                min=min(old.min, value) if old and old.min is not None else value,
                max=max(old.max, value) if old and old.max is not None else value,
                updated_at=now_ms(),
            )
            self._save(rollup, durability)

    def get(self, name: str | None = None, tags: dict[str, str] | None = None) -> list[MetricRollup]:
        tags_key = self._tags_key(tags) if tags is not None else None
        with self._infra._orchestrator.command():
            output = []
            for key, rollup in sorted(self._rollups.items()):
                metric_name, _kind, metric_tags_key = key
                if name is not None and metric_name != name:
                    continue
                if tags_key is not None and metric_tags_key != tags_key:
                    continue
                output.append(rollup)
            return output

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        with self._infra._orchestrator.command():
            output: dict[str, list[dict[str, Any]]] = {}
            for rollup in self.get():
                output.setdefault(rollup.name, []).append(
                    {
                        "kind": rollup.kind,
                        "tags": rollup.tags,
                        "value": rollup.value,
                        "count": rollup.count,
                        "total": rollup.total,
                        "min": rollup.min,
                        "max": rollup.max,
                        "updated_at": rollup.updated_at,
                    }
                )
            return output

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._rollups[key] for key in self._dirty_keys if key in self._rollups]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for rollup in dirty:
                    self._write_rollup(rollup)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_keys.clear()
            return touched

    def prune(self, *, older_than: int) -> int:
        """Delete metric rollups older than a cutoff timestamp in milliseconds."""
        with self._infra._orchestrator.command():
            removable = [
                key
                for key, rollup in self._rollups.items()
                if rollup.updated_at <= older_than
            ]
            if not removable:
                return 0
            self._infra._store.executemany(
                "DELETE FROM metric_rollups WHERE name = ? AND kind = ? AND tags_key = ?",
                removable,
            )
            for key in removable:
                self._rollups.pop(key, None)
                self._dirty_keys.discard(key)
            return len(removable)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT name, kind, tags_key, tags, serializer, value, count, total, min, max, updated_at
            FROM metric_rollups
            """
        ).fetchall()
        for row in rows:
            tags = self._infra._serializer.loads(row["tags"])
            rollup = MetricRollup(
                name=row["name"],
                kind=row["kind"],
                tags=tags,
                value=row["value"],
                count=row["count"],
                total=row["total"],
                min=row["min"],
                max=row["max"],
                updated_at=row["updated_at"],
            )
            self._rollups[(rollup.name, rollup.kind, row["tags_key"])] = rollup

    def dirty_count(self) -> int:
        return len(self._dirty_keys)

    def _save(self, rollup: MetricRollup, durability: str) -> None:
        key = self._key(rollup.name, rollup.kind, rollup.tags)
        self._rollups[key] = rollup
        if durability == EVENTUAL:
            self._dirty_keys.add(key)
        else:
            self._write_rollup(rollup)
            self._dirty_keys.discard(key)

    def _write_rollup(self, rollup: MetricRollup) -> None:
        tags_key = self._tags_key(rollup.tags)
        self._infra._store.execute(
            """
            INSERT INTO metric_rollups(
                name, kind, tags_key, tags, serializer, value, count, total, min, max, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name, kind, tags_key) DO UPDATE SET
                tags=excluded.tags,
                serializer=excluded.serializer,
                value=excluded.value,
                count=excluded.count,
                total=excluded.total,
                min=excluded.min,
                max=excluded.max,
                updated_at=excluded.updated_at
            """,
            (
                rollup.name,
                rollup.kind,
                tags_key,
                self._infra._serializer.dumps(rollup.tags),
                self._infra._serializer.name,
                rollup.value,
                rollup.count,
                rollup.total,
                rollup.min,
                rollup.max,
                rollup.updated_at,
            ),
        )

    def _key(self, name: str, kind: str, tags: dict[str, str] | None) -> tuple[str, str, str]:
        return name, kind, self._tags_key(tags)

    def _tags_key(self, tags: dict[str, str] | None) -> str:
        normalized = {str(key): str(value) for key, value in sorted((tags or {}).items())}
        return json.dumps(normalized, sort_keys=True, separators=(",", ":"))

    def _validate_name(self, name: str) -> None:
        if not name:
            raise ValueError("name is required.")
