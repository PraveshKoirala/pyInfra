# Spec: pyInfra SaaS benchmark suite (publishable, honest metrics)

**Status:** FROZEN. Goal: measure pyInfra under realistic midsize-SaaS workloads and produce
**publishable, reproducible, TRUTHFUL** metrics. North Star applies: full methodology
disclosure, percentiles not averages, report the saturation curve (not just peak), variance
bands, and explicit caveats. NEVER cherry-pick or inflate.

## What pyInfra is (frames honest measurement)
Single-process, single-node; one orchestrator RLock serializes ALL mutations; reads are
in-memory (GIL-bound but cheap); EVENTUAL writes are memory+batched; STRICT writes hit SQLite
(WAL, synchronous=NORMAL). So: reads scale, writes are serialized by design (that IS the
correctness guarantee). The benchmark must surface this honestly — including the write
saturation knee — not hide it.

## Model: multi-tenant single instance (the real deployment)
"Hundreds of midsize SaaS" = ONE Infra serving many tenants (namespaced data), driven by N
concurrent worker threads (modeling in-process web workers). Threads (not processes) is the
faithful model: pyInfra is used in-process by a threaded server sharing one Infra. Also include
a secondary "N independent Infra instances in one process" variant to show the
many-small-apps-on-one-box story.

## Workload archetypes (`benchmarks/archetypes.py`)
Each archetype = `def request(infra, tenant_id, rng) -> int` performing ONE request's worth of
real infra ops; returns the op count. Use the REAL API (verify signatures from src first). Mixes:

1. **read_heavy_web** (content/social): per request — sessions.get (validate) + flags.is_enabled
   + 2–4 kv.get/docs.find_one + ~10% chance counters.incr or kv.set(eventual). ~90% read.
2. **write_heavy_ingest** (analytics/logging): event_log.append + counters.incr + kv.set(eventual)
   ×2–3 + ~30% a read. ~70% write (EVENTUAL).
3. **job_queue** (background processing): jobs.enqueue then claim+ack (simulate worker drain);
   include outbox.enqueue occasionally. Measures queue round-trip.
4. **transactional_commerce** (e-commerce): a `with infra.strict():` block — read stock (kv/docs),
   decrement counter, docs.insert(order) — guarded by idempotency. STRICT durability.
5. **multitenant_b2b** (API SaaS): apikeys.validate + rate_limits.check_sliding + docs CRUD
   (insert/find_one/update_one) + audit.record + ~10% webhooks.send. Mixed durability.
6. **realtime_collab** (live app): a CDC subscriber active; frequent small kv.set + docs.update_one
   + pub_sub.publish; measures write+fanout under an active change feed.

Each archetype gets a `setup(infra, tenants)` to pre-create sessions/api-keys/seed docs so the
measured loop does real work (no first-call setup cost inside the measured window).

## Runner (`benchmarks/saas_bench.py`)
- `run_cell(infra, archetype, *, concurrency, duration_s, warmup_s, tenants, rng_seed) -> CellResult`:
  spawn `concurrency` worker threads; each loops: pick a random tenant, time one `request()` with
  `time.perf_counter()`, append latency (seconds) to a thread-local list; honor a warmup phase
  (discard those samples) then measure for `duration_s`. Aggregate: total requests, total ops,
  throughput (req/s and ops/s) = counts / wall-measure-window, and latency percentiles.
- **Percentiles**: collect ALL measured latencies; use numpy for p50/p90/p99/p99.9/max if
  available, else a correct manual nearest-rank percentile. Report in microseconds/ms.
- **Concurrency sweep**: levels = [1, 2, 4, 8, 16, 32, 64, 128, 256]. For each archetype × level,
  run a cell. Produces throughput + latency curves and the saturation knee.
- **Variance**: repeat each cell K=3 times; report median throughput and p99 with min–max band
  (or stddev). This is what makes it publishable — not a single lucky run.
- **Isolation**: fresh temp DB per archetype (or per sweep); `start_background=True` where the
  archetype needs flush/scheduler; close + delete between archetypes. Seed RNG for reproducibility.

### Extra measurements
- **durability_compare**: same write op at EVENTUAL vs STRICT across the sweep → the durability/
  throughput tradeoff table.
- **tenant_scaling**: read_heavy + multitenant_b2b at tenants ∈ [100, 500, 1000, 5000], fixed
  concurrency → throughput vs tenant count (shows namespacing overhead).
- **sustained**: one archetype at a mid concurrency for 60s → throughput stability over time
  (10×6s buckets) + check for degradation/leak (RSS trend).
- **cold_start**: pre-populate a DB (e.g., 100k kv + 50k docs), close, then time `Infra(db)` open
  and first query → recovery-at-scale.
- **footprint**: peak RSS (psutil), CPU time, final DB + WAL size per archetype run.

## Environment capture (`benchmarks/_stats.py`)
Capture and embed in the report: CPU model + physical/logical cores (psutil/platform), total RAM,
OS + version, Python version, pyInfra schema version, SQLite version, timestamp, git-less build
note. Honest hardware disclosure is mandatory for publishable numbers.

## Output
- `benchmarks/results/<timestamp>/` : `raw.json` (every cell, every repeat), `summary.csv`,
  and PNG charts (matplotlib if available; else skip charts, keep tables) — throughput-vs-
  concurrency and p99-vs-concurrency per archetype, durability bars, tenant-scaling line.
- `benchmarks/REPORT.md` (generated): methodology, environment, headline numbers, per-archetype
  sweep tables (throughput median + p50/p99/p99.9 + band), durability table, tenant-scaling,
  sustained stability, cold-start, footprint, and a prominent **HONEST CAVEATS** section.

## Honest caveats (must be in REPORT.md, prominent)
- Single machine, single process, Python 3.14 + GIL; numbers are in-process library-call
  latencies, NOT end-to-end HTTP (no network/serialization-over-the-wire).
- Threads model in-process web-worker concurrency; write throughput is bounded by the single
  orchestrator RLock — by design (it's how correctness/ordering is guaranteed). The saturation
  knee is reported, not hidden.
- Workload-mix dependent; exact mixes + seeds disclosed for reproducibility.
- Hardware-specific; full env disclosed. EVENTUAL numbers ≠ durability guarantees (they're
  memory-first); STRICT numbers are the crash-safe ceiling.

## Gates / acceptance
- A SMOKE run (`--smoke`: 1 archetype, levels [1,8], duration 2s, K=1) completes and writes a
  valid report in < ~60s, with sane numbers (read_heavy req/s >> write_heavy STRICT req/s).
- The harness itself must be honest: warmup discarded, measured window timed correctly,
  percentiles computed over real samples, errors counted (a cell with errors is flagged, not
  silently averaged away). `ruff` clean on the new files.
- The orchestrator (me) reviews the harness for methodology honesty BEFORE running the full
  sweep, then runs the full sweep (background, possibly long) ×multiple for variance, and writes
  the final publishable report from the raw data.

Deps (benchmark-only, install as needed): `numpy` (percentiles), `psutil` (RSS/CPU/env),
`matplotlib` (charts). All optional — harness degrades gracefully (manual percentile, best-effort
RSS, tables-without-charts) if any is missing, and says so in the report.
