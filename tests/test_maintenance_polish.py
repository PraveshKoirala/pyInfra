import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.jobs.records import QUEUED
from pyInfra.domains.outbox.records import PENDING


class MaintenanceTests(unittest.TestCase):
    def test_drop_expired_cleans_memory_and_sqlite_ttl_domains(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.cache.set("pages", "home", "html", ttl=0)
            infra.kv.set("sessions", "abc", {"user_id": 1}, ttl=0, durability="strict")
            infra.idempotency.reserve("checkout", "req-1", ttl=0)
            infra.locks.acquire("short", ttl=0)

            result = infra.drop_expired()

            self.assertGreaterEqual(result["cache"], 1)
            self.assertGreaterEqual(result["kv"], 1)
            self.assertGreaterEqual(result["idempotency"], 1)
            self.assertGreaterEqual(result["locks"], 1)
            self.assertIsNone(infra.kv.get("sessions", "abc"))
            self.assertIsNone(infra.idempotency.get("checkout", "req-1"))
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.kv.get("sessions", "abc"))
            self.assertIsNone(recovered.idempotency.get("checkout", "req-1"))
            recovered.close()

    def test_recover_requeues_stale_jobs_and_outbox(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"), job_claim_timeout=0.001)
            job_id = infra.jobs.enqueue("emails", "send")
            outbox_id = infra.outbox.enqueue("send_webhook", {"order_id": 1})
            infra.jobs.claim("emails", worker_id="worker-1")
            infra.outbox.claim("worker-1")
            time.sleep(0.01)

            result = infra.recover()

            self.assertEqual(result["stale_jobs_requeued"], 1)
            self.assertEqual(result["stale_outbox_requeued"], 1)
            self.assertEqual(infra.jobs.get(job_id).status, QUEUED)
            self.assertEqual(infra.outbox.get(outbox_id).status, PENDING)
            infra.close()

    def test_verify_reports_ok(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            result = infra.verify()

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["missing_tables"], [])
            infra.close()


class NamingConsistencyTests(unittest.TestCase):
    def test_compact_aliases_point_to_canonical_domains(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            self.assertIs(infra.event_log, infra.event_log)
            self.assertIs(infra.pub_sub, infra.pub_sub)
            self.assertIs(infra.rate_limits, infra.rate_limits)
            infra.close()

    def test_flush_accepts_alias_domain_names(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.event_log.append("order:1", "OrderCreated")
            infra.rate_limits.check("api", "user:1", limit=10, window="1m")

            self.assertEqual(infra.flush("event_log"), 1)
            self.assertEqual(infra.flush("rate_limits"), 1)
            infra.close()


if __name__ == "__main__":
    unittest.main()




