---
title: "Admin/metrics HTTP hardening: limits, stable schema, adversarial endpoint tests"
labels: hardening
milestone: Operational hardening
---
**Read #1 first.** Roadmap item 4, minus what already landed (bearer-token auth exists —
`bearer_authorized` in `src/pyInfra/admin_server.py`, wired to both servers). Finish the
job on `admin_server.py` and `metrics_server.py`.

## Scope

1. **Request limits:** cap URL length and query-string size; per-connection read timeout
   (a client that connects and sends nothing must not pin a handler thread forever —
   `ThreadingHTTPServer` needs an explicit socket timeout); reject request bodies on GET
   (there is no POST surface — keep it that way, and add the test that proves POST/PUT/
   DELETE return 405).
2. **Stable JSON schema:** document every endpoint's response shape in
   `docs/api.md` (or a dedicated `docs/admin-http.md`); add a frozen test that
   validates live responses against the documented keys — schema drift then fails CI
   instead of breaking someone's dashboard.
3. **Query parameter validation:** `limit` must be bounded (max documented, e.g. 10_000)
   and non-numeric values must 400 with a JSON error, not 500 with a traceback repr.
   Audit the current `int(query.get(...))` calls — they raise ValueError today.
4. **Error hygiene:** 500 responses must not leak internals — no `repr(exc)` with
   paths/state to unauthenticated callers (current `admin_server.py` does exactly this;
   fix it: generic message + server-side counter).
5. **Bind-address warning:** constructing either server with a non-loopback host and no
   token logs a prominent warning (not an exception — Prometheus convention allows it,
   but silence is negligence).

## Rejected shortcuts

- Testing with well-formed requests only. The test file for this issue is adversarial
  by definition: oversized URLs, slow-loris (open socket, drip bytes), wrong methods,
  header injection attempts, `limit=-1`, `limit=99999999999999999999`.
- Documenting the schema in the PR description instead of the repo.
- Rate-limiting as scope creep — out of scope here; the servers are ops surfaces behind
  a token, not public APIs. Note it as rejected-with-reasoning in the PR.

## Acceptance criteria

- [ ] All five scope items frozen-tested (including the slow-loris timeout with a real
      socket)
- [ ] Documented schema + drift test
- [ ] Gate stack green; audit entry
