"""Record types used by the Locks domain."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Lease:
    """A process-local lock lease."""

    name: str
    token: str
    expires_at: int | None
    acquired_at: int
