"""Document ``$inc`` atomicity model (invariant DI1).

Source semantics: src/pyInfra/domains/docs/api.py -> ``update_one``/``update_many``
with a ``$inc`` operator.

How the real library behaves, distilled:

  * ``update_one(coll, filter, {"$inc": {field: amount}})`` runs ENTIRELY inside one
    ``orchestrator.command()`` critical section (one RLock):

        SELECT data ...            # read the current document body
        body = json.loads(...)     # parse
        new = apply $inc           # absent->amount; else current + amount
        UPDATE documents SET data  # write the new body back

    The read, the modify, and the write-back are a single serialized unit. No other
    command can interleave between the SELECT and the UPDATE, because the RLock is
    held for the whole block. So two concurrent ``$inc`` of +1 on the same field
    always sum to +2 — no lost update.

We model two threads, each performing one ``$inc(field, +1)`` on the same field of
the same document. State:

  * ``stored``   : the numeric value of the field currently committed in SQLite.
  * ``applied_i``: thread i has completed its ``$inc``.
  * ``reg_i``    : thread i's local register (the value it read in the SELECT).
  * ``reading_i``: thread i is mid-RMW (read but not yet written back) — only the
                   NON-ATOMIC variant exposes this interleavable gap; the atomic
                   variant never does (the whole RMW is one transition).

Two variants, selected by ``atomic``:

  * atomic=True  : each thread's RMW is a SINGLE transition (one critical section).
                   Two interleaved increments always yield stored == +2. DI1 holds.
  * atomic=False : SELECT and UPDATE are SEPARATE transitions, so both threads can
                   read the same value and both write value+1 -> a LOST UPDATE
                   (stored == +1 with both applied). This PRODUCES the
                   counterexample to DI1, documenting WHY the single-critical-section
                   design is required.

This is the same CT2 idiom as ``formal/models/counter.py`` (Z3 only where it fits:
atomic-update algebra; the JSON query matcher is proved differentially instead).
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

N_THREADS = 2


class DocsIncTS(TransitionSystem):
    name = "docs_inc"

    def __init__(self, atomic: bool = True, mutate: str | None = None) -> None:
        self.atomic = atomic
        self.mutate = mutate
        self.name = "docs_inc" if atomic else "docs_inc_nonatomic"
        self.invariants = {
            "DI1_serialized_inc_no_loss": self.DI1,
        }

    def declare(self, step: int) -> State:
        s: State = {"stored": z3.Int(f"stored_{step}")}
        for i in range(1, N_THREADS + 1):
            s[f"applied{i}"] = z3.Bool(f"applied{i}_{step}")
            s[f"reg{i}"] = z3.Int(f"reg{i}_{step}")
            s[f"reading{i}"] = z3.Bool(f"reading{i}_{step}")
        return s

    def init(self, s: State) -> z3.BoolRef:
        # field starts at 0 (model the $inc-on-existing-numeric path; an absent
        # field would start with the first amount, which is algebraically the same
        # for the no-loss property).
        cons = [s["stored"] == 0]
        for i in range(1, N_THREADS + 1):
            cons.append(z3.Not(s[f"applied{i}"]))
            cons.append(s[f"reg{i}"] == 0)
            cons.append(z3.Not(s[f"reading{i}"]))
        return z3.And(cons)

    def _frame_threads_except(self, s, t, j):
        c = []
        for i in range(1, N_THREADS + 1):
            if i == j:
                continue
            c.append(t[f"applied{i}"] == s[f"applied{i}"])
            c.append(t[f"reg{i}"] == s[f"reg{i}"])
            c.append(t[f"reading{i}"] == s[f"reading{i}"])
        return c

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        # MUTATION di1_nonatomic_inc: even the "atomic" build splits the RMW so a
        # stale read can be written back -> lost update. Kills DI1. (We express it
        # as: when this mutant is on, route through the non-atomic split below.)
        force_nonatomic = self.mutate == "di1_nonatomic_inc"
        atomic = self.atomic and not force_nonatomic

        for i in range(1, N_THREADS + 1):
            if atomic:
                # one transition: SELECT + modify + UPDATE inside one critical section.
                actions.append(
                    z3.And(
                        z3.Not(s[f"applied{i}"]),
                        t["stored"] == s["stored"] + 1,    # read+1 written back atomically
                        t[f"reg{i}"] == s["stored"],       # value read by the SELECT
                        t[f"applied{i}"],
                        z3.Not(t[f"reading{i}"]),
                        *self._frame_threads_except(s, t, i),
                    )
                )
            else:
                # NON-ATOMIC: split SELECT and UPDATE so interleavings expose loss.
                # SELECT: capture stored into reg_i, mark reading.
                actions.append(
                    z3.And(
                        z3.Not(s[f"applied{i}"]),
                        z3.Not(s[f"reading{i}"]),
                        t["stored"] == s["stored"],
                        t[f"reg{i}"] == s["stored"],
                        t[f"reading{i}"],
                        t[f"applied{i}"] == s[f"applied{i}"],
                        *self._frame_threads_except(s, t, i),
                    )
                )
                # UPDATE: write reg_i + 1 (a value based on a possibly-stale read).
                actions.append(
                    z3.And(
                        s[f"reading{i}"],
                        z3.Not(s[f"applied{i}"]),
                        t["stored"] == s[f"reg{i}"] + 1,
                        t[f"reg{i}"] == s[f"reg{i}"],
                        z3.Not(t[f"reading{i}"]),
                        t[f"applied{i}"],
                        *self._frame_threads_except(s, t, i),
                    )
                )

        # stutter when both threads are done.
        all_done = z3.And(*[s[f"applied{i}"] for i in range(1, N_THREADS + 1)])
        actions.append(
            z3.And(
                all_done,
                t["stored"] == s["stored"],
                *[t[f"applied{i}"] == s[f"applied{i}"] for i in range(1, N_THREADS + 1)],
                *[t[f"reg{i}"] == s[f"reg{i}"] for i in range(1, N_THREADS + 1)],
                *[t[f"reading{i}"] == s[f"reading{i}"] for i in range(1, N_THREADS + 1)],
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def DI1(self, s: State) -> z3.BoolRef:
        """Serialized $inc, no lost update: once BOTH threads have applied their
        ``$inc(+1)``, the stored field value is exactly +2. The atomic
        single-critical-section design satisfies this; the non-atomic variant
        violates it (stored == +1 — a lost update), which BMC surfaces as a
        counterexample."""
        both_done = z3.And(*[s[f"applied{i}"] for i in range(1, N_THREADS + 1)])
        return z3.Implies(both_done, s["stored"] == N_THREADS)

    # -- executable semantics (parallels counter.py; handy for cross-checks) --
    def py_init(self) -> dict:
        st = {"stored": 0}
        for i in range(1, N_THREADS + 1):
            st[f"applied{i}"] = False
            st[f"reg{i}"] = 0
            st[f"reading{i}"] = False
        return st

    def py_step(self, state: dict, action: dict) -> dict:
        s = dict(state)
        i = action["thread"]
        phase = action.get("phase", "rmw")
        if self.atomic and phase == "rmw" and not s[f"applied{i}"]:
            s[f"reg{i}"] = s["stored"]
            s["stored"] = s["stored"] + 1
            s[f"applied{i}"] = True
        elif not self.atomic and phase == "read" and not s[f"reading{i}"] and not s[f"applied{i}"]:
            s[f"reg{i}"] = s["stored"]
            s[f"reading{i}"] = True
        elif not self.atomic and phase == "write" and s[f"reading{i}"] and not s[f"applied{i}"]:
            s["stored"] = s[f"reg{i}"] + 1
            s[f"reading{i}"] = False
            s[f"applied{i}"] = True
        return s


def make() -> TransitionSystem:
    return DocsIncTS(atomic=True)


def make_atomic() -> TransitionSystem:
    return DocsIncTS(atomic=True)


def make_nonatomic() -> TransitionSystem:
    """The non-atomic (buggy) variant. DI1 is violated here — a lost update —
    documenting WHY the real library's single-critical-section $inc is needed."""
    return DocsIncTS(atomic=False)


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "non-atomic SELECT/UPDATE -> interleaved lost increment",
            DocsIncTS(atomic=True, mutate="di1_nonatomic_inc"),
            "DI1_serialized_inc_no_loss",
        ),
    ]
