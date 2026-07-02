"""Admin/introspection domain.

Admin is intentionally a thin facade over existing domains. It does not own
state; it gathers operational views in one predictable place.
"""

from __future__ import annotations

from typing import Any

from ...clock import now_ms


class AdminDomain:
    """Small introspection API for queues, jobs, schedules, and state."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    def list_queues(self) -> list[str]:
        return sorted({job.queue for job in self._infra.jobs.list(limit=10_000)})

    def queue_depth(self, queue: str) -> int:
        return self._infra.jobs.queue_depth(queue)

    def list_jobs(self, queue: str | None = None, status: str | None = None, limit: int = 100):
        return self._infra.jobs.list(queue=queue, status=status, limit=limit)

    def get_job(self, job_id: str):
        return self._infra.jobs.get(job_id)

    def list_kv_namespaces(self) -> list[str]:
        return sorted({namespace for namespace, _key in self._infra.kv._entries.keys()})

    def list_topics(self) -> list[str]:
        return self._infra.pub_sub.list_topics()

    def list_schedules(self):
        return self._infra.scheduler.list()

    def list_locks(self):
        return self._infra.locks.list()

    def list_outbox(self, status: str | None = None, limit: int = 100):
        return self._infra.outbox.list(status=status, limit=limit)

    def list_audit(self, limit: int = 100):
        return self._infra.audit.list(limit=limit)

    def list_cache_namespaces(self) -> list[str]:
        return sorted({entry.namespace for entry in self._infra.cache.list()})

    def health(self) -> dict[str, object]:
        base = self._infra.health()
        # Augment with new-domain counts
        try:
            all_flags = self._infra.flags.list()
            base["flags"] = {"total": len(all_flags), "enabled": sum(1 for f in all_flags if f["enabled"])}
        except Exception:
            pass
        try:
            base["sessions_active"] = self._infra.sessions.count_active()
        except Exception:
            pass
        try:
            base["circuit_breakers"] = {
                name: s["state"] for name, s in self._infra.circuit._circuits.items()
            }
        except Exception:
            pass
        try:
            base["counters_total"] = len(self._infra.counters._values)
        except Exception:
            pass
        try:
            base["leaderboard_boards"] = len(self._infra.ranks.boards())
        except Exception:
            pass
        try:
            base["appconfig_keys"] = len(self._infra.appconfig._cache)
        except Exception:
            pass
        try:
            row = self._infra._store.execute(
                "SELECT COUNT(*) as cnt FROM vault_entries"
            ).fetchone()
            base["vault_entries"] = row["cnt"] if row else 0
        except Exception:
            pass
        try:
            rows = self._infra._store.execute(
                "SELECT COUNT(DISTINCT collection) as cnt FROM search_docs"
            ).fetchone()
            base["search_collections"] = rows["cnt"] if rows else 0
        except Exception:
            pass
        try:
            rows = self._infra._store.execute(
                "SELECT COUNT(DISTINCT collection) as cnt FROM documents"
            ).fetchone()
            base["docs_collections"] = rows["cnt"] if rows else 0
        except Exception:
            pass
        try:
            base["changes"] = {
                "latest_seq": self._infra.changes.latest_seq(),
                "subscribers": self._infra.changes.subscriber_count(),
            }
        except Exception:
            pass
        return base

    def snapshot(self) -> dict[str, object]:
        """Return one operational view suitable for admin pages and alerts."""
        timestamp = now_ms()
        with self._infra._orchestrator.command():
            jobs_by_queue: dict[str, dict[str, object]] = {}
            for job in self._infra.jobs._jobs.values():
                entry = jobs_by_queue.setdefault(
                    job.queue,
                    {
                        "depth": 0,
                        "statuses": {},
                        "oldest_queued_age_ms": None,
                    },
                )
                statuses = entry["statuses"]
                statuses[job.status] = statuses.get(job.status, 0) + 1
                if job.status == "queued":
                    entry["depth"] = int(entry["depth"]) + 1
                    age = max(0, timestamp - job.created_at)
                    current = entry["oldest_queued_age_ms"]
                    entry["oldest_queued_age_ms"] = age if current is None else max(int(current), age)

            outbox_statuses: dict[str, int] = {}
            oldest_pending_age_ms: int | None = None
            for item in self._infra.outbox._items.values():
                outbox_statuses[item.status] = outbox_statuses.get(item.status, 0) + 1
                if item.status == "pending":
                    age = max(0, timestamp - item.created_at)
                    oldest_pending_age_ms = age if oldest_pending_age_ms is None else max(oldest_pending_age_ms, age)

            scheduler_lag_ms = 0
            due_schedules = 0
            for schedule in self._infra.scheduler._schedules.values():
                if schedule.paused or schedule.next_run_at is None or schedule.next_run_at > timestamp:
                    continue
                due_schedules += 1
                scheduler_lag_ms = max(scheduler_lag_ms, timestamp - schedule.next_run_at)

            return {
                "health": self._infra.health(),
                "flush": self._infra.flush_status(),
                "storage": self._infra.storage_status(),
                "jobs": {
                    "queues": dict(sorted(jobs_by_queue.items())),
                    "total": len(self._infra.jobs._jobs),
                },
                "outbox": {
                    "statuses": dict(sorted(outbox_statuses.items())),
                    "pending": outbox_statuses.get("pending", 0),
                    "oldest_pending_age_ms": oldest_pending_age_ms,
                },
                "scheduler": {
                    "total": len(self._infra.scheduler._schedules),
                    "due": due_schedules,
                    "lag_ms": scheduler_lag_ms,
                },
                "background": self._infra.background_status(),
                "workers": self._infra.worker_status(),
                "flags": {
                    "total": len(self._infra.flags._flags),
                    "enabled": sum(1 for f in self._infra.flags._flags.values() if f["enabled"]),
                },
                "sessions_active": self._infra.sessions.count_active(),
                "circuit_breakers": {
                    name: {"state": s["state"], "failures": s["failures"]}
                    for name, s in self._infra.circuit._circuits.items()
                },
                "counters_total": len(self._infra.counters._values),
                "leaderboard_boards": len(self._infra.ranks.boards()),
                "appconfig_keys": len(self._infra.appconfig._cache),
                "search_collections": (
                    lambda: (
                        self._infra._store.execute(
                            "SELECT COUNT(DISTINCT collection) as cnt FROM search_docs"
                        ).fetchone() or {"cnt": 0}
                    )["cnt"]
                )(),
            }

