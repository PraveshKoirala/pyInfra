---
title: "Sidecar: server daemon wrapping one Infra instance"
labels: sidecar
milestone: Multiprocess sidecar
---
**Read #1, #2; blocked by #3, #4.** The daemon that owns the database: accepts framed
connections (#4), dispatches allowlisted requests to a single embedded `Infra`, returns
typed results/errors.

## Design constraints

- **Explicit dispatch table.** A dict mapping `(domain, method)` → handler, generated
  from the RFC allowlist, with per-method argument validation. **Never**
  `getattr(infra, domain)(...)` on client-supplied strings — that turns every private
  method and future addition into remote attack surface.
- **Never hold the orchestrator lock across socket I/O.** Execute the Infra call,
  release, then serialize and send. A slow client must not be able to stall every other
  client's writes. This is the sidecar's equivalent of the E034 lesson: the failure
  path (slow/broken client) is where the design earns its keep.
- **Bounded concurrency.** Fixed-size thread pool (size configurable); when saturated,
  new requests receive a structured busy error mapped to `BackpressureError` — never an
  unbounded thread-per-connection spawn.
- **Graceful shutdown**: stop accepting, drain in-flight requests (deadline), `flush()`,
  `close()`. A SIGTERM/CTRL_BREAK test must show zero lost acknowledged writes.
- **Serialization boundary**: results are JSON-safe already (core is JSON-only); map
  dataclasses via their existing dict forms. Reject non-JSON-serializable *arguments*
  with a typed error, not a traceback dump (no internal paths/state in error payloads).
- Liveness (`ping`) and readiness (Infra open + last flush age) built into the protocol.

## Operational deliverables

- `python -m pyinfra_server --db app.db --port ... --token-env ...` entrypoint
  (token from env/file, **never** a CLI argument — process lists leak).
- Supervision documentation: systemd unit and Windows service (NSSM or `sc`) examples.

## Rejected shortcuts

- Thread-per-connection without limits ("it's just a few workers" — until a reconnect
  storm).
- Logging request payloads (session tokens and app data flow through here).
- Catch-all `except Exception: pass` in the request loop. Every handler error maps to
  the RFC error taxonomy; unexpected errors close the connection loudly and are counted
  in a server-side metric.
- Skipping the graceful-shutdown drain because "tests pass without it".

## Acceptance criteria

- [ ] Daemon + frozen tests: concurrent clients, saturation behavior, slow-client
      isolation (one stalled client, others unaffected — timed assertion), graceful
      shutdown under load, SIGTERM zero-loss test
- [ ] Dispatch table generated from / checked against the RFC allowlist (test enforces sync)
- [ ] Gate stack green; audit entry
