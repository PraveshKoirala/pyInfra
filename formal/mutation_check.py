"""Mutation / teeth harness for the pyInfra formal models.

This is how we know the proofs in ``check.py`` are NOT vacuous. For EVERY model,
every invariant must be KILLABLE by at least one deliberately-broken variant of the
model (a "mutant"): a single broken guard / frame / init that SHOULD violate one
named invariant. Each model module exposes::

    def mutants() -> list[tuple[str, TransitionSystem, str]]
        # (mutation_description, mutated_TS, expected_failing_invariant)

For each mutant we run ``bmc(mutant, k)`` and assert the named invariant comes back
as a COUNTEREXAMPLE. We print a table::

    invariant | mutation | KILLED?

and EXIT NONZERO if ANY expected invariant is NOT killed. A surviving mutant means
that invariant is vacuous / too weak and MUST be re-encoded (or reported as a genuine
spec gap).

Every invariant in the whole suite (the 18 crown-jewel invariants + the 11 new ones,
29 total across 9 models) must show KILLED = YES.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from formal._smt import bmc  # noqa: E402
from formal.models import changes_log as m_changes_log  # noqa: E402
from formal.models import circuit as m_circuit  # noqa: E402
from formal.models import counter as m_counter  # noqa: E402
from formal.models import cron as m_cron  # noqa: E402
from formal.models import docs_inc as m_docs_inc  # noqa: E402
from formal.models import durability as m_durability  # noqa: E402
from formal.models import jobs as m_jobs  # noqa: E402
from formal.models import orchestrator as m_orchestrator  # noqa: E402
from formal.models import ratelimit as m_ratelimit  # noqa: E402
from formal.models import strict_tx as m_strict_tx  # noqa: E402
from formal.models import workflow as m_workflow  # noqa: E402

# BMC depth used to hunt for the mutant's counterexample. Generous enough that a
# short violating trace is always found. Cron is a function-style (single-state)
# model -- its violations appear at step 0, so extra depth only bloats the solver
# with identical stutter copies; it gets a small depth.
DEFAULT_DEPTH = 10
DEPTH_OVERRIDE = {"cron": 1}

MODELS = [
    ("durability", m_durability),
    ("strict_tx", m_strict_tx),
    ("orchestrator", m_orchestrator),
    ("circuit", m_circuit),
    ("jobs", m_jobs),
    ("ratelimit", m_ratelimit),
    ("cron", m_cron),
    ("counter", m_counter),
    ("workflow", m_workflow),
    ("docs_inc", m_docs_inc),
    ("changes_log", m_changes_log),
]


class Row:
    def __init__(self, model: str, invariant: str, mutation: str, killed: bool, status: str):
        self.model = model
        self.invariant = invariant
        self.mutation = mutation
        self.killed = killed
        self.status = status


def _run() -> tuple[list[Row], set[tuple[str, str]]]:
    rows: list[Row] = []
    # which (model, invariant) pairs were killed by at least one mutant
    killed_pairs: set[tuple[str, str]] = set()
    # the full set of (model, invariant) pairs in the suite (for coverage check)
    for model_name, module in MODELS:
        if not hasattr(module, "mutants"):
            raise SystemExit(f"model {model_name} exposes no mutants()")
        depth = DEPTH_OVERRIDE.get(model_name, DEFAULT_DEPTH)
        for description, ts, expected_inv in module.mutants():
            results = {r.invariant: r for r in bmc(ts, depth)}
            r = results.get(expected_inv)
            status = r.status if r is not None else "MISSING"
            killed = status == "COUNTEREXAMPLE"
            if killed:
                killed_pairs.add((model_name, expected_inv))
            rows.append(Row(model_name, expected_inv, description, killed, status))
    return rows, killed_pairs


def _all_invariants() -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for model_name, module in MODELS:
        ts = module.make()
        for inv in ts.invariants.keys():
            pairs.append((model_name, inv))
    return pairs


def _print_table(rows: list[Row]) -> None:
    headers = ("model", "invariant", "mutation", "status", "KILLED?")
    cols = [
        [r.model for r in rows] + [headers[0]],
        [r.invariant for r in rows] + [headers[1]],
        [r.mutation for r in rows] + [headers[2]],
        [r.status for r in rows] + [headers[3]],
        [("YES" if r.killed else "NO") for r in rows] + [headers[4]],
    ]
    widths = [max(len(x) for x in c) for c in cols]

    def fmt(vals):
        return " | ".join(str(v).ljust(widths[i]) for i, v in enumerate(vals))

    print(fmt(headers))
    print("-+-".join("-" * w for w in widths))
    for r in rows:
        print(fmt((r.model, r.invariant, r.mutation, r.status, "YES" if r.killed else "NO")))


def main() -> int:
    rows, killed_pairs = _run()
    _print_table(rows)

    survived = [r for r in rows if not r.killed]

    # Coverage: every invariant in the suite must be killed by >= 1 mutant.
    all_invs = _all_invariants()
    uncovered = [p for p in all_invs if p not in killed_pairs]

    print()
    total = len(rows)
    killed = sum(1 for r in rows if r.killed)
    print(f"Mutants run: {total}   KILLED: {killed}   SURVIVED: {total - killed}")
    print(f"Invariants in suite: {len(all_invs)}   covered (killed by >=1 mutant): {len(killed_pairs)}")

    exit_code = 0
    if survived:
        exit_code = 1
        print()
        print("SURVIVING MUTANTS (the named invariant was NOT a COUNTEREXAMPLE -- it is")
        print("vacuous/weak and must be re-encoded):")
        for r in survived:
            print(f"  - {r.model}/{r.invariant} via [{r.mutation}] -> got {r.status}")

    if uncovered:
        exit_code = 1
        print()
        print("UNCOVERED INVARIANTS (no mutant kills them -- add a fault that does):")
        for model_name, inv in uncovered:
            print(f"  - {model_name}/{inv}")

    print()
    if exit_code == 0:
        print("ALL INVARIANTS HAVE TEETH: every invariant is killed by a relevant fault.")
    print(f"exit_code = {exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
