"""Record types used by the Scheduler domain."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


ONCE = "once"
EVERY = "every"
CRON = "cron"
SKIP = "skip"
CATCH_UP_ONCE = "catch_up_once"
CATCH_UP_ALL = "catch_up_all"
MISFIRE_POLICIES = {SKIP, CATCH_UP_ONCE, CATCH_UP_ALL}


@dataclass(frozen=True)
class Schedule:
    """A durable schedule definition."""

    name: str
    schedule_type: str
    job_type: str
    payload: Any
    queue: str
    interval_ms: int | None
    next_run_at: int | None
    misfire_policy: str
    paused: bool
    created_at: int
    updated_at: int
    cron_expr: str | None = None

    def with_changes(self, **changes) -> "Schedule":
        return replace(self, **changes)
