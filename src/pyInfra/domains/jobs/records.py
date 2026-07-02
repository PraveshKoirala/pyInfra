"""Record types used by the Jobs domain."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


QUEUED = "queued"
CLAIMED = "claimed"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
DEAD = "dead"

ACTIVE_STATUSES = {QUEUED, CLAIMED}
FINAL_STATUSES = {SUCCEEDED, FAILED, CANCELLED, DEAD}


@dataclass(frozen=True)
class Job:
    """A background job tracked by pyInfra."""

    id: str
    queue: str
    job_type: str
    payload: Any
    status: str
    priority: int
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

    def with_changes(self, **changes) -> "Job":
        return replace(self, **changes)
