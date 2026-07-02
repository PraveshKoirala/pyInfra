---
title: "Sidecar: cross-process pub/sub and config watch via CDC tailing"
labels: sidecar
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #5, #6.** In-process `pub_sub` is callback fanout and cannot
cross a process boundary. The durable substrate already exists: the `changes` domain
(CDC) with formally verified guarantees (CH1: gap-free strictly-increasing seq, CH2:
commit-order capture, CH3: exact-after cursor reads). Build remote subscriptions on it
rather than inventing a second event path.

## Design

- Client subscribes with a filter (domain/collection/topic) and a **cursor** (last seen
  seq). The sidecar pushes matching changes as they commit; on reconnect the client
  resumes from its cursor — missed events replay. Delivery is **at-least-once**;
  consumers must be idempotent (document this loudly in the client docs).
- `appconfig.watch` and remote `pub_sub.subscribe` are both mapped onto this mechanism.
- Slow-consumer policy (decide in spec, enforce in code): bounded per-subscription
  buffer; on overflow the sidecar drops the *stream* (not silently the events) and the
  client re-syncs from its cursor. Memory-unbounded buffers are how sidecars OOM.

## Non-negotiables

- Zero event loss across reconnect: kill the connection mid-stream in a test, resume by
  cursor, assert the exact gap-free sequence arrives (leverage CH1/CH3 semantics).
- Subscriptions must not block writers: the push loop reads committed changes; it never
  holds the orchestrator lock while writing to a socket (same rule as #5).
- Retention interaction: a cursor older than `change_log_retention` must produce an
  explicit "cursor expired, full resync required" error — not silent skipping.
  Test it by pruning under an active stale cursor.

## Rejected shortcuts

- ~~An in-memory relay of live `pub_sub` callbacks over sockets~~ — loses every event
  during a reconnect window; that is not a delivery system, it is a demo.
- ~~Unbounded subscription queues~~ / ~~"drop oldest silently"~~ — both hide data loss;
  the spec'd policy makes loss impossible (replay) or explicit (cursor expired).
- ~~Polling every 50ms per subscriber as the only mechanism~~ — an efficient wakeup
  (event/condition on commit) with poll fallback; measure and state idle CPU cost.

## Acceptance criteria

- [ ] Spec section (delivery semantics, filter grammar, slow-consumer policy,
      retention interaction)
- [ ] Frozen tests: reconnect replay exactness, slow consumer, cursor-expired,
      multi-subscriber isolation, writer-not-blocked-by-stalled-subscriber (timed)
- [ ] `appconfig.watch` and `pub_sub` parity documented (what differs remotely and why)
- [ ] Gate stack green; audit entry
