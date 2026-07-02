# Roadmap

pyInfra's goal is to let SaaS teams defer external infrastructure for as long as
is reasonable, while preserving clean migration seams for when Redis, Celery,
Temporal, Kafka, Prometheus, or other tools become necessary.

The boundary is explicit:

- single node
- one SQLite database
- one active writer at a time
- one owning Python process per database
- background work happens in threads owned by that process

Do not hide this boundary. Build excellent tooling inside it.

## Product Direction

Position pyInfra as:

> A single-node embedded core-infra runtime for SaaS teams that want
> production-shaped primitives before they need production-shaped external
> infrastructure.

Do not position it as:

> A permanent distributed replacement for Redis, Celery, Temporal, Kafka,
> Prometheus, or a multi-node database.

## Current Strengths

- Core primitives: jobs, scheduler, outbox, idempotency, event log, audit, KV,
  cache, metrics, locks, rate limits.
- Operational controls: health, admin snapshot, admin HTTP, backup,
  checkpoint, vacuum, prune, configured retention, backpressure limits.
- Migration tools: JSONL export/import.
- Worker execution: job workers and outbox workers.
- Benchmarks: mixed stress, focused subsystem benchmarks, scenario capacity,
  crash durability checks.
- Full test suite runs without third-party dependencies.

## Highest-Value Next Steps

### 1. Long-Run Soak Tests

Add scripts that run for 1 hour, 8 hours, and overnight:

- background flushing enabled
- scheduler ticking
- job workers active
- outbox workers active
- retention active
- periodic backup/checkpoint
- repeated recover/verify cycles

Track:

- memory growth
- DB/WAL growth
- throughput stability
- failed/dead jobs
- recovery time after restart
- admin health warnings

### 2. Crash Matrix

Expand `benchmarks/capacity.py --crash-check` into a crash matrix:

- crash during strict transaction
- crash during eventual flush
- crash during backup
- crash during checkpoint
- crash while jobs are claimed
- crash while outbox items are claimed
- crash with background loops running
- crash with worker loops running

Expected results should be documented per durability mode.

### 3. Public API Cleanup

Some operational helpers still reach into domain internals. Replace those with
narrow domain methods:

- export rows
- import records
- admin status summaries
- prune summaries
- queue/outbox counters

Keep `Infra` as orchestration, not a dumping ground for domain-specific logic.

### 4. Admin HTTP Hardening

The admin server is read-only and defaults to localhost, but still needs:

- explicit security docs
- optional bearer token
- request size/time limits
- stable JSON schema
- endpoint tests for errors and query parameters
- no accidental mutation endpoints

Never expose it directly to the public internet without a trusted reverse proxy.

### 5. Import/Export Safety

Improve migration tooling:

- schema version in export files
- dry-run import
- record validation before mutation
- checksum support
- resumable import for large files
- import conflict report
- domain-by-domain migration docs

### 6. Retention Safety

Retention is necessary but dangerous.

Add:

- dry-run prune
- retention summaries before deletion
- optional minimum retention guards
- audit/event deletion warnings
- docs for legal/compliance considerations

### 7. Capacity Reports

Make benchmark output easier to compare:

- JSON reports committed under `benchmarks/results/` when explicitly requested
- historical comparison tool
- hardware/context metadata
- DB size and WAL size over time
- recovery time as data grows

### 8. Optional Admin UI

Build a small local dashboard on top of read-only HTTP endpoints:

- health and warnings
- storage
- queue depths
- dead/failed jobs
- outbox status
- scheduler lag
- background/worker status
- retention/export guidance

Keep it optional and dependency-light.

## Migration Targets

Keep each domain API shaped so it can later map to an external tool.

| pyInfra Domain | Later External Target |
| --- | --- |
| Jobs | Celery, RQ, Dramatiq, Postgres `SKIP LOCKED`, Temporal |
| Scheduler | cloud scheduler, cron service, Temporal schedules |
| Outbox | Postgres outbox, Kafka, NATS, SQS, Pub/Sub |
| Idempotency | Postgres/Redis idempotency store |
| Event Log | Kafka, NATS JetStream, Postgres event table, object storage |
| Audit | compliance DB, append-only object storage, warehouse |
| Metrics | OpenTelemetry, Prometheus, StatsD |
| Rate Limits | Redis/KeyDB |
| KV | Postgres, Redis, config service |
| Locks | Redis, Postgres advisory locks, etcd |

Migration should be possible domain by domain. Avoid APIs that force a
big-bang rewrite.

## Graduation Signals

Recommend external infrastructure when:

- recovery time exceeds deploy/restart tolerance
- backup/checkpoint windows are too long
- DB/WAL size routinely hits configured limits
- retention requirements conflict with product/audit needs
- workers consume too much CPU in the app process
- one SQLite writer cannot keep up with write bursts
- operational team needs multi-node availability
- admin snapshot shows persistent dead/failed work

## Rules For Future Agents

- Preserve the single-node design unless explicitly asked to create another
  backend.
- Do not add distributed semantics by accident.
- Prefer boring SQLite and standard-library Python.
- Add tests before broad refactors.
- Keep benchmark scripts dependency-free.
- Update docs when public API or durability behavior changes.
- If a feature helps defer external infra, also document when to stop deferring.
