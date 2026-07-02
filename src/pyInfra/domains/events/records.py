"""Record types used by the Event Log domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Event:
    """One append-only event."""

    id: str
    position: int
    stream: str
    event_type: str
    payload: Any
    correlation_id: str | None
    causation_id: str | None
    created_at: int
