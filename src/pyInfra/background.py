"""Optional background loops.

Background loops are thin automation over deterministic public methods. They do
not add new behavior; they periodically call flush, scheduler tick, and recover.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Callable

ERROR_BUFFER_SIZE = 100  # most recent errors kept for status(); prevents unbounded growth


class BackgroundLoops:
    """Manage optional daemon threads for an Infra instance."""

    def __init__(
        self,
        infra,
        *,
        flush_interval: float,
        scheduler_interval: float,
        maintenance_interval: float,
        workflow_interval: float = 1.0,
        on_error: Callable[[str, Exception], None] | None = None,
    ) -> None:
        self._infra = infra
        self._intervals = {
            "flush": flush_interval,
            "scheduler": scheduler_interval,
            "maintenance": maintenance_interval,
            "workflow_tick": workflow_interval,
        }
        self._on_error = on_error
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._errors: deque[tuple[str, str]] = deque(maxlen=ERROR_BUFFER_SIZE)

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._threads = [
            self._thread("flush", self._infra.flush),
            self._thread("scheduler", self._infra.scheduler.tick),
            self._thread("maintenance", self._infra.recover),
            self._thread("workflow_tick", self._tick_workflows),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads = [thread for thread in self._threads if thread.is_alive()]

    @property
    def running(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def status(self) -> dict[str, object]:
        return {
            "running": self.running,
            "threads": [thread.name for thread in self._threads if thread.is_alive()],
            "errors": list(self._errors),
        }

    def _thread(self, name: str, target: Callable[[], object]) -> threading.Thread:
        return threading.Thread(
            name=f"pyInfra-{name}",
            target=self._run_loop,
            args=(name, target, self._intervals[name]),
            daemon=True,
        )

    def _tick_workflows(self) -> int:
        """Resume sleeping workflow runs whose wake_at has passed."""
        woken = 0
        for run in self._infra.workflows.due():
            try:
                self._infra.workflows.resume(run.id)
                woken += 1
            except Exception as exc:
                self._errors.append(("workflow_tick", repr(exc)))
                if self._on_error is not None:
                    try:
                        self._on_error("workflow_tick", exc)
                    except Exception:
                        pass
        return woken

    def _run_loop(self, name: str, target: Callable[[], object], interval: float) -> None:
        while not self._stop.wait(interval):
            try:
                target()
            except Exception as exc:
                self._errors.append((name, repr(exc)))
                if self._on_error is not None:
                    try:
                        self._on_error(name, exc)
                    except Exception:
                        pass
