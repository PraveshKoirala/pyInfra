---
title: "Embedded read scaling: snapshot reads past the global lock (council required)"
labels: formal-methods, needs-council, agent-guidance
milestone: 1.0 readiness
---
**Read #1 first. This is the most dangerous issue in the backlog.** The single
`RLock` in `src/pyInfra/orchestrator.py` serializes *reads*, so embedded throughput
peaks at one thread (measured: see `benchmarks/PUBLISHABLE_REPORT.md`). Fixing it
touches the formally verified heart of the library. **No implementation PR without a
council-approved design.**

## Why the "obvious" fix is wrong (pre-empting the shortcut)

Swapping `RLock` for a readers-writer lock is **not safe as-is**: domain state is
mutated in place (dicts/lists), and strict publishes assume no reader observes
mid-mutation state. A reader holding a shared lock during `_publish_clean` can see a
half-updated entry. The design must produce **consistent snapshots**, not merely
concurrent entry.

## Candidate designs for the council (evaluate, do not assume)

1. Copy-on-write snapshots: writers replace immutable per-domain snapshots atomically;
   readers dereference without locking. (Memory churn? Measure.)
2. Seqlock-style optimistic reads with retry on version change.
3. Per-domain striped locks (reduces contention, does not remove reader serialization).
4. Do nothing embedded; route scale-out through #10 (direct WAL reads). This is a
   legitimate outcome — the council may conclude the complexity is not worth it.
   Rejecting the feature is success if the reasoning is sound.

## Non-negotiables

- Benchmark **before and after** on GIL CPython AND free-threaded 3.14t — GIL builds may
  show little gain (that fact belongs in the report, not in a drawer).
- Extend `formal/models/orchestrator.py`: O1 (no lost update) and O2 (mutual exclusion)
  must be re-proved with concurrent readers in the model; new invariant for snapshot
  consistency (a read never observes a torn write). Every invariant needs a killing
  mutant — a reader-tearing mutant that survives means the model is vacuous.
- The Hypothesis stateful suite (`tests/test_hypothesis_stateful.py`) must gain a
  concurrent-reader state machine (new file; existing tests frozen).
- Zero public API change. `EVENTUAL`/`STRICT`/`MEMORY` semantics unchanged.

## Rejected shortcuts

- Shipping the RWLock swap with "all tests pass" — the existing tests barely exercise
  read/write races; passing them proves nothing here. The new adversarial suite comes
  first.
- Benchmarking only the read path — writer latency regression matters equally.
- "It's faster on my machine" — the standard benchmark methodology (medians, bands,
  sweep, saturation knee) or it did not happen.

## Acceptance criteria

- [ ] Design doc + council sign-off (including the option-4 do-nothing analysis)
- [ ] Formal model extended, invariants proved, mutants killed
- [ ] New adversarial concurrency tests (frozen), zero modifications to existing ones
- [ ] Published before/after numbers, GIL and 3.14t
- [ ] Gate stack green; audit entry
