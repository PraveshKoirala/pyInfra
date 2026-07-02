"""Small record types used by the KV domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class KVEntry:
    """One KV entry as stored in memory."""

    namespace: str
    key: str
    value: Any
    expires_at: int | None
    created_at: int
    updated_at: int

    def expired(self, now: int) -> bool:
        return self.expires_at is not None and self.expires_at <= now
