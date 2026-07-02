import unittest
from pathlib import Path
from uuid import uuid4

from pyInfra import Infra


def local_db(name: str) -> Path:
    folder = Path(".testdata")
    folder.mkdir(exist_ok=True)
    db = folder / f"{name}-{uuid4().hex}.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db}{suffix}")
        if path.exists():
            path.unlink()
    return db


class WorkflowTests(unittest.TestCase):
    def test_step_result_is_checkpointed_across_restart(self):
        db = local_db("workflow-checkpoint")
        infra = Infra(str(db))
        calls = []
        run = infra.workflows.start("checkout", "order:1", {"order_id": 1})

        result = run.step("charge", lambda: calls.append("charge") or {"charge_id": "ch_1"})

        self.assertEqual(result, {"charge_id": "ch_1"})
        self.assertEqual(calls, ["charge"])
        run_id = run.run.id
        infra.close()

        recovered = Infra(str(db))
        recovered_calls = []
        recovered_run = recovered.workflows.start("checkout", "order:1")
        recovered_result = recovered_run.step("charge", lambda: recovered_calls.append("charge") or {"charge_id": "ch_2"})

        self.assertEqual(recovered_run.run.id, run_id)
        self.assertEqual(recovered_result, {"charge_id": "ch_1"})
        self.assertEqual(recovered_calls, [])
        recovered.close()

    def test_sleep_until_marks_run_due_later(self):
        infra = Infra(str(local_db("workflow-sleep")))
        run = infra.workflows.start("billing", "acct:1")

        run.sleep_until(1000)

        self.assertEqual(infra.workflows.due(now=999_999), [])
        self.assertEqual(infra.workflows.due(now=1_000_000)[0].id, run.run.id)
        infra.close()

    def test_await_event_and_emit_wakes_run(self):
        infra = Infra(str(local_db("workflow-await")))
        run = infra.workflows.start("provision", "user:1")

        payload = run.await_event("email.verified:user:1")
        self.assertIsNone(payload)
        self.assertEqual(infra.workflows.get(run.run.id).status, "waiting")

        self.assertEqual(infra.workflows.emit("email.verified:user:1", {"ok": True}), 1)
        resumed = infra.workflows.start("provision", "user:1")
        self.assertEqual(resumed.await_event("email.verified:user:1"), {"ok": True})
        self.assertEqual(infra.workflows.get(run.run.id).status, "running")
        infra.close()

    def test_failed_step_is_not_reexecuted_silently(self):
        infra = Infra(str(local_db("workflow-failed-step")))
        run = infra.workflows.start("checkout", "order:2")

        with self.assertRaises(RuntimeError):
            run.step("charge", lambda: (_ for _ in ()).throw(RuntimeError("card declined")))

        with self.assertRaises(RuntimeError):
            run.step("charge", lambda: {"charge_id": "should-not-run"})
        self.assertEqual(infra.workflows.get(run.run.id).status, "failed")
        infra.close()

    def test_workflow_export_import(self):
        source_db = local_db("workflow-export")
        source = Infra(str(source_db))
        run = source.workflows.start("checkout", "order:3")
        run.step("charge", lambda: {"charge_id": "ch_3"})
        path = source_db.with_name(f"{source_db.stem}-workflows.jsonl")
        count = source.export("workflows", str(path))
        source.close()

        target = Infra(str(local_db("workflow-import")))
        self.assertGreaterEqual(count, 2)
        self.assertEqual(target.import_records("workflows", str(path)), count)
        imported = target.workflows.start("checkout", "order:3")
        self.assertEqual(imported.step("charge", lambda: {"charge_id": "bad"}), {"charge_id": "ch_3"})
        target.close()

    def test_registered_workflow_runner_checkpoints_steps(self):
        infra = Infra(str(local_db("workflow-runner")))
        calls = []

        @infra.workflows.workflow("checkout")
        def checkout(run):
            value = run.step("charge", lambda: calls.append("charge") or {"charge_id": "ch_4"})
            return {"done": value["charge_id"]}

        first = infra.workflows.run_once("checkout", "order:4")
        second = infra.workflows.run_once("checkout", "order:4")

        self.assertEqual(first.status, "completed")
        self.assertEqual(second.result, {"done": "ch_4"})
        self.assertEqual(calls, ["charge"])
        infra.close()


if __name__ == "__main__":
    unittest.main()
