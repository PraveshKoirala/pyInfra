"""Formal verification runner for pyInfra.

Imports the five crown-jewel models, runs:
  * bmc(ts, 10)             -- bounded search for counterexamples to depth 10
  * k_induction(ts, k)      -- for k in 1..5, using the smallest k that discharges
                               (PROVED). The reported k is that smallest k; if no k
                               proves it, we keep the best non-CE verdict from the
                               highest k tried.

Prints a results table (model | invariant | status | k), writes/updates
formal/REPORT.md, and EXITS NONZERO if ANY invariant status is COUNTEREXAMPLE.

Result reconciliation per invariant:
  * If k-induction PROVED at some k in 1..5 -> report PROVED with the smallest such k.
  * Else if BMC found a COUNTEREXAMPLE -> report COUNTEREXAMPLE (with trace).
  * Else if BMC found no CE up to 10 -> report NO_CE_<=10.
  * Else (solver unknown everywhere) -> report UNKNOWN.
A COUNTEREXAMPLE from k-induction base case is also surfaced (it is a real
reachable violation) and forces a nonzero exit.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

# Make "formal" importable when run as "python formal/check.py" from repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from formal._smt import Result, bmc, k_induction  # noqa: E402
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

BMC_DEPTH = 10
KIND_RANGE = range(1, 6)  # k = 1..5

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
    def __init__(self, model: str, invariant: str):
        self.model = model
        self.invariant = invariant
        self.status = "UNKNOWN"
        self.k = 0
        self.counterexample: str | None = None
        self.note = ""


def _reconcile(model_name: str, module) -> list[Row]:
    ts = module.make()

    # 1) BMC to depth 10.
    bmc_results: dict[str, Result] = {r.invariant: r for r in bmc(ts, BMC_DEPTH)}

    # 2) k-induction at increasing k; remember the smallest k that PROVED, and the
    #    best (non-CE) verdict observed, plus any CE from the base case.
    proved_at: dict[str, int] = {}
    kind_ce: dict[str, Result] = {}
    kind_best: dict[str, Result] = {}

    for k in KIND_RANGE:
        for r in k_induction(ts, k):
            inv = r.invariant
            if r.status == "PROVED" and inv not in proved_at:
                proved_at[inv] = k
            elif r.status == "COUNTEREXAMPLE" and inv not in kind_ce:
                kind_ce[inv] = r
            # keep the latest verdict as a fallback "best"
            kind_best[inv] = r

    rows: list[Row] = []
    for inv in ts.invariants.keys():
        row = Row(model_name, inv)
        bmc_r = bmc_results.get(inv)

        # A counterexample anywhere is a real finding: prefer to surface it.
        if bmc_r is not None and bmc_r.status == "COUNTEREXAMPLE":
            row.status = "COUNTEREXAMPLE"
            row.k = bmc_r.k
            row.counterexample = bmc_r.counterexample
        elif inv in kind_ce:
            r = kind_ce[inv]
            row.status = "COUNTEREXAMPLE"
            row.k = r.k
            row.counterexample = r.counterexample
        elif inv in proved_at:
            row.status = "PROVED"
            row.k = proved_at[inv]
        elif bmc_r is not None and bmc_r.status == "NO_CE_<=k":
            row.status = "NO_CE_<=k"
            row.k = BMC_DEPTH
        elif bmc_r is not None and bmc_r.status == "UNKNOWN":
            row.status = "UNKNOWN"
            row.k = BMC_DEPTH
            row.note = bmc_r.counterexample or ""
        else:
            row.status = "UNKNOWN"
            row.k = BMC_DEPTH

        rows.append(row)
    return rows


def _print_table(rows: list[Row]) -> None:
    headers = ("model", "invariant", "status", "k")
    widths = [len(h) for h in headers]
    for r in rows:
        widths[0] = max(widths[0], len(r.model))
        widths[1] = max(widths[1], len(r.invariant))
        widths[2] = max(widths[2], len(r.status))
        widths[3] = max(widths[3], len(str(r.k)))

    def fmt(cols):
        return " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(cols))

    line = "-+-".join("-" * w for w in widths)
    print(fmt(headers))
    print(line)
    for r in rows:
        print(fmt((r.model, r.invariant, r.status, r.k)))


def _write_report(rows: list[Row], summary: dict[str, int]) -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "REPORT.md")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")

    lines: list[str] = []
    lines.append("# pyInfra formal verification report")
    lines.append("")
    lines.append(f"Generated: {now}")
    lines.append("")
    lines.append(
        "Driver: Z3 BMC (depth %d) + k-induction (k=1..5, smallest discharging k "
        "reported)." % BMC_DEPTH
    )
    lines.append("")
    lines.append("## Status legend")
    lines.append("")
    lines.append("- `PROVED` — k-induction discharged base + step (unbounded guarantee).")
    lines.append("- `NO_CE_<=k` — BMC found no counterexample up to depth k (bounded).")
    lines.append("- `COUNTEREXAMPLE` — a concrete violating trace (a real finding).")
    lines.append("- `UNKNOWN` — solver returned unknown / timeout.")
    lines.append("")
    lines.append("## Results")
    lines.append("")
    lines.append("| model | invariant | status | k |")
    lines.append("|-------|-----------|--------|---|")
    for r in rows:
        lines.append(f"| {r.model} | {r.invariant} | {r.status} | {r.k} |")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(f"- PROVED: {summary['PROVED']}")
    lines.append(f"- NO_CE_<=k: {summary['NO_CE_<=k']}")
    lines.append(f"- COUNTEREXAMPLE: {summary['COUNTEREXAMPLE']}")
    lines.append(f"- UNKNOWN: {summary['UNKNOWN']}")
    lines.append("")

    ce_rows = [r for r in rows if r.status == "COUNTEREXAMPLE"]
    if ce_rows:
        lines.append("## Counterexample traces")
        lines.append("")
        for r in ce_rows:
            lines.append(f"### {r.model} / {r.invariant} (depth {r.k})")
            lines.append("")
            lines.append("```")
            lines.append(r.counterexample or "(no trace)")
            lines.append("```")
            lines.append("")

    unknown_rows = [r for r in rows if r.status == "UNKNOWN" and r.note]
    if unknown_rows:
        lines.append("## Unknown details")
        lines.append("")
        for r in unknown_rows:
            lines.append(f"- {r.model} / {r.invariant}: {r.note}")
        lines.append("")

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main() -> int:
    all_rows: list[Row] = []
    for model_name, module in MODELS:
        all_rows.extend(_reconcile(model_name, module))

    _print_table(all_rows)

    summary = {"PROVED": 0, "NO_CE_<=k": 0, "COUNTEREXAMPLE": 0, "UNKNOWN": 0}
    for r in all_rows:
        summary[r.status] = summary.get(r.status, 0) + 1

    print()
    print(
        "Summary: PROVED=%d  NO_CE_<=k=%d  COUNTEREXAMPLE=%d  UNKNOWN=%d"
        % (
            summary["PROVED"],
            summary["NO_CE_<=k"],
            summary["COUNTEREXAMPLE"],
            summary["UNKNOWN"],
        )
    )

    ce_rows = [r for r in all_rows if r.status == "COUNTEREXAMPLE"]
    if ce_rows:
        print()
        print("COUNTEREXAMPLES (each is a real finding):")
        for r in ce_rows:
            print(f"\n=== {r.model} / {r.invariant} (depth {r.k}) ===")
            print(r.counterexample)

    _write_report(all_rows, summary)

    exit_code = 1 if ce_rows else 0
    print()
    print(f"Wrote {os.path.join('formal', 'REPORT.md')}")
    print(f"exit_code = {exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
