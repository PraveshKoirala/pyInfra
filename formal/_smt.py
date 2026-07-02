"""Shared Z3 BMC + k-induction driver for pyInfra formal models.

This is the *exact* contract from docs/specs/formal_verification.md. Builders code
to this. Nothing here is model-specific.

A model is a ``TransitionSystem``:

  * ``declare(step)`` returns a fresh ``State`` (dict name -> z3 symbol) for one
    time step, with every variable name suffixed ``_{step}`` so distinct steps get
    distinct symbols.
  * ``init(s)`` is the initial-state predicate.
  * ``trans(s, t)`` is the transition relation s -> t. It is a *disjunction over
    actions*; each action is a guard conjoined with frame conditions on the
    variables it does not change.
  * ``invariants`` maps an invariant name to a predicate over a single ``State``.

The driver provides two procedures:

  * ``bmc(ts, k)`` — bounded model checking. For each invariant, search for a
    violating trace of length <= k.
  * ``k_induction(ts, k)`` — try to prove the invariant by k-induction.

Both report exactly one of: PROVED / NO_CE_<=k / COUNTEREXAMPLE / UNKNOWN, and a
COUNTEREXAMPLE always carries a readable per-step trace of all state vars.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import z3

State = dict[str, z3.ExprRef]  # variable name -> z3 symbol at one step


class TransitionSystem:
    """Base class documenting the contract; models subclass and fill it in.

    Subclasses must set ``self.name`` and ``self.invariants`` and implement
    ``declare``, ``init`` and ``trans``.
    """

    name: str
    invariants: dict[str, Callable[[State], z3.BoolRef]]

    def declare(self, step: int) -> State:  # pragma: no cover - abstract
        raise NotImplementedError

    def init(self, s: State) -> z3.BoolRef:  # pragma: no cover - abstract
        raise NotImplementedError

    def trans(self, s: State, t: State) -> z3.BoolRef:  # pragma: no cover - abstract
        raise NotImplementedError


@dataclass
class Result:
    invariant: str
    status: str  # "PROVED" | "NO_CE_<=k" | "COUNTEREXAMPLE" | "UNKNOWN"
    k: int
    counterexample: str | None  # printable trace if COUNTEREXAMPLE


# --------------------------------------------------------------------------- #
# Counterexample rendering
# --------------------------------------------------------------------------- #

def _fmt_value(model: z3.ModelRef, sym: z3.ExprRef) -> str:
    """Render the model's value for a symbol, falling back to '?' when the
    solver did not constrain it (don't-care)."""
    val = model.eval(sym, model_completion=False)
    if val is None or val.eq(sym):
        return "?"
    return str(val)


def _render_trace(model: z3.ModelRef, states: list[State], depth: int) -> str:
    """Produce a human-readable per-step dump of all state variables."""
    lines: list[str] = []
    # Use the variable order of step 0 as canonical (all steps share names).
    var_names = list(states[0].keys())
    for i in range(depth + 1):
        s = states[i]
        parts = [f"{name}={_fmt_value(model, s[name])}" for name in var_names]
        lines.append(f"  step {i}: " + ", ".join(parts))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Path construction helpers
# --------------------------------------------------------------------------- #

def _build_states(ts: TransitionSystem, n: int) -> list[State]:
    """Declare states 0..n (inclusive)."""
    return [ts.declare(i) for i in range(n + 1)]


def _path(ts: TransitionSystem, states: list[State]) -> list[z3.BoolRef]:
    """Transition constraints linking consecutive states in ``states``."""
    return [ts.trans(states[i], states[i + 1]) for i in range(len(states) - 1)]


# --------------------------------------------------------------------------- #
# BMC
# --------------------------------------------------------------------------- #

def bmc(ts: TransitionSystem, k: int) -> list[Result]:
    """Bounded model checking to depth k.

    For invariant ``inv`` build:
        init(s0) AND  AND_{i<k} trans(s_i, s_{i+1})  AND  OR_{i<=k} NOT inv(s_i)
    UNSAT   -> NO_CE_<=k
    SAT     -> COUNTEREXAMPLE (trace dumped)
    unknown -> UNKNOWN
    """
    results: list[Result] = []
    states = _build_states(ts, k)
    path = _path(ts, states)

    for name, inv in ts.invariants.items():
        solver = z3.Solver()
        solver.add(ts.init(states[0]))
        for c in path:
            solver.add(c)
        solver.add(z3.Or([z3.Not(inv(states[i])) for i in range(k + 1)]))

        verdict = solver.check()
        if verdict == z3.unsat:
            results.append(Result(name, "NO_CE_<=k", k, None))
        elif verdict == z3.sat:
            model = solver.model()
            trace = _render_trace(model, states, k)
            results.append(Result(name, "COUNTEREXAMPLE", k, trace))
        else:
            reason = solver.reason_unknown()
            results.append(Result(name, "UNKNOWN", k, f"solver returned unknown: {reason}"))
    return results


# --------------------------------------------------------------------------- #
# k-induction
# --------------------------------------------------------------------------- #

def k_induction(ts: TransitionSystem, k: int) -> list[Result]:
    """Try to prove each invariant by k-induction.

    base : SAT?  init(s0) AND path(0..k) AND  OR_{i<=k} NOT inv(s_i)
    step : SAT?  path(0..k+1) AND AND_{i<=k} inv(s_i) AND NOT inv(s_{k+1})

    both UNSAT     -> PROVED
    base SAT       -> COUNTEREXAMPLE  (a real reachable violation)
    step SAT only  -> NO_CE_<=k       (no bounded CE, but induction not closed)
    unknown        -> UNKNOWN
    """
    results: list[Result] = []

    # base uses states 0..k ; step uses states 0..k+1 (declared independently;
    # they are separate solver contexts so sharing symbol names is fine).
    base_states = _build_states(ts, k)
    base_path = _path(ts, base_states)

    step_states = _build_states(ts, k + 1)
    step_path = _path(ts, step_states)

    for name, inv in ts.invariants.items():
        # ---- base case ----
        base = z3.Solver()
        base.add(ts.init(base_states[0]))
        for c in base_path:
            base.add(c)
        base.add(z3.Or([z3.Not(inv(base_states[i])) for i in range(k + 1)]))
        base_verdict = base.check()

        if base_verdict == z3.sat:
            model = base.model()
            trace = _render_trace(model, base_states, k)
            results.append(Result(name, "COUNTEREXAMPLE", k, trace))
            continue
        if base_verdict == z3.unknown:
            results.append(
                Result(name, "UNKNOWN", k, f"base unknown: {base.reason_unknown()}")
            )
            continue

        # ---- step case ----  (base is UNSAT here)
        step = z3.Solver()
        for c in step_path:
            step.add(c)
        for i in range(k + 1):
            step.add(inv(step_states[i]))
        step.add(z3.Not(inv(step_states[k + 1])))
        step_verdict = step.check()

        if step_verdict == z3.unsat:
            results.append(Result(name, "PROVED", k, None))
        elif step_verdict == z3.sat:
            # No bounded CE (base unsat) but induction step did not close.
            results.append(Result(name, "NO_CE_<=k", k, None))
        else:
            results.append(
                Result(name, "UNKNOWN", k, f"step unknown: {step.reason_unknown()}")
            )

    return results
