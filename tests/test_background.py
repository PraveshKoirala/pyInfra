import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import time
import unittest
from pathlib import Path

from pyInfra import Infra


class BackgroundLoopTests(unittest.TestCase):
    def test_start_and_stop_background(self):
        with temp_folder() as folder:
            infra = Infra(
                str(Path(folder) / "app.db"),
                flush_interval=0.01,
                scheduler_interval=0.01,
                maintenance_interval=0.01,
            )

            infra.start_background()
            self.assertTrue(infra.background_status()["running"])
            infra.stop_background()
            self.assertFalse(infra.background_status()["running"])
            infra.close()

    def test_constructor_can_start_background(self):
        with temp_folder() as folder:
            infra = Infra(
                str(Path(folder) / "app.db"),
                start_background=True,
                flush_interval=0.01,
                scheduler_interval=0.01,
                maintenance_interval=0.01,
            )

            self.assertTrue(infra.background_status()["running"])
            infra.close()
            self.assertFalse(infra.background_status()["running"])

    def test_background_flush_persists_eventual_kv(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db), flush_interval=0.01, scheduler_interval=1.0, maintenance_interval=1.0)
            infra.start_background()
            infra.kv.set("settings", "theme", "dark")

            deadline = time.time() + 1.0
            while infra.flush_status()["pending_writes"] and time.time() < deadline:
                time.sleep(0.01)

            infra.close()
            recovered = Infra(str(db))
            self.assertEqual(recovered.kv.get("settings", "theme"), "dark")
            recovered.close()

    def test_background_scheduler_ticks_due_schedules(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"), flush_interval=1.0, scheduler_interval=0.01, maintenance_interval=1.0)
            try:
                infra.scheduler.once("welcome", "send_welcome", {"user_id": 1}, run_at=0, queue="emails")
                infra.start_background()

                deadline = time.time() + 1.0
                while not infra.scheduler.get("welcome").paused and time.time() < deadline:
                    time.sleep(0.01)

                self.assertTrue(infra.scheduler.get("welcome").paused)
                self.assertEqual(len(infra.jobs.list(queue="emails")), 1)
            finally:
                infra.close()


if __name__ == "__main__":
    unittest.main()

