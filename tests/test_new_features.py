"""Tests for the 7 new features added in the 88/100 upgrade."""

from __future__ import annotations

import asyncio
import time

import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import AsyncInfra, Infra
from pyInfra.cron import next_cron_ms, validate_cron


# ---------------------------------------------------------------------------
# 1. Cron expression parser
# ---------------------------------------------------------------------------

class TestCronParser:
    def test_validate_valid(self):
        validate_cron("* * * * *")
        validate_cron("0 9 * * 1-5")
        validate_cron("*/15 * * * *")
        validate_cron("0 0 1,15 * *")

    def test_validate_invalid_field_count(self):
        with pytest.raises(ValueError):
            validate_cron("* * * *")

    def test_validate_out_of_range(self):
        with pytest.raises(ValueError):
            validate_cron("60 * * * *")  # minute > 59

    def test_next_fire_every_minute(self):
        # "* * * * *" should fire every 60 000 ms
        now = 1_700_000_000_000  # arbitrary epoch ms, aligned to minute boundary
        n = next_cron_ms("* * * * *", now)
        assert 0 < n - now <= 60_000

    def test_next_fire_specific_minute(self):
        # fire at minute=0 of every hour
        import datetime
        ref = int(datetime.datetime(2025, 1, 1, 12, 0, 30, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        n = next_cron_ms("0 * * * *", ref)  # next :00 is at 13:00
        dt = datetime.datetime.fromtimestamp(n / 1000, tz=datetime.timezone.utc)
        assert dt.minute == 0
        assert dt.hour == 13

    def test_next_fire_advances_by_more_than_minute_when_needed(self):
        import datetime
        # Fire only on 1st of each month at 00:00; if today is Jan 2, next fire is Feb 1
        ref = int(datetime.datetime(2025, 1, 2, 0, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        n = next_cron_ms("0 0 1 * *", ref)
        dt = datetime.datetime.fromtimestamp(n / 1000, tz=datetime.timezone.utc)
        assert dt.day == 1
        assert dt.month == 2


# ---------------------------------------------------------------------------
# 2. Cron scheduling via scheduler.cron()
# ---------------------------------------------------------------------------

class TestCronSchedule:
    def test_create_cron_schedule(self, tmp_path):
        with Infra(str(tmp_path / "cron.db")) as infra:
            infra.scheduler.cron("nightly", "0 0 * * *", "send_report")
            schedules = infra.scheduler.list()
            names = [s.name for s in schedules]
            assert "nightly" in names

    def test_cron_schedule_has_cron_expr(self, tmp_path):
        with Infra(str(tmp_path / "cron.db")) as infra:
            infra.scheduler.cron("weekly", "0 9 * * 1", "weekly_digest")
            s = next(s for s in infra.scheduler.list() if s.name == "weekly")
            assert s.cron_expr == "0 9 * * 1"

    def test_cron_invalid_expr_raises(self, tmp_path):
        with Infra(str(tmp_path / "cron.db")) as infra:
            with pytest.raises(ValueError):
                infra.scheduler.cron("bad", "not a cron", "job")


# ---------------------------------------------------------------------------
# 3. Sliding-window rate limiting
# ---------------------------------------------------------------------------

class TestSlidingRateLimit:
    def test_allows_under_limit(self, tmp_path):
        with Infra(str(tmp_path / "rl.db")) as infra:
            for _ in range(5):
                ok = infra.rate_limits.check_sliding("ns", "key", limit=10, window=60_000)
                assert ok is True

    def test_blocks_over_limit(self, tmp_path):
        with Infra(str(tmp_path / "rl.db")) as infra:
            for _ in range(10):
                infra.rate_limits.check_sliding("ns", "key", limit=10, window=60_000)
            ok = infra.rate_limits.check_sliding("ns", "key", limit=10, window=60_000)
            assert ok is False

    def test_different_keys_independent(self, tmp_path):
        with Infra(str(tmp_path / "rl.db")) as infra:
            for _ in range(10):
                infra.rate_limits.check_sliding("ns", "a", limit=10, window=60_000)
            ok = infra.rate_limits.check_sliding("ns", "b", limit=10, window=60_000)
            assert ok is True


# ---------------------------------------------------------------------------
# 4. Workflow auto-tick / resume
# ---------------------------------------------------------------------------

class TestWorkflowResume:
    def test_resume_completes_workflow(self, tmp_path):
        with Infra(str(tmp_path / "wf.db")) as infra:
            @infra.workflows.workflow("greet")
            def greet(ctx):
                ctx.sleep(0)  # 0 seconds — already due
                return "done"

            # run_once drives first execution; hits sleep → SLEEPING
            run = infra.workflows.run_once("greet", "k1", input="hello")
            assert run.status == "sleeping"
            # resume: re-executes handler, sleep checkpoint already past → completes
            infra.workflows.resume(run.id)
            completed = infra.workflows.get(run.id)
            assert completed.status == "completed"
            assert completed.result == "done"

    def test_due_returns_sleeping_runs(self, tmp_path):
        with Infra(str(tmp_path / "wf.db")) as infra:
            @infra.workflows.workflow("noop")
            def noop(ctx):
                ctx.sleep(0)
                return "ok"

            run = infra.workflows.run_once("noop", "k2", input=None)
            assert run.status == "sleeping"
            due = infra.workflows.due()
            ids = [r.id for r in due]
            assert run.id in ids


# ---------------------------------------------------------------------------
# 5. Async wrapper (AsyncInfra)
# ---------------------------------------------------------------------------

class TestAsyncInfra:
    def test_async_kv_roundtrip(self, tmp_path):
        async def run():
            async with AsyncInfra(str(tmp_path / "async.db")) as infra:
                await infra.kv.set("ns", "k", "hello")
                v = await infra.kv.get("ns", "k")
                assert v == "hello"

        asyncio.run(run())

    def test_async_flush(self, tmp_path):
        async def run():
            async with AsyncInfra(str(tmp_path / "async.db")) as infra:
                await infra.kv.set("ns", "dirty", 42)
                flushed = await infra.flush()
                assert isinstance(flushed, int)

        asyncio.run(run())

    def test_sync_property(self, tmp_path):
        async def run():
            async with AsyncInfra(str(tmp_path / "async.db")) as infra:
                assert isinstance(infra.sync, Infra)

        asyncio.run(run())

    def test_async_jobs(self, tmp_path):
        async def run():
            results = []
            async with AsyncInfra(str(tmp_path / "async.db")) as infra:
                @infra.sync.jobs.worker("test_queue", "default_type")
                def handle(job):
                    results.append(job.payload)

                await infra.jobs.enqueue("test_queue", "default_type", {"x": 1})
                infra.sync.jobs.run_pending(queue="test_queue")
                assert results == [{"x": 1}]

        asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Prometheus metrics server
# ---------------------------------------------------------------------------

class TestMetricsServer:
    def test_start_stop(self, tmp_path):
        import urllib.request
        with Infra(str(tmp_path / "metrics.db")) as infra:
            infra.start_metrics_server(port=19876)
            try:
                time.sleep(0.1)
                assert infra.metrics_server_status()["running"] is True
                resp = urllib.request.urlopen("http://127.0.0.1:19876/metrics", timeout=3)
                body = resp.read().decode()
                assert "pyinfra_" in body
                assert resp.status == 200
            finally:
                infra.stop_metrics_server()
            assert infra.metrics_server_status()["running"] is False

    def test_404_on_other_paths(self, tmp_path):
        import urllib.error
        import urllib.request
        with Infra(str(tmp_path / "metrics2.db")) as infra:
            infra.start_metrics_server(port=19877)
            try:
                time.sleep(0.1)
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen("http://127.0.0.1:19877/other", timeout=3)
                assert exc_info.value.code == 404
            finally:
                infra.stop_metrics_server()


# ---------------------------------------------------------------------------
# 7. Multiprocess-safe KV reads
# ---------------------------------------------------------------------------

class TestMultiprocessKV:
    def test_multiprocess_reads_from_sqlite(self, tmp_path):
        db = str(tmp_path / "mp.db")
        # Write in process A (strict durability so it's in SQLite)
        with Infra(db) as a:
            a.kv.set("ns", "shared", "value_from_a", durability="strict")

        # Read in process B with multiprocess=True — must go to SQLite
        with Infra(db, multiprocess=True) as b:
            v = b.kv.get("ns", "shared")
            assert v == "value_from_a"

    def test_multiprocess_flag_stored_in_config(self, tmp_path):
        with Infra(str(tmp_path / "mp2.db"), multiprocess=True) as infra:
            assert infra.config.multiprocess is True
