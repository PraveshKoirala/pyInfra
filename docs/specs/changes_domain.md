# Spec: `infra.changes` — Change Data Capture / live change feed

**Status:** FROZEN (council E026). Single-node, single-writer change feed. NOT Kafka/Debezium;
no cross-node/distributed guarantees. Total order is a gift of the single orchestrator writer.

## Navigational map
- **Provides:** `infra.changes` (ChangesDomain) — ordered change events for kv & docs writes;
  live async callbacks + an opt-in durable cursor log.
- **Depends-on:** orchestrator (ordering), kv & docs write paths (emit sites), sqlite_store
  (durable log table), serializer, clock.
- **Consumed-by:** SSE/WebSocket layers, cache invalidation, derived/materialized views.

## Honest limits (README + docstring)
In-process, single-writer feed. Live callbacks are at-most-once (lost on crash). The durable
log is at-least-once **up to the last flush** (unflushed changes are lost on crash — same as
EVENTUAL data). Ordering holds only within one process/file. A change carries the NEW value of
kv/docs writes — **do not stream-capture plaintext secrets via kv/docs**; appconfig/sessions/
apikeys do NOT emit in v1.

## Change record (`domains/changes/records.py`)
```python
@dataclass(frozen=True)
class Change:
    seq: int            # global monotonic, +1 per recorded change, gap-free
    op: str             # kv: "set"|"delete";  docs: "insert"|"update"|"replace"|"delete"
    domain: str         # "kv" | "docs"
    collection: str     # kv namespace / docs collection
    key: str            # kv key / docs _id
    value: Any | None   # NEW value; None for delete or when omitted
    value_omitted: bool # True when value exceeded the size cap (consumer re-reads)
    ts: int
```

## Capture (council C1: central, under the orchestrator lock)
- `ChangesDomain` exposes an internal `_record(op, domain, collection, key, value)` called by
  kv and docs at their COMMIT/publish points, INSIDE `orchestrator.command()` — so seq
  assignment and ordering are serialized for free.
- HOT-PATH SHORT-CIRCUIT: kv/docs call `_record` only when `infra.changes.active` is True
  (any live subscriber OR durable capture enabled). When inactive, zero overhead beyond a bool.
- v1 emit sites:
  - kv: `set` (op="set", value=new) and `delete` (op="delete", value=None). Both EVENTUAL and
    STRICT paths emit (emit after the in-memory publish; for STRICT, after commit/publish).
  - docs: `insert` ("insert"), `update_one`/`update_many` & `replace` ("update"/"replace"),
    `delete_one`/`delete_many` ("delete"). For multi-doc ops, emit one Change per affected _id.
- Value size cap: `CHANGE_VALUE_MAX_BYTES = 65536` on the serialized value → store None +
  `value_omitted=True`.

## Seq (council C4)
- A single global monotonic counter held by ChangesDomain. On init, initialize from
  `MAX(seq)` in the durable `change_log` table (or 0). Every `_record` does `seq += 1`.
- With durable capture on, the counter survives restart (resumes past the persisted max).
  Live-only (no durable) resets to 0 on restart — documented.

## Delivery
### Live callbacks (always available; OFF the hot path — council cross-cutting)
- `subscribe(callback, *, domains=("kv","docs"), namespace=None, prefix=None) -> str` (sub_id).
- `unsubscribe(sub_id) -> bool`.
- `_record` enqueues the Change onto an internal `queue.Queue`; a single daemon delivery
  thread drains it and invokes matching callbacks. A slow/raising callback MUST NOT block
  writers or other subscribers (errors isolated; routed to `on_error` if set). The write path
  only does: build Change + `queue.put_nowait` (+ optional durable buffer append) — never calls
  user code.
- Filtering: a subscriber receives a Change iff `domain in domains` and (namespace is None or
  collection==namespace) and (prefix is None or key.startswith(prefix)).

### Durable cursor log (opt-in)
- Enabled via `Infra(capture_changes=True)` (config flag) or `infra.changes.enable_durable()`.
- When enabled, `_record` also buffers the Change for durable persistence; rows are written to
  the `change_log` table via the EVENTUAL dirty-batch mechanism (flushed by `infra.flush()` /
  background flush) — so durable capture does NOT add an fsync per write (durability ≤ source;
  honest: unflushed changes lost on crash). Provide `infra.changes.flush()` + dirty_count().
- Cursor read (replay / catch-up / reconnect):
  `read(after_seq=0, *, limit=100, domains=None, namespace=None, prefix=None) -> list[Change]`
  returns flushed changes with `seq > after_seq` in ascending seq order, filtered. Gap-free,
  no dupes. `latest_seq() -> int`.

## SQLite (sqlite_store.py; bump schema version)
```sql
CREATE TABLE IF NOT EXISTS change_log (
    seq        INTEGER PRIMARY KEY,   -- == Change.seq (assigned by ChangesDomain, not autoinc)
    op         TEXT NOT NULL,
    domain     TEXT NOT NULL,
    collection TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      BLOB,                  -- serialized new value, or NULL
    serializer TEXT,
    value_omitted INTEGER NOT NULL DEFAULT 0,
    ts         INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_change_log_filter ON change_log(domain, collection, seq);
```
Retention: `infra.changes.prune(before_seq)` and an optional `change_log_retention` config wired
into the existing maintenance/recover cycle (follow the other retention settings' pattern).

## Wiring
- `infra.py`: `self.changes = ChangesDomain(self)` (construct EARLY — before kv/docs so they can
  reference it; or have kv/docs reference `self._infra.changes` lazily at call time). Add
  `capture_changes: bool = False` Infra param. Include changes.flush() in `flush("all")`. Stop
  the delivery thread in `close()`.
- kv/docs: add the `_record` emit calls guarded by `if self._infra.changes.active:`.
- async_infra.py: `self.changes = _AsyncDomainProxy(self._infra.changes)`.
- metrics/admin: `pyinfra_changes_seq` (latest seq) + subscriber count (try/except wrapped).

## Rigor artifacts & gates
1. **Frozen unit tests** `tests/test_changes.py` (`# FROZEN`): live subscribe receives kv/docs
   ops (async — wait/poll with timeout); filtering by domain/namespace/prefix; unsubscribe;
   delete events; value size-cap omission; slow/raising callback does NOT block writers or
   drop other subscribers' delivery; durable read cursor returns gap-free ordered changes after
   a seq; latest_seq; durable survives close/reopen (seq resumes; replay works); inactive →
   no overhead path (no rows written, no thread churn when never enabled).
2. **Hypothesis differential** `tests/test_changes_hypothesis.py` (`# FROZEN`): drive a random
   sequence of kv/docs ops with durable capture on; assert the durable change feed read in seq
   order EXACTLY equals the operation history (op/domain/collection/key/new-value), seq is
   strictly monotone +1 gap-free, and a cursor consumer reading in pages sees every change
   exactly once in order. THIS is the core correctness proof. Plus a stateful machine: live
   subscriber's received list (after draining) is an in-order subsequence matching the ops.
3. **Z3 formal model** `formal/models/changes_log.py` (+ wire into check.py & mutation_check.py):
   model the change-log as a transition system; invariants CH1 seq strictly-increasing &
   gap-free, CH2 recorded order == commit order, CH3 cursor read(after=s) returns exactly
   seq>s in order (completeness+no-dupes). Each must be PROVED/NO_CE and KILLED by a mutant.
4. **Gates:** ruff + mypy new files; `pytest tests/test_changes*.py -q`; full `pytest tests/ -q`
   (stays green); `python formal/check.py` + `formal/mutation_check.py` (changes_log PROVED/
   NO_CE + mutants killed). Real outputs only; if Hypothesis finds the feed disagreeing with
   the op history, that's a real bug — fix the implementation, not the test.
