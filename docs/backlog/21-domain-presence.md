---
title: "New domain: infra.presence — heartbeat-based liveness/presence tracking"
labels: new-domain
milestone: Domain completeness
---
**Read #1 first. Full rigor loop applies.** "Who is online / which workers are alive"
— currently users abuse `kv` with TTLs for this and get the edge cases wrong.

## Design constraints (spec first: `docs/specs/presence_domain.md`)

1. **Memory durability tier by design** (like locks): presence is ephemeral truth; a
   restart correctly means "everyone offline". Document this prominently — someone will
   file "presence lost on restart" as a bug; the docs pre-answer it. No SQLite table.
   (If observability across restarts is wanted, emit optional event_log entries —
   compose, don't persist presence itself.)
2. API sketch to refine: `heartbeat(scope, member, ttl="30s", meta=None)`,
   `is_present(scope, member)`, `members(scope)` (expired-filtered), `leave(scope,
   member)`, `count(scope)`. Scopes namespace like everything else (tenant-friendly).
3. **Expiry is lazy + swept** — mirror the locks domain's `_drop_if_expired` pattern and
   hook the maintenance loop for the sweep so `members()` on a dead scope doesn't leak
   memory forever. Bound per-scope member count (`BackpressureError` beyond a
   configurable cap — unbounded scopes are a memory DoS).
4. Clock discipline: `clock.now_ms()` only (testability); no `time.time()` sprinkled in
   (and remember E037: never assert on clock deltas in tests — use injected clocks).
5. Optional presence-change callbacks route through `pub_sub` (join/leave/expire
   events), which #8 then gets remotely for free. Do not build a second callback
   registry.

## Rejected shortcuts

- Persisting presence to SQLite "for consistency with other domains" — wrong tier,
  wrong semantics, and it turns every heartbeat into a write amplification problem.
- Implementing as a thin wrapper over `infra.kv` TTLs — kv lacks the scope enumeration,
  the sweep hook, and the bounded-scope guard; half the value is those edges.
- Time-based test assertions (sleep 30s and check). Injected clock or it flakes.

## Acceptance criteria

- [ ] Spec approved; Hypothesis stateful test (heartbeat/expire/leave interleavings vs
      a model dict)
- [ ] Bounds + sweep tested; pub_sub events tested; multi-tenant scoping tested
- [ ] Tier-3 marking; docs; gate stack green; audit entry
