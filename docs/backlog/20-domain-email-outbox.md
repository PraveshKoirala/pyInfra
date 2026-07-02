---
title: "New domain: infra.mail — transactional email/notification outbox"
labels: new-domain
milestone: Domain completeness
---
**Read #1 first. Full rigor loop applies: spec → frozen adversarial tests →
implementation → Hypothesis → audit.** The known missing domain a SaaS hits first:
"send the welcome email exactly-once-ish, transactionally with the signup".

## Design constraints (spec in `docs/specs/mail_domain.md` before code)

1. **It is an outbox specialization, not a mailer.** `infra.mail.send(to, template,
   ctx)` enqueues a durable, strict-by-default outbox item. Delivery happens through
   the existing outbox worker machinery (claim/retry/dead-letter) — do **not** build a
   parallel queue with its own retry logic; compose (`src/pyInfra/domains/outbox/`).
2. **Transport is an adapter interface**, with exactly one built-in: stdlib `smtplib`
   (STARTTLS by default; port/plaintext opt-outs are explicit and warned). Every lesson
   from E035 applies: validate host/port at registration, no scheme surprises, no
   credential logging. SendGrid/SES/etc. adapters are user-land — resist bundling them
   (dependency philosophy).
3. **Templates minimal:** `str.format`-style substitution with missing-key = typed
   error, never silent empty string. Do NOT embed Jinja (dependency + SSTI surface —
   template injection via user-controlled context is the attack to write tests for:
   a context value containing `{other_key}` must not be re-expanded).
4. Suppression list (unsubscribes/bounces) as first-class state: `infra.mail.suppress
   (addr)`; sends to suppressed addresses are recorded-and-skipped, not errored —
   product code should not need try/except around every send.
5. Idempotency: `send(..., idempotency_key=...)` passes through to outbox dedup.
6. Strict-block composability is the headline test: user signup writes kv + audit +
   mail.send in one `strict()` block; crash before commit → no email ever leaves;
   commit → exactly one outbox item exists.

## Testing rules

- **No real network, ever.** An in-process fake SMTP server (stdlib `socketserver`,
  speaking enough RFC 5321 to assert the wire bytes) — not a mock of smtplib internals;
  the fake must catch a broken MAIL FROM the way a mock never will.
- Adversarial: header injection via `to`/`subject` (`\r\nBCC:` — the classic), UTF-8
  addresses/subjects (RFC 2047 encoding), oversized bodies vs `max_payload_bytes`,
  SMTP 4xx (retry) vs 5xx (dead-letter) classification, suppression races.

## Rejected shortcuts

- Direct SMTP send inside `send()` ("simpler") — voids transactionality, blocks the
  caller on network, and is precisely what the outbox pattern exists to prevent.
- `requests`/`httpx`/provider SDKs in core. No.
- Retrying 5xx responses (permanent failures) — classification table goes in the spec.

## Acceptance criteria

- [ ] Spec approved; schema migration additive (bump SCHEMA_VERSION properly)
- [ ] Frozen adversarial suite incl. everything above; Hypothesis for template/encoding
- [ ] Strict-composability + crash test (real kill, `tests/_crash_child.py` pattern)
- [ ] Tier-3/experimental marking per #13; docs page; gate stack green; audit entry
