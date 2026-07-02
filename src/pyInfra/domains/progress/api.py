"""Progress domain.

Track progress of long-running background jobs.
"""

from __future__ import annotations

import json
from typing import Any

from ...clock import now_ms


class ProgressDomain:
    """High-frequency progress tracking with eventual durability."""

    default_durability = "eventual"

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._tasks: dict[str, dict] = {}
        self._dirty_ids: set[str] = set()
        self.load_from_sqlite()

    def __call__(
        self,
        task_id: str,
        *,
        total: int | None = None,
        label: str | None = None,
        metadata: dict | None = None,
    ) -> Any:
        """Return a context-manager ``ProgressBar`` (Tier 2)."""
        from ..._views import ProgressBar

        return ProgressBar(self, task_id, total=total, label=label, metadata=metadata)

    def __getitem__(self, task_id: str) -> dict | None:
        """Read the current task dict (``infra.progress[task_id]``)."""
        return self.get(task_id)

    def start(
        self,
        task_id: str,
        total: int | None = None,
        *,
        label: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        timestamp = now_ms()
        task = {
            "task_id": task_id,
            "status": "running",
            "current": 0,
            "total": total,
            "percent": 0.0 if total is not None else None,
            "message": None,
            "label": label,
            "metadata": metadata,
            "started_at": timestamp,
            "updated_at": timestamp,
            "completed_at": None,
        }
        with self._infra._orchestrator.command():
            self._tasks[task_id] = task
            self._dirty_ids.add(task_id)
        return dict(task)

    def update(
        self,
        task_id: str,
        *,
        current: int | None = None,
        increment: int | None = None,
        total: int | None = None,
        message: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        with self._infra._orchestrator.command():
            task = dict(self._tasks.get(task_id) or {})
            if not task:
                raise KeyError(f"Unknown task_id: {task_id}")
            if current is not None:
                task["current"] = current
            elif increment is not None:
                task["current"] = (task["current"] or 0) + increment
            if total is not None:
                task["total"] = total
            if message is not None:
                task["message"] = message
            if metadata is not None:
                task["metadata"] = metadata
            task["percent"] = self._calc_percent(task["current"], task["total"])
            task["updated_at"] = now_ms()
            self._tasks[task_id] = task
            self._dirty_ids.add(task_id)
            return dict(task)

    def complete(self, task_id: str, *, message: str | None = None) -> dict:
        with self._infra._orchestrator.command():
            task = dict(self._tasks.get(task_id) or {})
            if not task:
                raise KeyError(f"Unknown task_id: {task_id}")
            timestamp = now_ms()
            if task["total"] is not None:
                task["current"] = task["total"]
            task["status"] = "done"
            task["percent"] = 100.0 if task["total"] is not None else None
            if message is not None:
                task["message"] = message
            task["updated_at"] = timestamp
            task["completed_at"] = timestamp
            self._tasks[task_id] = task
            self._dirty_ids.add(task_id)
            return dict(task)

    def fail(self, task_id: str, error: str) -> dict:
        with self._infra._orchestrator.command():
            task = dict(self._tasks.get(task_id) or {})
            if not task:
                raise KeyError(f"Unknown task_id: {task_id}")
            timestamp = now_ms()
            task["status"] = "failed"
            task["message"] = error
            task["updated_at"] = timestamp
            task["completed_at"] = timestamp
            self._tasks[task_id] = task
            self._dirty_ids.add(task_id)
            return dict(task)

    def get(self, task_id: str) -> dict | None:
        with self._infra._orchestrator.command():
            task = self._tasks.get(task_id)
            if task is None:
                return None
            return dict(task)

    def delete(self, task_id: str) -> bool:
        with self._infra._orchestrator.command():
            if task_id not in self._tasks:
                return False
            del self._tasks[task_id]
            self._dirty_ids.discard(task_id)
            self._infra._store.execute(
                "DELETE FROM progress_tasks WHERE task_id = ?", (task_id,)
            )
            return True

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict]:
        with self._infra._orchestrator.command():
            result = []
            for task in sorted(self._tasks.values(), key=lambda t: t["started_at"]):
                if status is not None and task["status"] != status:
                    continue
                result.append(dict(task))
                if len(result) >= limit:
                    break
            return result

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = list(self._dirty_ids)
            if not dirty:
                return 0
            for task_id in dirty:
                task = self._tasks.get(task_id)
                if task is not None:
                    self._write_task(task)
            self._dirty_ids.clear()
            return len(dirty)

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            "SELECT task_id, status, current, total, message, label, metadata, serializer, started_at, updated_at, completed_at FROM progress_tasks"
        ).fetchall()
        for row in rows:
            row = dict(row)
            metadata = None
            if row.get("metadata"):
                try:
                    metadata = json.loads(row["metadata"])
                except Exception:
                    metadata = None
            current = row["current"] or 0
            total = row["total"]
            task = {
                "task_id": row["task_id"],
                "status": row["status"],
                "current": current,
                "total": total,
                "percent": self._calc_percent(current, total),
                "message": row["message"],
                "label": row["label"],
                "metadata": metadata,
                "started_at": row["started_at"],
                "updated_at": row["updated_at"],
                "completed_at": row["completed_at"],
            }
            self._tasks[row["task_id"]] = task

    def _calc_percent(self, current: int, total: int | None) -> float | None:
        if total is None or total == 0:
            return None
        return round(current / total * 100, 1)

    def _write_task(self, task: dict) -> None:
        metadata_json = json.dumps(task["metadata"]) if task.get("metadata") is not None else None
        self._infra._store.execute(
            """
            INSERT INTO progress_tasks(task_id, status, current, total, message, label, metadata, serializer, started_at, updated_at, completed_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                status=excluded.status,
                current=excluded.current,
                total=excluded.total,
                message=excluded.message,
                label=excluded.label,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at,
                completed_at=excluded.completed_at
            """,
            (
                task["task_id"],
                task["status"],
                task["current"],
                task["total"],
                task["message"],
                task["label"],
                metadata_json,
                task["started_at"],
                task["updated_at"],
                task["completed_at"],
            ),
        )
