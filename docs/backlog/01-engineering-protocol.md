---
title: "[META] Engineering protocol — read this before touching anything"
labels: meta, agent-guidance
milestone: none
---
This issue is the contract for every PR in this repository, human or agent. Every other
issue assumes you have read it. PRs that violate it get closed without review.

## The project premise (do not "simplify" it)

pyInfra is an **embedded, single-writer, memory-first** operational runtime on one SQLite
file. These are load-bearing assumptions, not implementation details:

1. **Exactly one process owns a database file read-write.** Everything in `src/pyInfra`
   is verified under that premise. If your change quietly breaks it, you have not
   "added multiprocess support", you have voided 34 formal invariants.
2. **Memory-first with dirty tracking.** Reads hit process memory; `eventual` writes are
   flushed later; `strict` writes commit to SQLite *before* memory publish. Do not
   reorder publish-before-commit anywhere — that ordering is invariant S2.
3. **JSON-only serialization.** Never introduce pickle, marshal, or eval of stored data —
   a database file must never be able to execute code in the host.
4. **Zero runtime dependencies in the core package.** `cryptography` is an optional
   extra. If your feature "needs" a dependency, your design is wrong or it belongs in a
   separate distribution.
5. **Windows is a first-class platform.** CI runs it. "Works on Linux" is half done.
   Beware: `time.monotonic()` ticks at ~15.6ms on Windows before Python 3.13
   (see AUDIT_LOG E037).

## The gate stack (all must pass, run them yourself, paste real output)

```
python -m pytest tests -q                      # 100% pass (1 known skip)
python -m ruff check src                       # zero findings
python -m mypy src/pyInfra --ignore-missing-imports   # zero errors
python formal/check.py                         # zero counterexamples
python formal/mutation_check.py                # every invariant killed by >=1 mutant
python -m pytest formal/test_differential.py -q
```

If you cannot run a gate, write **NOT RUN** and why. Never fabricate, summarize from
memory, or extrapolate gate output. A dishonest green is worse than a red.

## Frozen tests

Files under `tests/` and `formal/` carry a `# FROZEN` banner. **You may not modify them
to make your code pass.** New behavior gets new tests in new files (also frozen once
merged). The only legitimate frozen-test edit is a demonstrated false failure of the
test *mechanism* (precedent: E037, a clock-resolution artifact) — and that requires a
maintainer-approved issue first, a strictly-stronger replacement assertion, and an
`docs/AUDIT_LOG.md` entry.

## Process

- **Contract first.** Behavior specs go in `docs/specs/` before implementation.
- **Council items.** Issues labeled `needs-council` require an approved design doc
  before any implementation PR. Do not start coding on them speculatively.
- **Audit log.** Every merged change appends an entry to `docs/AUDIT_LOG.md`
  (append-only, never rewrite history).
- **Adversarial tests first.** Write the tests that try to break your feature —
  crash mid-operation, concurrent access, malformed input, resource exhaustion —
  before the happy-path tests.

## Definition of done (every PR)

- [ ] Spec exists (or issue explicitly waives it for trivial scope)
- [ ] All six gates green, output pasted in the PR
- [ ] New behavior covered by new frozen tests, including failure paths
- [ ] No frozen test modified
- [ ] `docs/AUDIT_LOG.md` entry appended
- [ ] Docs updated if public API or durability behavior changed
