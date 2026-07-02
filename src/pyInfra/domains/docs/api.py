"""Document/entity store domain (`infra.docs`) — MongoDB-lite over SQLite JSON1.

The primary business-data store. Honest scope (council E013 + decision E014):

  * **Single-node, single-writer.** One RLock + one SQLite writer. No sharding,
    no replication, no concurrency benefit; STRICT write ceiling ~8k/s.
  * **STRICT write-through only (E014).** Every insert/update/delete commits to
    SQLite before returning (crash-safe). There is NO ``durability=`` parameter in
    v1 — we do not expose a knob we don't honor. Bulk speed comes from a
    transactional ``insert_many`` (one BEGIN IMMEDIATE / COMMIT around all rows).
  * **SQLite is the single source of truth.** No in-memory document cache; every
    read queries SQLite directly. This guarantees query consistency.
  * **Bounded query dialect.** Filters support exactly ``$eq $ne $gt $gte $lt
    $lte $in $nin $exists`` (council D2). Any other operator key raises
    ``ValueError``. No ``$or``/``$regex``/array operators/aggregation pipeline in
    v1. Unindexed ``find`` is a full scan. "Mongo ergonomics for data that fits
    one box."

Comparison caveat: comparisons use SQLite's natural typing on the JSON value
extracted via ``json_extract``. Number-vs-string comparisons follow SQLite's
type ordering (NULL < numbers < text < blobs), so mixing types in a filter can
surprise. A JSON ``null`` value reads back as SQL ``NULL``; therefore
``$exists: true`` (``IS NOT NULL``) treats a stored JSON null as ABSENT.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from uuid import uuid4

from ...clock import now_ms
from ...durability import STRICT

# The complete, frozen operator set (council D2). Anything else is rejected.
_SUPPORTED_OPERATORS = ("$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists")
_OPERATOR_SQL = {
    "$eq": "=",
    "$ne": "!=",
    "$gt": ">",
    "$gte": ">=",
    "$lt": "<",
    "$lte": "<=",
}

# Update operators recognised in an operator-style ``changes`` doc.
_UPDATE_OPERATORS = ("$set", "$inc", "$unset")

_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _sql_str_literal(value: str) -> str:
    """Return a safely-quoted SQL string literal (single quotes doubled)."""
    return "'" + value.replace("'", "''") + "'"


def _json_path(field: str) -> str:
    """Build the JSON path string literal ``'$.a.b'`` for a (validated) dot path."""
    return _sql_str_literal("$." + field)


def _extract(field: str) -> str:
    """``json_extract(data, '$.<field>')`` for a validated dot path."""
    return f"json_extract(data, {_json_path(field)})"


def document_index_name(collection: str, field: str) -> str:
    """Deterministic, collision-safe SQLite index name for a docs field index.

    ``ixq_<collection>_<field>`` with non-identifier characters sanitised and a
    short hash suffix so two different (collection, field) pairs that sanitise to
    the same prefix never collide. Module-level (not a method) so ``sqlite_store``
    can reuse it when recreating indexes on open.
    """
    def _sanitize(part: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", part)

    digest = hashlib.sha1(f"{collection}\x00{field}".encode("utf-8")).hexdigest()[:8]
    return f"ixq_{_sanitize(collection)}_{_sanitize(field)}_{digest}"


def document_index_sql(collection: str, field: str, unique: bool) -> str:
    """Build the ``CREATE INDEX`` DDL for a docs field expression index.

    The index is a real SQLite expression index over ``json_extract(data,
    '$.<field>')``, partial on ``collection = '<collection>'`` so a UNIQUE index
    is scoped per collection (two collections may both hold ``_id`` etc.). DDL
    cannot bind parameters, so ``collection`` is embedded as a quoted SQL string
    literal and ``field`` is validated to be a safe dot path before use.
    """
    if not _FIELD_RE.match(field):
        raise ValueError(
            f"index field must be a dot path of identifiers (got {field!r})."
        )
    ix_name = document_index_name(collection, field)
    unique_kw = "UNIQUE " if unique else ""
    return (
        f"CREATE {unique_kw}INDEX IF NOT EXISTS {ix_name} "
        f"ON documents({_extract(field)}) "
        f"WHERE collection = {_sql_str_literal(collection)}"
    )


class DocsDomain:
    """Collections of JSON documents with filtered queries, expression indexes,
    and partial updates. SQLite is the single source of truth (no cache)."""

    default_durability = STRICT

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    # ------------------------------------------------------------------ #
    # _id resolution + row helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_id(doc: dict, doc_id: str | None) -> str:
        """_id resolution: explicit ``doc_id`` arg > ``doc['_id']`` > uuid4().hex."""
        if doc_id is not None:
            return str(doc_id)
        if "_id" in doc and doc["_id"] is not None:
            return str(doc["_id"])
        return uuid4().hex

    @staticmethod
    def _row_to_doc(row: Any) -> dict:
        return json.loads(row["data"])

    # ------------------------------------------------------------------ #
    # Change Data Capture (CDC) emit
    # ------------------------------------------------------------------ #
    def _emit(self, collection: str, op: str, doc_id: str) -> None:
        """CDC: record one docs change for ``doc_id``. Called INSIDE the active
        orchestrator command, AFTER the row has been written/deleted, so the feed
        order equals commit order. Guarded by ``changes.active``. For ``delete`` the
        value is None; otherwise we read back the just-written stored document (which
        carries ``_id``) so the Change carries the NEW value.
        """
        if not self._infra.changes.active:
            return
        if op == "delete":
            value = None
        else:
            row = self._infra._store.execute(
                "SELECT data FROM documents WHERE collection = ? AND id = ?",
                (collection, doc_id),
            ).fetchone()
            value = self._row_to_doc(row) if row is not None else None
        self._infra.changes._record(op, "docs", collection, doc_id, value)

    def _insert_row(self, collection: str, doc_id: str, body: dict, ts: int) -> None:
        """Insert a single row, storing ``_id`` inside the JSON. Raises on dup _id.

        Must be called inside an active orchestrator command (and, for
        ``insert_many``, inside the batch transaction).
        """
        stored = dict(body)
        stored["_id"] = doc_id
        existing = self._infra._store.execute(
            "SELECT 1 FROM documents WHERE collection = ? AND id = ?",
            (collection, doc_id),
        ).fetchone()
        if existing is not None:
            raise ValueError(
                f"duplicate _id {doc_id!r} in collection {collection!r}."
            )
        self._infra._store.execute(
            "INSERT INTO documents(collection, id, data, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (collection, doc_id, json.dumps(stored), ts, ts),
        )

    # ------------------------------------------------------------------ #
    # Filter translation
    # ------------------------------------------------------------------ #
    def _translate_filter(self, filter: dict | None) -> tuple[str, list[Any]]:
        """Translate a filter dict to a parameterized WHERE fragment + params.

        Multiple top-level keys are AND-ed. Returns ``("", [])`` for an empty
        filter (caller adds the ``collection = ?`` predicate itself). Values are
        always bound; only validated field dot paths are embedded into SQL.
        """
        if not filter:
            return "", []
        clauses: list[str] = []
        params: list[Any] = []
        for field, condition in filter.items():
            if not isinstance(field, str) or not _FIELD_RE.match(field):
                raise ValueError(
                    f"filter field must be a dot path of identifiers (got {field!r})."
                )
            extract = _extract(field)
            if isinstance(condition, dict) and any(k.startswith("$") for k in condition):
                self._translate_operators(field, extract, condition, clauses, params)
            else:
                # scalar (or plain dict/list value) -> equality on the JSON value.
                clauses.append(f"{extract} = ?")
                params.append(self._encode_value(condition))
        return " AND ".join(clauses), params

    def _translate_operators(
        self,
        field: str,
        extract: str,
        condition: dict,
        clauses: list[str],
        params: list[Any],
    ) -> None:
        for op, operand in condition.items():
            if op not in _SUPPORTED_OPERATORS:
                raise ValueError(
                    f"unsupported filter operator {op!r} on field {field!r}. "
                    f"Supported operators: {', '.join(_SUPPORTED_OPERATORS)}."
                )
            if op in _OPERATOR_SQL:
                clauses.append(f"{extract} {_OPERATOR_SQL[op]} ?")
                params.append(self._encode_value(operand))
            elif op in ("$in", "$nin"):
                if not isinstance(operand, (list, tuple)):
                    raise ValueError(f"{op} requires a list operand on field {field!r}.")
                if not operand:
                    # Empty list, kept CONSISTENT with the NULL semantics of the
                    # general (non-empty) case. SQLite's `x IN (...)`/`x NOT IN
                    # (...)` both yield NULL (not true) when x is NULL, so an absent
                    # field never matches either. Mirror that here:
                    #   $in  []  -> matches nothing                  (== general $in)
                    #   $nin []  -> matches every PRESENT value only (absent excluded,
                    #               exactly like a non-empty NOT IN over a NULL)
                    clauses.append("0" if op == "$in" else f"{extract} IS NOT NULL")
                    continue
                placeholders = ", ".join("?" for _ in operand)
                keyword = "IN" if op == "$in" else "NOT IN"
                clauses.append(f"{extract} {keyword} ({placeholders})")
                params.extend(self._encode_value(v) for v in operand)
            elif op == "$exists":
                if operand:
                    clauses.append(f"{extract} IS NOT NULL")
                else:
                    clauses.append(f"{extract} IS NULL")

    @staticmethod
    def _encode_value(value: Any) -> Any:
        """Bind scalars natively; serialise dict/list operands so equality on a
        nested object/array compares against the JSON1-extracted text form."""
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        if isinstance(value, bool):
            # SQLite has no bool; JSON1 extracts booleans as 1/0 integers.
            return 1 if value else 0
        return value

    def _build_order(self, sort: list[tuple[str, int]] | None) -> str:
        if not sort:
            return ""
        parts: list[str] = []
        for field, direction in sort:
            if not isinstance(field, str) or not _FIELD_RE.match(field):
                raise ValueError(f"sort field must be a dot path of identifiers (got {field!r}).")
            order = "DESC" if direction < 0 else "ASC"
            parts.append(f"{_extract(field)} {order}")
        return " ORDER BY " + ", ".join(parts)

    # ------------------------------------------------------------------ #
    # Writes (all STRICT write-through)
    # ------------------------------------------------------------------ #
    def insert(self, collection: str, doc: dict, *, doc_id: str | None = None) -> str:
        """Insert one document (STRICT write-through).

        _id resolution: explicit ``doc_id`` arg > ``doc['_id']`` > ``uuid4().hex``.
        The stored document always carries ``_id``. Raises ``ValueError`` on a
        duplicate _id.
        """
        if not isinstance(doc, dict):
            raise TypeError("doc must be a dict.")
        resolved = self._resolve_id(doc, doc_id)
        ts = now_ms()
        with self._infra._orchestrator.command():
            self._insert_row(collection, resolved, doc, ts)
            self._emit(collection, "insert", resolved)
        return resolved

    def insert_many(self, collection: str, docs: list[dict]) -> list[str]:
        """Insert many documents in ONE transaction (durable + fast).

        All-or-nothing: any failure (including a duplicate _id) rolls the whole
        batch back. Returns the resolved ids in input order.
        """
        ids: list[str] = []
        ts = now_ms()
        with self._infra._orchestrator.command():
            self._infra._store.begin()
            try:
                for doc in docs:
                    if not isinstance(doc, dict):
                        raise TypeError("each doc must be a dict.")
                    resolved = self._resolve_id(doc, None)
                    self._insert_row(collection, resolved, doc, ts)
                    ids.append(resolved)
                self._infra._store.commit()
            except Exception:
                self._infra._store.rollback()
                raise
            # Emit AFTER the batch commits (feed order == commit order, one per _id).
            for resolved in ids:
                self._emit(collection, "insert", resolved)
        return ids

    def replace(self, collection: str, doc_id: str, doc: dict) -> bool:
        """Full replace of the document body, keeping the same _id. ``False`` if
        the document is not found."""
        if not isinstance(doc, dict):
            raise TypeError("doc must be a dict.")
        body = {k: v for k, v in doc.items() if k != "_id"}
        body["_id"] = doc_id
        ts = now_ms()
        with self._infra._orchestrator.command():
            cur = self._infra._store.execute(
                "UPDATE documents SET data = ?, updated_at = ? WHERE collection = ? AND id = ?",
                (json.dumps(body), ts, collection, doc_id),
            )
            if cur.rowcount > 0:
                self._emit(collection, "replace", doc_id)
                return True
            return False

    def update_one(
        self, collection: str, filter: dict, changes: dict, *, upsert: bool = False
    ) -> int:
        return self._update(collection, filter, changes, upsert=upsert, many=False)

    def update_many(self, collection: str, filter: dict, changes: dict) -> int:
        return self._update(collection, filter, changes, upsert=False, many=True)

    def _update(
        self, collection: str, filter: dict, changes: dict, *, upsert: bool, many: bool
    ) -> int:
        if not isinstance(changes, dict):
            raise TypeError("changes must be a dict.")
        where, params = self._translate_filter(filter)
        sql = "SELECT id, data FROM documents WHERE collection = ?"
        sql_params: list[Any] = [collection]
        if where:
            sql += " AND " + where
            sql_params.extend(params)
        ts = now_ms()
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(sql, tuple(sql_params)).fetchall()
            if not rows:
                if upsert:
                    upsert_id, upsert_body = self._build_upsert(filter, changes)
                    self._insert_row(collection, upsert_id, upsert_body, ts)
                    # An upsert with no match is an insert, not an update.
                    self._emit(collection, "insert", upsert_id)
                    return 1
                return 0
            targets = rows if many else rows[:1]
            modified = 0
            modified_ids: list[str] = []
            for row in targets:
                body = json.loads(row["data"])
                new_body = self._apply_changes(body, changes)
                self._infra._store.execute(
                    "UPDATE documents SET data = ?, updated_at = ? "
                    "WHERE collection = ? AND id = ?",
                    (json.dumps(new_body), ts, collection, row["id"]),
                )
                modified += 1
                modified_ids.append(row["id"])
            # Emit AFTER all writes so the feed reflects committed state, one per _id.
            for doc_id in modified_ids:
                self._emit(collection, "update", doc_id)
            return modified

    def _build_upsert(self, filter: dict, changes: dict) -> tuple[str, dict]:
        """Build (doc_id, body) for an upsert with no match: plain-equality filter
        fields + ``$set`` fields form the document."""
        body: dict[str, Any] = {}
        for field, condition in (filter or {}).items():
            # only plain top-level equality fields seed the new doc (not operators
            # or dot paths, which have no obvious flat representation).
            if "." in field:
                continue
            if isinstance(condition, dict) and any(k.startswith("$") for k in condition):
                if "$eq" in condition:
                    body[field] = condition["$eq"]
                continue
            body[field] = condition
        if self._is_operator_changes(changes):
            for field, value in changes.get("$set", {}).items():
                if "." not in field:
                    body[field] = value
        else:
            body = {k: v for k, v in changes.items() if k != "_id"}
        doc_id = self._resolve_id(body, None)
        return doc_id, body

    @staticmethod
    def _is_operator_changes(changes: dict) -> bool:
        return any(k in _UPDATE_OPERATORS for k in changes)

    def _apply_changes(self, body: dict, changes: dict) -> dict:
        """Apply ``changes`` to a document body, returning the new body.

        ``changes`` is EITHER an operator doc (keys among $set/$inc/$unset) OR a
        full replacement of the body (except _id) when it has no operator keys.
        """
        original_id = body.get("_id")
        if not self._is_operator_changes(changes):
            # full body replacement (keep _id)
            if any(k.startswith("$") for k in changes):
                bad = sorted(k for k in changes if k.startswith("$"))
                raise ValueError(
                    f"unknown update operator(s) {bad}; supported: {', '.join(_UPDATE_OPERATORS)}."
                )
            new_body = {k: v for k, v in changes.items() if k != "_id"}
            new_body["_id"] = original_id
            return new_body

        # operator-style update: validate operator keys first.
        for key in changes:
            if key not in _UPDATE_OPERATORS:
                raise ValueError(
                    f"unknown update operator {key!r}; supported: {', '.join(_UPDATE_OPERATORS)}."
                )
        new_body = dict(body)
        for field, value in changes.get("$set", {}).items():
            self._set_path(new_body, field, value)
        for field in changes.get("$unset", {}):
            self._unset_path(new_body, field)
        for field, amount in changes.get("$inc", {}).items():
            self._inc_path(new_body, field, amount)
        new_body["_id"] = original_id
        return new_body

    @staticmethod
    def _set_path(body: dict, field: str, value: Any) -> None:
        parts = field.split(".")
        node = body
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value

    @staticmethod
    def _unset_path(body: dict, field: str) -> None:
        parts = field.split(".")
        node = body
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                return
            node = child
        node.pop(parts[-1], None)

    def _inc_path(self, body: dict, field: str, amount: Any) -> None:
        """$inc: absent field treated as 0 (result == amount); a non-numeric
        existing value raises ``ValueError`` (no silent coercion)."""
        parts = field.split(".")
        node = body
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        leaf = parts[-1]
        current = node.get(leaf)
        if current is None:
            node[leaf] = amount
            return
        if isinstance(current, bool) or not isinstance(current, (int, float)):
            raise ValueError(
                f"$inc on non-numeric field {field!r} (current value {current!r})."
            )
        node[leaf] = current + amount

    def delete_one(self, collection: str, filter: dict) -> int:
        return self._delete(collection, filter, many=False)

    def delete_many(self, collection: str, filter: dict) -> int:
        return self._delete(collection, filter, many=True)

    def _delete(self, collection: str, filter: dict, *, many: bool) -> int:
        where, params = self._translate_filter(filter)
        with self._infra._orchestrator.command():
            if many:
                active = self._infra.changes.active
                deleted_ids: list[str] = []
                if active:
                    # Capture the affected _ids first so we can emit one Change each.
                    sel = "SELECT id FROM documents WHERE collection = ?"
                    sel_params: list[Any] = [collection]
                    if where:
                        sel += " AND " + where
                        sel_params.extend(params)
                    deleted_ids = [
                        r["id"]
                        for r in self._infra._store.execute(sel, tuple(sel_params)).fetchall()
                    ]
                sql = "DELETE FROM documents WHERE collection = ?"
                sql_params: list[Any] = [collection]
                if where:
                    sql += " AND " + where
                    sql_params.extend(params)
                cur = self._infra._store.execute(sql, tuple(sql_params))
                for doc_id in deleted_ids:
                    self._emit(collection, "delete", doc_id)
                return cur.rowcount
            # delete_one: find the first matching id, delete by primary key.
            sel = "SELECT id FROM documents WHERE collection = ?"
            sel_params2: list[Any] = [collection]
            if where:
                sel += " AND " + where
                sel_params2.extend(params)
            sel += " LIMIT 1"
            row = self._infra._store.execute(sel, tuple(sel_params2)).fetchone()
            if row is None:
                return 0
            self._infra._store.execute(
                "DELETE FROM documents WHERE collection = ? AND id = ?",
                (collection, row["id"]),
            )
            self._emit(collection, "delete", row["id"])
            return 1

    def drop_collection(self, collection: str) -> int:
        """Remove a whole collection (and its registered indexes). Returns the
        number of documents removed."""
        with self._infra._orchestrator.command():
            count_row = self._infra._store.execute(
                "SELECT COUNT(*) AS cnt FROM documents WHERE collection = ?",
                (collection,),
            ).fetchone()
            removed = count_row["cnt"] if count_row else 0
            # drop real expression indexes registered for this collection.
            ix_rows = self._infra._store.execute(
                "SELECT field FROM document_indexes WHERE collection = ?",
                (collection,),
            ).fetchall()
            for ix in ix_rows:
                self._infra._store.execute(
                    f"DROP INDEX IF EXISTS {document_index_name(collection, ix['field'])}"
                )
            self._infra._store.execute(
                "DELETE FROM document_indexes WHERE collection = ?", (collection,)
            )
            self._infra._store.execute(
                "DELETE FROM documents WHERE collection = ?", (collection,)
            )
            return removed

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    def get(self, collection: str, doc_id: str) -> dict | None:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT data FROM documents WHERE collection = ? AND id = ?",
                (collection, doc_id),
            ).fetchone()
        return self._row_to_doc(row) if row is not None else None

    def find(
        self,
        collection: str,
        filter: dict | None = None,
        *,
        sort: list[tuple[str, int]] | None = None,
        limit: int | None = None,
        skip: int = 0,
    ) -> list[dict]:
        where, params = self._translate_filter(filter)
        sql = "SELECT data FROM documents WHERE collection = ?"
        sql_params: list[Any] = [collection]
        if where:
            sql += " AND " + where
            sql_params.extend(params)
        sql += self._build_order(sort)
        if limit is not None:
            sql += " LIMIT ?"
            sql_params.append(limit)
        else:
            if skip:
                sql += " LIMIT -1"  # SQLite requires a LIMIT before OFFSET
        if skip:
            sql += " OFFSET ?"
            sql_params.append(skip)
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(sql, tuple(sql_params)).fetchall()
        return [self._row_to_doc(row) for row in rows]

    def find_one(
        self,
        collection: str,
        filter: dict | None = None,
        *,
        sort: list[tuple[str, int]] | None = None,
    ) -> dict | None:
        results = self.find(collection, filter, sort=sort, limit=1)
        return results[0] if results else None

    def count(self, collection: str, filter: dict | None = None) -> int:
        where, params = self._translate_filter(filter)
        sql = "SELECT COUNT(*) AS cnt FROM documents WHERE collection = ?"
        sql_params: list[Any] = [collection]
        if where:
            sql += " AND " + where
            sql_params.extend(params)
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(sql, tuple(sql_params)).fetchone()
        return row["cnt"] if row else 0

    def exists(self, collection: str, filter: dict) -> bool:
        return self.count(collection, filter) > 0

    # ------------------------------------------------------------------ #
    # Raw SQL escape hatch (advanced; trusted input only)
    # ------------------------------------------------------------------ #
    def find_sql(
        self,
        collection: str,
        where: str,
        params: tuple = (),
        *,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Run a raw SQL boolean ``where`` fragment over the collection's rows.

        Reference document fields via ``json_extract(data, '$.field')``. ``params``
        are bound (use ``?`` placeholders).

        WARNING — TRUSTED INPUT ONLY. ``where`` and ``order_by`` are interpolated
        verbatim into the SQL text; NEVER pass untrusted/user input. This is the
        deliberate pressure valve so the dict dialect never has to grow into a full
        query language.
        """
        sql = f"SELECT data FROM documents WHERE collection = ? AND ({where})"
        sql_params: list[Any] = [collection, *params]
        if order_by:
            sql += f" ORDER BY {order_by}"
        if limit is not None:
            sql += " LIMIT ?"
            sql_params.append(limit)
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(sql, tuple(sql_params)).fetchall()
        return [self._row_to_doc(row) for row in rows]

    # ------------------------------------------------------------------ #
    # Indexes
    # ------------------------------------------------------------------ #
    def create_index(self, collection: str, field: str, *, unique: bool = False) -> None:
        """Create a real SQLite expression index on ``json_extract(data,
        '$.<field>')`` (UNIQUE per collection when requested) and record it in the
        ``document_indexes`` registry."""
        if not isinstance(field, str) or not _FIELD_RE.match(field):
            raise ValueError(
                f"index field must be a dot path of identifiers (got {field!r})."
            )
        ddl = document_index_sql(collection, field, unique)
        ts = now_ms()
        with self._infra._orchestrator.command():
            self._infra._store.execute(ddl)
            self._infra._store.execute(
                "INSERT INTO document_indexes(collection, field, unique_ix, created_at) "
                "VALUES(?, ?, ?, ?) "
                "ON CONFLICT(collection, field) DO UPDATE SET "
                "unique_ix=excluded.unique_ix, created_at=excluded.created_at",
                (collection, field, 1 if unique else 0, ts),
            )

    def drop_index(self, collection: str, field: str) -> bool:
        """Drop a field index and its registry row. ``False`` if not registered."""
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT 1 FROM document_indexes WHERE collection = ? AND field = ?",
                (collection, field),
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute(
                f"DROP INDEX IF EXISTS {document_index_name(collection, field)}"
            )
            self._infra._store.execute(
                "DELETE FROM document_indexes WHERE collection = ? AND field = ?",
                (collection, field),
            )
            return True

    def list_indexes(self, collection: str) -> list[dict]:
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT field, unique_ix, created_at FROM document_indexes "
                "WHERE collection = ? ORDER BY field",
                (collection,),
            ).fetchall()
        return [
            {
                "field": row["field"],
                "unique": bool(row["unique_ix"]),
                "name": document_index_name(collection, row["field"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def collections(self) -> list[str]:
        with self._infra._orchestrator.command():
            rows = self._infra._store.execute(
                "SELECT DISTINCT collection FROM documents ORDER BY collection"
            ).fetchall()
        return [row["collection"] for row in rows]
