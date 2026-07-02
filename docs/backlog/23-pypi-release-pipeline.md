---
title: "PyPI release pipeline: trusted publishing, TestPyPI rehearsal, tag-driven"
labels: release
milestone: 1.0 readiness
---
**Read #1 first.** Ship `pyinfra-rt` to PyPI with a pipeline that cannot leak
credentials and cannot publish an untested artifact.

## Scope

1. **Trusted publishing (OIDC)** via `pypa/gh-action-pypi-publish` — no long-lived API
   token stored anywhere. Configure the PyPI publisher for this repo/workflow/
   environment; document the clicks in `docs/releasing.md`.
2. **Tag-driven with gates:** workflow fires on `v*` tags only, and *requires* the full
   CI (all existing jobs, including formal) green on that exact SHA before build/upload.
   A GitHub `environment` with required reviewer = the maintainer, so a tag alone
   cannot publish — a human confirms.
3. **TestPyPI rehearsal first:** the workflow publishes every tag to TestPyPI, then
   waits for the environment approval to promote to real PyPI. First release rehearses
   end-to-end on TestPyPI including `pip install --index-url ... pyinfra-rt` smoke test
   (import, open a db, kv round-trip, CLI `--help`) on both OSes.
4. **Version single-sourcing:** version lives in exactly one place; the workflow fails
   if tag != package version != CHANGELOG's top released section. That three-way check
   is a script with tests, not a review-time eyeball.
5. **Artifact hygiene:** sdist + wheel; `twine check` passes; wheel contains `py.typed`
   and no test/bench/`.testdata` files (assert on the file listing — a leaked test db
   in an sdist is an embarrassing classic).

## Rejected shortcuts

- A `PYPI_API_TOKEN` secret ("simpler than OIDC") — rejected; trusted publishing exists
  precisely to kill that credential class.
- Publishing on push-to-main or on a workflow_dispatch with no environment gate.
- Skipping the TestPyPI rehearsal for "such a small release".
- Bumping `Development Status :: 4 - Beta` to Production as part of this issue — that
  classifier changes when #13's tier-1 guarantees ship, not when the pipeline does.

## Acceptance criteria

- [ ] Workflow merged; one full TestPyPI rehearsal executed with the smoke test green
      on both OSes (paste run links — real output or NOT RUN)
- [ ] Three-way version check script + test
- [ ] `docs/releasing.md`: the exact release runbook (tag, watch, approve, verify)
- [ ] No real-PyPI publish happens under this issue without the maintainer's explicit
      approval action — the pipeline existing is the deliverable, not a release
- [ ] Audit entry
