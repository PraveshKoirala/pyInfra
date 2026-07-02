---
title: "Sidecar RFC: wire protocol v1 + transport/packaging decisions (council)"
labels: sidecar, needs-council, agent-guidance
milestone: Multiprocess sidecar
---
**Read #1 and #2 first.** Deliverable: `docs/specs/sidecar-protocol.md`, council-approved,
before any code in #4–#11.

## Questions the RFC must answer (not hand-wave)

1. **Framing.** Proposal: length-prefixed JSON (`4-byte big-endian length + UTF-8 JSON`).
   Specify byte order, **maximum frame size** (and the error when exceeded), and behavior
   on oversized/garbage/partial frames. A protocol without a max frame size is a
   memory-exhaustion attack surface.
2. **Handshake.** Version negotiation (`{"v": 1}` exchange) and auth (bearer token,
   compared constant-time — reuse the `bearer_authorized` pattern from
   `src/pyInfra/admin_server.py`). Define what happens on version mismatch: refuse
   loudly, never "best effort".
3. **Request/response model.** Request ids for pipelining; one connection = one client
   session; specify whether requests on one connection execute in order (they should —
   document it).
4. **Error taxonomy over the wire.** Map the `InfraError` hierarchy
   (`src/pyInfra/errors.py`) to structured error codes so the client re-raises the *same
   exception types* embedded code would see. A string `"error": "..."` field is not
   acceptable — parity (#6) depends on typed errors.
5. **Transport matrix.** Baseline: localhost TCP (works everywhere). Unix domain
   sockets (Linux/macOS) and Windows named pipes as optimizations — decide v1 scope.
   Document explicitly: **no TLS in v1, localhost only**, and what deployment advice
   follows (never expose the port; the token is defense-in-depth, not a perimeter).
6. **Method allowlist.** The exact set of `(domain, method)` pairs exposed in v1, chosen
   from the ~320 public methods. Anything not listed is rejected by the server. This
   list is a compatibility contract — start narrow (kv, cache, counters, sessions,
   flags, rate_limits, locks, idempotency, jobs, outbox, scheduler read APIs, health).
7. **Timeouts and cancellation.** Client-side deadline per request; server-side
   handling of a client that disappears mid-request.
8. **Packaging.** Same repo, second distribution; name; version-pinning policy
   (`pyinfra-rt-server X.Y.Z` requires `pyinfra-rt==X.Y.*`?); protocol version vs
   package version.

## Non-negotiables

- JSON only. No pickle, no marshal, no code in messages.
- The protocol document is normative: numbered requirements (MUST/SHOULD), not prose vibes.
- Include a "future compatibility" section: how v2 will be introduced without breaking
  v1 clients.

## Rejected shortcuts

- Designing only the happy path. The RFC must specify malformed input, auth failure,
  version mismatch, oversized frames, mid-request disconnect, and slow clients.
- "We'll use HTTP because it exists." Per-request HTTP overhead is unjustifiable at
  4–50µs op costs; a persistent framed socket is the design. (The RFC may note HTTP as a
  rejected alternative with reasoning.)
- Deferring the allowlist ("expose everything via getattr"). That is an RCE-adjacent
  pattern and voids API-stability guarantees.

## Acceptance criteria

- [ ] `docs/specs/sidecar-protocol.md` with numbered normative requirements
- [ ] Council (3 independent reviewers) signed off; objections and resolutions recorded
- [ ] Worked byte-level example of one full session (handshake → auth → 2 requests → close)
- [ ] Audit log entry
