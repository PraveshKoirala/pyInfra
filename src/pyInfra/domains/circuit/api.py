"""Circuit Breaker domain."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any

from ...errors import CircuitOpenError

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"

_DEFAULT_CONFIG = {
    "failure_threshold": 5,
    "recovery_timeout": 60.0,
    "half_open_max_calls": 1,
}


class CircuitBreakerDomain:
    """In-memory circuit breaker. State resets on restart (intentional)."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._circuits: dict[str, dict] = {}
        self._configs: dict[str, dict] = {}

    def __getitem__(self, name: str) -> Any:
        """Return a context-manager ``CircuitView`` for ``name``."""
        from ..._views import CircuitView

        return CircuitView(self, name)

    def configure(self, name: str, *, failure_threshold: int = 5,
                  recovery_timeout: float = 60.0, half_open_max_calls: int = 1) -> None:
        self._configs[name] = {
            "failure_threshold": failure_threshold,
            "recovery_timeout": recovery_timeout,
            "half_open_max_calls": half_open_max_calls,
        }

    def _get_state(self, name: str) -> dict:
        if name not in self._circuits:
            self._circuits[name] = {
                "state": CLOSED,
                "failures": 0,
                "successes": 0,
                "last_failure_at": None,
                "opened_at": None,
                "half_open_calls": 0,
            }
        return self._circuits[name]

    def _get_config(self, name: str) -> dict:
        return self._configs.get(name, _DEFAULT_CONFIG)

    @contextmanager
    def call(self, name: str):
        s = self._get_state(name)
        cfg = self._get_config(name)
        now = time.monotonic()

        # Transition OPEN -> HALF_OPEN if recovery timeout passed
        if s["state"] == OPEN:
            if s["opened_at"] is not None and (now - s["opened_at"]) >= cfg["recovery_timeout"]:
                s["state"] = HALF_OPEN
                s["half_open_calls"] = 0
            else:
                raise CircuitOpenError(f"Circuit '{name}' is OPEN.")

        if s["state"] == HALF_OPEN:
            if s["half_open_calls"] >= cfg["half_open_max_calls"]:
                raise CircuitOpenError(f"Circuit '{name}' is HALF_OPEN and at max calls.")
            s["half_open_calls"] += 1

        try:
            yield
        except Exception:
            s["failures"] += 1
            s["last_failure_at"] = time.monotonic()
            if s["state"] == HALF_OPEN:
                s["state"] = OPEN
                s["opened_at"] = time.monotonic()
                s["half_open_calls"] = 0
            elif s["failures"] >= cfg["failure_threshold"]:
                s["state"] = OPEN
                s["opened_at"] = time.monotonic()
            raise
        else:
            if s["state"] == HALF_OPEN:
                s["state"] = CLOSED
                s["failures"] = 0
                s["half_open_calls"] = 0
            s["successes"] += 1

    def state(self, name: str) -> str:
        return self._get_state(name)["state"]

    def stats(self, name: str) -> dict:
        s = self._get_state(name)
        return dict(s)

    def reset(self, name: str) -> None:
        self._circuits[name] = {
            "state": CLOSED,
            "failures": 0,
            "successes": 0,
            "last_failure_at": None,
            "opened_at": None,
            "half_open_calls": 0,
        }
