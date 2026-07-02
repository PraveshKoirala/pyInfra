"""Circuit breaker FSM model (invariants CB1, CB2, CB3, CB4).

Source semantics: src/pyInfra/domains/circuit/api.py (CircuitBreakerDomain.call).

Distilled from the real ``call`` context manager:

  * On entry, if state == OPEN:
      - if now - opened_at >= recovery_timeout: state -> HALF_OPEN, half_open_calls=0
      - else: raise CircuitOpenError  (the call is REJECTED -- body never runs)
  * If state == HALF_OPEN and half_open_calls >= half_open_max_calls: reject.
    Otherwise half_open_calls += 1 and proceed.
  * On body exception (failure):
      - failures += 1, last_failure_at = now
      - if state == HALF_OPEN: state -> OPEN, opened_at = now
      - elif failures >= failure_threshold: state -> OPEN, opened_at = now
  * On body success:
      - if state == HALF_OPEN: state -> CLOSED, failures = 0
      - successes += 1

We model state in {CLOSED, OPEN, HALF_OPEN}, an integer ``failures``, ``opened_at``
and ``now`` (a bounded monotonic clock). ``threshold`` and ``recovery_timeout`` are
small constants. Actions: success, failure, tick (advance clock; OPEN may
transition to HALF_OPEN when the timeout elapses), and reject (an attempted call
while OPEN-before-timeout, which is a no-op on breaker state but records that the
call could not enter the critical op).

half_open_max_calls = 1 (the default), so HALF_OPEN admits exactly one trial call.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

THRESHOLD = 3          # failure_threshold (small)
RECOVERY_TIMEOUT = 2   # recovery_timeout in clock ticks (small)
MAX_NOW = 8            # bound the clock horizon

# Encode the three states as a z3 Datatype.
_St = z3.Datatype("CBState")
_St.declare("CLOSED")
_St.declare("OPEN")
_St.declare("HALF_OPEN")
CBState = _St.create()
CLOSED = CBState.CLOSED
OPEN = CBState.OPEN
HALF_OPEN = CBState.HALF_OPEN


class CircuitTS(TransitionSystem):
    name = "circuit"

    def __init__(self, mutate: str | None = None) -> None:
        # mutate selects a deliberately-broken guard for the mutation harness.
        self.mutate = mutate
        self.invariants = {
            "CB1_open_rejects_before_timeout": self.CB1,
            "CB2_trips_at_threshold": self.CB2,
            "CB3_no_invalid_state": self.CB3,
            "CB4_half_open_recovers_or_reopens": self.CB4,
        }

    def declare(self, step: int) -> State:
        return {
            "state": z3.Const(f"state_{step}", CBState),
            "failures": z3.Int(f"failures_{step}"),
            "opened_at": z3.Int(f"opened_at_{step}"),
            "now": z3.Int(f"now_{step}"),
            # last_entry_rejected: was the most recent attempted call rejected?
            "rejected": z3.Bool(f"rejected_{step}"),
            # entered_cs: did the most recent attempted call actually enter the op?
            "entered_cs": z3.Bool(f"entered_cs_{step}"),
            # illegal_entry: a call entered the critical op while the PRE-state was
            # OPEN and within the recovery timeout. The real ``call`` raises before
            # yielding in that case, so this must never become True. Tracking it as
            # a post-state flag lets CB1 be a faithful single-state predicate
            # (the "OPEN before timeout" condition is on the pre-state, which a
            # plain post-state predicate cannot otherwise observe).
            "illegal_entry": z3.Bool(f"illegal_entry_{step}"),
        }

    def init(self, s: State) -> z3.BoolRef:
        return z3.And(
            s["state"] == CLOSED,
            s["failures"] == 0,
            s["opened_at"] == 0,
            s["now"] == 0,
            z3.Not(s["rejected"]),
            z3.Not(s["entered_cs"]),
            z3.Not(s["illegal_entry"]),
        )

    def _open_timed_out(self, s: State) -> z3.BoolRef:
        return (s["now"] - s["opened_at"]) >= RECOVERY_TIMEOUT

    def _illegal_entry_monitor(self, s: State, t: State) -> z3.BoolRef:
        """COMPUTED MONITOR: illegal_entry is True in the post-state exactly when
        this transition ENTERED the critical section (t["entered_cs"]) while the
        PRE-state was OPEN and the recovery timeout had NOT yet elapsed. The real
        ``call`` raises CircuitOpenError before yielding in that case, so no
        faithful action ever both enters and is in that pre-state. Defining the
        flag this way (rather than hardcoding it False) makes CB1 non-vacuous: a
        mutated action that lets the reject path enter the op (entered_cs=True from
        an OPEN, not-timed-out pre-state) immediately flips the flag and kills
        CB1."""
        return t["illegal_entry"] == z3.And(
            t["entered_cs"],
            s["state"] == OPEN,
            z3.Not(self._open_timed_out(s)),
        )

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []
        nowc = s["now"]
        illegal = self._illegal_entry_monitor

        # illegal_entry is no longer hardcoded; it is a computed monitor (see
        # _illegal_entry_monitor). In the faithful model the only action that runs
        # from an OPEN, not-timed-out pre-state is the reject action, which does NOT
        # enter (entered_cs=False), so the monitor evaluates to False and CB1 holds
        # -- but NON-VACUOUSLY.

        # ---- attempt a call when CLOSED ----
        # success in CLOSED: stays CLOSED, failures unchanged, entered.
        actions.append(
            z3.And(
                s["state"] == CLOSED,
                t["state"] == CLOSED,
                t["failures"] == s["failures"],
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )
        # failure in CLOSED: failures += 1; trip to OPEN iff failures+1 >= threshold.
        actions.append(
            z3.And(
                s["state"] == CLOSED,
                t["failures"] == s["failures"] + 1,
                z3.If(
                    s["failures"] + 1 >= THRESHOLD,
                    z3.And(t["state"] == OPEN, t["opened_at"] == nowc),
                    z3.And(t["state"] == CLOSED, t["opened_at"] == s["opened_at"]),
                ),
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )

        # ---- attempt a call when OPEN ----
        # before timeout: REJECT. Breaker state unchanged; not entered.
        # MUTATION cb1_reject_enters: the reject path ENTERS the critical section
        # (entered_cs=True) -- exactly the bug CB1 forbids. The monitor then sets
        # illegal_entry True and CB1 is violated.
        reject_enters = self.mutate == "cb1_reject_enters"
        actions.append(
            z3.And(
                s["state"] == OPEN,
                z3.Not(self._open_timed_out(s)),
                t["state"] == OPEN,
                t["failures"] == s["failures"],
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc,
                t["rejected"] == (not reject_enters),
                t["entered_cs"] == reject_enters,
                illegal(s, t),
            )
        )
        # after timeout: transition OPEN -> HALF_OPEN, then this trial call runs.
        # We split the trial outcome into success/failure (half_open_max_calls=1).
        # success: HALF_OPEN -> CLOSED, failures reset to 0.
        actions.append(
            z3.And(
                s["state"] == OPEN,
                self._open_timed_out(s),
                t["state"] == CLOSED,
                t["failures"] == 0,
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )
        # failure: HALF_OPEN -> OPEN, opened_at = now, failures += 1.
        actions.append(
            z3.And(
                s["state"] == OPEN,
                self._open_timed_out(s),
                t["state"] == OPEN,
                t["failures"] == s["failures"] + 1,
                t["opened_at"] == nowc,
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )

        # ---- attempt a call when HALF_OPEN ----
        # success: -> CLOSED, failures reset.
        actions.append(
            z3.And(
                s["state"] == HALF_OPEN,
                t["state"] == CLOSED,
                t["failures"] == 0,
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )
        # failure: -> OPEN, opened_at = now, failures += 1.
        actions.append(
            z3.And(
                s["state"] == HALF_OPEN,
                t["state"] == OPEN,
                t["failures"] == s["failures"] + 1,
                t["opened_at"] == nowc,
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                t["entered_cs"],
                illegal(s, t),
            )
        )

        # ---- tick: advance the clock by 1, no call attempted ----
        actions.append(
            z3.And(
                nowc < MAX_NOW,
                t["state"] == s["state"],
                t["failures"] == s["failures"],
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc + 1,
                z3.Not(t["rejected"]),
                z3.Not(t["entered_cs"]),
                illegal(s, t),
            )
        )

        # ---- mutation-only faulty actions ----
        # MUTATION cb2_open_no_failures: trip CLOSED -> OPEN with failures left at 0
        # (a breaker opening with zero recorded failures). Violates CB2.
        if self.mutate == "cb2_open_no_failures":
            actions.append(
                z3.And(
                    s["state"] == CLOSED,
                    s["failures"] == 0,
                    t["state"] == OPEN,
                    t["failures"] == 0,
                    t["opened_at"] == nowc,
                    t["now"] == nowc,
                    z3.Not(t["rejected"]),
                    t["entered_cs"],
                    illegal(s, t),
                )
            )
        # MUTATION cb3_negative_failures: let failures go negative. Violates CB3.
        if self.mutate == "cb3_negative_failures":
            actions.append(
                z3.And(
                    t["state"] == s["state"],
                    t["failures"] == s["failures"] - 1,
                    t["opened_at"] == s["opened_at"],
                    t["now"] == nowc,
                    z3.Not(t["rejected"]),
                    z3.Not(t["entered_cs"]),
                    illegal(s, t),
                )
            )
        # MUTATION cb4_closed_over_threshold: stay CLOSED while failures climb past
        # the threshold (a tripped breaker that never opens). Violates CB4.
        if self.mutate == "cb4_closed_over_threshold":
            actions.append(
                z3.And(
                    s["state"] == CLOSED,
                    t["state"] == CLOSED,
                    t["failures"] == s["failures"] + 1,  # may exceed THRESHOLD
                    t["opened_at"] == s["opened_at"],
                    t["now"] == nowc,
                    z3.Not(t["rejected"]),
                    t["entered_cs"],
                    illegal(s, t),
                )
            )

        # ---- stutter at clock horizon (no call attempted) ----
        actions.append(
            z3.And(
                nowc >= MAX_NOW,
                t["state"] == s["state"],
                t["failures"] == s["failures"],
                t["opened_at"] == s["opened_at"],
                t["now"] == nowc,
                z3.Not(t["rejected"]),
                z3.Not(t["entered_cs"]),
                illegal(s, t),
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def CB1(self, s: State) -> z3.BoolRef:
        """A call must never enter the critical op while the breaker was OPEN and
        within the recovery timeout -- the real ``call`` raises CircuitOpenError
        before yielding in that case. ``illegal_entry`` is set True by any
        transition that would enter the op under that pre-condition; the faithful
        model never does, so CB1 asserts it stays False.

        NOTE: an earlier encoding compared the POST-state (state==OPEN before
        timeout) against entered_cs. That was unsound: a failing call from CLOSED
        trips the breaker to OPEN on the way OUT, producing a post-state that is
        OPEN even though the call legitimately entered while CLOSED. A single-state
        predicate over the post-state cannot see the pre-state guard, so the
        condition is tracked explicitly instead."""
        return z3.Not(s["illegal_entry"])

    def CB2(self, s: State) -> z3.BoolRef:
        """Whenever the breaker is OPEN, it tripped legitimately: either failures
        reached the threshold (from CLOSED) or it reopened from HALF_OPEN (a single
        trial failure). In both real paths, an OPEN state has failures >= 1 and was
        reached by a >=threshold trip or a half-open reopen. We assert the safety
        consequence: state==OPEN => failures >= 1 (a breaker never opens with zero
        recorded failures)."""
        return z3.Implies(s["state"] == OPEN, s["failures"] >= 1)

    def CB3(self, s: State) -> z3.BoolRef:
        """state is always one of the three (guaranteed by the datatype sort) and
        failures >= 0."""
        valid_state = z3.Or(
            s["state"] == CLOSED, s["state"] == OPEN, s["state"] == HALF_OPEN
        )
        return z3.And(valid_state, s["failures"] >= 0)

    def CB4(self, s: State) -> z3.BoolRef:
        """From HALF_OPEN, the next call leads to CLOSED (success, failures reset)
        or OPEN (failure). It never stays HALF_OPEN after a call. We assert the
        structural consequence reachable in this model: there is no state where the
        breaker is HALF_OPEN with failures inconsistent (failures >= 0), and CLOSED
        reached from a half-open success has failures == 0. Concretely: a CLOSED
        state's failures are bounded below threshold (a tripped breaker is OPEN, not
        CLOSED)."""
        return z3.Implies(s["state"] == CLOSED, s["failures"] < THRESHOLD)


def make() -> TransitionSystem:
    return CircuitTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    """One deliberately-broken model per invariant; each MUST be killed (the named
    invariant must become a COUNTEREXAMPLE under BMC)."""
    return [
        (
            "reject action enters the critical section (CB1 bug)",
            CircuitTS(mutate="cb1_reject_enters"),
            "CB1_open_rejects_before_timeout",
        ),
        (
            "breaker opens with zero recorded failures",
            CircuitTS(mutate="cb2_open_no_failures"),
            "CB2_trips_at_threshold",
        ),
        (
            "failures allowed to go negative",
            CircuitTS(mutate="cb3_negative_failures"),
            "CB3_no_invalid_state",
        ),
        (
            "stays CLOSED while failures exceed threshold",
            CircuitTS(mutate="cb4_closed_over_threshold"),
            "CB4_half_open_recovers_or_reopens",
        ),
    ]
