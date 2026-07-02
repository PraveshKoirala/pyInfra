---
title: "Sidecar: distributed worker protocol (jobs, outbox, workflows)"
labels: sidecar
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #5, #6.** Handler code lives in client processes; execution
must happen where the code is. The domains are already shaped for this — do not reshape
them, wire them.

## Design

- **Jobs/outbox:** `claim / heartbeat(renew) / complete / fail` over the wire is the
  entire protocol. Client worker loops mirror `src/pyInfra/workers.py` against
  `RemoteInfra`. Claim deadlines are computed and enforced **sidecar-side**
  (`requeue_stale`) — never trust a client clock or a client's promise to return.
- **Workflows:** clients register handlers locally and drive `due()` → `resume(run_id)`
  loops. Two clients racing to resume the same run must be safe — verify the domain's
  claim semantics cover remote racing; if resume is not currently claim-guarded,
  add a sidecar-side guard rather than documenting the race away.
- Document execution semantics honestly: **at-least-once**. A worker that completes a
  job but dies before the ack means re-execution. Point users at
  `infra.idempotency` for effect deduplication — this is the pattern the two domains
  were designed to compose.

## Non-negotiables

- A killed worker process (real kill, not exception) must result in its claims being
  requeued after the deadline — end-to-end frozen test with an actual subprocess kill,
  following the `tests/_crash_child.py` pattern.
- Heartbeat extends the deadline; a partitioned worker whose heartbeats stop loses the
  claim; if it comes back and tries to `complete`, it gets a typed stale-claim error
  (assert this — it is the fencing test).
- Two workers, one queue, N jobs: exactly-once *claim* distribution (no job claimed by
  both), tested under real concurrency.

## Rejected shortcuts

- ~~Claiming exactly-once execution~~ — impossible over a network; documenting the truth
  is the feature. Any PR text or docstring saying "exactly-once" without "claim" next to
  it gets bounced.
- ~~Client-side deadline enforcement~~ ("the worker will requeue its own stale claims") —
  dead processes enforce nothing.
- ~~Simulating worker death with a raised exception~~ — kill the process. The exception
  path and the kill path are different code paths; E034 lived in exactly that gap.

## Acceptance criteria

- [ ] Remote worker loops for jobs + outbox with bounded error buffers (mirror
      `ERROR_BUFFER_SIZE` semantics)
- [ ] Frozen tests: subprocess-kill requeue, stale-claim fencing, two-worker exclusivity,
      workflow resume racing
- [ ] Docs: at-least-once semantics + idempotency composition example
- [ ] Gate stack green; audit entry
