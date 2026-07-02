"""Record types used by the PubSub domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PubSubEvent:
    """Event object passed to pub/sub handlers."""

    topic: str
    payload: Any
    created_at: int
