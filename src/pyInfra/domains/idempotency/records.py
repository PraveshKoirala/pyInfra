"""Record types used by the Idempotency domain."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any


RESERVED = "reserved"
COMPLETED = "completed"
FAILED = "failed"


@dataclass(frozen=True)
class IdempotencyEntry:
    """One idempotency key reservation."""

    namespace: str
    key: str
    fingerprint: str | None
    status: str
    result: Any
    error: str | None
    expires_at: int | None
    created_at: int
    updated_at: int

    def expired(self, now: int) -> bool:
        return self.expires_at is not None and self.expires_at <= now

    def with_changes(self, **changes) -> "IdempotencyEntry":
        return replace(self, **changes)
