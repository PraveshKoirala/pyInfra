# Changelog

All notable changes to pyinfra-rt are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/); versions follow SemVer.
Until 1.0, minor versions may contain breaking API changes (documented here).

## [Unreleased]

### Added
- `Infra(..., synchronous="NORMAL"|"FULL"|"EXTRA")` — configurable
  `PRAGMA synchronous`. The default (`NORMAL`) is process-crash-safe; `FULL`
  and `EXTRA` make strict commits durable across OS crash/power loss. Power-loss
  semantics are now documented per mode in `docs/durability.md`.
- Schema-version guard: opening a database written by a newer pyinfra-rt now
  fails with a clear `PersistenceError` instead of risking silent corruption.
- Optional bearer-token auth for the admin and metrics HTTP servers
  (`start_admin_server(token=...)`, `start_metrics_server(token=...)`),
  compared in constant time.
- `pyinfra-rt` console script (the operational CLI existed but was never wired
  into packaging).
- `py.typed` marker: the library now ships its type information
  (mypy is clean on the entire `src` tree).
- Formal model: strict transactions now model COMMIT failure; new proved
  invariant `S5_failed_commit_resets` (34 invariants total, 22 proved by
  k-induction, all mutation-checked).

### Fixed
- **Data loss:** a failed `COMMIT` inside `infra.strict()` (disk full,
  `SQLITE_BUSY`) left the strict machinery believing it was still inside a
  transaction; every later strict block silently joined a dangling doomed
  transaction and its writes were rolled back at close. Failed commits now
  reset strict state and roll back best-effort. (`docs/AUDIT_LOG.md` E034)
- **Security:** the built-in outbox HTTP delivery handler accepted any URL
  scheme `urlopen` supports — including `file://`, allowing local file reads
  via crafted or imported payloads. Delivery is now restricted to
  http/https at both enqueue and delivery boundaries. (E035)
- Feature-flag percentage rollout truncated float error (`rollout=0.29`
  enabled 28% instead of 29%); now rounds.
- `hashlib.md5` in flag bucketing now passes `usedforsecurity=False`
  (was a hard crash on FIPS-enabled Python; bucketing unchanged).
- Worker, background-loop, and pub/sub handler error buffers are now bounded
  (last 100) instead of growing without limit in long-running processes.
- `workflows` context no longer assigns `None` to the current run if the run
  vanishes mid-handler.

## [0.1.0] - 2026-07-01

Initial release: 29 domains (jobs, workflows, KV, docs, sessions, flags,
webhooks, rate limits, CDC, vault, search, tenants, ...) backed by a single
SQLite file. 450+ tests including crash injection, Hypothesis property and
stateful suites, and real-LiteStream-binary validation; 33 Z3-checked
invariants with mutation-verified teeth; honest single-writer scope.
