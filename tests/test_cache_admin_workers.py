import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.jobs.records import FAILED, QUEUED, SUCCEEDED


class CacheTests(unittest.TestCase):
    def test_cache_set_get_delete_clear(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.cache.set("pages", "home", "html")
            self.assertEqual(infra.cache.get("pages", "home"), "html")

            infra.cache.delete("pages", "home")
            self.assertIsNone(infra.cache.get("pages", "home"))

            infra.cache.set("pages", "home", "html")
            infra.cache.set("users", "1", {"name": "Ada"})
            infra.cache.clear("pages")
            self.assertIsNone(infra.cache.get("pages", "home"))
            self.assertEqual(infra.cache.get("users", "1"), {"name": "Ada"})
            infra.cache.clear()
            self.assertEqual(infra.cache.list(), [])
            infra.close()

    def test_cache_ttl_expires(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.cache.set("pages", "home", "html", ttl=0.001)
            time.sleep(0.01)
            self.assertIsNone(infra.cache.get("pages", "home"))
            infra.close()

    def test_memoize(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            calls = []

            @infra.cache.memoize("math")
            def add(a, b):
                calls.append((a, b))
                return a + b

            self.assertEqual(add(1, 2), 3)
            self.assertEqual(add(1, 2), 3)
            self.assertEqual(calls, [(1, 2)])
            infra.close()


class AdminTests(unittest.TestCase):
    def test_admin_lists_runtime_state(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "send_welcome")
            infra.kv.set("settings", "theme", "dark")
            infra.cache.set("pages", "home", "html")
            infra.pub_sub.subscribe("user.created", lambda event: None)
            infra.scheduler.every("sync", "1m", "sync_customers")
            infra.outbox.enqueue("send_webhook", {"order_id": 1})
            infra.audit.record("user.login", actor="user:1")
            infra.locks.acquire("daily-billing")

            self.assertEqual(infra.admin.list_queues(), ["emails"])
            self.assertEqual(infra.admin.queue_depth("emails"), 1)
            self.assertEqual(infra.admin.get_job(job_id).job_type, "send_welcome")
            self.assertEqual(infra.admin.list_kv_namespaces(), ["settings"])
            self.assertEqual(infra.admin.list_cache_namespaces(), ["pages"])
            self.assertEqual(infra.admin.list_topics(), ["user.created"])
            self.assertEqual(len(infra.admin.list_schedules()), 1)
            self.assertEqual(len(infra.admin.list_outbox()), 1)
            self.assertEqual(len(infra.admin.list_audit()), 1)
            self.assertEqual(len(infra.admin.list_locks()), 1)
            self.assertEqual(infra.admin.health()["status"], "ok")
            infra.close()


class WorkerTests(unittest.TestCase):
    def test_worker_decorator_run_once_and_run_pending(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            seen = []

            @infra.jobs.worker("emails", "send_welcome")
            def send_welcome(job):
                seen.append(job.payload["user_id"])

            first = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 1})
            second = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 2})

            claimed = infra.jobs.run_once("emails")
            self.assertIn(claimed.id, {first, second})
            self.assertEqual(infra.jobs.get(claimed.id).status, SUCCEEDED)

            count = infra.jobs.run_pending("emails")
            self.assertEqual(count, 1)
            self.assertEqual(infra.jobs.get(second).status, SUCCEEDED)
            self.assertEqual(sorted(seen), [1, 2])
            infra.close()

    def test_missing_worker_marks_job_failed(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "missing")

            job = infra.jobs.run_once("emails")

            self.assertEqual(job.id, job_id)
            self.assertEqual(infra.jobs.get(job_id).status, FAILED)
            infra.close()

    def test_worker_exception_requeues_job(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            @infra.jobs.worker("emails", "send_welcome")
            def send_welcome(job):
                raise RuntimeError("smtp down")

            job_id = infra.jobs.enqueue("emails", "send_welcome")

            with self.assertRaises(RuntimeError):
                infra.jobs.run_once("emails")

            job = infra.jobs.get(job_id)
            self.assertEqual(job.status, QUEUED)
            self.assertEqual(job.attempts, 1)
            infra.close()


if __name__ == "__main__":
    unittest.main()




