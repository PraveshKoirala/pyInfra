import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class KVTests(unittest.TestCase):
    def test_eventual_kv_is_visible_before_flush(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))

            infra.kv.set("settings", "theme", "dark")

            self.assertEqual(infra.kv.get("settings", "theme"), "dark")
            self.assertEqual(infra.flush_status()["dirty_domains"], ["kv"])
            infra.close()

    def test_eventual_kv_recovers_after_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.kv.set("settings", "theme", "dark")
            self.assertEqual(infra.flush(), 1)
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("settings", "theme"), "dark")
            recovered.close()

    def test_strict_kv_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.kv.set("billing", "plan:user_123", "pro", durability="strict")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("billing", "plan:user_123"), "pro")
            self.assertEqual(recovered.flush_status()["pending_writes"], 0)
            recovered.close()

    def test_delete_is_flushed(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.kv.set("settings", "theme", "dark")
            infra.flush()
            infra.kv.delete("settings", "theme")
            infra.flush()
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.kv.get("settings", "theme"))
            recovered.close()

    def test_ttl_expires(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.kv.set("sessions", "abc", {"user_id": 1}, ttl=0)

            self.assertIsNone(infra.kv.get("sessions", "abc"))
            infra.close()


if __name__ == "__main__":
    unittest.main()


