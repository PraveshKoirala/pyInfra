---
title: "Public API audit: stop reaching into domain internals"
labels: api-stability
milestone: 1.0 readiness
---
**Read #1 first.** `Infra`'s operational helpers reach directly into domain privates:
`_import_record`/`_import_clear` in `src/pyInfra/infra.py` manipulate `_entries`,
`_dirty_ids`, `_scheduled_by_queue`, `_next_position` etc. for a dozen domains;
`_queue_depths` and `_health_warnings` do similar. Every such reach is a refactoring
landmine and an undocumented coupling. Roadmap item 3 (`docs/roadmap.md`) already calls
this out.

## Goal

Each domain owns narrow, documented internal-API methods (`_reset_state()`,
`_import_one(record)`, `_depth_stats()` — names per a short spec) and `Infra`
orchestrates only through them. Behavior must be **bit-for-bit identical** — this is a
pure seam refactor.

## Method

1. Generate the coupling inventory first: grep `self\.\w+\._` in `src/pyInfra/infra.py`
   and `src/pyInfra/domains/admin/api.py`; check the list into the PR description.
   That inventory is the checklist — no line leaves it without a named replacement.
2. One domain family per commit, gates green at every commit (bisectability matters
   more here than PR size aesthetics).
3. Add a guard test that fails if `infra.py` regrows direct `_underscore` attribute
   access on domain objects (AST or regex scan — crude is fine, absent is not).

## Non-negotiables

- Zero public API change; zero behavior change; all frozen tests untouched and green.
- The new domain methods stay underscore-private (this is not a feature release; #13
  decides what is public).
- Export/import JSONL formats byte-identical before/after (add a round-trip fixture
  comparison test if none pins this).

## Rejected shortcuts

- Renaming `_entries` to `entries` and calling the coupling fixed.
- A single 2,000-line PR across all domains — un-reviewable; the per-domain commit
  discipline is the requirement.
- Skipping the guard test ("we'll be careful") — future agents will not be.

## Acceptance criteria

- [ ] Coupling inventory in PR, fully burned down
- [ ] Guard test in place and frozen
- [ ] Gate stack green at every commit; audit entry
