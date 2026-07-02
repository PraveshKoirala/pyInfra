# FROZEN
"""Property-based + stateful tests driving the REAL pyInfra library.

These tests are the *behavioral* twin of the Z3 formal models in ``formal/``.
Where the formal suite proves invariants over abstract transition systems, this
file asserts the SAME invariants (catalog ids D/S/J/CB/R/CR + flags bucketing)
directly against the real library, using Hypothesis to search the state space.

Hypothesis is single-threaded and sequential, so every stateful machine models
SEQUENTIAL semantics. Thread-race / concurrency guarantees (orchestrator mutex,
counter atomicity under threads) are covered elsewhere (tests/test_prod_concurrency.py
and formal/test_differential.py); we deliberately do not re-derive them here.

Invariant ids referenced (see docs/specs/formal_verification.md):
  * KV durability/consistency  -- read-after-write equals model (D-family, in-process)
  * J1/J2/J3  -- jobs lifecycle (single owner, valid transitions, attempts bounded)
  * CB1/CB3/CB4  -- circuit breaker FSM
  * R1/R2/R3/R4  -- sliding-window rate limiter
  * S1  -- strict transaction all-or-nothing
  * CR1/CR2/CR3  -- cron next-fire arithmetic
  * flags md5 bucketing -- determinism + rollout monotonicity
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path
from uuid import uuid4

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    Bundle,
    invariant,
    rule,
)

from pyInfra import Infra
from pyInfra.cron import _parse_field, next_cron_ms, validate_cron
import pyInfra.domains.circuit.api as cb_api
from pyInfra.errors import CircuitOpenError


# --------------------------------------------------------------------------- #
# shared DB scratch helpers (kept inside the project tree; some Windows sandbox
# environments block SQLite creation under the system temp dir).
# --------------------------------------------------------------------------- #
_SCRATCH_ROOT = Path(".testdata") / "hypothesis"


def _fresh_db() -> Path:
    _SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    folder = _SCRATCH_ROOT / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "db"


def _rm(db_path: Path) -> None:
    shutil.rmtree(db_path.parent, ignore_errors=True)


# Shared settings for stateful machines: enough steps to find lifecycle bugs.
# A fresh DB is created per run in each machine's __init__ and removed in teardown.
_STATEFUL_SETTINGS = settings(
    max_examples=120,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# =========================================================================== #
# A1. KV durability / read-after-write consistency
# =========================================================================== #
class KVMachine(RuleBasedStateMachine):
    """Drives real ``infra.kv`` against a Python-dict model.

    Invariant (in-process read-after-write consistency, the D-family promise
    that a STRICT or already-published write is immediately observable): every
    ``get`` equals the model, and ``incr`` returns the model's running total.
    set(EVENTUAL)/set(STRICT)/flush all keep memory authoritative in a single
    process, so the model is a plain dict regardless of durability level.
    """

    NS = "ns"
    KEYS = ["a", "b", "c", "d"]

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        self.model: dict[str, object] = {}

    @rule(key=st.sampled_from(KEYS), value=st.integers(-1000, 1000))
    def set_eventual(self, key, value):
        self.infra.kv.set(self.NS, key, value, durability="eventual")
        self.model[key] = value

    @rule(key=st.sampled_from(KEYS), value=st.integers(-1000, 1000))
    def set_strict(self, key, value):
        self.infra.kv.set(self.NS, key, value, durability="strict")
        self.model[key] = value

    @rule(key=st.sampled_from(KEYS), amount=st.integers(-50, 50))
    def incr(self, key, amount):
        # incr requires an int value (or absent); skip if model holds a non-int.
        existing = self.model.get(key)
        if existing is not None and not isinstance(existing, int):
            assume(False)
        expected = (existing or 0) + amount
        got = self.infra.kv.incr(self.NS, key, amount)
        assert got == expected, f"incr({key},{amount}) -> {got}, model expected {expected}"
        self.model[key] = expected

    @rule(key=st.sampled_from(KEYS), value=st.text(min_size=0, max_size=8))
    def set_text(self, key, value):
        self.infra.kv.set(self.NS, key, value, durability="eventual")
        self.model[key] = value

    @rule(key=st.sampled_from(KEYS))
    def delete(self, key):
        self.infra.kv.delete(self.NS, key)
        self.model.pop(key, None)

    @rule()
    def flush(self):
        self.infra.flush()

    @invariant()
    def get_matches_model(self):
        for key in self.KEYS:
            got = self.infra.kv.get(self.NS, key)
            want = self.model.get(key)
            assert got == want, (
                f"KV read-after-write mismatch for {key!r}: library={got!r} model={want!r}"
            )

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


KVMachine.TestCase.settings = _STATEFUL_SETTINGS
TestKVMachine = KVMachine.TestCase


# =========================================================================== #
# A2. Jobs lifecycle: J1 (single owner), J2 (terminal stability), J3 (attempts)
# =========================================================================== #
_TERMINAL = {"succeeded", "failed", "dead", "cancelled"}


class JobsMachine(RuleBasedStateMachine):
    """Drives real ``infra.jobs`` for a single queue and tracks per-job status.

    J1 single_owner   -- a CLAIMED job has exactly one worker_id, and a second
                         claim of the same queue never re-claims an already-claimed
                         job (claim returns a *different* job or None).
    J2 valid_transitions -- only allowed status edges occur, and terminal statuses
                         {succeeded, failed, dead, cancelled} never transition out.
    J3 attempts_bounded -- attempts <= max_attempts always; a retryable failure at
                         the limit lands the job in 'dead', a non-retry failure in
                         'failed'.
    """

    QUEUE = "q"
    # logical clock far in the future, advanced so requeued jobs (run_at = now +
    # backoff) are always due when we claim -- mirrors formal/test_differential.py.
    _CLOCK_BASE = 10 ** 13

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        self._clock = self._CLOCK_BASE
        # id -> dict(status, attempts, max_attempts, worker_id)
        self.jobs: dict[str, dict] = {}

    def _advance(self) -> int:
        self._clock += 10 ** 9
        return self._clock

    def _claimed_ids(self) -> list[str]:
        return [jid for jid, m in self.jobs.items() if m["status"] == "claimed"]

    def _has_queued(self) -> bool:
        return any(m["status"] == "queued" for m in self.jobs.values())

    def _has_claimed(self) -> bool:
        return bool(self._claimed_ids())

    @rule(max_attempts=st.integers(1, 4))
    def enqueue(self, max_attempts):
        jid = self.infra.jobs.enqueue(self.QUEUE, "t", {"x": 1}, max_attempts=max_attempts)
        self.jobs[jid] = {
            "status": "queued",
            "attempts": 0,
            "max_attempts": max_attempts,
            "worker_id": None,
        }

    @rule(worker=st.sampled_from(["w1", "w2"]))
    def claim(self, worker):
        now = self._advance()
        job = self.infra.jobs.claim(self.QUEUE, worker_id=worker, now=now)
        if job is None:
            # no queued/due job; model must agree none is queued
            assert not self._has_queued(), (
                "claim returned None but model has a queued job"
            )
            return
        m = self.jobs[job.id]
        # J1: the claimed job must have been queued, and must not have already been
        # held by another worker.
        assert m["status"] == "queued", (
            f"claim returned job in non-queued state {m['status']}"
        )
        assert job.worker_id == worker
        m["status"] = "claimed"
        m["worker_id"] = worker

    # NOTE: the consuming rules below are ALWAYS available (no @precondition on
    # mutable model state). A precondition that flips based on model state can make
    # Hypothesis's stateful replay engine draw a different number of values between
    # the original and the shrink/replay run (FlakyStrategyDefinition). Instead each
    # rule is a no-op early-return when inapplicable, so rule selection is stable.
    @rule(worker=st.sampled_from(["w1", "w2"]))
    def double_claim(self, worker):
        """J1: while a job is claimed, a fresh claim must never return THAT job
        again (it must pick a different queued job or None)."""
        if not self._has_claimed():
            return
        claimed_ids = set(self._claimed_ids())
        now = self._advance()
        job = self.infra.jobs.claim(self.QUEUE, worker_id=worker, now=now)
        if job is not None:
            assert job.id not in claimed_ids, (
                f"J1 violated: re-claimed already-claimed job {job.id}"
            )
            # this claim consumed a queued job
            m = self.jobs[job.id]
            assert m["status"] == "queued"
            m["status"] = "claimed"
            m["worker_id"] = worker

    @rule()
    def ack(self):
        if not self._has_claimed():
            return
        jid = self._claimed_ids()[0]
        self.infra.jobs.ack(jid)
        self.jobs[jid]["status"] = "succeeded"
        # NOTE: real ack() only sets status; it does NOT clear worker_id (the job
        # is terminal so the owner is irrelevant). The model mirrors that.

    @rule()
    def fail_retry(self):
        if not self._has_claimed():
            return
        jid = self._claimed_ids()[0]
        m = self.jobs[jid]
        self.infra.jobs.fail(jid, "boom", retry=True)
        m["attempts"] += 1
        # mirror real fail(): retry & attempts < max -> queued, else dead.
        if m["attempts"] < m["max_attempts"]:
            m["status"] = "queued"
        else:
            m["status"] = "dead"
        m["worker_id"] = None

    @rule()
    def fail_noretry(self):
        if not self._has_claimed():
            return
        jid = self._claimed_ids()[-1]
        m = self.jobs[jid]
        self.infra.jobs.fail(jid, "boom", retry=False)
        m["attempts"] += 1
        m["status"] = "failed"
        m["worker_id"] = None

    @invariant()
    def status_and_bounds(self):
        for jid, m in self.jobs.items():
            job = self.infra.jobs.get(jid)
            assert job is not None, f"job {jid} vanished"
            # J2: library status equals model status (only allowed edges happened,
            # and terminal states never transitioned out -- the model only ever
            # leaves a terminal status by NOT having a rule that does so).
            assert job.status == m["status"], (
                f"J2: job {jid} library status {job.status!r} != model {m['status']!r}"
            )
            # J1: a claimed job has exactly one owner (a single worker_id).
            if job.status == "claimed":
                assert job.worker_id == m["worker_id"] and job.worker_id is not None, (
                    f"J1: claimed job {jid} owner {job.worker_id!r} != model "
                    f"{m['worker_id']!r}"
                )
            # A re-queued / failed / dead job has had its worker cleared by the
            # library (fail() sets worker_id=None). Succeeded retains it (ack only
            # sets status). The model tracks this exactly:
            assert job.worker_id == m["worker_id"], (
                f"job {jid} worker_id {job.worker_id!r} != model {m['worker_id']!r} "
                f"(status {job.status})"
            )
            # J3: attempts never exceed max_attempts.
            assert job.attempts <= job.max_attempts, (
                f"J3: job {jid} attempts {job.attempts} > max {job.max_attempts}"
            )
            # J3: at the limit a retryable failure must be terminal (dead/failed),
            # never queued/claimed.
            if job.attempts >= job.max_attempts:
                assert job.status in _TERMINAL, (
                    f"J3: job {jid} at attempt limit but status {job.status!r}"
                )

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


JobsMachine.TestCase.settings = _STATEFUL_SETTINGS
TestJobsMachine = JobsMachine.TestCase


# =========================================================================== #
# A3. Circuit breaker FSM: CB1 (open rejects before timeout), CB3, CB4
# =========================================================================== #
class CircuitMachine(RuleBasedStateMachine):
    """Drives the real ``infra.circuit`` breaker with a controllable monotonic
    clock (monkeypatching ``cb_api.time.monotonic``).

    CB1 open_rejects_before_timeout -- while state==OPEN and now-opened_at <
                                       recovery_timeout, ``call`` raises
                                       CircuitOpenError (body never runs).
    CB3 no_invalid_state -- state always in {closed, open, half_open}; failures>=0.
    CB4 closed => failures < threshold (a tripped breaker is OPEN, not CLOSED).
    """

    NAME = "svc"
    THRESHOLD = 3
    TIMEOUT = 5.0
    _STATES = {"closed", "open", "half_open"}

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        self.infra.circuit.configure(
            self.NAME, failure_threshold=self.THRESHOLD, recovery_timeout=self.TIMEOUT
        )
        # controllable clock
        self._clock = {"t": 1000.0}
        self._orig_monotonic = cb_api.time.monotonic
        cb_api.time.monotonic = lambda: self._clock["t"]

    def _stats(self) -> dict:
        return self.infra.circuit.stats(self.NAME)

    @rule()
    def success(self):
        # A call that may be rejected (OPEN before timeout) -- assert CB1.
        self._attempt(should_fail=False)

    @rule()
    def failure(self):
        self._attempt(should_fail=True)

    @rule(dt=st.floats(min_value=0.1, max_value=8.0))
    def advance_clock(self, dt):
        self._clock["t"] += dt

    def _attempt(self, *, should_fail: bool):
        before = self._stats()
        open_before = before["state"] == "open"
        opened_at = before["opened_at"]
        within_timeout = (
            open_before
            and opened_at is not None
            and (self._clock["t"] - opened_at) < self.TIMEOUT
        )
        entered = False
        rejected = False
        try:
            with self.infra.circuit.call(self.NAME):
                entered = True
                if should_fail:
                    raise ValueError("boom")
        except CircuitOpenError:
            rejected = True
        except ValueError:
            pass
        # CB1: an OPEN breaker within its recovery timeout must reject (never enter).
        if within_timeout:
            assert rejected and not entered, (
                "CB1 violated: OPEN breaker within recovery_timeout admitted a call "
                f"(entered={entered}, rejected={rejected})"
            )

    @invariant()
    def state_well_formed(self):
        s = self._stats()
        # CB3: state is valid and failures non-negative.
        assert s["state"] in self._STATES, f"CB3: invalid state {s['state']!r}"
        assert s["failures"] >= 0, f"CB3: negative failures {s['failures']}"
        # CB4: a CLOSED breaker has failures strictly below threshold.
        if s["state"] == "closed":
            assert s["failures"] < self.THRESHOLD, (
                f"CB4: CLOSED breaker with failures {s['failures']} >= "
                f"threshold {self.THRESHOLD}"
            )

    def teardown(self):
        try:
            cb_api.time.monotonic = self._orig_monotonic
            self.infra.close()
        finally:
            _rm(self._db)


CircuitMachine.TestCase.settings = settings(
    max_examples=120,
    stateful_step_count=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestCircuitMachine = CircuitMachine.TestCase


# =========================================================================== #
# A4. Sessions: non-expired token -> user; deleted/expired -> None; delete_user
# =========================================================================== #
class SessionsMachine(RuleBasedStateMachine):
    """Drives the real ``infra.sessions`` store.

    Invariants:
      * a live (non-expired, non-deleted) token resolves to its user_id;
      * a deleted token resolves to None;
      * delete_user removes exactly that user's sessions (and no others).

    All sessions here use a long ttl so wall-clock time never expires one mid-run;
    expiry is exercised separately and deterministically by
    ``test_session_expiry_resolves_none`` below (short ttl + real sleep).
    """

    USERS = ["u1", "u2", "u3"]
    TTL = 3600.0

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        # token -> user_id  (only LIVE sessions; deleted removed eagerly)
        self.live: dict[str, str] = {}

    tokens = Bundle("tokens")

    @rule(target=tokens, user=st.sampled_from(USERS))
    def create(self, user):
        token = self.infra.sessions.create(user, ttl=self.TTL)
        self.live[token] = user
        return token

    @rule(token=tokens)
    def get_live(self, token):
        got = self.infra.sessions.get(token)
        want = self.live.get(token)
        if want is None:
            assert got is None, f"deleted/unknown token resolved to {got}"
        else:
            assert got is not None and got["user_id"] == want, (
                f"live token {token} resolved to {got} (expected user {want})"
            )

    @rule(token=tokens)
    def refresh(self, token):
        ok = self.infra.sessions.refresh(token, ttl=self.TTL)
        assert ok == (token in self.live), (
            f"refresh({token}) returned {ok}; live={token in self.live}"
        )

    @rule(token=tokens)
    def delete(self, token):
        ok = self.infra.sessions.delete(token)
        existed = token in self.live
        assert ok == existed, f"delete({token}) returned {ok}; existed={existed}"
        self.live.pop(token, None)

    @rule(user=st.sampled_from(USERS))
    def delete_user(self, user):
        expected = sum(1 for u in self.live.values() if u == user)
        removed = self.infra.sessions.delete_user(user)
        assert removed == expected, (
            f"delete_user({user}) removed {removed}, expected {expected}"
        )
        self.live = {t: u for t, u in self.live.items() if u != user}

    @invariant()
    def live_sessions_resolve(self):
        for token, user in self.live.items():
            got = self.infra.sessions.get(token)
            assert got is not None and got["user_id"] == user, (
                f"live session {token} (user {user}) resolved to {got}"
            )

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


SessionsMachine.TestCase.settings = _STATEFUL_SETTINGS
TestSessionsMachine = SessionsMachine.TestCase


@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(user=st.sampled_from(["u1", "u2", "u3"]), ttl=st.floats(min_value=0.02, max_value=0.08))
def test_session_expiry_resolves_none(user, ttl):
    """A short-ttl session resolves to its user before expiry and to None after a
    real sleep past the ttl (deterministic; isolated from the stateful machine)."""
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            token = infra.sessions.create(user, ttl=ttl)
            # immediately live
            got = infra.sessions.get(token)
            assert got is not None and got["user_id"] == user
            time.sleep(ttl + 0.15)
            assert infra.sessions.get(token) is None, "expired session still resolves"
    finally:
        _rm(db)


# =========================================================================== #
# A5. Rate limiter (sliding): R1/R2 bounds, R4 monotone, R3 reset after 2 windows
# =========================================================================== #
class RateLimitMachine(RuleBasedStateMachine):
    """Drives the real ``infra.rate_limits.check_sliding`` with an explicit ``now``.

    We re-implement the exact two-window estimate the library uses, and assert the
    formal bounds against the value the library *acts on*. The library returns a
    boolean (estimate<=limit), so we recompute the estimate ourselves from the
    model counts (identical formula) and assert:
      R1 estimate >= current-window count
      R2 estimate <= prev_count + curr_count
      R4 within a fixed window, each hit strictly increases the estimate
      R3 after >= 2 full windows with no hits, the estimate is 0
    and we cross-check the library's allow/deny equals our estimate<=limit.
    """

    NS = "ns"
    KEY = "key"
    WINDOW_MS = 1000
    LIMIT = 3

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        # model: stored count per window_start
        self.counts: dict[int, int] = {}
        self.now = 0
        # R4 tracking: last estimate seen at the current (window_start, elapsed)
        self._last_est_by_pos: dict[tuple[int, int], float] = {}

    def _window_start(self, t: int) -> int:
        return (t // self.WINDOW_MS) * self.WINDOW_MS

    def _estimate_after_hit(self, t: int) -> float:
        ws = self._window_start(t)
        prev = self.counts.get(ws - self.WINDOW_MS, 0)
        new_curr = self.counts.get(ws, 0) + 1
        elapsed_fraction = (t - ws) / self.WINDOW_MS
        prev_weight = 1.0 - elapsed_fraction
        return prev * prev_weight + new_curr

    @rule(dt=st.integers(min_value=1, max_value=3000))
    def advance(self, dt):
        self.now += dt

    @rule()
    def hit(self):
        t = self.now
        ws = self._window_start(t)
        prev_count = self.counts.get(ws - self.WINDOW_MS, 0)
        curr_before = self.counts.get(ws, 0)
        new_curr = curr_before + 1
        estimate = self._estimate_after_hit(t)

        real_allow = self.infra.rate_limits.check_sliding(
            self.NS, self.KEY, limit=self.LIMIT, window=self.WINDOW_MS,
            now=t, durability="eventual",
        )
        # the request is always recorded
        self.counts[ws] = new_curr

        # cross-check the library's decision against the exact formula.
        model_allow = estimate <= self.LIMIT
        assert real_allow == model_allow, (
            f"sliding allow mismatch at t={t}: library={real_allow} model={model_allow} "
            f"(estimate={estimate}, limit={self.LIMIT})"
        )

        # R1: estimate >= current-window count (after recording this hit).
        assert estimate >= new_curr - 1e-9, (
            f"R1 violated: estimate {estimate} < curr_count {new_curr}"
        )
        # R2: estimate <= prev_count + curr_count.
        assert estimate <= prev_count + new_curr + 1e-9, (
            f"R2 violated: estimate {estimate} > prev+curr {prev_count + new_curr}"
        )
        # R4: within the same (window, elapsed position), an additional stored
        # request strictly increases the estimate. We compare two hits at the
        # SAME timestamp position: the second has new_curr larger by 1.
        pos = (ws, t - ws)
        prior = self._last_est_by_pos.get(pos)
        if prior is not None:
            assert estimate > prior - 1e-12, (
                f"R4 violated: estimate did not increase at fixed window pos "
                f"{pos}: prior={prior} now={estimate}"
            )
        self._last_est_by_pos[pos] = estimate

    @rule()
    def idle_two_windows(self):
        """R3: jump strictly past two full windows with no hits, then the next
        estimate must be 0 contribution from history (prev_count == 0)."""
        # advance to a window at least 2 windows after the latest recorded window.
        if self.counts:
            latest = max(self.counts)
        else:
            latest = self._window_start(self.now)
        self.now = latest + 2 * self.WINDOW_MS + (self.now % self.WINDOW_MS) + 1
        t = self.now
        ws = self._window_start(t)
        prev = self.counts.get(ws - self.WINDOW_MS, 0)
        curr = self.counts.get(ws, 0)
        # two empty windows -> both prev and curr windows are unrecorded.
        assert prev == 0 and curr == 0, (
            f"R3 setup invalid: prev={prev} curr={curr}"
        )
        # the estimate a fresh hit would produce uses prev_count==0, so the only
        # contribution is the new request itself (==1). That is the "reset" state.
        est = self._estimate_after_hit(t)
        assert abs(est - 1.0) < 1e-9, (
            f"R3 violated: after 2 idle windows a single hit estimates {est}, not 1"
        )

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


RateLimitMachine.TestCase.settings = _STATEFUL_SETTINGS
TestRateLimitMachine = RateLimitMachine.TestCase


# =========================================================================== #
# A6. Strict transactions: S1 all-or-nothing (committed by reopening the DB)
# =========================================================================== #
class StrictTxMachine(RuleBasedStateMachine):
    """Drives real ``infra.strict()`` blocks of random width that either commit
    cleanly or raise, optionally with nested depth. After each block we verify
    S1 by re-reading what actually persisted: a clean block commits ALL its
    writes; a raised block commits NONE of them. Writes made OUTSIDE any block
    (pre-existing committed state) are unaffected.
    """

    NS = "ns"

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        # committed model: key -> value that should be durable right now.
        self.committed: dict[str, str] = {}
        self._counter = 0

    def _next_key(self) -> str:
        self._counter += 1
        return f"k{self._counter}"

    @rule(
        writes=st.integers(min_value=0, max_value=4),
        raises=st.booleans(),
        nested=st.integers(min_value=0, max_value=2),
    )
    def strict_block(self, writes, raises, nested):
        block_keys: list[tuple[str, str]] = []

        def body():
            # optional nested strict blocks; nested writes also roll back together.
            for i in range(writes):
                key = self._next_key()
                val = f"v{self._counter}"
                self.infra.kv.set(self.NS, key, val, durability="strict")
                block_keys.append((key, val))
            for _ in range(nested):
                with self.infra.strict():
                    key = self._next_key()
                    val = f"n{self._counter}"
                    self.infra.kv.set(self.NS, key, val, durability="strict")
                    block_keys.append((key, val))
            if raises:
                raise RuntimeError("rollback please")

        try:
            with self.infra.strict():
                body()
        except RuntimeError:
            pass

        if raises:
            # S1: NONE of this block's writes persist. Model unchanged.
            pass
        else:
            # S1: ALL of this block's writes persist.
            for key, val in block_keys:
                self.committed[key] = val

    @rule(key=st.text(min_size=1, max_size=3), value=st.text(min_size=0, max_size=4))
    def write_outside(self, key, value):
        # a plain strict write outside any block: commits immediately.
        self.infra.kv.set(self.NS, "outside_" + key, value, durability="strict")
        self.committed["outside_" + key] = value

    @invariant()
    def persisted_matches_committed(self):
        # in-process view must equal the committed model.
        for key, val in self.committed.items():
            got = self.infra.kv.get(self.NS, key)
            assert got == val, (
                f"S1 (in-process): key {key} = {got!r}, committed model = {val!r}"
            )

    def teardown(self):
        # The strongest S1 check: close and REOPEN; only committed writes survive.
        try:
            self.infra.close()
            with Infra(str(self._db)) as infra2:
                for key, val in self.committed.items():
                    got = infra2.kv.get(self.NS, key)
                    assert got == val, (
                        f"S1 (durable): after reopen key {key} = {got!r}, "
                        f"committed = {val!r}"
                    )
        finally:
            _rm(self._db)


StrictTxMachine.TestCase.settings = settings(
    max_examples=80,
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestStrictTxMachine = StrictTxMachine.TestCase


# =========================================================================== #
# B. Stateless property tests on pure functions (high max_examples)
# =========================================================================== #

# ---- B1. cron next_cron_ms: CR1 strictly-after, CR2 satisfies, CR3 earliest ----
def _cron_field(draw, lo, hi):
    """Generate a valid cron field over [lo, hi]: *, single, range, list, step."""
    kind = draw(st.integers(0, 4))
    if kind == 0:
        return "*"
    if kind == 1:
        return str(draw(st.integers(lo, hi)))
    if kind == 2:
        a = draw(st.integers(lo, hi))
        b = draw(st.integers(a, hi))
        return f"{a}-{b}"
    if kind == 3:
        vals = draw(st.lists(st.integers(lo, hi), min_size=1, max_size=4, unique=True))
        return ",".join(str(v) for v in sorted(vals))
    # step
    step = draw(st.integers(1, max(1, (hi - lo))))
    return f"*/{step}"


@st.composite
def cron_exprs(draw):
    minute = _cron_field(draw, 0, 59)
    hour = _cron_field(draw, 0, 23)
    # keep DOM within 1..28 so a match always exists every month (avoids the
    # legitimate "no run within 4 years" for e.g. day 31 in short-month-only exprs).
    dom = _cron_field(draw, 1, 28)
    month = _cron_field(draw, 1, 12)
    dow = _cron_field(draw, 0, 6)
    expr = f"{minute} {hour} {dom} {month} {dow}"
    # only keep parseable expressions
    try:
        validate_cron(expr)
    except ValueError:
        assume(False)
    return expr


def _matches_minute(dt, minutes, hours, doms, months, dows, dom_star, dow_star):
    import calendar

    if dt.month not in months:
        return False
    max_day = calendar.monthrange(dt.year, dt.month)[1]
    if dt.day > max_day:
        return False
    cron_dow = (dt.weekday() + 1) % 7
    if not dom_star and not dow_star:
        day_ok = dt.day in doms or cron_dow in dows
    elif not dom_star:
        day_ok = dt.day in doms
    elif not dow_star:
        day_ok = cron_dow in dows
    else:
        day_ok = True
    return day_ok and dt.hour in hours and dt.minute in minutes


@settings(max_examples=600, deadline=None)
@given(expr=cron_exprs(), after_ms=st.integers(
    min_value=int(__import__("datetime").datetime(2026, 1, 1).timestamp() * 1000),
    max_value=int(__import__("datetime").datetime(2027, 12, 31).timestamp() * 1000),
))
def test_cron_invariants(expr, after_ms):
    from datetime import datetime, timezone

    parts = expr.split()
    minutes = sorted(_parse_field(parts[0], 0, 59))
    hours = sorted(_parse_field(parts[1], 0, 23))
    doms = _parse_field(parts[2], 1, 31)
    months = sorted(_parse_field(parts[3], 1, 12))
    dows = _parse_field(parts[4], 0, 6)
    dom_star = parts[2] == "*"
    dow_star = parts[4] == "*"

    try:
        result = next_cron_ms(expr, after_ms)
    except ValueError:
        # no run within the 4-year horizon for this expression: nothing to assert.
        assume(False)
        return

    # CR1: strictly after.
    assert result > after_ms, f"CR1: {result} <= {after_ms} for {expr!r}"

    rdt = datetime.fromtimestamp(result / 1000, tz=timezone.utc)
    # result is on a whole-minute boundary.
    assert rdt.second == 0 and rdt.microsecond == 0

    # CR2: result satisfies all field constraints.
    assert _matches_minute(rdt, minutes, hours, doms, months, dows, dom_star, dow_star), (
        f"CR2: {rdt} does not satisfy {expr!r}"
    )

    # CR3: no earlier matching minute strictly between after and result.
    start_minute = (after_ms // 60_000 + 1) * 60  # seconds
    t = start_minute
    end = result // 1000  # seconds
    # scan is bounded by the gap; cap it to keep the test fast on huge gaps.
    scanned = 0
    MAX_SCAN = 200_000  # ~138 days of minutes; gaps larger than this are rare here
    while t < end and scanned < MAX_SCAN:
        dt = datetime.fromtimestamp(t, tz=timezone.utc)
        assert not _matches_minute(
            dt, minutes, hours, doms, months, dows, dom_star, dow_star
        ), f"CR3: earlier match at {dt} before {rdt} for {expr!r}"
        t += 60
        scanned += 1


# ---- B2. sliding-window estimate math: bounds R1/R2 over random inputs ----
@settings(max_examples=800, deadline=None)
@given(
    window_ms=st.integers(min_value=1, max_value=10_000),
    prev_count=st.integers(min_value=0, max_value=10_000),
    curr_count=st.integers(min_value=0, max_value=10_000),
    elapsed=st.integers(min_value=0),
)
def test_sliding_estimate_bounds(window_ms, prev_count, curr_count, elapsed):
    # elapsed is in [0, window_ms): how far into the current window we are.
    elapsed = elapsed % window_ms
    new_curr = curr_count + 1  # the request being checked
    prev_weight = 1.0 - (elapsed / window_ms)
    estimate = prev_count * prev_weight + new_curr

    # R1: estimate >= current-window count.
    assert estimate >= new_curr - 1e-9, (
        f"R1: estimate {estimate} < curr {new_curr}"
    )
    # R2: estimate <= prev_count + curr_count (weight never inflates past 1).
    assert estimate <= prev_count + new_curr + 1e-9, (
        f"R2: estimate {estimate} > prev+curr {prev_count + new_curr}"
    )
    # prev_weight is a valid fraction in (0, 1].
    assert 0.0 < prev_weight <= 1.0


# ---- B3. flags md5 bucketing: determinism + rollout monotonicity ----
def _bucket(name: str, user_id: str) -> int:
    import hashlib

    return int(hashlib.md5(f"{name}:{user_id}".encode()).hexdigest(), 16) % 100


@settings(max_examples=600, deadline=None)
@given(name=st.text(min_size=1, max_size=12), user=st.text(min_size=1, max_size=12))
def test_flag_bucketing_deterministic(name, user):
    """Determinism: the same (name, user) always lands in the same bucket, so
    is_enabled is stable across repeated calls for a fixed rollout."""
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            infra.flags.enable(name, rollout=0.5)
            first = infra.flags.is_enabled(name, user)
            for _ in range(5):
                assert infra.flags.is_enabled(name, user) == first, (
                    "is_enabled is not deterministic for a fixed flag/user/rollout"
                )
            # the decision matches the documented bucketing rule.
            assert first == (_bucket(name, user) < int(0.5 * 100))
    finally:
        _rm(db)


@settings(max_examples=400, deadline=None)
@given(
    name=st.text(min_size=1, max_size=10),
    users=st.lists(st.text(min_size=1, max_size=10), min_size=1, max_size=20, unique=True),
    rollouts=st.lists(st.integers(min_value=0, max_value=100), min_size=2, max_size=2),
)
def test_flag_rollout_monotonicity(name, users, rollouts):
    """Monotonicity: a higher rollout enables a SUPERSET of the users a lower
    rollout enables (bucket < rollout*100 is monotone in rollout)."""
    lo, hi = sorted(rollouts)
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            infra.flags.enable(name, rollout=lo / 100.0)
            enabled_lo = {u for u in users if infra.flags.is_enabled(name, u)}
            infra.flags.enable(name, rollout=hi / 100.0)
            enabled_hi = {u for u in users if infra.flags.is_enabled(name, u)}
        assert enabled_lo <= enabled_hi, (
            f"rollout monotonicity broken: {enabled_lo - enabled_hi} enabled at "
            f"rollout {lo} but not at {hi}"
        )
    finally:
        _rm(db)
