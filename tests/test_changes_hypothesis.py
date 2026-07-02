# FROZEN
"""Differential + stateful property tests for ``infra.changes`` (CDC feed).

Core correctness proof (spec docs/specs/changes_domain.md rigor item 2):

  * DIFFERENTIAL: drive a random sequence of kv/docs ops with durable capture ON;
    the durable change feed read in seq order EXACTLY equals the operation history
    (op / domain / collection / key / new-value); seq is strictly monotone +1 and
    gap-free; a paged cursor consumer sees every change exactly once, in order.
  * STATEFUL: a live subscriber's received list (after draining) is an in-order
    subsequence matching the recorded ops.

If the feed ever disagrees with the op history, that is a REAL bug in the
implementation, not the test.
"""
from __future__ import annotations

import queue
import shutil
import time
from pathlib import Path
from uuid import uuid4

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
)

from pyInfra import Infra


# --------------------------------------------------------------------------- #
# scratch DB helpers (kept inside the project tree, mirroring the existing
# Hypothesis idiom in tests/test_hypothesis_stateful.py).
# --------------------------------------------------------------------------- #
_SCRATCH_ROOT = Path(".testdata") / "hypothesis_changes"


def _fresh_db() -> Path:
    _SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    folder = _SCRATCH_ROOT / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "db"


def _rm(db_path: Path) -> None:
    shutil.rmtree(db_path.parent, ignore_errors=True)


_STATEFUL_SETTINGS = settings(
    max_examples=200,
    stateful_step_count=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# =========================================================================== #
# A. DIFFERENTIAL: durable feed EXACTLY equals the op history (the core proof)
# =========================================================================== #
class DurableFeedMachine(RuleBasedStateMachine):
    """Drive random kv/docs writes with durable capture on; maintain a Python
    "expected history" of (op, domain, collection, key, new_value) in commit order.

    After draining (flush), the durable cursor read in seq order MUST equal the
    expected history exactly, seq must be +1 gap-free, and a paged consumer must
    see each change exactly once in order.
    """

    NS = ["ns1", "ns2"]
    KV_KEYS = ["a", "b", "c"]
    COLL = ["c1", "c2"]

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db), capture_changes=True)
        # expected commit-ordered history of changes
        self.history: list[tuple] = []
        # track which docs currently exist per collection (for valid update/delete)
        self.docs: dict[tuple[str, str], dict] = {}
        self._doc_counter = 0

    # ---- kv ops ----
    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS), value=st.integers(-100, 100))
    def kv_set(self, ns, key, value):
        self.infra.kv.set(ns, key, value)
        self.history.append(("set", "kv", ns, key, value))

    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS), value=st.text(max_size=6))
    def kv_set_text(self, ns, key, value):
        self.infra.kv.set(ns, key, value)
        self.history.append(("set", "kv", ns, key, value))

    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS), value=st.integers(-50, 50))
    def kv_set_strict(self, ns, key, value):
        self.infra.kv.set(ns, key, value, durability="strict")
        self.history.append(("set", "kv", ns, key, value))

    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS))
    def kv_delete(self, ns, key):
        # kv.delete always issues a delete op (whether or not the key existed).
        self.infra.kv.delete(ns, key)
        self.history.append(("delete", "kv", ns, key, None))

    # ---- docs ops ----
    @rule(coll=st.sampled_from(COLL), n=st.integers(0, 100))
    def docs_insert(self, coll, n):
        self._doc_counter += 1
        doc_id = f"d{self._doc_counter}"
        body = {"_id": doc_id, "n": n}
        self.infra.docs.insert(coll, body)
        self.docs[(coll, doc_id)] = dict(body)
        self.history.append(("insert", "docs", coll, doc_id, dict(body)))

    @rule(n=st.integers(0, 100), data=st.data())
    def docs_update(self, n, data):
        if not self.docs:
            return
        (coll, doc_id) = data.draw(st.sampled_from(sorted(self.docs.keys())))
        modified = self.infra.docs.update_one(coll, {"_id": doc_id}, {"$set": {"n": n}})
        assert modified == 1
        self.docs[(coll, doc_id)]["n"] = n
        new_value = dict(self.docs[(coll, doc_id)])
        self.history.append(("update", "docs", coll, doc_id, new_value))

    @rule(n=st.integers(0, 100), data=st.data())
    def docs_replace(self, n, data):
        if not self.docs:
            return
        (coll, doc_id) = data.draw(st.sampled_from(sorted(self.docs.keys())))
        new_body = {"n": n, "replaced": True}
        ok = self.infra.docs.replace(coll, doc_id, new_body)
        assert ok is True
        stored = {"n": n, "replaced": True, "_id": doc_id}
        self.docs[(coll, doc_id)] = stored
        self.history.append(("replace", "docs", coll, doc_id, dict(stored)))

    @rule(data=st.data())
    def docs_delete(self, data):
        if not self.docs:
            return
        (coll, doc_id) = data.draw(st.sampled_from(sorted(self.docs.keys())))
        n = self.infra.docs.delete_one(coll, {"_id": doc_id})
        assert n == 1
        del self.docs[(coll, doc_id)]
        self.history.append(("delete", "docs", coll, doc_id, None))

    @rule()
    def flush(self):
        self.infra.flush()

    # ---- the differential invariant ----
    @invariant()
    def durable_feed_matches_history(self):
        # Flush so every recorded change is on disk; then the cursor must reproduce
        # the exact commit-ordered history.
        self.infra.flush()
        rows = self.infra.changes.read(after_seq=0, limit=1_000_000)

        # 1) seq strictly +1 gap-free starting at 1.
        seqs = [c.seq for c in rows]
        assert seqs == list(range(1, len(rows) + 1)), (
            f"seq not gap-free +1: {seqs[:20]}..."
        )

        # 2) feed length equals number of recorded ops.
        assert len(rows) == len(self.history), (
            f"feed has {len(rows)} changes, history has {len(self.history)}"
        )

        # 3) feed content equals history exactly, in order.
        for i, (change, expected) in enumerate(zip(rows, self.history)):
            op, domain, collection, key, value = expected
            actual = (change.op, change.domain, change.collection, change.key, change.value)
            assert actual == (op, domain, collection, key, value), (
                f"feed[{i}] = {actual} != history[{i}] = {expected}"
            )

        # 4) latest_seq tracks the feed.
        assert self.infra.changes.latest_seq() == len(self.history)

    @invariant()
    def paged_consumer_sees_each_change_once(self):
        self.infra.flush()
        seen = []
        cursor = 0
        guard = 0
        while True:
            guard += 1
            assert guard < 100_000, "paging did not terminate"
            page = self.infra.changes.read(after_seq=cursor, limit=7)
            if not page:
                break
            # within a page seq is strictly increasing
            page_seqs = [c.seq for c in page]
            assert page_seqs == sorted(set(page_seqs)), f"page not strictly sorted: {page_seqs}"
            assert all(s > cursor for s in page_seqs), "page returned already-seen seq"
            seen.extend(page_seqs)
            cursor = page[-1].seq
        assert seen == list(range(1, len(self.history) + 1)), (
            "paged consumer did not see each change exactly once in order"
        )

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


DurableFeedMachine.TestCase.settings = _STATEFUL_SETTINGS
TestDurableFeedMachine = DurableFeedMachine.TestCase


# =========================================================================== #
# B. STATEFUL LIVE: a subscriber's received list is an in-order subsequence of ops
# =========================================================================== #
class LiveSubscriberMachine(RuleBasedStateMachine):
    """Drive random kv/docs writes with a live subscriber; the subscriber's drained
    list must be an in-order subsequence (under its filter) of the full op history.

    The subscriber filters to a fixed namespace so we also exercise filtering: it
    must receive EXACTLY the matching ops, in commit order (the feed is totally
    ordered, so the matching subsequence is deterministic).
    """

    NS = ["alpha", "beta"]
    KV_KEYS = ["x", "y", "z"]
    WATCH_NS = "alpha"

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        self._received: queue.Queue = queue.Queue()
        self.infra.changes.subscribe(
            lambda c: self._received.put(c), domains=("kv",), namespace=self.WATCH_NS
        )
        # full op history; the expected delivered subsequence is the ops on WATCH_NS
        self.expected: list[tuple] = []
        # stable, ordered accumulation of everything delivered so far
        self._delivered: list = []

    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS), value=st.integers(-20, 20))
    def kv_set(self, ns, key, value):
        self.infra.kv.set(ns, key, value)
        if ns == self.WATCH_NS:
            self.expected.append(("set", key, value))

    @rule(ns=st.sampled_from(NS), key=st.sampled_from(KV_KEYS))
    def kv_delete(self, ns, key):
        self.infra.kv.delete(ns, key)
        if ns == self.WATCH_NS:
            self.expected.append(("delete", key, None))

    @rule(coll=st.sampled_from(["c1"]), n=st.integers(0, 10))
    def docs_insert(self, coll, n):
        # docs ops must NOT be delivered to this kv-only subscriber.
        self.infra.docs.insert(coll, {"n": n})

    @invariant()
    def delivered_is_ordered_matching_subsequence(self):
        # Accumulate newly delivered changes into a stable, ordered list. The feed
        # is at-most-once and never reorders, so once every expected op has been
        # delivered, the accumulated list must equal the expected subsequence
        # exactly, in commit order. We poll (with a timeout) until the delivered
        # count catches up to the expected count -- delivery is async.
        deadline = time.monotonic() + 3.0
        self._delivered.extend(self._drain_available())
        while len(self._delivered) < len(self.expected) and time.monotonic() < deadline:
            try:
                self._delivered.append(self._received.get(timeout=0.05))
            except queue.Empty:
                pass
            self._delivered.extend(self._drain_available())

        assert len(self._delivered) == len(self.expected), (
            f"delivered {len(self._delivered)} but expected {len(self.expected)} "
            f"matching ops"
        )
        for i, (change, exp) in enumerate(zip(self._delivered, self.expected)):
            op, key, value = exp
            assert change.domain == "kv" and change.collection == self.WATCH_NS, (
                f"received off-filter change: {change}"
            )
            assert (change.op, change.key, change.value) == (op, key, value), (
                f"delivered[{i}] = {(change.op, change.key, change.value)} != {exp}"
            )
        # seq is strictly increasing in delivery order (the feed never reorders).
        seqs = [c.seq for c in self._delivered]
        assert seqs == sorted(seqs), f"live delivery reordered seqs: {seqs}"

    def _drain_available(self):
        while True:
            try:
                yield self._received.get_nowait()
            except queue.Empty:
                return

    def teardown(self):
        try:
            self.infra.close()
        finally:
            _rm(self._db)


LiveSubscriberMachine.TestCase.settings = settings(
    max_examples=100,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestLiveSubscriberMachine = LiveSubscriberMachine.TestCase
