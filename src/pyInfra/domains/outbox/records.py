"""Record types used by the Outbox domain."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


PENDING = "pending"
CLAIMED = "claimed"
SUCCEEDED = "succeeded"
FAILED = "failed"
DEAD = "dead"


@dataclass(frozen=True)
class OutboxItem:
    """A reliable side-effect intent."""

    id: str
    kind: str
    payload: Any
    status: str
    run_at: int
    attempts: int
    max_attempts: int
    idempotency_key: str | None
    worker_id: str | None
    claimed_at: int | None
    claim_deadline: int | None
    last_error: str | None
    created_at: int
    updated_at: int

    def with_changes(self, **changes) -> "OutboxItem":
        return replace(self, **changes)
