# Spec: `infra.docs` — document/entity store (MongoDB-lite over SQLite JSON1)

**Status:** FROZEN (council E013 + decision E014). The primary business-data store. Honest
scope: single-node, single-writer, bounded query dialect. NOT MongoDB at scale.

## Navigational map
- **Provides:** `infra.docs` (DocsDomain) — collections of JSON documents with filtered
  queries, expression indexes, partial updates.
- **Depends-on:** SQLite JSON1 (`json_extract`, `json_set`, `json_remove`), orchestrator,
  serializer, sqlite_store, strict transaction path.
- **Consumed-by:** end users (primary data layer), tenants.export (future), README.

## Durability (E014)
- **STRICT write-through only in v1.** Every insert/update/delete commits to SQLite before
  returning (crash-safe), following the appconfig/sessions write-through idiom + the
  orchestrator `command()` gate. No `durability=` parameter in v1 (do not expose a knob we
  don't honor). Bulk speed comes from transactional `insert_many` (one BEGIN IMMEDIATE /
  COMMIT around all rows). Eventual-docs deferred (recorded rationale: query consistency
  over a memory+SQLite hybrid is a correctness risk).
- In-memory cache is OPTIONAL and must never diverge from SQLite. SIMPLEST CORRECT CHOICE:
  query directly from SQLite (no doc cache); this guarantees consistency. Use SQLite as the
  single source of truth for docs. (KV-style caching is NOT required and is discouraged here.)

## SQLite schema (add to sqlite_store.py migrate(); bump schema version)
```sql
CREATE TABLE IF NOT EXISTS documents (
    collection TEXT NOT NULL,
    id         TEXT NOT NULL,
    data       TEXT NOT NULL,          -- full JSON document, includes "_id"
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (collection, id)
);
CREATE INDEX IF NOT EXISTS idx_documents_collection ON documents(collection);

CREATE TABLE IF NOT EXISTS document_indexes (   -- registry of user-created field indexes
    collection TEXT NOT NULL,
    field      TEXT NOT NULL,
    unique_ix  INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (collection, field)
);
```
Field indexes are real SQLite expression indexes named
`ixq_<collection>_<field-sanitized>` on `json_extract(data, '$.<field>')` (and a UNIQUE
variant when requested). The `document_indexes` registry lets `list_indexes` work and lets
indexes be recreated on open if needed.

## Public API (exact)
```python
class DocsDomain:
    # ---- writes (all STRICT write-through) ----
    def insert(self, collection: str, doc: dict, *, doc_id: str | None = None) -> str:
        """Insert one doc. _id resolution: explicit doc_id arg > doc['_id'] > uuid4().hex.
        Stores the doc with '_id' set. Raises KeyError/ValueError on duplicate _id."""
    def insert_many(self, collection: str, docs: list[dict]) -> list[str]:
        """Insert many in ONE transaction (durable + fast). Returns ids in order.
        All-or-nothing: any failure rolls the whole batch back."""
    def replace(self, collection: str, doc_id: str, doc: dict) -> bool:
        """Full replace of the doc body (keeps the same _id). False if not found."""
    def update_one(self, collection: str, filter: dict, changes: dict, *, upsert: bool=False) -> int
    def update_many(self, collection: str, filter: dict, changes: dict) -> int
        """`changes` is EITHER an operator doc (keys among $set/$inc/$unset) OR, if it has
        no operator keys, a full replacement of the body (except _id). Returns # modified.
        $set: json_set each path. $unset: json_remove. $inc: numeric add — absent field
        treated as 0; non-numeric existing value -> ValueError (no silent coercion).
        upsert: if no match, insert (filter's plain-equality fields + $set fields form the doc)."""
    def delete_one(self, collection: str, filter: dict) -> int
    def delete_many(self, collection: str, filter: dict) -> int
    def drop_collection(self, collection: str) -> int   # returns # docs removed

    # ---- reads ----
    def get(self, collection: str, doc_id: str) -> dict | None
    def find(self, collection: str, filter: dict | None = None, *,
             sort: list[tuple[str,int]] | None = None, limit: int | None = None,
             skip: int = 0) -> list[dict]
    def find_one(self, collection: str, filter: dict | None = None, *,
                 sort: list[tuple[str,int]] | None = None) -> dict | None
    def count(self, collection: str, filter: dict | None = None) -> int
    def exists(self, collection: str, filter: dict) -> bool

    # ---- raw SQL escape hatch (advanced; documented as trusted-input only) ----
    def find_sql(self, collection: str, where: str, params: tuple = (), *,
                 order_by: str | None = None, limit: int | None = None) -> list[dict]
        """`where` is a SQL boolean fragment over the row; reference fields via
        json_extract(data,'$.field'). Params are bound (use ? placeholders). NEVER
        interpolate untrusted input into `where`. This is the pressure valve so the dict
        dialect never has to grow into a full query language."""

    # ---- indexes ----
    def create_index(self, collection: str, field: str, *, unique: bool=False) -> None
    def drop_index(self, collection: str, field: str) -> bool
    def list_indexes(self, collection: str) -> list[dict]
    def collections(self) -> list[str]
```

## Filter dialect (bounded — exactly these, council D2)
A filter is a dict; multiple keys are AND-ed. Each value is either a scalar (equality) or an
operator dict. Supported operators ONLY:
`$eq, $ne, $gt, $gte, $lt, $lte, $in (list), $nin (list), $exists (bool)`.
- Nested fields via dot path: `"address.city"` → `json_extract(data,'$.address.city')`.
- Comparisons use SQLite's natural typing on the extracted JSON value; document the
  number-vs-string comparison caveat.
- `$exists: true/false` → `json_extract(...) IS NOT NULL` / `IS NULL` (note: a JSON null
  value reads as SQL NULL — document this).
- ANY other operator key (e.g. `$or`, `$regex`) → raise `ValueError` with a clear message
  naming the supported set. Do NOT silently ignore. (Honest boundary, not half-Mongo.)
- Translate every filter to a PARAMETERIZED WHERE clause (no string interpolation of values).

## Honest limitations (must appear in README + docstring)
Single-node, single-writer; no sharding/replication; no aggregation pipeline; no $or/$regex/
array operators in v1; STRICT write ceiling ~8k/s (no concurrency benefit — one RLock + one
SQLite writer). Unindexed `find` is a full scan. "Mongo ergonomics for data that fits one box."

## Wiring
- `infra.py`: import `DocsDomain`, add `self.docs = DocsDomain(self)` in the domain try-block.
- `async_infra.py`: add `self.docs = _AsyncDomainProxy(self._infra.docs)`.
- `metrics_server.py` + admin: add `pyinfra_docs_collections_total` and per-collection doc
  counts (try/except wrapped, like the other new domains).
- `__init__.py`: no new export needed (DocsDomain reached via Infra).

## Rigor loop — required artifacts & gates (the whole cavalry, each tool where it FITS)
1. **Frozen unit tests** `tests/test_docs.py` (`# FROZEN`): insert/get/_id-autogen/duplicate;
   insert_many transactional all-or-nothing (one bad doc rolls back the batch); find with
   every operator incl. nested paths + sort + limit + skip; unsupported operator → ValueError;
   $set/$inc/$unset incl. $inc-on-absent (=amount) and $inc-on-nonnumeric (ValueError);
   replace; upsert; delete_one/many; create_index/list/drop; unique index rejects dup;
   find_sql; drop_collection; STRICT durability (write then reopen DB → present).
2. **Hypothesis DIFFERENTIAL (the primary correctness proof for the query engine)** in
   `tests/test_docs_hypothesis.py` (`# FROZEN`): generate random doc sets + random filters
   (over the supported operators) and assert `find()` returns EXACTLY the set a brute-force
   pure-Python reference matcher returns over the same docs. This is the right tool for a
   JSON matcher (Z3 is not). High max_examples.
3. **Hypothesis INDEX/SCAN EQUIVALENCE invariant**: for random data+filters, the result set
   is identical with vs without a created index on the queried field (indexes change speed,
   never results). Plus a Hypothesis stateful machine (insert/update/delete/get vs a dict
   model) for lifecycle consistency, and durable reopen checks.
4. **Z3 formal model** `formal/models/docs_inc.py` (+ wire into check.py & mutation_check.py):
   model `$inc` under serialized vs interleaved updates — prove serialized $inc never loses
   an increment (reuse the counter CT2 idiom). Must have teeth in the mutation harness.
   (We use Z3 only where it fits — atomic-update algebra — and differential testing for the
   query matcher; this division is itself the honest methodological choice, recorded.)
5. **Gates (run + capture):** `ruff check src/pyInfra/domains/docs`, `mypy` the new domain
   file, `pytest tests/test_docs.py tests/test_docs_hypothesis.py -q`, full `pytest tests/ -q`
   (must stay green), `python formal/check.py` + `python formal/mutation_check.py` (the new
   docs_inc invariant must be PROVED/NO_CE and KILLED by its mutant).
