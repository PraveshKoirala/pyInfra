# FROZEN
"""Unit matrix for ``infra.changes`` (Change Data Capture / live change feed).

Covers spec docs/specs/changes_domain.md rigor item 1:

  * live subscribe receives kv/docs ops (async — poll with timeout, no sleeps);
  * filtering by domain / namespace / prefix;
  * unsubscribe;
  * delete events;
  * value size-cap omission;
  * a SLOW or RAISING callback does NOT block writers or drop other subscribers;
  * durable read cursor returns gap-free ordered changes after a seq; latest_seq;
  * durable survives close/reopen (seq resumes; replay works);
  * inactive path: no rows written, no delivery thread spun up.

The async delivery tests are robust: every received Change is pushed onto a
``queue.Queue`` and consumers poll with a timeout (never a bare sleep that could
flake).
"""
from __future__ import annotations

import queue
import threading
import time

import pytest

from pyInfra import Infra
from pyInfra.domains.changes.api import CHANGE_VALUE_MAX_BYTES


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _collector():
    """Return (callback, get_one) where get_one polls with a timeout."""
    q: queue.Queue = queue.Queue()

    def callback(change):
        q.put(change)

    def get_one(timeout=3.0):
        return q.get(timeout=timeout)

    return callback, get_one, q


def _drain(q, expected, timeout=3.0):
    """Collect ``expected`` items from a queue, each within ``timeout``."""
    out = []
    for _ in range(expected):
        out.append(q.get(timeout=timeout))
    return out


# --------------------------------------------------------------------------- #
# live delivery
# --------------------------------------------------------------------------- #
def test_live_subscribe_receives_kv_set_and_delete(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        infra.kv.set("ns", "a", 1)
        infra.kv.delete("ns", "a")
        got = _drain(q, 2)
        assert [(c.op, c.domain, c.collection, c.key, c.value) for c in got] == [
            ("set", "kv", "ns", "a", 1),
            ("delete", "kv", "ns", "a", None),
        ]
        assert [c.seq for c in got] == [1, 2]


def test_live_subscribe_receives_docs_ops(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        infra.docs.insert("coll", {"_id": "x", "n": 5})
        infra.docs.update_one("coll", {"_id": "x"}, {"$set": {"n": 6}})
        infra.docs.replace("coll", "x", {"n": 7})
        infra.docs.delete_one("coll", {"_id": "x"})
        got = _drain(q, 4)
        assert [c.op for c in got] == ["insert", "update", "replace", "delete"]
        assert [c.domain for c in got] == ["docs"] * 4
        assert [c.key for c in got] == ["x"] * 4
        assert got[0].value == {"_id": "x", "n": 5}
        assert got[1].value == {"_id": "x", "n": 6}
        assert got[2].value == {"_id": "x", "n": 7}
        assert got[3].value is None
        assert [c.seq for c in got] == [1, 2, 3, 4]


def test_strict_kv_emits(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        infra.kv.set("ns", "s", 1, durability="strict")
        infra.kv.delete("ns", "s", durability="strict")
        got = _drain(q, 2)
        assert [(c.op, c.value) for c in got] == [("set", 1), ("delete", None)]


def test_strict_transaction_emits_after_commit(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        with infra.strict():
            infra.kv.set("ns", "a", 1)
            infra.kv.set("ns", "b", 2)
        got = _drain(q, 2)
        assert [(c.op, c.key, c.value) for c in got] == [
            ("set", "a", 1),
            ("set", "b", 2),
        ]


def test_strict_transaction_rollback_emits_nothing(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        with pytest.raises(RuntimeError):
            with infra.strict():
                infra.kv.set("ns", "a", 1)
                raise RuntimeError("rollback")
        # nothing should have been delivered; give the thread a brief poll window.
        with pytest.raises(queue.Empty):
            q.get(timeout=0.3)
        assert infra.changes.latest_seq() == 0


def test_insert_many_emits_one_per_id(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        ids = infra.docs.insert_many("coll", [{"_id": "a"}, {"_id": "b"}, {"_id": "c"}])
        got = _drain(q, 3)
        assert [c.op for c in got] == ["insert"] * 3
        assert [c.key for c in got] == ids == ["a", "b", "c"]


def test_update_many_emits_one_per_affected_id(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.docs.insert_many("coll", [{"_id": "a", "grp": 1}, {"_id": "b", "grp": 1},
                                         {"_id": "c", "grp": 2}])
        infra.changes.subscribe(cb)
        n = infra.docs.update_many("coll", {"grp": 1}, {"$set": {"flag": True}})
        assert n == 2
        got = _drain(q, 2)
        assert [c.op for c in got] == ["update", "update"]
        assert {c.key for c in got} == {"a", "b"}


def test_delete_many_emits_one_per_affected_id(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.docs.insert_many("coll", [{"_id": "a", "grp": 1}, {"_id": "b", "grp": 1},
                                         {"_id": "c", "grp": 2}])
        infra.changes.subscribe(cb)
        n = infra.docs.delete_many("coll", {"grp": 1})
        assert n == 2
        got = _drain(q, 2)
        assert [c.op for c in got] == ["delete", "delete"]
        assert {c.key for c in got} == {"a", "b"}
        assert all(c.value is None for c in got)


# --------------------------------------------------------------------------- #
# filtering
# --------------------------------------------------------------------------- #
def test_filter_by_domain(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb, domains=("docs",))
        infra.kv.set("ns", "a", 1)            # filtered out
        infra.docs.insert("coll", {"_id": "x"})  # delivered
        got = q.get(timeout=3.0)
        assert got.domain == "docs" and got.key == "x"
        with pytest.raises(queue.Empty):
            q.get(timeout=0.3)


def test_filter_by_namespace(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb, namespace="wanted")
        infra.kv.set("other", "a", 1)   # filtered
        infra.kv.set("wanted", "b", 2)  # delivered
        got = q.get(timeout=3.0)
        assert got.collection == "wanted" and got.key == "b"
        with pytest.raises(queue.Empty):
            q.get(timeout=0.3)


def test_filter_by_prefix(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb, prefix="user:")
        infra.kv.set("ns", "session:1", 1)  # filtered
        infra.kv.set("ns", "user:42", 2)    # delivered
        got = q.get(timeout=3.0)
        assert got.key == "user:42"
        with pytest.raises(queue.Empty):
            q.get(timeout=0.3)


# --------------------------------------------------------------------------- #
# unsubscribe
# --------------------------------------------------------------------------- #
def test_unsubscribe_stops_delivery(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        sid = infra.changes.subscribe(cb)
        infra.kv.set("ns", "a", 1)
        assert q.get(timeout=3.0).key == "a"
        assert infra.changes.unsubscribe(sid) is True
        assert infra.changes.unsubscribe(sid) is False  # idempotent
        # After unsubscribe the only subscriber is gone -> feed inactive.
        assert infra.changes.active is False
        infra.kv.set("ns", "b", 2)  # not active -> not even recorded
        with pytest.raises(queue.Empty):
            q.get(timeout=0.3)


# --------------------------------------------------------------------------- #
# value size cap
# --------------------------------------------------------------------------- #
def test_value_size_cap_omits_value(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        big = "x" * (CHANGE_VALUE_MAX_BYTES + 50)
        infra.kv.set("ns", "big", big)
        c = q.get(timeout=3.0)
        assert c.value_omitted is True
        assert c.value is None


def test_value_under_cap_kept(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        small = "y" * 100
        infra.kv.set("ns", "small", small)
        c = q.get(timeout=3.0)
        assert c.value_omitted is False
        assert c.value == small


# --------------------------------------------------------------------------- #
# robustness: slow / raising callbacks
# --------------------------------------------------------------------------- #
def test_slow_callback_does_not_block_writer(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        release = threading.Event()

        def slow(_change):
            release.wait(timeout=5.0)

        infra.changes.subscribe(slow)
        start = time.monotonic()
        for i in range(5):
            infra.kv.set("ns", f"k{i}", i)
        elapsed = time.monotonic() - start
        # The writer must NOT have waited on the blocked delivery thread.
        assert elapsed < 1.0, f"writer blocked by slow callback ({elapsed:.3f}s)"
        release.set()


def test_raising_callback_does_not_drop_other_subscribers(tmp_path):
    errors: list = []
    with Infra(str(tmp_path / "c.db"), on_error=lambda src, exc: errors.append((src, exc))) as infra:
        def raising(_change):
            raise RuntimeError("boom")

        cb, _get, q = _collector()
        infra.changes.subscribe(raising)
        infra.changes.subscribe(cb)
        infra.kv.set("ns", "a", 1)
        infra.kv.set("ns", "b", 2)
        got = _drain(q, 2)
        assert {c.key for c in got} == {"a", "b"}
        # The raising callback's error was isolated and routed to on_error.
        # (poll briefly for the async error report)
        deadline = time.monotonic() + 3.0
        while not errors and time.monotonic() < deadline:
            time.sleep(0.01)
        assert errors and errors[0][0] == "changes"
        assert isinstance(errors[0][1], RuntimeError)


def test_slow_callback_does_not_starve_fast_subscriber(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        # NOTE: a single delivery thread processes subscribers per-change; a slow
        # callback delays delivery but does not DROP changes for the fast one. We
        # verify the fast subscriber eventually receives every change.
        release = threading.Event()

        def slow(_change):
            release.wait(timeout=5.0)

        cb, _get, q = _collector()
        infra.changes.subscribe(cb)   # fast first
        infra.changes.subscribe(slow)  # slow second
        for i in range(3):
            infra.kv.set("ns", f"k{i}", i)
        got = _drain(q, 3, timeout=3.0)
        assert [c.key for c in got] == ["k0", "k1", "k2"]
        release.set()


# --------------------------------------------------------------------------- #
# durable cursor
# --------------------------------------------------------------------------- #
def test_durable_read_gap_free_ordered(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        for i in range(10):
            infra.kv.set("ns", f"k{i}", i)
        infra.flush()
        rows = infra.changes.read(after_seq=0, limit=100)
        assert [c.seq for c in rows] == list(range(1, 11))
        assert [c.value for c in rows] == list(range(10))


def test_durable_read_after_seq(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        for i in range(5):
            infra.kv.set("ns", f"k{i}", i)
        infra.flush()
        rows = infra.changes.read(after_seq=2)
        assert [c.seq for c in rows] == [3, 4, 5]


def test_durable_read_paged_each_change_once(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        for i in range(25):
            infra.kv.set("ns", f"k{i}", i)
        infra.flush()
        seen = []
        cursor = 0
        while True:
            page = infra.changes.read(after_seq=cursor, limit=10)
            if not page:
                break
            seen.extend(c.seq for c in page)
            cursor = page[-1].seq
        assert seen == list(range(1, 26))  # each exactly once, in order


def test_durable_read_filters(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        infra.kv.set("alpha", "user:1", 1)
        infra.kv.set("beta", "user:2", 2)
        infra.docs.insert("coll", {"_id": "user:3"})
        infra.flush()
        by_domain = infra.changes.read(domains=("docs",))
        assert [c.key for c in by_domain] == ["user:3"]
        by_ns = infra.changes.read(namespace="alpha")
        assert [c.key for c in by_ns] == ["user:1"]
        by_prefix = infra.changes.read(prefix="user:")
        assert {c.key for c in by_prefix} == {"user:1", "user:2", "user:3"}


def test_latest_seq(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        assert infra.changes.latest_seq() == 0
        infra.kv.set("ns", "a", 1)
        infra.kv.set("ns", "b", 2)
        assert infra.changes.latest_seq() == 2


def test_dirty_count_and_flush(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        infra.kv.set("ns", "a", 1)
        infra.kv.set("ns", "b", 2)
        assert infra.changes.dirty_count() == 2
        # unflushed changes are not yet readable from the cursor
        assert infra.changes.read(after_seq=0) == []
        written = infra.changes.flush()
        assert written == 2
        assert infra.changes.dirty_count() == 0
        assert len(infra.changes.read(after_seq=0)) == 2


def test_durable_value_omitted_persisted(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        big = "z" * (CHANGE_VALUE_MAX_BYTES + 10)
        infra.kv.set("ns", "big", big)
        infra.flush()
        rows = infra.changes.read(after_seq=0)
        assert len(rows) == 1
        assert rows[0].value_omitted is True
        assert rows[0].value is None


def test_prune(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        for i in range(10):
            infra.kv.set("ns", f"k{i}", i)
        infra.flush()
        removed = infra.changes.prune(before_seq=6)
        assert removed == 5  # seq 1..5
        rows = infra.changes.read(after_seq=0)
        assert [c.seq for c in rows] == [6, 7, 8, 9, 10]


# --------------------------------------------------------------------------- #
# durable survives close / reopen
# --------------------------------------------------------------------------- #
def test_durable_survives_close_reopen_with_seq_resume_and_replay(tmp_path):
    db = str(tmp_path / "c.db")
    with Infra(db, capture_changes=True) as infra:
        infra.kv.set("ns", "a", 1)
        infra.kv.set("ns", "b", 2)
        infra.flush()
        last = infra.changes.latest_seq()
        assert last == 2

    # reopen: seq resumes past the persisted max; old changes are replayable.
    with Infra(db, capture_changes=True) as infra:
        assert infra.changes.latest_seq() == last  # resumed, not reset to 0
        replay = infra.changes.read(after_seq=0)
        assert [(c.seq, c.key, c.value) for c in replay] == [
            (1, "a", 1),
            (2, "b", 2),
        ]
        infra.kv.set("ns", "c", 3)
        infra.flush()
        assert infra.changes.latest_seq() == 3  # strictly continues
        rows = infra.changes.read(after_seq=0)
        assert [c.seq for c in rows] == [1, 2, 3]  # gap-free across the restart


def test_live_only_resets_seq_on_restart(tmp_path):
    """Without durable capture, the seq counter is in-memory only and resets to 0
    on restart (documented honest limit)."""
    db = str(tmp_path / "c.db")
    with Infra(db) as infra:
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        infra.kv.set("ns", "a", 1)
        q.get(timeout=3.0)
        assert infra.changes.latest_seq() == 1
    with Infra(db) as infra:
        # nothing persisted -> fresh counter
        assert infra.changes.latest_seq() == 0


# --------------------------------------------------------------------------- #
# inactive / zero-overhead path
# --------------------------------------------------------------------------- #
def test_inactive_writes_nothing_and_no_thread(tmp_path):
    with Infra(str(tmp_path / "c.db")) as infra:
        assert infra.changes.active is False
        # no subscribers, durable off
        infra.kv.set("ns", "a", 1)
        infra.kv.delete("ns", "a")
        infra.docs.insert("coll", {"_id": "x"})
        # seq never advanced, no delivery thread spun up, no durable rows
        assert infra.changes.latest_seq() == 0
        assert infra.changes._thread is None
        assert infra.changes.dirty_count() == 0
        rows = infra._store.execute("SELECT COUNT(*) AS n FROM change_log").fetchone()
        assert rows["n"] == 0


def test_inactive_then_active_only_captures_after_activation(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=False) as infra:
        infra.kv.set("ns", "before", 1)  # inactive -> not recorded
        assert infra.changes.latest_seq() == 0
        cb, _get, q = _collector()
        infra.changes.subscribe(cb)
        infra.kv.set("ns", "after", 2)   # active -> recorded as seq 1
        c = q.get(timeout=3.0)
        assert c.key == "after" and c.seq == 1


def test_infra_flush_all_includes_changes(tmp_path):
    with Infra(str(tmp_path / "c.db"), capture_changes=True) as infra:
        infra.kv.set("ns", "a", 1)
        assert infra.changes.dirty_count() == 1
        infra.flush("all")
        assert infra.changes.dirty_count() == 0
        assert len(infra.changes.read(after_seq=0)) == 1
