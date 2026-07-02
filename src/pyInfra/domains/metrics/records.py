"""Record types used by the Metrics domain."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricRollup:
    """A rolled-up metric value."""

    name: str
    kind: str
    tags: dict[str, str]
    value: float | None
    count: int
    total: float
    min: float | None
    max: float | None
    updated_at: int
