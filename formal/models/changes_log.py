"""Change-log / CDC feed model (invariants CH1, CH2, CH3).

Source semantics: src/pyInfra/domains/changes/api.py.

How the real library behaves, distilled:

  * ``_record(op, domain, collection, key, value)`` runs INSIDE the single
    ``orchestrator.command()`` critical section (kv/docs call it at their
    commit/publish points, and STRICT writes call it from an after-commit action
    that also runs under the lock). So every record is serialized: it does
    ``self._seq += 1`` and assigns that seq to the new ``Change``. Because records
    happen one-at-a-time, in commit order, the assigned seqs are strictly
    increasing by exactly 1 (gap-free) AND the log's order is exactly the commit
    order.
  * ``read(after_seq=s, ...)`` returns the persisted changes with ``seq > s`` in
    ascending seq order. ``seq`` is the SQLite PRIMARY KEY, so the result is
    gap-free over the matching set and never contains a duplicate.

We model a bounded log of up to ``N`` recorded changes. State:

  * ``count``       : how many changes have been recorded so far (0..N).
  * ``next_seq``    : the live ``_seq`` counter (next record gets next_seq+1).
  * ``commit_clock``: a global commit tick; each record stamps the NEXT tick onto
                      its slot so we can talk about "commit order" independently of
                      the stored seq.
  * ``seq_i``       : the seq stored in slot i (the i-th recorded change).
  * ``ct_i``        : the commit tick stamped onto slot i.
  * ``after``       : the cursor argument of the most recent read.
  * ``inc_i``       : whether slot i was INCLUDED by the most recent read.
  * ``did_read``    : a read has been performed (so CH3 is only asserted then).

Transitions:

  * ``record`` (while count < N): assign seq = next_seq + 1 into slot ``count``,
    stamp commit tick = commit_clock + 1, bump count / next_seq / commit_clock.
  * ``read``  : pick a cursor value ``after`` and set inc_i for every slot to the
    faithful predicate ``i < count AND seq_i > after``.
  * stutter when the log is full (terminal) so BMC paths can pad to depth k.

Mutants (each kills exactly one invariant):

  * ch1_seq_skips_two : a record bumps the seq by 2 (a gap) -> kills CH1.
  * ch2_record_out_of_order : a record stamps a SMALLER commit tick than the
    previous slot (recorded order != commit order) -> kills CH2.
  * ch3_read_includes_boundary : the read uses ``>= after`` instead of ``> after``
    so the boundary change is wrongly re-delivered (a duplicate on reconnect)
    -> kills CH3.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

N = 3  # bounded log size — enough slots for ordering / gap interleavings


class ChangesLogTS(TransitionSystem):
    name = "changes_log"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "CH1_seq_strictly_increasing_gap_free": self.CH1,
            "CH2_recorded_order_eq_commit_order": self.CH2,
            "CH3_cursor_read_exact_after": self.CH3,
        }

    # -- variable layout -----------------------------------------------------
    def declare(self, step: int) -> State:
        s: State = {
            "count": z3.Int(f"count_{step}"),
            "next_seq": z3.Int(f"next_seq_{step}"),
            "commit_clock": z3.Int(f"commit_clock_{step}"),
            "after": z3.Int(f"after_{step}"),
            "did_read": z3.Bool(f"did_read_{step}"),
        }
        for i in range(N):
            s[f"seq{i}"] = z3.Int(f"seq{i}_{step}")
            s[f"ct{i}"] = z3.Int(f"ct{i}_{step}")
            s[f"inc{i}"] = z3.Bool(f"inc{i}_{step}")
        return s

    # -- initial state -------------------------------------------------------
    def init(self, s: State) -> z3.BoolRef:
        cons = [
            s["count"] == 0,
            s["next_seq"] == 0,
            s["commit_clock"] == 0,
            s["after"] == 0,
            z3.Not(s["did_read"]),
        ]
        for i in range(N):
            cons.append(s[f"seq{i}"] == 0)
            cons.append(s[f"ct{i}"] == 0)
            cons.append(z3.Not(s[f"inc{i}"]))
        return z3.And(cons)

    # -- frame helpers -------------------------------------------------------
    def _frame_slots_except(self, s: State, t: State, kk: int) -> list[z3.BoolRef]:
        c = []
        for i in range(N):
            if i == kk:
                continue
            c.append(t[f"seq{i}"] == s[f"seq{i}"])
            c.append(t[f"ct{i}"] == s[f"ct{i}"])
        return c

    def _frame_all_slots(self, s: State, t: State) -> list[z3.BoolRef]:
        c = []
        for i in range(N):
            c.append(t[f"seq{i}"] == s[f"seq{i}"])
            c.append(t[f"ct{i}"] == s[f"ct{i}"])
        return c

    def _frame_inc(self, s: State, t: State) -> list[z3.BoolRef]:
        return [t[f"inc{i}"] == s[f"inc{i}"] for i in range(N)]

    # -- transition relation -------------------------------------------------
    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        seq_skips_two = self.mutate == "ch1_seq_skips_two"
        record_out_of_order = self.mutate == "ch2_record_out_of_order"
        read_includes_boundary = self.mutate == "ch3_read_includes_boundary"

        # record into slot == count (while there is room).
        for k in range(N):
            seq_bump = 2 if seq_skips_two else 1
            # faithful: stamp the NEXT commit tick (strictly greater than any prior,
            # since commit_clock advances by 1 each record). mutant ch2: stamp a
            # DECREASING tick (-commit_clock) so later records carry SMALLER ticks
            # than earlier ones -- the stored order then disagrees with the real
            # commit order. (commit_clock itself still advances normally.)
            new_ct = (
                (-s["commit_clock"]) if record_out_of_order else (s["commit_clock"] + 1)
            )
            actions.append(
                z3.And(
                    s["count"] == k,
                    s["count"] < N,
                    z3.Not(s["did_read"]),               # reads come after recording
                    t["count"] == s["count"] + 1,
                    t["next_seq"] == s["next_seq"] + seq_bump,
                    t[f"seq{k}"] == s["next_seq"] + seq_bump,   # the seq this slot gets
                    t[f"ct{k}"] == new_ct,
                    t["commit_clock"] == s["commit_clock"] + 1,
                    t["after"] == s["after"],
                    t["did_read"] == s["did_read"],
                    *self._frame_slots_except(s, t, k),
                    *self._frame_inc(s, t),
                )
            )

        # read(after): set inc_i = faithful predicate (or the boundary-bug variant).
        # `after` is chosen nondeterministically (any cursor value).
        read_cons = [
            t["count"] == s["count"],
            t["next_seq"] == s["next_seq"],
            t["commit_clock"] == s["commit_clock"],
            t["did_read"],
            *self._frame_all_slots(s, t),
        ]
        for i in range(N):
            qualifies = z3.And(
                z3.IntVal(i) < s["count"],
                (s[f"seq{i}"] >= t["after"])
                if read_includes_boundary
                else (s[f"seq{i}"] > t["after"]),
            )
            read_cons.append(t[f"inc{i}"] == qualifies)
        actions.append(z3.And(read_cons))

        # stutter (terminal-ish): keep everything fixed so paths can pad to depth k.
        actions.append(
            z3.And(
                t["count"] == s["count"],
                t["next_seq"] == s["next_seq"],
                t["commit_clock"] == s["commit_clock"],
                t["after"] == s["after"],
                t["did_read"] == s["did_read"],
                *self._frame_all_slots(s, t),
                *self._frame_inc(s, t),
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def CH1(self, s: State) -> z3.BoolRef:
        """seq is strictly increasing & gap-free: the i-th recorded change (i <
        count) has seq exactly i+1, so consecutive seqs differ by exactly 1 and
        there are no gaps or repeats. (Records are serialized under the orchestrator
        lock, each doing ``seq += 1``.) A mutant that bumps the seq by 2 creates a
        gap and is caught here."""
        conds = []
        for i in range(N):
            conds.append(
                z3.Implies(z3.IntVal(i) < s["count"], s[f"seq{i}"] == i + 1)
            )
        return z3.And(conds)

    def CH2(self, s: State) -> z3.BoolRef:
        """Recorded order == commit order: the commit tick stamped on slot i is
        strictly less than the tick on slot i+1 (both present). Because records run
        one-at-a-time in commit order, the stored order IS the commit order. A
        mutant that records a slot with an out-of-order (smaller) commit tick is
        caught here."""
        conds = []
        for i in range(N - 1):
            conds.append(
                z3.Implies(
                    z3.IntVal(i + 1) < s["count"],
                    s[f"ct{i}"] < s[f"ct{i + 1}"],
                )
            )
        return z3.And(conds)

    def CH3(self, s: State) -> z3.BoolRef:
        """Cursor read(after=s) returns EXACTLY the changes with seq > after, in
        order, with no dupes: after a read, slot i is included iff it is present
        (i < count) AND its seq > after. Per-slot inclusion is a single boolean, so
        no change can appear twice; the seq order of slots (CH1) gives ascending
        order. A mutant that includes the boundary (``>= after``) re-delivers the
        cursor's own last change -- a duplicate on reconnect -- and is caught
        here."""
        conds = []
        for i in range(N):
            faithful = z3.And(z3.IntVal(i) < s["count"], s[f"seq{i}"] > s["after"])
            conds.append(
                z3.Implies(s["did_read"], s[f"inc{i}"] == faithful)
            )
        return z3.And(conds)


def make() -> TransitionSystem:
    return ChangesLogTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "a record bumps seq by 2 (leaves a gap)",
            ChangesLogTS(mutate="ch1_seq_skips_two"),
            "CH1_seq_strictly_increasing_gap_free",
        ),
        (
            "a record stamps an out-of-order (smaller) commit tick",
            ChangesLogTS(mutate="ch2_record_out_of_order"),
            "CH2_recorded_order_eq_commit_order",
        ),
        (
            "read uses >= after (re-delivers the boundary change: a duplicate)",
            ChangesLogTS(mutate="ch3_read_includes_boundary"),
            "CH3_cursor_read_exact_after",
        ),
    ]
