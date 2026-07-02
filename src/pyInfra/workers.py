"""Optional job worker loops.

Worker loops are separate from maintenance background loops because they execute
user code. Users must explicitly choose queues and concurrency.
"""

from __future__ import annotations

import threading
from collections import defaultdict, deque
from typing import Callable

ERROR_BUFFER_SIZE = 100  # most recent errors kept for status(); prevents unbounded growth


class WorkerLoops:
    """Manage per-queue worker threads for an Infra instance."""

    def __init__(self, infra, *, idle_sleep: float = 0.1, on_error: "Callable[[str, Exception], None] | None" = None) -> None:
        self._infra = infra
        self._idle_sleep = idle_sleep
        self._on_error = on_error
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._queues: dict[str, int] = {}
        self._outbox_workers = 0
        self._errors: deque[tuple[str, str]] = deque(maxlen=ERROR_BUFFER_SIZE)
        self._ran: dict[str, int] = defaultdict(int)

    def start(self, queue: str, *, concurrency: int = 1, idle_sleep: float | None = None) -> None:
        if not queue:
            raise ValueError("queue is required.")
        if concurrency <= 0:
            raise ValueError("concurrency must be positive.")
        sleep = self._idle_sleep if idle_sleep is None else idle_sleep
        self._stop.clear()
        self._queues[queue] = self._queues.get(queue, 0) + concurrency
        for index in range(concurrency):
            thread = threading.Thread(
                name=f"pyInfra-worker-{queue}-{index + 1}",
                target=self._run_loop,
                args=(queue, sleep),
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def start_outbox(self, *, concurrency: int = 1, idle_sleep: float | None = None) -> None:
        if concurrency <= 0:
            raise ValueError("concurrency must be positive.")
        sleep = self._idle_sleep if idle_sleep is None else idle_sleep
        self._stop.clear()
        self._outbox_workers += concurrency
        for index in range(concurrency):
            thread = threading.Thread(
                name=f"pyInfra-outbox-worker-{index + 1}",
                target=self._run_outbox_loop,
                args=(sleep,),
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=timeout)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        if not self._threads:
            self._queues.clear()
            self._outbox_workers = 0

    @property
    def running(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def status(self) -> dict[str, object]:
        return {
            "running": self.running,
            "threads": [thread.name for thread in self._threads if thread.is_alive()],
            "queues": dict(self._queues),
            "outbox_workers": self._outbox_workers,
            "ran": dict(self._ran),
            "errors": list(self._errors),
        }

    def _run_loop(self, queue: str, idle_sleep: float) -> None:
        while not self._stop.is_set():
            try:
                job = self._infra.jobs.run_once(queue, worker_id=threading.current_thread().name)
                if job is None:
                    self._stop.wait(idle_sleep)
                else:
                    self._ran[queue] += 1
            except Exception as exc:
                self._errors.append((queue, repr(exc)))
                if self._on_error is not None:
                    try:
                        self._on_error(queue, exc)
                    except Exception:
                        pass
                self._stop.wait(idle_sleep)

    def _run_outbox_loop(self, idle_sleep: float) -> None:
        while not self._stop.is_set():
            try:
                item = self._infra.outbox.run_once(worker_id=threading.current_thread().name)
                if item is None:
                    self._stop.wait(idle_sleep)
                else:
                    self._ran["outbox"] += 1
            except Exception as exc:
                self._errors.append(("outbox", repr(exc)))
                if self._on_error is not None:
                    try:
                        self._on_error("outbox", exc)
                    except Exception:
                        pass
                self._stop.wait(idle_sleep)
