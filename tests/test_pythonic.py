# FROZEN
"""Adversarial tests for the Pythonic sugar layer (spec: docs/specs/pythonic_api.md).

Author tests first; expected values derived from real underlying domain behavior.
Do not weaken these to make implementation pass.
"""
from __future__ import annotations

import threading

import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra
from pyInfra.errors import CircuitOpenError, RateLimitExceeded


# ---------------------------------------------------------------------------
# 1. kv
# ---------------------------------------------------------------------------
class TestKV:
    def test_get_set_del_contains_len_iter(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            ns = infra.kv["users"]
            ns["a"] = 1
            ns["b"] = 2
            assert ns["a"] == 1
            assert "a" in ns
            assert "z" not in ns
            assert len(ns) == 2
            assert set(iter(ns)) == {"a", "b"}
            del ns["a"]
            assert "a" not in ns
            assert len(ns) == 1

    def test_keyerror_on_missing_get_and_del(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            ns = infra.kv["users"]
            with pytest.raises(KeyError):
                _ = ns["nope"]
            with pytest.raises(KeyError):
                del ns["nope"]

    def test_dict_roundtrip_and_get_default(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            ns = infra.kv["cfg"]
            ns["x"] = 10
            ns["y"] = 20
            assert dict(ns) == {"x": 10, "y": 20}
            assert ns.get("x") == 10
            assert ns.get("missing", "d") == "d"

    def test_bracket_set_agrees_with_method_get(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.kv["ns"]["k"] = "v"
            assert infra.kv.get("ns", "k") == "v"

    def test_bracket_write_persists_after_flush(self, tmp_path):
        path = str(tmp_path / "a.db")
        with Infra(path) as infra:
            infra.kv["ns"]["k"] = "persisted"
            infra.flush()
        with Infra(path) as infra2:
            assert infra2.kv["ns"]["k"] == "persisted"


# ---------------------------------------------------------------------------
# 2. appconfig
# ---------------------------------------------------------------------------
class TestAppConfig:
    def test_missing_raises_keyerror(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with pytest.raises(KeyError):
                _ = infra.appconfig["nope"]

    def test_set_get_del_contains(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.appconfig["timeout"] = 30
            assert infra.appconfig["timeout"] == 30
            assert "timeout" in infra.appconfig
            assert infra.appconfig.get("missing", 99) == 99
            del infra.appconfig["timeout"]
            assert "timeout" not in infra.appconfig

    def test_dict_masks_secrets(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.appconfig["plain"] = "visible"
            infra.appconfig.set("api_key", "supersecret", secret=True)
            snap = dict(infra.appconfig)
            assert snap["plain"] == "visible"
            assert snap["api_key"] == "***"

    def test_bracket_write_strict_survives_reopen_without_manual_flush(self, tmp_path):
        path = str(tmp_path / "a.db")
        with Infra(path) as infra:
            infra.appconfig["k"] = "strictval"
            # no manual flush
        with Infra(path) as infra2:
            assert infra2.appconfig["k"] == "strictval"


# ---------------------------------------------------------------------------
# 3. cache
# ---------------------------------------------------------------------------
class TestCache:
    def test_nested_get_set_del(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.cache["ns"]["k"] = "v"
            assert infra.cache["ns"]["k"] == "v"
            del infra.cache["ns"]["k"]
            assert infra.cache["ns"]["k"] is None

    def test_miss_returns_none_no_keyerror(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            assert infra.cache["ns"]["absent"] is None

    def test_ttl_still_via_method(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.cache.set("ns", "k", "v", ttl=0.001)
            import time
            time.sleep(0.01)
            assert infra.cache.get("ns", "k") is None


# ---------------------------------------------------------------------------
# 4. flags
# ---------------------------------------------------------------------------
class TestFlags:
    def test_set_bool_and_truthiness(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.flags["beta"] = True
            assert bool(infra.flags["beta"]) is True
            assert infra.flags["beta"]
            infra.flags["beta"] = False
            assert bool(infra.flags["beta"]) is False

    def test_set_float_rollout_and_for_user(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.flags["beta"] = 0.5
            view = infra.flags["beta"]
            # for_user mirrors is_enabled(name, uid) bucketing
            assert view.for_user("u1") == infra.flags.is_enabled("beta", "u1")
            assert view.for_user("u2") == infra.flags.is_enabled("beta", "u2")

    def test_float_out_of_range_raises(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with pytest.raises(ValueError):
                infra.flags["beta"] = 1.5
            with pytest.raises(ValueError):
                infra.flags["beta"] = -0.1

    def test_in_and_del(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.flags["x"] = True
            assert "x" in infra.flags
            del infra.flags["x"]
            assert "x" not in infra.flags

    def test_no_tuple_key_path(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.flags["x"] = True
            with pytest.raises((TypeError, KeyError)):
                _ = infra.flags[("x", "u1")]

    def test_repr_shows_name(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.flags["beta"] = True
            assert "beta" in repr(infra.flags["beta"])


# ---------------------------------------------------------------------------
# 5. counters — ATOMICITY (critical)
# ---------------------------------------------------------------------------
class TestCounters:
    def test_plus_equals_single_thread(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.counters["hits"] += 1
            infra.counters["hits"] += 4
            assert infra.counters.get("hits") == 5

    def test_plus_equals_16_threads_500_each_is_8000(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            def worker():
                for _ in range(500):
                    infra.counters["c"] += 1
            threads = [threading.Thread(target=worker) for _ in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert infra.counters.get("c") == 8000

    def test_read_behaves_as_int(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.counters["n"] += 7
            assert infra.counters["n"] + 5 == 12
            assert infra.counters["n"] > 0
            assert repr(infra.counters["n"]) == "7"
            assert int(infra.counters["n"]) == 7

    def test_absolute_set_resets(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.counters["n"] += 10
            infra.counters["n"] = 0
            assert infra.counters.get("n") == 0
            infra.counters["n"] = 42
            assert infra.counters.get("n") == 42

    def test_stored_value_always_int(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.counters["n"] += 3
            assert type(infra.counters._values["n"]) is int
            assert infra.counters._values["n"] == 3

    def test_contains(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            assert "n" not in infra.counters
            infra.counters["n"] += 1
            assert "n" in infra.counters


# ---------------------------------------------------------------------------
# 6. ranks
# ---------------------------------------------------------------------------
class TestRanks:
    def test_set_get_del_contains_len(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            board = infra.ranks["lb"]
            board["alice"] = 100
            board["bob"] = 50
            assert board["alice"] == 100
            assert "alice" in board
            assert "carol" not in board
            assert len(board) == 2
            del board["bob"]
            assert "bob" not in board
            assert len(board) == 1

    def test_keyerror_missing(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with pytest.raises(KeyError):
                _ = infra.ranks["lb"]["nope"]

    def test_top_and_rank_still_work(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            board = infra.ranks["lb"]
            board["alice"] = 100
            board["bob"] = 50
            top = board.top(2)
            assert top[0]["member"] == "alice"
            assert board.rank("alice") == 1


# ---------------------------------------------------------------------------
# 7. locks
# ---------------------------------------------------------------------------
class TestLocks:
    def test_with_acquires_and_releases(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with infra.locks["job"]:
                assert infra.locks.acquire("job") is None  # held
            # released — reacquirable
            lease = infra.locks.acquire("job")
            assert lease is not None
            infra.locks.release("job", lease.token)

    def test_releases_on_exception(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with pytest.raises(RuntimeError):
                with infra.locks["job"]:
                    raise RuntimeError("boom")
            lease = infra.locks.acquire("job")
            assert lease is not None


# ---------------------------------------------------------------------------
# 8. circuit
# ---------------------------------------------------------------------------
class TestCircuit:
    def test_trips_after_threshold_and_state_failures(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.circuit.configure("svc", failure_threshold=3, recovery_timeout=60.0)
            for _ in range(3):
                with pytest.raises(ValueError):
                    with infra.circuit["svc"]:
                        raise ValueError("fail")
            assert infra.circuit["svc"].state == "open"
            assert infra.circuit["svc"].failures == 3
            with pytest.raises(CircuitOpenError):
                with infra.circuit["svc"]:
                    pass

    def test_success_records(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with infra.circuit["svc"]:
                pass
            assert infra.circuit["svc"].state == "closed"


# ---------------------------------------------------------------------------
# 9. progress
# ---------------------------------------------------------------------------
class TestProgress:
    def test_bar_advances_and_message_and_autocomplete(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with infra.progress("t1", total=10, label="work") as bar:
                bar += 3
                bar += 2
                bar.message = "halfway"
                assert bar.current == 5
            done = infra.progress["t1"]
            assert done["status"] == "done"
            assert done["current"] == 10  # total filled on complete

    def test_autofail_and_reraise(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            with pytest.raises(RuntimeError):
                with infra.progress("t2", total=5) as bar:
                    bar += 1
                    raise RuntimeError("kaboom")
            failed = infra.progress["t2"]
            assert failed["status"] == "failed"
            assert "kaboom" in failed["message"]

    def test_attribute_access_still_works(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.progress.start("t3", total=3)
            infra.progress.update("t3", increment=1)
            assert infra.progress.get("t3")["current"] == 1


# ---------------------------------------------------------------------------
# 10. @every / @cron
# ---------------------------------------------------------------------------
class TestScheduleDecorators:
    def test_every_registers_schedule_with_pinned_job_type(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.every("5m")
            def my_periodic(job):
                return "ran"

            names = {s.name for s in infra.scheduler.list()}
            job_types = {s.job_type for s in infra.scheduler.list()}
            assert any("my_periodic" in jt for jt in job_types)
            assert names  # at least one schedule registered

    def test_name_override(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.every("5m", name="pinned_job")
            def whatever(job):
                return None

            job_types = {s.job_type for s in infra.scheduler.list()}
            assert "pinned_job" in job_types

    def test_cron_registers_and_ticks_enqueue(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            ran = []

            @infra.cron("* * * * *", name="cron_job")
            def cron_handler(job):
                ran.append(job.payload)

            # force schedule due and tick
            import pyInfra.clock as clock
            future = clock.now_ms() + 120_000
            enqueued = infra.scheduler.tick(now=future)
            assert enqueued >= 1
            # the scheduled job was enqueued with the pinned job_type
            jobs = infra.jobs.list(queue="default")
            assert any(j.job_type == "cron_job" for j in jobs)
            # a registered worker exists for it; drive it directly via claim
            job = infra.jobs.claim("default", "w", now=future + 1)
            assert job is not None and job.job_type == "cron_job"


# ---------------------------------------------------------------------------
# 11. @job
# ---------------------------------------------------------------------------
class TestJobDecorator:
    def test_registers_worker_and_enqueue_forms(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            seen = []

            @infra.job()
            def handle(job):
                seen.append(job.payload)

            jid1 = handle.enqueue(x=1)
            jid2 = handle.enqueue(payload={"y": 2})
            assert jid1 and jid2
            infra.jobs.run_pending("default")
            assert {"x": 1} in seen
            assert {"y": 2} in seen

    def test_both_payload_and_kwargs_raises(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.job()
            def handle(job):
                return None
            with pytest.raises(ValueError):
                handle.enqueue(payload={"a": 1}, b=2)


# ---------------------------------------------------------------------------
# 12. @rate_limit
# ---------------------------------------------------------------------------
class TestRateLimit:
    def test_decorator_raises_over_limit(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.rate_limit("api", limit=2, window="1m")
            def call(user):
                return "ok"

            assert call("u1") == "ok"
            assert call("u1") == "ok"
            with pytest.raises(RateLimitExceeded):
                call("u1")

    def test_context_form_returns_bool_no_raise(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            results = []
            for _ in range(3):
                with infra.rate_limit("api2", "u1", limit=2, window="1m") as allowed:
                    results.append(allowed)
            assert results == [True, True, False]


# ---------------------------------------------------------------------------
# 13. @cache memoize
# ---------------------------------------------------------------------------
class TestCacheMemoize:
    def test_caches_by_args(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            calls = []

            @infra.cache()
            def square(n):
                calls.append(n)
                return n * n

            assert square(3) == 9
            assert square(3) == 9
            assert calls == [3]  # cached second time
            assert square(4) == 16
            assert calls == [3, 4]

    def test_memo_namespace_isolated_from_manual(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.cache()
            def fn(n):
                return n

            fn(1)
            # manual cache namespace must not collide with memo namespace
            assert infra.cache["manual"]["1"] is None
            infra.cache["manual"]["1"] = "X"
            assert fn(1) == 1  # memo entry unaffected


# ---------------------------------------------------------------------------
# 14. pubsub
# ---------------------------------------------------------------------------
class TestPubSub:
    def test_subscribe_decorator_and_publish(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            got = []

            @infra.pub_sub["orders"]
            def on_order(event):
                got.append(event.payload)

            infra.pub_sub["orders"].publish({"id": 1})
            assert got == [{"id": 1}]

    def test_no_lshift_attribute(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            view = infra.pub_sub["orders"]
            assert not hasattr(view, "__lshift__")


# ---------------------------------------------------------------------------
# 15. workflow
# ---------------------------------------------------------------------------
class TestWorkflow:
    def test_decorator_registers(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.workflow("wf")
            def my_wf(ctx):
                return "done"

            run = infra.workflows.run_once("wf", "k1")
            assert run.status == "completed"
            assert run.result == "done"

    def test_string_sleep_equivalent_to_numeric(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            @infra.workflow("wf_sleep_str")
            def wf_str(ctx):
                ctx.sleep("1s")
                return "after"

            @infra.workflow("wf_sleep_num")
            def wf_num(ctx):
                ctx.sleep(1.0)
                return "after"

            r1 = infra.workflows.run_once("wf_sleep_str", "k")
            r2 = infra.workflows.run_once("wf_sleep_num", "k")
            assert r1.status == "sleeping"
            assert r2.status == "sleeping"
            # both wake_at roughly 100ms in the future (same numeric path)
            assert r1.wake_at is not None and r2.wake_at is not None


# ---------------------------------------------------------------------------
# 16. backcompat smoke
# ---------------------------------------------------------------------------
class TestBackCompat:
    def test_existing_methods_unchanged(self, tmp_path):
        with Infra(str(tmp_path / "a.db")) as infra:
            infra.kv.set("ns", "k", "v")
            assert infra.kv.get("ns", "k") == "v"
            infra.counters.incr("c", 3)
            assert infra.counters.get("c") == 3
            infra.flags.enable("f", rollout=1.0)
            assert infra.flags.is_enabled("f") is True
            infra.ranks.add("b", "m", 10)
            assert infra.ranks.score("b", "m") == 10
            infra.appconfig.set("k", 1)
            assert infra.appconfig.require("k") == 1
            infra.cache.set("ns", "k", "v")
            assert infra.cache.get("ns", "k") == "v"
            infra.progress.start("p", total=2)
            assert infra.progress.get("p")["status"] == "running"
            with infra.locks.lock("L"):
                pass
            with infra.circuit.call("svc"):
                pass
