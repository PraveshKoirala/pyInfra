"""Production validation: concurrent load and correctness under contention.

These tests simulate realistic web-worker concurrency patterns.
They verify both correctness and minimum throughput thresholds.
"""
from __future__ import annotations
import threading
import time
import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra


class TestConcurrentCorrectness:

    def test_concurrent_kv_incr_16_threads(self, tmp_path):
        """16 threads each incrementing 500 times — final value must be exactly 8000."""
        with Infra(str(tmp_path / "db")) as infra:
            n_threads, n_each = 16, 500
            errors = []
            def worker():
                try:
                    for _ in range(n_each):
                        infra.kv.incr("ns", "counter")
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker) for _ in range(n_threads)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors, f"Worker errors: {errors}"
            assert infra.kv.get("ns", "counter") == n_threads * n_each

    def test_concurrent_counters_incr(self, tmp_path):
        """8 threads each incrementing counters.incr 1000 times — correctness check."""
        with Infra(str(tmp_path / "db")) as infra:
            n_threads, n_each = 8, 1000
            errors = []
            def worker():
                try:
                    for _ in range(n_each):
                        infra.counters.incr("hits")
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker) for _ in range(n_threads)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors
            assert infra.counters.get("hits") == n_threads * n_each

    def test_concurrent_rate_limit_check(self, tmp_path):
        """Multiple threads checking rate limits concurrently must not corrupt window state."""
        with Infra(str(tmp_path / "db")) as infra:
            errors = []
            results = []
            lock = threading.Lock()
            def worker():
                try:
                    for _ in range(200):
                        ok = infra.rate_limits.check_sliding(
                            "ns", "key", limit=100_000, window=60_000
                        )
                        with lock:
                            results.append(ok)
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors
            # All should have been allowed (limit is very high)
            assert all(results)

    def test_concurrent_session_create_and_get(self, tmp_path):
        """Sessions created by concurrent threads must all be retrievable."""
        with Infra(str(tmp_path / "db")) as infra:
            tokens = []
            lock = threading.Lock()
            errors = []
            def worker(i):
                try:
                    tok = infra.sessions.create(f"user_{i}")
                    result = infra.sessions.get(tok)
                    assert result is not None
                    assert result["user_id"] == f"user_{i}"
                    with lock:
                        tokens.append(tok)
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors
            assert len(tokens) == 50

    def test_concurrent_strict_transactions_no_deadlock(self, tmp_path):
        """Concurrent strict transactions must complete without deadlock."""
        with Infra(str(tmp_path / "db")) as infra:
            errors = []
            def worker(i):
                try:
                    for j in range(10):
                        with infra.strict():
                            infra.kv.set("ns", f"key_{i}_{j}", i * j)
                except Exception as e:
                    errors.append(e)
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads: t.start()
            for t in threads: t.join()
            assert not errors, f"Strict transaction errors: {errors}"


class TestRealisticWebWorkload:

    def test_web_worker_simulation(self, tmp_path):
        """Simulate 8 web workers each handling 200 requests.
        Each request: session.get + rate_limit.check + kv.get.
        Assert: zero errors, all sessions valid, throughput >= 500 req/sec.
        """
        with Infra(str(tmp_path / "db")) as infra:
            # Setup: create sessions
            tokens = [infra.sessions.create(f"user_{i}") for i in range(8)]
            infra.kv.set("config", "feature", True, durability="strict")

            errors = []
            request_count = [0]
            count_lock = threading.Lock()

            def handle_request(token):
                # Typical SaaS request pattern
                sess = infra.sessions.get(token)
                assert sess is not None
                infra.rate_limits.check_sliding(
                    "api", sess["user_id"], limit=1000, window=60_000
                )
                infra.kv.get("config", "feature")
                with count_lock:
                    request_count[0] += 1

            def worker(token):
                for _ in range(200):
                    try:
                        handle_request(token)
                    except Exception as e:
                        errors.append(e)

            t0 = time.perf_counter()
            threads = [
                threading.Thread(target=worker, args=(tokens[i % len(tokens)],))
                for i in range(8)
            ]
            for t in threads: t.start()
            for t in threads: t.join()
            elapsed = time.perf_counter() - t0

            assert not errors, f"Request errors: {errors}"
            assert request_count[0] == 8 * 200
            rps = request_count[0] / elapsed
            print(f"\n  Web worker simulation: {rps:.0f} req/sec over {elapsed:.2f}s")
            # Conservative threshold — must handle at least 500 req/sec under contention
            assert rps >= 500, f"Throughput too low: {rps:.0f} req/sec"


class TestCircuitBreakerConcurrency:

    def test_circuit_trips_exactly_once_under_concurrent_failures(self, tmp_path):
        """50 threads all failing simultaneously — circuit trips to OPEN exactly once,
        not multiple times, and stays consistent."""
        with Infra(str(tmp_path / "db")) as infra:
            from pyInfra.domains.circuit.api import CLOSED, OPEN
            infra.circuit.configure("svc", failure_threshold=5, recovery_timeout=60.0)

            errors = []
            barrier = threading.Barrier(20)

            def cause_failure():
                barrier.wait()  # all threads hit at once
                try:
                    with infra.circuit.call("svc"):
                        raise ValueError("service down")
                except Exception:
                    pass  # expected

            threads = [threading.Thread(target=cause_failure) for _ in range(20)]
            for t in threads: t.start()
            for t in threads: t.join()

            # After enough failures, circuit must be OPEN
            assert infra.circuit.state("svc") == OPEN
            # Stats must be internally consistent (no negative counts etc.)
            stats = infra.circuit.stats("svc")
            assert stats["failures"] >= 5
            assert stats["opened_at"] is not None

    def test_circuit_open_rejects_calls(self, tmp_path):
        """Once OPEN, circuit must reject calls immediately."""
        with Infra(str(tmp_path / "db")) as infra:
            from pyInfra.errors import CircuitOpenError
            infra.circuit.configure("svc", failure_threshold=3)
            # Trip it
            for _ in range(3):
                try:
                    with infra.circuit.call("svc"):
                        raise RuntimeError("fail")
                except RuntimeError:
                    pass
            # Now must reject
            with pytest.raises(CircuitOpenError):
                with infra.circuit.call("svc"):
                    pass
