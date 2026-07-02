import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class AuditTests(unittest.TestCase):
    def test_strict_audit_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            record_id = infra.audit.record(
                "subscription.cancelled",
                actor="user:1",
                resource="subscription:1",
                payload={"reason": "user_request"},
            )
            infra.close()

            recovered = Infra(str(db))
            records = recovered.audit.list(action="subscription.cancelled")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].id, record_id)
            self.assertEqual(records[0].payload, {"reason": "user_request"})
            recovered.close()

    def test_eventual_audit_flushes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.audit.record("user.login", actor="user:1", durability="eventual")

            self.assertEqual(infra.flush_status()["dirty_domains"], ["audit"])
            infra.flush("audit")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(len(recovered.audit.list(actor="user:1")), 1)
            recovered.close()

    def test_strict_block_rolls_back_audit(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.audit.record("order.created", actor="user:1")
                    raise RuntimeError("stop")

            self.assertEqual(infra.audit.list(), [])
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.audit.list(), [])
            recovered.close()

    def test_audit_filters(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.audit.record("user.login", actor="user:1")
            infra.audit.record("user.logout", actor="user:1")
            infra.audit.record("user.login", actor="user:2")

            self.assertEqual(len(infra.audit.list(action="user.login")), 2)
            self.assertEqual(len(infra.audit.list(actor="user:1")), 2)
            infra.close()


class MetricsTests(unittest.TestCase):
    def test_counter_gauge_and_observation_snapshot(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.metrics.incr("requests.total", tags={"route": "/"})
            infra.metrics.incr("requests.total", amount=2, tags={"route": "/"})
            infra.metrics.gauge("queue.depth", 5, tags={"queue": "emails"})
            infra.metrics.observe("checkout.ms", 100)
            infra.metrics.observe("checkout.ms", 150)

            snapshot = infra.metrics.snapshot()

            counter = snapshot["requests.total"][0]
            self.assertEqual(counter["value"], 3)
            self.assertEqual(counter["count"], 2)
            self.assertEqual(counter["total"], 3)

            gauge = snapshot["queue.depth"][0]
            self.assertEqual(gauge["value"], 5)

            observed = snapshot["checkout.ms"][0]
            self.assertEqual(observed["count"], 2)
            self.assertEqual(observed["total"], 250)
            self.assertEqual(observed["min"], 100)
            self.assertEqual(observed["max"], 150)
            infra.close()

    def test_metrics_flush_and_recover(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.metrics.incr("requests.total", tags={"route": "/"})
            self.assertEqual(infra.flush_status()["dirty_domains"], ["metrics"])
            infra.flush("metrics")
            infra.close()

            recovered = Infra(str(db))
            rollups = recovered.metrics.get("requests.total", tags={"route": "/"})
            self.assertEqual(len(rollups), 1)
            self.assertEqual(rollups[0].value, 1)
            recovered.close()

    def test_metrics_strict_writes_immediately(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.metrics.incr("requests.total", durability="strict")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.metrics.get("requests.total")[0].value, 1)
            recovered.close()

    def test_health_counts_metrics(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.metrics.gauge("queue.depth", 3)

            self.assertEqual(infra.health()["metrics"], 1)
            infra.close()


if __name__ == "__main__":
    unittest.main()


