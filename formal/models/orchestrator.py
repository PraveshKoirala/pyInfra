"""Orchestrator serialization model (invariants O1, O2, O3, O4).

Source semantics: src/pyInfra/orchestrator.py.

  * One ``RLock`` (re-entrant) guards every command. ``command()`` acquires the
    lock, raises ClosedInfraError if ``_closed``, then yields the body.
  * ``closing()`` acquires the lock, runs its body, then sets ``_closed = True``.
  * Because the lock serializes, at most one command body runs at a time. The lock
    being re-entrant means the SAME holder may acquire again (nested command)
    without deadlock.

We model N concurrent increment commands competing for the single mutex on a
shared counter. The mutex enforces mutual exclusion; each command, when it owns
the mutex, reads-modifies-writes the counter atomically (the whole body is the
critical section). We also model a reentrant re-acquire by the current owner and a
``closed`` flag that blocks new bodies.

State:
  * ``lock_held``  : is the mutex currently held? (bool)
  * ``owner``      : which command owns it (0 = none, 1..N = command id)
  * ``hold_depth`` : reentrancy depth of the current owner (>= 0)
  * ``in_cs``      : count of commands currently executing in the critical section
                     (mutual exclusion => must always be <= 1)
  * ``counter``    : the shared counter
  * ``done_i``     : command i has completed its increment (i in 1..N)
  * ``closed``     : runtime has been closed
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

N = 2  # number of concurrent increment commands


class OrchestratorTS(TransitionSystem):
    name = "orchestrator"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "O1_no_lost_update": self.O1,
            "O2_mutual_exclusion": self.O2,
            "O3_closed_blocks": self.O3,
            "O4_reentrant_ok": self.O4,
        }

    def declare(self, step: int) -> State:
        s: State = {
            "lock_held": z3.Bool(f"lock_held_{step}"),
            "owner": z3.Int(f"owner_{step}"),
            "hold_depth": z3.Int(f"hold_depth_{step}"),
            "in_cs": z3.Int(f"in_cs_{step}"),
            "counter": z3.Int(f"counter_{step}"),
            "closed": z3.Bool(f"closed_{step}"),
            # MONITOR: a command body ENTERED the critical section while the runtime
            # was already closed. The faithful enter action carries a "not closed"
            # guard so this never becomes True; O3 asserts it stays False. Tracking
            # the entry event (not just the post-state in_cs) gives O3 teeth: a
            # mutant that drops the guard flips this even though it later releases.
            "body_after_close": z3.Bool(f"body_after_close_{step}"),
        }
        for i in range(1, N + 1):
            s[f"done{i}"] = z3.Bool(f"done{i}_{step}")
        return s

    def init(self, s: State) -> z3.BoolRef:
        cons = [
            z3.Not(s["lock_held"]),
            s["owner"] == 0,
            s["hold_depth"] == 0,
            s["in_cs"] == 0,
            s["counter"] == 0,
            z3.Not(s["closed"]),
            z3.Not(s["body_after_close"]),
        ]
        for i in range(1, N + 1):
            cons.append(z3.Not(s[f"done{i}"]))
        return z3.And(cons)

    def _frame_done_except(self, s: State, t: State, j: int | None) -> list[z3.BoolRef]:
        c = []
        for i in range(1, N + 1):
            if i == j:
                continue
            c.append(t[f"done{i}"] == s[f"done{i}"])
        return c

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        # MUTATION o2_no_mutex: drop the "lock free" guard so a command may enter
        # the critical section while another already holds it -> two occupants.
        # MUTATION o1_lost_update: enter the CS but DON'T increment the counter
        # (a lost update) while still marking the command done.
        # MUTATION o3_run_after_closed: drop the "not closed" guard so a body runs
        # after the runtime is closed.
        drop_lock_guard = self.mutate == "o2_no_mutex"
        skip_increment = self.mutate == "o1_lost_update"
        drop_closed_guard = self.mutate == "o3_run_after_closed"

        for i in range(1, N + 1):
            # acquire+enter+increment+release: a command acquires the free lock,
            # enters the critical section, increments the counter, then releases.
            # Modeled as one atomic body because the whole command holds the lock
            # for its duration (serialized). Guard: lock free, not closed, not done.
            enter_guards = [z3.Not(s[f"done{i}"])]
            if not drop_lock_guard:
                enter_guards.append(z3.Not(s["lock_held"]))
            if not drop_closed_guard:
                enter_guards.append(z3.Not(s["closed"]))
            actions.append(
                z3.And(
                    *enter_guards,
                    # acquire
                    t["lock_held"] == True,
                    t["owner"] == i,
                    t["hold_depth"] == 1,
                    # enter CS and do the work
                    t["in_cs"] == s["in_cs"] + 1,
                    t["counter"] == z3.If(
                        skip_increment, s["counter"], s["counter"] + 1
                    ),
                    t[f"done{i}"] == True,
                    t["closed"] == s["closed"],
                    # monitor: this transition ENTERED the CS; flag set if closed.
                    t["body_after_close"]
                    == z3.Or(s["body_after_close"], s["closed"]),
                    *self._frame_done_except(s, t, i),
                )
            )

            # release: leave the critical section and drop the lock. Pairs with the
            # acquire above (separated so O2 can be observed mid-flight).
            actions.append(
                z3.And(
                    s["lock_held"],
                    s["owner"] == i,
                    s["hold_depth"] == 1,
                    s["in_cs"] >= 1,
                    t["lock_held"] == False,
                    t["owner"] == 0,
                    t["hold_depth"] == 0,
                    t["in_cs"] == s["in_cs"] - 1,
                    t["counter"] == s["counter"],
                    t["closed"] == s["closed"],
                    t["body_after_close"] == s["body_after_close"],
                    *self._frame_done_except(s, t, None),
                )
            )

            # reentrant re-acquire: the CURRENT owner acquires again (nested
            # command). Re-entrant lock => proceeds, hold_depth += 1. It does NOT
            # add a second occupant to the critical section (same thread). This
            # demonstrates no deadlock for reentry.
            actions.append(
                z3.And(
                    s["lock_held"],
                    s["owner"] == i,
                    s["hold_depth"] >= 1,
                    z3.Not(s["closed"]),
                    t["lock_held"] == True,
                    t["owner"] == i,
                    t["hold_depth"] == s["hold_depth"] + 1,
                    t["in_cs"] == s["in_cs"],     # same thread, still one occupant
                    t["counter"] == s["counter"],
                    t["closed"] == s["closed"],
                    t["body_after_close"] == s["body_after_close"],
                    *self._frame_done_except(s, t, None),
                )
            )

            # reentrant release: owner drops one nesting level (without leaving CS
            # until depth returns to the acquire level). Mirrors RLock release.
            actions.append(
                z3.And(
                    s["lock_held"],
                    s["owner"] == i,
                    s["hold_depth"] >= 2,
                    t["lock_held"] == True,
                    t["owner"] == i,
                    t["hold_depth"] == s["hold_depth"] - 1,
                    t["in_cs"] == s["in_cs"],
                    t["counter"] == s["counter"],
                    t["closed"] == s["closed"],
                    t["body_after_close"] == s["body_after_close"],
                    *self._frame_done_except(s, t, None),
                )
            )

        # closing(): acquire the free lock, run the (empty) closing body, set
        # closed = True, release. Only when lock free.
        actions.append(
            z3.And(
                z3.Not(s["lock_held"]),
                z3.Not(s["closed"]),
                t["lock_held"] == False,
                t["owner"] == 0,
                t["hold_depth"] == 0,
                t["in_cs"] == s["in_cs"],
                t["counter"] == s["counter"],
                t["closed"] == True,
                t["body_after_close"] == s["body_after_close"],
                *self._frame_done_except(s, t, None),
            )
        )

        # global stutter: when no command can proceed (all done or closed), allow a
        # no-op so paths can extend to depth k without spurious dead ends.
        actions.append(
            z3.And(
                t["lock_held"] == s["lock_held"],
                t["owner"] == s["owner"],
                t["hold_depth"] == s["hold_depth"],
                t["in_cs"] == s["in_cs"],
                t["counter"] == s["counter"],
                t["closed"] == s["closed"],
                t["body_after_close"] == s["body_after_close"],
                *self._frame_done_except(s, t, None),
            )
        )

        # MUTATION o4_held_no_owner: acquire the lock but leave it ownerless
        # (owner == 0, hold_depth == 0) -- a deadlock-prone "held but nobody owns
        # it" state. Violates O4.
        if self.mutate == "o4_held_no_owner":
            actions.append(
                z3.And(
                    z3.Not(s["lock_held"]),
                    t["lock_held"] == True,
                    t["owner"] == 0,        # BUG: held with no owner
                    t["hold_depth"] == 0,   # BUG: held with zero depth
                    t["in_cs"] == s["in_cs"],
                    t["counter"] == s["counter"],
                    t["closed"] == s["closed"],
                    t["body_after_close"] == s["body_after_close"],
                    *self._frame_done_except(s, t, None),
                )
            )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def O1(self, s: State) -> z3.BoolRef:
        """No lost update: counter always equals the number of commands that have
        completed their increment. Serialization makes RMW atomic, so the count of
        done commands is exactly the counter value."""
        done_count = z3.Sum([z3.If(s[f"done{i}"], 1, 0) for i in range(1, N + 1)])
        return s["counter"] == done_count

    def O2(self, s: State) -> z3.BoolRef:
        """Mutual exclusion: never two command bodies in the critical section at
        once. (Re-entrant re-acquire by the same owner does not add an occupant.)"""
        return z3.And(s["in_cs"] >= 0, s["in_cs"] <= 1)

    def O3(self, s: State) -> z3.BoolRef:
        """No command body executes after closed. The ``body_after_close`` monitor
        is set True by any transition that ENTERS the critical section while the
        runtime is already closed; the faithful enter action's ``not closed`` guard
        prevents this, so O3 asserts the monitor stays False. (Tracking the entry
        EVENT -- not merely the post-state in_cs, which a later release would clear
        -- is what gives O3 teeth against a mutant that drops the guard.)"""
        return z3.Not(s["body_after_close"])

    def O4(self, s: State) -> z3.BoolRef:
        """Reentrant ok: whenever the lock is held, it has a real owner and a
        positive hold depth (re-entry is always representable -- no deadlock state
        where held but ownerless). hold_depth and ownership stay consistent."""
        held = s["lock_held"]
        return z3.And(
            z3.Implies(held, z3.And(s["owner"] >= 1, s["hold_depth"] >= 1)),
            z3.Implies(z3.Not(held), z3.And(s["owner"] == 0, s["hold_depth"] == 0)),
        )


def make() -> TransitionSystem:
    return OrchestratorTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "command enters CS without incrementing (lost update)",
            OrchestratorTS(mutate="o1_lost_update"),
            "O1_no_lost_update",
        ),
        (
            "drop the mutex guard -> two bodies in the CS",
            OrchestratorTS(mutate="o2_no_mutex"),
            "O2_mutual_exclusion",
        ),
        (
            "a body runs after the runtime is closed",
            OrchestratorTS(mutate="o3_run_after_closed"),
            "O3_closed_blocks",
        ),
        (
            "lock acquired but left ownerless",
            OrchestratorTS(mutate="o4_held_no_owner"),
            "O4_reentrant_ok",
        ),
    ]
