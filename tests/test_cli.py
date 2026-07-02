# FROZEN
"""Tests for the operational CLI (pyinfra-rt console script)."""
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

from pyInfra import Infra
from pyInfra.cli import main


def run_cli(*argv: str) -> dict:
    """Invoke cli.main() in-process and parse its JSON stdout."""
    old_argv = sys.argv
    sys.argv = ["pyinfra-rt", *argv]
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            main()
    finally:
        sys.argv = old_argv
    return json.loads(buffer.getvalue())


class CliTests(unittest.TestCase):
    def _seed(self, folder: str) -> str:
        db = str(Path(folder) / "app.db")
        infra = Infra(db)
        infra.kv.set("ns", "k", {"v": 1})
        infra.jobs.enqueue("q", "work", {"n": 1})
        infra.flush()
        infra.close()
        return db

    def test_health(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            out = run_cli("health", db)
            self.assertIn(out["status"], {"ok", "degraded"})
            self.assertEqual(out["db_path"], db)

    def test_verify(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            out = run_cli("verify", db)
            self.assertTrue(out)  # non-empty report dict

    def test_snapshot(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            out = run_cli("snapshot", db)
            self.assertTrue(out)

    def test_backup(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            target = str(Path(folder) / "backup.db")
            out = run_cli("backup", db, target)
            self.assertEqual(out["status"], "ok")
            restored = Infra(target)
            self.assertEqual(restored.kv.get("ns", "k"), {"v": 1})
            restored.close()

    def test_export_and_import_roundtrip(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            dump = str(Path(folder) / "kv.jsonl")
            out = run_cli("export", db, "kv", dump)
            self.assertGreaterEqual(out["records"], 1)

            db2 = str(Path(folder) / "fresh.db")
            Infra(db2).close()
            out = run_cli("import", db2, "kv", dump, "--mode", "insert")
            self.assertGreaterEqual(out["records"], 1)
            imported = Infra(db2)
            self.assertEqual(imported.kv.get("ns", "k"), {"v": 1})
            imported.close()

    def test_prune(self):
        with temp_folder() as folder:
            db = self._seed(folder)
            out = run_cli("prune", db, "--older-than", "0s", "--domain", "jobs")
            self.assertIn("jobs", out)

    def test_unknown_command_exits(self):
        with self.assertRaises(SystemExit):
            run_cli("no-such-command", "x.db")


if __name__ == "__main__":
    unittest.main()
