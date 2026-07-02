"""Durability crash/recovery model (invariants D1, D2, D3).

Source semantics: src/pyInfra/domains/kv/api.py (durability paths), src/pyInfra/strict.py,
src/pyInfra/durability.py.

How the real library behaves, distilled:

  * ``set(..., durability=STRICT)`` calls ``_write_entry`` (an immediate SQLite
    upsert) and then publishes to memory. So a STRICT write is in SQLite the
    instant it returns -- it does NOT depend on flush.
  * ``set(..., durability=EVENTUAL)`` only publishes to memory and marks the key
    dirty. It reaches SQLite only when ``flush()`` runs (begin/write/commit).
  * A crash = process death: in-memory state vanishes; only what is already in
    SQLite survives.
  * Recovery = ``load_from_sqlite``: memory is rebuilt from the SQLite rows.

We model a SMALL fixed set of keys. For each key we track:

  * ``mem``   : the value currently held in memory (0 = absent/unwritten)
  * ``db``    : the value currently committed to SQLite (0 = absent)
  * ``dirty`` : key has an EVENTUAL memory write not yet flushed to SQLite
  * ``level`` : durability of the last write to this key (0=none,1=eventual,2=strict)

Plus global markers:

  * ``crashed``   : a crash has happened (memory has been discarded)
  * ``recovered`` : recovery has rebuilt memory from SQLite after the crash

Values are drawn from a tiny domain {1, 2} so we can talk about "fully written"
vs "torn". SQLite commits are atomic in the real store (a single upsert, or a
begin/commit on flush), so a key's ``db`` is only ever an exact prior value or an
exact new value -- never a torn mix. The model never constructs a torn write, and
D3 asserts that.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

KEYS = (0, 1, 2)  # 3 keys -- small but enough for interleavings

# durability levels
LVL_NONE = 0
LVL_EVENTUAL = 1
LVL_STRICT = 2

# allowed concrete values written by a set(); 0 means "absent"
VAL_A = 1
VAL_B = 2


class DurabilityTS(TransitionSystem):
    name = "durability"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "D1_strict_survives_crash": self.D1,
            "D2_eventual_lost_iff_unflushed": self.D2,
            "D3_no_partial_corruption": self.D3,
        }

    # -- variable layout -----------------------------------------------------
    def declare(self, step: int) -> State:
        s: State = {}
        for k in KEYS:
            s[f"mem{k}"] = z3.Int(f"mem{k}_{step}")
            s[f"db{k}"] = z3.Int(f"db{k}_{step}")
            s[f"dirty{k}"] = z3.Bool(f"dirty{k}_{step}")
            s[f"level{k}"] = z3.Int(f"level{k}_{step}")
            # durable: this key's current value reached SQLite through a LEGITIMATE
            # durability path (a strict immediate-persist or a flush of an eventual
            # write). Used by D2 to distinguish "in db because flushed" from "in db
            # by accident". An eventual set clears it; flush sets it.
            s[f"durable{k}"] = z3.Bool(f"durable{k}_{step}")
        s["crashed"] = z3.Bool(f"crashed_{step}")
        s["recovered"] = z3.Bool(f"recovered_{step}")
        return s

    # -- initial state -------------------------------------------------------
    def init(self, s: State) -> z3.BoolRef:
        cons = []
        for k in KEYS:
            cons.append(s[f"mem{k}"] == 0)
            cons.append(s[f"db{k}"] == 0)
            cons.append(z3.Not(s[f"dirty{k}"]))
            cons.append(s[f"level{k}"] == LVL_NONE)
            cons.append(z3.Not(s[f"durable{k}"]))
        cons.append(z3.Not(s["crashed"]))
        cons.append(z3.Not(s["recovered"]))
        return z3.And(cons)

    # -- frame helpers -------------------------------------------------------
    def _frame_all_keys(self, s: State, t: State) -> list[z3.BoolRef]:
        c = []
        for k in KEYS:
            c.append(t[f"mem{k}"] == s[f"mem{k}"])
            c.append(t[f"db{k}"] == s[f"db{k}"])
            c.append(t[f"dirty{k}"] == s[f"dirty{k}"])
            c.append(t[f"level{k}"] == s[f"level{k}"])
            c.append(t[f"durable{k}"] == s[f"durable{k}"])
        return c

    def _frame_except_key(self, s: State, t: State, kk: int) -> list[z3.BoolRef]:
        c = []
        for k in KEYS:
            if k == kk:
                continue
            c.append(t[f"mem{k}"] == s[f"mem{k}"])
            c.append(t[f"db{k}"] == s[f"db{k}"])
            c.append(t[f"dirty{k}"] == s[f"dirty{k}"])
            c.append(t[f"level{k}"] == s[f"level{k}"])
            c.append(t[f"durable{k}"] == s[f"durable{k}"])
        return c

    # -- transition relation -------------------------------------------------
    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        # Once crashed and not yet recovered, the only legal action is recover.
        # We model crash as a single discrete event and recovery right after.
        not_crashed = z3.Not(s["crashed"])

        # MUTATION d1_strict_not_persisted: a STRICT set does NOT write SQLite
        # immediately (treats strict like eventual) -> it is lost on crash. Kills D1.
        strict_skips_db = self.mutate == "d1_strict_not_persisted"
        # MUTATION d2_eventual_survives: an EVENTUAL set writes SQLite immediately
        # (as if flushed) -> it wrongly survives a crash without a flush. Kills D2.
        eventual_writes_db = self.mutate == "d2_eventual_survives"
        # MUTATION d3_torn_write: a STRICT set commits a TORN value (3, outside the
        # whole-value domain {VAL_A, VAL_B}). Kills D3.
        torn_write = self.mutate == "d3_torn_write"

        for k in KEYS:
            for val in (VAL_A, VAL_B):
                # set(k, val, STRICT): write SQLite immediately, publish memory.
                actions.append(
                    z3.And(
                        not_crashed,
                        z3.Not(s["recovered"]),
                        t[f"mem{k}"] == val,
                        t[f"db{k}"] == z3.If(
                            strict_skips_db,
                            s[f"db{k}"],                  # BUG: not persisted
                            z3.IntVal(3) if torn_write else z3.IntVal(val),
                        ),
                        t[f"dirty{k}"] == z3.BoolVal(strict_skips_db),
                        t[f"level{k}"] == LVL_STRICT,
                        # strict persist makes it durable (unless the d1 bug skips db)
                        t[f"durable{k}"] == z3.BoolVal(not strict_skips_db),
                        t["crashed"] == s["crashed"],
                        t["recovered"] == s["recovered"],
                        *self._frame_except_key(s, t, k),
                    )
                )
                # set(k, val, EVENTUAL): publish memory + mark dirty; SQLite untouched.
                # The faithful path leaves db (and its durable status) UNCHANGED --
                # a prior durable value may still sit in db; the new eventual value
                # only lives in memory until a flush. The d2 mutant sneaks the value
                # into db WITHOUT a flush: that db value is then NOT durable, which
                # exposes the (db != 0) != durable inconsistency D2 forbids.
                actions.append(
                    z3.And(
                        not_crashed,
                        z3.Not(s["recovered"]),
                        t[f"mem{k}"] == val,
                        t[f"db{k}"] == z3.If(
                            eventual_writes_db, z3.IntVal(val), s[f"db{k}"]
                        ),
                        t[f"dirty{k}"] == z3.BoolVal(not eventual_writes_db),
                        t[f"level{k}"] == LVL_EVENTUAL,
                        t[f"durable{k}"] == z3.If(
                            eventual_writes_db,
                            z3.BoolVal(False),    # BUG: non-durable value in db
                            s[f"durable{k}"],     # faithful: db untouched, unchanged
                        ),
                        t["crashed"] == s["crashed"],
                        t["recovered"] == s["recovered"],
                        *self._frame_except_key(s, t, k),
                    )
                )

        # flush(): atomically copy every dirty key's memory value into SQLite and
        # clear its dirty flag. Matches KVDomain.flush (begin/write/commit).
        flush_cons = [not_crashed, z3.Not(s["recovered"])]
        for k in KEYS:
            flush_cons.append(
                t[f"db{k}"] == z3.If(s[f"dirty{k}"], s[f"mem{k}"], s[f"db{k}"])
            )
            flush_cons.append(z3.Not(t[f"dirty{k}"]))
            flush_cons.append(t[f"mem{k}"] == s[f"mem{k}"])
            flush_cons.append(t[f"level{k}"] == s[f"level{k}"])
            # a flushed dirty key becomes durable; already-durable keys stay durable.
            flush_cons.append(
                t[f"durable{k}"] == z3.Or(s[f"durable{k}"], s[f"dirty{k}"])
            )
        flush_cons.append(t["crashed"] == s["crashed"])
        flush_cons.append(t["recovered"] == s["recovered"])
        actions.append(z3.And(flush_cons))

        # crash(): process dies. Memory discarded (set to 0), dirty pending lost.
        # SQLite (db) survives untouched. crashed := True.
        crash_cons = [not_crashed, z3.Not(s["recovered"])]
        for k in KEYS:
            crash_cons.append(t[f"mem{k}"] == 0)       # memory gone
            crash_cons.append(t[f"db{k}"] == s[f"db{k}"])  # SQLite intact
            crash_cons.append(z3.Not(t[f"dirty{k}"]))  # pending lost
            crash_cons.append(t[f"level{k}"] == s[f"level{k}"])
            crash_cons.append(t[f"durable{k}"] == s[f"durable{k}"])
        crash_cons.append(t["crashed"])
        crash_cons.append(z3.Not(t["recovered"]))
        actions.append(z3.And(crash_cons))

        # recover(): after a crash, rebuild memory from SQLite (load_from_sqlite).
        recover_cons = [s["crashed"], z3.Not(s["recovered"])]
        for k in KEYS:
            recover_cons.append(t[f"mem{k}"] == s[f"db{k}"])  # memory := SQLite
            recover_cons.append(t[f"db{k}"] == s[f"db{k}"])
            recover_cons.append(z3.Not(t[f"dirty{k}"]))
            recover_cons.append(t[f"level{k}"] == s[f"level{k}"])
            recover_cons.append(t[f"durable{k}"] == s[f"durable{k}"])
        recover_cons.append(t["crashed"])
        recover_cons.append(t["recovered"])
        actions.append(z3.And(recover_cons))

        # stutter once recovered (terminal): nothing changes.
        actions.append(z3.And(s["recovered"], *self._frame_all_keys(s, t),
                              t["crashed"] == s["crashed"],
                              t["recovered"] == s["recovered"]))

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def D1(self, s: State) -> z3.BoolRef:
        """After crash+recover, every key last written STRICT is present in SQLite
        (db != 0). Only meaningful once recovered."""
        conds = []
        for k in KEYS:
            conds.append(
                z3.Implies(
                    z3.And(s["recovered"], s[f"level{k}"] == LVL_STRICT),
                    s[f"db{k}"] != 0,
                )
            )
        return z3.And(conds)

    def D2(self, s: State) -> z3.BoolRef:
        """After crash+recover, an EVENTUAL key is present in memory iff its value
        had reached SQLite (i.e. it was flushed) before the crash. Because recover
        sets mem := db, presence-in-memory after recovery is exactly db != 0.

        We assert: once recovered, for an EVENTUAL-last-written key, presence in
        SQLite (db != 0) holds IFF the key was actually made durable through a flush
        (durable{k}). An unflushed eventual key (durable == False) must be absent
        (db == 0); a flushed one (durable == True) must be present. This has teeth:
        a mutant that sneaks an eventual value into db WITHOUT a flush leaves
        durable == False while db != 0, violating D2."""
        conds = []
        for k in KEYS:
            conds.append(
                z3.Implies(
                    z3.And(s["recovered"], s[f"level{k}"] == LVL_EVENTUAL),
                    (s[f"db{k}"] != 0) == s[f"durable{k}"],
                )
            )
        return z3.And(conds)

    def D3(self, s: State) -> z3.BoolRef:
        """No partial corruption: a key's committed SQLite value is always either
        absent (0) or one of the exact whole values ever written {VAL_A, VAL_B}.
        It is never a torn/partial value. (SQLite upserts/commits are atomic.)"""
        conds = []
        for k in KEYS:
            conds.append(
                z3.Or(
                    s[f"db{k}"] == 0,
                    s[f"db{k}"] == VAL_A,
                    s[f"db{k}"] == VAL_B,
                )
            )
        return z3.And(conds)


def make() -> TransitionSystem:
    return DurabilityTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "a STRICT write is not persisted (lost on crash)",
            DurabilityTS(mutate="d1_strict_not_persisted"),
            "D1_strict_survives_crash",
        ),
        (
            "an EVENTUAL write persists immediately (survives without flush)",
            DurabilityTS(mutate="d2_eventual_survives"),
            "D2_eventual_lost_iff_unflushed",
        ),
        (
            "a STRICT write commits a torn value",
            DurabilityTS(mutate="d3_torn_write"),
            "D3_no_partial_corruption",
        ),
    ]
