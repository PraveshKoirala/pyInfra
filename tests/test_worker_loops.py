import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.jobs.records import QUEUED, SUCCEEDED


class WorkerLoopTests(unittest.TestCase):
    def test_worker_loop_runs_registered_jobs(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            seen = []

            @infra.jobs.worker("emails", "send_welcome")
            def send_welcome(job):
                seen.append(job.payload["user_id"])

            job_id = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 123})
            infra.start_workers("emails", idle_sleep=0.01)
            try:
                deadline = time.time() + 1.0
                while infra.jobs.get(job_id).status != SUCCEEDED and time.time() < deadline:
                    time.sleep(0.01)

                self.assertEqual(infra.jobs.get(job_id).status, SUCCEEDED)
                self.assertEqual(seen, [123])
                self.assertTrue(infra.worker_status()["running"])
            finally:
                infra.close()
            self.assertFalse(infra.worker_status()["running"])

    def test_worker_loop_records_handler_errors_and_requeues(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            @infra.jobs.worker("emails", "send_welcome")
            def send_welcome(job):
                raise RuntimeError("smtp down")

            job_id = infra.jobs.enqueue("emails", "send_welcome")
            infra.start_workers("emails", idle_sleep=0.01)
            try:
                deadline = time.time() + 1.0
                while not infra.worker_status()["errors"] and time.time() < deadline:
                    time.sleep(0.01)

                self.assertTrue(infra.worker_status()["errors"])
                self.assertEqual(infra.jobs.get(job_id).status, QUEUED)
                self.assertEqual(infra.jobs.get(job_id).attempts, 1)
            finally:
                infra.close()

    def test_worker_loop_concurrency_starts_multiple_threads(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.start_workers("emails", concurrency=2, idle_sleep=0.01)
            try:
                status = infra.worker_status()
                self.assertTrue(status["running"])
                self.assertEqual(status["queues"], {"emails": 2})
                self.assertEqual(len(status["threads"]), 2)
            finally:
                infra.close()


if __name__ == "__main__":
    unittest.main()
