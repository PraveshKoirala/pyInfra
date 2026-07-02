# FROZEN
"""Configurable PRAGMA synchronous + schema-version open guard."""
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import sqlite3
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.errors import ConfigurationError, PersistenceError

# PRAGMA synchronous integer readback values per SQLite docs.
_SYNC_LEVELS = {"NORMAL": 1, "FULL": 2, "EXTRA": 3}


class SynchronousConfigTests(unittest.TestCase):
    def _pragma(self, infra: Infra) -> int:
        return int(infra._store.execute("PRAGMA synchronous").fetchone()[0])

    def test_default_is_normal(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            self.assertEqual(self._pragma(infra), _SYNC_LEVELS["NORMAL"])
            self.assertEqual(infra.config.synchronous, "NORMAL")
            infra.close()

    def test_full_and_extra_apply(self):
        with temp_folder() as folder:
            for level in ("FULL", "EXTRA"):
                infra = Infra(str(Path(folder) / f"{level}.db"), synchronous=level)
                self.assertEqual(self._pragma(infra), _SYNC_LEVELS[level])
                infra.close()

    def test_lowercase_accepted(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"), synchronous="full")
            self.assertEqual(self._pragma(infra), _SYNC_LEVELS["FULL"])
            infra.close()

    def test_off_and_garbage_rejected(self):
        with temp_folder() as folder:
            for bad in ("OFF", "0", "fastest", ""):
                with self.assertRaises(ConfigurationError):
                    Infra(str(Path(folder) / "bad.db"), synchronous=bad)

    def test_full_strict_write_roundtrip(self):
        with temp_folder() as folder:
            db = str(Path(folder) / "app.db")
            infra = Infra(db, synchronous="FULL")
            with infra.strict():
                infra.kv.set("ns", "k", {"v": 1})
            infra.close()
            recovered = Infra(db, synchronous="FULL")
            self.assertEqual(recovered.kv.get("ns", "k"), {"v": 1})
            recovered.close()


class SchemaVersionGuardTests(unittest.TestCase):
    def test_refuses_newer_schema(self):
        with temp_folder() as folder:
            db = str(Path(folder) / "app.db")
            infra = Infra(db)
            infra.close()

            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE pyinfra_meta SET value='99' WHERE key='schema_version'"
            )
            conn.commit()
            conn.close()

            with self.assertRaises(PersistenceError) as ctx:
                Infra(db)
            self.assertIn("v99", str(ctx.exception))

    def test_reopens_same_and_older_versions(self):
        with temp_folder() as folder:
            db = str(Path(folder) / "app.db")
            infra = Infra(db)
            infra.kv.set("ns", "k", 1, durability="strict")
            infra.close()

            # Same version reopens fine.
            reopened = Infra(db)
            self.assertEqual(reopened.kv.get("ns", "k"), 1)
            reopened.close()

            # An older version (or missing marker) must migrate forward, not refuse.
            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE pyinfra_meta SET value='1' WHERE key='schema_version'"
            )
            conn.commit()
            conn.close()
            upgraded = Infra(db)
            self.assertEqual(upgraded.kv.get("ns", "k"), 1)
            upgraded.close()


if __name__ == "__main__":
    unittest.main()
