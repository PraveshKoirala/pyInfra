---
title: "Community scaffolding: SECURITY.md, CONTRIBUTING, PR/issue templates that enforce the protocol"
labels: release, meta
milestone: 1.0 readiness
---
**Read #1 first.** The protocol only survives contributors (human or agent) if the
repository's furniture enforces it.

## Scope

1. **SECURITY.md:** private vulnerability reporting (GitHub private advisories),
   supported-versions table, explicit scope statement (what is a vulnerability here:
   e.g., data loss under documented durability, crypto envelope breaks, sidecar auth
   bypass, SSRF in delivery handlers; and what is not: performance, missing features).
   72h acknowledgment target — promise only what one maintainer can keep.
2. **CONTRIBUTING.md** (extend the existing `docs/contributing.md`): the six-gate stack
   verbatim, the frozen-test rule with the E037 precedent, spec-first for new domains,
   council-item etiquette, and the honesty clause: *paste real gate output; NOT RUN is
   an acceptable answer, fabricated green is a ban.*
3. **PR template:** the Definition-of-Done checklist from #1 as literal checkboxes,
   plus required sections: "Gate output", "Frozen tests touched? (must be No)",
   "Audit log entry link".
4. **Issue templates:** bug (with reproduction + `synchronous`/OS/Python fields —
   the E037 class of bug is platform-conditional; capture the platform), feature
   (requires the "which tier per #13" and "why does this belong in core vs user-land"
   questions), and a blank escape hatch.
5. **CODEOWNERS:** maintainer on `src/pyInfra/strict.py`, `persistence/`,
   `orchestrator.py`, `crypto.py`, `formal/` — the correctness core gets a named human
   even when everything else flows.

## Rejected shortcuts

- Copy-pasting a generic OSS template set — every artifact above encodes *this*
  project's protocol; a template that doesn't mention frozen tests or gate output is
  furniture, not enforcement.
- A SECURITY.md that promises a security team and SLAs that don't exist. One honest
  maintainer beats a fictional process.

## Acceptance criteria

- [ ] All five artifacts merged; PR template checklist matches #1's DoD exactly
      (drift test optional but appreciated)
- [ ] README links SECURITY.md and CONTRIBUTING.md
- [ ] Audit entry
