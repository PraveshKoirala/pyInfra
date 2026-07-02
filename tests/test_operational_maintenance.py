import json
import unittest
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

from pyInfra import Infra
from pyInfra.errors import BackpressureError


def local_db(name: str) -> Path:
    folder = Path(".testdata")
    folder.mkdir(exist_ok=True)
    db = folder / f"{name}-{uuid4().hex}.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db}{suffix}")
        if path.exists():
            path.unlink()
    return db


class OperationalMaintenanceTests(unittest.TestCase):
    def test_backpressure_limits_queue_depth_and_payload_size(self):
        db = local_db("backpressure")
        infra = Infra(str(db), max_queue_depth=1, max_payload_bytes=16)
        infra.jobs.enqueue("emails", "send", {"ok": 1})

        with self.assertRaises(BackpressureError):
            infra.jobs.enqueue("emails", "send", {"ok": 2})

        with self.assertRaises(BackpressureError):
            infra.kv.set("settings", "large", {"value": "x" * 100})

        infra.close()

    def test_backpressure_limits_dirty_writes(self):
        db = local_db("dirty-limit")
        infra = Infra(str(db), max_dirty_writes=1)
        infra.kv.set("settings", "a", 1)

        with self.assertRaises(BackpressureError):
            infra.kv.set("settings", "b", 2)

        infra.close()

    def test_outbox_claim_skips_future_items(self):
        db = local_db("outbox-heap")
        infra = Infra(str(db))
        future = infra.outbox.enqueue("future", {"n": 1}, run_at=9999999999999)
        due = infra.outbox.enqueue("due", {"n": 2}, run_at=0)

        claimed = infra.outbox.claim("worker-1", now=1)

        self.assertEqual(claimed.id, due)
        self.assertEqual(infra.outbox.get(future).status, "pending")
        infra.close()

    def test_admin_snapshot_reports_operational_state(self):
        db = local_db("snapshot")
        infra = Infra(str(db))
        infra.jobs.enqueue("emails", "send")
        infra.outbox.enqueue("webhook", {"order_id": 1})
        infra.scheduler.once("soon", "noop", run_at=0)

        snapshot = infra.admin.snapshot()

        self.assertEqual(snapshot["jobs"]["queues"]["emails"]["depth"], 1)
        self.assertEqual(snapshot["outbox"]["pending"], 1)
        self.assertEqual(snapshot["scheduler"]["due"], 1)
        self.assertIn("health", snapshot)
        infra.close()

    def test_scheduler_misfire_policies(self):
        db = local_db("misfire")
        infra = Infra(str(db))
        infra.scheduler.every("skip", "10s", "noop", queue="skip", misfire_policy="skip")
        infra.scheduler.every("once", "10s", "noop", queue="once", misfire_policy="catch_up_once")
        infra.scheduler.every("all", "10s", "noop", queue="all", misfire_policy="catch_up_all")
        infra.scheduler._schedules["skip"] = infra.scheduler.get("skip").with_changes(next_run_at=0)
        infra.scheduler._schedules["once"] = infra.scheduler.get("once").with_changes(next_run_at=0)
        infra.scheduler._schedules["all"] = infra.scheduler.get("all").with_changes(next_run_at=0)

        enqueued = infra.scheduler.tick(now=30_000)

        self.assertEqual(enqueued, 5)
        self.assertEqual(infra.jobs.queue_depth("skip"), 0)
        self.assertEqual(infra.jobs.queue_depth("once"), 1)
        self.assertEqual(infra.jobs.queue_depth("all"), 4)
        infra.close()

    def test_export_writes_jsonl_records(self):
        db = local_db("export")
        infra = Infra(str(db))
        job_id = infra.jobs.enqueue("emails", "send", {"user_id": 1})
        infra.event_log.append("orders", "Created", {"order_id": 1}, durability="strict")
        jobs_path = db.with_name(f"{db.stem}-jobs.jsonl")
        events_path = db.with_name(f"{db.stem}-events.jsonl")

        self.assertEqual(infra.export("jobs", str(jobs_path)), 1)
        self.assertEqual(infra.export("event_log", str(events_path)), 1)

        job_record = json.loads(jobs_path.read_text(encoding="utf-8").splitlines()[0])
        event_record = json.loads(events_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(job_record["id"], job_id)
        self.assertEqual(event_record["event_type"], "Created")
        infra.close()

    def test_manual_job_retry_requeues_dead_job(self):
        infra = Infra(str(local_db("retry")))
        job_id = infra.jobs.enqueue("emails", "send", max_attempts=1)
        claimed = infra.jobs.claim("emails", worker_id="worker-1")
        infra.jobs.fail(claimed.id, "boom", retry=True)

        self.assertEqual(infra.health()["status"], "degraded")

        infra.jobs.retry(job_id, run_at=0)
        retried = infra.jobs.claim("emails", worker_id="worker-2", now=1)

        self.assertEqual(retried.id, job_id)
        self.assertEqual(retried.status, "claimed")
        infra.close()

    def test_prune_removes_old_terminal_and_append_only_records(self):
        db = local_db("prune")
        infra = Infra(str(db))
        job_id = infra.jobs.enqueue("emails", "send")
        infra.jobs.claim("emails", worker_id="worker-1")
        infra.jobs.ack(job_id)
        infra.event_log.append("orders", "Created", durability="strict")
        infra.audit.record("order.created")
        infra.metrics.incr("orders.created")
        infra.flush()

        result = infra.prune(older_than="0s")

        self.assertGreaterEqual(result["jobs"], 1)
        self.assertGreaterEqual(result["event_log"], 1)
        self.assertGreaterEqual(result["audit"], 1)
        self.assertGreaterEqual(result["metrics"], 1)
        infra.close()

        recovered = Infra(str(db))
        self.assertIsNone(recovered.jobs.get(job_id))
        self.assertEqual(recovered.event_log.read("orders"), [])
        self.assertEqual(recovered.audit.list(), [])
        self.assertEqual(recovered.metrics.get("orders.created"), [])
        recovered.close()

    def test_backup_checkpoint_and_vacuum(self):
        db = local_db("backup")
        backup = db.with_name(f"{db.stem}-backup.db")
        infra = Infra(str(db))
        infra.kv.set("settings", "theme", "dark")

        infra.backup(str(backup))
        checkpoint = infra.checkpoint_wal()
        infra.vacuum()

        self.assertTrue(backup.exists())
        self.assertIn("storage", checkpoint)
        infra.close()

        recovered = Infra(str(backup))
        self.assertEqual(recovered.kv.get("settings", "theme"), "dark")
        recovered.close()

    def test_import_records_restores_exported_jobs(self):
        source_db = local_db("import-source")
        source = Infra(str(source_db))
        job_id = source.jobs.enqueue("emails", "send", {"user_id": 1})
        path = source_db.with_name(f"{source_db.stem}-jobs.jsonl")
        source.export("jobs", str(path))
        source.close()

        target = Infra(str(local_db("import-target")))
        self.assertEqual(target.import_records("jobs", str(path)), 1)

        self.assertEqual(target.jobs.get(job_id).payload, {"user_id": 1})
        target.close()

    def test_configured_retention_runs_during_recover(self):
        infra = Infra(str(local_db("retention")), job_retention="0s")
        job_id = infra.jobs.enqueue("emails", "send")
        infra.jobs.claim("emails", worker_id="worker-1")
        infra.jobs.ack(job_id)

        result = infra.recover()

        self.assertGreaterEqual(result["pruned"]["jobs"], 1)
        self.assertIsNone(infra.jobs.get(job_id))
        infra.close()

    def test_outbox_worker_loop_runs_registered_handlers(self):
        infra = Infra(str(local_db("outbox-worker")))
        seen = []

        @infra.outbox.worker("webhook")
        def handle(item):
            seen.append(item.payload["order_id"])

        item_id = infra.outbox.enqueue("webhook", {"order_id": 1})

        self.assertEqual(infra.outbox.run_pending(), 1)
        self.assertEqual(seen, [1])
        self.assertEqual(infra.outbox.get(item_id).status, "succeeded")
        infra.close()

    def test_admin_http_server_exposes_health_and_snapshot(self):
        infra = Infra(str(local_db("admin-http")))
        infra.jobs.enqueue("emails", "send")
        infra.start_admin_server(port=0)
        status = infra.admin_server_status()
        base = f"http://{status['host']}:{status['port']}"

        health = json.loads(urlopen(f"{base}/health", timeout=2).read().decode("utf-8"))
        snapshot = json.loads(urlopen(f"{base}/snapshot", timeout=2).read().decode("utf-8"))
        exports = json.loads(urlopen(f"{base}/exports", timeout=2).read().decode("utf-8"))

        self.assertEqual(health["status"], "ok")
        self.assertEqual(snapshot["jobs"]["queues"]["emails"]["depth"], 1)
        self.assertIn("jobs", exports["domains"])
        html = urlopen(f"{base}/", timeout=2).read().decode("utf-8")
        self.assertIn("pyInfra Admin", html)
        infra.close()


if __name__ == "__main__":
    unittest.main()
