import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class SchedulerTests(unittest.TestCase):
    def test_once_schedule_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.scheduler.once("welcome", "send_welcome", {"user_id": 1}, run_at=1000, queue="emails")
            infra.close()

            recovered = Infra(str(db))
            schedule = recovered.scheduler.get("welcome")
            self.assertIsNotNone(schedule)
            self.assertEqual(schedule.job_type, "send_welcome")
            self.assertEqual(schedule.payload, {"user_id": 1})
            recovered.close()

    def test_once_tick_enqueues_job_and_pauses_schedule(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.scheduler.once("welcome", "send_welcome", {"user_id": 1}, run_at=1000, queue="emails")

            due_at = infra.scheduler.get("welcome").next_run_at
            count = infra.scheduler.tick(now=due_at)

            self.assertEqual(count, 1)
            self.assertEqual(infra.jobs.queue_depth("emails"), 1)
            schedule = infra.scheduler.get("welcome")
            self.assertTrue(schedule.paused)
            self.assertIsNone(schedule.next_run_at)
            infra.close()

    def test_every_tick_enqueues_and_advances_next_run(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.scheduler.every("sync", "5s", "sync_customers", queue="sync")
            schedule = infra.scheduler.get("sync")

            count = infra.scheduler.tick(now=schedule.next_run_at)

            self.assertEqual(count, 1)
            self.assertEqual(infra.jobs.queue_depth("sync"), 1)
            updated = infra.scheduler.get("sync")
            self.assertEqual(updated.next_run_at, schedule.next_run_at + 5000)
            self.assertFalse(updated.paused)
            infra.close()

    def test_tick_does_not_duplicate_same_scheduled_fire(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.scheduler.every("sync", "5s", "sync_customers", queue="sync")
            first_due = infra.scheduler.get("sync").next_run_at

            self.assertEqual(infra.scheduler.tick(now=first_due), 1)
            self.assertEqual(infra.scheduler.tick(now=first_due), 0)
            self.assertEqual(infra.jobs.queue_depth("sync"), 1)
            infra.close()

    def test_pause_resume_and_delete(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.scheduler.once("welcome", "send_welcome", run_at=1000, queue="emails")

            due_at = infra.scheduler.get("welcome").next_run_at
            infra.scheduler.pause("welcome")
            self.assertEqual(infra.scheduler.tick(now=due_at), 0)

            infra.scheduler.resume("welcome")
            self.assertEqual(infra.scheduler.tick(now=due_at), 1)

            infra.scheduler.every("cleanup", "1m", "cleanup", queue="ops")
            infra.scheduler.delete("cleanup")
            self.assertIsNone(infra.scheduler.get("cleanup"))
            infra.close()

    def test_eventual_schedule_flushes(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.scheduler.once("welcome", "send_welcome", run_at=1000, durability="eventual")

            self.assertEqual(infra.flush_status()["dirty_domains"], ["scheduler"])
            infra.flush("scheduler")
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNotNone(recovered.scheduler.get("welcome"))
            recovered.close()

    def test_strict_block_rolls_back_schedule(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.scheduler.once("welcome", "send_welcome", run_at=1000)
                    raise RuntimeError("stop")

            self.assertIsNone(infra.scheduler.get("welcome"))
            infra.close()

            recovered = Infra(str(db))
            self.assertIsNone(recovered.scheduler.get("welcome"))
            recovered.close()

    def test_health_counts_schedules(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.scheduler.every("sync", "1m", "sync_customers")

            self.assertEqual(infra.health()["schedules"], 1)
            infra.close()


if __name__ == "__main__":
    unittest.main()



