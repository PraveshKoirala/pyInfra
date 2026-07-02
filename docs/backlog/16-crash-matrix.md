---
title: "Crash matrix: real process-kill coverage for every crash window"
labels: hardening, formal-methods
milestone: Operational hardening
---
**Read #1 first.** Roadmap item 2. Crash injection exists (`tests/test_crash_injection.py`,
`tests/_crash_child.py`, `benchmarks/capacity.py --crash-check`) but covers a subset of
windows. Every distinct crash window gets a cell in a matrix; every cell gets a real
killed-process test and a documented expected outcome per durability mode.

## The matrix (rows × durability modes where applicable)

Crash during: strict transaction (pre-commit / post-commit-pre-publish), eventual flush
(mid-batch), backup(), checkpoint_wal(), VACUUM, while jobs claimed, while outbox items
claimed, with background loops mid-tick, with workers mid-handler, during schema
migrate() on first open, during prune, during export and import (half-written JSONL /
half-imported records).

For each cell document in `docs/durability-capacity.md`: what is guaranteed lost, what
is guaranteed kept, what is indeterminate-but-safe (e.g., a job that ran but whose
completion was lost → re-run; cite the idempotency composition).

## Non-negotiables

- **Real kills** (`Process.kill()` / `os._exit` in child) at windows forced by
  synchronization hooks or file-based rendezvous — *not* raised exceptions, *not*
  mocks. The exception path and the kill path differ; bugs live in the difference.
- Post-crash: reopen, `verify()`, then domain-level assertions. "It reopens" is not
  the bar; "the expected-outcome table holds" is.
- Windows + Linux in CI (process semantics differ; that is the point).
- Import-crash cells must also assert the *guard* behavior: a half-imported dataset
  is detectable (ties into #17's checksums — coordinate, don't duplicate).

## Rejected shortcuts

- Sleep-based race timing ("kill after 50ms and hope") — flaky and meaningless. Use
  deterministic rendezvous (the existing crash tests show the pattern).
- Testing only `synchronous=NORMAL` — the matrix explicitly gains FULL columns for the
  strict rows (that is the power-loss story's process-crash proxy).
- Marking indeterminate cells as "pass" without documenting *why* indeterminate is safe.

## Acceptance criteria

- [ ] Matrix table in docs, every cell linked to its test
- [ ] All cells green on both OSes
- [ ] Any cell that FAILS is a finding: file it as its own bug issue before papering —
      finding real bugs here is success, not failure
- [ ] Audit entry summarizing findings (this suite has caught real bugs before; expect to)
