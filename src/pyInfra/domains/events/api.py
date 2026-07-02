"""Event Log domain.

The Event Log is append-only local history. Events can be eventual or strict;
strict appends commit to SQLite before memory is published.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import Event


class EventLogDomain:
    """Append-only event log."""

    default_durability = EVENTUAL

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._events: list[Event] = []
        self._dirty_ids: set[str] = set()
        self._next_position = 1
        self.load_from_sqlite()

    def append(
        self,
        stream: str,
        event_type: str,
        payload: Any = None,
        *,
        durability: str | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> str:
        if not stream:
            raise ValueError("stream is required.")
        if not event_type:
            raise ValueError("event_type is required.")
        default = STRICT if in_strict_transaction(self._infra) else self.default_durability
        durability = normalize_durability(durability, default)

        with self._infra._orchestrator.command():
            self._infra._enforce_payload_limit(payload, "event")
            self._infra._enforce_storage_limits()
            event = Event(
                id=uuid4().hex,
                position=self._next_position,
                stream=stream,
                event_type=event_type,
                payload=payload,
                correlation_id=correlation_id,
                causation_id=causation_id,
                created_at=now_ms(),
            )
            self._next_position += 1

            if durability == STRICT:
                self._write_event(event)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda event=event: self._publish_clean(event))
                else:
                    self._publish_clean(event)
                return event.id

            self._infra._enforce_dirty_write_limit()
            self._events.append(event)
            self._dirty_ids.add(event.id)
            return event.id

    def read(self, stream: str | None = None, after_id: str | None = None, limit: int = 100) -> list[Event]:
        with self._infra._orchestrator.command():
            after_position = 0
            if after_id is not None:
                for event in self._events:
                    if event.id == after_id:
                        after_position = event.position
                        break
            output = []
            for event in sorted(self._events, key=lambda item: item.position):
                if stream is not None and event.stream != stream:
                    continue
                if event.position <= after_position:
                    continue
                output.append(event)
                if len(output) >= limit:
                    break
            return output

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [event for event in self._events if event.id in self._dirty_ids]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                self._write_events(dirty)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_ids.clear()
            return touched

    def prune(self, *, older_than: int) -> int:
        """Delete events older than a cutoff timestamp in milliseconds."""
        with self._infra._orchestrator.command():
            removable = [event for event in self._events if event.created_at <= older_than]
            if not removable:
                return 0
            removable_ids = {event.id for event in removable}
            self._infra._store.executemany("DELETE FROM events WHERE id = ?", [(event_id,) for event_id in removable_ids])
            self._events = [event for event in self._events if event.id not in removable_ids]
            self._dirty_ids.difference_update(removable_ids)
            return len(removable)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT id, position, stream, event_type, payload, serializer,
                   correlation_id, causation_id, created_at
            FROM events
            ORDER BY position
            """
        ).fetchall()
        for row in rows:
            event = Event(
                id=row["id"],
                position=row["position"],
                stream=row["stream"],
                event_type=row["event_type"],
                payload=self._infra._serializer.loads(row["payload"]),
                correlation_id=row["correlation_id"],
                causation_id=row["causation_id"],
                created_at=row["created_at"],
            )
            self._events.append(event)
        if self._events:
            self._next_position = max(event.position for event in self._events) + 1

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def _publish_clean(self, event: Event) -> None:
        self._events.append(event)
        self._dirty_ids.discard(event.id)

    def _write_event(self, event: Event) -> None:
        self._infra._store.execute(
            """
            INSERT INTO events(
                id, position, stream, event_type, payload, serializer,
                correlation_id, causation_id, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.position,
                event.stream,
                event.event_type,
                self._infra._serializer.dumps(event.payload),
                self._infra._serializer.name,
                event.correlation_id,
                event.causation_id,
                event.created_at,
            ),
        )

    def _write_events(self, events: list[Event]) -> None:
        if not events:
            return
        serializer_name = self._infra._serializer.name
        rows = [
            (
                event.id,
                event.position,
                event.stream,
                event.event_type,
                self._infra._serializer.dumps(event.payload),
                serializer_name,
                event.correlation_id,
                event.causation_id,
                event.created_at,
            )
            for event in events
        ]
        self._infra._store.executemany(
            """
            INSERT INTO events(
                id, position, stream, event_type, payload, serializer,
                correlation_id, causation_id, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

