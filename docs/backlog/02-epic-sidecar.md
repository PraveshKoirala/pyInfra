---
title: "[EPIC] Multiprocess sidecar harness (separate distribution)"
labels: epic, sidecar, needs-council
milestone: Multiprocess sidecar
---
**Read #1 first.** This epic tracks the multiprocess story. Sub-issues: #3 (RFC),
#4 (transport), #5 (server), #6 (client), #7 (strict batches), #8 (pub/sub via CDC),
#9 (worker protocol), #10 (direct WAL reads), #11 (packaging/benchmarks).

## The architecture (decided direction, refined by #3's council)

One process — the **sidecar** — owns the database and runs the real, verified `Infra`.
Other processes use a thin client over a local socket that mirrors the `Infra` API.
The verified core is **not modified**. The pitch: start embedded; outgrow one process;
run the same file behind the sidecar with a config change; outgrow that, and the
migration seams (`docs/roadmap.md`) take you to Redis/Celery/Postgres.

## Non-negotiables for every sub-issue

- **The single-owner premise is inviolable.** Exactly one process opens the file
  read-write: the sidecar. Clients get data over the wire or via read-only WAL (#10).
- **The core package does not change** except where an issue explicitly says otherwise
  (and then only additively, full gate stack, council sign-off).
- **No pickle anywhere on the wire.** JSON frames only. A malicious client must not be
  able to execute code in the sidecar, and vice versa.
- **Ships as a separate distribution** (working name `pyinfra-rt-server`), same repo,
  version-pinned to the core. Core keeps zero runtime dependencies; the sidecar should
  too (stdlib sockets are sufficient — see #3).
- **Windows and Linux from day one.** CI proves both.

## Rejected shortcuts (each of these has seduced someone before)

- ~~"Just let every process open SQLite directly"~~ — that forks all 29 domains into
  memory-first and SQLite-direct implementations, doubles the verification surface, and
  silently breaks locks/pubsub/ranks/circuit which are process-memory-only. Rejected as
  the primary architecture. (`multiprocess=True` exists as a narrow KV-read seam; do not
  generalize it without a council.)
- ~~`multiprocessing.Manager` / `BaseManager` proxies~~ — pickle-based RPC (arbitrary
  code execution), unusable across independent service restarts, not cross-language.
- ~~gRPC/protobuf/msgpack dependency~~ — violates the dependency philosophy; JSON over a
  framed socket is enough at these message sizes (see #3 for the numbers).
- ~~Skipping the RFC and "iterating on code"~~ — wire protocols become compatibility
  contracts the moment one user deploys them. Design first (#3).

## Sequencing

#3 (RFC, council) blocks everything. #4→#5→#6 are the spine. #7–#10 build on the spine
and can parallelize. #11 closes the epic. Do not open implementation PRs for #4+ until
#3 is approved.

## Epic-level definition of done

- [ ] A gunicorn-style 4-process app runs against one sidecar with correct semantics
- [ ] The same test corpus passes embedded and remote (#6 parity suite)
- [ ] Strict-batch atomicity formally modeled with mutation teeth (#7)
- [ ] Honest published latency numbers, embedded vs wire (#11)
- [ ] `docs/` explains when to use embedded vs sidecar vs graduate away
