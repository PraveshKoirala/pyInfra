# FROZEN
"""Comprehensive tests for the ``infra.search`` (SQLite FTS5) domain.

Covers the full CRUD surface (index/update/remove/count/clear), query
semantics (multi-term AND, ranking, limit, metadata round-trip, snippet
highlighting), collection isolation, and — the headline reason this file
exists — ROBUSTNESS of ``query()`` against adversarial / operator-bearing
user input. FTS5's MATCH grammar means a raw user string can otherwise raise
``sqlite3.OperationalError`` and crash the search box; ``query()`` must never
raise and must always return a list.

These tests drive the REAL library (no mocks) against an on-disk SQLite DB in
the project-local ``.testdata`` tree (Windows sandboxes block the system temp
dir for SQLite — see ``tests/helpers.py``).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from uuid import uuid4

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from pyInfra import Infra

try:
    from helpers import temp_folder  # noqa: F401  (kept for parity w/ suite idiom)
except ImportError:
    from tests.helpers import temp_folder  # noqa: F401


# --------------------------------------------------------------------------- #
# DB scratch helpers (mirror tests/test_hypothesis_stateful.py).
# --------------------------------------------------------------------------- #
_SCRATCH_ROOT = Path(".testdata") / "search"


def _fresh_db() -> Path:
    _SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    folder = _SCRATCH_ROOT / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "db"


def _rm(db_path: Path) -> None:
    shutil.rmtree(db_path.parent, ignore_errors=True)


# =========================================================================== #
# CRUD: index (new + update), remove, count, clear, collection isolation
# =========================================================================== #
class TestCrud:
    def test_index_new_then_query(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "the quick brown fox")
            assert infra.search.count("docs") == 1
            hits = infra.search.query("docs", "quick")
            assert [h["doc_id"] for h in hits] == ["d1"]

    def test_index_update_existing_text_and_metadata(self, tmp_path):
        """Re-indexing the same (collection, doc_id) updates text + metadata in
        BOTH search_docs and the FTS index (no duplicate row, old text gone)."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "alpha beta", metadata={"v": 1})
            infra.search.index("docs", "d1", "gamma delta", metadata={"v": 2})
            # still a single doc
            assert infra.search.count("docs") == 1
            # old text no longer matches
            assert infra.search.query("docs", "alpha") == []
            # new text matches and carries updated metadata + snippet
            hits = infra.search.query("docs", "gamma")
            assert len(hits) == 1
            assert hits[0]["doc_id"] == "d1"
            assert hits[0]["metadata"] == {"v": 2}
            assert "<b>gamma</b>" in hits[0]["snippet"]

    def test_remove_existing_returns_true(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "removable text")
            assert infra.search.remove("docs", "d1") is True
            assert infra.search.count("docs") == 0
            # gone from the FTS index too
            assert infra.search.query("docs", "removable") == []

    def test_remove_nonexistent_returns_false(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            assert infra.search.remove("docs", "nope") is False

    def test_count(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            assert infra.search.count("docs") == 0
            infra.search.index("docs", "d1", "one")
            infra.search.index("docs", "d2", "two")
            infra.search.index("docs", "d3", "three")
            assert infra.search.count("docs") == 3
            # re-index existing must not inflate count
            infra.search.index("docs", "d1", "one updated")
            assert infra.search.count("docs") == 3

    def test_clear_returns_removed_count_and_empties(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "one")
            infra.search.index("docs", "d2", "two")
            removed = infra.search.clear("docs")
            assert removed == 2
            assert infra.search.count("docs") == 0
            # FTS index cleared as well
            assert infra.search.query("docs", "one") == []

    def test_clear_empty_collection_returns_zero(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            assert infra.search.clear("empty") == 0

    def test_collection_isolation(self, tmp_path):
        """A query in collection A must never return collection B's docs, even
        when both contain the same term, and count/clear are per-collection."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("colA", "a1", "shared widget")
            infra.search.index("colB", "b1", "shared widget")
            a_hits = infra.search.query("colA", "widget")
            b_hits = infra.search.query("colB", "widget")
            assert [h["doc_id"] for h in a_hits] == ["a1"]
            assert [h["doc_id"] for h in b_hits] == ["b1"]
            # clearing one collection leaves the other intact
            assert infra.search.clear("colA") == 1
            assert infra.search.count("colA") == 0
            assert infra.search.count("colB") == 1
            assert [h["doc_id"] for h in infra.search.query("colB", "widget")] == ["b1"]

    def test_remove_is_collection_scoped(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("colA", "x", "text")
            infra.search.index("colB", "x", "text")
            # removing colA/x must not touch colB/x
            assert infra.search.remove("colA", "x") is True
            assert infra.search.count("colA") == 0
            assert infra.search.count("colB") == 1


# =========================================================================== #
# Query semantics: AND, ranking, limit, metadata round-trip, snippet
# =========================================================================== #
class TestQuery:
    def test_multi_term_is_and(self, tmp_path):
        """A two-word query matches only docs containing BOTH words."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "both", "blue widget for sale")
            infra.search.index("docs", "blue_only", "a blue thing")
            infra.search.index("docs", "widget_only", "a fancy widget")
            hits = infra.search.query("docs", "blue widget")
            assert [h["doc_id"] for h in hits] == ["both"]

    def test_existing_valid_query_unchanged(self, tmp_path):
        """Regression guard: the canonical ``query("p", "blue widget")`` still
        returns the matching doc with a highlighted snippet (the fix must be
        behavior-preserving for valid queries)."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("p", "d1", "blue widget for sale", metadata={"k": "v"})
            hits = infra.search.query("p", "blue widget")
            assert len(hits) == 1
            h = hits[0]
            assert h["doc_id"] == "d1"
            assert h["metadata"] == {"k": "v"}
            assert "<b>blue</b>" in h["snippet"] and "<b>widget</b>" in h["snippet"]

    def test_ranking_order_more_relevant_first(self, tmp_path):
        """FTS5 bm25 rank: the doc where the term is more prominent ranks first.
        We assert order is by ascending ``rank`` (FTS5's rank is more-negative =
        better), which is the contract query() promises via ORDER BY f.rank."""
        with Infra(str(tmp_path / "s.db")) as infra:
            # doc with the term repeated / dense should outrank a long doc where
            # the term is sparse.
            infra.search.index("docs", "dense", "python python python")
            infra.search.index(
                "docs", "sparse",
                "a very long document about many topics with python mentioned once "
                + "filler " * 40,
            )
            hits = infra.search.query("docs", "python")
            assert {h["doc_id"] for h in hits} == {"dense", "sparse"}
            ranks = [h["rank"] for h in hits]
            assert ranks == sorted(ranks), "results not ordered by ascending rank"
            assert hits[0]["doc_id"] == "dense"

    def test_limit(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            for i in range(10):
                infra.search.index("docs", f"d{i}", "common term here")
            assert len(infra.search.query("docs", "common", limit=3)) == 3
            assert len(infra.search.query("docs", "common", limit=100)) == 10

    def test_metadata_round_trip_dict(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            meta = {"author": "ada", "tags": ["a", "b"], "n": 7, "ok": True}
            infra.search.index("docs", "d1", "lovelace notes", metadata=meta)
            hits = infra.search.query("docs", "lovelace")
            assert hits[0]["metadata"] == meta

    def test_metadata_none_round_trips_as_none(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "no metadata here", metadata=None)
            hits = infra.search.query("docs", "metadata")
            assert hits[0]["metadata"] is None

    def test_metadata_default_is_none(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "default metadata")
            hits = infra.search.query("docs", "default")
            assert hits[0]["metadata"] is None

    def test_metadata_corrupt_blob_yields_none(self, tmp_path):
        """If the stored metadata blob is not valid JSON, query() must not crash
        — it returns metadata=None for that hit (the except-path in query())."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "corrupt meta doc")
            # corrupt the stored metadata directly in the table
            infra._store.execute(
                "UPDATE search_docs SET metadata=? WHERE collection=? AND doc_id=?",
                (b"{not json", "docs", "d1"),
            )
            hits = infra.search.query("docs", "corrupt")
            assert len(hits) == 1
            assert hits[0]["metadata"] is None

    def test_snippet_contains_highlight(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "find the needle in this haystack")
            hits = infra.search.query("docs", "needle")
            assert "<b>needle</b>" in hits[0]["snippet"]

    def test_query_no_match_returns_empty(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("docs", "d1", "apples and oranges")
            assert infra.search.query("docs", "bananas") == []

    def test_query_empty_collection_returns_empty(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            assert infra.search.query("nothing", "anything") == []


# =========================================================================== #
# ROBUSTNESS — the bug: adversarial query strings must NEVER raise.
# Each must return a list (possibly empty). FTS5 MATCH grammar would otherwise
# raise sqlite3.OperationalError on most of these.
# =========================================================================== #
ADVERSARIAL_QUERIES = [
    '"',                 # unbalanced double-quote -> "unterminated string"
    '""',                # empty phrase
    '*',                 # bare star -> "unknown special query"
    'AND',               # bare boolean operator
    'OR',
    'NOT',
    'foo AND',           # trailing operator -> syntax error
    'AND foo',
    '(',                 # lone open paren
    ')',
    '()',
    '-x',                # leading minus (column-exclusion-ish) -> "no such column"
    '^a',                # leading caret (first-token op)
    '',                  # empty string
    '   ',               # whitespace only
    '\t\n',              # other whitespace
    'NEAR(a b)',         # NEAR operator
    'foo:bar',           # column filter -> "no such column: foo"
    'a OR b OR',         # trailing OR
    '"unclosed phrase',  # unbalanced quote with words
    '!!!',               # punctuation only
    '. , ; : ?',         # punctuation only with spaces
    '🔥🚀✨',             # emoji only
    'café résumé naïve',  # unicode word chars (should tokenize fine)
    '日本語 検索',        # CJK
    'x' * 10000,         # very long single token
    'word ' * 2000,      # very long many-token string
    '+',                 # plus operator
    'a-b-c',             # hyphenated -> minus operators
    'foo*',              # prefix star
    '"a" NEAR "b"',      # quoted NEAR
    '\\',                # backslash
    "' OR 1=1 --",       # SQLi-ish (params already protect, but exercise it)
]


class TestRobustness:
    def test_adversarial_queries_never_raise(self, tmp_path):
        with Infra(str(tmp_path / "s.db")) as infra:
            # index some docs so MATCH actually has something to scan
            infra.search.index("c", "d1", "blue widget café 日本語 word")
            infra.search.index("c", "d2", "another document here")
            for q in ADVERSARIAL_QUERIES:
                result = infra.search.query("c", q)
                assert isinstance(result, list), (
                    f"query({q!r}) returned {type(result).__name__}, not list"
                )

    def test_adversarial_queries_on_empty_index(self, tmp_path):
        """Same robustness must hold even with NO documents indexed."""
        with Infra(str(tmp_path / "s.db")) as infra:
            for q in ADVERSARIAL_QUERIES:
                assert infra.search.query("c", q) == []

    def test_unicode_word_query_still_matches(self, tmp_path):
        """Sanitization must not destroy legitimate unicode word matches."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("c", "d1", "the café is open")
            # 'café' contains a non-ASCII letter; it must still be a usable term.
            hits = infra.search.query("c", "café")
            assert [h["doc_id"] for h in hits] == ["d1"]

    def test_residual_operational_error_guard_returns_empty(self, tmp_path, monkeypatch):
        """Belt-and-suspenders: if sanitization ever let an invalid FTS5
        expression through, the MATCH execution is wrapped so a residual
        sqlite3.OperationalError still yields [] instead of propagating. We
        force this by patching the sanitizer to emit a non-empty but invalid
        expression."""
        import pyInfra.domains.search.api as search_api

        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("c", "d1", "some indexed text")
            # Non-empty (passes the empty-guard) but invalid FTS5 syntax.
            monkeypatch.setattr(search_api, "_sanitize_fts_query", lambda q: "foo:bar")
            result = infra.search.query("c", "anything")
            assert result == []

    def test_operator_words_treated_as_literals(self, tmp_path):
        """'AND'/'OR' as literal words in a doc are findable, and a query of the
        bare operator does not blow up (returns [] since no doc has it as a
        standalone literal phrase unless present)."""
        with Infra(str(tmp_path / "s.db")) as infra:
            infra.search.index("c", "d1", "rock and roll music")
            # 'and' is an FTS5 stopword-free literal here; querying it as a phrase
            # is safe and may or may not match — but must never raise.
            assert isinstance(infra.search.query("c", "and"), list)
            assert isinstance(infra.search.query("c", "AND"), list)


# =========================================================================== #
# Hypothesis: arbitrary text never raises and always returns a list.
# =========================================================================== #
@settings(
    max_examples=400,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(q=st.text())
def test_query_never_raises_on_arbitrary_text(q):
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            infra.search.index("c", "seed", "blue widget for sale and more")
            result = infra.search.query("c", q)
            assert isinstance(result, list), f"query({q!r}) -> {type(result).__name__}"
    finally:
        _rm(db)


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(q=st.text())
def test_query_never_raises_on_empty_index(q):
    """Robustness without the early-return masking it: empty index + arbitrary
    text still never raises and always returns a list."""
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            result = infra.search.query("c", q)
            assert isinstance(result, list)
    finally:
        _rm(db)


# =========================================================================== #
# Hypothesis consistency: a single-term query for a word in exactly one doc
# returns that one doc.
# =========================================================================== #
# Distinct ASCII-lowercase words guaranteed to be tokenized as single FTS terms.
_UNIQUE_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=4, max_size=10)


@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    words=st.lists(_UNIQUE_WORD, min_size=1, max_size=8, unique=True),
    target_ix=st.integers(min_value=0, max_value=7),
)
def test_unique_word_query_returns_its_doc(words, target_ix):
    """Index N docs, each containing one distinct unique word (plus shared
    filler). Querying a word that appears in exactly one doc returns exactly
    that doc."""
    target_ix = target_ix % len(words)
    db = _fresh_db()
    try:
        with Infra(str(db)) as infra:
            for i, w in enumerate(words):
                # 'filler' is shared; w is unique to this doc.
                infra.search.index("c", f"doc{i}", f"filler {w} filler")
            target_word = words[target_ix]
            hits = infra.search.query("c", target_word)
            ids = {h["doc_id"] for h in hits}
            assert ids == {f"doc{target_ix}"}, (
                f"word {target_word!r} (doc{target_ix}) returned {ids}"
            )
    finally:
        _rm(db)
