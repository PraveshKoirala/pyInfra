"""Atomic counter model (invariants CT1, CT2).

Source semantics: src/pyInfra/domains/counters/api.py + src/pyInfra/_views.py.

Reading ``infra.counters[name]`` returns a ``CounterValue`` (int subclass). The
sugar ``counters[name] += n`` desugars to:

  1. ``CounterValue.__iadd__(n)`` -> ``domain.incr(name, n)`` -> inside ONE
     orchestrator command: ``self._values[name] = self._values.get(name, 0) + n``
     and returns the sentinel ``_COUNTER_APPLIED``.
  2. ``__setitem__(name, _COUNTER_APPLIED)`` -> a NO-OP (the sentinel is detected
     and nothing is stored).

So the whole increment is atomic: the read-modify-write happens entirely inside
``incr``'s single critical section, and the sentinel is NEVER written into the
store (``__setitem__`` returns early on it).

We model two threads each performing one ``+= 1`` on the same counter. The state:

  * ``stored``    : the value currently in ``_values[name]`` (an int)
  * ``applied_i`` : thread i has completed its increment (i in 1..2)
  * ``regI``      : thread i's local register (the value it read in ``get``)
  * ``reading_i`` : thread i is mid-RMW (has read but not yet written) -- only the
                    NON-ATOMIC variant uses this; the atomic variant never exposes
                    an interleavable read/write gap.
  * ``last_setitem_arg`` : the most recent value passed to ``__setitem__`` (the
                    sentinel is encoded as the marker ``SENTINEL``); CT1 asserts the
                    store never receives the sentinel as a real value.

Two variants, selected by ``atomic``:

  * atomic=True  : each thread's RMW is a single transition (one critical section);
                   two interleaved increments always yield stored == +2. The
                   ``+=`` always routes through ``incr`` and ``__setitem__`` only
                   ever sees the sentinel (a no-op). CT2 holds.
  * atomic=False : ``get`` and ``set`` are SEPARATE transitions, so two threads can
                   both read the same value and both write value+1 -> a LOST UPDATE
                   (stored == +1 with both applied). This variant PRODUCES a
                   counterexample to CT2, documenting WHY the atomic design is
                   required.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

N_THREADS = 2
SENTINEL = -777  # marker standing in for _COUNTER_APPLIED in __setitem__


class CounterTS(TransitionSystem):
    name = "counter"

    def __init__(self, atomic: bool = True, mutate: str | None = None) -> None:
        self.atomic = atomic
        self.mutate = mutate
        self.name = "counter" if atomic else "counter_nonatomic"
        self.invariants = {
            "CT1_sentinel_never_stored": self.CT1,
            "CT2_serialized_no_loss": self.CT2,
        }

    def declare(self, step: int) -> State:
        s: State = {
            "stored": z3.Int(f"stored_{step}"),
            # the argument the store last received via __setitem__ (or 0 if none);
            # the sentinel path is a no-op so it never lands in `stored`.
            "last_setitem_arg": z3.Int(f"last_setitem_arg_{step}"),
        }
        for i in range(1, N_THREADS + 1):
            s[f"applied{i}"] = z3.Bool(f"applied{i}_{step}")
            s[f"reg{i}"] = z3.Int(f"reg{i}_{step}")
            s[f"reading{i}"] = z3.Bool(f"reading{i}_{step}")
        return s

    def init(self, s: State) -> z3.BoolRef:
        cons = [s["stored"] == 0, s["last_setitem_arg"] == 0]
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

        for i in range(1, N_THREADS + 1):
            if self.atomic:
                # Atomic RMW: one transition does get+modify+store inside the single
                # `incr` critical section. The sentinel is what `__setitem__` sees,
                # so last_setitem_arg becomes SENTINEL (a no-op -> stored unchanged
                # by the setitem). stored is bumped by the incr itself.
                actions.append(
                    z3.And(
                        z3.Not(s[f"applied{i}"]),
                        t["stored"] == s["stored"] + 1,         # incr did the write
                        t["last_setitem_arg"] == SENTINEL,      # __setitem__ no-op
                        t[f"applied{i}"],
                        t[f"reg{i}"] == s["stored"],            # value read by incr
                        z3.Not(t[f"reading{i}"]),
                        *self._frame_threads_except(s, t, i),
                    )
                )
            else:
                # NON-ATOMIC: split read and write so interleavings expose loss.
                # read (get): capture stored into reg_i, mark reading.
                actions.append(
                    z3.And(
                        z3.Not(s[f"applied{i}"]),
                        z3.Not(s[f"reading{i}"]),
                        t["stored"] == s["stored"],
                        t["last_setitem_arg"] == s["last_setitem_arg"],
                        t[f"reg{i}"] == s["stored"],
                        t[f"reading{i}"],
                        t[f"applied{i}"] == s[f"applied{i}"],
                        *self._frame_threads_except(s, t, i),
                    )
                )
                # write (set): store reg_i + 1 (the lost-update bug -- writes a
                # value based on a possibly-stale read). last_setitem_arg is the
                # absolute value written (NOT the sentinel: this is the buggy path
                # that bypasses the atomic incr/sentinel protocol).
                actions.append(
                    z3.And(
                        s[f"reading{i}"],
                        z3.Not(s[f"applied{i}"]),
                        t["stored"] == s[f"reg{i}"] + 1,
                        t["last_setitem_arg"] == s[f"reg{i}"] + 1,
                        t[f"reg{i}"] == s[f"reg{i}"],
                        z3.Not(t[f"reading{i}"]),
                        t[f"applied{i}"],
                        *self._frame_threads_except(s, t, i),
                    )
                )

        # MUTATION ct1_store_sentinel: __setitem__ FAILS to detect the sentinel and
        # writes it into the store as if it were a real value. Violates CT1.
        if self.mutate == "ct1_store_sentinel":
            for i in range(1, N_THREADS + 1):
                actions.append(
                    z3.And(
                        z3.Not(s[f"applied{i}"]),
                        t["stored"] == SENTINEL,            # BUG: sentinel stored
                        t["last_setitem_arg"] == SENTINEL,
                        t[f"applied{i}"],
                        t[f"reg{i}"] == s["stored"],
                        z3.Not(t[f"reading{i}"]),
                        *self._frame_threads_except(s, t, i),
                    )
                )

        # stutter when both threads done.
        all_done = z3.And(*[s[f"applied{i}"] for i in range(1, N_THREADS + 1)])
        actions.append(
            z3.And(
                all_done,
                t["stored"] == s["stored"],
                t["last_setitem_arg"] == s["last_setitem_arg"],
                *[t[f"applied{i}"] == s[f"applied{i}"] for i in range(1, N_THREADS + 1)],
                *[t[f"reg{i}"] == s[f"reg{i}"] for i in range(1, N_THREADS + 1)],
                *[t[f"reading{i}"] == s[f"reading{i}"] for i in range(1, N_THREADS + 1)],
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def CT1(self, s: State) -> z3.BoolRef:
        """The sentinel is never stored as a real counter value. ``__setitem__``
        detects ``_COUNTER_APPLIED`` and returns early, so the stored value is
        always a plain int and the sentinel marker never lands in ``stored``."""
        return s["stored"] != SENTINEL

    def CT2(self, s: State) -> z3.BoolRef:
        """Serialized, no lost update: once BOTH threads have applied their
        ``+= 1``, the stored value is exactly +2. Under the atomic design this
        holds; the non-atomic variant violates it (stored == +1 -- a lost
        update), which BMC surfaces as a counterexample."""
        both_done = z3.And(*[s[f"applied{i}"] for i in range(1, N_THREADS + 1)])
        return z3.Implies(both_done, s["stored"] == N_THREADS)

    # -- executable semantics for differential -------------------------------
    def py_init(self) -> dict:
        st = {"stored": 0, "last_setitem_arg": 0}
        for i in range(1, N_THREADS + 1):
            st[f"applied{i}"] = False
            st[f"reg{i}"] = 0
            st[f"reading{i}"] = False
        return st

    def py_step(self, state: dict, action: dict) -> dict:
        """action = {'thread': i, 'phase': 'rmw'|'read'|'write'}.

        For the atomic model only 'rmw' is meaningful; for the non-atomic model
        'read' then 'write' per thread.
        """
        s = dict(state)
        i = action["thread"]
        phase = action.get("phase", "rmw")
        if self.atomic and phase == "rmw" and not s[f"applied{i}"]:
            s[f"reg{i}"] = s["stored"]
            s["stored"] = s["stored"] + 1
            s["last_setitem_arg"] = SENTINEL
            s[f"applied{i}"] = True
        elif not self.atomic and phase == "read" and not s[f"reading{i}"] and not s[f"applied{i}"]:
            s[f"reg{i}"] = s["stored"]
            s[f"reading{i}"] = True
        elif not self.atomic and phase == "write" and s[f"reading{i}"] and not s[f"applied{i}"]:
            s["stored"] = s[f"reg{i}"] + 1
            s["last_setitem_arg"] = s[f"reg{i}"] + 1
            s[f"reading{i}"] = False
            s[f"applied{i}"] = True
        return s


def make() -> TransitionSystem:
    return CounterTS(atomic=True)


def make_nonatomic() -> TransitionSystem:
    """The non-atomic (buggy) variant. CT2 is violated here -- a lost update --
    which documents WHY the real library's atomic incr/sentinel design is needed."""
    return CounterTS(atomic=False)


def make_atomic() -> TransitionSystem:
    return CounterTS(atomic=True)


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "__setitem__ stores the sentinel as a real value",
            CounterTS(atomic=True, mutate="ct1_store_sentinel"),
            "CT1_sentinel_never_stored",
        ),
        (
            "non-atomic get/set -> interleaved lost update",
            CounterTS(atomic=False),
            "CT2_serialized_no_loss",
        ),
    ]
