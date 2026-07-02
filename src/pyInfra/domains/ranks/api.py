"""Leaderboard / Ranks domain."""

from __future__ import annotations

from typing import Any

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability


class RanksDomain:
    """In-memory leaderboard with SQLite persistence."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._scores: dict[tuple[str, str], float] = {}  # (board, member) -> score
        self._dirty_keys: set[tuple[str, str]] = set()
        self.load_from_sqlite()

    def __getitem__(self, board: str) -> Any:
        from ..._views import RankBoard

        return RankBoard(self, board)

    def add(self, board: str, member: str, score: float) -> None:
        with self._infra._orchestrator.command():
            self._scores[(board, member)] = score
            self._dirty_keys.add((board, member))

    def remove(self, board: str, member: str) -> bool:
        with self._infra._orchestrator.command():
            key = (board, member)
            if key not in self._scores:
                return False
            del self._scores[key]
            self._dirty_keys.discard(key)
            self._infra._store.execute(
                "DELETE FROM leaderboard_entries WHERE board = ? AND member = ?", (board, member)
            )
        return True

    def score(self, board: str, member: str) -> float | None:
        return self._scores.get((board, member))

    def rank(self, board: str, member: str, *, ascending: bool = False) -> int | None:
        key = (board, member)
        if key not in self._scores:
            return None
        target = self._scores[key]
        entries = [(k[1], v) for k, v in self._scores.items() if k[0] == board]
        entries.sort(key=lambda x: x[1], reverse=not ascending)
        for i, (m, _) in enumerate(entries):
            if m == member:
                return i + 1
        return None

    def top(self, board: str, n: int = 10, *, ascending: bool = False) -> list[dict]:
        entries = [(k[1], v) for k, v in self._scores.items() if k[0] == board]
        entries.sort(key=lambda x: x[1], reverse=not ascending)
        return [{"member": m, "score": s, "rank": i + 1} for i, (m, s) in enumerate(entries[:n])]

    def range(self, board: str, start: int, stop: int, *, ascending: bool = False) -> list[dict]:
        entries = [(k[1], v) for k, v in self._scores.items() if k[0] == board]
        entries.sort(key=lambda x: x[1], reverse=not ascending)
        return [{"member": m, "score": s, "rank": i + 1} for i, (m, s) in enumerate(entries[start:stop])]

    def count(self, board: str) -> int:
        return sum(1 for k in self._scores if k[0] == board)

    def boards(self) -> list[str]:
        return sorted({k[0] for k in self._scores})

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [(b, m, self._scores[(b, m)], now_ms()) for b, m in self._dirty_keys if (b, m) in self._scores]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                self._infra._store.executemany(
                    """
                    INSERT INTO leaderboard_entries(board, member, score, updated_at) VALUES(?, ?, ?, ?)
                    ON CONFLICT(board, member) DO UPDATE SET score=excluded.score, updated_at=excluded.updated_at
                    """,
                    dirty,
                )
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            self._dirty_keys.clear()
            return len(dirty)

    def dirty_count(self) -> int:
        return len(self._dirty_keys)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT board, member, score FROM leaderboard_entries"
        ).fetchall()
        for row in rows:
            self._scores[(row["board"], row["member"])] = row["score"]
