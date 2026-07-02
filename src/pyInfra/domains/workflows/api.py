"""Durable single-node workflow checkpoints."""

from __future__ import annotations

import builtins
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from ...clock import now_ms
from .records import COMPLETED, FAILED, RUNNING, SLEEPING, WAITING, WorkflowEvent, WorkflowRun, WorkflowStep


class _SleepSignal(BaseException):
    """Raised by _sleep_until / _await_event to stop handler execution at a new checkpoint.

    Using BaseException (not Exception) ensures it is not accidentally caught by
    broad ``except Exception`` clauses inside user-provided workflow handlers.
    """


class WorkflowsDomain:
    """Small durable workflow runtime with checkpointed steps."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._runs: dict[str, WorkflowRun] = {}
        self._runs_by_key: dict[tuple[str, str], str] = {}
        self._steps: dict[tuple[str, str], WorkflowStep] = {}
        self._events: dict[str, WorkflowEvent] = {}
        self._handlers: dict[str, Callable[[WorkflowContext], Any]] = {}
        self.load_from_sqlite()

    def workflow(self, name: str):
        """Register a durable workflow function."""
        if not name:
            raise ValueError("name is required.")

        def decorator(func: Callable[["WorkflowContext"], Any]):
            self._handlers[name] = func
            return func

        return decorator

    def run_once(self, name: str, key: str, input: Any = None) -> WorkflowRun:
        """Run a registered workflow until it completes, sleeps, waits, or fails."""
        handler = self._handlers.get(name)
        if handler is None:
            raise KeyError(f"No workflow registered for {name}.")
        context = self.start(name, key, input)
        if context.run.status == COMPLETED:
            return context.run
        if context.run.status in {SLEEPING, WAITING, FAILED}:
            return context.run
        context._in_handler = True
        try:
            result = handler(context)
        except _SleepSignal:
            return self.get(context.run.id) or context.run
        except Exception as exc:
            return self.fail(context.run.id, str(exc))
        latest = self.get(context.run.id)
        if latest is not None and latest.status == RUNNING:
            return self.complete(latest.id, result)
        return self.get(context.run.id) or context.run

    def start(self, name: str, key: str, input: Any = None) -> "WorkflowContext":
        if not name:
            raise ValueError("name is required.")
        if not key:
            raise ValueError("key is required.")
        with self._infra._orchestrator.command():
            run_id = self._runs_by_key.get((name, key))
            if run_id is not None:
                return WorkflowContext(self, self._runs[run_id])
            timestamp = now_ms()
            run = WorkflowRun(
                id=uuid4().hex,
                name=name,
                key=key,
                status=RUNNING,
                input=input,
                result=None,
                error=None,
                wake_at=None,
                waiting_event=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
            self._write_run(run)
            self._publish_run(run)
            return WorkflowContext(self, run)

    def get(self, run_id: str) -> WorkflowRun | None:
        with self._infra._orchestrator.command():
            return self._runs.get(run_id)

    def get_by_key(self, name: str, key: str) -> WorkflowRun | None:
        with self._infra._orchestrator.command():
            run_id = self._runs_by_key.get((name, key))
            return self._runs.get(run_id) if run_id is not None else None

    def list(self, status: str | None = None, limit: int = 100) -> list[WorkflowRun]:
        with self._infra._orchestrator.command():
            output = []
            for run in sorted(self._runs.values(), key=lambda item: (item.created_at, item.id)):
                if status is not None and run.status != status:
                    continue
                output.append(run)
                if len(output) >= limit:
                    break
            return output

    def due(self, *, now: int | None = None, limit: int = 100) -> builtins.list[WorkflowRun]:
        timestamp = now_ms() if now is None else now
        with self._infra._orchestrator.command():
            output = []
            for run in sorted(self._runs.values(), key=lambda item: (item.wake_at or 0, item.created_at)):
                if run.status != SLEEPING or run.wake_at is None or run.wake_at > timestamp:
                    continue
                output.append(run)
                if len(output) >= limit:
                    break
            return output

    def emit(self, name: str, payload: Any = None) -> int:
        """Persist an event and wake waiting runs. First event payload wins."""
        if not name:
            raise ValueError("name is required.")
        with self._infra._orchestrator.command():
            timestamp = now_ms()
            if name not in self._events:
                event = WorkflowEvent(name=name, payload=payload, created_at=timestamp)
                self._write_event(event)
                self._events[name] = event
            woken = 0
            for run in list(self._runs.values()):
                if run.status != WAITING or run.waiting_event != name:
                    continue
                updated = run.with_changes(status=RUNNING, waiting_event=None, updated_at=timestamp)
                self._write_run(updated)
                self._publish_run(updated)
                woken += 1
            return woken

    def complete(self, run_id: str, result: Any = None) -> WorkflowRun:
        with self._infra._orchestrator.command():
            run = self._require_run(run_id)
            updated = run.with_changes(status=COMPLETED, result=result, error=None, updated_at=now_ms())
            self._write_run(updated)
            self._publish_run(updated)
            return updated

    def fail(self, run_id: str, error: str) -> WorkflowRun:
        with self._infra._orchestrator.command():
            run = self._require_run(run_id)
            updated = run.with_changes(status=FAILED, error=error, updated_at=now_ms())
            self._write_run(updated)
            self._publish_run(updated)
            return updated

    def flush(self) -> int:
        return 0

    def dirty_count(self) -> int:
        return 0

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT id, name, key, status, input, input_serializer, result, result_serializer,
                   error, wake_at, waiting_event, created_at, updated_at
            FROM workflow_runs
            """
        ).fetchall()
        for row in rows:
            run = WorkflowRun(
                id=row["id"],
                name=row["name"],
                key=row["key"],
                status=row["status"],
                input=self._infra._serializer.loads(row["input"]),
                result=self._infra._serializer.loads(row["result"]),
                error=row["error"],
                wake_at=row["wake_at"],
                waiting_event=row["waiting_event"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            self._publish_run(run)

        rows = self._infra._store.execute(
            """
            SELECT run_id, name, status, result, serializer, error, created_at, updated_at
            FROM workflow_steps
            """
        ).fetchall()
        for row in rows:
            step = WorkflowStep(
                run_id=row["run_id"],
                name=row["name"],
                status=row["status"],
                result=self._infra._serializer.loads(row["result"]),
                error=row["error"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            self._steps[(step.run_id, step.name)] = step

        rows = self._infra._store.execute(
            "SELECT name, payload, serializer, created_at FROM workflow_events"
        ).fetchall()
        for row in rows:
            self._events[row["name"]] = WorkflowEvent(
                name=row["name"],
                payload=self._infra._serializer.loads(row["payload"]),
                created_at=row["created_at"],
            )

    def _step(self, run_id: str, name: str, func: Callable[[], Any]) -> Any:
        if not name:
            raise ValueError("step name is required.")
        with self._infra._orchestrator.command():
            existing = self._steps.get((run_id, name))
            if existing is not None:
                if existing.status == COMPLETED:
                    return existing.result
                if existing.status == FAILED:
                    raise RuntimeError(existing.error or f"workflow step failed: {name}")

        timestamp = now_ms()
        try:
            result = func()
        except Exception as exc:
            with self._infra._orchestrator.command():
                step = WorkflowStep(run_id, name, FAILED, None, str(exc), timestamp, now_ms())
                self._write_step(step)
                self._steps[(run_id, name)] = step
                self.fail(run_id, str(exc))
            raise

        with self._infra._orchestrator.command():
            step = WorkflowStep(run_id, name, COMPLETED, result, None, timestamp, now_ms())
            self._write_step(step)
            self._steps[(run_id, name)] = step
            return result

    def resume(self, run_id: str) -> WorkflowRun | None:
        """Wake a sleeping run whose wake_at has passed and re-execute it.

        Returns the updated run after re-execution, or None if the run is not
        ready to wake.
        """
        with self._infra._orchestrator.command():
            run = self._runs.get(run_id)
            if run is None or run.status != SLEEPING:
                return None
            now = now_ms()
            if run.wake_at is not None and run.wake_at > now:
                return None
            updated = run.with_changes(status=RUNNING, wake_at=None, updated_at=now)
            self._write_run(updated)
            self._publish_run(updated)

        handler = self._handlers.get(run.name)
        if handler is None:
            return self._runs.get(run_id)

        context = WorkflowContext(self, self._runs[run_id])
        context._in_handler = True
        try:
            result = handler(context)
        except _SleepSignal:
            return self.get(run_id) or run
        except Exception as exc:
            return self.fail(run_id, str(exc))
        latest = self.get(run_id)
        if latest is not None and latest.status == RUNNING:
            return self.complete(run_id, result)
        return self.get(run_id) or run

    def _sleep_until(self, run_id: str, step_name: str, when: int | float | datetime) -> WorkflowRun:
        """Sleep until ``when``, using ``step_name`` as a durable checkpoint.

        On re-execution (after waking), the step is found and if wake_at has
        already passed, execution continues without re-sleeping.
        """
        wake_at = self._time_ms(when)
        with self._infra._orchestrator.command():
            existing = self._steps.get((run_id, step_name))
            now = now_ms()
            if existing is not None and existing.status == COMPLETED:
                # Already slept. Check if wake time has passed.
                stored_wake_at = existing.result  # wake_at stored as step result
                if stored_wake_at is None or stored_wake_at <= now:
                    return self._runs[run_id]
                # Wake time still in future (shouldn't happen after resume, but be safe)
                run = self._require_run(run_id)
                updated = run.with_changes(status=SLEEPING, wake_at=stored_wake_at, waiting_event=None, updated_at=now)
                self._write_run(updated)
                self._publish_run(updated)
                return updated

            # First time hitting this sleep — record checkpoint and sleep
            step = WorkflowStep(
                run_id=run_id,
                name=step_name,
                status=COMPLETED,
                result=wake_at,  # store wake_at so re-execution can compare
                error=None,
                created_at=now,
                updated_at=now,
            )
            self._write_step(step)
            self._steps[(run_id, step_name)] = step

            run = self._require_run(run_id)
            updated = run.with_changes(status=SLEEPING, wake_at=wake_at, waiting_event=None, updated_at=now)
            self._write_run(updated)
            self._publish_run(updated)
            return updated  # caller raises _SleepSignal if inside a handler

    def _await_event(self, run_id: str, name: str) -> Any:
        if not name:
            raise ValueError("event name is required.")
        with self._infra._orchestrator.command():
            event = self._events.get(name)
            if event is not None:
                return event.payload
            run = self._require_run(run_id)
            updated = run.with_changes(status=WAITING, waiting_event=name, wake_at=None, updated_at=now_ms())
            self._write_run(updated)
            self._publish_run(updated)
            return None

    def _publish_run(self, run: WorkflowRun) -> None:
        self._runs[run.id] = run
        self._runs_by_key[(run.name, run.key)] = run.id

    def _write_run(self, run: WorkflowRun) -> None:
        self._infra._store.execute(
            """
            INSERT INTO workflow_runs(
                id, name, key, status, input, input_serializer, result, result_serializer,
                error, wake_at, waiting_event, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                key=excluded.key,
                status=excluded.status,
                input=excluded.input,
                input_serializer=excluded.input_serializer,
                result=excluded.result,
                result_serializer=excluded.result_serializer,
                error=excluded.error,
                wake_at=excluded.wake_at,
                waiting_event=excluded.waiting_event,
                updated_at=excluded.updated_at
            """,
            (
                run.id,
                run.name,
                run.key,
                run.status,
                self._infra._serializer.dumps(run.input),
                self._infra._serializer.name,
                self._infra._serializer.dumps(run.result),
                self._infra._serializer.name,
                run.error,
                run.wake_at,
                run.waiting_event,
                run.created_at,
                run.updated_at,
            ),
        )

    def _write_step(self, step: WorkflowStep) -> None:
        self._infra._store.execute(
            """
            INSERT INTO workflow_steps(run_id, name, status, result, serializer, error, created_at, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, name) DO UPDATE SET
                status=excluded.status,
                result=excluded.result,
                serializer=excluded.serializer,
                error=excluded.error,
                updated_at=excluded.updated_at
            """,
            (
                step.run_id,
                step.name,
                step.status,
                self._infra._serializer.dumps(step.result),
                self._infra._serializer.name,
                step.error,
                step.created_at,
                step.updated_at,
            ),
        )

    def _write_event(self, event: WorkflowEvent) -> None:
        self._infra._store.execute(
            """
            INSERT INTO workflow_events(name, payload, serializer, created_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(name) DO NOTHING
            """,
            (
                event.name,
                self._infra._serializer.dumps(event.payload),
                self._infra._serializer.name,
                event.created_at,
            ),
        )

    def _require_run(self, run_id: str) -> WorkflowRun:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"Unknown workflow run: {run_id}")
        return run

    def _time_ms(self, value: int | float | datetime) -> int:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return int(value.timestamp() * 1000)
        return int(float(value) * 1000) if float(value) < 10_000_000_000 else int(value)


class WorkflowContext:
    def __init__(self, domain: WorkflowsDomain, run: WorkflowRun) -> None:
        self._domain = domain
        self.run = run
        self._sleep_ordinal = 0
        self._in_handler = False  # True when executing inside run_once / resume

    def step(self, name: str, func: Callable[[], Any]) -> Any:
        return self._domain._step(self.run.id, name, func)

    def sleep(self, seconds: int | float | str) -> WorkflowRun:
        """Pause the run for a relative duration from now.

        Accepts numeric seconds (unchanged) or a compact duration string such as
        ``"24h"`` or ``"30m"``; strings route through ``clock.duration_to_ms`` and
        are converted back to the existing numeric seconds path so behavior is
        identical (supported units: s, m, h, d).

        Safe to call on re-execution: if the sleep already completed, execution
        continues immediately without re-sleeping.
        """
        if isinstance(seconds, str):
            from ...clock import duration_to_ms

            seconds = duration_to_ms(seconds) / 1000.0
        self._sleep_ordinal += 1
        step_name = f"__sleep__{self._sleep_ordinal}"
        when_ms = now_ms() + int(seconds * 1000)
        result = self._domain._sleep_until(self.run.id, step_name, when_ms)
        self.run = result
        if self._in_handler and result.status == "sleeping":
            raise _SleepSignal()
        return self.run

    def sleep_until(self, when: int | float | datetime) -> WorkflowRun:
        """Pause the run until an absolute time.

        Safe to call on re-execution: if the wake time has already passed,
        execution continues immediately.
        """
        self._sleep_ordinal += 1
        step_name = f"__sleep__{self._sleep_ordinal}"
        result = self._domain._sleep_until(self.run.id, step_name, when)
        self.run = result
        if self._in_handler and result.status == "sleeping":
            raise _SleepSignal()
        return self.run

    def await_event(self, name: str) -> Any:
        payload = self._domain._await_event(self.run.id, name)
        refreshed = self._domain.get(self.run.id)
        if refreshed is not None:
            self.run = refreshed
        return payload

    def complete(self, result: Any = None) -> WorkflowRun:
        self.run = self._domain.complete(self.run.id, result)
        return self.run

    def fail(self, error: str) -> WorkflowRun:
        self.run = self._domain.fail(self.run.id, error)
        return self.run
