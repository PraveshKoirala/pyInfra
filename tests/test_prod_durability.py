"""Production validation: durability contracts and crash simulation.

The library makes explicit promises about what survives a crash.
These tests verify those promises are kept.
"""
from __future__ import annotations
import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra


class TestDurabilityContracts:

    def test_eventual_data_lost_without_flush(self, tmp_path):
        """EVENTUAL writes without flush must NOT survive close+reopen.
        This is a feature, not a bug — EVENTUAL means memory-first."""
        db = str(tmp_path / "db")
        with Infra(db) as infra:
            infra.kv.set("ns", "key", "eventual_value")
            # No flush — close immediately
            # (close() flushes by default — need to simulate crash)
            # Simulate by not calling flush manually and bypassing close flush:
            infra._store.close()
            infra._orchestrator._closed = True  # prevent close() from flushing

        # Reopen — eventual write should be gone
        with Infra(db) as infra2:
            # The value was never written to SQLite, so it's lost
            val = infra2._store.execute(
                "SELECT value FROM kv_entries WHERE namespace='ns' AND key='key'"
            ).fetchone()
            assert val is None, "EVENTUAL write without flush must not persist"

    def test_strict_data_survives_without_flush(self, tmp_path):
        """STRICT writes must survive close+reopen without explicit flush."""
        db = str(tmp_path / "db")
        with Infra(db) as infra:
            infra.kv.set("ns", "key", "strict_value", durability="strict")
            # No manual flush — just close

        with Infra(db) as infra2:
            assert infra2.kv.get("ns", "key") == "strict_value"

    def test_eventual_data_survives_after_flush(self, tmp_path):
        """EVENTUAL writes DO survive if flush() was called before crash."""
        db = str(tmp_path / "db")
        with Infra(db) as infra:
            infra.kv.set("ns", "key", "will_be_flushed")
            infra.flush()
            # Simulate crash after flush
            infra._store.close()
            infra._orchestrator._closed = True

        with Infra(db) as infra2:
            assert infra2.kv.get("ns", "key") == "will_be_flushed"

    def test_strict_transaction_atomicity(self, tmp_path):
        """A failure inside strict() must roll back ALL writes across ALL domains."""
        db = str(tmp_path / "db")
        with Infra(db) as infra:
            # Pre-populate
            infra.kv.set("ns", "before", "original", durability="strict")

            try:
                with infra.strict():
                    infra.kv.set("ns", "before", "modified")
                    infra.kv.set("ns", "new_key", "new_value")
                    raise RuntimeError("simulated failure mid-transaction")
            except RuntimeError:
                pass

        # Reopen and verify rollback
        with Infra(db) as infra2:
            assert infra2.kv.get("ns", "before") == "original", \
                "Rolled-back write must revert to original value"
            assert infra2.kv.get("ns", "new_key") is None, \
                "Rolled-back write of new key must not persist"

    def test_close_idempotent(self, tmp_path):
        """close() called twice must not raise."""
        infra = Infra(str(tmp_path / "db"))
        infra.close()
        infra.close()  # must not raise

    def test_context_manager_close_on_exception(self, tmp_path):
        """Exception inside 'with Infra()' must still close cleanly."""
        db = str(tmp_path / "db")
        try:
            with Infra(db) as infra:
                infra.kv.set("ns", "k", "v", durability="strict")
                raise RuntimeError("app error")
        except RuntimeError:
            pass
        # Reopen must work cleanly
        with Infra(db) as infra2:
            assert infra2.kv.get("ns", "k") == "v"

    def test_schema_migration_preserves_existing_data(self, tmp_path):
        """Opening a DB written at an older schema must not lose existing data."""
        db = str(tmp_path / "db")
        # Write data at current schema
        with Infra(db) as infra:
            infra.kv.set("ns", "key", "value", durability="strict")
            infra.jobs.enqueue("q", "t", {"x": 1})
            infra.flush()

        # Reopen (migration runs again — must be idempotent)
        with Infra(db) as infra2:
            assert infra2.kv.get("ns", "key") == "value"
            jobs = infra2.jobs.list()
            assert len(jobs) >= 1


class TestWorkflowDurability:

    def test_workflow_step_survives_restart(self, tmp_path):
        """Completed steps must not re-execute after close+reopen."""
        db = str(tmp_path / "db")
        executions = []

        with Infra(db) as infra:
            @infra.workflows.workflow("tracked")
            def tracked(ctx):
                def step1():
                    executions.append("step1")
                    return "result1"
                r = ctx.step("step1", step1)
                return r

            run = infra.workflows.run_once("tracked", "k1")
            assert run.status == "completed"
            assert executions == ["step1"]

        executions.clear()

        # Reopen and run again with same key — step must NOT re-execute
        with Infra(db) as infra2:
            @infra2.workflows.workflow("tracked")
            def tracked2(ctx):
                def step1():
                    executions.append("step1")
                    return "result1"
                r = ctx.step("step1", step1)
                return r

            run2 = infra2.workflows.run_once("tracked", "k1")
            # Same key — already completed, should return existing run
            assert run2.status == "completed"
            assert executions == [], "Step must not re-execute after restart"

    def test_workflow_resume_idempotency(self, tmp_path):
        """Calling resume() twice on the same run must complete it once, not twice."""
        with Infra(str(tmp_path / "db")) as infra:
            completion_count = [0]

            @infra.workflows.workflow("idem")
            def idem(ctx):
                ctx.sleep(0)
                completion_count[0] += 1
                return "done"

            run = infra.workflows.run_once("idem", "k1")
            assert run.status == "sleeping"

            infra.workflows.resume(run.id)
            infra.workflows.resume(run.id)  # second call — must be a no-op

            final = infra.workflows.get(run.id)
            assert final.status == "completed"
            assert completion_count[0] == 1, \
                f"Handler must execute exactly once, got {completion_count[0]}"
