# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:15:08.463305+00:00_  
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
| transactional_commerce | 4,369 | 1 | 109.0 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### transactional_commerce

_E-commerce checkout under `with infra.strict():` — read stock (kv), decrement stock counter, insert an order doc, all crash-safe (STRICT)._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 4,369 | 3,405–5,407 | 13,106 | 109.0 | 629.5 | 19,952.8 | 0 |
| 2 | 3,466 | 3,311–3,546 | 10,398 | 130.8 | 23,659.1 | 27,986.8 | 0 |
| 4 | 3,317 | 3,292–3,356 | 9,952 | 145.3 | 29,032.5 | 33,118.7 | 0 |
| 8 | 2,909 | 2,812–3,281 | 8,728 | 1,420.9 | 34,683.9 | 39,464.0 | 0 |
| 16 | 2,866 | 2,785–3,042 | 8,599 | 2,851.8 | 35,975.8 | 40,036.4 | 0 |
| 32 | 2,781 | 2,721–2,850 | 8,344 | 5,986.4 | 41,942.8 | 45,725.2 | 0 |
| 64 | 2,790 | 2,762–2,954 | 8,369 | 12,338.0 | 52,368.4 | 56,485.2 | 0 |
| 128 | 3,226 | 3,182–3,233 | 9,679 | 46,987.1 | 55,304.8 | 64,257.6 | 0 |
| 256 | 3,413 | 3,233–3,416 | 10,240 | 69,030.1 | 108,692.0 | 111,642.5 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (4,369 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 103.2 MiB (measured), CPU 54.5s user + 53.7s sys, DB 107.9 MiB + WAL 4.0 MiB.

![transactional_commerce charts](chart_transactional_commerce.png)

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