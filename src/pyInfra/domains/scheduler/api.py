"""Scheduler domain.

The MVP scheduler has no background thread. Applications or tests call ``tick()``
to enqueue due jobs. That keeps the first version simple and deterministic.
"""

from __future__ import annotations

import builtins
from datetime import datetime, timezone
from typing import Any

from ...clock import now_ms
from ...cron import next_cron_ms, validate_cron
from ...durability import STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import CATCH_UP_ALL, CATCH_UP_ONCE, CRON, EVERY, MISFIRE_POLICIES, ONCE, SKIP, Schedule


class SchedulerDomain:
    """Durable once/every schedule definitions."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._schedules: dict[str, Schedule] = {}
        self._dirty_names: set[str] = set()
        self._deleted_names: set[str] = set()
        self.load_from_sqlite()

    def once(
        self,
        name: str,
        job_type: str,
        payload: Any = None,
        *,
        run_at: int | float | datetime,
        queue: str = "default",
        misfire_policy: str = CATCH_UP_ONCE,
        durability: str | None = None,
    ) -> None:
        """Create or replace a one-time schedule."""
        schedule = self._new_schedule(
            name=name,
            schedule_type=ONCE,
            job_type=job_type,
            payload=payload,
            queue=queue,
            interval_ms=None,
            next_run_at=self._time_ms(run_at),
            misfire_policy=self._misfire_policy(misfire_policy),
        )
        self._save(schedule, normalize_durability(durability, self.default_durability))

    def cron(
        self,
        name: str,
        expression: str,
        job_type: str,
        payload: Any = None,
        *,
        queue: str = "default",
        misfire_policy: str = CATCH_UP_ONCE,
        durability: str | None = None,
    ) -> None:
        """Create or replace a cron-expression schedule.

        ``expression`` is a standard 5-field cron string, e.g. ``"0 9 * * 1"``
        fires at 09:00 UTC every Monday.  Supports ``*``, ``*/n``, ranges
        (``n-m``), and lists (``a,b,c``) in all five fields.
        """
        validate_cron(expression)
        timestamp = now_ms()
        schedule = self._new_schedule(
            name=name,
            schedule_type=CRON,
            job_type=job_type,
            payload=payload,
            queue=queue,
            interval_ms=None,
            next_run_at=next_cron_ms(expression, timestamp),
            misfire_policy=self._misfire_policy(misfire_policy),
            cron_expr=expression,
        )
        self._save(schedule, normalize_durability(durability, self.default_durability))

    def every(
        self,
        name: str,
        interval: int | float | str,
        job_type: str,
        payload: Any = None,
        *,
        queue: str = "default",
        misfire_policy: str = CATCH_UP_ONCE,
        durability: str | None = None,
    ) -> None:
        """Create or replace an interval schedule."""
        interval_ms = self._interval_ms(interval)
        schedule = self._new_schedule(
            name=name,
            schedule_type=EVERY,
            job_type=job_type,
            payload=payload,
            queue=queue,
            interval_ms=interval_ms,
            next_run_at=now_ms() + interval_ms,
            misfire_policy=self._misfire_policy(misfire_policy),
        )
        self._save(schedule, normalize_durability(durability, self.default_durability))

    def pause(self, name: str, *, durability: str | None = None) -> None:
        schedule = self._require_schedule(name).with_changes(paused=True, updated_at=now_ms())
        self._save(schedule, normalize_durability(durability, self.default_durability))

    def resume(self, name: str, *, durability: str | None = None) -> None:
        schedule = self._require_schedule(name).with_changes(paused=False, updated_at=now_ms())
        self._save(schedule, normalize_durability(durability, self.default_durability))

    def delete(self, name: str, *, durability: str | None = None) -> None:
        durability = normalize_durability(durability, self.default_durability)
        with self._infra._orchestrator.command():
            self._require_schedule(name)
            if durability == STRICT:
                self._delete_schedule(name)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda name=name: self._publish_delete(name))
                else:
                    self._publish_delete(name)
                return
            self._schedules.pop(name, None)
            self._dirty_names.discard(name)
            self._deleted_names.add(name)

    def get(self, name: str) -> Schedule | None:
        with self._infra._orchestrator.command():
            return self._schedules.get(name)

    def list(self) -> list[Schedule]:
        with self._infra._orchestrator.command():
            return sorted(self._schedules.values(), key=lambda schedule: schedule.name)

    def tick(self, *, now: int | None = None) -> int:
        """Enqueue due schedule runs and return the number enqueued."""
        timestamp = now_ms() if now is None else now
        due = self._due_schedules(timestamp)
        enqueued = 0
        for schedule in due:
            enqueued += self._fire_schedule(schedule, timestamp)
        return enqueued

    def flush(self) -> int:
        with self._infra._orchestrator.command():
            dirty = [self._schedules[name] for name in self._dirty_names if name in self._schedules]
            deleted = list(self._deleted_names)
            if not dirty and not deleted:
                return 0
            self._infra._store.begin()
            try:
                for schedule in dirty:
                    self._write_schedule(schedule)
                for name in deleted:
                    self._delete_schedule(name)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            touched = len(dirty) + len(deleted)
            self._dirty_names.clear()
            self._deleted_names.clear()
            return touched

    def load_from_sqlite(self) -> None:
        rows = self._infra._store.execute(
            """
            SELECT name, schedule_type, job_type, payload, serializer, queue,
                   interval_ms, next_run_at, misfire_policy, paused, created_at, updated_at,
                   cron_expr
            FROM schedules
            """
        ).fetchall()
        for row in rows:
            schedule = Schedule(
                name=row["name"],
                schedule_type=row["schedule_type"],
                job_type=row["job_type"],
                payload=self._infra._serializer.loads(row["payload"]),
                queue=row["queue"],
                interval_ms=row["interval_ms"],
                next_run_at=row["next_run_at"],
                misfire_policy=row["misfire_policy"],
                paused=bool(row["paused"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                cron_expr=row["cron_expr"],
            )
            self._schedules[schedule.name] = schedule

    def dirty_count(self) -> int:
        return len(self._dirty_names) + len(self._deleted_names)

    def _new_schedule(
        self,
        *,
        name: str,
        schedule_type: str,
        job_type: str,
        payload: Any,
        queue: str,
        interval_ms: int | None,
        next_run_at: int | None,
        misfire_policy: str,
        cron_expr: str | None = None,
    ) -> Schedule:
        self._validate_name(name)
        if not job_type:
            raise ValueError("job_type is required.")
        if not queue:
            raise ValueError("queue is required.")
        timestamp = now_ms()
        old = self._schedules.get(name)
        return Schedule(
            name=name,
            schedule_type=schedule_type,
            job_type=job_type,
            payload=payload,
            queue=queue,
            interval_ms=interval_ms,
            next_run_at=next_run_at,
            misfire_policy=misfire_policy,
            paused=False,
            created_at=old.created_at if old else timestamp,
            updated_at=timestamp,
            cron_expr=cron_expr,
        )

    def _save(self, schedule: Schedule, durability: str) -> None:
        with self._infra._orchestrator.command():
            if durability == STRICT:
                self._write_schedule(schedule)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda schedule=schedule: self._publish_clean(schedule))
                else:
                    self._publish_clean(schedule)
                return
            self._schedules[schedule.name] = schedule
            self._dirty_names.add(schedule.name)
            self._deleted_names.discard(schedule.name)

    def _fire_schedule(self, schedule: Schedule, timestamp: int) -> int:
        fire_times = self._fire_times(schedule, timestamp)
        for fire_at in fire_times:
            key = f"schedule:{schedule.name}:{fire_at}"
            self._infra.jobs.enqueue(
                schedule.queue,
                schedule.job_type,
                schedule.payload,
                run_at=fire_at,
                idempotency_key=key,
                durability="strict",
            )
        self._advance_after_fire(schedule, fire_times, timestamp)
        return len(fire_times)

    def _fire_times(self, schedule: Schedule, timestamp: int) -> builtins.list[int]:
        fire_at = schedule.next_run_at
        if fire_at is None:
            return []
        if schedule.schedule_type == ONCE:
            return [fire_at]
        if schedule.schedule_type == CRON:
            if schedule.misfire_policy == SKIP and fire_at < timestamp:
                return []
            if schedule.misfire_policy == CATCH_UP_ALL:
                assert schedule.cron_expr is not None
                fire_times = []
                current = fire_at
                while current <= timestamp:
                    fire_times.append(current)
                    current = next_cron_ms(schedule.cron_expr, current)
                return fire_times
            return [fire_at]
        assert schedule.interval_ms is not None
        if schedule.misfire_policy == SKIP and fire_at < timestamp:
            return []
        if schedule.misfire_policy == CATCH_UP_ALL:
            fire_times = []
            current = fire_at
            while current <= timestamp:
                fire_times.append(current)
                current += schedule.interval_ms
            return fire_times
        return [fire_at]

    def _advance_after_fire(self, schedule: Schedule, fire_times: builtins.list[int], timestamp: int) -> None:
        if schedule.schedule_type == ONCE:
            updated = schedule.with_changes(paused=True, next_run_at=None, updated_at=timestamp)
        elif schedule.schedule_type == CRON:
            assert schedule.cron_expr is not None
            base = fire_times[-1] if fire_times else schedule.next_run_at
            assert base is not None
            next_run = next_cron_ms(schedule.cron_expr, base)
            updated = schedule.with_changes(next_run_at=next_run, updated_at=timestamp)
        else:
            assert schedule.interval_ms is not None
            base = fire_times[-1] if fire_times else schedule.next_run_at
            assert base is not None
            next_run = base + schedule.interval_ms
            while next_run <= timestamp:
                next_run += schedule.interval_ms
            updated = schedule.with_changes(next_run_at=next_run, updated_at=timestamp)
        self._save(updated, STRICT)

    def _due_schedules(self, timestamp: int) -> builtins.list[Schedule]:
        with self._infra._orchestrator.command():
            due = [
                schedule
                for schedule in self._schedules.values()
                if not schedule.paused and schedule.next_run_at is not None and schedule.next_run_at <= timestamp
            ]
            return sorted(due, key=lambda schedule: (schedule.next_run_at, schedule.name))

    def _publish_clean(self, schedule: Schedule) -> None:
        self._schedules[schedule.name] = schedule
        self._dirty_names.discard(schedule.name)
        self._deleted_names.discard(schedule.name)

    def _publish_delete(self, name: str) -> None:
        self._schedules.pop(name, None)
        self._dirty_names.discard(name)
        self._deleted_names.discard(name)

    def _write_schedule(self, schedule: Schedule) -> None:
        self._infra._store.execute(
            """
            INSERT INTO schedules(
                name, schedule_type, job_type, payload, serializer, queue,
                interval_ms, next_run_at, misfire_policy, paused, created_at, updated_at,
                cron_expr
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                schedule_type=excluded.schedule_type,
                job_type=excluded.job_type,
                payload=excluded.payload,
                serializer=excluded.serializer,
                queue=excluded.queue,
                interval_ms=excluded.interval_ms,
                next_run_at=excluded.next_run_at,
                misfire_policy=excluded.misfire_policy,
                paused=excluded.paused,
                updated_at=excluded.updated_at,
                cron_expr=excluded.cron_expr
            """,
            (
                schedule.name,
                schedule.schedule_type,
                schedule.job_type,
                self._infra._serializer.dumps(schedule.payload),
                self._infra._serializer.name,
                schedule.queue,
                schedule.interval_ms,
                schedule.next_run_at,
                schedule.misfire_policy,
                1 if schedule.paused else 0,
                schedule.created_at,
                schedule.updated_at,
                schedule.cron_expr,
            ),
        )

    def _delete_schedule(self, name: str) -> None:
        self._infra._store.execute("DELETE FROM schedules WHERE name = ?", (name,))

    def _require_schedule(self, name: str) -> Schedule:
        with self._infra._orchestrator.command():
            schedule = self._schedules.get(name)
            if schedule is None:
                raise KeyError(f"Unknown schedule: {name}")
            return schedule

    def _interval_ms(self, interval: int | float | str) -> int:
        if isinstance(interval, str):
            text = interval.strip().lower()
            if len(text) < 2:
                raise ValueError("interval string must look like '5s', '10m', '2h', or '1d'.")
            amount = float(text[:-1])
            unit = text[-1]
            factors = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
            if unit not in factors:
                raise ValueError("interval unit must be one of: s, m, h, d.")
            millis = int(amount * factors[unit])
        else:
            millis = int(float(interval) * 1000)
        if millis <= 0:
            raise ValueError("interval must be positive.")
        return millis

    def _time_ms(self, value: int | float | datetime) -> int:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return int(value.timestamp() * 1000)
        return int(float(value) * 1000) if float(value) < 10_000_000_000 else int(value)

    def _validate_name(self, name: str) -> None:
        if not name:
            raise ValueError("name is required.")

    def _misfire_policy(self, policy: str) -> str:
        if policy not in MISFIRE_POLICIES:
            raise ValueError(f"misfire_policy must be one of: {', '.join(sorted(MISFIRE_POLICIES))}.")
        return policy
