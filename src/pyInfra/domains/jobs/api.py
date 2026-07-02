"""Jobs domain.

The Jobs domain is intentionally self-contained. It owns the in-memory job table,
SQLite loading/flushing, and the public queue operations.
"""

from __future__ import annotations

import heapq
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from ...clock import now_ms
from ...durability import EVENTUAL, STRICT, normalize_durability
from ...strict import after_strict_commit, in_strict_transaction
from .records import CANCELLED, CLAIMED, DEAD, FAILED, FINAL_STATUSES, QUEUED, SUCCEEDED, Job


class JobsDomain:
    """Small single-process job queue."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra
        self._jobs: dict[str, Job] = {}
        self._dirty_ids: set[str] = set()
        self._scheduled_by_queue: dict[str, list[tuple[int, int, int, str]]] = {}
        self._ready_by_queue: dict[str, list[tuple[int, int, int, str]]] = {}
        self._workers: dict[tuple[str, str], Callable[[Job], Any]] = {}
        self.load_from_sqlite()

    def enqueue(
        self,
        queue: str,
        job_type: str,
        payload: Any = None,
        *,
        run_at: int | float | datetime | None = None,
        delay: int | float | None = None,
        priority: int = 0,
        idempotency_key: str | None = None,
        durability: str | None = None,
        max_attempts: int = 3,
    ) -> str:
        """Add a job and return its id.

        Enqueue defaults to strict durability because enqueueing usually records
        important intent. Non-critical jobs can pass ``durability="eventual"``.
        """
        self._validate_queue(queue)
        self._validate_job_type(job_type)
        durability = normalize_durability(durability, self.default_durability)
        timestamp = now_ms()
        due_at = self._run_at_ms(run_at=run_at, delay=delay, now=timestamp)

        with self._infra._orchestrator.command():
            existing = self._find_by_idempotency(queue, idempotency_key)
            if existing is not None:
                return existing.id
            self._infra._enforce_queue_limit(queue)
            self._infra._enforce_payload_limit(payload, "job")
            self._infra._enforce_storage_limits()

            job = Job(
                id=uuid4().hex,
                queue=queue,
                job_type=job_type,
                payload=payload,
                status=QUEUED,
                priority=priority,
                run_at=due_at,
                attempts=0,
                max_attempts=max_attempts,
                idempotency_key=idempotency_key,
                worker_id=None,
                claimed_at=None,
                claim_deadline=None,
                last_error=None,
                created_at=timestamp,
                updated_at=timestamp,
            )

            if durability == STRICT:
                self._write_job(job)
                if in_strict_transaction(self._infra):
                    after_strict_commit(self._infra, lambda job=job: self._publish_clean(job))
                else:
                    self._publish_clean(job)
                return job.id

            self._infra._enforce_dirty_write_limit()
            self._publish_dirty(job)
            return job.id

    def worker(self, queue: str, job_type: str):
        """Register a function as a worker for one queue/job type pair."""
        self._validate_queue(queue)
        self._validate_job_type(job_type)

        def decorator(func: Callable[[Job], Any]):
            self._workers[(queue, job_type)] = func
            return func

        return decorator

    def run_once(self, queue: str, *, worker_id: str = "worker-1") -> Job | None:
        """Claim and run one due job from a queue.

        Returns the claimed job, or None if no job was available. Handler success
        acks the job; handler failure records a retryable failure and re-raises.
        """
        job = self.claim(queue, worker_id=worker_id)
        if job is None:
            return None
        handler = self._workers.get((queue, job.job_type))
        if handler is None:
            self.fail(job.id, f"No worker registered for {queue}/{job.job_type}", retry=False)
            return job
        try:
            handler(job)
        except Exception as exc:
            self.fail(job.id, str(exc), retry=True)
            raise
        self.ack(job.id)
        return job

    def run_pending(self, queue: str, *, worker_id: str = "worker-1", limit: int | None = None) -> int:
        """Run due jobs from a queue until empty or limit is reached.

        Handler exceptions are recorded on the job (retry or fail) but do not
        stop the loop — remaining due jobs are still processed.
        """
        count = 0
        while limit is None or count < limit:
            try:
                job = self.run_once(queue, worker_id=worker_id)
            except Exception:
                count += 1
                continue
            if job is None:
                break
            count += 1
        return count

    def claim(self, queue: str, worker_id: str, *, now: int | None = None) -> Job | None:
        """Claim the next due job for a worker."""
        self._validate_queue(queue)
        if not worker_id:
            raise ValueError("worker_id is required.")
        timestamp = now_ms() if now is None else now
        claim_deadline = timestamp + int(self._infra.config.job_claim_timeout * 1000)

        with self._infra._orchestrator.command():
            job = self._next_claimable(queue, timestamp)
            if job is None:
                return None
            claimed = job.with_changes(
                status=CLAIMED,
                worker_id=worker_id,
                claimed_at=timestamp,
                claim_deadline=claim_deadline,
                updated_at=timestamp,
            )
            self._write_job(claimed)
            self._publish_clean(claimed)
            return claimed

    def ack(self, job_id: str) -> None:
        """Mark a claimed job as succeeded."""
        with self._infra._orchestrator.command():
            job = self._require_job(job_id)
            updated = job.with_changes(status=SUCCEEDED, updated_at=now_ms())
            self._write_job(updated)
            self._publish_clean(updated)

    def fail(self, job_id: str, error: str, *, retry: bool = True) -> None:
        """Fail a job, optionally requeueing it with a simple backoff."""
        with self._infra._orchestrator.command():
            job = self._require_job(job_id)
            timestamp = now_ms()
            attempts = job.attempts + 1

            if retry and attempts < job.max_attempts:
                delay_ms = min(60_000, (2 ** max(0, attempts - 1)) * 1000)
                updated = job.with_changes(
                    status=QUEUED,
                    attempts=attempts,
                    run_at=timestamp + delay_ms,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    last_error=error,
                    updated_at=timestamp,
                )
            else:
                updated = job.with_changes(
                    status=DEAD if retry else FAILED,
                    attempts=attempts,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    last_error=error,
                    updated_at=timestamp,
                )

            self._write_job(updated)
            self._publish_clean(updated)

    def cancel(self, job_id: str) -> None:
        """Cancel a job that has not already completed."""
        with self._infra._orchestrator.command():
            job = self._require_job(job_id)
            updated = job.with_changes(status=CANCELLED, updated_at=now_ms())
            self._write_job(updated)
            self._publish_clean(updated)

    def retry(self, job_id: str, *, run_at: int | float | datetime | None = None) -> None:
        """Move a failed or dead job back to the queue for manual retry."""
        with self._infra._orchestrator.command():
            job = self._require_job(job_id)
            if job.status not in {FAILED, DEAD, CANCELLED}:
                raise ValueError("only failed, dead, or cancelled jobs can be retried.")
            timestamp = now_ms()
            updated = job.with_changes(
                status=QUEUED,
                run_at=self._run_at_ms(run_at=run_at, delay=None, now=timestamp),
                worker_id=None,
                claimed_at=None,
                claim_deadline=None,
                last_error=None,
                updated_at=timestamp,
            )
            self._write_job(updated)
            self._publish_clean(updated)

    def get(self, job_id: str) -> Job | None:
        with self._infra._orchestrator.command():
            return self._jobs.get(job_id)

    def list(self, queue: str | None = None, status: str | None = None, limit: int = 100) -> list[Job]:
        with self._infra._orchestrator.command():
            jobs = sorted(self._jobs.values(), key=lambda job: (job.created_at, job.id))
            output = []
            for job in jobs:
                if queue is not None and job.queue != queue:
                    continue
                if status is not None and job.status != status:
                    continue
                output.append(job)
                if len(output) >= limit:
                    break
            return output

    def queue_depth(self, queue: str) -> int:
        with self._infra._orchestrator.command():
            return sum(1 for job in self._jobs.values() if job.queue == queue and job.status == QUEUED)

    def requeue_stale(self, *, now: int | None = None) -> int:
        """Requeue claimed jobs whose claim deadline has expired."""
        timestamp = now_ms() if now is None else now
        count = 0
        with self._infra._orchestrator.command():
            for job in list(self._jobs.values()):
                if job.status != CLAIMED or job.claim_deadline is None or job.claim_deadline > timestamp:
                    continue
                updated = job.with_changes(
                    status=QUEUED,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    updated_at=timestamp,
                )
                self._write_job(updated)
                self._publish_clean(updated)
                count += 1
        return count

    def prune(self, *, statuses: set[str] | None = None, older_than: int) -> int:
        """Delete terminal jobs older than a cutoff timestamp in milliseconds."""
        statuses = statuses or FINAL_STATUSES
        with self._infra._orchestrator.command():
            removable = [
                job_id
                for job_id, job in self._jobs.items()
                if job.status in statuses and job.updated_at <= older_than
            ]
            if not removable:
                return 0
            self._infra._store.executemany("DELETE FROM jobs WHERE id = ?", [(job_id,) for job_id in removable])
            for job_id in removable:
                self._jobs.pop(job_id, None)
                self._dirty_ids.discard(job_id)
        return len(removable)

    def flush(self) -> int:
        """Write dirty eventual enqueues to SQLite."""
        with self._infra._orchestrator.command():
            dirty_jobs = [self._jobs[job_id] for job_id in self._dirty_ids if job_id in self._jobs]
            if not dirty_jobs:
                return 0

            self._infra._store.begin()
            try:
                for job in dirty_jobs:
                    self._write_job(job)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise

            touched = len(dirty_jobs)
            self._dirty_ids.clear()
            return touched

    def load_from_sqlite(self) -> None:
        """Load jobs from SQLite and requeue expired claims."""
        timestamp = now_ms()
        rows = self._infra._store.execute(
            """
            SELECT id, queue, job_type, payload, serializer, status, priority, run_at,
                   attempts, max_attempts, idempotency_key, worker_id, claimed_at,
                   claim_deadline, last_error, created_at, updated_at
            FROM jobs
            """
        ).fetchall()

        for row in rows:
            payload = self._infra._serializer.loads(row["payload"])
            job = Job(
                id=row["id"],
                queue=row["queue"],
                job_type=row["job_type"],
                payload=payload,
                status=row["status"],
                priority=row["priority"],
                run_at=row["run_at"],
                attempts=row["attempts"],
                max_attempts=row["max_attempts"],
                idempotency_key=row["idempotency_key"],
                worker_id=row["worker_id"],
                claimed_at=row["claimed_at"],
                claim_deadline=row["claim_deadline"],
                last_error=row["last_error"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            if job.status == CLAIMED and job.claim_deadline is not None and job.claim_deadline <= timestamp:
                job = job.with_changes(
                    status=QUEUED,
                    worker_id=None,
                    claimed_at=None,
                    claim_deadline=None,
                    updated_at=timestamp,
                )
                self._write_job(job)
            self._jobs[job.id] = job
            self._index_job(job)

    def dirty_count(self) -> int:
        return len(self._dirty_ids)

    def _publish_clean(self, job: Job) -> None:
        self._jobs[job.id] = job
        self._dirty_ids.discard(job.id)
        self._index_job(job)

    def _publish_dirty(self, job: Job) -> None:
        self._jobs[job.id] = job
        self._dirty_ids.add(job.id)
        self._index_job(job)

    def _write_job(self, job: Job) -> None:
        payload = self._infra._serializer.dumps(job.payload)
        self._infra._store.execute(
            """
            INSERT INTO jobs(
                id, queue, job_type, payload, serializer, status, priority, run_at,
                attempts, max_attempts, idempotency_key, worker_id, claimed_at,
                claim_deadline, last_error, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                queue=excluded.queue,
                job_type=excluded.job_type,
                payload=excluded.payload,
                serializer=excluded.serializer,
                status=excluded.status,
                priority=excluded.priority,
                run_at=excluded.run_at,
                attempts=excluded.attempts,
                max_attempts=excluded.max_attempts,
                idempotency_key=excluded.idempotency_key,
                worker_id=excluded.worker_id,
                claimed_at=excluded.claimed_at,
                claim_deadline=excluded.claim_deadline,
                last_error=excluded.last_error,
                updated_at=excluded.updated_at
            """,
            (
                job.id,
                job.queue,
                job.job_type,
                payload,
                self._infra._serializer.name,
                job.status,
                job.priority,
                job.run_at,
                job.attempts,
                job.max_attempts,
                job.idempotency_key,
                job.worker_id,
                job.claimed_at,
                job.claim_deadline,
                job.last_error,
                job.created_at,
                job.updated_at,
            ),
        )

    def _next_claimable(self, queue: str, timestamp: int) -> Job | None:
        self._promote_due(queue, timestamp)
        ready = self._ready_by_queue.get(queue)
        if not ready:
            return None

        while ready:
            priority_key, run_at, created_at, job_id = heapq.heappop(ready)
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.queue != queue
                or job.status != QUEUED
                or job.run_at != run_at
                or job.priority != -priority_key
                or job.created_at != created_at
            ):
                continue
            return job
        return None

    def _index_job(self, job: Job) -> None:
        if job.status != QUEUED:
            return
        heapq.heappush(
            self._scheduled_by_queue.setdefault(job.queue, []),
            (job.run_at, -job.priority, job.created_at, job.id),
        )

    def _promote_due(self, queue: str, timestamp: int) -> None:
        scheduled = self._scheduled_by_queue.get(queue)
        if not scheduled:
            return

        ready = self._ready_by_queue.setdefault(queue, [])
        while scheduled and scheduled[0][0] <= timestamp:
            run_at, priority_key, created_at, job_id = heapq.heappop(scheduled)
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.queue != queue
                or job.status != QUEUED
                or job.run_at != run_at
                or job.priority != -priority_key
                or job.created_at != created_at
            ):
                continue
            heapq.heappush(ready, (priority_key, run_at, created_at, job_id))

    def _find_by_idempotency(self, queue: str, idempotency_key: str | None) -> Job | None:
        if idempotency_key is None:
            return None
        for job in self._jobs.values():
            if job.queue == queue and job.idempotency_key == idempotency_key:
                return job
        return None

    def _require_job(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Unknown job id: {job_id}")
        return job

    def _run_at_ms(self, *, run_at: int | float | datetime | None, delay: int | float | None, now: int) -> int:
        if run_at is not None and delay is not None:
            raise ValueError("Use run_at or delay, not both.")
        if delay is not None:
            if delay < 0:
                raise ValueError("delay must not be negative.")
            return now + int(float(delay) * 1000)
        if run_at is None:
            return now
        if isinstance(run_at, datetime):
            value = run_at
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return int(value.timestamp() * 1000)
        return int(float(run_at) * 1000) if float(run_at) < 10_000_000_000 else int(run_at)

    def _validate_queue(self, queue: str) -> None:
        if not queue:
            raise ValueError("queue is required.")

    def _validate_job_type(self, job_type: str) -> None:
        if not job_type:
            raise ValueError("job_type is required.")



