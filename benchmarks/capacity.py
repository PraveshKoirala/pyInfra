r"""Scenario and crash durability benchmarks for pyInfra.

Run from the repo root:

    $env:PYTHONPATH = "C:\Users\prave\Documents\infratest\src"
    python benchmarks/capacity.py --scenario all --customers 1000
    python benchmarks/capacity.py --crash-check

The scenario numbers are approximations. They are useful for comparing changes
and deriving conservative envelopes, not for promising production capacity on
unknown hardware.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pyInfra import Infra


HEADROOM = 0.20
SECONDS_PER_DAY = 86_400


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    workload: Callable[[Infra, int], None]
    ops_per_customer: int


def fresh_db(name: str) -> Path:
    folder = Path(".bench")
    folder.mkdir(exist_ok=True)
    db_path = folder / f"capacity-{name}.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db_path}{suffix}")
        if path.exists():
            path.unlink()
    return db_path


def storage_bytes(db_path: Path) -> int:
    return sum(
        path.stat().st_size
        for path in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"))
        if path.exists()
    )


def metadata() -> dict[str, object]:
    return {
        "python": sys.version,
        "platform": platform.platform(),
        "processor": platform.processor(),
        "headroom": HEADROOM,
        "timestamp": int(time.time()),
    }


def simple_b2b(infra: Infra, customers: int) -> None:
    for customer in range(customers):
        key = f"customer:{customer}"
        infra.kv.set("profiles", key, {"plan": "team", "seats": 5})
        infra.event_log.append(key, "CustomerTouched", {"customer": customer})
        infra.metrics.incr("customer.activity")
        infra.rate_limits.check("api", key, limit=10_000, window="1d", now=customer)
        if customer % 10 == 0:
            job_id = infra.jobs.enqueue("emails", "digest", {"customer": customer})
            job = infra.jobs.claim("emails", worker_id="capacity")
            if job is None or job.id != job_id:
                raise AssertionError("job claim mismatch")
            infra.jobs.ack(job.id)
        if customer % 50 == 0:
            infra.audit.record("customer.reviewed", actor="system", resource=key)


def workflow_saas(infra: Infra, customers: int) -> None:
    for customer in range(customers):
        key = f"customer:{customer}"
        infra.idempotency.reserve("requests", f"req:{customer}", fingerprint=key)
        infra.idempotency.complete("requests", f"req:{customer}", result={"ok": True})
        for event_index in range(3):
            infra.event_log.append(key, "WorkflowEvent", {"customer": customer, "step": event_index})
        for job_index in range(2):
            job_id = infra.jobs.enqueue("workflow", "step", {"customer": customer, "step": job_index})
            job = infra.jobs.claim("workflow", worker_id="capacity")
            if job is None or job.id != job_id:
                raise AssertionError("job claim mismatch")
            infra.jobs.ack(job.id)
        item_id = infra.outbox.enqueue("webhook", {"customer": customer})
        item = infra.outbox.claim("capacity")
        if item is None or item.id != item_id:
            raise AssertionError("outbox claim mismatch")
        infra.outbox.ack(item.id)
        infra.audit.record("workflow.completed", actor="system", resource=key)
        infra.metrics.incr("workflow.completed")


def ops_heavy(infra: Infra, customers: int) -> None:
    for customer in range(customers):
        key = f"customer:{customer}"
        infra.kv.set("usage", key, {"events": 20, "jobs": 5})
        for event_index in range(10):
            infra.event_log.append(key, "UsageEvent", {"customer": customer, "index": event_index})
            infra.metrics.incr("usage.events", tags={"bucket": str(event_index % 5)})
            infra.rate_limits.check("api", key, limit=100_000, window="1d", now=customer * 100 + event_index)
        for job_index in range(3):
            job_id = infra.jobs.enqueue("usage", "aggregate", {"customer": customer, "index": job_index})
            job = infra.jobs.claim("usage", worker_id="capacity")
            if job is None or job.id != job_id:
                raise AssertionError("job claim mismatch")
            infra.jobs.ack(job.id)
        for outbox_index in range(2):
            item_id = infra.outbox.enqueue("usage_export", {"customer": customer, "index": outbox_index})
            item = infra.outbox.claim("capacity")
            if item is None or item.id != item_id:
                raise AssertionError("outbox claim mismatch")
            infra.outbox.ack(item.id)
        infra.audit.record("usage.closed", actor="system", resource=key)


SCENARIOS = {
    "simple_b2b": Scenario(
        name="simple_b2b",
        description="Light B2B SaaS: profile update, event, metric, rate limit, occasional job/audit.",
        workload=simple_b2b,
        ops_per_customer=4,
    ),
    "workflow_saas": Scenario(
        name="workflow_saas",
        description="Workflow SaaS: idempotency, multiple events, two jobs, one outbox item, audit, metric.",
        workload=workflow_saas,
        ops_per_customer=11,
    ),
    "ops_heavy": Scenario(
        name="ops_heavy",
        description="Ops-heavy SaaS: usage/event heavy customer-day with jobs, outbox, audit, metrics, limits.",
        workload=ops_heavy,
        ops_per_customer=30,
    ),
}


def run_scenario(scenario: Scenario, customers: int) -> dict[str, object]:
    db_path = fresh_db(scenario.name)
    infra = Infra(str(db_path))
    try:
        start = time.perf_counter()
        scenario.workload(infra, customers)
        workload_elapsed = time.perf_counter() - start
        flush_start = time.perf_counter()
        infra.flush()
        flush_elapsed = time.perf_counter() - flush_start
        health = infra.health()
    finally:
        infra.close()

    recovery_start = time.perf_counter()
    recovered = Infra(str(db_path))
    try:
        recovery_health = recovered.health()
    finally:
        recovered.close()
    recovery_elapsed = time.perf_counter() - recovery_start

    total_elapsed = workload_elapsed + flush_elapsed
    customers_per_sec = customers / total_elapsed if total_elapsed else 0
    conservative_daily_customers = int(customers_per_sec * SECONDS_PER_DAY * HEADROOM)
    bytes_total = storage_bytes(db_path)
    return {
        "scenario": scenario.name,
        "description": scenario.description,
        "customers": customers,
        "approx_ops": customers * scenario.ops_per_customer,
        "workload_seconds": workload_elapsed,
        "flush_seconds": flush_elapsed,
        "recovery_seconds": recovery_elapsed,
        "customers_per_second": customers_per_sec,
        "conservative_daily_customers_at_20pct": conservative_daily_customers,
        "bytes_total": bytes_total,
        "bytes_per_customer": bytes_total / customers if customers else 0,
        "health": health["status"],
        "recovery_health": recovery_health["status"],
    }


def print_result(result: dict[str, object]) -> None:
    print(f"\n{result['scenario']}: {result['description']}")
    print(f"  customers:                  {result['customers']}")
    print(f"  approx ops:                 {result['approx_ops']}")
    print(f"  workload seconds:           {result['workload_seconds']:.3f}")
    print(f"  flush seconds:              {result['flush_seconds']:.3f}")
    print(f"  recovery seconds:           {result['recovery_seconds']:.3f}")
    print(f"  customers/sec:              {result['customers_per_second']:.0f}")
    print(f"  conservative daily @20%:    {result['conservative_daily_customers_at_20pct']}")
    print(f"  storage bytes/customer:     {result['bytes_per_customer']:.1f}")
    print(f"  health/recovery:            {result['health']} / {result['recovery_health']}")


def crash_child(db_path: str, mode: str) -> None:
    infra = Infra(db_path, flush_interval=0.01, maintenance_interval=0.01, job_claim_timeout=0.001)
    infra.kv.set("eventual", "lost_if_unflushed", {"ok": True})
    infra.jobs.enqueue("strict", "survives", {"ok": True})
    infra.outbox.enqueue("webhook", {"ok": True})
    infra.audit.record("crash.strict")
    infra.event_log.append("strict", "CrashStrict", {"ok": True}, durability="strict")
    if mode == "flush":
        infra.flush()
    elif mode == "strict_tx_uncommitted":
        with infra.strict():
            infra.kv.set("strict_tx", "rolled_back", {"bad": True})
            infra.audit.record("strict_tx.uncommitted")
            os._exit(0)
    elif mode == "claimed":
        job_id = infra.jobs.enqueue("claimed", "must_requeue", {"ok": True})
        outbox_id = infra.outbox.enqueue("claimed_outbox", {"ok": True})
        infra.jobs.claim("claimed", worker_id="crash-child")
        infra.outbox.claim("crash-child")
        infra.flush()
    elif mode == "background":
        infra.start_background()
        time.sleep(0.08)
    os._exit(0)


def run_crash_check() -> dict[str, object]:
    results: dict[str, object] = {}
    for mode in ("unflushed", "flush", "strict_tx_uncommitted", "claimed", "background"):
        db_path = fresh_db(f"crash-{mode}")
        command = [sys.executable, __file__, "--crash-child", str(db_path), "--crash-mode", mode]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path("src").resolve())
        completed = subprocess.run(command, env=env, check=False)
        if completed.returncode != 0:
            raise AssertionError(f"crash child failed: {completed.returncode}")

        recovered = Infra(str(db_path))
        try:
            if mode == "claimed":
                time.sleep(0.01)
                recovered.recover()
            results[mode] = {
                "strict_job_survived": len(recovered.jobs.list(queue="strict", limit=10)) == 1,
                "outbox_survived": len(recovered.outbox.list(limit=10)) >= 1,
                "audit_survived": len(recovered.audit.list(limit=10)) == 1,
                "strict_event_survived": len(recovered.event_log.read("strict", limit=10)) == 1,
                "eventual_kv_survived": recovered.kv.get("eventual", "lost_if_unflushed") is not None,
                "strict_tx_rolled_back": recovered.kv.get("strict_tx", "rolled_back") is None,
                "claimed_job_requeued": recovered.jobs.queue_depth("claimed") == 1,
                "claimed_outbox_requeued": len(recovered.outbox.list(status="pending", limit=10)) >= 1 if mode == "claimed" else None,
                "verify": recovered.verify()["status"],
            }
        finally:
            recovered.close()
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=["all", *SCENARIOS.keys()], default="all")
    parser.add_argument("--customers", type=int, default=1000)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report")
    parser.add_argument("--crash-check", action="store_true")
    parser.add_argument("--crash-child")
    parser.add_argument(
        "--crash-mode",
        choices=["unflushed", "flush", "strict_tx_uncommitted", "claimed", "background"],
        default="unflushed",
    )
    args = parser.parse_args()

    if args.crash_child:
        crash_child(args.crash_child, args.crash_mode)
        return

    output: dict[str, object] = {"metadata": metadata()}
    if args.crash_check:
        output["crash"] = run_crash_check()

    selected = SCENARIOS.values() if args.scenario == "all" else [SCENARIOS[args.scenario]]
    output["scenarios"] = [run_scenario(scenario, args.customers) for scenario in selected]

    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(output, indent=2, sort_keys=True), encoding="utf-8")

    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        if "crash" in output:
            print("crash durability:")
            print(json.dumps(output["crash"], indent=2, sort_keys=True))
        for result in output["scenarios"]:
            print_result(result)


if __name__ == "__main__":
    main()
