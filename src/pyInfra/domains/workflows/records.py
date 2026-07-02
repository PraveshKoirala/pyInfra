"""Record types used by the Workflows domain."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


RUNNING = "running"
SLEEPING = "sleeping"
WAITING = "waiting"
COMPLETED = "completed"
FAILED = "failed"


@dataclass(frozen=True)
class WorkflowRun:
    id: str
    name: str
    key: str
    status: str
    input: Any
    result: Any
    error: str | None
    wake_at: int | None
    waiting_event: str | None
    created_at: int
    updated_at: int

    def with_changes(self, **changes) -> "WorkflowRun":
        return replace(self, **changes)


@dataclass(frozen=True)
class WorkflowStep:
    run_id: str
    name: str
    status: str
    result: Any
    error: str | None
    created_at: int
    updated_at: int

    def with_changes(self, **changes) -> "WorkflowStep":
        return replace(self, **changes)


@dataclass(frozen=True)
class WorkflowEvent:
    name: str
    payload: Any
    created_at: int
