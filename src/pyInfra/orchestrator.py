"""A tiny serialized command gate.

The MVP uses one re-entrant lock. That keeps the mental model simple: every
state-changing operation enters this gate before it touches memory or SQLite.
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from typing import Iterator

from .errors import ClosedInfraError


class Orchestrator:
    """Serialize commands and track whether the runtime is open."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._closed = False

    @contextmanager
    def command(self) -> Iterator[None]:
        with self._lock:
            if self._closed:
                raise ClosedInfraError("Infra is closed.")
            yield

    @contextmanager
    def closing(self) -> Iterator[None]:
        with self._lock:
            yield
            self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed
