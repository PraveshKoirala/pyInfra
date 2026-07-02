"""Record types used by the Rate Limits domain."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitWindow:
    """One fixed-window rate limit counter."""

    namespace: str
    key: str
    window_ms: int
    window_start: int
    count: int
    updated_at: int
