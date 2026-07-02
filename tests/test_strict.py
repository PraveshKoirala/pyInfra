import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class StrictTests(unittest.TestCase):
    def test_strict_block_commits_kv_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with infra.strict():
                infra.kv.set("orders", "order_1", {"amount": 49})

            self.assertEqual(infra.kv.get("orders", "order_1"), {"amount": 49})
            self.assertEqual(infra.flush_status()["pending_writes"], 0)
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("orders", "order_1"), {"amount": 49})
            recovered.close()

    def test_strict_block_rolls_back_memory_and_sqlite(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.kv.set("orders", "order_1", {"amount": 49})
                    raise RuntimeError("payment failed")

            self.assertIsNone(infra.kv.get("orders", "order_1"))
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.kv.get("orders", "order_1"))
            recovered.close()

    def test_strict_block_flushes_existing_eventual_state_first(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.kv.set("settings", "theme", "dark")

            with infra.strict():
                infra.kv.set("orders", "order_1", "created")

            self.assertEqual(infra.flush_status()["pending_writes"], 0)
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("settings", "theme"), "dark")
            self.assertEqual(recovered.kv.get("orders", "order_1"), "created")
            recovered.close()

    def test_nested_strict_reuses_outer_transaction(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with infra.strict():
                infra.kv.set("orders", "outer", 1)
                with infra.strict():
                    infra.kv.set("orders", "inner", 2)

            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("orders", "outer"), 1)
            self.assertEqual(recovered.kv.get("orders", "inner"), 2)
            recovered.close()

    def test_nested_strict_rolls_back_with_outer_transaction(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.kv.set("orders", "outer", 1)
                    with infra.strict():
                        infra.kv.set("orders", "inner", 2)
                    raise RuntimeError("stop")

            self.assertIsNone(infra.kv.get("orders", "outer"))
            self.assertIsNone(infra.kv.get("orders", "inner"))
            infra.close()


if __name__ == "__main__":
    unittest.main()


