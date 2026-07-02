"""Strict transaction atomicity model (invariants S1, S2, S3, S4, S5).

Source semantics: src/pyInfra/strict.py (StrictContext.__enter__/__exit__,
after_strict_commit), plus how kv/jobs register after-commit publishes.

Distilled behavior:

  * ``__enter__`` when depth == 0 (outermost): flush eventual work, ``store.begin()``,
    set depth = 1, reset after_commit list. ``__enter__`` when depth > 0 (nested):
    just depth += 1.
  * Domain writes inside the block call ``_write_*`` (stage into SQLite tx) and, if
    in a strict tx, register an ``after_strict_commit`` callback that will publish
    the memory change. So a write under strict = one staged write + one pending
    after-commit action.
  * ``__exit__`` nested (not outermost): depth -= 1, do nothing to the store.
  * ``__exit__`` outermost with no exception: ``store.commit()``, then run every
    after_commit action, clear it, depth = 0.
  * ``__exit__`` outermost with exception: ``store.rollback()``, clear after_commit
    (publishes never run), depth = 0.
  * ``__exit__`` outermost, no exception, but ``store.commit()`` RAISES (disk
    full, SQLITE_BUSY): best-effort rollback, clear after_commit, depth = 0, and
    the error propagates. Nothing commits, nothing publishes. This transition was
    added after bug E034 (2026-07-01): the real code used to leave depth == 1 and
    the staging list populated, so every later strict block silently joined a
    dangling doomed transaction. The model previously assumed commit cannot fail.

State we model:

  * ``depth``     : current nesting depth (>= 0)
  * ``staged``    : count of writes staged into the open SQLite tx (0..MAX)
  * ``pending``   : count of registered after-commit publishes (tracks staged)
  * ``committed`` : count of writes actually committed to the store (terminal)
  * ``published`` : count of after-commit actions that actually ran (memory)
  * ``raised``    : an exception occurred inside the block (rollback path)
  * ``commit_failed`` : the outermost commit itself raised (environment fault)
  * ``done``      : the outermost block has exited (terminal marker)

A run: enter (outermost) -> [write|enter_nested|exit_nested|raise]* -> exit_ok
(commits) ; the exit on the exception path is folded into ``raise`` reaching the
outermost exit. We keep counts small (MAX_WRITES = 3).
"""

from __future__ import annotations

import z3

from .._smt import State, TransitionSystem

MAX_WRITES = 3
MAX_DEPTH = 3


class StrictTxTS(TransitionSystem):
    name = "strict_tx"

    def __init__(self, mutate: str | None = None) -> None:
        self.mutate = mutate
        self.invariants = {
            "S1_all_or_nothing": self.S1,
            "S2_memory_after_commit": self.S2,
            "S3_nested_no_inner_commit": self.S3,
            "S4_depth_non_negative": self.S4,
            "S5_failed_commit_resets": self.S5,
        }

    def declare(self, step: int) -> State:
        return {
            "depth": z3.Int(f"depth_{step}"),
            "staged": z3.Int(f"staged_{step}"),
            "pending": z3.Int(f"pending_{step}"),
            "committed": z3.Int(f"committed_{step}"),
            "published": z3.Int(f"published_{step}"),
            "raised": z3.Bool(f"raised_{step}"),
            "commit_failed": z3.Bool(f"commit_failed_{step}"),
            "done": z3.Bool(f"done_{step}"),
        }

    def init(self, s: State) -> z3.BoolRef:
        return z3.And(
            s["depth"] == 0,
            s["staged"] == 0,
            s["pending"] == 0,
            s["committed"] == 0,
            s["published"] == 0,
            z3.Not(s["raised"]),
            z3.Not(s["commit_failed"]),
            z3.Not(s["done"]),
        )

    def trans(self, s: State, t: State) -> z3.BoolRef:
        actions: list[z3.BoolRef] = []

        active = z3.And(z3.Not(s["done"]))  # block run not finished

        # mutation flags
        partial_commit = self.mutate == "s1_partial_commit"     # commit only some
        publish_on_rollback = self.mutate == "s2_publish_on_rollback"
        nested_commits = self.mutate == "s3_nested_commits"     # inner exit commits
        depth_negative = self.mutate == "s4_depth_negative"     # depth underflow

        # enter outermost: depth 0 -> 1, begin tx, reset pending/staged stay 0.
        actions.append(
            z3.And(
                active,
                s["depth"] == 0,
                z3.Not(s["raised"]),
                t["depth"] == 1,
                t["staged"] == s["staged"],
                t["pending"] == s["pending"],
                t["committed"] == s["committed"],
                t["published"] == s["published"],
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        # enter nested: depth d (>=1) -> d+1, nothing else changes.
        actions.append(
            z3.And(
                active,
                s["depth"] >= 1,
                s["depth"] < MAX_DEPTH,
                z3.Not(s["raised"]),
                t["depth"] == s["depth"] + 1,
                t["staged"] == s["staged"],
                t["pending"] == s["pending"],
                t["committed"] == s["committed"],
                t["published"] == s["published"],
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        # write inside the (any-depth) block: stage one write + register one
        # after-commit publish. Only legal while inside a tx (depth >= 1) and no
        # exception yet.
        actions.append(
            z3.And(
                active,
                s["depth"] >= 1,
                z3.Not(s["raised"]),
                s["staged"] < MAX_WRITES,
                t["staged"] == s["staged"] + 1,
                t["pending"] == s["pending"] + 1,
                t["depth"] == s["depth"],
                t["committed"] == s["committed"],
                t["published"] == s["published"],
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        # raise(exc): mark the exception; depth unchanged (the exit handler will
        # see exc_type != None). Only inside a block.
        actions.append(
            z3.And(
                active,
                s["depth"] >= 1,
                z3.Not(s["raised"]),
                t["raised"],
                t["depth"] == s["depth"],
                t["staged"] == s["staged"],
                t["pending"] == s["pending"],
                t["committed"] == s["committed"],
                t["published"] == s["published"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        # exit nested (depth > 1): just depth -= 1; store untouched, no commit/
        # rollback, no publishes. (StrictContext.__exit__ non-outermost branch.)
        # MUTATION s3_nested_commits: the nested exit COMMITS the staged writes
        # (publishes too) -- an inner block must never touch the store. Kills S3.
        # MUTATION s4_depth_negative: nested exit underflows depth below 0. Kills S4.
        actions.append(
            z3.And(
                active,
                s["depth"] > 1,
                t["depth"] == s["depth"] - 1,
                t["staged"] == s["staged"],
                t["pending"] == s["pending"],
                t["committed"] == z3.If(
                    nested_commits, s["committed"] + s["staged"], s["committed"]
                ),
                t["published"] == z3.If(
                    nested_commits, s["published"] + s["pending"], s["published"]
                ),
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        # MUTATION s4_depth_negative: an extra "exit" action that runs at depth 1
        # and drops depth to -1 (underflow). Violates S4.
        if depth_negative:
            actions.append(
                z3.And(
                    active,
                    s["depth"] == 1,
                    t["depth"] == s["depth"] - 2,   # BUG: -> -1
                    t["staged"] == s["staged"],
                    t["pending"] == s["pending"],
                    t["committed"] == s["committed"],
                    t["published"] == s["published"],
                    t["raised"] == s["raised"],
                    t["commit_failed"] == s["commit_failed"],
                    t["done"],
                )
            )

        # exit outermost, NO exception: commit() then run all after-commit
        # publishes; depth -> 0; done.
        # MUTATION s1_partial_commit: commit only SOME staged writes (staged-1) but
        # publish all -> committed != published, not all-or-nothing. Kills S1.
        actions.append(
            z3.And(
                active,
                s["depth"] == 1,
                z3.Not(s["raised"]),
                t["committed"] == z3.If(
                    partial_commit,
                    s["committed"] + z3.If(s["staged"] > 0, s["staged"] - 1, s["staged"]),
                    s["committed"] + s["staged"],   # all staged commit
                ),
                t["published"] == s["published"] + s["pending"], # all publishes run
                t["staged"] == 0,
                t["pending"] == 0,
                t["depth"] == 0,
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"],
            )
        )

        # exit outermost, no exception, but COMMIT FAILS (environment fault:
        # disk full, SQLITE_BUSY). Faithful post-E034 semantics: best-effort
        # rollback -> nothing commits, after-commit staging cleared -> nothing
        # publishes, depth resets to 0, the error propagates (done).
        # MUTATION s5_commit_fail_no_reset (the E034 bug shape): the failed
        # commit leaves depth == 1 and staged/pending populated, so a later
        # strict block would treat itself as nested and silently join the
        # dangling doomed transaction. Kills S5.
        commit_fail_no_reset = self.mutate == "s5_commit_fail_no_reset"
        actions.append(
            z3.And(
                active,
                s["depth"] == 1,
                z3.Not(s["raised"]),
                t["commit_failed"],
                t["committed"] == s["committed"],   # rollback: nothing commits
                t["published"] == s["published"],   # staging dropped: no publishes
                t["staged"] == z3.If(commit_fail_no_reset, s["staged"], 0),
                t["pending"] == z3.If(commit_fail_no_reset, s["pending"], 0),
                t["depth"] == z3.If(commit_fail_no_reset, s["depth"], 0),
                t["raised"] == s["raised"],
                t["done"],
            )
        )

        # exit outermost, WITH exception: rollback() -> nothing commits; clear
        # after-commit -> no publishes; depth -> 0; done.
        # MUTATION s2_publish_on_rollback: run the after-commit publishes EVEN on
        # the rollback path -> memory mutated without a commit. Kills S2.
        actions.append(
            z3.And(
                active,
                s["depth"] == 1,
                s["raised"],
                t["committed"] == s["committed"],   # unchanged (rollback)
                t["published"] == z3.If(
                    publish_on_rollback,
                    s["published"] + s["pending"],  # BUG: publishes on rollback
                    s["published"],                 # faithful: no publishes
                ),
                t["staged"] == 0,
                t["pending"] == 0,
                t["depth"] == 0,
                t["raised"] == s["raised"],
                t["done"],
            )
        )

        # stutter once done (terminal).
        actions.append(
            z3.And(
                s["done"],
                t["depth"] == s["depth"],
                t["staged"] == s["staged"],
                t["pending"] == s["pending"],
                t["committed"] == s["committed"],
                t["published"] == s["published"],
                t["raised"] == s["raised"],
                t["commit_failed"] == s["commit_failed"],
                t["done"] == s["done"],
            )
        )

        return z3.Or(actions)

    # -- invariants ----------------------------------------------------------
    def S1(self, s: State) -> z3.BoolRef:
        """After the outermost block exits (done), either ALL writes ever made in
        the block are committed (no-exc path) or NONE are (exc path). Since the
        only writes in a run are the staged ones, and on commit committed grows by
        staged while on rollback it stays 0, we assert: done => committed is 0 or
        committed equals the total writes performed. We track total via
        committed+published: on success both equal the write count; on rollback
        both are 0. So the cross-check is: done => (committed == published)."""
        # committed counts store-commits; published counts memory-publishes. The
        # all-or-nothing guarantee is that these move together.
        return z3.Implies(s["done"], s["committed"] == s["published"])

    def S2(self, s: State) -> z3.BoolRef:
        """after_commit actions run iff a commit happened. published > 0 requires
        committed > 0, and on the rollback path published stays 0."""
        return z3.Implies(s["done"], (s["published"] > 0) == (s["committed"] > 0))

    def S3(self, s: State) -> z3.BoolRef:
        """A nested exit never commits/rolls back the store: while depth > 1 no
        commit/publish may have happened spuriously. We assert that committed and
        published only ever become nonzero at depth 0 (i.e. after the outermost
        exit). Equivalently: depth >= 1 => committed == 0 and published == 0,
        because in a single run the store mutates only at the outermost exit."""
        inside = s["depth"] >= 1
        return z3.Implies(inside, z3.And(s["committed"] == 0, s["published"] == 0))

    def S4(self, s: State) -> z3.BoolRef:
        """depth >= 0 always; and after the outermost exit (done) depth == 0."""
        return z3.And(s["depth"] >= 0, z3.Implies(s["done"], s["depth"] == 0))

    def S5(self, s: State) -> z3.BoolRef:
        """A failed commit must leave the strict machinery fully reset: the run
        is over (done), depth is 0, and no staged writes or pending publishes
        survive to poison a later strict block. This is exactly the guarantee
        the E034 bug violated (it left depth == 1 and staging populated)."""
        return z3.Implies(
            s["commit_failed"],
            z3.And(
                s["done"],
                s["depth"] == 0,
                s["staged"] == 0,
                s["pending"] == 0,
            ),
        )


def make() -> TransitionSystem:
    return StrictTxTS()


def mutants() -> list[tuple[str, TransitionSystem, str]]:
    return [
        (
            "commit only some staged writes (not all-or-nothing)",
            StrictTxTS(mutate="s1_partial_commit"),
            "S1_all_or_nothing",
        ),
        (
            "run after-commit publishes on the rollback path",
            StrictTxTS(mutate="s2_publish_on_rollback"),
            "S2_memory_after_commit",
        ),
        (
            "a nested exit commits the store",
            StrictTxTS(mutate="s3_nested_commits"),
            "S3_nested_no_inner_commit",
        ),
        (
            "an exit underflows depth below zero",
            StrictTxTS(mutate="s4_depth_negative"),
            "S4_depth_non_negative",
        ),
        (
            "a failed commit leaves depth/staging un-reset (bug E034)",
            StrictTxTS(mutate="s5_commit_fail_no_reset"),
            "S5_failed_commit_resets",
        ),
    ]
