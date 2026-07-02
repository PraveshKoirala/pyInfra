r"""Focused dependency-free benchmarks for pyInfra.

Run from the repo root:

    $env:PYTHONPATH = "C:\Users\prave\Documents\infratest\src"
    python benchmarks/focused.py --case all --scale 10000
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from pyInfra import Infra


class Timer:
    def run(self, name: str, operations: int, func) -> None:
        start = time.perf_counter()
        func()
        elapsed = time.perf_counter() - start
        rate = operations / elapsed if elapsed else 0
        print(f"{name:24} {operations:8d} ops  {elapsed:8.3f}s  {rate:10.0f} ops/s")


def fresh_db(name: str) -> Path:
    folder = Path(".bench")
    folder.mkdir(exist_ok=True)
    db_path = folder / f"focused-{name}.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db_path}{suffix}")
        if path.exists():
            path.unlink()
    return db_path


def bench_jobs(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("jobs")))
    try:
        def run() -> None:
            for index in range(scale):
                infra.jobs.enqueue("jobs", "noop", {"index": index})
            for _index in range(scale):
                job = infra.jobs.claim("jobs", worker_id="bench")
                if job is None:
                    raise AssertionError("expected job")
                infra.jobs.ack(job.id)

        timer.run("jobs enqueue/drain", scale * 2, run)
    finally:
        infra.close()


def bench_outbox(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("outbox")))
    try:
        def run() -> None:
            for index in range(scale):
                infra.outbox.enqueue("webhook", {"index": index})
            for _index in range(scale):
                item = infra.outbox.claim("bench")
                if item is None:
                    raise AssertionError("expected outbox item")
                infra.outbox.ack(item.id)

        timer.run("outbox enqueue/drain", scale * 2, run)
    finally:
        infra.close()


def bench_kv(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("kv")))
    try:
        def run() -> None:
            for index in range(scale):
                infra.kv.set("bench", f"key:{index}", {"index": index})
            for index in range(scale):
                if infra.kv.get("bench", f"key:{index}")["index"] != index:
                    raise AssertionError("bad kv value")

        timer.run("kv set/get", scale * 2, run)
    finally:
        infra.close()


def bench_events(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("events")))
    try:
        def run() -> None:
            for index in range(scale):
                infra.event_log.append("bench", "BenchEvent", {"index": index})
            if len(infra.event_log.read("bench", limit=scale + 1)) != scale:
                raise AssertionError("bad event count")

        timer.run("event append/read", scale * 2, run)
    finally:
        infra.close()


def bench_flush(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("flush")))
    try:
        for index in range(scale):
            infra.kv.set("flush", f"key:{index}", index)
            infra.event_log.append("flush", "FlushEvent", {"index": index})
        timer.run("flush dirty state", scale * 2, infra.flush)
    finally:
        infra.close()


def bench_recovery(scale: int, timer: Timer) -> None:
    db_path = fresh_db("recovery")
    infra = Infra(str(db_path))
    for index in range(scale):
        infra.kv.set("recovery", f"key:{index}", index)
        infra.event_log.append("recovery", "RecoveryEvent", {"index": index})
    infra.flush()
    infra.close()

    def run() -> None:
        recovered = Infra(str(db_path))
        try:
            if recovered.kv.get("recovery", "key:0") != 0:
                raise AssertionError("bad recovered kv")
        finally:
            recovered.close()

    timer.run("startup recovery", scale * 2, run)


def bench_scheduler(scale: int, timer: Timer) -> None:
    infra = Infra(str(fresh_db("scheduler")))
    try:
        for index in range(scale):
            infra.scheduler.once(f"schedule:{index}", "noop", {"index": index}, run_at=0, queue="scheduled")
        timer.run("scheduler tick", scale, lambda: infra.scheduler.tick(now=1))
    finally:
        infra.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", choices=["all", "jobs", "outbox", "kv", "events", "flush", "recovery", "scheduler"], default="all")
    parser.add_argument("--scale", type=int, default=1000)
    args = parser.parse_args()

    cases = {
        "jobs": bench_jobs,
        "outbox": bench_outbox,
        "kv": bench_kv,
        "events": bench_events,
        "flush": bench_flush,
        "recovery": bench_recovery,
        "scheduler": bench_scheduler,
    }
    timer = Timer()
    selected = cases if args.case == "all" else {args.case: cases[args.case]}
    for bench in selected.values():
        bench(args.scale, timer)


if __name__ == "__main__":
    main()
