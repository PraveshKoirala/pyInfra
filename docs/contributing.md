# Contributing Guide

This project values simple files, local reasoning, and boring correctness.

A contributor should be able to read one domain folder and understand that feature without tracing half the package.

## Development Setup

```powershell
cd C:\Users\prave\Documents\InfraTest
$env:PYTHONPATH = "C:\Users\prave\Documents\InfraTest\src"
$env:PYTHONDONTWRITEBYTECODE = "1"
python -m unittest discover -s tests
python benchmarks\stress.py --scale 1000 --threads 4
python benchmarks\focused.py --case all --scale 1000
python benchmarks\capacity.py --scenario all --customers 1000 --crash-check
python benchmarks\adversarial.py
python benchmarks\soak.py --seconds 30 --rate 100
python benchmarks\crash_loop.py --runs 100 --report .bench\crash-loop.json
python benchmarks\concurrency_torture.py --threads 16 --operations 500
```

No third-party runtime dependencies are required.

## Naming

Canonical public domain names:

```text
infra.cache
infra.kv
infra.jobs
infra.scheduler
infra.outbox
infra.idempotency
infra.event_log
infra.pub_sub
infra.audit
infra.metrics
infra.locks
infra.rate_limits
infra.admin
```

Backward-compatible aliases:

```text
infra.events -> infra.event_log
infra.pubsub -> infra.pub_sub
infra.ratelimits -> infra.rate_limits
```

Use canonical names in docs, tests, and new examples.

## Adding A Domain

1. Create `src/pyInfra/domains/<name>/records.py`.
2. Create `src/pyInfra/domains/<name>/api.py`.
3. Export from `src/pyInfra/domains/<name>/__init__.py`.
4. Add SQLite schema to `persistence/sqlite_store.py` if persistent.
5. Instantiate the domain in `Infra.__init__`.
6. Add it to `flush()` and `flush_status()` if it can be dirty.
7. Add health/admin hooks if useful.
8. Add tests covering memory behavior, durability, flush, recovery, and strict rollback if applicable.
9. Update README and relevant docs.

## Domain Checklist

For every public method:

- Validate inputs before mutation.
- Enter `self._infra._orchestrator.command()` before mutating memory or SQLite.
- Return plain values or immutable dataclass records.
- Never return mutable internal dictionaries or lists.
- Keep persistence helpers private and obvious: `_write_*`, `load_from_sqlite`, `flush`.

For eventual state:

- Publish memory first.
- Mark dirty keys/ids.
- Flush clears dirty markers only after SQLite commit.

For strict state:

- Write SQLite first.
- Publish memory after commit.
- Rollback must not leak staged memory state.

## Tests

Use standard library `unittest`. Keep tests dependency-free.

Test names should describe behavior:

```python
def test_strict_block_rolls_back_outbox(self): ...
def test_eventual_kv_recovers_after_flush(self): ...
```

Use `tests.helpers.temp_folder()` or local `.testdata` helpers for SQLite
databases. Some Windows sandbox environments block SQLite database creation
under the process temp directory.

Background-loop and worker-loop tests must use short intervals, explicit stop/close calls, and `PYTHONDONTWRITEBYTECODE=1` during clean verification.

If a test opens `Infra`, close it before leaving the temp directory. `with Infra(...) as infra:` is preferred for short tests.

## Benchmarks

There are three benchmark layers:

```text
benchmarks/stress.py     mixed smoke/stress workload
benchmarks/focused.py    subsystem-specific throughput checks
benchmarks/capacity.py   scenario/capacity and crash durability checks
benchmarks/adversarial.py safety rail and hostile input checks
benchmarks/soak.py       timed long-running operational soak
benchmarks/crash_loop.py repeated crash matrix proof
benchmarks/concurrency_torture.py threaded invariant checks
```

Use `stress.py` to catch broad regressions, `focused.py` to isolate hot spots,
`capacity.py` to reason about SaaS-shaped workloads, `adversarial.py` for
hostile inputs, and `soak.py` for release confidence.

Capacity numbers must be framed as scenario envelopes, not universal promises.
Always describe workload shape, customer-day definition, payload size, retention,
machine context, and recovery expectations.

## Operational Features

When adding or changing a persistent domain, consider:

- health/admin snapshot visibility
- retention and prune behavior
- export/import behavior
- backpressure limits
- durability/crash expectations
- recovery behavior after process exit
- benchmark coverage

## Migration Philosophy

pyInfra should remain single-node and SQLite-backed, but APIs should look like
the external tools a SaaS might later adopt. The goal is to defer external infra
without trapping business logic.

Examples:

- Jobs can later map to Celery, RQ, Dramatiq, Postgres queues, or Temporal.
- Outbox can later map to Postgres outbox tables, Kafka, SQS, Pub/Sub, or NATS.
- Rate limits can later map to Redis.
- Metrics can later map to OpenTelemetry or Prometheus.
- Event log can later map to Kafka, Postgres event tables, or object storage.
- Audit can later map to dedicated compliance storage.

Keep public APIs stable, explicit, and migration-friendly. Prefer adding
exportable records and small domain methods over hard-coding assumptions into
`Infra`.



