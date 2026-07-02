# pyInfra

One SQLite file. Zero infrastructure dependencies. 25 domains.

pyInfra is an embedded operational infrastructure library for Python. It replaces
the external services that sit beside your application — Redis, Celery, cron daemons,
feature flag services, webhook delivery, session stores — with a single SQLite file
that ships inside your app.

**Built for:** Single-node Python services, indie SaaS, small teams who want to ship
features instead of managing infrastructure.

**Not built for:** Horizontal write scaling, multi-region deployments, or services
that need more than one write-heavy process.

## Install

```
pip install pyinfra-rt
```

## 30-second quickstart

```python
from pyInfra import Infra

with Infra("app.db") as infra:
    # KV store — eventual (batched) or strict (immediate) durability
    infra.kv.set("config", "debug", False)
    infra.kv.set("config", "version", "1.0.0", durability="strict")
    value = infra.kv.get("config", "version")  # "1.0.0"

    # Enqueue a background job
    job_id = infra.jobs.enqueue("emails", "send_welcome", {"user_id": 42})

    # Cron schedule — fires every day at 09:00 UTC
    infra.scheduler.cron("daily-report", "0 9 * * *", "generate_report")

    # Rate limiting — 100 requests per 60 seconds per user
    allowed = infra.rate_limits.check("api", "user:42", limit=100, window="60s")
    if not allowed:
        raise Exception("Rate limit exceeded")

    # Feature flag with percentage rollout
    infra.flags.enable("new_checkout", rollout=0.10)  # 10% of users
    if infra.flags.is_enabled("new_checkout", user_id="user:42"):
        print("user sees new checkout")
```

## What it replaces

| External service           | pyInfra domain            | Notes                                      |
|----------------------------|---------------------------|--------------------------------------------|
| Redis (KV/cache)           | `infra.kv`, `infra.cache` | Single-node only                           |
| Redis (sessions)           | `infra.sessions`          | STRICT durability, process-crash-safe¹     |
| Redis (rate limiting)      | `infra.rate_limits`       | Fixed-window and sliding-window            |
| Redis (counters)           | `infra.counters`          | With hourly rollups                        |
| Celery + broker            | `infra.jobs`              | Priority queues, retries, dead-letter      |
| Cron daemon                | `infra.scheduler`         | Cron expressions + fixed intervals         |
| Temporal / Conductor       | `infra.workflows`         | Single-node only — see limitations         |
| LaunchDarkly               | `infra.flags`             | % rollouts, user targeting                 |
| Svix / custom webhooks     | `infra.webhooks`          | HMAC-signed, retry via outbox              |
| Custom API key mgmt        | `infra.apikeys`           | SHA-256 hash, never stores plaintext       |
| Session store              | `infra.sessions`          |                                            |
| Circuit breaker            | `infra.circuit`           | CLOSED / OPEN / HALF_OPEN                  |
| App config service         | `infra.appconfig`         | STRICT durability, watch callbacks         |
| FTS search                 | `infra.search`            | SQLite FTS5 — not Elasticsearch            |
| Multi-tenancy              | `infra.tenants`           | Lifecycle + GDPR export + data purge       |
| Leaderboards               | `infra.ranks`             | In-memory with SQLite persistence          |

Additional domains: `infra.locks`, `infra.audit`, `infra.metrics`, `infra.pub_sub`,
`infra.event_log`, `infra.outbox`, `infra.idempotency`, `infra.progress`.

¹ "Crash-safe" means abrupt process exit (tested with real crash injection).
With the default `synchronous="NORMAL"`, commits shortly before an OS crash or
power loss can be lost (never corrupted). Pass `Infra(..., synchronous="FULL")`
for power-loss-durable commits; see `docs/durability.md`.

## Verified benchmarks

Measured on a single process with SQLite in WAL mode. These are the thresholds
enforced by the test suite — not marketing figures.

- **Concurrent web-worker simulation:** 8 threads, 200 requests each (session.get +
  rate_limit.check + kv.get). Minimum verified: **500 req/sec under contention**.
- **Correctness under concurrency:** 16 threads x 500 KV increments = exact result,
  zero errors.
- **Counter correctness:** 8 threads x 1000 increments = exact result, no lost writes.
- **Strict transactions:** 8 threads x 10 strict transactions each, no deadlock.

All numbers are single-node, single-process (multiple threads sharing one SQLite
connection via RLock). Do not extrapolate to multi-process deployments.

## Durability with LiteStream

For production crash-safety, replicate the SQLite file to S3 or GCS with LiteStream:

```python
from pyInfra import Infra, LitestreamConfig

infra = Infra(
    "app.db",
    litestream=LitestreamConfig(
        replica_url="s3://my-bucket/app.db",
        auto_start=True,
        env={"AWS_ACCESS_KEY_ID": "...", "AWS_SECRET_ACCESS_KEY": "..."},
    ),
)
```

LiteStream streams WAL frames to object storage in near-real-time. On node failure,
restore from the replica before opening the database. RTO is typically 1-3 minutes
during node replacement. This is **crash-safe but not HA** — you have one writer.

## Async support

```python
from pyInfra import AsyncInfra

async def main():
    async with AsyncInfra("app.db") as infra:
        await infra.kv.set("ns", "key", "value")
        result = await infra.kv.get("ns", "key")
        job_id = await infra.jobs.enqueue("work", "process", {"id": 1})
```

All domain methods are wrapped in `asyncio.to_thread` so the event loop is never
blocked by SQLite I/O.

## Architecture

pyInfra owns a single SQLite connection. All mutations are serialised through a
`threading.RLock` inside an `Orchestrator`, so multiple threads share the
connection safely. SQLite is opened in WAL mode, which allows concurrent readers
during writes.

Three durability levels:
- **MEMORY** — written only to Python dicts; lost on process exit.
- **EVENTUAL** — written to Python dicts first; flushed to SQLite in a background
  thread every `flush_interval` seconds (default 5s).
- **STRICT** — written to SQLite immediately inside the calling thread, within a
  transaction. Use for anything you cannot afford to lose.

Strict transactions (`with infra.strict():`) batch multiple STRICT writes into a
single SQLite transaction for performance.

## Known limitations

| Limitation | Detail |
|---|---|
| Single SQLite writer | Cannot scale writes across multiple processes or machines. |
| Workflow code versioning | Changing handler code while runs are in-flight can break them. |
| `ranks.top()` is O(N) sort | Degrades past ~10K members per board. |
| LiteStream is crash-safe, not HA | RTO is minutes. You still have one writer. |
| FTS5 search | Not a replacement for Elasticsearch or Typesense at scale. |
| In-memory circuit breaker | Circuit state resets on process restart (intentional). |
| Sessions always STRICT | Every session create/validate hits SQLite directly. |

## Running the test suite

```
pip install pytest
pytest tests/ -q
```

212 tests, all passing.

## License

MIT
