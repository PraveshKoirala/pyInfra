"""Locks domain.

Locks are process-local memory leases in the MVP. They coordinate work inside one
Infra process and do not claim distributed safety.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any, Literal
from uuid import uuid4

from ...clock import now_ms, ttl_to_expires_at
from .records import Lease


class LocksDomain:
    """Process-local lease locks."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._leases: dict[str, Lease] = {}

    def __getitem__(self, name: str) -> Any:
        """Return a blocking context-manager ``LockHandle`` for ``name``."""
        from ..._views import LockHandle

        return LockHandle(self, name)

    def lock(self, name: str, ttl: float | int | None = None) -> "LockContext":
        return LockContext(self, name, ttl)

    def acquire(self, name: str, ttl: float | int | None = None) -> Lease | None:
        if not name:
            raise ValueError("name is required.")
        with self._infra._orchestrator.command():
            self._drop_if_expired(name)
            if name in self._leases:
                return None
            lease = Lease(
                name=name,
                token=uuid4().hex,
                expires_at=ttl_to_expires_at(ttl),
                acquired_at=now_ms(),
            )
            self._leases[name] = lease
            return lease

    def release(self, name: str, token: str) -> bool:
        with self._infra._orchestrator.command():
            lease = self._leases.get(name)
            if lease is None or lease.token != token:
                return False
            self._leases.pop(name, None)
            return True

    def renew(self, name: str, token: str, ttl: float | int | None) -> Lease | None:
        with self._infra._orchestrator.command():
            self._drop_if_expired(name)
            lease = self._leases.get(name)
            if lease is None or lease.token != token:
                return None
            renewed = Lease(
                name=name,
                token=token,
                expires_at=ttl_to_expires_at(ttl),
                acquired_at=lease.acquired_at,
            )
            self._leases[name] = renewed
            return renewed

    def list(self) -> list[Lease]:
        with self._infra._orchestrator.command():
            for name in list(self._leases):
                self._drop_if_expired(name)
            return sorted(self._leases.values(), key=lambda lease: lease.name)

    def dirty_count(self) -> int:
        return 0

    def flush(self) -> int:
        return 0

    def _drop_if_expired(self, name: str) -> None:
        lease = self._leases.get(name)
        if lease is not None and lease.expires_at is not None and lease.expires_at <= now_ms():
            self._leases.pop(name, None)


class LockContext:
    """Context manager returned by ``infra.locks.lock(...)``."""

    def __init__(self, domain: LocksDomain, name: str, ttl: float | int | None) -> None:
        self._domain = domain
        self._name = name
        self._ttl = ttl
        self.lease: Lease | None = None

    def __enter__(self) -> Lease:
        lease = self._domain.acquire(self._name, self._ttl)
        if lease is None:
            raise RuntimeError(f"Lock is already held: {self._name}")
        self.lease = lease
        return lease

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        if self.lease is not None:
            self._domain.release(self.lease.name, self.lease.token)
        return False
