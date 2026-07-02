# InfraTest Specification

## 1. Product Definition

InfraTest is a Python-first infrastructure runtime for small single-node applications. It provides common backend infrastructure primitives through one embedded Python orchestrator, with Python memory as the hot path and SQLite as the durable persistence layer.

Core model:

```text
Python memory is the fast operational state.
SQLite is the durable backing store.
One orchestrator owns all mutable infra state.
Durability is selectable per operation.
```

InfraTest is intended to replace the everyday subset of Redis, Celery/RQ, cron metadata, idempotency tables, audit tables, outbox tables, local event buses, and simple metrics stores that small Python applications commonly assemble by hand.

It is optimized for:

```text
single machine
single primary orchestrator process
low-to-medium traffic
simple deployment
local development parity
minimal operational burden
```

It should feel like importing a Python object, not operating a cluster.

## 2. Design Philosophy

InfraTest should be dead simple to start, very fast on the common path, and reliable when the application explicitly asks for reliability.

Practical principles:

1. Keep the hot path in Python memory.
2. Serialize all state mutation through one orchestrator.
3. Make common operations ergonomic and synchronous from user code.
4. Flush eventual state to SQLite in batches.
5. Provide strict durability barriers for important operations.
6. Prefer understandable semantics over distributed-system generality.
7. Use SQLite as a real transactional database, not just as a dump file.

## 3. Non-Goals

InfraTest must not claim to replace:

```text
Postgres for relational application data
Redis at high scale
Kafka
Temporal
etcd
Consul
Prometheus
S3
Kubernetes
multi-node orchestration
globally replicated storage
large analytics systems
large search systems
```

Positioning: single-node Python-native infra runtime, memory-first, SQLite-persistent, strict when it matters.

## 4. System Model

The application creates one `Infra` object:

```python
from pyInfra import Infra

infra = Infra("app.db")
```

All mutable infrastructure state lives behind this object. Application code must not directly mutate internal dictionaries, queues, locks, schedules, indexes, or persistence buffers.

Command path:

```text
user API call
  -> domain API validation
  -> orchestrator command
  -> serialized mutation
  -> memory state update
  -> dirty tracking or SQLite transaction
  -> callbacks/workers/background effects as appropriate
```

The orchestrator is the only component allowed to mutate runtime state.

## 5. Architecture

```text
Infra
  |-- Orchestrator
  |     |-- command serialization
  |     |-- memory state
  |     |-- dirty tracking
  |     |-- strict transaction barrier
  |     |-- lifecycle coordination
  |
  |-- Persistence
  |     |-- SQLite connection management
  |     |-- migrations
  |     |-- domain loaders
  |     |-- domain flush writers
  |     |-- recovery routines
  |
  |-- Domains
  |     |-- KV
  |     |-- Cache
  |     |-- Jobs
  |     |-- Scheduler
  |     |-- PubSub
  |     |-- Event Log
  |     |-- Outbox
  |     |-- Idempotency
  |     |-- Locks
  |     |-- Rate Limits
  |     |-- Metrics
  |     |-- Audit
  |
  |-- Background Loops
        |-- flush loop
        |-- scheduler loop
        |-- worker runners
        |-- maintenance loop
```

The public API should be namespaced first. Flat convenience aliases can be added after domain APIs stabilize.

## 6. Durability Model

InfraTest supports three durability levels.

### 6.1 Memory

`memory` operations live only in process memory. They are fastest and are lost on process crash or restart.

Use for:

```text
caches
in-process pub/sub
temporary locks
derived counters
request-local coordination
ephemeral state
```

Memory durability must not write to SQLite unless a domain explicitly records aggregate diagnostics.

### 6.2 Eventual

`eventual` operations update memory immediately and flush to SQLite later. This is the default for state where small recent loss is acceptable.

Use for:

```text
non-critical KV
non-critical jobs
sessions
rate-limit counters
metrics rollups
scheduler runtime state
workflow progress where small loss is acceptable
```

Risk: if the process crashes before the next flush, changes since the last flush can be lost. Eventual writes must still be visible to subsequent reads in the same process immediately after the API call returns.

### 6.3 Strict

`strict` operations commit to SQLite before returning success. Memory is updated after the SQLite transaction commits, or staged and published only after commit.

Use for:

```text
billing
payments
orders
webhook inboxes
outbox entries
idempotency keys
audit logs
important jobs
user account changes
security-sensitive state
```

Core rule:

```text
eventual mode: memory first, SQLite later
strict mode: SQLite first, memory after commit
```

Strict operations must not depend on unflushed eventual state. In the MVP, a strict transaction may conservatively flush all dirty domains before opening the SQLite transaction.

## 7. Default Durability By Domain

Recommended defaults:

```text
KV: eventual
Cache: memory
Jobs enqueue: strict by default for safety, configurable to eventual
Job runtime state: eventual, strict transitions available
Scheduler definitions: strict
Scheduler runtime next-run state: eventual
PubSub: memory
Event log: eventual, strict available
Outbox: strict
Idempotency: strict
Locks: memory
Rate limits: eventual
Metrics: eventual
Audit: strict
```

Important intent should default to strict. Derived or replaceable state may default to memory or eventual.

## 8. Runtime Lifecycle

### 8.1 Startup

Startup sequence:

```text
1. Resolve configuration.
2. Open SQLite database.
3. Configure SQLite pragmas.
4. Acquire process ownership marker if enabled.
5. Apply migrations.
6. Load persisted domain state into memory.
7. Drop expired entries.
8. Requeue stale jobs and outbox items.
9. Rebuild in-memory indexes.
10. Start background loops if configured.
11. Mark Infra as ready.
```

Startup should be deterministic. If recovery finds inconsistent durable state, it should either repair it using documented rules or raise a clear startup error.

### 8.2 Runtime

Runtime behavior:

```text
reads usually hit memory
writes enter the orchestrator
memory/eventual writes update memory first
dirty domains flush periodically
strict writes enter SQLite transactions
background loops use the same orchestrator APIs as user code
```

Background loops must not mutate state behind the orchestrator.

### 8.3 Shutdown

Shutdown sequence:

```text
1. Stop accepting new user commands.
2. Allow the active command to finish.
3. Stop scheduler and worker claim loops.
4. Let in-flight worker handlers finish or time out.
5. Flush dirty eventual state.
6. Persist shutdown metadata if needed.
7. Close SQLite connection.
```

`infra.close()` should be idempotent.

## 9. Concurrency Model

The MVP assumes a single orchestrator process. Multiple Python threads or async tasks may call the public API, but all state mutation must be serialized.

Implementation options:

```text
synchronous lock around orchestrator commands
single command queue consumed by orchestrator thread
asyncio lock for async runtime integration
```

Required guarantees:

1. No two commands mutate memory state concurrently.
2. Reads observe a coherent state snapshot for each domain.
3. Strict blocks exclude conflicting mutation while the barrier is active.
4. Background loops cannot race direct API calls.
5. User code cannot obtain mutable references to internal data structures.

## 10. Serialization

MVP recommendation: JSON by default for portability and inspectability. Optional MessagePack can come later for speed and richer types. Pickle must not be the default.

Persisted rows should record serializer name and payload bytes/text.

Serializer interface:

```python
class Serializer:
    name: str

    def dumps(self, value) -> bytes: ...
    def loads(self, data: bytes): ...
```

Values must be JSON-serializable unless a custom serializer is configured.

## 11. Time Handling

All internal timestamps should use UTC Unix time, preferably integer milliseconds.

Rules:

```text
store UTC only
accept datetime, float seconds, int timestamps, and duration strings where useful
normalize at API boundary
do not rely on local timezone for persistence
```

Cron schedules may accept a timezone, but next-run state should store an absolute UTC timestamp.

## 12. Configuration

Constructor shape:

```python
infra = Infra(
    "app.db",
    flush_interval=5.0,
    default_durability="eventual",
    start_background=True,
    serializer="json",
    sqlite_timeout=30.0,
    strict_flush_policy="all",
)
```

Initial configuration fields:

```text
db_path
flush_interval
default_durability
start_background
serializer
sqlite_timeout
sqlite_pragmas
strict_flush_policy
job_claim_timeout
worker_shutdown_timeout
clock
logger
```

Defaults should be useful for a local app without custom setup.

## 13. SQLite Persistence

SQLite is the authoritative durable store.

Recommended pragmas:

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=30000;
```

For strict durability, the project must document the tradeoff between `synchronous=NORMAL` and `synchronous=FULL`. The MVP may use `NORMAL` by default for speed, with an option for stricter fsync behavior.

Migration table:

```sql
CREATE TABLE IF NOT EXISTS infratest_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
```

The schema should be domain-oriented, not a single opaque dump, so users can inspect and recover data with SQLite tools.

## 14. Dirty Tracking and Flush Semantics

Eventual writes mark one or more domains dirty. Dirty tracking should record:

```text
dirty domain name
approximate pending write count
first dirty timestamp
last dirty timestamp
optional changed keys or row ids
```

Flush API:

```python
infra.flush()
infra.flush("kv")
infra.flush("jobs")
infra.flush("metrics")
infra.flush("all")
infra.flush_status()
```

Example status:

```python
{
    "last_flush_at": 1710000000000,
    "dirty_domains": ["kv", "metrics"],
    "pending_writes": 42,
    "running": False,
}
```

Flush guarantees:

1. A successful flush makes all selected dirty state durable as of the flush snapshot.
2. Flush must not block reads longer than necessary.
3. Flush must not publish partially written domain state as durable.
4. Flush failures keep the domain dirty and expose diagnostics.
5. Concurrent eventual writes during a flush are either included or remain dirty for the next flush.

## 15. Strict Transaction Semantics

Usage:

```python
with infra.strict():
    infra.kv.set("orders", order_id, order)
    infra.outbox.enqueue("charge_customer", {"order_id": order_id})
    infra.audit.record("order.created", actor=user_id, resource=order_id)
```

MVP semantics:

```text
1. Enter strict barrier.
2. Stop non-strict mutation from interleaving.
3. Flush dirty eventual domains according to strict_flush_policy.
4. Open SQLite transaction.
5. Stage strict operations.
6. Commit SQLite transaction.
7. Publish committed changes into memory.
8. Exit barrier.
```

If any operation fails before commit, no staged strict memory changes are published. If commit succeeds but memory update fails, the system must recover memory from SQLite or mark itself unhealthy.

Constraints:

1. Strict mode must never read unflushed eventual state as a dependency for committed durable decisions.
2. Strict blocks should be short.
3. Strict blocks should avoid arbitrary slow user code.
4. Nested strict blocks should either reuse the outer transaction or raise a clear error. MVP recommendation: reuse the outer strict context.
5. Domain operations inside a strict block default to strict unless documented otherwise.

## 16. Public API Style

Primary API is namespaced:

```python
infra.kv.set("settings", "theme", "dark")
infra.cache.set("pages", "home", html, ttl=60)
infra.jobs.enqueue("emails", "send_welcome", {"user_id": 123})
infra.pub_sub.publish("user.created", {"user_id": 123})
infra.metrics.incr("requests.total")
```

Top-level aliases may be added later:

```python
infra.set_kv(...)
infra.enqueue(...)
infra.publish(...)
```

Namespaced APIs are preferred because they are easier to document, type, test, and evolve.

## 17. KV Domain

Purpose:

```text
small persistent dictionaries
configuration
feature flags
session-ish state
simple state tables
```

API:

```python
infra.kv.set(namespace, key, value, *, ttl=None, durability=None)
infra.kv.get(namespace, key, default=None)
infra.kv.delete(namespace, key, *, durability=None)
infra.kv.has(namespace, key)
infra.kv.list(namespace, prefix=None, limit=None)
infra.kv.incr(namespace, key, amount=1, *, ttl=None, durability=None)
infra.kv.clear(namespace, *, prefix=None, durability=None)
```

Default durability: `eventual`.

Semantics:

1. `set` replaces the full value for a namespaced key.
2. `ttl` stores an expiration timestamp.
3. Expired values should not be returned by `get`.
4. `list` must return copies or immutable views, never internal references.
5. `incr` requires an integer-compatible current value.

Suggested table:

```sql
CREATE TABLE kv_entries (
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value BLOB NOT NULL,
    serializer TEXT NOT NULL,
    expires_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (namespace, key)
);

CREATE INDEX idx_kv_entries_expires_at ON kv_entries(expires_at);
```

## 18. Cache Domain

Purpose: local application cache, memoized function results, expensive render output, and temporary derived data.

API:

```python
infra.cache.set(namespace, key, value, *, ttl=None)
infra.cache.get(namespace, key, default=None)
infra.cache.delete(namespace, key)
infra.cache.clear(namespace=None)
infra.cache.memoize(namespace, *, ttl=None, key=None)
```

Default durability: `memory`.

Semantics:

1. Cache entries are never required to survive restart.
2. TTL is enforced on read and during maintenance.
3. Memoization keys must be deterministic.
4. Eviction policy is optional for MVP, but max-size hooks should remain possible.

## 19. Jobs Domain

Purpose: lightweight background jobs, single-process task queue, delayed work, and retryable local jobs.

Enqueue API:

```python
job_id = infra.jobs.enqueue(
    queue,
    job_type,
    payload=None,
    *,
    run_at=None,
    delay=None,
    priority=0,
    idempotency_key=None,
    durability=None,
)
```

Worker API:

```python
job = infra.jobs.claim(queue, worker_id="worker-1")
infra.jobs.ack(job.id)
infra.jobs.fail(job.id, error="SMTP timeout", retry=True)
infra.jobs.cancel(job.id)
```

Decorator API:

```python
@infra.jobs.worker("emails", job_type="send_welcome")
def send_welcome(job):
    ...
```

Runner API:

```python
infra.jobs.run_worker("emails", concurrency=4)
infra.jobs.run_workers()
```

Recommended default durability: strict enqueue. Non-critical jobs can opt into eventual enqueue.

Job states:

```text
queued
claimed
succeeded
failed
cancelled
dead
```

Claiming semantics:

1. A claim moves a due queued job to claimed.
2. Claimed jobs record `worker_id`, `claimed_at`, and claim deadline.
3. Startup recovery requeues stale claimed jobs whose deadline expired.
4. `ack` marks a job succeeded.
5. `fail(retry=True)` increments attempts and requeues with backoff if attempts remain.
6. `fail(retry=False)` marks failed or dead.

Suggested table:

```sql
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    queue TEXT NOT NULL,
    job_type TEXT NOT NULL,
    payload BLOB,
    serializer TEXT,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    run_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    idempotency_key TEXT,
    worker_id TEXT,
    claimed_at INTEGER,
    claim_deadline INTEGER,
    last_error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX idx_jobs_claim ON jobs(queue, status, run_at, priority);
CREATE UNIQUE INDEX idx_jobs_idempotency ON jobs(queue, idempotency_key) WHERE idempotency_key IS NOT NULL;
```

## 20. Scheduler Domain

Purpose: cron-like scheduling, interval scheduling, one-time delayed scheduling, and durable schedule definitions.

API:

```python
infra.scheduler.once(name, job_type, payload=None, *, run_at, queue="default", durability=None)
infra.scheduler.every(name, interval, job_type, payload=None, *, queue="default", durability=None)
infra.scheduler.cron(name, cron, job_type, payload=None, *, queue="default", timezone="UTC", durability=None)
infra.scheduler.pause(name)
infra.scheduler.resume(name)
infra.scheduler.delete(name)
infra.scheduler.list()
```

Default durability:

```text
schedule definitions: strict
next-run runtime state: eventual
```

Semantics:

1. A schedule definition is important intent and should survive crashes.
2. Scheduler loop checks due schedules and enqueues jobs.
3. Each schedule should have an idempotent enqueue key per scheduled fire time.
4. Initial missed-run policy: on startup, enqueue at most one missed run per schedule, then advance `next_run`.

## 21. PubSub Domain

Purpose: in-process event fanout, local notifications, and simple decoupling between app components.

API:

```python
infra.pub_sub.publish(topic, payload=None, *, durability=None)
infra.pub_sub.subscribe(topic, handler)
infra.pub_sub.unsubscribe(topic, handler)
```

Default durability: `memory`.

MVP semantics:

1. Subscriptions are in-process callbacks.
2. Publish invokes handlers for the exact topic.
3. Handler failures are isolated and reported.
4. Durable subscriptions are out of scope for MVP.
5. Durable publish may append to the event log, but callback delivery remains best-effort in-process.

## 22. Event Log Domain

Purpose: append-only domain events, local history, debugging, and replayable streams.

API:

```python
event_id = infra.event_log.append(
    stream,
    event_type,
    payload=None,
    *,
    durability=None,
    correlation_id=None,
    causation_id=None,
)

events = infra.event_log.read(stream=None, after_id=None, limit=100)
```

Default durability: `eventual`, strict available.

Semantics:

1. Events are append-only.
2. Event IDs are monotonically sortable.
3. `read` returns events ordered by append position.
4. Strict event append commits before returning.

Suggested table:

```sql
CREATE TABLE events (
    id TEXT PRIMARY KEY,
    position INTEGER NOT NULL UNIQUE,
    stream TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload BLOB,
    serializer TEXT,
    correlation_id TEXT,
    causation_id TEXT,
    created_at INTEGER NOT NULL
);

CREATE INDEX idx_events_stream_position ON events(stream, position);
```

## 23. Outbox Domain

Purpose: reliable side-effect intent for webhooks, emails, payment follow-ups, and external API calls.

API:

```python
outbox_id = infra.outbox.enqueue(
    kind,
    payload,
    *,
    idempotency_key=None,
    run_at=None,
    durability=None,
)

item = infra.outbox.claim(worker_id)
infra.outbox.ack(item.id)
infra.outbox.fail(item.id, error, retry=True)
```

Default durability: `strict`.

Semantics:

1. Outbox enqueue records intent durably before success.
2. External side effects should happen after database commit.
3. Outbox items use claim, ack, fail, retry semantics similar to jobs.
4. Idempotency keys prevent duplicate side-effect intent.

Outbox and jobs may share internal machinery, but the public domain should remain separate because their reliability expectations differ.

## 24. Idempotency Domain

Purpose: prevent duplicate request processing, protect payment and checkout paths, and support client retries.

Context manager API:

```python
with infra.idempotency("checkout", request_id, fingerprint=cart_hash, ttl="24h"):
    create_order()
```

Lower-level API:

```python
infra.idempotency.reserve(namespace, key, fingerprint=None, ttl=None, durability=None)
infra.idempotency.complete(namespace, key, result=None, durability=None)
infra.idempotency.fail(namespace, key, error=None, durability=None)
infra.idempotency.get(namespace, key)
```

Default durability: `strict`.

States:

```text
reserved
completed
failed
expired
```

Semantics:

1. A new key can be reserved.
2. Reusing a completed key returns or exposes the previous result.
3. Reusing a key with a different fingerprint is an error.
4. Reserved keys may expire.
5. Strict idempotency must be safe across process crashes.

## 25. Locks Domain

Purpose: single-process critical sections, temporary leases, and local coordination.

API:

```python
with infra.locks.lock(name, ttl=None):
    ...

lease = infra.locks.acquire(name, ttl=30)
infra.locks.release(name, lease.token)
infra.locks.renew(name, lease.token, ttl=30)
```

Default durability: `memory`.

MVP semantics:

1. Locks are process-local.
2. Lock acquisition returns a lease token.
3. Release requires the matching lease token.
4. TTL expiration allows acquisition by another caller.
5. SQLite/distributed locks are out of scope for MVP.

## 26. Rate Limit Domain

Purpose: simple local API limits, user action limits, and abuse protection for small apps.

API:

```python
allowed = infra.rate_limits.check(namespace, key, *, limit, window)
```

Optional future API:

```python
infra.rate_limits.token_bucket(namespace, key, *, rate, burst)
```

Default durability: `eventual`.

MVP semantics:

1. Fixed-window counters are acceptable for MVP.
2. The operation increments and returns whether the action is allowed.
3. Expired windows are discarded.
4. Values persist eventually so restarts do not fully reset active limits unless memory-only mode is configured.

## 27. Metrics Domain

Purpose: local counters, gauges, timers, queue depth, worker stats, and runtime diagnostics.

API:

```python
infra.metrics.incr(name, amount=1, tags=None)
infra.metrics.gauge(name, value, tags=None)
infra.metrics.observe(name, value, tags=None)
infra.metrics.get(name=None, tags=None)
infra.metrics.snapshot()
```

Default durability: `eventual`.

Semantics:

1. Metrics are buffered in memory.
2. Flush writes rollups, not necessarily every raw observation.
3. Tags must be low-cardinality and serializable.
4. Metrics are for local introspection, not a Prometheus replacement.

## 28. Audit Domain

Purpose: immutable business and security log for important user, system, and administrative actions.

API:

```python
infra.audit.record(
    action,
    *,
    actor=None,
    resource=None,
    payload=None,
    correlation_id=None,
    durability=None,
)
```

Default durability: `strict`.

Semantics:

1. Audit records are append-only.
2. Strict commit is the default.
3. Audit entries should be queryable by action, actor, resource, and time.
4. Deletion should not be part of the normal public API.

## 29. Recovery and Health

Startup recovery is automatic:

```python
infra = Infra("app.db")
```

Manual tools:

```python
infra.recover()
infra.requeue_stale_jobs()
infra.drop_expired()
infra.verify()
```

Health API:

```python
infra.health()
```

Example:

```python
{
    "status": "ok",
    "db_path": "app.db",
    "dirty_domains": [],
    "last_flush_at": 1710000000000,
    "queue_depths": {"emails": 12},
    "background_loops": {
        "flusher": "running",
        "scheduler": "running"
    }
}
```

Recovery responsibilities:

1. Reload persisted state into memory.
2. Drop expired KV/cache/rate-limit/idempotency rows.
3. Requeue stale claimed jobs.
4. Requeue stale outbox claims.
5. Rebuild indexes.
6. Verify schema version compatibility.

## 30. Admin and Introspection

Initial API:

```python
infra.admin.list_queues()
infra.admin.queue_depth(queue)
infra.admin.list_jobs(queue=None, status=None, limit=100)
infra.admin.get_job(job_id)
infra.admin.list_kv_namespaces()
infra.admin.list_topics()
infra.admin.list_schedules()
infra.admin.list_locks()
infra.admin.list_outbox(status=None, limit=100)
infra.admin.list_audit(limit=100)
```

Introspection should be usable before any dashboard exists. Return values should be plain dictionaries, dataclasses, or typed objects that serialize easily.

## 31. Error Handling

Candidate exception hierarchy:

```python
InfraError
ConfigurationError
DurabilityError
SerializationError
StrictTransactionError
ConflictError
NotFoundError
AlreadyExistsError
IdempotencyConflict
JobClaimError
LockNotAcquired
RecoveryError
```

Rules:

1. API validation errors should fail before state mutation.
2. SQLite failures during strict operations must abort the transaction.
3. Flush failures must not clear dirty flags.
4. Handler failures in pub/sub or workers must not corrupt orchestrator state.
5. Errors should include enough context for logs without exposing large payloads by default.

## 32. Observability

InfraTest should expose:

```text
dirty domains
last successful flush
last failed flush
pending writes
queue depths
claimed job count
dead job count
outbox backlog
scheduler due count
SQLite path and pragmas
background loop status
```

Logging should be structured-friendly. The library should accept a standard Python logger or use module-level logging.

## 33. Testing Strategy

The test suite should cover:

```text
domain API semantics
durability modes
strict transaction behavior
flush behavior
startup recovery
TTL expiration
job retry and stale claim recovery
outbox idempotency
idempotency conflicts
serializer behavior
threaded command serialization
shutdown flushing
SQLite migration idempotence
```

Crash simulation tests should include:

1. Write eventual state without flush, restart, confirm possible loss.
2. Write eventual state and flush, restart, confirm recovery.
3. Write strict state, restart, confirm recovery.
4. Crash during claimed job, restart, confirm stale requeue.
5. Crash after outbox enqueue, restart, confirm outbox item remains.

## 34. MVP Scope

Include:

```text
Infra core
SQLite migrations
orchestrator command serialization
durability modes
strict transaction context
flush loop
KV
Cache
Jobs
Scheduler
PubSub callbacks
Event log
Outbox
Idempotency
Locks
Rate limits
Metrics
Audit
recovery
health
basic introspection
```

Avoid:

```text
multi-node support
external worker processes
HTTP API
auth
dashboard
plugin ecosystem
distributed locks
durable pub/sub subscriptions
workflow engine
advanced cron catch-up policies
custom storage backends
```

## 35. Example Usage

```python
from pyInfra import Infra

infra = Infra(
    "app.db",
    flush_interval=5.0,
    default_durability="eventual",
)

infra.kv.set("settings", "theme", "dark")
theme = infra.kv.get("settings", "theme")

infra.cache.set("pages", "home", "<html>...</html>", ttl=60)
infra.metrics.incr("requests.total")

infra.pub_sub.subscribe("user.created", lambda event: print(event.payload))
infra.pub_sub.publish("user.created", {"user_id": 123})

infra.jobs.enqueue("emails", "send_welcome", {"user_id": 123})

@infra.jobs.worker("emails", job_type="send_welcome")
def send_welcome(job):
    print("Sending welcome email", job.payload)

with infra.strict():
    infra.kv.set("orders", "order_123", {"amount": 49.99})
    infra.idempotency.reserve("checkout", "req_abc")
    infra.outbox.enqueue("charge_customer", {"order_id": "order_123"})
    infra.audit.record(
        "order.created",
        actor="user:123",
        resource="order:order_123",
    )

infra.flush()
infra.close()
```

## 36. Key Invariants

The implementation must preserve these invariants:

1. Only the orchestrator mutates memory state.
2. Normal writes are visible immediately in memory.
3. Eventual writes become durable only after successful flush.
4. Strict writes return only after SQLite commit.
5. Strict blocks act as durability barriers.
6. Strict operations do not depend on unflushed eventual state.
7. App code cannot mutate internal data structures directly.
8. Shutdown attempts to flush dirty eventual state.
9. Recovery can rebuild memory state from SQLite.
10. Background loops use orchestrator commands.
11. Flush failures keep dirty state marked dirty.
12. Domain APIs expose simple Python values and typed records.

## 37. MVP Decisions

The following decisions are accepted for the first implementation unless later evidence forces a change.

### 37.1 Package Name

Working package name: `pyInfra`.

Rationale:

```text
short
Python-import friendly
matches the project folder
can be renamed before publishing if branding changes
```

The public import target for the MVP is:

```python
from pyInfra import Infra
```

### 37.2 API Shape

The MVP uses a namespaced API first:

```python
infra.kv.set(...)
infra.jobs.enqueue(...)
infra.scheduler.every(...)
infra.outbox.enqueue(...)
```

Flat aliases are deferred. They may be added later as convenience wrappers, but the internal implementation and documentation should be organized around domains.

### 37.3 Sync And Async

The MVP is sync-first.

Rules:

1. Public domain APIs are ordinary synchronous Python methods.
2. Worker execution may use threads for concurrency.
3. Async adapters can be added later without changing core semantics.
4. Async user handlers are not required in the MVP.

Rationale: a sync-first API is easier to reason about, easier to test, and works naturally in scripts, Flask, Django, and FastAPI threadpool paths. The orchestrator design should not prevent a future async facade.

### 37.4 Durability Defaults

Use subsystem-specific durability defaults.

Accepted defaults:

```text
KV: eventual
Cache: memory
Jobs enqueue: strict
Job runtime state: eventual
Scheduler definitions: strict
Scheduler runtime state: eventual
PubSub: memory
Event log: eventual
Outbox: strict
Idempotency: strict
Locks: memory
Rate limits: eventual
Metrics: eventual
Audit: strict
```

The global `default_durability` remains available as a fallback but should not obscure domain-level safety choices.

### 37.5 Strict Transaction Policy

The MVP strict barrier flushes all dirty domains before opening the strict SQLite transaction.

Rationale:

```text
simple to implement
simple to explain
prevents strict work from depending on unflushed eventual state
can be optimized later with domain-aware dependency tracking
```

Nested strict blocks reuse the outer strict context. They do not open independent nested SQLite transactions in the MVP.

Strict blocks may contain normal Python code, but documentation should strongly discourage slow network calls, blocking I/O, and long-running computation inside the block.

### 37.6 Serialization

JSON is the MVP default serializer.

Rules:

1. Built-in persistence uses JSON-compatible values by default.
2. Rows store serializer name alongside payload.
3. MessagePack can be added as an optional serializer later.
4. Pickle is not a default serializer.

Rationale: JSON makes SQLite data inspectable, portable, and easier to recover manually.

### 37.7 Value Objects

Domain APIs should return typed records for infrastructure-owned entities and plain copied values for user-owned payloads.

Examples:

```text
KV get: returns the stored user value
Cache get: returns the stored user value
Job claim: returns a Job record
Outbox claim: returns an OutboxItem record
Event read: returns Event records
Audit list: returns AuditRecord records
Health: returns a plain dictionary
```

Records may be dataclasses or frozen dataclasses in the MVP. They should serialize cleanly to dictionaries.

### 37.8 Worker Model

The MVP supports same-process workers only.

Accepted model:

```text
workers run inside the owning process
state transitions go through the orchestrator
thread-based concurrency is acceptable for sync handlers
external worker processes are deferred
```

This keeps the system aligned with the single-node, single-orchestrator model.

### 37.9 Scheduler And Cron

Interval and one-time schedules are core MVP features. Cron support may use an optional dependency if the implementation cost of a correct parser is not worth owning.

Rules:

1. `schedule_once` and `schedule_every` are required for MVP.
2. `schedule_cron` is included if a small, reliable dependency is acceptable.
3. Cron timezone handling must normalize next-run timestamps to UTC.
4. Cron support should fail clearly if the optional dependency is unavailable.

### 37.10 PubSub

The MVP supports callback-based in-process pub/sub only.

Rules:

1. Exact topic matching only.
2. Sync handlers only.
3. Handler failures are isolated and logged or surfaced through diagnostics.
4. Durable subscriptions are deferred.
5. Iterator-based and async subscriptions are deferred.

### 37.11 Event Log

The event log is a first-class MVP domain.

Rationale:

```text
useful on its own
supports durable-ish publish paths
supports audit-adjacent local history
provides a foundation for replay and debugging
```

It should remain separate from audit because audit has stricter immutability and business/security semantics.

### 37.12 SQLite Mode

Default SQLite mode:

```text
journal_mode=WAL
synchronous=NORMAL
foreign_keys=ON
busy_timeout=30000
```

Expose a configuration option for stricter durability using `synchronous=FULL`.

## 38. Remaining Open Questions

These questions should be resolved during the first implementation spike and benchmark pass.

1. What exact SQLite schema should metrics rollups use? Whatever makes the most sense.
2. What threshold should docs recommend before moving application data from KV into real application tables? Whatever makes the most sense.
3. Should `schedule_cron` ship in the core install or behind an optional extra such as `pyInfra[cron]`? Whatever makes the most sense. (This is initially being tested in windows).
4. What is the initial retry/backoff policy for jobs and outbox items? Whatever makes the most sense.
5. Should job history be retained forever by default, compacted, or TTL-pruned? Whatever makes the most sense.
6. What should the default maximum payload size be, if any? Whatever makes the most sense.
7. Should the orchestrator use a simple lock first or a command queue from day one? This is to be used in production, so accordingly.
8. What benchmark targets define "super fast" for common operations? We'll decide a benchmark later.

## 39. Initial Implementation Plan

The first implementation should build the smallest vertical slice that proves the architecture.

Recommended order:

1. Core package skeleton, configuration, clock, serializer, and exceptions.
2. SQLite connection management, pragmas, and migrations.
3. Orchestrator serialization, lifecycle, dirty tracking, and flush plumbing.
4. KV domain with memory, eventual, strict, TTL, flush, and recovery.
5. Strict transaction context with all-domain flush barrier.
6. Jobs domain with strict enqueue, claim, ack, fail, retry, and stale recovery.
7. Outbox and idempotency, sharing job-like mechanics where appropriate.
8. Scheduler for once/every schedules.
9. PubSub callbacks and event log append/read.
10. Metrics, rate limits, locks, audit, health, and admin introspection.

The first milestone should prove these flows end to end:

```text
eventual KV write -> immediate read -> flush -> restart -> recovered read
strict KV write -> restart -> recovered read
strict block with KV + outbox + audit -> one SQLite transaction
job enqueue -> claim -> ack
claimed job crash simulation -> startup requeue
idempotency reserve -> duplicate request conflict
```

## 40. Current Product Positioning

```text
Single-node Python-native infra runtime.
Memory-first for speed.
SQLite-backed for persistence.
Strict when it matters.
Operationally boring by design.
```

InfraTest should make the simple path extremely small while keeping the important path correct.


