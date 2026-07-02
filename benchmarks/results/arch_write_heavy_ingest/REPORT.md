# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:08:50.359436+00:00_  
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
| write_heavy_ingest | 16,907 | 1 | 45.5 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### write_heavy_ingest

_Analytics/logging ingest: event_log.append + counter incr + 2-3 eventual kv.set, with ~30% chance of a read. ~70% write (EVENTUAL durability)._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 16,907 | 15,524–18,411 | 81,117 | 45.5 | 119.3 | 3,623.9 | 0 |
| 2 | 12,472 | 10,570–13,266 | 59,878 | 63.9 | 1,213.2 | 5,861.3 | 0 |
| 4 | 8,819 | 7,723–9,043 | 42,367 | 93.6 | 2,423.3 | 13,505.6 | 0 |
| 8 | 7,354 | 6,590–7,443 | 35,294 | 1,165.6 | 4,715.0 | 15,695.5 | 0 |
| 16 | 6,770 | 5,900–6,889 | 32,475 | 2,216.5 | 14,800.7 | 19,215.3 | 0 |
| 32 | 7,266 | 6,876–7,278 | 34,830 | 4,922.8 | 12,211.9 | 22,000.2 | 0 |
| 64 | 6,362 | 6,235–6,981 | 30,530 | 8,831.5 | 19,887.5 | 55,021.5 | 0 |
| 128 | 7,049 | 6,901–7,093 | 33,883 | 17,792.3 | 28,412.7 | 46,808.3 | 0 |
| 256 | 6,774 | 6,627–6,797 | 32,522 | 37,433.5 | 56,690.8 | 71,860.9 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (16,907 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 937.8 MiB (measured), CPU 99.6s user + 78.3s sys, DB 249.9 MiB + WAL 254.7 MiB.

![write_heavy_ingest charts](chart_write_heavy_ingest.png)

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