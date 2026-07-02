"""Record types used by the Cache domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CacheEntry:
    """One memory-only cache entry."""

    namespace: str
    key: str
    value: Any
    expires_at: int | None
    created_at: int

    def expired(self, now: int) -> bool:
        return self.expires_at is not None and self.expires_at <= now
