# Architecture

pyInfra is built around one rule: all mutable runtime state lives behind one `Infra` object.

```text
user code
  -> domain API
  -> orchestrator lock
  -> memory state
  -> optional SQLite write or later flush
```

## Package Layout

```text
src/pyInfra/
  infra.py                 top-level object and lifecycle helpers
  config.py                constructor config and validation
  durability.py            memory/eventual/strict constants
  serializer.py            JSON serializer
  strict.py                strict transaction context
  orchestrator.py          serialized command lock
  persistence/sqlite_store.py
                           SQLite connection, pragmas, schema
  admin_server.py           optional read-only admin HTTP server
  background.py             flush/scheduler/recovery background loops
  workers.py                explicit job and outbox worker loops
  domains/<domain>/api.py  domain behavior
  domains/<domain>/records.py
                           immutable records returned by that domain
```

Each domain should be understandable by reading its own `api.py` and `records.py`. Cross-domain calls are allowed only when the product concept needs them. For example, Scheduler calls Jobs, and PubSub can append to Event Log.

Workflows are intentionally lightweight durable execution. A workflow run stores
named step results as checkpoints. Reaching an already completed step returns
the stored result instead of re-running user code. Sleep and await-event state
are persisted so application code can resume explicitly after restart.

## Runtime Lifecycle

Startup:

1. `Infra(...)` validates config.
2. SQLite opens and migrations run.
3. Domains are constructed.
4. Each persistent domain loads its SQLite rows into memory.
5. Jobs and Outbox requeue stale claims during load.

Runtime:

1. Public APIs enter `self._infra._orchestrator.command()` before mutating state.
2. Memory/eventual writes publish to memory immediately.
3. Eventual writes mark dirty keys/ids.
4. Strict writes write SQLite first, then publish memory after commit.
5. Optional background loops call existing public methods: `flush()`, `scheduler.tick()`, and `recover()`.
6. Optional worker loops are separate and execute registered job/outbox handlers.
7. Optional read-only admin HTTP server exposes health/snapshot views for local operators.

Shutdown:

1. `close()` enters the orchestrator closing gate.
2. `flush()` writes dirty eventual state.
3. SQLite connection closes.

## Domain Rules

Every domain should follow this shape:

```text
records.py: dataclasses only
api.py: public API, memory state, SQLite load/flush helpers
__init__.py: exports only
```

Keep domain state private. If another domain or `Infra` needs information, add a small method instead of reaching into private dictionaries.

Current exception: some operational helpers in `Infra` and `AdminDomain` read
domain internals for import/export/snapshot behavior. Future contributors should
prefer adding narrow domain methods over expanding cross-domain private access.

## Single-Node Model

pyInfra is intentionally single-node. SQLite supports many readers and one
writer; pyInfra further simplifies the model with one in-process orchestrator
lock for mutable operations.

Supported deployment shape:

- one Python process owns one `Infra` instance for one SQLite database
- optional threads may call into that same `Infra` instance
- background loops, job workers, outbox workers, and admin HTTP are threads in
  the same process

Unsupported without more design work:

- multiple app processes writing the same pyInfra SQLite database
- Gunicorn/Uvicorn multi-worker processes sharing one database as active infra
- networked multi-node coordination

If a SaaS needs multiple processes or nodes, use pyInfra's export/import and
domain-shaped APIs as the migration seam to external infrastructure.

## Operational Facilities

pyInfra includes single-node operational tools:

- `health()` and `admin.snapshot()` for status and warnings
- `backup()`, `checkpoint_wal()`, and `vacuum()` for SQLite maintenance
- `prune()` and configured retention for data growth control
- backpressure limits for queue depth, outbox pending, dirty writes, payload
  size, DB size, and WAL size
- JSONL `export()` and `import_records()` for migration and restore workflows
- `start_admin_server()` for read-only local HTTP inspection

These tools exist to defer external infrastructure while keeping a clear
graduation path.

## SQLite Rules

All schema lives in `persistence/sqlite_store.py` for now. This keeps migrations visible in one place.

Rules:

- Tables should be domain-oriented and inspectable.
- JSON payload columns store serializer name next to payload.
- Strict writes happen inside SQLite transactions.
- Eventual flushes use `BEGIN IMMEDIATE`, write rows, then commit.
- The SQLite connection uses `check_same_thread=False`; the orchestrator lock serializes access across user and background threads.



