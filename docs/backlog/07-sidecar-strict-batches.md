---
title: "Sidecar: strict batches over the wire (MULTI/EXEC) + formal model"
labels: sidecar, formal-methods, needs-council
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #5, #6.** Cross-domain atomicity is pyInfra's crown jewel.
Remote clients need it without the foot-gun of holding the global write lock across
network round-trips.

## Design (refine in a short spec before code)

A batch is a client-composed ordered list of operations submitted as **one** request:

```
{"batch": [["kv","set",{...}], ["outbox","enqueue",{...}], ["audit","record",{...}]]}
```

The server executes the list inside a single `with infra.strict():` block. All-or-nothing:
first failure → rollback → structured error identifying the failing index; success →
per-op results array. **Interactive strict over the wire (open block, round-trip, close)
is forbidden by design** — record that decision and its reasoning in the spec.

## Non-negotiables

- Batch ops come from a subset of the RFC allowlist (strict-capable methods only —
  reads inside batches need a decision: likely rejected in v1 for simplicity; decide,
  document).
- Validate the *entire* batch (method names, arg shapes, payload size sum) **before**
  entering the strict block. Never discover a malformed op #3 while ops #1–2 sit in an
  open transaction.
- Batch size limit (ops count and total bytes) with a typed error.
- The E034 lesson applies transitively: a COMMIT failure inside a batch must leave the
  sidecar able to serve the next request; assert `_strict_depth == 0` and connection
  reuse after an injected commit failure.

## Formal obligation (not optional)

Extend `formal/models/strict_tx.py` (or add a sibling model) with a batch abstraction:
N staged ops, atomicity invariant (all-or-nothing observable), commit-failure transition
reusing the S5 shape. Every new invariant needs a killing mutant in
`formal/mutation_check.py` — a proof no mutation can kill is vacuous and will be
rejected (this suite has caught 5 vacuous invariants before).

## Rejected shortcuts

- ~~Client-side "transactions" via compensating best-effort undo~~ — that is not
  atomicity, it is a data-corruption generator with extra steps.
- ~~Holding the strict block open across frames "just for flexibility"~~ — explicitly
  banned; a stalled client would freeze every writer.
- ~~Skipping the formal model because "the core strict is already proven"~~ — the core
  proof says nothing about the batch validation/failure paths you are adding.

## Acceptance criteria

- [ ] Spec section in `docs/specs/sidecar-protocol.md` (council reviews the atomicity
      semantics)
- [ ] Frozen tests: success, mid-batch failure rollback across domains, injected commit
      failure, oversized batch, malformed op rejected pre-transaction
- [ ] Formal model extended; invariant PROVED or NO_CE with documented depth; mutant killed
- [ ] Parity: the same batch semantics exposed embedded (`infra.batch(...)`?) — decide
      and document; if embedded exposure is deferred, say so explicitly
- [ ] Gate stack green; audit entry
