"""Distributed Counter domain."""

from __future__ import annotations

from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability


class CountersDomain:
    """In-memory counters with SQLite persistence and hourly trend tracking."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._values: dict[str, int] = {}
        self._dirty_names: set[str] = set()
        self.load_from_sqlite()

    def __getitem__(self, name: str) -> Any:
        """Return a ``CounterValue`` (int subclass) supporting atomic ``+=``."""
        from ..._views import CounterValue

        return CounterValue(self, name, self.get(name))

    def __setitem__(self, name: str, value: Any) -> None:
        """Apply the atomic ``+=`` no-op, or perform an absolute set/reset.

        ``counters[name] += n`` desugars to ``__setitem__(name, _COUNTER_APPLIED)``;
        the increment already happened in ``CounterValue.__iadd__`` so this is a
        no-op. A plain int is an absolute set (init/reset), done atomically inside
        one orchestrator command.
        """
        from ..._views import _COUNTER_APPLIED

        if value is _COUNTER_APPLIED:
            return
        if not isinstance(value, int):
            raise TypeError("counter value must be an int (absolute set) or use += / .incr().")
        with self._infra._orchestrator.command():
            self.reset(name)
            if value != 0:
                self.incr(name, value)

    def __contains__(self, name: str) -> bool:
        return name in self._values

    def incr(self, name: str, amount: int = 1) -> int:
        with self._infra._orchestrator.command():
            self._values[name] = self._values.get(name, 0) + amount
            self._dirty_names.add(name)
            # Update hourly bucket directly in SQLite
            ts = now_ms()
            hour = (ts // 3_600_000) * 3_600_000
            self._infra._store.execute(
                """
                INSERT INTO counter_hourly(name, hour, count) VALUES(?, ?, ?)
                ON CONFLICT(name, hour) DO UPDATE SET count = count + excluded.count
                """,
                (name, hour, amount),
            )
            return self._values[name]

    def get(self, name: str) -> int:
        return self._values.get(name, 0)

    def reset(self, name: str) -> None:
        with self._infra._orchestrator.command():
            self._values[name] = 0
            self._dirty_names.add(name)

    def trend(self, name: str, *, hours: int = 24) -> list[dict]:
        ts = now_ms()
        since = ts - hours * 3_600_000
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT hour, count FROM counter_hourly WHERE name = ? AND hour >= ? ORDER BY hour",
                (name, since),
            ).fetchall()
        return [{"hour": row["hour"], "count": row["count"]} for row in rows]

    def top(self, n: int = 10, *, prefix: str | None = None) -> list[dict]:
        items = [(k, v) for k, v in self._values.items()
                 if prefix is None or k.startswith(prefix)]
        items.sort(key=lambda x: x[1], reverse=True)
        return [{"name": k, "value": v} for k, v in items[:n]]

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [(name, self._values[name], now_ms()) for name in self._dirty_names if name in self._values]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                self._infra._store.executemany(
                    """
                    INSERT INTO counters(name, value, updated_at) VALUES(?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    dirty,
                )
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            self._dirty_names.clear()
            return len(dirty)

    def dirty_count(self) -> int:
        return len(self._dirty_names)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute("SELECT name, value FROM counters").fetchall()
        for row in rows:
            self._values[row["name"]] = row["value"]
