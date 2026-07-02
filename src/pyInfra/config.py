"""Configuration for the top-level Infra object."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .durability import EVENTUAL, VALID_DURABILITY
from .errors import ConfigurationError


@dataclass(frozen=True)
class InfraConfig:
    """Runtime configuration with conservative defaults."""

    db_path: str
    flush_interval: float = 5.0
    default_durability: str = EVENTUAL
    serializer: str = "json"
    sqlite_timeout: float = 30.0
    synchronous: str = "NORMAL"
    start_background: bool = False
    strict_flush_policy: str = "all"
    job_claim_timeout: float = 300.0
    scheduler_interval: float = 1.0
    maintenance_interval: float = 60.0
    max_queue_depth: int | None = None
    max_outbox_pending: int | None = None
    max_dirty_writes: int | None = None
    max_payload_bytes: int | None = None
    max_db_bytes: int | None = None
    max_wal_bytes: int | None = None
    job_retention: int | float | str | None = None
    outbox_retention: int | float | str | None = None
    idempotency_retention: int | float | str | None = None
    event_retention: int | float | str | None = None
    audit_retention: int | float | str | None = None
    metrics_retention: int | float | str | None = None
    rate_limit_retention: int | float | str | None = None
    change_log_retention: int | float | str | None = None
    on_error: Callable[[str, Exception], None] | None = None
    multiprocess: bool = False
    capture_changes: bool = False

    def validate(self) -> None:
        if not self.db_path:
            raise ConfigurationError("db_path is required.")
        if self.flush_interval <= 0:
            raise ConfigurationError("flush_interval must be positive.")
        if self.scheduler_interval <= 0:
            raise ConfigurationError("scheduler_interval must be positive.")
        if self.maintenance_interval <= 0:
            raise ConfigurationError("maintenance_interval must be positive.")
        if self.default_durability not in VALID_DURABILITY:
            raise ConfigurationError(f"Invalid default_durability: {self.default_durability!r}.")
        if self.serializer != "json":
            raise ConfigurationError("Only the json serializer is available in the MVP.")
        if self.synchronous.upper() not in {"NORMAL", "FULL", "EXTRA"}:
            raise ConfigurationError(
                "synchronous must be NORMAL, FULL, or EXTRA. NORMAL (default) is "
                "safe against process crash; FULL/EXTRA also survive power loss "
                "at a write-throughput cost. OFF is not offered."
            )
        if self.strict_flush_policy != "all":
            raise ConfigurationError("Only strict_flush_policy='all' is available in the MVP.")
        if self.job_claim_timeout <= 0:
            raise ConfigurationError("job_claim_timeout must be positive.")
        limits = {
            "max_queue_depth": self.max_queue_depth,
            "max_outbox_pending": self.max_outbox_pending,
            "max_dirty_writes": self.max_dirty_writes,
            "max_payload_bytes": self.max_payload_bytes,
            "max_db_bytes": self.max_db_bytes,
            "max_wal_bytes": self.max_wal_bytes,
        }
        for name, value in limits.items():
            if value is not None and value <= 0:
                raise ConfigurationError(f"{name} must be positive when set.")
