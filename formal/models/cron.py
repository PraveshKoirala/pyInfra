"""Cron next-fire model (invariants CR1, CR2, CR3).

Source semantics: src/pyInfra/cron.py ``next_cron_ms``.

``next_cron_ms(expr, after_ms)`` returns the earliest UTC minute strictly after
``after_ms`` whose (minute, hour, day-of-month, month, day-of-week) all satisfy the
parsed field sets, with the standard Unix DOM/DOW rule:

  * if BOTH dom and dow are restricted (not ``*``): a day matches when day-of-month
    is in ``doms`` OR cron-dow is in ``dows``;
  * if only one is restricted: that one must match;
  * if both are ``*``: every day matches.

This is a *pure function*, so we model it function-style. We lay out a bounded
horizon of H consecutive minute slots indexed 0..H-1. Each slot ``i`` carries the
five calendar field values for that minute (free integers, constrained to their
real ranges and to be a faithful consecutive calendar — see ``init``). A boolean
``match_i`` is the EXACT field-set membership test for slot ``i`` (the same five
checks ``next_cron_ms`` performs, including the DOM/DOW OR).

State variables (single computation step; ``trans`` is the identity stutter):

  * ``now``      : index of the "after" minute, 0 <= now < H-1
  * ``nfire``    : index returned as next_fire, now < nfire < H
  * ``min_i``, ``hr_i``, ``dom_i``, ``mon_i``, ``dow_i`` : the 5 fields of slot i
  * ``match_i``  : whether slot i satisfies the cron expression

The cron expression is itself symbolic: we model each field's membership set as a
free boolean per candidate value is overkill, so instead we fix a small symbolic
SET representation: for minute/hour/dom/month/dow we choose a single ``target``
value plus a ``star`` flag per field (``*`` matches everything). This covers the
common single-value and wildcard expressions faithfully and is enough to give CR1–
CR3 teeth (a mutated "earliest" that skips a match, or a "match" that ignores a
field, is killed). ``next_fire`` is asserted to be the EARLIEST matching slot after
``now`` (CR3 is then a direct readout, made non-vacuous by the explicit per-slot
match array).
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

H = 8  # horizon: number of consecutive minute slots modelled


class CronTS(TransitionSystem):
    name = "cron"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "CR1_strictly_after": self.CR1,
            "CR2_satisfies_fields": self.CR2,
            "CR3_is_earliest": self.CR3,
        }

    def declare(self, step: int) -> State:
        s: State = {
            "now": z3.Int(f"now_{step}"),
            "nfire": z3.Int(f"nfire_{step}"),
            # symbolic cron expression: per-field target + star flag.
            "min_t": z3.Int(f"min_t_{step}"),
            "min_star": z3.Bool(f"min_star_{step}"),
            "hr_t": z3.Int(f"hr_t_{step}"),
            "hr_star": z3.Bool(f"hr_star_{step}"),
            "dom_t": z3.Int(f"dom_t_{step}"),
            "dom_star": z3.Bool(f"dom_star_{step}"),
            "mon_t": z3.Int(f"mon_t_{step}"),
            "mon_star": z3.Bool(f"mon_star_{step}"),
            "dow_t": z3.Int(f"dow_t_{step}"),
            "dow_star": z3.Bool(f"dow_star_{step}"),
        }
        for i in range(H):
            s[f"min{i}"] = z3.Int(f"min{i}_{step}")
            s[f"hr{i}"] = z3.Int(f"hr{i}_{step}")
            s[f"dom{i}"] = z3.Int(f"dom{i}_{step}")
            s[f"mon{i}"] = z3.Int(f"mon{i}_{step}")
            s[f"dow{i}"] = z3.Int(f"dow{i}_{step}")
            s[f"match{i}"] = z3.Bool(f"match{i}_{step}")
        return s

    def _slot_matches(self, s: State, i: int) -> z3.BoolRef:
        """Exact field-set membership for slot i, with DOM/DOW OR semantics."""
        minute_ok = z3.Or(s["min_star"], s[f"min{i}"] == s["min_t"])
        hour_ok = z3.Or(s["hr_star"], s[f"hr{i}"] == s["hr_t"])
        month_ok = z3.Or(s["mon_star"], s[f"mon{i}"] == s["mon_t"])
        dom_match = z3.Or(s["dom_star"], s[f"dom{i}"] == s["dom_t"])
        dow_match = z3.Or(s["dow_star"], s[f"dow{i}"] == s["dow_t"])

        both_restricted = z3.And(z3.Not(s["dom_star"]), z3.Not(s["dow_star"]))
        # Unix rule: both restricted -> OR; otherwise -> AND (each star is True).
        day_ok = z3.If(both_restricted, z3.Or(dom_match, dow_match),
                       z3.And(dom_match, dow_match))
        return z3.And(minute_ok, hour_ok, month_ok, day_ok)

    def init(self, s: State) -> z3.BoolRef:
        cons: list[z3.BoolRef] = []

        # field ranges for the symbolic expression targets
        cons += [s["min_t"] >= 0, s["min_t"] <= 59]
        cons += [s["hr_t"] >= 0, s["hr_t"] <= 23]
        cons += [s["dom_t"] >= 1, s["dom_t"] <= 31]
        cons += [s["mon_t"] >= 1, s["mon_t"] <= 12]
        cons += [s["dow_t"] >= 0, s["dow_t"] <= 6]

        # Each slot's fields are in range; the slots form a faithful CONSECUTIVE
        # minute timeline (minute increments by 1 mod 60, carrying into hour, etc.).
        # We model a single hour-block window so minute carry is enough to give the
        # "is_earliest" check teeth across the minute field. (A full calendar carry
        # is unnecessary for CR1–CR3; consecutive minutes within bounded fields
        # exercises the earliest-match logic.)
        for i in range(H):
            cons += [s[f"min{i}"] >= 0, s[f"min{i}"] <= 59]
            cons += [s[f"hr{i}"] >= 0, s[f"hr{i}"] <= 23]
            cons += [s[f"dom{i}"] >= 1, s[f"dom{i}"] <= 31]
            cons += [s[f"mon{i}"] >= 1, s[f"mon{i}"] <= 12]
            cons += [s[f"dow{i}"] >= 0, s[f"dow{i}"] <= 6]
            # match_i is exactly the membership test (the monitor).
            cons.append(s[f"match{i}"] == self._slot_matches(s, i))

        # consecutive minutes: slot i+1 is the minute right after slot i.
        for i in range(H - 1):
            carry = s[f"min{i}"] == 59
            cons.append(
                z3.If(
                    carry,
                    z3.And(s[f"min{i+1}"] == 0, s[f"hr{i+1}"] == s[f"hr{i}"] + 1),
                    z3.And(s[f"min{i+1}"] == s[f"min{i}"] + 1,
                           s[f"hr{i+1}"] == s[f"hr{i}"]),
                )
            )
            # day/month/dow held constant within this bounded window (no day carry
            # within H minutes unless an hour rolls past 23, which we forbid below).
            cons.append(s[f"dom{i+1}"] == s[f"dom{i}"])
            cons.append(s[f"mon{i+1}"] == s[f"mon{i}"])
            cons.append(s[f"dow{i+1}"] == s[f"dow{i}"])
            cons.append(s[f"hr{i+1}"] <= 23)  # stay within the day

        # now is a valid slot with at least one slot after it.
        cons += [s["now"] >= 0, s["now"] <= H - 2]

        # require at least one match strictly after now exists (so a faithful
        # next_fire is well-defined). Hold this for all variants.
        cons.append(z3.Or(*[z3.And(i > s["now"], s[f"match{i}"]) for i in range(H)]))

        # next_fire is the EARLIEST matching slot strictly after now. The mutations
        # FORCE a wrong choice of nfire (rather than relaxing a constraint, which a
        # solver could still satisfy with the right value) so the named invariant is
        # provably violated:
        if self.mutate == "cr1_not_after":
            # BUG: fire AT now (not strictly after). Violates CR1.
            cons += [s["nfire"] == s["now"]]
        elif self.mutate == "cr2_nonmatch":
            # BUG: choose a slot after now that does NOT match. Violates CR2.
            cons += [s["nfire"] > s["now"], s["nfire"] < H]
            cons.append(
                z3.Or(*[z3.And(s["nfire"] == i, z3.Not(s[f"match{i}"]))
                        for i in range(H)])
            )
        elif self.mutate == "cr3_not_earliest":
            # BUG: choose a matching slot after now but allow an EARLIER match to
            # exist between now and nfire. Force such a skipped earlier match to
            # exist. Violates CR3.
            cons += [s["nfire"] > s["now"], s["nfire"] < H]
            cons.append(
                z3.Or(*[z3.And(s["nfire"] == i, s[f"match{i}"]) for i in range(H)])
            )
            cons.append(
                z3.Or(*[z3.And(i > s["now"], i < s["nfire"], s[f"match{i}"])
                        for i in range(H)])
            )
        else:
            # faithful: now < nfire < H, match[nfire], nothing matching in between.
            cons += [s["nfire"] > s["now"], s["nfire"] < H]
            cons.append(
                z3.Or(*[z3.And(s["nfire"] == i, s[f"match{i}"]) for i in range(H)])
            )
            for i in range(H):
                cons.append(
                    z3.Implies(
                        z3.And(i > s["now"], i < s["nfire"]),
                        z3.Not(s[f"match{i}"]),
                    )
                )

        return z3.And(cons)

    def trans(self, s: State, t: State) -> z3.BoolRef:
        # Pure function: the only transition is the identity stutter (re-assert the
        # same computation). This keeps the model a single meaningful state while
        # satisfying the BMC path machinery for any depth k.
        cons = [t[name] == s[name] for name in s.keys()]
        return z3.And(cons)

    # -- invariants ----------------------------------------------------------
    def CR1(self, s: State) -> z3.BoolRef:
        """next_fire(t) > t (strictly after)."""
        return s["nfire"] > s["now"]

    def CR2(self, s: State) -> z3.BoolRef:
        """next_fire satisfies ALL field constraints: the chosen slot's match flag
        (the exact membership monitor) is True."""
        return z3.Or(
            *[z3.And(s["nfire"] == i, s[f"match{i}"]) for i in range(H)]
        )

    def CR3(self, s: State) -> z3.BoolRef:
        """No matching minute strictly between now and next_fire."""
        return z3.And(
            *[
                z3.Implies(
                    z3.And(i > s["now"], i < s["nfire"]),
                    z3.Not(s[f"match{i}"]),
                )
                for i in range(H)
            ]
        )

    # -- executable semantics for differential / concolic --------------------
    @staticmethod
    def py_next_fire(matches: list[bool], now: int) -> int | None:
        """Concrete: earliest index > now with matches[index] True."""
        for i in range(now + 1, len(matches)):
            if matches[i]:
                return i
        return None


def make() -> TransitionSystem:
    return CronTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "next_fire chosen AT now (not strictly after)",
            CronTS(mutate="cr1_not_after"),
            "CR1_strictly_after",
        ),
        (
            "next_fire chosen at a non-matching slot",
            CronTS(mutate="cr2_nonmatch"),
            "CR2_satisfies_fields",
        ),
        (
            "next_fire skips an earlier matching slot",
            CronTS(mutate="cr3_not_earliest"),
            "CR3_is_earliest",
        ),
    ]
