---
title: "Retention safety: dry-run prune, minimum-retention guards, audit warnings"
labels: hardening
milestone: Operational hardening
---
**Read #1 first.** Roadmap item 6. `prune()` deletes audit records and event logs —
data with legal weight. Today one bad `older_than` argument silently destroys history.

## Scope

1. **`prune(..., dry_run=True)`** → counts by domain that *would* be deleted, plus
   oldest/newest timestamps in the would-delete set. Zero writes (assert DB
   byte-identical in a test).
2. **Minimum retention guards:** `Infra(min_audit_retention="90d", ...)` (audit and
   event_log at minimum). A `prune(older_than="1d")` that violates the floor raises
   `ConfigurationError` — it does not clamp silently (silent clamping hides operator
   error; loud refusal surfaces it).
3. **Compliance-sensitive warning:** pruning audit/event_log emits a structured audit
   record *about the prune itself* (what was deleted, range, who/config triggered) —
   the deletion of history must itself be history. Write this record `strict` and
   guarantee it survives the prune it describes (ordering test).
4. `prune_configured()` respects the same floors; misconfiguration (retention below
   floor) fails at `Infra(...)` construction, not at 3am when the maintenance loop runs.
5. CLI `pyinfra-rt prune --dry-run` surfacing the report; `--force` NOT added (the
   guard is config, not a flag to reflex-type).

## Rejected shortcuts

- Clamping instead of raising (see above — hiding operator error is the failure mode).
- Dry-run implemented as a separate estimation query that can drift from the real
  delete's WHERE clause — derive both from one query builder, and add a test that the
  dry-run count equals the subsequent real delete count on a fixed dataset.
- Logging the prune-audit record `eventual` (it can be lost with the crash that follows
  a bad prune — exactly when you need it).

## Acceptance criteria

- [ ] Frozen tests: dry-run exactness (count parity with real run), floor enforcement
      at construction and at call, prune-audit record survival ordering
- [ ] `docs/durability.md` retention section updated with the legal-implications note
- [ ] Gate stack green; audit entry
