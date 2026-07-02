# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:20:40.065059+00:00_  
_Mode: **custom**_

Publishable, reproducible, honest metrics for pyInfra under realistic midsize-SaaS workloads. All numbers below are computed from the raw measured data in `raw.json` — warmup discarded, percentiles over real samples, errors counted and flagged.

## Methodology

- **Model:** one `Infra` instance serving many namespaced tenants, driven by N concurrent worker threads (in-process web-worker model).
- **One request** = one call to an archetype's `request()`, which performs a fixed mix of REAL infra ops (no no-ops, no sleeps). Op counts feed ops/s.
- **Per cell:** [1, 2, 4, 8, 16, 32, 64, 128, 256] worker threads; warmup `1.0s` (samples **discarded**), then measure `5.0s`.
- **Throughput** = requests (or ops) divided by the **actual measured wall-clock window** (excludes warmup and setup).
- **Latency percentiles** (p50/p90/p99/p99.9/max, in microseconds) are computed over **every** real per-request sample collected in the window (numpy percentile).
- **Variance:** each cell repeated K=3×; we report the **median** throughput/p99 with a **min–max band**.
- **Isolation:** fresh temp SQLite DB per archetype; setup runs once, outside all measured windows; seeded RNG for reproducibility (base seed `20260623`).
- **Errors:** counted per cell. **Any cell with >0 errors is FLAGGED** below and is never silently averaged into a success rate.

## Environment (captured programmatically)

| Field | Value |
| --- | --- |
| CPU | Intel64 Family 6 Model 140 Stepping 1, GenuineIntel |
| Cores | 4 physical / 8 logical |
| CPU freq (max) | 2803 MHz |
| RAM | 7.77 GiB |
| OS | Windows 11 (10.0.26200) |
| Python | CPython 3.14.3 (GIL enabled: True) |
| SQLite | 3.50.4 |
| pyInfra schema | v13 |
| numpy | 2.4.4 |
| psutil | 7.2.2 |
| matplotlib | yes |
| Build | git-less build (no VCS metadata captured) |

## Headline numbers

| archetype | peak median rps | @ concurrency | best p50 µs | errors total |
| --- | ---: | ---: | ---: | ---: |
| realtime_collab | 6,433 | 1 | 143.7 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### realtime_collab

_Live collaborative app with an ACTIVE CDC subscriber: frequent small kv.set + docs.update_one + pub_sub.publish. Measures write+fanout cost with the change feed running._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 6,433 | 6,317–6,577 | 19,298 | 143.7 | 252.2 | 889.4 | 0 |
| 2 | 5,958 | 4,462–6,181 | 17,875 | 155.8 | 1,359.1 | 4,560.6 | 0 |
| 4 | 4,975 | 4,256–5,016 | 14,924 | 206.6 | 3,167.9 | 6,693.6 | 0 |
| 8 | 4,578 | 4,366–4,584 | 13,733 | 1,569.0 | 4,823.0 | 8,511.9 | 0 |
| 16 | 4,562 | 4,362–4,676 | 13,685 | 4,230.8 | 8,798.3 | 10,576.3 | 0 |
| 32 | 4,435 | 4,119–4,613 | 13,305 | 7,031.2 | 11,617.7 | 17,632.1 | 0 |
| 64 | 4,826 | 4,659–5,120 | 14,477 | 12,841.7 | 18,517.3 | 21,336.9 | 0 |
| 128 | 5,043 | 4,992–5,094 | 15,128 | 25,008.0 | 30,743.7 | 31,700.7 | 0 |
| 256 | 4,525 | 4,096–4,557 | 13,575 | 56,357.4 | 66,162.4 | 66,565.6 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (6,433 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 101.5 MiB (measured), CPU 110.0s user + 79.3s sys, DB 404.0 KiB + WAL 3.9 MiB.

![realtime_collab charts](chart_realtime_collab.png)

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


---

Raw data: `raw.json` · Summary: `summary.csv` · Charts: `chart_*.png`