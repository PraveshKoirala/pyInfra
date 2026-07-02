#!/usr/bin/env python3
"""pyInfra SaaS benchmark harness — publishable, honest metrics.

Run from the repo root:

    python benchmarks/saas_bench.py --smoke     # fast sanity run (<~90s)
    python benchmarks/saas_bench.py --full      # full sweep + extras (long)

Honesty mechanisms (the whole point of this harness):
  * Warmup-window samples are DISCARDED; throughput uses the REAL measured
    wall-clock window (not warmup, not setup).
  * Latency percentiles are computed over the REAL collected per-request samples.
  * Errors are counted per cell; any cell with >0 errors is FLAGGED in the report
    and never silently averaged into "success".
  * Every archetype request touches real domains (no no-ops, no sleeps).
  * The full concurrency sweep — including the saturation knee — is reported, not
    cherry-picked.

See docs/specs/benchmark.md for the frozen contract this implements.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Make the in-repo pyInfra importable (mirrors benchmarks/bench.py idiom).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from pyInfra import Infra  # noqa: E402

import archetypes as _arch  # noqa: E402
from _stats import (  # noqa: E402
    HAVE_NUMPY,
    HAVE_PSUTIL,
    CellResult,
    PeakRSSSampler,
    capture_environment,
    current_rss_bytes,
    median,
    percentiles,
    process_cpu_times,
)

try:  # optional charts
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    HAVE_MPL = True
except Exception:  # pragma: no cover
    HAVE_MPL = False


DEFAULT_LEVELS = [1, 2, 4, 8, 16, 32, 64, 128, 256]
PCTS = (50.0, 90.0, 99.0, 99.9)
DEFAULT_TENANTS = 200
DEFAULT_DURATION = 5.0
DEFAULT_WARMUP = 1.0
DEFAULT_REPEATS = 3


# --------------------------------------------------------------------------- #
# Infra lifecycle helper
# --------------------------------------------------------------------------- #
def _open_infra(db_path: str, *, start_background: bool = False) -> Infra:
    return Infra(db_path, start_background=start_background, flush_interval=1.0)


def _schema_version(infra: Infra) -> str | None:
    try:
        row = infra._store.execute(
            "SELECT value FROM pyinfra_meta WHERE key = 'schema_version'"
        ).fetchone()
        return row["value"] if row else None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Core: run one cell
# --------------------------------------------------------------------------- #
def run_cell(
    infra: Infra,
    archetype: Any,
    *,
    concurrency: int,
    duration_s: float,
    warmup_s: float,
    tenants: int,
    rng_seed: int,
    repeat: int = 0,
) -> CellResult:
    """Run one (archetype x concurrency) cell with ``concurrency`` worker threads.

    Each worker loops: pick a random tenant -> time one ``request()`` via
    ``time.perf_counter()`` -> record the latency. Samples taken during the warmup
    window are discarded. Throughput is computed over the ACTUAL measured
    wall-clock window (from the moment warmup ends to the moment the deadline is
    hit), not over warmup or setup.

    The archetype's ``setup`` MUST already have run (outside this function) so the
    measured loop does steady-state real work.
    """
    start_barrier = threading.Barrier(concurrency + 1)
    stop_event = threading.Event()

    # Each worker keeps its own lists/counters; we aggregate after join. The
    # measured-window boundary is enforced per-sample using a shared start ts.
    measure_start = [0.0]  # filled by the main thread after warmup
    per_thread_lat: list[list[float]] = [[] for _ in range(concurrency)]
    per_thread_reqs = [0] * concurrency
    per_thread_ops = [0] * concurrency
    per_thread_errs = [0] * concurrency
    per_thread_err_msgs: list[list[str]] = [[] for _ in range(concurrency)]

    def worker(idx: int) -> None:
        rng = random.Random(rng_seed * 1_000_003 + idx)
        lat = per_thread_lat[idx]
        req_fn = archetype.request
        start_barrier.wait()  # all workers + main released together
        while not stop_event.is_set():
            tenant = rng.randrange(tenants)
            t0 = time.perf_counter()
            try:
                n_ops = req_fn(infra, tenant, rng)
            except Exception as exc:  # count, never hide
                per_thread_errs[idx] += 1
                if len(per_thread_err_msgs[idx]) < 5:
                    per_thread_err_msgs[idx].append(f"{type(exc).__name__}: {exc}")
                continue
            t1 = time.perf_counter()
            # Only count work that happened in the measured window. measure_start
            # is set once warmup ends; before that it stays 0.0 so the comparison
            # (t1 >= measure_start) is always true and we keep warming caches —
            # but we DISCARD those samples by checking the warmup boundary below.
            if t1 >= measure_start[0]:
                lat.append(t1 - t0)
                per_thread_reqs[idx] += 1
                per_thread_ops[idx] += n_ops

    threads = [threading.Thread(target=worker, args=(i,), name=f"bench-{i}") for i in range(concurrency)]
    for t in threads:
        t.start()

    # Release everyone simultaneously, then run warmup, then flip into measurement.
    start_barrier.wait()
    warmup_wall_start = time.perf_counter()
    if warmup_s > 0:
        time.sleep(warmup_s)
    # Reset per-thread accumulators so warmup work is fully discarded, then mark
    # the measured window start and let it run for duration_s.
    measured_t0 = time.perf_counter()
    for i in range(concurrency):
        per_thread_lat[i].clear()
        per_thread_reqs[i] = 0
        per_thread_ops[i] = 0
        # errors during warmup are kept reset too (only measured-window errors count)
        per_thread_errs[i] = 0
        per_thread_err_msgs[i].clear()
    measure_start[0] = measured_t0
    time.sleep(duration_s)
    stop_event.set()
    measured_t1 = time.perf_counter()
    for t in threads:
        t.join()

    measured_window = measured_t1 - measured_t0
    _ = warmup_wall_start  # (kept for clarity; warmup excluded from window)

    all_lat: list[float] = []
    for lst in per_thread_lat:
        all_lat.extend(lst)
    total_reqs = sum(per_thread_reqs)
    total_ops = sum(per_thread_ops)
    total_errs = sum(per_thread_errs)
    err_msgs: list[str] = []
    for lst in per_thread_err_msgs:
        err_msgs.extend(lst)

    # Latency percentiles over REAL samples, in microseconds.
    lat_us = [x * 1_000_000 for x in all_lat]
    pcts = percentiles(lat_us, PCTS)
    lat_max = max(lat_us) if lat_us else 0.0

    rps = total_reqs / measured_window if measured_window > 0 else 0.0
    ops_s = total_ops / measured_window if measured_window > 0 else 0.0

    return CellResult(
        archetype=archetype.name,
        concurrency=concurrency,
        repeat=repeat,
        duration_s=measured_window,
        warmup_s=warmup_s,
        tenants=tenants,
        rng_seed=rng_seed,
        requests=total_reqs,
        ops=total_ops,
        errors=total_errs,
        throughput_rps=rps,
        throughput_ops=ops_s,
        lat_p50_us=pcts["p50"],
        lat_p90_us=pcts["p90"],
        lat_p99_us=pcts["p99"],
        lat_p999_us=pcts["p99_9"],
        lat_max_us=lat_max,
        sample_count=len(lat_us),
        error_samples=err_msgs,
    )


# --------------------------------------------------------------------------- #
# Sweep: archetype x levels x repeats, each on a fresh DB
# --------------------------------------------------------------------------- #
def run_sweep(
    archetype_name: str,
    *,
    levels: list[int],
    duration_s: float,
    warmup_s: float,
    tenants: int,
    repeats: int,
    base_seed: int,
    tmp_root: str,
) -> dict[str, Any]:
    """Run the full concurrency sweep for one archetype.

    Fresh Infra (fresh temp DB) per archetype; setup runs ONCE outside all
    measured windows and is shared across levels/repeats for that archetype so we
    measure steady-state, not setup. Per-archetype peak RSS / CPU / DB size are
    captured for the footprint section.
    """
    proto = _arch.make_archetype(archetype_name)
    needs_bg = getattr(proto, "needs_background", False)
    db_path = os.path.join(tmp_root, f"{archetype_name}.db")
    infra = _open_infra(db_path, start_background=needs_bg)

    sampler = PeakRSSSampler(interval=0.05)
    sampler.start()
    cpu0 = process_cpu_times()

    cells: list[CellResult] = []
    setup_ctx: dict[str, Any] = {}
    try:
        setup_ctx = proto.setup(infra, tenants) or {}
        _arch.set_context(archetype_name, setup_ctx)

        for level in levels:
            for r in range(repeats):
                seed = base_seed + level * 7 + r
                cell = run_cell(
                    infra,
                    proto,
                    concurrency=level,
                    duration_s=duration_s,
                    warmup_s=warmup_s,
                    tenants=tenants,
                    rng_seed=seed,
                    repeat=r,
                )
                cells.append(cell)
                _log_cell(cell)
    finally:
        if hasattr(proto, "teardown"):
            try:
                proto.teardown(infra)
            except Exception:
                pass
        _arch.clear_context(archetype_name)
        cpu1 = process_cpu_times()
        sampler.stop()
        infra.flush()
        storage = infra.storage_status()
        infra.close()

    footprint = {
        "peak_rss_bytes": sampler.peak_rss_bytes,
        "peak_rss_available": sampler.available,
        "cpu_user_s": cpu1[0] - cpu0[0],
        "cpu_system_s": cpu1[1] - cpu0[1],
        "db_bytes": storage["db_bytes"],
        "wal_bytes": storage["wal_bytes"],
        "shm_bytes": storage["shm_bytes"],
    }
    return {
        "archetype": archetype_name,
        "description": proto.description,
        "cells": cells,
        "footprint": footprint,
    }


def _aggregate_level(cells: list[CellResult], level: int) -> dict[str, Any]:
    """Aggregate repeats for one concurrency level: median throughput + p99 band."""
    group = [c for c in cells if c.concurrency == level]
    if not group:
        return {}
    rps = [c.throughput_rps for c in group]
    ops = [c.throughput_ops for c in group]
    p50 = [c.lat_p50_us for c in group]
    p99 = [c.lat_p99_us for c in group]
    p999 = [c.lat_p999_us for c in group]
    errors = sum(c.errors for c in group)
    return {
        "concurrency": level,
        "repeats": len(group),
        "median_rps": median(rps),
        "min_rps": min(rps),
        "max_rps": max(rps),
        "median_ops": median(ops),
        "median_p50_us": median(p50),
        "median_p99_us": median(p99),
        "min_p99_us": min(p99),
        "max_p99_us": max(p99),
        "median_p999_us": median(p999),
        "errors": errors,
        "flagged": errors > 0,
        "total_requests": sum(c.requests for c in group),
    }


# --------------------------------------------------------------------------- #
# Extra measurements
# --------------------------------------------------------------------------- #
def run_durability_compare(
    *, levels: list[int], duration_s: float, warmup_s: float, tenants: int,
    repeats: int, base_seed: int, tmp_root: str,
) -> dict[str, Any]:
    """Same write op at EVENTUAL vs STRICT across the sweep — the durability cost."""

    class _DurabilityArchetype:
        def __init__(self, durability: str) -> None:
            self.name = f"durability_{durability}"
            self.durability = durability

        def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
            return {}

        def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
            ns = f"t:{tenant_id}"
            infra.kv.set(ns, "dur_key", rng.randint(0, 1_000_000), durability=self.durability)
            return 1

    results: dict[str, list[dict[str, Any]]] = {}
    for durability in ("eventual", "strict"):
        proto = _DurabilityArchetype(durability)
        db_path = os.path.join(tmp_root, f"{proto.name}.db")
        infra = _open_infra(db_path)
        cells: list[CellResult] = []
        try:
            for level in levels:
                for r in range(repeats):
                    seed = base_seed + level * 11 + r
                    cell = run_cell(
                        infra, proto, concurrency=level, duration_s=duration_s,
                        warmup_s=warmup_s, tenants=tenants, rng_seed=seed, repeat=r,
                    )
                    cells.append(cell)
                    _log_cell(cell)
        finally:
            infra.close()
        results[durability] = [_aggregate_level(cells, lvl) for lvl in levels]
    return results


def run_tenant_scaling(
    *, tenant_counts: list[int], concurrency: int, duration_s: float,
    warmup_s: float, repeats: int, base_seed: int, tmp_root: str,
) -> dict[str, Any]:
    """read_heavy + multitenant_b2b at varying tenant counts (fixed concurrency)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for arch_name in ("read_heavy_web", "multitenant_b2b"):
        series: list[dict[str, Any]] = []
        for n_tenants in tenant_counts:
            proto = _arch.make_archetype(arch_name)
            db_path = os.path.join(tmp_root, f"tenants_{arch_name}_{n_tenants}.db")
            infra = _open_infra(db_path)
            cells: list[CellResult] = []
            try:
                ctx = proto.setup(infra, n_tenants) or {}
                _arch.set_context(arch_name, ctx)
                for r in range(repeats):
                    seed = base_seed + n_tenants + r
                    cell = run_cell(
                        infra, proto, concurrency=concurrency, duration_s=duration_s,
                        warmup_s=warmup_s, tenants=n_tenants, rng_seed=seed, repeat=r,
                    )
                    cells.append(cell)
                    _log_cell(cell)
            finally:
                if hasattr(proto, "teardown"):
                    try:
                        proto.teardown(infra)
                    except Exception:
                        pass
                _arch.clear_context(arch_name)
                infra.close()
            agg = _aggregate_level(cells, concurrency)
            agg["tenants"] = n_tenants
            series.append(agg)
        out[arch_name] = series
    return out


def run_sustained(
    *, archetype_name: str, concurrency: int, total_s: float, buckets: int,
    tenants: int, base_seed: int, tmp_root: str,
) -> dict[str, Any]:
    """Run one archetype at mid concurrency for total_s, bucketed, with RSS trend."""
    proto = _arch.make_archetype(archetype_name)
    db_path = os.path.join(tmp_root, f"sustained_{archetype_name}.db")
    infra = _open_infra(db_path, start_background=getattr(proto, "needs_background", False))
    sampler = PeakRSSSampler(interval=0.1)
    bucket_s = total_s / buckets
    bucket_results: list[dict[str, Any]] = []
    rss_start = current_rss_bytes()
    try:
        ctx = proto.setup(infra, tenants) or {}
        _arch.set_context(archetype_name, ctx)
        sampler.start(record_series=True)
        for b in range(buckets):
            cell = run_cell(
                infra, proto, concurrency=concurrency, duration_s=bucket_s,
                warmup_s=0.0 if b > 0 else 0.5, tenants=tenants,
                rng_seed=base_seed + b, repeat=b,
            )
            bucket_results.append({
                "bucket": b,
                "rps": cell.throughput_rps,
                "p99_us": cell.lat_p99_us,
                "errors": cell.errors,
                "rss_bytes": current_rss_bytes(),
            })
            _log_cell(cell, prefix=f"  [sustained b{b}] ")
    finally:
        if hasattr(proto, "teardown"):
            try:
                proto.teardown(infra)
            except Exception:
                pass
        _arch.clear_context(archetype_name)
        sampler.stop()
        rss_end = current_rss_bytes()
        infra.close()
    rps_vals = [b["rps"] for b in bucket_results]
    return {
        "archetype": archetype_name,
        "concurrency": concurrency,
        "buckets": bucket_results,
        "rss_start_bytes": rss_start,
        "rss_end_bytes": rss_end,
        "rss_growth_bytes": rss_end - rss_start,
        "peak_rss_bytes": sampler.peak_rss_bytes,
        "rss_available": sampler.available,
        "rps_first": rps_vals[0] if rps_vals else 0.0,
        "rps_last": rps_vals[-1] if rps_vals else 0.0,
        "rps_min": min(rps_vals) if rps_vals else 0.0,
        "rps_max": max(rps_vals) if rps_vals else 0.0,
    }


def run_cold_start(
    *, kv_rows: int, doc_rows: int, tmp_root: str,
) -> dict[str, Any]:
    """Pre-populate, close, then time reopen + first query (recovery at scale)."""
    db_path = os.path.join(tmp_root, "cold_start.db")
    infra = _open_infra(db_path)
    populate_t0 = time.perf_counter()
    # Bulk KV via eventual writes + flush, docs via insert_many batches.
    for i in range(kv_rows):
        infra.kv.set("cold", f"k{i}", {"i": i})
    infra.flush()
    batch = 1000
    coll = "cold:docs"
    for start in range(0, doc_rows, batch):
        n = min(batch, doc_rows - start)
        infra.docs.insert_many(coll, [{"_id": f"d{start + j}", "v": start + j} for j in range(n)])
    infra.flush()
    populate_s = time.perf_counter() - populate_t0
    storage = infra.storage_status()
    infra.close()

    reopen_t0 = time.perf_counter()
    infra2 = _open_infra(db_path)
    reopen_s = time.perf_counter() - reopen_t0

    q_t0 = time.perf_counter()
    _ = infra2.kv.get("cold", f"k{kv_rows - 1}")
    first_kv_query_s = time.perf_counter() - q_t0

    q_t1 = time.perf_counter()
    _ = infra2.docs.find_one(coll, {"_id": f"d{doc_rows - 1}"})
    first_doc_query_s = time.perf_counter() - q_t1
    infra2.close()

    return {
        "kv_rows": kv_rows,
        "doc_rows": doc_rows,
        "populate_s": populate_s,
        "reopen_s": reopen_s,
        "first_kv_query_s": first_kv_query_s,
        "first_doc_query_s": first_doc_query_s,
        "db_bytes": storage["db_bytes"],
        "wal_bytes": storage["wal_bytes"],
    }


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
def _log_cell(cell: CellResult, prefix: str = "  ") -> None:
    flag = "  [FLAGGED: errors]" if cell.flagged else ""
    print(
        f"{prefix}{cell.archetype:<24} c={cell.concurrency:<4} "
        f"rps={cell.throughput_rps:>10,.0f}  ops/s={cell.throughput_ops:>10,.0f}  "
        f"p50={cell.lat_p50_us:>8.1f}us p99={cell.lat_p99_us:>9.1f}us  "
        f"reqs={cell.requests:>7} err={cell.errors}{flag}",
        flush=True,
    )


# --------------------------------------------------------------------------- #
# Output: raw.json, summary.csv, charts, REPORT.md
# --------------------------------------------------------------------------- #
def _bytes_h(n: int | None) -> str:
    if not n:
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    f = float(n)
    for u in units:
        if f < 1024 or u == units[-1]:
            return f"{f:.1f} {u}" if u != "B" else f"{int(f)} {u}"
        f /= 1024
    return f"{f:.1f} TiB"


def write_outputs(out_dir: Path, payload: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_raw_json(out_dir, payload)
    _write_summary_csv(out_dir, payload)
    chart_files: list[str] = []
    if HAVE_MPL:
        chart_files = _write_charts(out_dir, payload)
    else:
        print("  matplotlib unavailable — skipping charts, keeping tables.", flush=True)
    payload["_chart_files"] = chart_files
    _write_report(out_dir, payload)


def _write_raw_json(out_dir: Path, payload: dict[str, Any]) -> None:
    raw = {
        "environment": payload["environment"],
        "config": payload["config"],
        "sweeps": {
            name: {
                "description": s["description"],
                "footprint": s["footprint"],
                "cells": [c.to_dict() for c in s["cells"]],
            }
            for name, s in payload["sweeps"].items()
        },
        "durability_compare": payload.get("durability_compare"),
        "tenant_scaling": payload.get("tenant_scaling"),
        "sustained": payload.get("sustained"),
        "cold_start": payload.get("cold_start"),
    }
    (out_dir / "raw.json").write_text(json.dumps(raw, indent=2, default=str), encoding="utf-8")


def _write_summary_csv(out_dir: Path, payload: dict[str, Any]) -> None:
    with (out_dir / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow([
            "archetype", "concurrency", "repeats", "median_rps", "min_rps", "max_rps",
            "median_ops", "median_p50_us", "median_p99_us", "median_p999_us",
            "min_p99_us", "max_p99_us", "errors", "flagged", "total_requests",
        ])
        for name, s in payload["sweeps"].items():
            levels = sorted({c.concurrency for c in s["cells"]})
            for lvl in levels:
                a = _aggregate_level(s["cells"], lvl)
                w.writerow([
                    name, a["concurrency"], a["repeats"],
                    f"{a['median_rps']:.1f}", f"{a['min_rps']:.1f}", f"{a['max_rps']:.1f}",
                    f"{a['median_ops']:.1f}", f"{a['median_p50_us']:.1f}",
                    f"{a['median_p99_us']:.1f}", f"{a['median_p999_us']:.1f}",
                    f"{a['min_p99_us']:.1f}", f"{a['max_p99_us']:.1f}",
                    a["errors"], a["flagged"], a["total_requests"],
                ])


def _write_charts(out_dir: Path, payload: dict[str, Any]) -> list[str]:
    files: list[str] = []
    # throughput-vs-concurrency + p99-vs-concurrency, one figure per archetype.
    for name, s in payload["sweeps"].items():
        levels = sorted({c.concurrency for c in s["cells"]})
        aggs = [_aggregate_level(s["cells"], lvl) for lvl in levels]
        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4))
        ax1.plot(levels, [a["median_rps"] for a in aggs], marker="o")
        ax1.fill_between(
            levels, [a["min_rps"] for a in aggs], [a["max_rps"] for a in aggs], alpha=0.2
        )
        ax1.set_xscale("log", base=2)
        ax1.set_xlabel("concurrency (threads)")
        ax1.set_ylabel("throughput (req/s)")
        ax1.set_title(f"{name}: throughput vs concurrency")
        ax1.grid(True, alpha=0.3)

        ax2.plot(levels, [a["median_p99_us"] for a in aggs], marker="o", color="tab:red")
        ax2.fill_between(
            levels, [a["min_p99_us"] for a in aggs], [a["max_p99_us"] for a in aggs],
            alpha=0.2, color="tab:red",
        )
        ax2.set_xscale("log", base=2)
        ax2.set_xlabel("concurrency (threads)")
        ax2.set_ylabel("p99 latency (us)")
        ax2.set_title(f"{name}: p99 vs concurrency")
        ax2.grid(True, alpha=0.3)
        fig.tight_layout()
        fn = f"chart_{name}.png"
        fig.savefig(out_dir / fn, dpi=110)
        plt.close(fig)
        files.append(fn)

    # durability bars
    dc = payload.get("durability_compare")
    if dc:
        levels = [row["concurrency"] for row in dc["eventual"]]
        fig, ax = plt.subplots(figsize=(9, 4))
        x = range(len(levels))
        width = 0.4
        ax.bar([i - width / 2 for i in x], [r["median_rps"] for r in dc["eventual"]],
               width, label="EVENTUAL")
        ax.bar([i + width / 2 for i in x], [r["median_rps"] for r in dc["strict"]],
               width, label="STRICT")
        ax.set_xticks(list(x))
        ax.set_xticklabels([str(lv) for lv in levels])
        ax.set_xlabel("concurrency (threads)")
        ax.set_ylabel("kv.set throughput (req/s)")
        ax.set_title("Durability tradeoff: EVENTUAL vs STRICT kv.set")
        ax.legend()
        ax.grid(True, alpha=0.3, axis="y")
        fig.tight_layout()
        fig.savefig(out_dir / "chart_durability.png", dpi=110)
        plt.close(fig)
        files.append("chart_durability.png")

    # tenant scaling line
    ts = payload.get("tenant_scaling")
    if ts:
        fig, ax = plt.subplots(figsize=(9, 4))
        for arch_name, series in ts.items():
            ax.plot([r["tenants"] for r in series], [r["median_rps"] for r in series],
                    marker="o", label=arch_name)
        ax.set_xlabel("tenant count")
        ax.set_ylabel("throughput (req/s)")
        ax.set_title("Tenant scaling (fixed concurrency)")
        ax.legend()
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        fig.savefig(out_dir / "chart_tenant_scaling.png", dpi=110)
        plt.close(fig)
        files.append("chart_tenant_scaling.png")
    return files


# --------------------------------------------------------------------------- #
# REPORT.md generation (from raw data only)
# --------------------------------------------------------------------------- #
HONEST_CAVEATS = """\
## HONEST CAVEATS (read these before citing any number)

These caveats are intrinsic to what pyInfra is and how it was measured. They are
stated up front because the numbers are meaningless without them.

1. **Single machine, single process, Python + GIL.** All figures are in-process
   **library-call latencies**, NOT end-to-end HTTP. There is no network, no
   serialization-over-the-wire, no load balancer, no separate DB process. Do not
   compare these directly to a client-server database's wire throughput.

2. **In-process, not HTTP.** Worker *threads* model in-process web workers sharing
   one `Infra`. A real HTTP deployment adds request parsing, framework overhead,
   and socket I/O on top of these numbers.

3. **Write throughput is bounded by the single orchestrator RLock — by design.**
   Every mutation serializes through one lock; that IS the correctness/ordering
   guarantee. So write-heavy archetypes do NOT scale with concurrency, and the
   saturation knee is **reported, not hidden** — see the per-archetype sweep
   tables and charts where throughput plateaus (and p99 climbs) past the knee.

4. **Workload-mix dependent.** Each archetype is a specific mix of reads/writes
   and durabilities. The exact op mixes and all RNG seeds are disclosed (see
   `archetypes.py` and the config block) so results are reproducible.

5. **Hardware-specific.** Numbers reflect the exact machine in the ENVIRONMENT
   section. They will differ on other hardware.

6. **EVENTUAL numbers are NOT durability guarantees.** EVENTUAL writes are
   memory-first and batched to SQLite later — fast, but data after the last flush
   is lost on a crash. STRICT numbers are the crash-safe ceiling (write-through to
   SQLite WAL before returning). Compare the two in the durability table; never
   quote an EVENTUAL number as a durable-write rate.
"""


def _write_report(out_dir: Path, payload: dict[str, Any]) -> None:
    env = payload["environment"]
    cfg = payload["config"]
    lines: list[str] = []
    a = lines.append

    a("# pyInfra SaaS Benchmark Report")
    a("")
    a(f"_Generated: {env['timestamp_utc']}_  ")
    a(f"_Mode: **{cfg['mode']}**_")
    a("")
    a("Publishable, reproducible, honest metrics for pyInfra under realistic "
      "midsize-SaaS workloads. All numbers below are computed from the raw measured "
      "data in `raw.json` — warmup discarded, percentiles over real samples, errors "
      "counted and flagged.")
    a("")

    # --- Methodology ---
    a("## Methodology")
    a("")
    a("- **Model:** one `Infra` instance serving many namespaced tenants, driven by "
      "N concurrent worker threads (in-process web-worker model).")
    a("- **One request** = one call to an archetype's `request()`, which performs a "
      "fixed mix of REAL infra ops (no no-ops, no sleeps). Op counts feed ops/s.")
    a(f"- **Per cell:** {cfg['concurrency_levels']} worker threads; warmup "
      f"`{cfg['warmup_s']}s` (samples **discarded**), then measure `{cfg['duration_s']}s`.")
    a("- **Throughput** = requests (or ops) divided by the **actual measured "
      "wall-clock window** (excludes warmup and setup).")
    a("- **Latency percentiles** (p50/p90/p99/p99.9/max, in microseconds) are "
      "computed over **every** real per-request sample collected in the window "
      f"({'numpy' if env['have_numpy'] else 'manual nearest-rank'} percentile).")
    a(f"- **Variance:** each cell repeated K={cfg['repeats']}×; we report the "
      "**median** throughput/p99 with a **min–max band**.")
    a("- **Isolation:** fresh temp SQLite DB per archetype; setup runs once, "
      "outside all measured windows; seeded RNG for reproducibility "
      f"(base seed `{cfg['base_seed']}`).")
    a("- **Errors:** counted per cell. **Any cell with >0 errors is FLAGGED** below "
      "and is never silently averaged into a success rate.")
    a("")

    # --- Environment ---
    a("## Environment (captured programmatically)")
    a("")
    a("| Field | Value |")
    a("| --- | --- |")
    a(f"| CPU | {env['cpu_model']} |")
    a(f"| Cores | {env['physical_cores']} physical / {env['logical_cores']} logical |")
    if env.get("cpu_freq_mhz"):
        a(f"| CPU freq (max) | {env['cpu_freq_mhz']:.0f} MHz |")
    a(f"| RAM | {env['total_ram_gib']} GiB |")
    a(f"| OS | {env['os']} {env['os_release']} ({env['os_version']}) |")
    a(f"| Python | {env['python_implementation']} {env['python_version']} "
      f"(GIL enabled: {env['gil_enabled']}) |")
    a(f"| SQLite | {env['sqlite_version']} |")
    a(f"| pyInfra schema | v{env['pyinfra_schema_version']} |")
    a(f"| numpy | {env['numpy_version'] or 'not installed'} |")
    a(f"| psutil | {env['psutil_version'] or 'not installed'} |")
    a(f"| matplotlib | {'yes' if payload.get('_chart_files') else ('installed' if HAVE_MPL else 'not installed')} |")
    a(f"| Build | {env['build_note']} |")
    a("")
    if not env["have_psutil"]:
        a("> NOTE: psutil is unavailable — RSS/CPU/footprint numbers are best-effort "
          "or zero. This is disclosed rather than faked.")
        a("")

    # --- Headline ---
    a("## Headline numbers")
    a("")
    a(_headline_table(payload))
    a("")

    # --- Per-archetype sweeps ---
    a("## Per-archetype concurrency sweeps")
    a("")
    a("Each table shows the **full** sweep (including the saturation knee). "
      "`rps` is median req/s with min–max band; latency columns are median µs.")
    a("")
    for name, s in payload["sweeps"].items():
        a(f"### {name}")
        a("")
        a(f"_{s['description']}_")
        a("")
        levels = sorted({c.concurrency for c in s["cells"]})
        aggs = [_aggregate_level(s["cells"], lvl) for lvl in levels]
        a("| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |")
        a("| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |")
        for ag in aggs:
            flag = " ⚠️FLAGGED" if ag["flagged"] else ""
            a(f"| {ag['concurrency']} | {ag['median_rps']:,.0f} | "
              f"{ag['min_rps']:,.0f}–{ag['max_rps']:,.0f} | {ag['median_ops']:,.0f} | "
              f"{ag['median_p50_us']:,.1f} | {ag['median_p99_us']:,.1f} | "
              f"{ag['median_p999_us']:,.1f} | {ag['errors']}{flag} |")
        a("")
        knee = _saturation_knee(aggs)
        if knee is not None:
            a(f"**Saturation knee:** peak median throughput at concurrency "
              f"**{knee['concurrency']}** ({knee['median_rps']:,.0f} req/s); "
              "throughput plateaus/declines beyond this point (see chart).")
            a("")
        fp = s["footprint"]
        a(f"**Footprint:** peak RSS {_bytes_h(fp['peak_rss_bytes'])} "
          f"({'measured' if fp['peak_rss_available'] else 'psutil unavailable'}), "
          f"CPU {fp['cpu_user_s']:.1f}s user + {fp['cpu_system_s']:.1f}s sys, "
          f"DB {_bytes_h(fp['db_bytes'])} + WAL {_bytes_h(fp['wal_bytes'])}.")
        a("")
        for cf in payload.get("_chart_files", []):
            if cf == f"chart_{name}.png":
                a(f"![{name} charts]({cf})")
                a("")

    # --- Durability ---
    dc = payload.get("durability_compare")
    if dc:
        a("## Durability tradeoff: EVENTUAL vs STRICT (`kv.set`)")
        a("")
        a("Same single-key write at each durability across the sweep. EVENTUAL is "
          "memory-first (fast, lossy on crash up to last flush); STRICT is "
          "write-through to SQLite WAL (crash-safe ceiling).")
        a("")
        a("| concurrency | EVENTUAL rps | EVENTUAL p99 µs | STRICT rps | STRICT p99 µs | EVENTUAL/STRICT |")
        a("| ---: | ---: | ---: | ---: | ---: | ---: |")
        for e, srow in zip(dc["eventual"], dc["strict"]):
            ratio = (e["median_rps"] / srow["median_rps"]) if srow["median_rps"] else 0.0
            flag = " ⚠️" if (e["flagged"] or srow["flagged"]) else ""
            a(f"| {e['concurrency']} | {e['median_rps']:,.0f} | {e['median_p99_us']:,.1f} | "
              f"{srow['median_rps']:,.0f} | {srow['median_p99_us']:,.1f} | {ratio:,.1f}×{flag} |")
        a("")
        if "chart_durability.png" in payload.get("_chart_files", []):
            a("![durability](chart_durability.png)")
            a("")

    # --- Tenant scaling ---
    ts = payload.get("tenant_scaling")
    if ts:
        a("## Tenant scaling (fixed concurrency)")
        a("")
        a("Throughput vs tenant count — surfaces per-tenant namespacing overhead.")
        a("")
        for arch_name, series in ts.items():
            a(f"### {arch_name}")
            a("")
            a("| tenants | median rps | p99 µs | errors |")
            a("| ---: | ---: | ---: | ---: |")
            for row in series:
                flag = " ⚠️" if row["flagged"] else ""
                a(f"| {row['tenants']} | {row['median_rps']:,.0f} | "
                  f"{row['median_p99_us']:,.1f} | {row['errors']}{flag} |")
            a("")
        if "chart_tenant_scaling.png" in payload.get("_chart_files", []):
            a("![tenant scaling](chart_tenant_scaling.png)")
            a("")

    # --- Sustained ---
    sus = payload.get("sustained")
    if sus:
        a("## Sustained stability")
        a("")
        a(f"`{sus['archetype']}` at concurrency {sus['concurrency']} for "
          f"{len(sus['buckets'])} buckets. Checks for throughput drift and memory growth.")
        a("")
        a("| bucket | rps | p99 µs | RSS | errors |")
        a("| ---: | ---: | ---: | ---: | ---: |")
        for b in sus["buckets"]:
            flag = " ⚠️" if b["errors"] else ""
            a(f"| {b['bucket']} | {b['rps']:,.0f} | {b['p99_us']:,.1f} | "
              f"{_bytes_h(b['rss_bytes'])} | {b['errors']}{flag} |")
        a("")
        drift = (sus["rps_last"] - sus["rps_first"]) / sus["rps_first"] * 100 if sus["rps_first"] else 0.0
        a(f"**Throughput drift (last vs first bucket):** {drift:+.1f}%. "
          f"**RSS growth over run:** {_bytes_h(sus['rss_growth_bytes'])} "
          f"({'measured' if sus['rss_available'] else 'psutil unavailable'}).")
        a("")

    # --- Cold start ---
    cs = payload.get("cold_start")
    if cs:
        a("## Cold start (recovery at scale)")
        a("")
        a(f"Pre-populated **{cs['kv_rows']:,} KV** rows + **{cs['doc_rows']:,} docs**, "
          "closed, then reopened.")
        a("")
        a("| metric | value |")
        a("| --- | ---: |")
        a(f"| Populate time | {cs['populate_s']:.2f} s |")
        a(f"| **Reopen (`Infra(db)`) time** | **{cs['reopen_s'] * 1000:.1f} ms** |")
        a(f"| First KV query after reopen | {cs['first_kv_query_s'] * 1_000_000:.1f} µs |")
        a(f"| First doc query after reopen | {cs['first_doc_query_s'] * 1_000_000:.1f} µs |")
        a(f"| DB size | {_bytes_h(cs['db_bytes'])} |")
        a(f"| WAL size | {_bytes_h(cs['wal_bytes'])} |")
        a("")

    # --- Caveats (verbatim from spec intent) ---
    a(HONEST_CAVEATS)
    a("")
    a("---")
    a("")
    a("Raw data: `raw.json` · Summary: `summary.csv`"
      + (" · Charts: `chart_*.png`" if payload.get("_chart_files") else ""))

    (out_dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    # Also drop a copy at benchmarks/REPORT.md (the canonical generated report).
    repo_report = Path(__file__).resolve().parent / "REPORT.md"
    repo_report.write_text("\n".join(lines), encoding="utf-8")


def _saturation_knee(aggs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not aggs:
        return None
    return max(aggs, key=lambda a: a["median_rps"])


def _headline_table(payload: dict[str, Any]) -> str:
    rows = ["| archetype | peak median rps | @ concurrency | best p50 µs | errors total |",
            "| --- | ---: | ---: | ---: | ---: |"]
    for name, s in payload["sweeps"].items():
        levels = sorted({c.concurrency for c in s["cells"]})
        aggs = [_aggregate_level(s["cells"], lvl) for lvl in levels]
        knee = _saturation_knee(aggs)
        best_p50 = min(a["median_p50_us"] for a in aggs) if aggs else 0.0
        total_err = sum(a["errors"] for a in aggs)
        flag = " ⚠️" if total_err else ""
        rows.append(
            f"| {name} | {knee['median_rps']:,.0f} | {knee['concurrency']} | "
            f"{best_p50:,.1f} | {total_err}{flag} |"
        )
    return "\n".join(rows)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_benchmark(args: argparse.Namespace) -> Path:
    levels = args.levels
    duration = args.duration
    warmup = args.warmup
    repeats = args.repeats
    tenants = args.tenants
    base_seed = args.seed

    if args.archetype:
        arch_names = [args.archetype]
    elif args.smoke:
        arch_names = ["read_heavy_web"]
    else:
        arch_names = list(_arch.ARCHETYPE_NAMES)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out) if args.out else (Path(__file__).resolve().parent / "results" / ts)

    # Capture schema version via a throwaway Infra.
    with tempfile.TemporaryDirectory() as d:
        probe = _open_infra(os.path.join(d, "probe.db"))
        schema_version = _schema_version(probe)
        probe.close()
    env = capture_environment(schema_version)

    config = {
        "mode": "smoke" if args.smoke else ("full" if args.full else "custom"),
        "concurrency_levels": str(levels),
        "duration_s": duration,
        "warmup_s": warmup,
        "repeats": repeats,
        "tenants": tenants,
        "base_seed": base_seed,
        "archetypes": arch_names,
        "have_numpy": HAVE_NUMPY,
        "have_psutil": HAVE_PSUTIL,
        "have_matplotlib": HAVE_MPL,
    }

    print("=" * 88, flush=True)
    print(f"pyInfra SaaS benchmark — mode={config['mode']} "
          f"archetypes={arch_names} levels={levels} duration={duration}s "
          f"warmup={warmup}s K={repeats} tenants={tenants}", flush=True)
    print("=" * 88, flush=True)

    payload: dict[str, Any] = {"environment": env, "config": config, "sweeps": {}}

    tmp = tempfile.mkdtemp(prefix="pyinfra-bench-")
    t_start = time.perf_counter()
    try:
        for name in arch_names:
            print(f"\n[sweep] {name}", flush=True)
            payload["sweeps"][name] = run_sweep(
                name, levels=levels, duration_s=duration, warmup_s=warmup,
                tenants=tenants, repeats=repeats, base_seed=base_seed, tmp_root=tmp,
            )

        if args.full:
            extra_levels = [lv for lv in levels if lv <= 64] or levels
            print("\n[durability_compare]", flush=True)
            payload["durability_compare"] = run_durability_compare(
                levels=extra_levels, duration_s=duration, warmup_s=warmup,
                tenants=tenants, repeats=repeats, base_seed=base_seed, tmp_root=tmp,
            )
            print("\n[tenant_scaling]", flush=True)
            payload["tenant_scaling"] = run_tenant_scaling(
                tenant_counts=[100, 500, 1000, 5000], concurrency=16,
                duration_s=duration, warmup_s=warmup, repeats=repeats,
                base_seed=base_seed, tmp_root=tmp,
            )
            print("\n[sustained]", flush=True)
            payload["sustained"] = run_sustained(
                archetype_name="read_heavy_web", concurrency=16, total_s=60.0,
                buckets=10, tenants=tenants, base_seed=base_seed, tmp_root=tmp,
            )
            print("\n[cold_start]", flush=True)
            payload["cold_start"] = run_cold_start(
                kv_rows=100_000, doc_rows=50_000, tmp_root=tmp,
            )
    finally:
        elapsed = time.perf_counter() - t_start
        print(f"\nMeasurement phase done in {elapsed:.1f}s. Writing outputs...", flush=True)
        write_outputs(out_dir, payload)
        # best-effort temp cleanup
        try:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass

    _print_summary(payload, out_dir)
    return out_dir


def _print_summary(payload: dict[str, Any], out_dir: Path) -> None:
    print("\n" + "=" * 88, flush=True)
    print("SUMMARY (median across repeats)", flush=True)
    print("=" * 88, flush=True)
    header = f"{'archetype':<24} {'peak rps':>12} {'@conc':>6} {'best p50us':>11} {'errors':>7}"
    print(header, flush=True)
    print("-" * len(header), flush=True)
    any_flagged = False
    for name, s in payload["sweeps"].items():
        levels = sorted({c.concurrency for c in s["cells"]})
        aggs = [_aggregate_level(s["cells"], lvl) for lvl in levels]
        knee = max(aggs, key=lambda a: a["median_rps"])
        best_p50 = min(a["median_p50_us"] for a in aggs)
        total_err = sum(a["errors"] for a in aggs)
        any_flagged = any_flagged or total_err > 0
        flag = "  ⚠️FLAGGED" if total_err else ""
        print(f"{name:<24} {knee['median_rps']:>12,.0f} {knee['concurrency']:>6} "
              f"{best_p50:>11,.1f} {total_err:>7}{flag}", flush=True)
    print("-" * len(header), flush=True)
    print(f"Results: {out_dir}", flush=True)
    print("  raw.json, summary.csv, REPORT.md"
          + (", chart_*.png" if payload.get("_chart_files") else " (no charts: matplotlib missing)"),
          flush=True)
    if any_flagged:
        print("\n⚠️  One or more cells had errors and are FLAGGED in the report.", flush=True)
    else:
        print("\nNo errors across any cell.", flush=True)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_levels(text: str) -> list[int]:
    return [int(x) for x in text.replace(" ", "").split(",") if x]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="pyInfra SaaS benchmark harness.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true",
                      help="fast sanity run: read_heavy_web, levels [1,8], 2s, K=1.")
    mode.add_argument("--full", action="store_true",
                      help="full sweep + durability/tenant/sustained/cold-start/footprint.")
    p.add_argument("--archetype", help="run a single archetype by name.")
    p.add_argument("--levels", type=_parse_levels, help="concurrency levels, e.g. 1,8,64.")
    p.add_argument("--duration", type=float, help="measured seconds per cell.")
    p.add_argument("--warmup", type=float, help="warmup seconds per cell (discarded).")
    p.add_argument("--repeats", type=int, help="repeats per cell (K).")
    p.add_argument("--tenants", type=int, help="number of tenants.")
    p.add_argument("--seed", type=int, default=20260623, help="base RNG seed.")
    p.add_argument("--out", help="output dir (default benchmarks/results/<timestamp>).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # Apply mode defaults, allowing explicit overrides to win.
    if args.smoke:
        if args.levels is None:
            args.levels = [1, 8]
        if args.duration is None:
            args.duration = 2.0
        if args.warmup is None:
            args.warmup = 0.5
        if args.repeats is None:
            args.repeats = 1
        if args.tenants is None:
            args.tenants = 50
    else:
        if args.levels is None:
            args.levels = DEFAULT_LEVELS
        if args.duration is None:
            args.duration = DEFAULT_DURATION
        if args.warmup is None:
            args.warmup = DEFAULT_WARMUP
        if args.repeats is None:
            args.repeats = DEFAULT_REPEATS
        if args.tenants is None:
            args.tenants = DEFAULT_TENANTS

    run_benchmark(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
