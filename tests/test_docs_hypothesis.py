# FROZEN
"""Property-based correctness proofs for the ``infra.docs`` query engine.

Three pillars (spec docs_domain.md §rigor items 2 & 3):

  (a) DIFFERENTIAL — the primary correctness proof. Generate random document sets
      and random filters over the supported operators, then assert ``find()``
      returns EXACTLY the id set a brute-force pure-Python reference matcher
      returns over the same documents. Z3 is the wrong tool for a JSON matcher;
      differential testing is the right one. High max_examples.

  (b) INDEX / SCAN EQUIVALENCE — for random data + filters, the result set is
      identical with vs without a created index on the queried field. Indexes
      change speed, never results.

  (c) STATEFUL — an insert/update/delete/get machine driven against a dict model,
      including a durable close+reopen check.

Faithfulness note: to keep the reference matcher a sound oracle we generate each
field's values from a SINGLE type per field (ints xor short identifier strings).
This avoids SQLite's cross-type ordering (NULL < number < text) which is a
documented caveat of the dialect, not a bug — mixing types in one comparison is
out of scope for the oracle, exactly as the spec warns.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from uuid import uuid4

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from pyInfra import Infra


# --------------------------------------------------------------------------- #
# scratch DB helpers (project-local; mirrors test_hypothesis_stateful.py)
# --------------------------------------------------------------------------- #
_SCRATCH_ROOT = Path(".testdata") / "hypothesis_docs"


def _fresh_db() -> Path:
    _SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    folder = _SCRATCH_ROOT / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "db"


def _rm(db_path: Path) -> None:
    shutil.rmtree(db_path.parent, ignore_errors=True)


# --------------------------------------------------------------------------- #
# document + filter strategies
#
# Fields and their value types are FIXED so the oracle never has to reason about
# cross-type SQLite ordering:
#   * age, score      -> ints
#   * name, city      -> short identifier strings
#   * active          -> bool
# A document includes each field only sometimes (so $exists has teeth) and
# 'addr.city' exercises a nested dot path.
# --------------------------------------------------------------------------- #
_INT_FIELDS = ["age", "score"]
_STR_FIELDS = ["name", "city"]
_NAMES = ["ann", "bob", "cara", "dan", "eve"]
_CITIES = ["nyc", "la", "sf"]

_ints = st.integers(min_value=-5, max_value=5)
_names = st.sampled_from(_NAMES)
_cities = st.sampled_from(_CITIES)


@st.composite
def documents(draw):
    doc: dict = {}
    if draw(st.booleans()):
        doc["age"] = draw(_ints)
    if draw(st.booleans()):
        doc["score"] = draw(_ints)
    if draw(st.booleans()):
        doc["name"] = draw(_names)
    if draw(st.booleans()):
        doc["active"] = draw(st.booleans())
    if draw(st.booleans()):
        doc["addr"] = {"city": draw(_cities)}
    return doc


def _value_strategy_for(field):
    if field in ("age", "score"):
        return _ints
    if field == "name":
        return _names
    if field == "addr.city":
        return _cities
    if field == "active":
        return st.booleans()
    raise AssertionError(field)


_FILTERABLE_FIELDS = ["age", "score", "name", "addr.city", "active"]


@st.composite
def field_condition(draw, field):
    vals = _value_strategy_for(field)
    op = draw(st.sampled_from(
        ["scalar", "$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists"]
    ))
    if op == "scalar":
        return draw(vals)
    if op == "$exists":
        return {"$exists": draw(st.booleans())}
    if op in ("$in", "$nin"):
        return {op: draw(st.lists(vals, min_size=0, max_size=4))}
    return {op: draw(vals)}


@st.composite
def filters(draw):
    fields = draw(st.lists(st.sampled_from(_FILTERABLE_FIELDS), min_size=0, max_size=3, unique=True))
    return {f: draw(field_condition(f)) for f in fields}


# --------------------------------------------------------------------------- #
# pure-Python reference matcher (the oracle)
# --------------------------------------------------------------------------- #
_MISSING = object()


def _extract(doc: dict, dotpath: str):
    """Return the value at a dot path, or ``_MISSING`` if any segment is absent.

    A stored JSON ``null`` would read back as SQL NULL (== absent for matching);
    our generators never produce null leaves, so present-but-None does not arise.
    """
    node = doc
    for part in dotpath.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _cmp_ok(left, op, right) -> bool:
    # SQL comparison operators yield FALSE when the extracted value is NULL/absent.
    if left is _MISSING:
        return False
    try:
        if op == "$eq":
            return left == right
        if op == "$ne":
            return left != right
        if op == "$gt":
            return left > right
        if op == "$gte":
            return left >= right
        if op == "$lt":
            return left < right
        if op == "$lte":
            return left <= right
    except TypeError:
        return False
    raise AssertionError(op)


def _matches(doc: dict, filter: dict) -> bool:
    for field, condition in filter.items():
        value = _extract(doc, field)
        if isinstance(condition, dict) and any(k.startswith("$") for k in condition):
            for op, operand in condition.items():
                if op == "$exists":
                    present = value is not _MISSING
                    if present != bool(operand):
                        return False
                elif op == "$in":
                    if value is _MISSING or value not in operand:
                        return False
                elif op == "$nin":
                    # absent value: SQL `NOT IN` over a NULL yields NULL -> excluded.
                    if value is _MISSING or value in operand:
                        return False
                else:
                    if not _cmp_ok(value, op, operand):
                        return False
        else:
            # scalar equality
            if value is _MISSING or value != condition:
                return False
    return True


# --------------------------------------------------------------------------- #
# (a) DIFFERENTIAL: find() == brute-force reference matcher
# --------------------------------------------------------------------------- #
@settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(docs=st.lists(documents(), min_size=0, max_size=12), filt=filters())
def test_find_equals_reference_matcher(docs, filt):
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            ids = infra.docs.insert_many("c", [dict(d) for d in docs])
            stored = [dict(d, _id=i) for d, i in zip(docs, ids)]
            expected = {s["_id"] for s in stored if _matches(s, filt)}
            got = {d["_id"] for d in infra.docs.find("c", filt)}
            assert got == expected, (
                f"differential mismatch\nfilter={filt}\ndocs={stored}\n"
                f"library={got}\noracle={expected}\nmissing={expected - got}\n"
                f"extra={got - expected}"
            )
    finally:
        _rm(db)


# --------------------------------------------------------------------------- #
# (b) INDEX / SCAN EQUIVALENCE: same query, indexed vs not, identical results
# --------------------------------------------------------------------------- #
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    docs=st.lists(documents(), min_size=0, max_size=12),
    filt=filters(),
    index_field=st.sampled_from(_FILTERABLE_FIELDS),
)
def test_index_scan_equivalence(docs, filt, index_field):
    db_a, db_b = _fresh_db(), _fresh_db()
    try:
        with Infra(str(db_a)) as scan, Infra(str(db_b)) as idx:
            payload = [dict(d) for d in docs]
            scan.docs.insert_many("c", [dict(d) for d in payload])
            idx.docs.insert_many("c", [dict(d) for d in payload])
            # create a NON-unique index on one field; results must not change.
            idx.docs.create_index("c", index_field)
            scan_res = sorted(d["_id"] for d in scan.docs.find("c", filt))
            idx_res = sorted(d["_id"] for d in idx.docs.find("c", filt))
            # ids differ between DBs (autogen), so compare on a stable content key:
            scan_bodies = sorted(
                tuple(sorted((k, repr(v)) for k, v in d.items() if k != "_id"))
                for d in scan.docs.find("c", filt)
            )
            idx_bodies = sorted(
                tuple(sorted((k, repr(v)) for k, v in d.items() if k != "_id"))
                for d in idx.docs.find("c", filt)
            )
            assert len(scan_res) == len(idx_res)
            assert scan_bodies == idx_bodies, (
                f"index changed results\nfilter={filt}\nindex_field={index_field}\n"
                f"scan={scan_bodies}\nidx={idx_bodies}"
            )
    finally:
        _rm(db_a)
        _rm(db_b)


# --------------------------------------------------------------------------- #
# (c) STATEFUL machine vs dict model, with durable reopen in teardown
# --------------------------------------------------------------------------- #
class DocsMachine(RuleBasedStateMachine):
    """Drive real ``infra.docs`` (one collection) against a Python-dict model.

    Invariants: every get equals the model; count equals the model size; find on
    a single equality field returns exactly the model's matching ids. Teardown
    closes and reopens the DB and re-checks every doc survived (STRICT durability).
    """

    COLL = "c"

    def __init__(self) -> None:
        super().__init__()
        self._db = _fresh_db()
        self.infra = Infra(str(self._db))
        self.model: dict[str, dict] = {}  # id -> stored body (incl _id)

    ids = Bundle("ids")

    @rule(target=ids, name=st.sampled_from(_NAMES), age=_ints)
    def insert(self, name, age):
        body = {"name": name, "age": age}
        did = self.infra.docs.insert(self.COLL, dict(body))
        self.model[did] = dict(body, _id=did)
        return did

    @rule(did=ids, age=_ints)
    def set_age(self, did, age):
        n = self.infra.docs.update_one(self.COLL, {"_id": did}, {"$set": {"age": age}})
        if did in self.model:
            assert n == 1
            self.model[did]["age"] = age
        else:
            assert n == 0

    @rule(did=ids, amount=st.integers(-5, 5))
    def inc_age(self, did, amount):
        n = self.infra.docs.update_one(self.COLL, {"_id": did}, {"$inc": {"age": amount}})
        if did in self.model:
            assert n == 1
            self.model[did]["age"] = self.model[did]["age"] + amount
        else:
            assert n == 0

    @rule(did=ids)
    def delete(self, did):
        n = self.infra.docs.delete_one(self.COLL, {"_id": did})
        if did in self.model:
            assert n == 1
            del self.model[did]
        else:
            assert n == 0

    @rule(did=ids)
    def get(self, did):
        got = self.infra.docs.get(self.COLL, did)
        assert got == self.model.get(did)

    @invariant()
    def count_matches(self):
        assert self.infra.docs.count(self.COLL) == len(self.model)

    @invariant()
    def find_by_name_matches(self):
        for name in _NAMES:
            expected = {i for i, d in self.model.items() if d.get("name") == name}
            got = {d["_id"] for d in self.infra.docs.find(self.COLL, {"name": name})}
            assert got == expected, f"find name={name}: lib={got} model={expected}"

    def teardown(self):
        try:
            self.infra.close()
            with Infra(str(self._db)) as infra2:
                assert infra2.docs.count(self.COLL) == len(self.model)
                for did, body in self.model.items():
                    assert infra2.docs.get(self.COLL, did) == body, (
                        f"durable reopen lost/changed doc {did}"
                    )
        finally:
            _rm(self._db)


DocsMachine.TestCase.settings = settings(
    max_examples=120,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestDocsMachine = DocsMachine.TestCase
