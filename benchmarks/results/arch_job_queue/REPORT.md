# pyInfra SaaS Benchmark Report

_Generated: 2026-06-25T14:12:21.804666+00:00_  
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
| job_queue | 2,915 | 1 | 145.3 | 0 |

## Per-archetype concurrency sweeps

Each table shows the **full** sweep (including the saturation knee). `rps` is median req/s with min–max band; latency columns are median µs.

### job_queue

_Background processing: enqueue a job then claim + ack it (worker-drain round-trip), with ~20% chance of an outbox enqueue. Measures queue RTT._

| concurrency | median rps | rps band (min–max) | median ops/s | p50 µs | p99 µs | p99.9 µs | errors |
| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| 1 | 2,915 | 2,490–3,964 | 9,329 | 145.3 | 2,312.2 | 25,356.1 | 0 |
| 2 | 2,189 | 2,174–2,191 | 6,997 | 212.0 | 26,869.8 | 30,115.4 | 0 |
| 4 | 2,134 | 2,077–2,147 | 6,829 | 280.3 | 29,463.9 | 32,675.8 | 0 |
| 8 | 1,461 | 1,357–1,474 | 4,673 | 3,565.6 | 39,476.1 | 46,373.5 | 0 |
| 16 | 2,029 | 1,791–2,041 | 6,501 | 4,490.6 | 34,055.4 | 60,188.1 | 0 |
| 32 | 1,653 | 1,401–1,718 | 5,297 | 11,673.5 | 51,609.4 | 58,379.6 | 0 |
| 64 | 1,679 | 1,437–1,691 | 5,368 | 45,940.5 | 79,054.9 | 107,126.0 | 0 |
| 128 | 1,404 | 1,205–1,560 | 4,499 | 86,394.6 | 173,751.8 | 222,309.1 | 0 |
| 256 | 1,616 | 1,154–1,733 | 5,171 | 154,875.4 | 233,698.4 | 243,712.4 | 0 |

**Saturation knee:** peak median throughput at concurrency **1** (2,915 req/s); throughput plateaus/declines beyond this point (see chart).

**Footprint:** peak RSS 362.6 MiB (measured), CPU 52.5s user + 60.5s sys, DB 81.6 MiB + WAL 12.4 MiB.

![job_queue charts](chart_job_queue.png)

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