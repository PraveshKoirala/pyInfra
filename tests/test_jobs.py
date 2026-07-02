import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.jobs.records import CANCELLED, CLAIMED, DEAD, FAILED, QUEUED, SUCCEEDED


class JobsTests(unittest.TestCase):
    def test_strict_enqueue_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            job_id = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 1})
            infra.close()

            recovered = Infra(str(db))
            job = recovered.jobs.get(job_id)
            self.assertIsNotNone(job)
            self.assertEqual(job.queue, "emails")
            self.assertEqual(job.payload, {"user_id": 1})
            recovered.close()

    def test_eventual_enqueue_flushes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            job_id = infra.jobs.enqueue("emails", "send_welcome", durability="eventual")

            self.assertEqual(infra.flush_status()["dirty_domains"], ["jobs"])
            self.assertEqual(infra.flush("jobs"), 1)
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNotNone(recovered.jobs.get(job_id))
            recovered.close()

    def test_claim_returns_highest_priority_due_job(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            low = infra.jobs.enqueue("emails", "low", priority=0)
            high = infra.jobs.enqueue("emails", "high", priority=10)

            claimed = infra.jobs.claim("emails", worker_id="worker-1")

            self.assertEqual(claimed.id, high)
            self.assertEqual(claimed.status, CLAIMED)
            self.assertEqual(claimed.worker_id, "worker-1")
            self.assertEqual(infra.jobs.get(low).status, QUEUED)
            infra.close()

    def test_ack_marks_job_succeeded(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "send")
            infra.jobs.claim("emails", worker_id="worker-1")

            infra.jobs.ack(job_id)

            self.assertEqual(infra.jobs.get(job_id).status, SUCCEEDED)
            infra.close()

    def test_fail_requeues_then_deads_after_max_attempts(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "send", max_attempts=2)
            first = infra.jobs.claim("emails", worker_id="worker-1")
            infra.jobs.fail(first.id, "smtp down", retry=True)

            after_first = infra.jobs.get(job_id)
            self.assertEqual(after_first.status, QUEUED)
            self.assertEqual(after_first.attempts, 1)

            second = infra.jobs.claim("emails", worker_id="worker-1", now=after_first.run_at)
            infra.jobs.fail(second.id, "still down", retry=True)

            final = infra.jobs.get(job_id)
            self.assertEqual(final.status, DEAD)
            self.assertEqual(final.attempts, 2)
            infra.close()

    def test_fail_without_retry_marks_failed(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "send")
            infra.jobs.claim("emails", worker_id="worker-1")

            infra.jobs.fail(job_id, "bad payload", retry=False)

            self.assertEqual(infra.jobs.get(job_id).status, FAILED)
            infra.close()

    def test_cancel_marks_job_cancelled(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            job_id = infra.jobs.enqueue("emails", "send")

            infra.jobs.cancel(job_id)

            self.assertEqual(infra.jobs.get(job_id).status, CANCELLED)
            infra.close()

    def test_idempotency_key_returns_existing_job(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            first = infra.jobs.enqueue("billing", "charge", idempotency_key="charge:1")
            second = infra.jobs.enqueue("billing", "charge", idempotency_key="charge:1")

            self.assertEqual(first, second)
            self.assertEqual(len(infra.jobs.list(queue="billing")), 1)
            infra.close()

    def test_strict_block_rolls_back_job_memory_and_sqlite(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.jobs.enqueue("billing", "charge")
                    raise RuntimeError("stop")

            self.assertEqual(infra.jobs.list(queue="billing"), [])
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.jobs.list(queue="billing"), [])
            recovered.close()

    def test_startup_requeues_stale_claim(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db), job_claim_timeout=0.001)
            job_id = infra.jobs.enqueue("emails", "send")
            infra.jobs.claim("emails", worker_id="worker-1")
            infra.close()

            time.sleep(0.01)
            recovered = Infra(str(db), job_claim_timeout=0.001)
            job = recovered.jobs.get(job_id)

            self.assertEqual(job.status, QUEUED)
            self.assertIsNone(job.worker_id)
            recovered.close()


if __name__ == "__main__":
    unittest.main()



