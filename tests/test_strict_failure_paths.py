# FROZEN
"""Failure-path guarantees for strict transactions and bounded error buffers.

Regression tests for a real data-loss bug found 2026-07-01: a failed COMMIT
left ``_strict_depth`` at 1, so every later ``strict()`` block believed it was
nested, joined a dangling transaction, and its writes were silently rolled
back at close. See docs/AUDIT_LOG.md.
"""
import hashlib
import threading
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class StrictCommitFailureTests(unittest.TestCase):
    def test_commit_failure_resets_strict_state(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            original_commit = infra._store.commit

            def failing_commit():
                raise RuntimeError("simulated COMMIT failure")

            infra._store.commit = failing_commit
            try:
                with self.assertRaises(RuntimeError):
                    with infra.strict():
                        infra.kv.set("orders", "order_1", {"amount": 49})
            finally:
                infra._store.commit = original_commit

            self.assertEqual(infra._strict_depth, 0)
            self.assertEqual(infra._strict_after_commit, [])
            # The dangling transaction must have been rolled back so the
            # connection is back in autocommit mode.
            self.assertFalse(infra._store.conn.in_transaction)
            # Memory must not show the rolled-back write.
            self.assertIsNone(infra.kv.get("orders", "order_1"))
            infra.close()

    def test_strict_write_after_commit_failure_persists(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            original_commit = infra._store.commit

            def failing_commit():
                raise RuntimeError("simulated COMMIT failure")

            infra._store.commit = failing_commit
            try:
                with self.assertRaises(RuntimeError):
                    with infra.strict():
                        infra.kv.set("orders", "lost", 1)
            finally:
                infra._store.commit = original_commit

            with infra.strict():
                infra.kv.set("orders", "kept", 2)
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.kv.get("orders", "lost"))
            self.assertEqual(recovered.kv.get("orders", "kept"), 2)
            recovered.close()

    def test_rollback_failure_still_resets_strict_state(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            original_rollback = infra._store.rollback

            def failing_rollback():
                raise RuntimeError("simulated ROLLBACK failure")

            infra._store.rollback = failing_rollback
            try:
                with self.assertRaises(RuntimeError):
                    with infra.strict():
                        infra.kv.set("orders", "order_1", 1)
                        raise ValueError("body failure")
            finally:
                infra._store.rollback = original_rollback

            self.assertEqual(infra._strict_depth, 0)
            self.assertEqual(infra._strict_after_commit, [])
            infra._store.rollback()  # clear the still-open transaction
            infra.close()

    def test_begin_failure_releases_orchestrator_lock(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            original_begin = infra._store.begin

            def failing_begin():
                raise RuntimeError("simulated BEGIN failure")

            infra._store.begin = failing_begin
            try:
                with self.assertRaises(RuntimeError):
                    with infra.strict():
                        pass  # pragma: no cover - never reached
            finally:
                infra._store.begin = original_begin

            self.assertEqual(infra._strict_depth, 0)
            done = threading.Event()

            def other_thread():
                infra.kv.set("ns", "k", 1)
                done.set()

            worker = threading.Thread(target=other_thread, daemon=True)
            worker.start()
            self.assertTrue(
                done.wait(5.0),
                "orchestrator lock leaked: another thread stayed blocked",
            )
            worker.join(timeout=5.0)
            infra.close()


class BoundedErrorBufferTests(unittest.TestCase):
    def test_worker_and_background_error_buffers_are_bounded(self):
        from pyInfra.background import ERROR_BUFFER_SIZE as bg_size
        from pyInfra.workers import ERROR_BUFFER_SIZE as wk_size

        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            for index in range(wk_size + 50):
                infra._workers._errors.append(("q", f"e{index}"))
            for index in range(bg_size + 50):
                infra._background._errors.append(("flush", f"e{index}"))
            self.assertEqual(len(infra.worker_status()["errors"]), wk_size)
            self.assertEqual(len(infra.background_status()["errors"]), bg_size)
            # Most recent errors are the ones retained.
            self.assertEqual(
                infra.worker_status()["errors"][-1], ("q", f"e{wk_size + 49}")
            )
            infra.close()

    def test_pubsub_handler_error_buffer_is_bounded(self):
        from pyInfra.domains.pubsub.api import ERROR_BUFFER_SIZE

        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            def bad_handler(event):
                raise RuntimeError("handler failure")

            infra.pub_sub.subscribe("topic", bad_handler)
            for _ in range(ERROR_BUFFER_SIZE + 25):
                infra.pub_sub.publish("topic", {"n": 1})
            self.assertEqual(len(infra.pub_sub.handler_errors()), ERROR_BUFFER_SIZE)
            infra.close()


class FlagRolloutRoundingTests(unittest.TestCase):
    def test_rollout_threshold_rounds_instead_of_truncating(self):
        """rollout=0.29 must enable buckets 0..28 (29%), not 0..27 (28%).

        int(0.29 * 100) == 28 because 0.29*100 == 28.999...; round() gives 29.
        A user hashing to bucket 28 is exactly the boundary the old code lost.
        """
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.flags.enable("checkout", rollout=0.29)

            boundary_user = None
            for index in range(10_000):
                candidate = f"user:{index}"
                digest = hashlib.md5(
                    f"checkout:{candidate}".encode(), usedforsecurity=False
                )
                if int(digest.hexdigest(), 16) % 100 == 28:
                    boundary_user = candidate
                    break
            self.assertIsNotNone(boundary_user, "no bucket-28 user in 10k candidates")
            self.assertTrue(infra.flags.is_enabled("checkout", user_id=boundary_user))
            infra.close()


if __name__ == "__main__":
    unittest.main()
