---
title: "Sidecar: direct read-only WAL reads from client processes"
labels: sidecar, needs-council
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #3.** The scale-out prize: clients open the SQLite file
**read-only** and serve hot reads at near-embedded latency while all writes flow through
the sidecar. SQLite WAL gives cross-process snapshot-isolated reads natively. This is
also the pressure release for the single-lock read ceiling (#12) — reads scale across
processes without touching the orchestrator.

## Design constraints (council reviews the staleness contract)

- Open with `file:...?mode=ro` **plus** `PRAGMA query_only=1` on every connection —
  belt and suspenders; a test must prove write attempts fail.
- **The staleness contract is the product.** Direct readers see *flushed* state only:
  `strict` writes are visible after commit; `eventual` writes lag by up to
  `flush_interval`. **No read-your-writes guarantee.** This must be a named, documented
  mode (e.g. `ReadReplica`) with its own API — not a flag that silently changes `get()`
  semantics on the client.
- Scope v1 to SQLite-backed reads that need no in-memory domain state (kv, sessions,
  docs, search, jobs/outbox listings, event_log, audit). Domains whose truth lives in
  process memory (locks, circuit, ranks, cache, in-flight rate windows) are **excluded
  and must raise** if attempted — enumerate the split in the spec by consulting each
  domain's flush behavior, not by guessing.
- Long-running read transactions pin the WAL and can starve checkpoints: read
  connections use autocommit snapshots per query batch, and the docs must warn about
  WAL growth if users hold cursors open.

## Rejected shortcuts

- ~~"Reads work, so writes probably work too"~~ — a client writing directly corrupts the
  single-writer premise. `query_only` + a frozen test proving `INSERT` raises.
- ~~Papering over staleness~~ ("eventually it's fine") — the contract is explicit
  numbers: worst-case lag = flush interval + checkpoint visibility. Measure it in a
  test with a controlled clock, don't hand-wave it.
- ~~Extending the existing `multiprocess=True` flag silently~~ — that flag routes KV
  through the write connection; this is a different mechanism with different semantics.
  Do not conflate them; the spec must state their relationship and likely deprecation
  path for the flag.

## Acceptance criteria

- [ ] Spec: the mode, the domain split, the staleness contract with numbers
- [ ] Frozen tests: write-attempt raises; snapshot isolation across concurrent sidecar
      writes; staleness bound test; excluded domains raise; WAL-growth warning path
- [ ] Benchmark: direct-read latency vs wire-read latency vs embedded (#11 publishes)
- [ ] Gate stack green; audit entry
