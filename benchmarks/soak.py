r"""Timed soak test for pyInfra.

Example:

    python benchmarks/soak.py --seconds 60 --rate 200 --report .bench/soak.json
"""

from __future__ import annotations

import argparse
import json
import tracemalloc
import time
from pathlib import Path

from pyInfra import Infra


def fresh_db() -> Path:
    folder = Path(".bench")
    folder.mkdir(exist_ok=True)
    db = folder / "soak.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db}{suffix}")
        if path.exists():
            path.unlink()
    return db


def run(seconds: float, rate: int) -> dict[str, object]:
    tracemalloc.start()
    db = fresh_db()
    infra = Infra(
        str(db),
        start_background=True,
        flush_interval=0.05,
        scheduler_interval=0.05,
        maintenance_interval=0.1,
        job_retention="1s",
        outbox_retention="1s",
        event_retention="2s",
        metrics_retention="2s",
        rate_limit_retention="2s",
    )
    handled_jobs = 0
    handled_outbox = 0

    @infra.jobs.worker("soak", "work")
    def handle_job(job):
        nonlocal handled_jobs
        handled_jobs += 1

    @infra.outbox.worker("webhook")
    def handle_outbox(item):
        nonlocal handled_outbox
        handled_outbox += 1

    infra.scheduler.every("heartbeat", "1s", "work", {"scheduled": True}, queue="soak")
    infra.start_workers("soak", concurrency=2, idle_sleep=0.005)
    infra.start_outbox_workers(concurrency=2, idle_sleep=0.005)

    started = time.perf_counter()
    iterations = 0
    errors: list[str] = []
    samples: list[dict[str, object]] = []
    next_sample = started
    try:
        while time.perf_counter() - started < seconds:
            batch_start = time.perf_counter()
            for _ in range(max(1, rate // 10)):
                index = iterations
                infra.kv.set("soak", f"key:{index}", {"index": index})
                infra.event_log.append("soak", "SoakEvent", {"index": index})
                infra.metrics.incr("soak.events")
                infra.rate_limits.check("api", "soak", limit=1_000_000, window="1m")
                infra.jobs.enqueue("soak", "work", {"index": index})
                infra.outbox.enqueue("webhook", {"index": index})
                iterations += 1
            if iterations % max(1, rate) == 0:
                backup = Path(".bench") / "soak-backup.db"
                infra.backup(str(backup))
                infra.checkpoint_wal()
                if infra.verify()["status"] != "ok":
                    errors.append("verify failed")
            now = time.perf_counter()
            if now >= next_sample:
                current, peak = tracemalloc.get_traced_memory()
                health = infra.health()
                samples.append(
                    {
                        "elapsed": now - started,
                        "iterations": iterations,
                        "handled_jobs": handled_jobs,
                        "handled_outbox": handled_outbox,
                        "db_bytes": health["storage"]["db_bytes"],
                        "wal_bytes": health["storage"]["wal_bytes"],
                        "dirty_domains": health["dirty_domains"],
                        "queue_depths": health["queue_depths"],
                        "outbox_pending": health["outbox_pending"],
                        "warnings": health["warnings"],
                        "memory_current_bytes": current,
                        "memory_peak_bytes": peak,
                    }
                )
                next_sample = now + 1.0
            elapsed = time.perf_counter() - batch_start
            target = 0.1
            if elapsed < target:
                time.sleep(target - elapsed)
    finally:
        infra.stop_workers()
        infra.stop_background()
        final_health = infra.health()
        final_recover = infra.recover()
        infra.flush()
        infra.close()

    recovered = Infra(str(db))
    try:
        recovery_started = time.perf_counter()
        verify = recovered.verify()
        recovery_seconds = time.perf_counter() - recovery_started
        recovered_health = recovered.health()
    finally:
        recovered.close()

    db_bytes = db.stat().st_size if db.exists() else 0
    wal = Path(f"{db}-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    return {
        "seconds": seconds,
        "target_rate": rate,
        "iterations": iterations,
        "handled_jobs": handled_jobs,
        "handled_outbox": handled_outbox,
        "errors": errors,
        "final_health": final_health,
        "final_recover": final_recover,
        "verify": verify,
        "recovered_health": recovered_health,
        "recovery_seconds": recovery_seconds,
        "db_bytes": db_bytes,
        "wal_bytes": wal_bytes,
        "samples": samples,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--rate", type=int, default=100)
    parser.add_argument("--report")
    args = parser.parse_args()

    result = run(args.seconds, args.rate)
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
