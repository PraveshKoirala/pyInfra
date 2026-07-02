import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.idempotency.records import COMPLETED, FAILED, RESERVED
from pyInfra.domains.outbox.records import CLAIMED, DEAD, FAILED as OUTBOX_FAILED, PENDING, SUCCEEDED
from pyInfra.errors import IdempotencyConflict


class OutboxTests(unittest.TestCase):
    def test_strict_outbox_enqueue_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            item_id = infra.outbox.enqueue("send_webhook", {"order_id": 1})
            infra.close()

            recovered = Infra(str(db))
            item = recovered.outbox.get(item_id)
            self.assertIsNotNone(item)
            self.assertEqual(item.kind, "send_webhook")
            self.assertEqual(item.payload, {"order_id": 1})
            recovered.close()

    def test_outbox_claim_ack_and_fail(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            item_id = infra.outbox.enqueue("send_webhook", {"order_id": 1}, max_attempts=2)

            claimed = infra.outbox.claim("worker-1")
            self.assertEqual(claimed.id, item_id)
            self.assertEqual(claimed.status, CLAIMED)

            infra.outbox.fail(item_id, "network", retry=True)
            retried = infra.outbox.get(item_id)
            self.assertEqual(retried.status, PENDING)
            self.assertEqual(retried.attempts, 1)

            claimed_again = infra.outbox.claim("worker-1", now=retried.run_at)
            infra.outbox.fail(claimed_again.id, "network", retry=True)
            self.assertEqual(infra.outbox.get(item_id).status, DEAD)
            infra.close()

    def test_outbox_ack_marks_succeeded(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            item_id = infra.outbox.enqueue("send_email", {"user_id": 1})
            infra.outbox.claim("worker-1")

            infra.outbox.ack(item_id)

            self.assertEqual(infra.outbox.get(item_id).status, SUCCEEDED)
            infra.close()

    def test_outbox_fail_without_retry_marks_failed(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            item_id = infra.outbox.enqueue("send_email", {"user_id": 1})
            infra.outbox.claim("worker-1")

            infra.outbox.fail(item_id, "bad address", retry=False)

            self.assertEqual(infra.outbox.get(item_id).status, OUTBOX_FAILED)
            infra.close()

    def test_outbox_idempotency_key_returns_existing_item(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            first = infra.outbox.enqueue("send_webhook", {"order_id": 1}, idempotency_key="webhook:1")
            second = infra.outbox.enqueue("send_webhook", {"order_id": 1}, idempotency_key="webhook:1")

            self.assertEqual(first, second)
            self.assertEqual(len(infra.outbox.list()), 1)
            infra.close()

    def test_eventual_outbox_flushes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            item_id = infra.outbox.enqueue("send_webhook", {"order_id": 1}, durability="eventual")
            self.assertEqual(infra.flush_status()["dirty_domains"], ["outbox"])
            infra.flush("outbox")
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNotNone(recovered.outbox.get(item_id))
            recovered.close()

    def test_startup_requeues_stale_outbox_claim(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db), job_claim_timeout=0.001)
            item_id = infra.outbox.enqueue("send_webhook", {"order_id": 1})
            infra.outbox.claim("worker-1")
            infra.close()

            time.sleep(0.01)
            recovered = Infra(str(db), job_claim_timeout=0.001)
            item = recovered.outbox.get(item_id)
            self.assertEqual(item.status, PENDING)
            self.assertIsNone(item.worker_id)
            recovered.close()

    def test_strict_block_rolls_back_outbox(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.outbox.enqueue("send_webhook", {"order_id": 1})
                    raise RuntimeError("stop")

            self.assertEqual(infra.outbox.list(), [])
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.outbox.list(), [])
            recovered.close()


class IdempotencyTests(unittest.TestCase):
    def test_reserve_and_complete_recover(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-a")
            infra.idempotency.complete("checkout", "req-1", result={"order_id": 1})
            infra.close()

            recovered = Infra(str(db))
            entry = recovered.idempotency.get("checkout", "req-1")
            self.assertEqual(entry.status, COMPLETED)
            self.assertEqual(entry.result, {"order_id": 1})
            recovered.close()

    def test_duplicate_reserved_key_conflicts(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-a")

            with self.assertRaises(IdempotencyConflict):
                infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-a")

            with self.assertRaises(IdempotencyConflict):
                infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-b")
            infra.close()

    def test_completed_key_can_be_reused_with_same_fingerprint(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-a")
            infra.idempotency.complete("checkout", "req-1", result={"order_id": 1})

            entry = infra.idempotency.reserve("checkout", "req-1", fingerprint="cart-a")

            self.assertEqual(entry.status, COMPLETED)
            self.assertEqual(entry.result, {"order_id": 1})
            infra.close()

    def test_context_manager_completes_and_fails(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            with infra.idempotency("checkout", "req-ok", fingerprint="cart-a"):
                pass
            self.assertEqual(infra.idempotency.get("checkout", "req-ok").status, COMPLETED)

            with self.assertRaises(RuntimeError):
                with infra.idempotency("checkout", "req-fail", fingerprint="cart-b"):
                    raise RuntimeError("boom")
            self.assertEqual(infra.idempotency.get("checkout", "req-fail").status, FAILED)
            infra.close()

    def test_eventual_idempotency_flushes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.idempotency.reserve("checkout", "req-1", durability="eventual")
            self.assertEqual(infra.flush_status()["dirty_domains"], ["idempotency"])
            infra.flush("idempotency")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.idempotency.get("checkout", "req-1").status, RESERVED)
            recovered.close()

    def test_strict_block_rolls_back_idempotency(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.idempotency.reserve("checkout", "req-1")
                    raise RuntimeError("stop")

            self.assertIsNone(infra.idempotency.get("checkout", "req-1"))
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.idempotency.get("checkout", "req-1"))
            recovered.close()


if __name__ == "__main__":
    unittest.main()


