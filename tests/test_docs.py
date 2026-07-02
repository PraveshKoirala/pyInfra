# FROZEN
"""Unit matrix for the ``infra.docs`` document store (spec docs_domain.md §rigor 1).

Covers: insert/get/_id-autogen/duplicate; insert_many transactional all-or-nothing;
find with every operator incl. nested paths + sort + limit + skip; unsupported
operator -> ValueError; $set/$inc/$unset incl. $inc-on-absent and $inc-on-nonnumeric;
replace; upsert; delete_one/many; create_index/list/drop; unique index rejects dup;
find_sql; drop_collection; STRICT durability (write then reopen DB -> present).
"""
from __future__ import annotations

import sqlite3

import pytest

try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder

from pyInfra import Infra


# --------------------------------------------------------------------------- #
# insert / get / _id resolution / duplicate
# --------------------------------------------------------------------------- #
class TestInsertGet:
    def test_insert_autogen_id(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            doc_id = infra.docs.insert("c", {"name": "ann"})
            assert isinstance(doc_id, str) and len(doc_id) > 0
            got = infra.docs.get("c", doc_id)
            assert got["name"] == "ann"
            assert got["_id"] == doc_id  # _id stored inside the JSON

    def test_insert_explicit_doc_id_arg_wins(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            # explicit doc_id arg beats doc['_id']
            doc_id = infra.docs.insert("c", {"_id": "from_body", "x": 1}, doc_id="from_arg")
            assert doc_id == "from_arg"
            assert infra.docs.get("c", "from_arg")["_id"] == "from_arg"
            assert infra.docs.get("c", "from_body") is None

    def test_insert_uses_body_id_when_no_arg(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            doc_id = infra.docs.insert("c", {"_id": "body_id", "x": 1})
            assert doc_id == "body_id"
            assert infra.docs.get("c", "body_id")["x"] == 1

    def test_get_missing_returns_none(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            assert infra.docs.get("c", "nope") is None

    def test_duplicate_id_raises(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("c", {"x": 1}, doc_id="dup")
            with pytest.raises(ValueError):
                infra.docs.insert("c", {"x": 2}, doc_id="dup")

    def test_same_id_distinct_collections_ok(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("a", {"x": 1}, doc_id="shared")
            infra.docs.insert("b", {"x": 2}, doc_id="shared")  # no raise
            assert infra.docs.get("a", "shared")["x"] == 1
            assert infra.docs.get("b", "shared")["x"] == 2


# --------------------------------------------------------------------------- #
# insert_many transactional all-or-nothing
# --------------------------------------------------------------------------- #
class TestInsertMany:
    def test_returns_ids_in_order(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            ids = infra.docs.insert_many("c", [{"_id": "a"}, {"_id": "b"}, {"n": 1}])
            assert ids[:2] == ["a", "b"]
            assert len(ids) == 3
            assert infra.docs.count("c") == 3

    def test_one_bad_doc_rolls_back_whole_batch(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("c", {"x": 0}, doc_id="exists")
            with pytest.raises(ValueError):
                infra.docs.insert_many("c", [{"_id": "new1"}, {"_id": "exists"}, {"_id": "new2"}])
            # nothing from the batch persisted (all-or-nothing)
            assert infra.docs.get("c", "new1") is None
            assert infra.docs.get("c", "new2") is None
            assert infra.docs.count("c") == 1  # only the pre-existing doc

    def test_empty_batch(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            assert infra.docs.insert_many("c", []) == []


# --------------------------------------------------------------------------- #
# find: every operator, nested paths, sort/limit/skip
# --------------------------------------------------------------------------- #
def _seed(infra):
    infra.docs.insert_many("u", [
        {"_id": "1", "name": "ann", "age": 30, "tags": ["x"], "address": {"city": "NYC"}},
        {"_id": "2", "name": "bob", "age": 25, "tags": ["y"], "address": {"city": "LA"}},
        {"_id": "3", "name": "cara", "age": 40, "address": {"city": "NYC"}},
        {"_id": "4", "name": "dan", "age": 25, "address": {"city": "SF"}},
    ])


class TestFindOperators:
    def test_scalar_equality(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"age": 25})} == {"2", "4"}

    def test_eq_op(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"name": {"$eq": "ann"}})} == {"1"}

    def test_ne_op(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            # $ne semantics: extracted value != operand (NULLs excluded by SQL).
            assert {d["_id"] for d in infra.docs.find("u", {"age": {"$ne": 25}})} == {"1", "3"}

    def test_gt_gte_lt_lte(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"age": {"$gt": 30}})} == {"3"}
            assert {d["_id"] for d in infra.docs.find("u", {"age": {"$gte": 30}})} == {"1", "3"}
            assert {d["_id"] for d in infra.docs.find("u", {"age": {"$lt": 30}})} == {"2", "4"}
            assert {d["_id"] for d in infra.docs.find("u", {"age": {"$lte": 25}})} == {"2", "4"}

    def test_in_nin(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"name": {"$in": ["ann", "dan"]}})} == {"1", "4"}
            assert {d["_id"] for d in infra.docs.find("u", {"name": {"$nin": ["ann", "dan"]}})} == {"2", "3"}

    def test_in_empty_matches_nothing(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.find("u", {"name": {"$in": []}}) == []

    def test_nin_empty_matches_present_fields_only(self, tmp_path):
        # Empty $nin is kept consistent with SQLite's NOT-IN-over-NULL semantics:
        # a PRESENT field matches; an ABSENT field never does (a NULL row is
        # excluded exactly as it is for a non-empty $nin). All 4 seeded docs have
        # 'name', so all match; only docs 1 and 2 have 'tags'.
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert len(infra.docs.find("u", {"name": {"$nin": []}})) == 4
            assert {d["_id"] for d in infra.docs.find("u", {"tags": {"$nin": []}})} == {"1", "2"}

    def test_exists_true_false(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"tags": {"$exists": True}})} == {"1", "2"}
            assert {d["_id"] for d in infra.docs.find("u", {"tags": {"$exists": False}})} == {"3", "4"}

    def test_nested_dot_path(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert {d["_id"] for d in infra.docs.find("u", {"address.city": "NYC"})} == {"1", "3"}

    def test_multiple_keys_anded(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            res = infra.docs.find("u", {"age": 25, "address.city": "LA"})
            assert {d["_id"] for d in res} == {"2"}

    def test_sort_limit_skip(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            asc = [d["_id"] for d in infra.docs.find("u", sort=[("age", 1), ("name", 1)])]
            assert asc == ["2", "4", "1", "3"]
            desc = [d["_id"] for d in infra.docs.find("u", sort=[("age", -1)], limit=1)]
            assert desc == ["3"]
            skipped = [d["_id"] for d in infra.docs.find("u", sort=[("age", 1), ("name", 1)], skip=2)]
            assert skipped == ["1", "3"]
            page = [d["_id"] for d in infra.docs.find("u", sort=[("age", 1), ("name", 1)], skip=1, limit=2)]
            assert page == ["4", "1"]

    def test_empty_filter_returns_all(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert len(infra.docs.find("u")) == 4
            assert len(infra.docs.find("u", {})) == 4

    def test_find_one(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.find_one("u", {"name": "bob"})["_id"] == "2"
            assert infra.docs.find_one("u", {"name": "zzz"}) is None
            assert infra.docs.find_one("u", sort=[("age", -1)])["_id"] == "3"

    def test_count_and_exists(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.count("u") == 4
            assert infra.docs.count("u", {"age": 25}) == 2
            assert infra.docs.exists("u", {"name": "ann"}) is True
            assert infra.docs.exists("u", {"name": "zzz"}) is False


class TestUnsupportedOperator:
    @pytest.mark.parametrize("bad", ["$or", "$regex", "$and", "$not", "$elemMatch", "$size"])
    def test_unsupported_operator_raises_naming_set(self, tmp_path, bad):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"x": 1})
            with pytest.raises(ValueError) as exc:
                infra.docs.find("u", {"x": {bad: 1}})
            msg = str(exc.value)
            assert bad in msg
            # message names the supported set
            assert "$eq" in msg and "$exists" in msg


# --------------------------------------------------------------------------- #
# updates: $set / $inc / $unset / full replacement / replace / upsert
# --------------------------------------------------------------------------- #
class TestUpdates:
    def test_set(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann"})
            n = infra.docs.update_one("u", {"name": "ann"}, {"$set": {"tier": "gold", "age": 1}})
            assert n == 1
            doc = infra.docs.get("u", did)
            assert doc["tier"] == "gold" and doc["age"] == 1

    def test_set_nested_path(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann"})
            infra.docs.update_one("u", {"name": "ann"}, {"$set": {"address.city": "NYC"}})
            assert infra.docs.get("u", did)["address"]["city"] == "NYC"

    def test_unset(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann", "tmp": 9})
            infra.docs.update_one("u", {"name": "ann"}, {"$unset": {"tmp": ""}})
            assert "tmp" not in infra.docs.get("u", did)

    def test_inc_existing(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann", "n": 10})
            infra.docs.update_one("u", {"name": "ann"}, {"$inc": {"n": 5}})
            assert infra.docs.get("u", did)["n"] == 15

    def test_inc_absent_equals_amount(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann"})
            infra.docs.update_one("u", {"name": "ann"}, {"$inc": {"visits": 7}})
            assert infra.docs.get("u", did)["visits"] == 7

    def test_inc_nonnumeric_raises_no_coercion(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "ann", "label": "hi"})
            with pytest.raises(ValueError):
                infra.docs.update_one("u", {"name": "ann"}, {"$inc": {"label": 1}})
            # value untouched (no silent coercion)
            assert infra.docs.find_one("u", {"name": "ann"})["label"] == "hi"

    def test_inc_on_bool_raises(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "ann", "flag": True})
            with pytest.raises(ValueError):
                infra.docs.update_one("u", {"name": "ann"}, {"$inc": {"flag": 1}})

    def test_full_replacement_changes_keeps_id(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann", "age": 1, "old": "x"})
            # no operator keys -> full body replacement (except _id)
            n = infra.docs.update_one("u", {"name": "ann"}, {"name": "ann2", "age": 2})
            assert n == 1
            doc = infra.docs.get("u", did)
            assert doc == {"name": "ann2", "age": 2, "_id": did}  # 'old' dropped, _id kept

    def test_update_many(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            n = infra.docs.update_many("u", {"age": 25}, {"$set": {"young": True}})
            assert n == 2
            assert all(d.get("young") for d in infra.docs.find("u", {"age": 25}))

    def test_update_one_only_modifies_one(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            n = infra.docs.update_one("u", {"age": 25}, {"$set": {"k": 1}})
            assert n == 1
            assert sum(1 for d in infra.docs.find("u", {"age": 25}) if d.get("k") == 1) == 1

    def test_update_no_match_returns_zero(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            assert infra.docs.update_one("u", {"name": "ghost"}, {"$set": {"x": 1}}) == 0

    def test_replace(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            did = infra.docs.insert("u", {"name": "ann", "age": 1})
            assert infra.docs.replace("u", did, {"name": "zed", "city": "NYC"}) is True
            doc = infra.docs.get("u", did)
            assert doc == {"name": "zed", "city": "NYC", "_id": did}

    def test_replace_missing_returns_false(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            assert infra.docs.replace("u", "nope", {"x": 1}) is False

    def test_upsert_inserts_when_no_match(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            n = infra.docs.update_one("u", {"name": "newbie"}, {"$set": {"age": 5}}, upsert=True)
            assert n == 1
            doc = infra.docs.find_one("u", {"name": "newbie"})
            assert doc["name"] == "newbie" and doc["age"] == 5

    def test_upsert_updates_when_match(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "newbie", "age": 1})
            n = infra.docs.update_one("u", {"name": "newbie"}, {"$set": {"age": 9}}, upsert=True)
            assert n == 1
            assert infra.docs.count("u", {"name": "newbie"}) == 1
            assert infra.docs.find_one("u", {"name": "newbie"})["age"] == 9


# --------------------------------------------------------------------------- #
# delete
# --------------------------------------------------------------------------- #
class TestDelete:
    def test_delete_one(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.delete_one("u", {"age": 25}) == 1
            assert infra.docs.count("u", {"age": 25}) == 1

    def test_delete_one_no_match(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.delete_one("u", {"name": "ghost"}) == 0

    def test_delete_many(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.delete_many("u", {"age": 25}) == 2
            assert infra.docs.count("u", {"age": 25}) == 0
            assert infra.docs.count("u") == 2

    def test_delete_many_empty_filter_clears(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.delete_many("u", {}) == 4
            assert infra.docs.count("u") == 0


# --------------------------------------------------------------------------- #
# indexes
# --------------------------------------------------------------------------- #
class TestIndexes:
    def test_create_list_drop(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "ann"})
            infra.docs.create_index("u", "name")
            idx = infra.docs.list_indexes("u")
            assert len(idx) == 1
            assert idx[0]["field"] == "name" and idx[0]["unique"] is False
            assert infra.docs.drop_index("u", "name") is True
            assert infra.docs.list_indexes("u") == []

    def test_create_index_is_real_sqlite_index(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "ann"})
            infra.docs.create_index("u", "name")
            name = infra.docs.list_indexes("u")[0]["name"]
            row = infra._store.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name=?", (name,)
            ).fetchone()
            assert row is not None  # a real index object exists

    def test_drop_index_unknown_returns_false(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            assert infra.docs.drop_index("u", "name") is False

    def test_unique_index_rejects_duplicate(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.create_index("u", "email", unique=True)
            infra.docs.insert("u", {"email": "a@x.com"})
            with pytest.raises(sqlite3.IntegrityError):
                infra.docs.insert("u", {"email": "a@x.com"})

    def test_unique_index_scoped_per_collection(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.create_index("a", "email", unique=True)
            infra.docs.create_index("b", "email", unique=True)
            infra.docs.insert("a", {"email": "x@y.com"})
            infra.docs.insert("b", {"email": "x@y.com"})  # same value, other collection: ok
            assert infra.docs.count("a") == 1 and infra.docs.count("b") == 1

    def test_indexed_query_returns_same_results(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            before = {d["_id"] for d in infra.docs.find("u", {"name": "ann"})}
            infra.docs.create_index("u", "name")
            after = {d["_id"] for d in infra.docs.find("u", {"name": "ann"})}
            assert before == after == {"1"}


# --------------------------------------------------------------------------- #
# find_sql escape hatch
# --------------------------------------------------------------------------- #
class TestFindSql:
    def test_find_sql_parameterized(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            res = infra.docs.find_sql("u", "json_extract(data,'$.age') >= ?", (30,))
            assert {d["_id"] for d in res} == {"1", "3"}

    def test_find_sql_order_and_limit(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            res = infra.docs.find_sql(
                "u", "1=1", (), order_by="json_extract(data,'$.age') DESC", limit=2
            )
            assert [d["_id"] for d in res] == ["3", "1"]

    def test_find_sql_scoped_to_collection(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("a", {"v": 1})
            infra.docs.insert("b", {"v": 1})
            res = infra.docs.find_sql("a", "json_extract(data,'$.v') = ?", (1,))
            assert len(res) == 1


# --------------------------------------------------------------------------- #
# drop_collection / collections
# --------------------------------------------------------------------------- #
class TestCollections:
    def test_drop_collection_returns_count(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            _seed(infra)
            assert infra.docs.drop_collection("u") == 4
            assert infra.docs.count("u") == 0

    def test_drop_collection_removes_indexes(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("u", {"name": "ann"})
            infra.docs.create_index("u", "name", unique=True)
            ix_name = infra.docs.list_indexes("u")[0]["name"]
            infra.docs.drop_collection("u")
            assert infra.docs.list_indexes("u") == []
            row = infra._store.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name=?", (ix_name,)
            ).fetchone()
            assert row is None  # real index gone too
            # re-create after drop is fine (unique no longer conflicts)
            infra.docs.insert("u", {"name": "ann"})
            infra.docs.insert("u", {"name": "ann"})
            assert infra.docs.count("u") == 2

    def test_collections_lists_distinct(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("alpha", {"x": 1})
            infra.docs.insert("beta", {"x": 1})
            infra.docs.insert("alpha", {"x": 2})
            assert infra.docs.collections() == ["alpha", "beta"]


# --------------------------------------------------------------------------- #
# STRICT durability: write then reopen DB -> present
# --------------------------------------------------------------------------- #
class TestDurability:
    def test_insert_survives_reopen(self, tmp_path):
        db = str(tmp_path / "d.db")
        with Infra(db) as infra:
            did = infra.docs.insert("u", {"name": "ann", "age": 30})
        with Infra(db) as infra2:
            doc = infra2.docs.get("u", did)
            assert doc is not None and doc["name"] == "ann"

    def test_insert_many_survives_reopen(self, tmp_path):
        db = str(tmp_path / "d.db")
        with Infra(db) as infra:
            infra.docs.insert_many("u", [{"_id": "a"}, {"_id": "b"}, {"_id": "c"}])
        with Infra(db) as infra2:
            assert infra2.docs.count("u") == 3

    def test_update_and_delete_survive_reopen(self, tmp_path):
        db = str(tmp_path / "d.db")
        with Infra(db) as infra:
            infra.docs.insert("u", {"_id": "a", "n": 1})
            infra.docs.insert("u", {"_id": "b", "n": 2})
            infra.docs.update_one("u", {"_id": "a"}, {"$inc": {"n": 100}})
            infra.docs.delete_one("u", {"_id": "b"})
        with Infra(db) as infra2:
            assert infra2.docs.get("u", "a")["n"] == 101
            assert infra2.docs.get("u", "b") is None

    def test_index_survives_reopen_and_still_unique(self, tmp_path):
        db = str(tmp_path / "d.db")
        with Infra(db) as infra:
            infra.docs.create_index("u", "email", unique=True)
            infra.docs.insert("u", {"email": "a@x.com"})
        with Infra(db) as infra2:
            # registry persisted
            assert any(i["field"] == "email" and i["unique"] for i in infra2.docs.list_indexes("u"))
            # real index recreated on open -> still enforces uniqueness
            with pytest.raises(sqlite3.IntegrityError):
                infra2.docs.insert("u", {"email": "a@x.com"})


# --------------------------------------------------------------------------- #
# wiring smoke (async proxy + admin/metrics surfaces)
# --------------------------------------------------------------------------- #
class TestWiring:
    def test_admin_health_reports_docs_collections(self, tmp_path):
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("alpha", {"x": 1})
            infra.docs.insert("beta", {"x": 1})
            health = infra.admin.health()
            assert health.get("docs_collections") == 2

    def test_metrics_text_includes_docs(self, tmp_path):
        from pyInfra.metrics_server import _build_text
        with Infra(str(tmp_path / "d.db")) as infra:
            infra.docs.insert("alpha", {"x": 1})
            text = _build_text(infra)
            assert "pyinfra_docs_collections_total" in text
            assert 'pyinfra_docs{collection="alpha"}' in text
