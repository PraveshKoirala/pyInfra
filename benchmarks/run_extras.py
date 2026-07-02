#!/usr/bin/env python3
"""Run only the benchmark EXTRAS (durability / tenant-scaling / sustained / cold-start).

Separate from the per-archetype sweeps so each extra runs with maximal memory
headroom on a small box, and so one failure can't lose the others. Writes
benchmarks/results/extras/extras.json incrementally.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from saas_bench import (  # noqa: E402
    run_cold_start,
    run_durability_compare,
    run_sustained,
    run_tenant_scaling,
)

OUT = Path(__file__).resolve().parent / "results" / "extras"
OUT.mkdir(parents=True, exist_ok=True)
results: dict[str, object] = {}


def save() -> None:
    (OUT / "extras.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")


def step(name: str, fn) -> None:
    print(f"\n===== {name} starting {time.strftime('%H:%M:%S')} =====", flush=True)
    try:
        results[name] = fn()
        print(f"===== {name} OK =====", flush=True)
    except Exception as exc:  # never lose other extras on one failure
        results[name] = {"error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()}
        print(f"===== {name} FAILED: {exc} =====", flush=True)
    save()


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="pyinfra-extras-")
    # Durability EVENTUAL vs STRICT across a few levels.
    step("durability_compare", lambda: run_durability_compare(
        levels=[1, 4, 16, 64], duration_s=4.0, warmup_s=1.0, tenants=100,
        repeats=3, base_seed=20260624, tmp_root=tmp,
    ))
    # Tenant scaling — capped at 2000 on this 8 GB box (5000-tenant setup risks OOM;
    # range disclosed honestly in the report).
    step("tenant_scaling", lambda: run_tenant_scaling(
        tenant_counts=[100, 500, 1000, 2000], concurrency=16,
        duration_s=4.0, warmup_s=1.0, repeats=2, base_seed=20260624, tmp_root=tmp,
    ))
    # Sustained stability — read_heavy at mid concurrency for 60s.
    step("sustained", lambda: run_sustained(
        archetype_name="read_heavy_web", concurrency=16, total_s=60.0,
        buckets=10, tenants=200, base_seed=20260624, tmp_root=tmp,
    ))
    # Cold start / recovery at scale.
    step("cold_start", lambda: run_cold_start(kv_rows=100_000, doc_rows=50_000, tmp_root=tmp))

    print("\nEXTRAS COMPLETE ->", OUT / "extras.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
