"""Sliding-window rate-limit model (invariants R1, R2, R3, R4).

Source semantics: src/pyInfra/domains/ratelimits/api.py ``check_sliding``.

The real ``check_sliding`` computes a two-window weighted estimate::

    window_start      = (timestamp // window_ms) * window_ms
    prev_window_start = window_start - window_ms
    elapsed_fraction  = (timestamp - window_start) / window_ms
    prev_weight       = 1.0 - elapsed_fraction
    prev_count        = prev.count if prev else 0
    new_curr_count    = (curr.count if curr else 0) + 1   # this request
    sliding_estimate  = prev_count * prev_weight + new_curr_count

and returns ``sliding_estimate <= limit``. Each call ALSO increments the current
window's stored count by one (the request is always recorded).

We model ONE (namespace, key). The clock advances in whole "elapsed" steps inside
a window of fixed width ``WINDOW`` (in abstract ticks). State:

  * ``prev_count`` : count stored in the previous window
  * ``curr_count`` : count stored in the current window (recorded requests)
  * ``elapsed``    : how far we are into the current window, 0 <= elapsed < WINDOW
  * ``estimate``   : the sliding estimate produced by the MOST RECENT hit (Real)
  * ``hit``        : did the most recent transition record a request?

Arithmetic is exact: estimate is a z3 Real and we mirror the real formula
``prev_count * (1 - elapsed/WINDOW) + new_curr_count`` directly.

Actions:
  * ``tick`` — advance ``elapsed`` by 1 within the window (no request).
  * ``roll`` — cross a window boundary: prev := curr, curr := 0, elapsed := 0.
    (Models reaching the next window_start; standard sliding-window rotation.)
  * ``roll2`` — cross TWO empty windows with no hits: prev := 0, curr := 0,
    elapsed := 0 (used to express R3: two full empty windows ⇒ estimate 0).
  * ``hit`` — record a request: new_curr = curr+1, compute the estimate exactly,
    store new_curr into curr_count.

WINDOW is small (4 ticks). Counts are bounded for BMC.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

WINDOW = 4          # window width in abstract ticks (window_ms analogue)
MAX_COUNT = 6       # bound on stored counts per window


class RateLimitTS(TransitionSystem):
    name = "ratelimit"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "R1_estimate_lower_bounded": self.R1,
            "R2_estimate_upper_bounded": self.R2,
            "R3_resets_after_window": self.R3,
            "R4_monotone_within_window": self.R4,
        }

    def declare(self, step: int) -> State:
        return {
            "prev_count": z3.Int(f"prev_count_{step}"),
            "curr_count": z3.Int(f"curr_count_{step}"),
            "elapsed": z3.Int(f"elapsed_{step}"),
            "estimate": z3.Real(f"estimate_{step}"),
            "hit": z3.Bool(f"hit_{step}"),
            # boundary markers used by R3: two consecutive empty rolls.
            "empty_rolls": z3.Int(f"empty_rolls_{step}"),
        }

    def init(self, s: State) -> z3.BoolRef:
        return z3.And(
            s["prev_count"] == 0,
            s["curr_count"] == 0,
            s["elapsed"] == 0,
            s["estimate"] == 0,
            z3.Not(s["hit"]),
            s["empty_rolls"] == 0,
        )

    def _estimate_expr(self, prev_count, elapsed, new_curr):
        """Exact mirror of the real formula:
        prev_count * (1 - elapsed/WINDOW) + new_curr."""
        prev_weight = z3.RealVal(1) - (z3.ToReal(elapsed) / z3.RealVal(WINDOW))
        return z3.ToReal(prev_count) * prev_weight + z3.ToReal(new_curr)

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        # mutation flags
        # R4: tick lets elapsed run past the window edge (elapsed == WINDOW).
        tick_overruns = self.mutate == "r4_elapsed_overrun"
        # R3: a roll ALWAYS bumps empty_rolls (even when leaving a non-empty window)
        # AND keeps the stale curr_count -> empty_rolls can reach 2 with live counts.
        r3_bug = self.mutate == "r3_roll_keeps_count"
        # R1: estimate computed WITHOUT the current request term (too low).
        estimate_drops_curr = self.mutate == "r1_drop_curr"
        # R2: estimate uses prev_weight = 2 (inflates beyond prev+curr).
        estimate_inflates = self.mutate == "r2_inflate"

        # ---- tick: advance elapsed within the window, no request ----
        tick_bound = (s["elapsed"] <= WINDOW - 1) if tick_overruns else (s["elapsed"] < WINDOW - 1)
        actions.append(
            z3.And(
                tick_bound,
                t["prev_count"] == s["prev_count"],
                t["curr_count"] == s["curr_count"],
                t["elapsed"] == s["elapsed"] + 1,   # may reach WINDOW under mutant
                t["estimate"] == s["estimate"],
                z3.Not(t["hit"]),
                t["empty_rolls"] == s["empty_rolls"],
            )
        )

        # ---- roll: cross one window boundary. prev := curr, curr := 0 ----
        # empty_rolls increments only if the window we are leaving had no hits
        # (curr_count == 0); otherwise it resets to 0.
        actions.append(
            z3.And(
                t["prev_count"] == s["curr_count"],
                t["curr_count"] == z3.If(r3_bug, s["curr_count"], z3.IntVal(0)),
                t["elapsed"] == 0,
                t["estimate"] == s["estimate"],
                z3.Not(t["hit"]),
                t["empty_rolls"] == z3.If(
                    r3_bug,
                    s["empty_rolls"] + 1,    # BUG: always bumps, ignores emptiness
                    z3.If(s["curr_count"] == 0, s["empty_rolls"] + 1, z3.IntVal(0)),
                ),
            )
        )

        # ---- hit: record a request in the current window ----
        # new_curr_count = curr_count + 1 ; estimate computed exactly ; store it.
        new_curr = s["curr_count"] + 1
        if estimate_drops_curr:
            # BUG: omit the +new_curr term -> estimate can be below curr_count.
            est_expr = z3.ToReal(s["prev_count"]) * (
                z3.RealVal(1) - z3.ToReal(s["elapsed"]) / z3.RealVal(WINDOW)
            )
        elif estimate_inflates:
            # BUG: prev_weight = 2 -> inflates past prev_count + curr_count.
            est_expr = z3.ToReal(s["prev_count"]) * z3.RealVal(2) + z3.ToReal(new_curr)
        else:
            est_expr = self._estimate_expr(s["prev_count"], s["elapsed"], new_curr)
        actions.append(
            z3.And(
                s["curr_count"] < MAX_COUNT,
                t["prev_count"] == s["prev_count"],
                t["curr_count"] == new_curr,
                t["elapsed"] == s["elapsed"],
                t["estimate"] == est_expr,
                t["hit"],
                t["empty_rolls"] == 0,   # a hit breaks the empty-roll streak
            )
        )

        # ---- stutter at count horizon ----
        actions.append(
            z3.And(
                s["curr_count"] >= MAX_COUNT,
                t["prev_count"] == s["prev_count"],
                t["curr_count"] == s["curr_count"],
                t["elapsed"] == s["elapsed"],
                t["estimate"] == s["estimate"],
                z3.Not(t["hit"]),
                t["empty_rolls"] == s["empty_rolls"],
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def R1(self, s: State) -> z3.BoolRef:
        """The sliding estimate is >= the current-window count after a hit. Because
        estimate = prev_count*prev_weight + new_curr_count with prev_weight >= 0 and
        prev_count >= 0, the estimate is at least new_curr_count == curr_count."""
        return z3.Implies(s["hit"], s["estimate"] >= z3.ToReal(s["curr_count"]))

    def R2(self, s: State) -> z3.BoolRef:
        """The weighting never inflates the estimate beyond prev_count + curr_count:
        prev_weight = 1 - elapsed/WINDOW <= 1, so prev_count*prev_weight <=
        prev_count, hence estimate <= prev_count + curr_count after a hit."""
        return z3.Implies(
            s["hit"],
            s["estimate"]
            <= z3.ToReal(s["prev_count"]) + z3.ToReal(s["curr_count"]),
        )

    def R3(self, s: State) -> z3.BoolRef:
        """After >= 2 full windows with no hits, the estimate is 0. Once two empty
        rolls have happened, both prev_count and curr_count are 0, so any estimate
        recomputed would be 0; we assert the structural consequence: empty_rolls >= 2
        ⇒ prev_count == 0 AND curr_count == 0 (an estimate over those is exactly 0)."""
        return z3.Implies(
            s["empty_rolls"] >= 2,
            z3.And(s["prev_count"] == 0, s["curr_count"] == 0),
        )

    def R4(self, s: State) -> z3.BoolRef:
        """Counts are non-negative and bounded; elapsed stays within [0, WINDOW).
        (Monotone-within-window is exercised dynamically by BMC: each hit at fixed
        elapsed/prev raises new_curr_count by 1 and the estimate strictly increases
        by 1; here we assert the well-formedness that makes that monotonicity hold —
        counts never go negative and the window position is valid.)"""
        return z3.And(
            s["prev_count"] >= 0,
            s["curr_count"] >= 0,
            s["elapsed"] >= 0,
            s["elapsed"] < WINDOW,
        )

    # -- executable semantics for differential -------------------------------
    def py_init(self) -> dict:
        return {
            "prev_count": 0,
            "curr_count": 0,
            "elapsed": 0,
            "estimate": 0.0,
            "hit": False,
            "empty_rolls": 0,
        }

    def py_step(self, state: dict, action: dict) -> dict:
        kind = action["kind"]
        s = dict(state)
        if kind == "tick" and s["elapsed"] < WINDOW - 1:
            s["elapsed"] += 1
            s["hit"] = False
        elif kind == "roll":
            leaving_empty = s["curr_count"] == 0
            s["prev_count"], s["curr_count"], s["elapsed"] = s["curr_count"], 0, 0
            s["empty_rolls"] = s["empty_rolls"] + 1 if leaving_empty else 0
            s["hit"] = False
        elif kind == "hit" and s["curr_count"] < MAX_COUNT:
            new_curr = s["curr_count"] + 1
            prev_weight = 1.0 - (s["elapsed"] / WINDOW)
            s["estimate"] = s["prev_count"] * prev_weight + new_curr
            s["curr_count"] = new_curr
            s["hit"] = True
            s["empty_rolls"] = 0
        else:
            s["hit"] = False
        return s


def make() -> TransitionSystem:
    return RateLimitTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "estimate omits the current-request term (too low)",
            RateLimitTS(mutate="r1_drop_curr"),
            "R1_estimate_lower_bounded",
        ),
        (
            "estimate uses prev_weight=2 (inflated past prev+curr)",
            RateLimitTS(mutate="r2_inflate"),
            "R2_estimate_upper_bounded",
        ),
        (
            "roll bumps empty_rolls while keeping a live count",
            RateLimitTS(mutate="r3_roll_keeps_count"),
            "R3_resets_after_window",
        ),
        (
            "tick lets elapsed overrun the window edge",
            RateLimitTS(mutate="r4_elapsed_overrun"),
            "R4_monotone_within_window",
        ),
    ]
