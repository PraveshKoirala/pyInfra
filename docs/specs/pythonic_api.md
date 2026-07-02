# Spec: Pythonic sugar layer

**Status:** FROZEN (E003 council consensus). Additive only — every existing method
stays and keeps identical behavior. Sugar is a thin, faithful shell; where it cannot
be exactly equivalent in atomicity/durability/semantics it is made correct under the
hood or omitted.

## Navigational map
- **Provides:** dunder/`__getitem__`/`__call__` sugar + decorators on `Infra` and domains.
- **Depends-on:** existing domain contracts (kv, cache, counters, flags, ranks,
  appconfig, locks, circuit, progress, scheduler, jobs, pubsub, rate_limits,
  workflows), `clock.duration_to_ms`.
- **Consumed-by:** end users; examples; README.

## Global invariants (apply to every item)
- I1. Each sugar call routes through the **same** public method it shadows — identical
  lock acquisition, durability, and validation. No new SQL, no bypass.
- I2. Bracket-write durability = the domain's **default** (D3). `kv` default EVENTUAL;
  `appconfig` default STRICT. Sugar passes `durability=None` → method default.
- I3. No new public name shadows or breaks an existing one. `mypy --strict` clean on
  new code. `ruff` clean.
- I4. Read sugar returning a proxy must behave as the underlying value for all read
  uses (comparison, arithmetic, `repr`, truthiness).

---

## Tier 1 — dict-style

### kv  (proxy: `KVNamespace`)
- `infra.kv["ns"]` → `KVNamespace(ns)`.
- `ns["k"]` → `get(ns,k)`; raises `KeyError` if absent (distinct from `.get` default).
- `ns["k"] = v` → `set(ns,k,v)` (durability default = EVENTUAL).
- `del ns["k"]` → `delete(ns,k)`. `KeyError` if absent.
- `"k" in ns` → `has`. `len(ns)` → count in namespace. `iter(ns)` → keys.
- `dict(ns)` works via keys+`__getitem__`. `ns.get(k, default)` mirrors `.get`.
- TTL not expressible in brackets → use `.set(...)`/cache for TTL.

### appconfig  (mapping on the domain itself)
- `infra.appconfig["k"]` → `require(k)` (raises `KeyError` if missing).
- `infra.appconfig.get(k, default)` → existing `.get`.
- `infra.appconfig["k"] = v` → `set(k,v)` (durability default = STRICT, I2).
- `del infra.appconfig["k"]` → `delete(k)`. `"k" in infra.appconfig` → membership.
- `dict(infra.appconfig)` → snapshot with secrets **masked** (reuse `.list()` masking).

### cache  (proxy: `CacheNamespace`, mirrors kv; cache is namespaced)
- `infra.cache["ns"]["k"]` get/set/del/contains. `get` returns `None` if missing
  (cache semantics differ from kv: miss is normal, **no KeyError**).
- Set uses default TTL (none). For TTL keep `.set(ns,k,v,ttl=...)`.
- Memoize decorator is **separate** (see Tier 3, D5) and uses its own namespace.

### flags  (mapping + `FlagView`)
- `infra.flags["name"]` → `FlagView(name)`.
  - `bool(FlagView)` / truthiness → `is_enabled(name)` (no user).
  - `FlagView.for_user(uid)` → `is_enabled(name, uid)`.
  - `FlagView.__repr__` shows name + global state.
- `infra.flags["name"] = True` → `enable(name, rollout=1.0)`.
- `infra.flags["name"] = False` → `disable(name)`.
- `infra.flags["name"] = 0.1` (float in [0,1]) → `enable(name, rollout=0.1)`.
  Out-of-range float → `ValueError`.
- `"name" in infra.flags` → flag exists (regardless of enabled).
- `del infra.flags["name"]` → `delete(name)`.
- **No tuple-key** (D6).

### counters  (mapping + `CounterValue(int)` — ATOMIC `+=`, D1)
- `infra.counters["name"]` → `CounterValue`, an `int` subclass snapshotting `get(name)`
  and carrying a back-reference (`_domain`, `_name`). Behaves as int for all reads (I4).
- `infra.counters["name"] += n` mechanism (must be exactly this):
  1. `__getitem__("name")` → `CounterValue(domain,"name",current)`.
  2. `CounterValue.__iadd__(n)` → calls **atomic** `domain.incr("name", n)`; returns the
     module-level sentinel `_COUNTER_APPLIED` (NOT an int, NOT self-as-int).
  3. Python then calls `counters.__setitem__("name", _COUNTER_APPLIED)`.
  4. `__setitem__`: `if value is _COUNTER_APPLIED: return` (no-op — incr already done).
  Net effect: `+=` is a single atomic `.incr()`. No lost-update race.
- `infra.counters["name"] = 0` (or any plain int) → absolute set (reset semantics).
  Implement via `reset` then, if `v != 0`, `incr(name, v)` **inside one
  `orchestrator.command()`** so the absolute set is itself atomic. Document that an
  absolute set is for init/reset; concurrent increment must use `+=` or `.incr()`.
- `"name" in infra.counters` → counter exists (value ever set / non-absent).

### ranks  (proxy: `RankBoard`)
- `infra.ranks["board"]` → `RankBoard(board)`.
- `board["member"] = score` → `add(board, member, score)`.
- `board["member"]` → `score(...)`; `KeyError` if member absent.
- `"member" in board`; `del board["member"]` → `remove`; `len(board)` → count.
- `board.top(n)`, `board.rank(member)` delegate to existing methods (kept).

---

## Tier 2 — context managers

### locks  (`LockHandle`)
- `with infra.locks["name"]:` → blocking acquire (poll existing `acquire`; small sleep
  between tries), auto-`release` with the lease token on exit (even on exception).
- Keep `.acquire/.release` for TTL/non-blocking/explicit use.
- Invariant: token captured at `__enter__` is the one released at `__exit__`; never
  release a token we did not hold.

### circuit  (`CircuitView`)
- `with infra.circuit["name"]:` → equivalent to existing `with infra.circuit.call("name"):`
  (records success/failure, raises `CircuitOpenError` when OPEN).
- `infra.circuit["name"].state` → `state(name)`; `.failures` → `stats(name)["failures"]`.
- Keep `.call/.state/.stats/.configure/.reset`.

### progress  (`ProgressBar`, `Infra.progress` becomes callable)
- `with infra.progress(task_id, total=n, label=...) as bar:` → `start(...)`, yields bar.
  - `bar += k` → `update(task_id, increment=k)`; returns bar.
  - `bar.message = "..."` → `update(task_id, message=...)`.
  - `bar.current` read property → `get(...)["current"]`.
  - clean exit → `complete(task_id)`. Exception → `fail(task_id, repr(exc))`, re-raise.
- `infra.progress[task_id]` → `get(task_id)` dict (read). Keep all methods.
- NOTE: `Infra.progress` must remain attribute-accessible for existing
  `infra.progress.start(...)`; implement callable+subscriptable on the domain object.

---

## Tier 3 — decorators

### scheduler — `@infra.every` / `@infra.cron`
- `@infra.every("5m", *, queue="default", name=None)` and
  `@infra.cron("0 9 * * *", *, queue="default", name=None)`.
- On decoration: `job_type = name or func.__qualname__` (explicit & pinned, D4);
  register a **worker** for (queue, job_type) bound to func, AND create the schedule
  (`scheduler.every`/`.cron`) with that job_type. Interval strings via `duration_to_ms`.
- Returns func unchanged (still directly callable in tests).
- Document: renaming func changes default job_type — pass `name=` to pin across renames.

### jobs — `@infra.job`
- `@infra.job(*, queue="default", name=None)` on `def handler(job): ...`.
- Registers worker for (queue, job_type=`name or func.__qualname__`).
- Adds `handler.enqueue(payload=None, **kwargs)`:
  - if `payload` given → enqueue that dict; if `kwargs` given → enqueue kwargs as dict;
    giving both → `ValueError`. Passes through `delay`/`run_at`/`priority` if present in
    a reserved set, else they go into payload? **No** — to avoid ambiguity, reserved
    enqueue options must be passed via `payload=` not kwargs; kwargs are pure payload.
  - returns the job id (mirrors `jobs.enqueue` return).
- Keep explicit `jobs.enqueue(...)` as the documented contract for dynamic job_type.

### rate_limits — `@infra.rate_limit` + context form
- Decorator `@infra.rate_limit(namespace, *, limit, window, key=None, sliding=True)`:
  derive key from `key(*args,**kwargs)` or first positional; on call, check limit;
  if exceeded raise `RateLimitExceeded` (new error in `errors.py`); else run func.
- Context form `with infra.rate_limit(namespace, key, *, limit, window, sliding=True) as allowed:`
  → `allowed` is the bool; does not raise. (Callable object supporting both uses.)

### cache — `@infra.cache` memoize (D5, separate keyspace)
- `@infra.cache(*, ttl=None, namespace=None, key=None)` → thin wrapper over existing
  `cache.memoize`. Default namespace = `f"__memo__:{func.__qualname__}"` so memoized
  entries can never collide with manual `cache["ns"]` entries (D5).
- `infra.cache` remains subscriptable (Tier 1) AND callable (this) — disjoint syntaxes.

### pubsub — `@infra.pub_sub["topic"]` subscribe + `.publish` (NO `<<`, D2)
- `infra.pub_sub["topic"]` → `TopicView(topic)`.
  - used as decorator: `@infra.pub_sub["topic"]` registers `subscribe(topic, func)`,
    returns func unchanged.
  - `TopicView.publish(payload)` → `publish(topic, payload)`.
- No `__lshift__`.

### workflows — top-level alias + string sleep
- `@infra.workflow(name)` → alias to `infra.workflows.workflow(name)`.
- `ctx.sleep("24h")`: accept `str` durations (via `duration_to_ms`) in addition to
  numeric seconds. Numeric path unchanged. `sleep_until` unchanged.

---

## Frozen adversarial test matrix (builder writes these FIRST, banner `# FROZEN`)
File: `tests/test_pythonic.py`.

1. **kv**: get/set/del/contains/len/iter; `KeyError` on missing get & del; `dict(ns)`
   round-trips; bracket set then `.get` agree; bracket write persists after `flush()`.
2. **appconfig**: `["k"]` raises KeyError missing; set/get/del/contains; `dict()` masks
   secrets; bracket write is STRICT (survives close/reopen without manual flush).
3. **cache**: nested get/set/del; miss returns None (no KeyError); TTL still via method.
4. **flags**: set True/False/float; truthiness == `is_enabled`; `for_user` == bucketing;
   float out of [0,1] → ValueError; `in`; `del`; **no tuple-key path exists**.
5. **counters — ATOMICITY (critical)**: `+=` single-thread correctness; **16 threads ×
   500 `+=` → exactly 8000** (proves atomic, mirrors existing incr test); read behaves
   as int (`counters[x] + 5`, `counters[x] > 0`, `repr`); absolute set resets; sentinel
   never leaks into stored value (value is always int).
6. **ranks**: set/get/del/contains/len; `KeyError` missing; `.top/.rank` still work.
7. **locks**: `with` acquires & releases (re-acquirable after block); releases on
   exception inside block.
8. **circuit**: `with infra.circuit["x"]:` trips after threshold; `.state`/`.failures`;
   raises `CircuitOpenError` when open.
9. **progress**: `with ... as bar: bar += k` advances; `bar.message=`; auto-complete on
   clean exit (status done); auto-fail + re-raise on exception (status failed).
10. **@every/@cron**: decoration registers schedule (in `scheduler.list()`) with pinned
    job_type; `name=` overrides; tick path enqueues (reuse existing scheduler test style).
11. **@job**: decoration registers worker; `.enqueue(**kwargs)` and `.enqueue(payload=)`
    both enqueue; both given → ValueError; processed by `run_pending`.
12. **@rate_limit**: decorator raises `RateLimitExceeded` over limit; context form
    returns bool without raising.
13. **@cache memoize**: caches by args; memo namespace isolated from manual `cache[...]`.
14. **pubsub**: `@infra.pub_sub["t"]` subscribes; `.publish` delivers; **no `__lshift__`
    attribute** on TopicView.
15. **workflow**: `@infra.workflow` registers; `ctx.sleep("100ms")` parses to numeric and
    behaves identically to `ctx.sleep(0.1)`.
16. **backcompat**: a smoke test that all pre-existing method calls still work unchanged.

## Gates (exact)
- `python -m pytest tests/test_pythonic.py -q`  → all pass.
- `python -m pytest tests/ -q`                  → full suite (was 212) still green.
- `python -m ruff check src/pyInfra`            → clean.
- `python -m mypy src/pyInfra/_views.py`        → clean (new shared module).
- Mutation: **NOT RUN** (mutmut unavailable, §15) — recorded, not faked.
