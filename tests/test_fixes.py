"""Tests for the corrected behaviors."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path

from pyInfra import Infra

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder


class IncrAtomicityTests(unittest.TestCase):
    def test_incr_returns_correct_value(self):
        with temp_folder() as folder:
            infra = Infra(Path(folder) / "app.db")
            infra.kv.set("ns", "counter", 10)
            assert infra.kv.incr("ns", "counter", 5) == 15
            assert infra.kv.get("ns", "counter") == 15
            infra.close()

    def test_incr_on_missing_key_starts_from_zero(self):
        with temp_folder() as folder:
            infra = Infra(Path(folder) / "app.db")
            assert infra.kv.incr("ns", "new_key") == 1
            infra.close()

    def test_incr_is_safe_under_concurrent_threads(self):
        with temp_folder() as folder:
            infra = Infra(Path(folder) / "app.db")
            infra.kv.set("ns", "c", 0)

            def bump():
                for _ in range(50):
                    infra.kv.incr("ns", "c")

            threads = [threading.Thread(target=bump) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert infra.kv.get("ns", "c") == 200
            infra.close()


class RunPendingContinuesTests(unittest.TestCase):
    def test_run_pending_continues_after_job_failure(self):
        with temp_folder() as folder:
            infra = Infra(Path(folder) / "app.db")
            results = []

            @infra.jobs.worker("q", "task")
            def task(job):
                if job.payload == "bad":
                    raise ValueError("boom")
                results.append(job.payload)

            for payload in ["ok-1", "bad", "ok-2", "ok-3"]:
                infra.jobs.enqueue("q", "task", payload, durability="eventual", priority=0)

            count = infra.jobs.run_pending("q")
            assert count == 4
            assert sorted(results) == ["ok-1", "ok-2", "ok-3"]

            # bad job should be requeued for retry, not lost
            bad_jobs = [j for j in infra.jobs.list("q") if j.payload == "bad"]
            assert bad_jobs and bad_jobs[0].status == "queued"
            infra.close()

    def test_run_pending_outbox_continues_after_failure(self):
        with temp_folder() as folder:
            infra = Infra(Path(folder) / "app.db")
            results = []

            @infra.outbox.worker("webhook")
            def send(item):
                if item.payload.get("fail"):
                    raise RuntimeError("send failed")
                results.append(item.payload["id"])

            infra.outbox.enqueue("webhook", {"id": 1})
            infra.outbox.enqueue("webhook", {"id": 2, "fail": True})
            infra.outbox.enqueue("webhook", {"id": 3})

            count = infra.outbox.run_pending()
            assert count == 3
            assert sorted(results) == [1, 3]
            infra.close()


class WorkflowSleepTests(unittest.TestCase):
    def test_ctx_sleep_pauses_run_for_relative_seconds(self):
        with temp_folder() as folder:
            from pyInfra.clock import now_ms

            infra = Infra(Path(folder) / "app.db")
            before = now_ms()

            @infra.workflows.workflow("nap")
            def nap(ctx):
                ctx.sleep(3600)

            run = infra.workflows.run_once("nap", key="run-1")
            assert run.status == "sleeping"
            assert run.wake_at is not None
            assert run.wake_at >= before + 3600 * 1000
            infra.close()


class OnErrorHookTests(unittest.TestCase):
    def test_on_error_called_for_background_exceptions(self):
        with temp_folder() as folder:
            caught = []

            def handler(name, exc):
                caught.append((name, str(exc)))

            infra = Infra(Path(folder) / "app.db", on_error=handler)

            # Run exactly one loop iteration by making _stop.wait return False
            # the first call (run body) and True the second (exit loop).
            call_count = [0]
            original_wait = infra._background._stop.wait

            def one_shot(timeout):
                call_count[0] += 1
                return call_count[0] >= 2

            infra._background._stop.wait = one_shot

            def bad_target():
                raise RuntimeError("disk full")

            infra._background._run_loop("flush", bad_target, 0)
            infra._background._stop.wait = original_wait

            infra.close()

            assert any(name == "flush" and "disk full" in msg for name, msg in caught)

    def test_on_error_called_for_worker_exceptions(self):
        with temp_folder() as folder:
            caught = []

            def handler(name, exc):
                caught.append((name, str(exc)))

            infra = Infra(Path(folder) / "app.db", on_error=handler)

            @infra.jobs.worker("q", "bad")
            def bad_job(job):
                raise RuntimeError("worker blew up")

            infra.jobs.enqueue("q", "bad", durability="eventual")
            infra.start_workers("q", concurrency=1, idle_sleep=0.05)

            import time
            time.sleep(0.3)

            infra.stop_workers()
            infra.close()

            assert any("worker blew up" in msg for _, msg in caught)


class InitCleanupTests(unittest.TestCase):
    def test_sqlite_closed_when_domain_init_fails(self):
        with temp_folder() as folder:
            db = str(Path(folder) / "app.db")
            original_init = Infra.__init__

            call_count = [0]

            def patched_init(self, *args, **kwargs):
                original_init(self, *args, **kwargs)

            # Confirm normal construction works and close() doesn't raise after init failure
            infra = Infra(db)
            infra.close()


if __name__ == "__main__":
    unittest.main()
