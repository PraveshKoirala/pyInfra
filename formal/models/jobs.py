"""Jobs lifecycle model (invariants J1, J2, J3).

Source semantics: src/pyInfra/domains/jobs/api.py + records.py.

The real fail() logic (api.py fail):
    attempts = job.attempts + 1
    if retry and attempts < max_attempts:  -> QUEUED  (requeue, worker cleared)
    else:                                   -> DEAD if retry else FAILED
So:
  * retryable failure under the limit -> QUEUED (attempts incremented)
  * retryable failure that hits/over the limit -> DEAD
  * non-retryable failure -> FAILED  (regardless of attempts)

Status set in the real library: queued, claimed, succeeded, failed, cancelled, dead.
The spec catalog names {pending, claimed, succeeded, failed, dead}; we map
spec ``pending`` -> library ``queued`` and model the lifecycle-relevant subset
{QUEUED, CLAIMED, SUCCEEDED, FAILED, DEAD}. CANCELLED/RETRY (manual) are out of
scope for these three invariants.

Terminal statuses {SUCCEEDED, FAILED, DEAD} never transition out.

We model ONE job (enough for J2/J3) but track ownership against TWO workers to
express J1 (single owner / no double-claim). State:

  * ``status``  : enum QUEUED|CLAIMED|SUCCEEDED|FAILED|DEAD
  * ``owner``   : 0 (none) | 1 | 2  (which worker holds the claim)
  * ``attempts``: number of attempts so far (0..MAX_ATTEMPTS)
  * ``max``     : max_attempts (constant)

Actions: claim (by worker 1 or 2), ack, fail_retry, fail_noretry, expire_claim.
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

MAX_ATTEMPTS = 3
N_WORKERS = 2

_J = z3.Datatype("JobStatus")
_J.declare("QUEUED")
_J.declare("CLAIMED")
_J.declare("SUCCEEDED")
_J.declare("FAILED")
_J.declare("DEAD")
JobStatus = _J.create()
QUEUED = JobStatus.QUEUED
CLAIMED = JobStatus.CLAIMED
SUCCEEDED = JobStatus.SUCCEEDED
FAILED = JobStatus.FAILED
DEAD = JobStatus.DEAD


class JobsTS(TransitionSystem):
    name = "jobs"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "J1_single_owner": self.J1,
            "J2_valid_transitions": self.J2,
            "J3_attempts_bounded": self.J3,
        }

    def declare(self, step: int) -> State:
        return {
            "status": z3.Const(f"status_{step}", JobStatus),
            "owner": z3.Int(f"owner_{step}"),
            "attempts": z3.Int(f"attempts_{step}"),
            "max": z3.Int(f"max_{step}"),
            # number of times this job has been claimed since it was last NOT
            # claimed -- a single-owner job is claimed exactly once. This gives J1
            # teeth against a double-claim race (which the single ``owner`` int
            # could not observe, since overwriting it keeps a valid worker id).
            "claim_count": z3.Int(f"claim_count_{step}"),
        }

    def init(self, s: State) -> z3.BoolRef:
        return z3.And(
            s["status"] == QUEUED,
            s["owner"] == 0,
            s["attempts"] == 0,
            s["max"] == MAX_ATTEMPTS,
            s["claim_count"] == 0,
        )

    def _is_terminal(self, st) -> z3.BoolRef:
        return z3.Or(st == SUCCEEDED, st == FAILED, st == DEAD)

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []
        keep_max = t["max"] == s["max"]

        # claim by worker w: only a QUEUED job, and only when not already owned.
        # A fresh claim sets claim_count := 1 (the job is now owned by exactly one).
        for w in range(1, N_WORKERS + 1):
            actions.append(
                z3.And(
                    s["status"] == QUEUED,
                    s["owner"] == 0,
                    t["status"] == CLAIMED,
                    t["owner"] == w,
                    t["attempts"] == s["attempts"],
                    t["claim_count"] == 1,
                    keep_max,
                )
            )

        # MUTATION j1_double_claim: a 2nd worker re-claims an already-CLAIMED job,
        # overwriting the owner (drops the owner==0 guard) and BUMPING claim_count
        # past 1 -- two claims on one held job. Violates J1.
        if self.mutate == "j1_double_claim":
            for w in range(1, N_WORKERS + 1):
                actions.append(
                    z3.And(
                        s["status"] == CLAIMED,
                        s["owner"] != w,
                        t["status"] == CLAIMED,
                        t["owner"] == w,
                        t["attempts"] == s["attempts"],
                        t["claim_count"] == s["claim_count"] + 1,
                        keep_max,
                    )
                )
        # MUTATION j2_unclaimed_owner: an ack leaves the job SUCCEEDED but RETAINS a
        # (stale) owner -> a non-CLAIMED job with owner != 0. Violates J2's owner_ok.
        if self.mutate == "j2_unclaimed_owner":
            actions.append(
                z3.And(
                    s["status"] == CLAIMED,
                    t["status"] == SUCCEEDED,
                    t["owner"] == s["owner"],   # BUG: owner not cleared
                    t["attempts"] == s["attempts"],
                    t["claim_count"] == 0,
                    keep_max,
                )
            )

        # ack: CLAIMED -> SUCCEEDED, owner cleared (real ack only sets status, but
        # the job is terminal so owner is irrelevant; clear for cleanliness).
        actions.append(
            z3.And(
                s["status"] == CLAIMED,
                t["status"] == SUCCEEDED,
                t["owner"] == 0,
                t["attempts"] == s["attempts"],
                t["claim_count"] == 0,
                keep_max,
            )
        )

        # fail(retry=True): attempts += 1. If new attempts < max -> QUEUED (worker
        # cleared). Else -> DEAD. Only a CLAIMED job is failed by a worker.
        # MUTATION j3_requeue_over_limit: always re-QUEUE on failure, never DEAD --
        # so a job can be QUEUED with attempts >= max. Violates J3.
        if self.mutate == "j3_requeue_over_limit":
            actions.append(
                z3.And(
                    s["status"] == CLAIMED,
                    t["attempts"] == s["attempts"] + 1,
                    t["status"] == QUEUED,   # BUG: never goes DEAD at the limit
                    t["owner"] == 0,
                    t["claim_count"] == 0,
                    keep_max,
                )
            )
        else:
            actions.append(
                z3.And(
                    s["status"] == CLAIMED,
                    t["attempts"] == s["attempts"] + 1,
                    z3.If(
                        s["attempts"] + 1 < s["max"],
                        z3.And(t["status"] == QUEUED, t["owner"] == 0),
                        z3.And(t["status"] == DEAD, t["owner"] == 0),
                    ),
                    t["claim_count"] == 0,
                    keep_max,
                )
            )

        # fail(retry=False): -> FAILED, attempts += 1, worker cleared.
        actions.append(
            z3.And(
                s["status"] == CLAIMED,
                t["status"] == FAILED,
                t["attempts"] == s["attempts"] + 1,
                t["owner"] == 0,
                t["claim_count"] == 0,
                keep_max,
            )
        )

        # expire_claim (requeue_stale): a CLAIMED job whose deadline passed goes
        # back to QUEUED, worker cleared. attempts unchanged (real requeue_stale
        # does not bump attempts).
        actions.append(
            z3.And(
                s["status"] == CLAIMED,
                t["status"] == QUEUED,
                t["owner"] == 0,
                t["attempts"] == s["attempts"],
                t["claim_count"] == 0,
                keep_max,
            )
        )

        # terminal stutter: terminal jobs never transition out.
        actions.append(
            z3.And(
                self._is_terminal(s["status"]),
                t["status"] == s["status"],
                t["owner"] == s["owner"],
                t["attempts"] == s["attempts"],
                t["claim_count"] == s["claim_count"],
                keep_max,
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def J1(self, s: State) -> z3.BoolRef:
        """A claimed job has EXACTLY ONE owner: a worker in 1..N, and it was claimed
        exactly once (claim_count == 1). The claim guard requires owner == 0, so a
        CLAIMED job cannot be re-claimed -- a double-claim would push claim_count
        to 2, which this asserts can never happen. A non-claimed job has no owner
        and claim_count == 0."""
        claimed_single_owner = z3.Implies(
            s["status"] == CLAIMED,
            z3.And(
                s["owner"] >= 1,
                s["owner"] <= N_WORKERS,
                s["claim_count"] == 1,   # claimed exactly once -> single owner
            ),
        )
        unclaimed_no_owner = z3.Implies(
            s["status"] != CLAIMED,
            z3.And(s["owner"] == 0, s["claim_count"] == 0),
        )
        return z3.And(claimed_single_owner, unclaimed_no_owner)

    def J2(self, s: State) -> z3.BoolRef:
        """Valid transitions / terminal stability. Encoded as a state-wellformedness
        predicate: status is one of the five valid statuses, and the owner field is
        consistent (terminal & queued have no owner). Terminal-never-leaves is
        guaranteed structurally by the only terminal action being the stutter (an
        inductive property checked by k-induction together with this predicate)."""
        valid = z3.Or(
            s["status"] == QUEUED,
            s["status"] == CLAIMED,
            s["status"] == SUCCEEDED,
            s["status"] == FAILED,
            s["status"] == DEAD,
        )
        # QUEUED and terminal states carry no owner; only CLAIMED owns.
        owner_ok = z3.Implies(s["status"] != CLAIMED, s["owner"] == 0)
        return z3.And(valid, owner_ok)

    def J3(self, s: State) -> z3.BoolRef:
        """attempts is bounded by max_attempts, and reaching the retry limit lands
        the job in DEAD. We assert: 0 <= attempts <= max; and a job is never QUEUED
        or CLAIMED with attempts >= max (once the limit is hit on a retryable
        failure it must be DEAD, never re-queued). Equivalently:
        attempts >= max => status is terminal."""
        bounded = z3.And(s["attempts"] >= 0, s["attempts"] <= s["max"])
        limit_dead = z3.Implies(
            s["attempts"] >= s["max"], self._is_terminal(s["status"])
        )
        return z3.And(bounded, limit_dead)


def make() -> TransitionSystem:
    return JobsTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "a 2nd worker re-claims an already-claimed job",
            JobsTS(mutate="j1_double_claim"),
            "J1_single_owner",
        ),
        (
            "ack leaves a stale owner on a terminal job",
            JobsTS(mutate="j2_unclaimed_owner"),
            "J2_valid_transitions",
        ),
        (
            "failure always re-queues, never goes DEAD at the limit",
            JobsTS(mutate="j3_requeue_over_limit"),
            "J3_attempts_bounded",
        ),
    ]
