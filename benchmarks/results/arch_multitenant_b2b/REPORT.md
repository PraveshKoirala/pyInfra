# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:17:52.946041+00:00_  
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
| multitenant_b2b | 1,649 | 1 | 396.4 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### multitenant_b2b

_API SaaS request: validate API key + sliding rate-limit check + docs CRUD (insert/find_one/update_one) + audit record, ~10% webhook send._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 1,649 | 1,187–2,109 | 10,062 | 396.4 | 15,790.5 | 19,511.4 | 0 |
| 2 | 832 | 780–932 | 5,075 | 2,024.0 | 23,210.7 | 26,139.2 | 0 |
| 4 | 581 | 473–645 | 3,540 | 5,448.0 | 33,077.8 | 43,219.0 | 0 |
| 8 | 517 | 504–541 | 3,155 | 13,855.9 | 50,849.8 | 57,928.4 | 0 |
| 16 | 503 | 477–506 | 3,069 | 26,781.4 | 65,995.4 | 69,865.0 | 0 |
| 32 | 463 | 435–466 | 2,827 | 61,264.0 | 102,176.6 | 109,660.8 | 0 |
| 64 | 432 | 425–435 | 2,634 | 155,463.6 | 194,987.4 | 207,817.9 | 0 |
| 128 | 436 | 384–436 | 2,658 | 308,377.2 | 399,953.7 | 421,076.3 | 0 |
| 256 | 360 | 343–420 | 2,198 | 800,219.8 | 1,139,502.1 | 1,208,127.9 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (1,649 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 154.7 MiB (measured), CPU 68.5s user + 80.4s sys, DB 46.9 MiB + WAL 4.0 MiB.

![multitenant_b2b charts](chart_multitenant_b2b.png)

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