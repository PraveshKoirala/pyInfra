"""Rate Limits domain.

The MVP uses fixed-window counters. It is simple, fast, and enough for many
single-node application limits.
"""

from __future__ import annotations

from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import RateLimitWindow


class RateLimitsDomain:
    """Fixed-window rate limiter."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._windows: dict[tuple[str, str, int, int], RateLimitWindow] = {}
        self._dirty_keys: set[tuple[str, str, int, int]] = set()
        self.load_from_sqlite()

    def check(
        self,
        namespace: str,
        key: str,
        *,
        limit: int,
        window: int | float | str,
        durability: str | None = None,
        now: int | None = None,
    ) -> bool:
        if not namespace:
            raise ValueError("namespace is required.")
        if not key:
            raise ValueError("key is required.")
        if limit <= 0:
            raise ValueError("limit must be positive.")
        durability = normalize_durability(durability, self.default_durability)
        timestamp = now_ms() if now is None else now
        window_ms = self._window_ms(window)
        window_start = (timestamp // window_ms) * window_ms
        entry_key = (namespace, key, window_ms, window_start)

        with self._infra._orchestrator.command():
            old = self._windows.get(entry_key)
            count = (old.count if old else 0) + 1
            item = RateLimitWindow(
                namespace=namespace,
                key=key,
                window_ms=window_ms,
                window_start=window_start,
                count=count,
                updated_at=timestamp,
            )
            self._save(item, durability)
            return count <= limit

    def check_sliding(
        self,
        namespace: str,
        key: str,
        *,
        limit: int,
        window: int | float | str,
        durability: str | None = None,
        now: int | None = None,
    ) -> bool:
        """Sliding-window rate check using a two-window weighted approximation.

        More accurate than fixed-window because it avoids the boundary burst
        problem.  Uses the same storage as ``check`` — no new tables required.

        The sliding count is estimated as::

            prev_count × (1 − elapsed / window_ms) + curr_count

        where ``elapsed`` is how far into the current window we are.
        """
        if not namespace:
            raise ValueError("namespace is required.")
        if not key:
            raise ValueError("key is required.")
        if limit <= 0:
            raise ValueError("limit must be positive.")
        durability = normalize_durability(durability, self.default_durability)
        timestamp = now_ms() if now is None else now
        window_ms = self._window_ms(window)
        window_start = (timestamp // window_ms) * window_ms
        prev_window_start = window_start - window_ms

        with self._infra._orchestrator.command():
            curr = self._windows.get((namespace, key, window_ms, window_start))
            prev = self._windows.get((namespace, key, window_ms, prev_window_start))

            elapsed_fraction = (timestamp - window_start) / window_ms
            prev_weight = 1.0 - elapsed_fraction

            prev_count = prev.count if prev else 0
            new_curr_count = (curr.count if curr else 0) + 1  # this request

            sliding_estimate = prev_count * prev_weight + new_curr_count

            # Always record the request in the current window
            item = RateLimitWindow(
                namespace=namespace,
                key=key,
                window_ms=window_ms,
                window_start=window_start,
                count=new_curr_count,
                updated_at=timestamp,
            )
            self._save(item, durability)
            return sliding_estimate <= limit

    def get(self, namespace: str, key: str, *, window: int | float | str, now: int | None = None) -> RateLimitWindow | None:
        timestamp = now_ms() if now is None else now
        window_ms = self._window_ms(window)
        window_start = (timestamp // window_ms) * window_ms
        with self._infra._orchestrator.command():
            return self._windows.get((namespace, key, window_ms, window_start))

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._windows[key] for key in self._dirty_keys if key in self._windows]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for item in dirty:
                    self._write_window(item)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_keys.clear()
            return touched

    def prune(self, *, older_than: int) -> int:
        """Delete rate-limit windows older than a cutoff timestamp in milliseconds."""
        with self._infra._orchestrator.command():
            removable = [
                key
                for key, item in self._windows.items()
                if item.updated_at <= older_than
            ]
            if not removable:
                return 0
            self._infra._store.executemany(
                """
                DELETE FROM rate_limit_windows
                WHERE namespace = ? AND key = ? AND window_ms = ? AND window_start = ?
                """,
                removable,
            )
            for key in removable:
                self._windows.pop(key, None)
                self._dirty_keys.discard(key)
            return len(removable)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT namespace, key, window_ms, window_start, count, updated_at
            FROM rate_limit_windows
            """
        ).fetchall()
        for row in rows:
            item = RateLimitWindow(
                namespace=row["namespace"],
                key=row["key"],
                window_ms=row["window_ms"],
                window_start=row["window_start"],
                count=row["count"],
                updated_at=row["updated_at"],
            )
            self._windows[(item.namespace, item.key, item.window_ms, item.window_start)] = item

    def dirty_count(self) -> int:
        return len(self._dirty_keys)

    def _save(self, item: RateLimitWindow, durability: str) -> None:
        entry_key = (item.namespace, item.key, item.window_ms, item.window_start)
        if durability == STRICT:
            self._write_window(item)
            if in_strict_transaction(self._infra):
                after_strict_commit(self._infra, lambda item=item: self._publish_clean(item))
            else:
                self._publish_clean(item)
            return
        self._windows[entry_key] = item
        self._dirty_keys.add(entry_key)

    def _publish_clean(self, item: RateLimitWindow) -> None:
        entry_key = (item.namespace, item.key, item.window_ms, item.window_start)
        self._windows[entry_key] = item
        self._dirty_keys.discard(entry_key)

    def _write_window(self, item: RateLimitWindow) -> None:
        self._infra._store.execute(
            """
            INSERT INTO rate_limit_windows(namespace, key, window_ms, window_start, count, updated_at)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(namespace, key, window_ms, window_start) DO UPDATE SET
                count=excluded.count,
                updated_at=excluded.updated_at
            """,
            (item.namespace, item.key, item.window_ms, item.window_start, item.count, item.updated_at),
        )

    def _window_ms(self, window: int | float | str) -> int:
        if isinstance(window, str):
            text = window.strip().lower()
            if len(text) < 2:
                raise ValueError("window string must look like '5s', '10m', '2h', or '1d'.")
            amount = float(text[:-1])
            unit = text[-1]
            factors = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
            if unit not in factors:
                raise ValueError("window unit must be one of: s, m, h, d.")
            millis = int(amount * factors[unit])
        else:
            # int/float window is in milliseconds — consistent with the ``now`` parameter
            # which is also in milliseconds.
            millis = int(window)
        if millis <= 0:
            raise ValueError("window must be positive.")
        return millis
