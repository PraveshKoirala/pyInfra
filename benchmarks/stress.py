r"""Dependency-free stress script for pyInfra.

Run from the repo root:

    $env:PYTHONPATH = "C:\Users\prave\Documents\InfraTest\src"
    python benchmarks/stress.py --scale 1000 --threads 4

This is not a scientific benchmark. It is a mixed workload smoke test that looks
for obvious correctness, recovery, and threading problems.
"""

from __future__ import annotations

import argparse
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyInfra import Infra
from pyInfra.domains.jobs.records import SUCCEEDED


class Timer:
    def __init__(self) -> None:
        self.results: list[tuple[str, int, float]] = []

    def run(self, name: str, operations: int, func) -> None:
        start = time.perf_counter()
        func()
        elapsed = time.perf_counter() - start
        self.results.append((name, operations, elapsed))
        rate = operations / elapsed if elapsed else 0
        print(f"{name:28} {operations:8d} ops  {elapsed:8.3f}s  {rate:10.0f} ops/s")


def assert_equal(actual, expected, message: str) -> None:
    if actual != expected:
        raise AssertionError(f"{message}: expected {expected!r}, got {actual!r}")


def wait_until(predicate, timeout: float, message: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def single_thread_workload(infra: Infra, scale: int, timer: Timer) -> None:
    def kv_eventual() -> None:
        for index in range(scale):
            infra.kv.set("stress", f"key:{index}", {"value": index})
        for index in range(scale):
            assert_equal(infra.kv.get("stress", f"key:{index}")["value"], index, "kv read")

    timer.run("kv eventual set/get", scale * 2, kv_eventual)

    def strict_kv() -> None:
        for index in range(max(1, scale // 10)):
            infra.kv.set("strict", f"key:{index}", index, durability="strict")

    timer.run("kv strict set", max(1, scale // 10), strict_kv)

    def events_metrics_rates() -> None:
        for index in range(scale):
            infra.event_log.append("stress", "StressEvent", {"index": index})
            infra.metrics.incr("stress.events")
            infra.rate_limits.check("stress", "user", limit=scale * 2, window="1m", now=index)

    timer.run("events/metrics/rates", scale * 3, events_metrics_rates)

    def jobs() -> None:
        for index in range(scale):
            infra.jobs.enqueue("stress", "noop", {"index": index})
        for _ in range(scale):
            job = infra.jobs.claim("stress", worker_id="stress-claimer")
            if job is None:
                raise AssertionError("expected claimable job")
            infra.jobs.ack(job.id)

    timer.run("jobs enqueue/claim/ack", scale * 2, jobs)

    def scheduler() -> None:
        for index in range(max(1, scale // 20)):
            infra.scheduler.once(f"stress:{index}", "scheduled_noop", {"index": index}, run_at=0, queue="scheduled")
        infra.scheduler.tick()

    timer.run("scheduler once/tick", max(1, scale // 20), scheduler)


def threaded_workload(infra: Infra, scale: int, threads: int, timer: Timer) -> None:
    per_thread = max(1, scale // threads)

    def worker(thread_id: int) -> None:
        for index in range(per_thread):
            key = f"{thread_id}:{index}"
            infra.kv.incr("threaded", key)
            infra.metrics.incr("threaded.ops", tags={"thread": str(thread_id)})
            infra.event_log.append(f"thread:{thread_id}", "ThreadedOp", {"index": index})

    def run() -> None:
        with ThreadPoolExecutor(max_workers=threads) as executor:
            list(executor.map(worker, range(threads)))

    timer.run("threaded mixed ops", per_thread * threads * 3, run)


def background_workload(db_path: Path, scale: int, timer: Timer) -> None:
    def run() -> None:
        with Infra(
            str(db_path),
            start_background=True,
            flush_interval=0.02,
            scheduler_interval=0.02,
            maintenance_interval=0.05,
        ) as infra:
            for index in range(scale):
                infra.kv.set("background", f"key:{index}", index)
            infra.scheduler.once("background-once", "background_job", {"ok": True}, run_at=0, queue="background")
            wait_until(lambda: infra.scheduler.get("background-once").paused, 2.0, "background scheduler did not tick")
            wait_until(lambda: not infra.flush_status()["dirty_domains"], 2.0, "background flush did not clear dirty state")

    timer.run("background loops", scale + 1, run)


def worker_loop_workload(infra: Infra, scale: int, timer: Timer) -> None:
    seen: list[int] = []
    seen_lock = threading.Lock()

    @infra.jobs.worker("worker-loop", "collect")
    def collect(job) -> None:
        with seen_lock:
            seen.append(job.payload["index"])

    def run() -> None:
        for index in range(scale):
            infra.jobs.enqueue("worker-loop", "collect", {"index": index})
        infra.start_workers("worker-loop", concurrency=2, idle_sleep=0.005)
        try:
            wait_until(lambda: len(seen) == scale, 5.0, "worker loop did not process all jobs")
        finally:
            infra.stop_workers()
        for job in infra.jobs.list(queue="worker-loop", limit=scale + 10):
            assert_equal(job.status, SUCCEEDED, "worker-loop job status")

    timer.run("worker loops", scale, run)


def recovery_checks(db_path: Path, scale: int, timer: Timer) -> None:
    def run() -> None:
        recovered = Infra(str(db_path))
        try:
            assert_equal(recovered.kv.get("stress", "key:0"), {"value": 0}, "recovered kv")
            if len(recovered.event_log.read("stress", limit=scale + 10)) < scale:
                raise AssertionError("not enough recovered stress events")
            if not recovered.metrics.get("stress.events"):
                raise AssertionError("missing recovered metrics")
            if recovered.verify()["status"] != "ok":
                raise AssertionError("verify did not report ok")
        finally:
            recovered.close()

    timer.run("recovery checks", 4, run)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scale", type=int, default=1000)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--db-dir", type=Path, default=Path(".bench"))
    args = parser.parse_args()

    timer = Timer()
    args.db_dir.mkdir(parents=True, exist_ok=True)
    db_path = args.db_dir / "stress.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db_path}{suffix}")
        if path.exists():
            path.unlink()

    infra = Infra(str(db_path))
    try:
        single_thread_workload(infra, args.scale, timer)
        threaded_workload(infra, args.scale, args.threads, timer)
        worker_loop_workload(infra, max(1, args.scale // 10), timer)
        timer.run("flush all", 1, infra.flush)
    finally:
        infra.close()

    background_workload(db_path, max(1, args.scale // 10), timer)
    recovery_checks(db_path, args.scale, timer)

    total_ops = sum(ops for _name, ops, _elapsed in timer.results)
    total_time = sum(elapsed for _name, _ops, elapsed in timer.results)
    rate = total_ops / total_time if total_time else 0
    print("-" * 62)
    print(f"total                       {total_ops:8d} ops  {total_time:8.3f}s  {rate:10.0f} ops/s")
    print("stress ok")


if __name__ == "__main__":
    main()

