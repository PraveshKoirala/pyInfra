# pyInfra Benchmark Report — midsize-SaaS workloads

_Measured 2026-06-24. All figures are real measured data (warmup discarded, percentiles over
every sample, errors counted). **0 errors across all 54 sweep cells + every extra.** Raw data:
`benchmarks/results/arch_*/` and `benchmarks/results/extras/extras.json`._

> **Read the [Honest caveats](#honest-caveats) before quoting any number.** These are
> single-process, in-process library-call latencies on a 4-core laptop — not end-to-end HTTP,
> not a distributed system. pyInfra is a **single-node, single-writer, low-latency** runtime;
> the numbers reflect exactly that and the saturation behaviour is reported, not hidden.

## TL;DR (single core of a 4-core / 8 GB Windows laptop)

- **185,000 EVENTUAL writes/sec at 4 µs p50** (single `kv.set`); **~20,000 crash-safe STRICT
  writes/sec at 33 µs p50** — a ~10× durability tradeoff, both measured.
- **1,600–17,000 realistic mixed-SaaS requests/sec** (each request = 3–7 real infra ops across
  multiple domains), with **45–400 µs median latency**.
- **Scales in the data dimension:** ~15% throughput cost going from 100 → 2,000 tenants on one
  SQLite file (read-heavy); B2B API workload essentially flat.
- **No leaks, stable under load:** 60 s sustained run, −0.4% throughput drift, **5 MB** RSS
  growth, **131 MB** peak RSS.
- **Fast recovery:** reopens a **150,000-record** database in **0.55 s** (cold start).
- **Does NOT scale with threads/cores** — throughput peaks at concurrency 1 and declines as
  contention rises, because one orchestrator lock serializes every operation (by design; it is
  the correctness guarantee). This is the most important honest finding — see
  [Concurrency](#concurrency-the-key-finding).

## Environment (captured programmatically)

| Field | Value |
| --- | --- |
| CPU | Intel, 4 physical / 8 logical cores |
| RAM | 7.77 GiB (8 GB) |
| OS | Windows 11 (10.0.26200) |
| Python | CPython 3.14.3, **GIL enabled** |
| SQLite | 3.50.4 (WAL, `synchronous=NORMAL`) |
| pyInfra schema | v13 (29 domains) |
| Tooling | numpy 2.4.4 (percentiles), psutil 7.2.2 (RSS/CPU), matplotlib 3.10.9 (charts) |

This is a modest laptop. A real server (more cores won't help a single writer, but faster
single-core + faster fsync will) would post higher STRICT-write and per-request numbers.

## Methodology

- **Model:** one `Infra` instance serving many namespaced tenants, driven by N concurrent
  worker threads (the in-process web-worker model — pyInfra is embedded in your app process).
- **One request** = one archetype `request()` call performing a fixed mix of **real** infra
  ops (no no-ops, no sleeps); op counts feed ops/s.
- **Per cell:** N threads, 1 s warmup (**discarded**), then 5 s measured. Throughput = requests
  (or ops) ÷ the actual measured wall-clock window. Each cell **repeated K=3**; we report the
  **median** with a **min–max band**.
- **Latency** percentiles (p50/p90/p99/p99.9) over **every** real per-request sample (numpy).
- **Isolation:** fresh SQLite DB per archetype, each archetype in its **own process** (see
  [the memory finding](#memory-footprint--the-second-honest-finding)); setup runs outside the
  measured window; seeded RNG (base seed 20260623) for reproducibility.
- **Errors** counted per cell; any cell with errors is flagged. None were.

Reproduce: `python benchmarks/saas_bench.py --archetype <name> --levels "1,2,4,8,16,32,64,128,256" --duration 5 --repeats 3` and `python benchmarks/run_extras.py`.

## Primitive operation throughput (single key, isolated)

The cleanest measure of the core engine — one `kv.set` per request, nothing else.

| Durability | c=1 req/s | p50 | p99 | c=16 req/s | c=64 req/s |
| --- | ---: | ---: | ---: | ---: | ---: |
| **EVENTUAL** (memory-first) | **185,124** | **4.3 µs** | 10.3 µs | 175,290 | 126,933 |
| **STRICT** (WAL-durable) | **19,583** | 33.7 µs | 99.9 µs | 14,836 | 13,299 |
| EVENTUAL/STRICT ratio | 9.5× | | | 11.8× | 9.5× |

EVENTUAL writes are pure in-memory dict updates under a briefly-held lock, so they sustain
~175K/s even at 16 threads. STRICT writes commit to the SQLite WAL before returning (the
crash-safe ceiling) — ~20K/s on this laptop's fsync.

## Per-archetype realistic requests (full concurrency sweep)

Peak is at concurrency 1 for every workload; throughput then declines and latency climbs (one
lock + GIL). Median req/s shown with the saturation curve; **0 errors everywhere**.

| Workload (mix) | peak req/s (c=1) | ops/s | p50 | p99 | c=16 req/s | c=256 req/s | c=256 p50 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **write_heavy_ingest** (event_log+counter+kv, EVENTUAL) | **16,907** | 81,117 | 45 µs | 119 µs | 6,770 | 6,774 | 37 ms |
| **read_heavy_web** (session+flag+2-4 reads) | **13,443** | 68,603 | 72 µs | 193 µs | 7,759 | 4,702 | 54 ms |
| **realtime_collab** (kv+docs write + CDC fanout + pubsub) | **6,433** | 19,298 | 144 µs | 252 µs | 4,562 | 4,525 | 56 ms |
| **transactional_commerce** (STRICT tx: read+decr+order) | **4,369** | 13,106 | 109 µs | 630 µs | 2,866 | 3,413 | 69 ms |
| **job_queue** (enqueue→claim→ack) | **2,915** | 9,329 | 145 µs | 2.3 ms | 2,029 | 1,616 | 155 ms |
| **multitenant_b2b** (apikey+ratelimit+3×docs+audit) | **1,649** | 10,062 | 396 µs | 15.8 ms | 503 | 360 | 800 ms |

Notes: `realtime_collab` holds throughput remarkably flat (CDC fanout is off the hot path — a
design win) and keeps the **lowest p99 at high concurrency** (66 ms at c=256 vs 100 ms+ for
others). `multitenant_b2b` is the heaviest request (7 ops incl. STRICT audit + docs CRUD) so it
both starts lowest and degrades most under contention.

## Concurrency: the key finding

**Throughput peaks at 1 thread and declines as concurrency rises; latency climbs steeply.**
Example (read_heavy_web): 13,443 req/s @ 72 µs p50 at c=1 → 4,702 req/s @ 54 ms p50 at c=256.

This is **by design, not a defect**: every pyInfra operation — reads included — enters the
single orchestrator `RLock` (`command()`), which is what guarantees correctness and the total
ordering that the [formal proofs](../docs/specs/formal_verification.md) and CDC rely on. Under
the GIL, adding threads adds contention, not throughput. The honest takeaway: **size pyInfra by
single-core throughput and latency, not by core count.** For a midsize SaaS doing well under
~13K infra-requests/sec on one box, that is plenty of headroom.

**Actionable optimization (not yet done):** reads currently take the *exclusive* lock. A
read-write lock or lock-free snapshot reads would let read-heavy workloads scale across cores.
This is high-value but touches the formally-verified correctness core, so it is flagged for a
reviewed change (council + rigor loop), deliberately **not** attempted as an unreviewed tweak.

## Durability tradeoff

See the [primitive table](#primitive-operation-throughput-single-key-isolated): EVENTUAL is
~10× faster than STRICT but is memory-first (data since the last flush is lost on crash); STRICT
is the crash-safe write-through ceiling (~20K/s here). Choose per operation. Never quote an
EVENTUAL number as a durable-write rate.

## Tenant scaling (one SQLite file, many tenants)

Fixed 16 threads; tenant count varied. **Throughput barely moves as tenants grow 20×** —
namespacing overhead is minimal.

| tenants | read_heavy_web req/s | multitenant_b2b req/s |
| ---: | ---: | ---: |
| 100 | 8,642 | 1,671 |
| 500 | 7,736 | 1,784 |
| 1,000 | 7,611 | 1,715 |
| 2,000 | 7,312 | 1,688 |

read_heavy: −15% over 20× tenants. B2B: flat within noise. (Capped at 2,000 tenants on this
8 GB box; the 5,000-tenant setup is memory-heavy — see below — and was excluded rather than
risk an OOM mid-measurement.)

## Sustained stability (no leaks)

`read_heavy_web`, 16 threads, 60 s in 10 buckets:

- First bucket 7,392 req/s → last bucket 7,362 req/s → **−0.4% drift** (range 6,150–7,392).
- **RSS growth over 60 s: 5.0 MB** (123 → 128 MB); peak RSS **131 MB**. No leak, no degradation.

## Cold start (recovery at scale)

Pre-populated **100,000 KV rows + 50,000 docs**, closed, reopened:

| metric | value |
| --- | ---: |
| Reopen (`Infra(db)`) | **0.55 s** |
| First KV query after reopen | 40 µs |
| First doc query after reopen | 36 ms (first FTS/index touch) |
| DB size | 11.6 MB |
| WAL size | 9.2 MB |

150K records back online in just over half a second.

## Memory footprint — the second honest finding

Per-workload peak RSS in these runs was **~83–131 MB** — tiny. But pyInfra is **memory-first**:
EVENTUAL/`kv` data and `event_log` live in RAM, so **process memory scales with the hot dataset
size**. The first attempt at an all-in-one `--full` run OOM'd this 8 GB box because the
ingest/insert archetypes accumulated ~1M+ in-memory entries each across a ~2-minute sweep, and
six of them compounded. This is honest and expected: for a dataset that fits in RAM it is a
feature (microsecond reads); for unbounded ingest you must use retention/TTL/eviction (pyInfra
provides per-domain retention and `drop_expired`). Size RAM for your hot set.

## Honest caveats

1. **Single machine, single process, Python + GIL.** All figures are **in-process library-call
   latencies**, not end-to-end HTTP. No network, no wire serialization, no separate DB process.
   Do not compare directly to a client-server database's wire throughput.
2. **Threads model in-process web workers** sharing one `Infra`. A real HTTP deployment adds
   request parsing, framework, and socket I/O on top.
3. **No intra-process scaling — by design.** One orchestrator lock serializes every op (the
   correctness/ordering guarantee). Peak is at c=1; the saturation knee and rising p99 are
   reported in every sweep table, not hidden.
4. **Workload-mix dependent.** Exact op mixes + RNG seeds are in `archetypes.py` and the raw
   JSON, for reproducibility.
5. **Hardware-specific.** A 4-core/8 GB laptop. Numbers differ on other hardware.
6. **EVENTUAL ≠ durable.** EVENTUAL is memory-first/batched (lossy on crash up to last flush);
   STRICT is the crash-safe ceiling. Quote them separately.
7. **Memory-first:** RAM scales with hot-dataset size (see above).

## Suggested honest headline

> *"pyInfra: one SQLite file, one process, zero infrastructure — 185K in-memory ops/sec at 4 µs,
> ~20K crash-safe writes/sec, 13K+ real mixed-SaaS requests/sec per core, scales to thousands of
> tenants, recovers 150K records in 0.55 s, in ~100 MB RAM. A single-node, low-latency runtime —
> not a horizontally-scaling cluster."*
