"""Audit domain.

Audit records are append-only and strict by default. They are meant for important
business and security events, not debug logging.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import AuditRecord


class AuditDomain:
    """Append-only audit log."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._records: list[AuditRecord] = []
        self._dirty_ids: set[str] = set()
        self.load_from_sqlite()

    def record(
        self,
        action: str,
        *,
        actor: str | None = None,
        resource: str | None = None,
        payload: Any = None,
        correlation_id: str | None = None,
        durability: str | None = None,
    ) -> str:
        if not action:
            raise ValueError("action is required.")
        durability = normalize_durability(durability, self.default_durability)
        record = AuditRecord(
            id=uuid4().hex,
            action=action,
            actor=actor,
            resource=resource,
            payload=payload,
            correlation_id=correlation_id,
            created_at=now_ms(),
        )

        with self._infra._orchestrator.command():
            self._infra._enforce_payload_limit(payload, "audit")
            self._infra._enforce_storage_limits()
            if durability == STRICT:
                self._write_record(record)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda record=record: self._publish_clean(record))
                else:
                    self._publish_clean(record)
                return record.id

            self._infra._enforce_dirty_write_limit()
            self._records.append(record)
            self._dirty_ids.add(record.id)
            return record.id

    def list(
        self,
        *,
        action: str | None = None,
        actor: str | None = None,
        resource: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecord]:
        with self._infra._orchestrator.command():
            output = []
            for record in sorted(self._records, key=lambda item: item.created_at, reverse=True):
                if action is not None and record.action != action:
                    continue
                if actor is not None and record.actor != actor:
                    continue
                if resource is not None and record.resource != resource:
                    continue
                output.append(record)
                if len(output) >= limit:
                    break
            return output

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [record for record in self._records if record.id in self._dirty_ids]
            if not dirty:
                return 0
            self._infra._store.begin()
            try:
                for record in dirty:
                    self._write_record(record)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty)
            self._dirty_ids.clear()
            return touched

    def prune(self, *, older_than: int) -> int:
        """Delete audit records older than a cutoff timestamp in milliseconds."""
        with self._infra._orchestrator.command():
            removable = [record for record in self._records if record.created_at <= older_than]
            if not removable:
                return 0
            removable_ids = {record.id for record in removable}
            self._infra._store.executemany("DELETE FROM audit_records WHERE id = ?", [(record_id,) for record_id in removable_ids])
            self._records = [record for record in self._records if record.id not in removable_ids]
            self._dirty_ids.difference_update(removable_ids)
            return len(removable)

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT id, action, actor, resource, payload, serializer, correlation_id, created_at
            FROM audit_records
            ORDER BY created_at
            """
        ).fetchall()
        for row in rows:
            record = AuditRecord(
                id=row["id"],
                action=row["action"],
                actor=row["actor"],
                resource=row["resource"],
                payload=self._infra._serializer.loads(row["payload"]),
                correlation_id=row["correlation_id"],
                created_at=row["created_at"],
            )
            self._records.append(record)

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def _publish_clean(self, record: AuditRecord) -> None:
        self._records.append(record)
        self._dirty_ids.discard(record.id)

    def _write_record(self, record: AuditRecord) -> None:
        self._infra._store.execute(
            """
            INSERT INTO audit_records(
                id, action, actor, resource, payload, serializer, correlation_id, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.action,
                record.actor,
                record.resource,
                self._infra._serializer.dumps(record.payload),
                self._infra._serializer.name,
                record.correlation_id,
                record.created_at,
            ),
        )
