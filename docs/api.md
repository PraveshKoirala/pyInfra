# API Reference

This is a compact contributor-facing API map. See domain `api.py` files for exact signatures.

## Core

```python
infra = Infra("app.db")
infra.flush()
infra.flush("kv")
infra.flush_status()
infra.health()
infra.verify()
infra.recover()
infra.prune(older_than="30d", domain="all")
infra.prune_configured()
infra.backup(path)
infra.checkpoint_wal(mode="TRUNCATE")
infra.vacuum()
infra.storage_status()
infra.export(domain, path)
infra.import_records(domain, path, mode="insert")
infra.close()
infra.start_background()
infra.stop_background()
infra.background_status()
infra.start_workers(queue, concurrency=1, idle_sleep=0.1)
infra.start_outbox_workers(concurrency=1, idle_sleep=0.1)
infra.stop_workers()
infra.worker_status()
infra.start_admin_server(host="127.0.0.1", port=8765)
infra.stop_admin_server()
infra.admin_server_status()
```

Important constructor options:

```python
Infra(
    "app.db",
    start_background=False,
    flush_interval=5.0,
    job_claim_timeout=300.0,
    max_queue_depth=None,
    max_outbox_pending=None,
    max_dirty_writes=None,
    max_payload_bytes=None,
    max_db_bytes=None,
    max_wal_bytes=None,
    job_retention=None,
    outbox_retention=None,
    idempotency_retention=None,
    event_retention=None,
    audit_retention=None,
    metrics_retention=None,
    rate_limit_retention=None,
)
```

## Cache

```python
infra.cache.set(namespace, key, value, ttl=None)
infra.cache.get(namespace, key, default=None)
infra.cache.delete(namespace, key)
infra.cache.clear(namespace=None)
infra.cache.memoize(namespace, ttl=None, key=None)
```

## KV

```python
infra.kv.set(namespace, key, value, ttl=None, durability=None)
infra.kv.get(namespace, key, default=None)
infra.kv.delete(namespace, key, durability=None)
infra.kv.has(namespace, key)
infra.kv.list(namespace, prefix=None, limit=None)
infra.kv.incr(namespace, key, amount=1, ttl=None, durability=None)
infra.kv.clear(namespace, prefix=None, durability=None)
```

## Jobs

```python
infra.jobs.enqueue(queue, job_type, payload=None, delay=None, run_at=None, priority=0, idempotency_key=None, durability=None)
infra.jobs.claim(queue, worker_id)
infra.jobs.ack(job_id)
infra.jobs.fail(job_id, error, retry=True)
infra.jobs.cancel(job_id)
infra.jobs.retry(job_id, run_at=None)
infra.jobs.worker(queue, job_type)
infra.jobs.run_once(queue, worker_id="worker-1")
infra.jobs.run_pending(queue, worker_id="worker-1", limit=None)
infra.jobs.prune(statuses=None, older_than=cutoff_ms)
```

## Scheduler

```python
infra.scheduler.once(name, job_type, payload=None, run_at=..., queue="default", misfire_policy="catch_up_once", durability=None)
infra.scheduler.every(name, interval, job_type, payload=None, queue="default", misfire_policy="catch_up_once", durability=None)
infra.scheduler.tick(now=None)
infra.scheduler.pause(name)
infra.scheduler.resume(name)
infra.scheduler.delete(name)
infra.scheduler.list()
```

## Reliability Domains

```python
infra.outbox.enqueue(kind, payload, idempotency_key=None, run_at=None, durability=None)
infra.outbox.worker(kind)
infra.outbox.run_once(worker_id="outbox-worker-1")
infra.outbox.run_pending(worker_id="outbox-worker-1", limit=None)
infra.outbox.claim(worker_id)
infra.outbox.ack(item_id)
infra.outbox.fail(item_id, error, retry=True)
infra.outbox.retry(item_id, run_at=None)
infra.outbox.prune(statuses=None, older_than=cutoff_ms)

infra.idempotency.reserve(namespace, key, fingerprint=None, ttl=None, durability=None)
infra.idempotency.complete(namespace, key, result=None, durability=None)
infra.idempotency.fail(namespace, key, error=None, durability=None)
infra.idempotency.prune(older_than=cutoff_ms, statuses=None)
with infra.idempotency(namespace, key, fingerprint=None, ttl=None): ...
```

## Eventing

```python
infra.event_log.append(stream, event_type, payload=None, durability=None, correlation_id=None, causation_id=None)
infra.event_log.read(stream=None, after_id=None, limit=100)
infra.event_log.prune(older_than=cutoff_ms)

infra.pub_sub.subscribe(topic, handler)
infra.pub_sub.unsubscribe(topic, handler)
infra.pub_sub.publish(topic, payload=None, durability=None)
```

## Workflows

```python
run = infra.workflows.start(name, key, input=None)
run.step("step-name", lambda: do_work())
run.sleep_until(when)
run.await_event(event_name)
run.complete(result=None)
run.fail(error)

infra.workflows.emit(event_name, payload=None)
infra.workflows.get(run_id)
infra.workflows.get_by_key(name, key)
infra.workflows.list(status=None, limit=100)
infra.workflows.due(now=None, limit=100)
```

Workflow steps are durable checkpoints. If a completed step is reached again
after restart, its stored result is returned and the function is not re-run.

## Other Domains

```python
infra.audit.record(action, actor=None, resource=None, payload=None, correlation_id=None, durability=None)
infra.audit.list(action=None, actor=None, resource=None, limit=100)
infra.audit.prune(older_than=cutoff_ms)

infra.metrics.incr(name, amount=1, tags=None, durability=None)
infra.metrics.gauge(name, value, tags=None, durability=None)
infra.metrics.observe(name, value, tags=None, durability=None)
infra.metrics.snapshot()
infra.metrics.prune(older_than=cutoff_ms)

infra.locks.acquire(name, ttl=None)
infra.locks.release(name, token)
infra.locks.renew(name, token, ttl)
with infra.locks.lock(name, ttl=None): ...

infra.rate_limits.check(namespace, key, limit=..., window=..., durability=None)
infra.rate_limits.prune(older_than=cutoff_ms)
```

## Admin

```python
infra.admin.snapshot()
infra.admin.health()
infra.admin.list_queues()
infra.admin.queue_depth(queue)
infra.admin.list_jobs(queue=None, status=None, limit=100)
infra.admin.list_outbox(status=None, limit=100)
infra.admin.list_schedules()
```

The optional read-only HTTP server exposes:

```text
GET /health
GET /snapshot
GET /queues
GET /jobs?queue=...&status=...&limit=...
GET /outbox?status=...&limit=...
GET /schedules
GET /exports
```

Bind it to localhost unless a separate authenticated reverse proxy protects it.

