import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra


class LocksTests(unittest.TestCase):
    def test_acquire_release_and_reacquire(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            lease = infra.locks.acquire("daily-billing")

            self.assertIsNotNone(lease)
            self.assertIsNone(infra.locks.acquire("daily-billing"))
            self.assertFalse(infra.locks.release("daily-billing", "wrong-token"))
            self.assertTrue(infra.locks.release("daily-billing", lease.token))
            self.assertIsNotNone(infra.locks.acquire("daily-billing"))
            infra.close()

    def test_context_manager_releases(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            with infra.locks.lock("daily-billing") as lease:
                self.assertEqual(lease.name, "daily-billing")
                self.assertEqual(len(infra.locks.list()), 1)

            self.assertEqual(infra.locks.list(), [])
            infra.close()

    def test_ttl_expiration_and_renew(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            lease = infra.locks.acquire("short", ttl=0.001)
            time.sleep(0.01)
            self.assertIsNotNone(infra.locks.acquire("short"))

            lease = infra.locks.acquire("renewable")
            renewed = infra.locks.renew("renewable", lease.token, ttl=30)
            self.assertIsNotNone(renewed.expires_at)
            infra.close()

    def test_health_counts_locks(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.locks.acquire("daily-billing")

            self.assertEqual(infra.health()["locks"], 1)
            infra.close()


class RateLimitsTests(unittest.TestCase):
    def test_fixed_window_limit(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            self.assertTrue(infra.rate_limits.check("api", "user:1", limit=2, window="1m", now=0))
            self.assertTrue(infra.rate_limits.check("api", "user:1", limit=2, window="1m", now=1))
            self.assertFalse(infra.rate_limits.check("api", "user:1", limit=2, window="1m", now=2))
            self.assertTrue(infra.rate_limits.check("api", "user:1", limit=2, window="1m", now=60_000))
            infra.close()

    def test_eventual_rate_limit_flushes_and_recovers(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.rate_limits.check("api", "user:1", limit=10, window="1m", now=0)
            self.assertEqual(infra.flush_status()["dirty_domains"], ["rate_limits"])
            infra.flush("rate_limits")
            infra.close()

            recovered = Infra(str(db))
            window = recovered.rate_limits.get("api", "user:1", window="1m", now=0)
            self.assertIsNotNone(window)
            self.assertEqual(window.count, 1)
            recovered.close()

    def test_strict_rate_limit_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.rate_limits.check("api", "user:1", limit=10, window="1m", now=0, durability="strict")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.rate_limits.get("api", "user:1", window="1m", now=0).count, 1)
            recovered.close()

    def test_strict_block_rolls_back_rate_limit(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.rate_limits.check("api", "user:1", limit=10, window="1m", now=0, durability="strict")
                    raise RuntimeError("stop")

            self.assertIsNone(infra.rate_limits.get("api", "user:1", window="1m", now=0))
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.rate_limits.get("api", "user:1", window="1m", now=0))
            recovered.close()


if __name__ == "__main__":
    unittest.main()


