"""Workload archetypes for the pyInfra SaaS benchmark.

Each archetype exposes:

  * ``setup(infra, tenants) -> dict``  pre-creates per-tenant state (sessions,
    api-keys, seed docs, flags, endpoints) OUTSIDE the measured window so the
    measured ``request`` loop does genuine, steady-state work — never first-call
    setup cost.
  * ``request(infra, tenant_id, rng) -> int``  performs ONE request's worth of
    real infra operations against the verified public API and returns the number
    of infra ops it executed (used for ops/s).

Data is namespaced per tenant via ``f"t:{tenant_id}"`` style prefixes so the
multi-tenant single-instance model is faithful. The archetypes use the REAL API
exactly as defined in ``src/pyInfra/domains/*/api.py`` (verified before writing).

Honesty: there are NO sleeps inside any request. Every request touches real
domains (SQLite reads/writes, in-memory state, the orchestrator lock); none is a
no-op. The returned op count is the count of genuine domain calls performed.
"""

from __future__ import annotations

import random
from typing import Any, Callable

# Shared sizing knobs (kept small + deterministic so setup cost is bounded and
# the measured loop is steady-state).
SEED_DOCS_PER_TENANT = 20
SEED_KV_PER_TENANT = 10


def _ns(tenant_id: int) -> str:
    return f"t:{tenant_id}"


# --------------------------------------------------------------------------- #
# 1. read_heavy_web  (~90% read)
# --------------------------------------------------------------------------- #
class ReadHeavyWeb:
    name = "read_heavy_web"
    needs_background = False
    description = (
        "Content/social read path: validate session + check a flag + 2-4 kv/doc "
        "reads, with ~10% chance of a small counter incr or eventual kv.set. ~90% read."
    )

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        # Per-tenant: a session token, a feature flag, seed kv + seed docs.
        tokens: dict[int, str] = {}
        for t in range(tenants):
            ns = _ns(t)
            tokens[t] = infra.sessions.create(f"user:{t}", ttl=86400.0)
            infra.flags.enable(f"feat:{ns}", rollout=0.5)
            for k in range(SEED_KV_PER_TENANT):
                infra.kv.set(ns, f"k{k}", {"v": k, "owner": t}, durability="strict")
            docs = [{"_id": f"d{i}", "title": f"post {i}", "score": i} for i in range(SEED_DOCS_PER_TENANT)]
            infra.docs.insert_many(f"{ns}:posts", docs)
        infra.flush()
        return {"tokens": tokens}

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        ns = _ns(tenant_id)
        ctx = _CONTEXT["read_heavy_web"]
        token = ctx["tokens"][tenant_id]
        ops = 0
        # validate session (SQLite read)
        infra.sessions.get(token)
        ops += 1
        # feature flag check (in-memory)
        infra.flags.is_enabled(f"feat:{ns}", f"user:{tenant_id}")
        ops += 1
        # 2-4 reads split across kv.get + docs.find_one
        n_reads = rng.randint(2, 4)
        for _ in range(n_reads):
            if rng.random() < 0.5:
                infra.kv.get(ns, f"k{rng.randint(0, SEED_KV_PER_TENANT - 1)}")
            else:
                infra.docs.find_one(f"{ns}:posts", {"_id": f"d{rng.randint(0, SEED_DOCS_PER_TENANT - 1)}"})
            ops += 1
        # ~10% chance a small write
        if rng.random() < 0.10:
            if rng.random() < 0.5:
                infra.counters.incr(f"{ns}:views")
            else:
                infra.kv.set(ns, f"k{rng.randint(0, SEED_KV_PER_TENANT - 1)}", {"v": rng.random()})
            ops += 1
        return ops


# --------------------------------------------------------------------------- #
# 2. write_heavy_ingest  (~70% write, EVENTUAL)
# --------------------------------------------------------------------------- #
class WriteHeavyIngest:
    name = "write_heavy_ingest"
    needs_background = False
    description = (
        "Analytics/logging ingest: event_log.append + counter incr + 2-3 eventual "
        "kv.set, with ~30% chance of a read. ~70% write (EVENTUAL durability)."
    )

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        for t in range(tenants):
            ns = _ns(t)
            for k in range(SEED_KV_PER_TENANT):
                infra.kv.set(ns, f"agg{k}", 0)
        infra.flush()
        return {}

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        ns = _ns(tenant_id)
        ops = 0
        # append an event (eventual)
        infra.event_log.append(ns, "ingest", {"u": tenant_id, "v": rng.random()}, durability="eventual")
        ops += 1
        # bump a counter
        infra.counters.incr(f"{ns}:ingest")
        ops += 1
        # 2-3 eventual kv writes
        for _ in range(rng.randint(2, 3)):
            infra.kv.set(ns, f"agg{rng.randint(0, SEED_KV_PER_TENANT - 1)}", rng.randint(0, 1_000_000))
            ops += 1
        # ~30% chance a read
        if rng.random() < 0.30:
            infra.kv.get(ns, f"agg{rng.randint(0, SEED_KV_PER_TENANT - 1)}")
            ops += 1
        return ops


# --------------------------------------------------------------------------- #
# 3. job_queue  (enqueue -> claim -> ack round-trip)
# --------------------------------------------------------------------------- #
class JobQueue:
    name = "job_queue"
    needs_background = False
    description = (
        "Background processing: enqueue a job then claim + ack it (worker-drain "
        "round-trip), with ~20% chance of an outbox enqueue. Measures queue RTT."
    )

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        # Nothing to pre-create; queues are created on first enqueue. Touch each
        # queue once so its in-memory index exists before the measured loop.
        for t in range(tenants):
            q = f"{_ns(t)}:work"
            jid = infra.jobs.enqueue(q, "warm", {"warm": True}, durability="eventual")
            job = infra.jobs.claim(q, worker_id="warmup")
            if job is not None:
                infra.jobs.ack(job.id)
            _ = jid
        infra.flush()
        return {}

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        q = f"{_ns(tenant_id)}:work"
        ops = 0
        # enqueue (strict by default for jobs — records intent)
        infra.jobs.enqueue(q, "process", {"u": tenant_id, "n": rng.randint(0, 1000)})
        ops += 1
        # claim + ack: drain one job (the round-trip)
        job = infra.jobs.claim(q, worker_id=f"w{tenant_id}")
        ops += 1
        if job is not None:
            infra.jobs.ack(job.id)
            ops += 1
        # ~20% chance an outbox side-effect intent
        if rng.random() < 0.20:
            infra.outbox.enqueue("notify", {"u": tenant_id}, durability="eventual")
            ops += 1
        return ops


# --------------------------------------------------------------------------- #
# 4. transactional_commerce  (STRICT durability transaction)
# --------------------------------------------------------------------------- #
class TransactionalCommerce:
    name = "transactional_commerce"
    needs_background = False
    description = (
        "E-commerce checkout under `with infra.strict():` — read stock (kv), "
        "decrement stock counter, insert an order doc, all crash-safe (STRICT)."
    )

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        for t in range(tenants):
            ns = _ns(t)
            # seed stock for a handful of SKUs
            for sku in range(5):
                infra.kv.set(ns, f"stock:{sku}", 1_000_000_000, durability="strict")
        infra.flush()
        return {}

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        ns = _ns(tenant_id)
        sku = rng.randint(0, 4)
        order_id = f"o:{tenant_id}:{rng.getrandbits(48):x}"
        ops = 0
        with infra.strict():
            # read current stock
            stock = infra.kv.get(ns, f"stock:{sku}", 0)
            ops += 1
            # decrement stock counter (strict inside the tx)
            new_stock = stock - 1 if isinstance(stock, int) and stock > 0 else 0
            infra.kv.set(ns, f"stock:{sku}", new_stock)
            ops += 1
            # insert the order doc (docs are always STRICT write-through)
            infra.docs.insert(
                f"{ns}:orders",
                {"sku": sku, "qty": 1, "user": tenant_id, "ts": rng.random()},
                doc_id=order_id,
            )
            ops += 1
        return ops


# --------------------------------------------------------------------------- #
# 5. multitenant_b2b  (mixed durability API SaaS)
# --------------------------------------------------------------------------- #
class MultitenantB2B:
    name = "multitenant_b2b"
    needs_background = False
    description = (
        "API SaaS request: validate API key + sliding rate-limit check + docs "
        "CRUD (insert/find_one/update_one) + audit record, ~10% webhook send."
    )

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        keys: dict[int, str] = {}
        endpoints: dict[int, str] = {}
        for t in range(tenants):
            ns = _ns(t)
            keys[t] = infra.apikeys.create(f"owner:{t}", name="bench", scopes=["read", "write"])["key"]
            ep = infra.webhooks.register(f"owner:{t}", "http://127.0.0.1:9/never", events=["thing.created"])
            endpoints[t] = ep["id"]
            # seed a doc to update
            infra.docs.insert(f"{ns}:things", {"_id": "seed", "n": 0})
        infra.flush()
        return {"keys": keys, "endpoints": endpoints}

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        ns = _ns(tenant_id)
        ctx = _CONTEXT["multitenant_b2b"]
        raw_key = ctx["keys"][tenant_id]
        ops = 0
        # validate API key (SQLite read + last_used_at write)
        infra.apikeys.validate(raw_key)
        ops += 1
        # sliding-window rate check (high limit so it never trips during the bench)
        infra.rate_limits.check_sliding(ns, f"user:{tenant_id}", limit=10_000_000, window=60_000)
        ops += 1
        # docs CRUD
        new_id = f"thing:{rng.getrandbits(48):x}"
        infra.docs.insert(f"{ns}:things", {"_id": new_id, "n": rng.randint(0, 100)})
        ops += 1
        infra.docs.find_one(f"{ns}:things", {"_id": "seed"})
        ops += 1
        infra.docs.update_one(f"{ns}:things", {"_id": "seed"}, {"$inc": {"n": 1}})
        ops += 1
        # audit record (strict by default)
        infra.audit.record("thing.created", actor=f"owner:{tenant_id}", resource=new_id)
        ops += 1
        # ~10% chance a webhook send (enqueues a strict outbox item per endpoint)
        if rng.random() < 0.10:
            infra.webhooks.send("thing.created", {"id": new_id}, owner_id=f"owner:{tenant_id}")
            ops += 1
        return ops


# --------------------------------------------------------------------------- #
# 6. realtime_collab  (writes + fanout under an active change feed)
# --------------------------------------------------------------------------- #
class RealtimeCollab:
    name = "realtime_collab"
    needs_background = False
    description = (
        "Live collaborative app with an ACTIVE CDC subscriber: frequent small "
        "kv.set + docs.update_one + pub_sub.publish. Measures write+fanout cost "
        "with the change feed running."
    )

    def __init__(self) -> None:
        self._sub_id: str | None = None
        self._delivered = 0

    def setup(self, infra: Any, tenants: int) -> dict[str, Any]:
        # Install a live CDC subscriber so every kv/docs write fans out through
        # the change feed during the measured window (real fanout overhead).
        def _on_change(_change: Any) -> None:
            self._delivered += 1

        self._sub_id = infra.changes.subscribe(_on_change, domains=("kv", "docs"))
        for t in range(tenants):
            ns = _ns(t)
            infra.kv.set(ns, "cursor", 0, durability="strict")
            infra.docs.insert(f"{ns}:doc", {"_id": "live", "rev": 0})
        infra.flush()
        return {"sub_id": self._sub_id}

    def teardown(self, infra: Any) -> None:
        if self._sub_id is not None:
            try:
                infra.changes.unsubscribe(self._sub_id)
            except Exception:
                pass
            self._sub_id = None

    def request(self, infra: Any, tenant_id: int, rng: random.Random) -> int:
        ns = _ns(tenant_id)
        ops = 0
        # small kv write (eventual) -> fans out via CDC
        infra.kv.set(ns, "cursor", rng.randint(0, 1_000_000))
        ops += 1
        # docs update (strict write-through) -> fans out via CDC
        infra.docs.update_one(f"{ns}:doc", {"_id": "live"}, {"$inc": {"rev": 1}})
        ops += 1
        # in-process pub/sub publish (memory fanout)
        infra.pub_sub.publish(f"{ns}:edits", {"u": tenant_id, "v": rng.random()})
        ops += 1
        return ops


# --------------------------------------------------------------------------- #
# Registry + per-run context
# --------------------------------------------------------------------------- #
# ``_CONTEXT`` holds the dict returned by each archetype's ``setup`` so the
# ``request`` method can reach pre-created tokens/keys without per-call lookups.
# The runner populates this before the measured window and clears it after.
_CONTEXT: dict[str, dict[str, Any]] = {}


def set_context(name: str, ctx: dict[str, Any]) -> None:
    _CONTEXT[name] = ctx


def clear_context(name: str) -> None:
    _CONTEXT.pop(name, None)


def all_archetypes() -> dict[str, Any]:
    """Fresh archetype instances keyed by name (stateful ones get a clean slate)."""
    return {
        ReadHeavyWeb.name: ReadHeavyWeb(),
        WriteHeavyIngest.name: WriteHeavyIngest(),
        JobQueue.name: JobQueue(),
        TransactionalCommerce.name: TransactionalCommerce(),
        MultitenantB2B.name: MultitenantB2B(),
        RealtimeCollab.name: RealtimeCollab(),
    }


ARCHETYPE_NAMES: list[str] = [
    ReadHeavyWeb.name,
    WriteHeavyIngest.name,
    JobQueue.name,
    TransactionalCommerce.name,
    MultitenantB2B.name,
    RealtimeCollab.name,
]


def make_archetype(name: str) -> Any:
    archetypes = all_archetypes()
    if name not in archetypes:
        raise ValueError(f"unknown archetype {name!r}; known: {', '.join(ARCHETYPE_NAMES)}")
    return archetypes[name]


# Type alias for clarity in the runner.
RequestFn = Callable[[Any, int, random.Random], int]
