# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:06:05.272354+00:00_  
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
| read_heavy_web | 13,443 | 1 | 72.0 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### read_heavy_web

_Content/social read path: validate session + check a flag + 2-4 kv/doc reads, with ~10% chance of a small counter incr or eventual kv.set. ~90% read._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 13,443 | 13,152–13,728 | 68,603 | 72.0 | 193.2 | 331.2 | 0 |
| 2 | 10,400 | 10,376–10,432 | 53,048 | 97.0 | 1,232.8 | 1,405.6 | 0 |
| 4 | 9,299 | 9,246–9,320 | 47,410 | 116.0 | 2,298.5 | 3,376.5 | 0 |
| 8 | 8,029 | 6,117–8,397 | 40,954 | 1,137.1 | 4,143.9 | 5,828.5 | 0 |
| 16 | 7,759 | 7,248–7,805 | 39,568 | 1,486.3 | 6,726.5 | 8,183.1 | 0 |
| 32 | 5,037 | 4,171–7,294 | 25,647 | 6,259.7 | 16,721.0 | 51,650.8 | 0 |
| 64 | 4,895 | 4,493–4,972 | 24,954 | 13,017.1 | 23,399.7 | 26,863.1 | 0 |
| 128 | 4,865 | 4,816–4,882 | 24,802 | 26,311.6 | 41,356.9 | 46,354.4 | 0 |
| 256 | 4,702 | 4,567–4,718 | 24,004 | 54,037.2 | 83,752.5 | 94,209.4 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (13,443 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 97.1 MiB (measured), CPU 114.9s user + 66.6s sys, DB 1.1 MiB + WAL 4.0 MiB.

![read_heavy_web charts](chart_read_heavy_web.png)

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