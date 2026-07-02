"""Threaded invariant checks for pyInfra."""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pyInfra import Infra


def fresh_db() -> Path:
    folder = Path(".bench")
    folder.mkdir(exist_ok=True)
    db = folder / "concurrency-torture.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db}{suffix}")
        if path.exists():
            path.unlink()
    return db


def run(threads: int, operations: int) -> dict[str, object]:
    infra = Infra(str(fresh_db()))

    def worker(thread_id: int) -> None:
        for index in range(operations):
            key = f"{thread_id}:{index}"
            infra.kv.incr("counters", key)
            infra.event_log.append(f"thread:{thread_id}", "Op", {"index": index})
            infra.metrics.incr("ops", tags={"thread": str(thread_id)})
            job_id = infra.jobs.enqueue("torture", "noop", {"key": key})
            job = infra.jobs.claim("torture", worker_id=f"w:{thread_id}")
            if job is None:
                raise AssertionError("expected job")
            infra.jobs.ack(job.id)

    errors = []
    try:
        with ThreadPoolExecutor(max_workers=threads) as executor:
            list(executor.map(worker, range(threads)))
        infra.flush()
        expected = threads * operations
        actual_events = sum(len(infra.event_log.read(f"thread:{thread}", limit=operations + 1)) for thread in range(threads))
        succeeded = len(infra.jobs.list(status="succeeded", limit=expected + 10))
        if actual_events != expected:
            errors.append(f"event count mismatch: {actual_events} != {expected}")
        if succeeded != expected:
            errors.append(f"job success mismatch: {succeeded} != {expected}")
        verify = infra.verify()
    finally:
        health = infra.health()
        infra.close()
    return {"threads": threads, "operations_per_thread": operations, "errors": errors, "verify": verify, "health": health}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--operations", type=int, default=100)
    parser.add_argument("--report")
    args = parser.parse_args()
    result = run(args.threads, args.operations)
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if result["errors"] or result["verify"]["status"] != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
