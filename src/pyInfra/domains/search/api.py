"""Search Index domain using SQLite FTS5."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ...clock import now_ms

# Word-like runs: alphanumerics plus any Unicode "word" character (\w with the
# re.UNICODE default), used to tokenize a raw user query into safe FTS5 terms.
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _sanitize_fts_query(q: str) -> str:
    """Turn an arbitrary user string into a safe FTS5 MATCH expression.

    FTS5's MATCH has its own query grammar (``*``, ``-``, ``^``, ``AND``/``OR``/
    ``NEAR``, quoted phrases, column filters like ``col:term``, parentheses…),
    so passing a raw user string can raise ``sqlite3.OperationalError``. We
    tokenize the input into word runs and wrap EACH token as a double-quoted
    FTS5 string literal, which FTS5 treats as a literal phrase and which
    neutralizes every operator character. Tokens are joined with spaces, i.e.
    implicit AND — preserving the existing ``"blue widget"`` behavior. Returns
    an empty string when there are no usable terms.
    """
    terms = _TOKEN_RE.findall(q)
    # Each term is purely \w (no double-quotes possible), so quoting is safe.
    return " ".join(f'"{term}"' for term in terms)


class SearchDomain:
    """Full-text search powered by SQLite FTS5."""

    def __init__(self, infra: Any) -> None:
        self._infra = infra

    def index(self, collection: str, doc_id: str, text: str, *,
              metadata: dict | None = None) -> None:
        ts = now_ms()
        meta_blob = json.dumps(metadata) if metadata is not None else None
        with self._infra._orchestrator.command():
            # Check if exists
            existing = self._infra._store.execute(
                "SELECT doc_id FROM search_docs WHERE collection = ? AND doc_id = ?",
                (collection, doc_id),
            ).fetchone()
            if existing:
                self._infra._store.execute(
                    """
                    UPDATE search_docs SET text=?, metadata=?, updated_at=?
                    WHERE collection=? AND doc_id=?
                    """,
                    (text, meta_blob, ts, collection, doc_id),
                )
            else:
                self._infra._store.execute(
                    """
                    INSERT INTO search_docs(collection, doc_id, text, metadata, serializer, created_at, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?)
                    """,
                    (collection, doc_id, text, meta_blob, "json", ts, ts),
                )
            # Update FTS5 (delete+insert)
            self._infra._store.execute(
                "DELETE FROM search_fts WHERE collection=? AND doc_id=?", (collection, doc_id)
            )
            self._infra._store.execute(
                "INSERT INTO search_fts(collection, doc_id, text) VALUES(?, ?, ?)",
                (collection, doc_id, text),
            )

    def remove(self, collection: str, doc_id: str) -> bool:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT doc_id FROM search_docs WHERE collection=? AND doc_id=?",
                (collection, doc_id),
            ).fetchone()
            if row is None:
                return False
            self._infra._store.execute(
                "DELETE FROM search_docs WHERE collection=? AND doc_id=?", (collection, doc_id)
            )
            self._infra._store.execute(
                "DELETE FROM search_fts WHERE collection=? AND doc_id=?", (collection, doc_id)
            )
        return True

    def query(self, collection: str, q: str, *, limit: int = 20) -> list[dict]:
        """Full-text search ``collection`` for ``q``.

        The raw query is sanitized into a safe FTS5 expression: it is tokenized
        into word terms, each term is quoted as an FTS5 literal phrase, and the
        terms are AND-ed together (so ``"blue widget"`` still matches docs with
        both words). This means a search box never crashes on user input — any
        adversarial or operator-only string (an unbalanced quote, a bare ``*``,
        ``AND``, ``(``, a leading ``-``/``^``, empty/whitespace, punctuation
        only, ``NEAR(…)`` …) reduces to zero usable terms and returns ``[]``
        rather than raising ``sqlite3.OperationalError``. As a belt-and-braces
        guard, a residual ``OperationalError`` from MATCH also yields ``[]``.
        """
        safe_q = _sanitize_fts_query(q)
        # No usable terms (empty/whitespace/punctuation-only) -> no MATCH at all.
        if not safe_q:
            return []
        with self._infra._orchestrator.command():
            try:
                rows = self._infra._store.execute(
                    """
                    SELECT f.doc_id,
                           snippet(search_fts, 2, '<b>', '</b>', '...', 10) as snippet,
                           f.rank
                    FROM search_fts f
                    WHERE search_fts MATCH ? AND f.collection = ?
                    ORDER BY f.rank
                    LIMIT ?
                    """,
                    (safe_q, collection, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                # Sanitization should make this unreachable, but never crash a
                # search box on user input.
                return []
            result = []
            for row in rows:
                meta_row = self._infra._store.execute(
                    "SELECT metadata FROM search_docs WHERE collection=? AND doc_id=?",
                    (collection, row["doc_id"]),
                ).fetchone()
                metadata = None
                if meta_row and meta_row["metadata"] is not None:
                    try:
                        metadata = json.loads(meta_row["metadata"])
                    except Exception:
                        metadata = None
                result.append({
                    "doc_id": row["doc_id"],
                    "snippet": row["snippet"],
                    "metadata": metadata,
                    "rank": row["rank"],
                })
        return result

    def count(self, collection: str) -> int:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT COUNT(*) as cnt FROM search_docs WHERE collection=?", (collection,)
            ).fetchone()
        return row["cnt"] if row else 0

    def clear(self, collection: str) -> int:
        with self._infra._orchestrator.command():
            row = self._infra._store.execute(
                "SELECT COUNT(*) as cnt FROM search_docs WHERE collection=?", (collection,)
            ).fetchone()
            cnt = row["cnt"] if row else 0
            self._infra._store.execute(
                "DELETE FROM search_docs WHERE collection=?", (collection,)
            )
            self._infra._store.execute(
                "DELETE FROM search_fts WHERE collection=?", (collection,)
            )
        return cnt
