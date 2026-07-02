---
title: "Long-run soak harness (1h / 8h / overnight) with asserted thresholds"
labels: hardening
milestone: Operational hardening
---
**Read #1 first.** Roadmap item 1. The 60-second sustained test proves no fast leak;
production runs for weeks. Build the harness that catches slow leaks, WAL creep, and
scheduler drift.

## Scope

`benchmarks/soak.py` exists as a seed — extend it into a configurable harness
(duration, workload mix) that runs, simultaneously: background flush loops, scheduler
ticks with real cron schedules, job + outbox workers with a realistic failure rate
(~1% handler exceptions), retention pruning, periodic `backup()` + `checkpoint_wal()`
+ `verify()`, and a mixed KV/session/docs/rate-limit request load.

## Non-negotiables — the harness *asserts*, it does not just log

Machine-readable output (JSONL samples every N seconds) plus hard exit-code-failing
thresholds, configurable, with defaults justified in the doc:

- RSS growth after warmup: < X MB/hour (derive X from the 60s baseline methodology,
  don't invent it)
- WAL size bounded across checkpoints; DB growth consistent with retention settings
- Throughput drift < Y% between first and last quartile
- Zero dead/failed jobs beyond the injected failure budget; zero unexpected
  `health()["warnings"]`; zero background-loop errors beyond budget
- Post-run: clean `close()`, reopen, `verify()` green, and a final crash-recovery pass
  (kill mid-soak, reopen, verify) as a separate mode

## CI integration

`workflow_dispatch` + weekly `schedule` job running the 1h profile on ubuntu. The
overnight profile stays manual (documented invocation). Do not attach it to every PR —
signal, not ritual.

## Rejected shortcuts

- A soak that only prints numbers a human must eyeball. Thresholds or it is not a gate.
- Pure-KV workload ("it's the hot path") — the point is *interaction* over hours:
  scheduler × retention × backup × workers.
- Warmup-free measurement (first-minute allocator noise becomes a false leak signal).

## Acceptance criteria

- [ ] Harness with profiles (smoke=5min for CI-of-the-harness-itself, 1h, 8h, overnight)
- [ ] Thresholds asserted; JSONL samples emitted; report generator
- [ ] Weekly CI job green at least once before merge (paste the run link)
- [ ] `docs/durability-capacity.md` gains the soak methodology section
- [ ] Audit entry with the first real 8h result (real output, or NOT RUN + why)
