"""Workflow sleep-ordinal / resume model (invariants W1, W2).

Source semantics: src/pyInfra/domains/workflows/api.py
(``WorkflowContext.sleep`` / ``_sleep_until`` / ``WorkflowsDomain.resume``).

Each ``ctx.sleep(...)`` does ``self._sleep_ordinal += 1`` and uses
``step_name = f"__sleep__{ordinal}"`` as its durable checkpoint. So ordinals are
assigned 1, 2, 3, ... in execution order. ``_sleep_until`` records the wake_at as
the step result; on RE-EXECUTION it finds the completed step and:

  * if ``stored_wake_at <= now`` -> returns immediately (the sleep is "due",
    execution continues PAST it without re-sleeping);
  * else -> goes back to SLEEPING (still in the future).

``resume`` re-runs the handler from the top. Because completed sleep checkpoints
are skipped when due, the body that follows an ALREADY-due sleep does not re-run a
second sleep, and a not-yet-due sleep stops execution again (so handler code after
it never runs twice).

We model a handler with a bounded list of SLEEP checkpoints. State:

  * ``ordinal``        : the running sleep ordinal during the current execution
    pass (reset to 0 at the start of each pass; counts sleeps hit this pass).
  * ``max_ordinal``    : the largest ordinal ever ASSIGNED (monotone across passes
    only in the sense that each pass re-assigns 1..k in order; we track the count
    of distinct checkpoints completed).
  * ``done_i``         : sleep checkpoint i has been COMPLETED (its wake_at stored)
  * ``due_i``          : checkpoint i's wake_at <= now (it is due / in the past)
  * ``status``         : RUNNING | SLEEPING | COMPLETED
  * ``body_runs``      : how many times the terminal body (after the last sleep)
    has executed -- must never exceed 1 (idempotent resume).
  * ``cur``            : index of the next checkpoint to process in this pass.

Actions model one execution pass step-by-step (execute_to_sleep) and resume
(restart a pass from the top, skipping completed+due checkpoints).
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

K_SLEEPS = 2  # number of sleep checkpoints in the modelled handler

_S = z3.Datatype("WFStatus")
_S.declare("RUNNING")
_S.declare("SLEEPING")
_S.declare("COMPLETED")
WFStatus = _S.create()
RUNNING = WFStatus.RUNNING
SLEEPING = WFStatus.SLEEPING
COMPLETED = WFStatus.COMPLETED


class WorkflowTS(TransitionSystem):
    name = "workflow"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "W1_ordinal_monotone": self.W1,
            "W2_idempotent_resume": self.W2,
        }

    def declare(self, step: int) -> State:
        s: State = {
            "ordinal": z3.Int(f"ordinal_{step}"),
            "cur": z3.Int(f"cur_{step}"),
            "status": z3.Const(f"status_{step}", WFStatus),
            "body_runs": z3.Int(f"body_runs_{step}"),
            # MONITOR: the terminal body executed while some completed sleep was
            # still NOT due (i.e. execution ran PAST a not-yet-due sleep). The
            # faithful runtime re-sleeps on such a checkpoint so the body is never
            # reached; this stays False. A mutant that skips the re-sleep flips it.
            "body_past_pending": z3.Bool(f"body_past_pending_{step}"),
        }
        for i in range(K_SLEEPS):
            s[f"done{i}"] = z3.Bool(f"done{i}_{step}")
            s[f"due{i}"] = z3.Bool(f"due{i}_{step}")
            # ordinal assigned to checkpoint i in the most recent pass that hit it.
            s[f"ord{i}"] = z3.Int(f"ord{i}_{step}")
        return s

    def init(self, s: State) -> z3.BoolRef:
        cons = [
            s["ordinal"] == 0,
            s["cur"] == 0,
            s["status"] == RUNNING,
            s["body_runs"] == 0,
            z3.Not(s["body_past_pending"]),
        ]
        for i in range(K_SLEEPS):
            cons.append(z3.Not(s[f"done{i}"]))
            # due-ness is an environment input; fix it at init and hold it (the
            # passage of time only makes more sleeps due -- monotone -- but for the
            # idempotency property we examine a fixed snapshot of due-ness).
            cons.append(s[f"ord{i}"] == 0)
        return z3.And(cons)

    def _frame_sleeps(self, s, t, due_const=True):
        c = []
        for i in range(K_SLEEPS):
            c.append(t[f"done{i}"] == s[f"done{i}"])
            c.append(t[f"ord{i}"] == s[f"ord{i}"])
            if due_const:
                c.append(t[f"due{i}"] == s[f"due{i}"])
        return c

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        # due-ness frame: due flags never change spontaneously (environment input
        # held fixed across the run; a separate "advance_time" action makes a sleep
        # due). We keep due monotone: once due, stays due.
        def due_frame(t, s):
            return [t[f"due{i}"] == s[f"due{i}"] for i in range(K_SLEEPS)]

        # mutation flags
        # W1: ordinal assigned out of order (new_ord + 1 instead of new_ord) so the
        # per-checkpoint ord_i no longer equals its position i+1.
        ord_out_of_order = self.mutate == "w1_out_of_order"
        # W2: a not-yet-due replayed sleep does NOT re-sleep but continues -> the
        # post-sleep body runs again on resume (body_runs reaches 2).
        replay_skips_sleep = self.mutate == "w2_replay_no_sleep"

        # ---- execute_to_sleep at checkpoint `cur` ----
        for i in range(K_SLEEPS):
            # Case A: checkpoint i is NOT yet completed -> first time hitting it.
            # Assign the next ordinal, record the checkpoint, and:
            #   * if it's due (wake already passed) -> continue past it (rare on a
            #     first hit, but handle faithfully): mark done, advance cur, stay
            #     RUNNING.
            #   * else -> go SLEEPING (record wake_at).
            first_hit = z3.And(
                s["status"] == RUNNING,
                s["cur"] == i,
                z3.Not(s[f"done{i}"]),
            )
            new_ord = s["ordinal"] + 1
            ord_assign = new_ord + 1 if ord_out_of_order else new_ord
            actions.append(
                z3.And(
                    first_hit,
                    t["ordinal"] == new_ord,
                    t[f"ord{i}"] == ord_assign,       # ordinal assigned to i
                    t[f"done{i}"],                    # checkpoint recorded
                    z3.If(
                        s[f"due{i}"],
                        z3.And(t["status"] == RUNNING, t["cur"] == s["cur"] + 1),
                        z3.And(t["status"] == SLEEPING, t["cur"] == s["cur"]),
                    ),
                    t["body_runs"] == s["body_runs"],
                    t["body_past_pending"] == s["body_past_pending"],
                    *[t[f"done{j}"] == s[f"done{j}"] for j in range(K_SLEEPS) if j != i],
                    *[t[f"ord{j}"] == s[f"ord{j}"] for j in range(K_SLEEPS) if j != i],
                    *due_frame(t, s),
                )
            )

            # Case B: checkpoint i already completed AND due -> skip (continue past
            # without re-sleeping). Re-assign ordinal in this pass (1..k order) and
            # advance cur. status stays RUNNING.
            replay_due = z3.And(
                s["status"] == RUNNING,
                s["cur"] == i,
                s[f"done{i}"],
                s[f"due{i}"],
            )
            actions.append(
                z3.And(
                    replay_due,
                    t["ordinal"] == new_ord,
                    t[f"ord{i}"] == ord_assign,
                    t["cur"] == s["cur"] + 1,
                    t["status"] == RUNNING,
                    t["body_runs"] == s["body_runs"],
                    t["body_past_pending"] == s["body_past_pending"],
                    *[t[f"done{j}"] == s[f"done{j}"] for j in range(K_SLEEPS)],
                    *[t[f"ord{j}"] == s[f"ord{j}"] for j in range(K_SLEEPS) if j != i],
                    *due_frame(t, s),
                )
            )

            # Case C: checkpoint i already completed AND NOT due -> re-sleep
            # (stop execution again; the body after it must NOT run). status ->
            # SLEEPING, cur unchanged.
            replay_not_due = z3.And(
                s["status"] == RUNNING,
                s["cur"] == i,
                s[f"done{i}"],
                z3.Not(s[f"due{i}"]),
            )
            actions.append(
                z3.And(
                    replay_not_due,
                    t["ordinal"] == new_ord,
                    t[f"ord{i}"] == ord_assign,
                    # faithful: re-sleep (cur unchanged, SLEEPING). W2 mutant:
                    # continue past it (cur += 1, RUNNING) -> body re-runs on resume.
                    t["cur"] == z3.If(replay_skips_sleep, s["cur"] + 1, s["cur"]),
                    t["status"] == (RUNNING if replay_skips_sleep else SLEEPING),
                    t["body_runs"] == s["body_runs"],
                    t["body_past_pending"] == s["body_past_pending"],
                    *[t[f"done{j}"] == s[f"done{j}"] for j in range(K_SLEEPS)],
                    *[t[f"ord{j}"] == s[f"ord{j}"] for j in range(K_SLEEPS) if j != i],
                    *due_frame(t, s),
                )
            )

        # ---- reach the body: all checkpoints processed (cur == K_SLEEPS) while
        # RUNNING -> run the terminal body exactly once and COMPLETE. The monitor
        # records whether ANY completed sleep was still NOT due when the body ran
        # (i.e. execution slipped past a pending sleep). The faithful runtime can
        # never reach the body in that situation (Case C re-sleeps), so this stays
        # False; the W2 mutant that skips the re-sleep sets it True. ----
        some_pending = z3.Or(
            *[z3.And(s[f"done{i}"], z3.Not(s[f"due{i}"])) for i in range(K_SLEEPS)]
        )
        actions.append(
            z3.And(
                s["status"] == RUNNING,
                s["cur"] == K_SLEEPS,
                t["status"] == COMPLETED,
                t["body_runs"] == s["body_runs"] + 1,
                t["body_past_pending"] == z3.Or(s["body_past_pending"], some_pending),
                t["ordinal"] == s["ordinal"],
                t["cur"] == s["cur"],
                *self._frame_sleeps(s, t),
            )
        )

        # ---- resume: restart a pass from the top. ordinal resets to 0, cur to 0,
        # status RUNNING. Only legal from SLEEPING (resume wakes a sleeping run).
        # Re-execution will skip completed+due checkpoints (Case B). ----
        actions.append(
            z3.And(
                s["status"] == SLEEPING,
                t["status"] == RUNNING,
                t["ordinal"] == 0,
                t["cur"] == 0,
                t["body_runs"] == s["body_runs"],
                t["body_past_pending"] == s["body_past_pending"],
                *self._frame_sleeps(s, t),
            )
        )

        # ---- advance_time: make the earliest not-yet-due completed sleep become
        # due (monotone passage of time). Models wake_at <= now becoming true. ----
        for i in range(K_SLEEPS):
            actions.append(
                z3.And(
                    z3.Not(s[f"due{i}"]),
                    t[f"due{i}"],
                    *[t[f"due{j}"] == s[f"due{j}"] for j in range(K_SLEEPS) if j != i],
                    t["ordinal"] == s["ordinal"],
                    t["cur"] == s["cur"],
                    t["status"] == s["status"],
                    t["body_runs"] == s["body_runs"],
                    t["body_past_pending"] == s["body_past_pending"],
                    *[t[f"done{j}"] == s[f"done{j}"] for j in range(K_SLEEPS)],
                    *[t[f"ord{j}"] == s[f"ord{j}"] for j in range(K_SLEEPS)],
                )
            )

        # ---- terminal stutter (COMPLETED). ----
        actions.append(
            z3.And(
                s["status"] == COMPLETED,
                t["status"] == COMPLETED,
                t["ordinal"] == s["ordinal"],
                t["cur"] == s["cur"],
                t["body_runs"] == s["body_runs"],
                t["body_past_pending"] == s["body_past_pending"],
                *self._frame_sleeps(s, t),
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def W1(self, s: State) -> z3.BoolRef:
        """Ordinals are assigned 1, 2, 3, ... in order. Within any pass, the
        ordinal assigned to checkpoint i (once it has been hit, ord_i > 0) equals
        i+1 in execution order: checkpoint 0 gets 1, checkpoint 1 gets 2, etc. We
        assert: for each hit checkpoint, ord_i == i+1, and the running ordinal never
        exceeds the number of checkpoints, and is non-negative."""
        cons = [s["ordinal"] >= 0, s["ordinal"] <= K_SLEEPS]
        for i in range(K_SLEEPS):
            # ord_i is either 0 (not yet hit this run) or exactly its positional
            # ordinal i+1 -- ordinals are assigned strictly in checkpoint order.
            cons.append(z3.Or(s[f"ord{i}"] == 0, s[f"ord{i}"] == i + 1))
        return z3.And(cons)

    def W2(self, s: State) -> z3.BoolRef:
        """Idempotent resume: the terminal body never runs more than once AND never
        runs past a not-yet-due sleep. Re-execution skips already-due sleeps and
        re-sleeps on not-yet-due ones, so no matter how many times resume is called,
        the post-sleep body executes at most once and only after all its preceding
        sleeps are due. We assert: body_runs <= 1, and the ``body_past_pending``
        monitor (set when the body runs while a completed sleep is still not due)
        stays False -- this is what gives W2 teeth against a mutant that skips the
        re-sleep on resume and lets the body run prematurely."""
        return z3.And(s["body_runs"] <= 1, z3.Not(s["body_past_pending"]))


def make() -> TransitionSystem:
    return WorkflowTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "sleep ordinals assigned out of order",
            WorkflowTS(mutate="w1_out_of_order"),
            "W1_ordinal_monotone",
        ),
        (
            "a not-yet-due sleep is skipped on resume (body re-runs)",
            WorkflowTS(mutate="w2_replay_no_sleep"),
            "W2_idempotent_resume",
        ),
    ]
