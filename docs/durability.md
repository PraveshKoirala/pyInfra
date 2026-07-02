# Durability

pyInfra has three durability modes.

## `memory`

Memory-only. Fastest. Lost on process exit.

Used by:

- Cache
- PubSub callback subscriptions
- Locks

## `eventual`

Memory first, SQLite later.

```text
API returns -> state is visible in memory
flush later -> state is durable in SQLite
crash before flush -> recent state can be lost
```

Used by default by:

- KV
- Event Log
- Metrics
- Rate Limits

Eventual durability is appropriate for state that can tolerate small loss windows
or can be reconstructed. To make eventual writes durable, call `flush()` or run
background flushing. A crash before flush can lose recent eventual writes.

## `strict`

SQLite commit before success. Memory publishes only after commit.

Used by default by:

- Jobs enqueue
- Scheduler definitions
- Outbox
- Idempotency
- Audit

Crash checks in `benchmarks/capacity.py --crash-check` validate that strict
jobs, outbox items, audit records, and strict events survive abrupt process exit.
The same check validates that unflushed eventual KV does not survive, and flushed
eventual KV does.

## Process Crash vs Power Loss

pyInfra runs SQLite in WAL mode with `PRAGMA synchronous=NORMAL` by default.
Be precise about what "strict survives crash" means under each setting:

| synchronous | process crash / kill -9 | OS crash / power loss | relative write cost |
|-------------|--------------------------|------------------------|---------------------|
| `NORMAL` (default) | strict commits survive (tested) | recent commits may be lost; the file stays uncorrupted | fastest |
| `FULL` | strict commits survive | strict commits survive | fsync per commit |
| `EXTRA` | strict commits survive | strict commits survive (also on unlucky checkpoint timing) | slowest |

Choose at construction time:

```python
infra = Infra("app.db", synchronous="FULL")  # power-loss durable strict commits
```

`NORMAL` is the right default for most SaaS: application crashes are common,
power loss on cloud VMs is rare, and LiteStream replication (below) bounds the
loss window regardless. Choose `FULL` when a lost-but-acknowledged write is
worse than the throughput cost — billing events, ledgers, compliance audit.
Note LiteStream replication is itself asynchronous: replicas lag by up to the
sync interval, so off-box recovery always has a non-zero loss window.

## Strict Blocks

```python
with infra.strict():
    infra.kv.set("orders", "order_123", {"amount": 49})
    infra.outbox.enqueue("charge_customer", {"order_id": "order_123"})
    infra.audit.record("order.created")
```

Semantics:

1. Flush all dirty eventual domains.
2. Open one SQLite transaction.
3. Domain writes stage memory updates.
4. Commit SQLite.
5. Publish staged memory updates.
6. Roll back both SQLite and staged memory updates on exception.

Inside a strict block, domains that normally default to eventual should generally behave as strict unless their API documents otherwise.

## Adding Strict Support To A Domain

Use helpers from `strict.py`:

```python
from ...strict import after_strict_commit, in_strict_transaction
```

Pattern:

```python
if durability == STRICT:
    self._write_row(record)
    if in_strict_transaction(self._infra):
        after_strict_commit(self._infra, lambda: self._publish_clean(record))
    else:
        self._publish_clean(record)
    return
```

Do not publish strict memory changes before SQLite commit.

## SQLite Maintenance

SQLite durability depends on routine operations:

```python
infra.backup("backups/app.db")
infra.checkpoint_wal()
infra.vacuum()
```

Recommended operating pattern:

- run `backup()` on a schedule appropriate for the SaaS recovery point objective
- run `checkpoint_wal()` to keep WAL growth bounded
- run `vacuum()` after large pruning operations, not on every request path
- monitor `health()["warnings"]` and `storage_status()`

## Retention

Append-only and terminal records grow without bound unless pruned. Use manual
or configured retention:

```python
infra.prune(older_than="30d")
infra = Infra("app.db", job_retention="30d", event_retention="90d")
```

Retention is intentionally explicit. Audit and event-log deletion can have legal
or product implications; document policies before enabling automatic pruning.

## Import/Export

`export(domain, path)` writes JSON Lines for persisted domains. `import_records`
loads JSON Lines using `insert`, `upsert`, or `replace`.

These APIs are migration seams. They should remain boring and stable so a SaaS
can defer external infrastructure and later move domain by domain.
