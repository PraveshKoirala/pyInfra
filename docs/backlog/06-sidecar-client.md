---
title: "Sidecar: client library mirroring the Infra API + embedded/remote parity suite"
labels: sidecar
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #3, #4, #5.** A `RemoteInfra` whose surface matches embedded
`Infra` for every allowlisted method, so switching deployment modes is a constructor
change, not a rewrite.

## The deliverable that matters most: the parity suite

Parametrize one test corpus over two fixtures — embedded `Infra` and `RemoteInfra`
against a live sidecar — and run identical assertions. Same results, same exception
types, same edge-case behavior (missing keys, TTL expiry, backpressure errors,
idempotency conflicts). **This suite is the definition of "mirrors the API".** Reuse
existing frozen-test scenarios as the corpus source where practical (do not modify
them; import/parametrize).

## Non-negotiables

- Typed exceptions re-raised from wire error codes: `except BackpressureError:` written
  for embedded code must work unmodified against the client.
- **No silent retry of non-idempotent operations.** A timed-out `jobs.enqueue` without
  an `idempotency_key` must surface the timeout — the caller decides. Retries are
  opt-in and only for ops the RFC marks safe. An agent that adds blanket retry "for
  robustness" has introduced duplicate side effects.
- Connection lifecycle: context manager, reconnect-on-next-call after drop (with the
  retry rule above), configurable per-call deadline.
- Sync client first. Async wrapper only after parity is green (follow the
  `AsyncInfra`/`to_thread` pattern in `src/pyInfra/async_infra.py`).
- Callback-taking methods (`pub_sub.subscribe`, `appconfig.watch`, worker loops) are
  **explicitly not supported** in this issue — they raise a clear
  `NotSupportedRemotelyError` pointing at #8/#9. Silently no-op'ing a subscription is
  the worst possible behavior.

## Rejected shortcuts

- Hand-writing a "close enough" subset and calling gaps "future work" without the
  NotSupported error making every gap explicit and tested.
- Testing the client against a mocked server. The parity suite runs against the real
  daemon; the mock proves nothing about the protocol.
- Duck-typing errors (`RuntimeError` with a message) instead of the real hierarchy.

## Acceptance criteria

- [ ] Parity suite green over both fixtures on both OSes
- [ ] Every allowlisted method covered; every non-allowlisted `Infra` public method
      raises `NotSupportedRemotelyError` (tested exhaustively by introspection)
- [ ] Timeout/reconnect/retry semantics tested incl. the non-idempotent-no-retry rule
- [ ] Gate stack green; audit entry
