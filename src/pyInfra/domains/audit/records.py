"""Record types used by the Audit domain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AuditRecord:
    """One immutable audit record."""

    id: str
    action: str
    actor: str | None
    resource: str | None
    payload: Any
    correlation_id: str | None
    created_at: int
