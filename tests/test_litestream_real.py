# FROZEN
"""Real end-to-end LiteStream tests against the actual litestream binary.

Unlike ``tests/test_litestream.py`` (which mocks all subprocess calls), these
tests drive pyInfra's OWN code paths against the REAL litestream binary
(verified: v0.5.12). They exercise the portable *file-replica* mode added to
work around litestream's broken positional ``file://`` URL on Windows.

The binary is resolved (in order) from:
  1. ``$LITESTREAM_BINARY``
  2. ``<repo>/.tools/litestream.exe``
  3. ``shutil.which("litestream")``
If none is found the whole module is skipped, so CI without the binary still
passes.

Run:  python -m pytest tests/test_litestream_real.py -q -s
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

import pytest

from pyInfra import Infra, LitestreamConfig

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_binary() -> str | None:
    """Resolve the litestream binary path, or None if unavailable."""
    env = os.environ.get("LITESTREAM_BINARY")
    if env and Path(env).is_file():
        return env
    bundled = _REPO_ROOT / ".tools" / "litestream.exe"
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("litestream")
    if found:
        return found
    return None


_BINARY = _resolve_binary()

pytestmark = pytest.mark.skipif(
    _BINARY is None,
    reason=(
        "litestream binary not found (set LITESTREAM_BINARY, place "
        ".tools/litestream.exe, or install litestream on PATH)"
    ),
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _work_dir() -> Path:
    """Project-local writable working dir (mirrors tests/helpers.temp_folder)."""
    d = _REPO_ROOT / ".testdata" / ("ls_real_" + uuid4().hex)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _replica_populated(replica_dir: Path) -> bool:
    """True once litestream has written generation/snapshot data to the replica."""
    if not replica_dir.exists():
        return False
    for _root, _dirs, files in os.walk(replica_dir):
        for f in files:
            # litestream writes snapshot/wal segment files under generations/.
            if f.endswith((".lz4", ".snapshot.lz4")) or "snapshot" in f:
                return True
        # Any non-empty file at all is enough signal it started replicating.
        if files:
            return True
    return False


def _wait_until(predicate, timeout: float, interval: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _delete_db_files(db_path: Path) -> None:
    """Remove the SQLite db and its WAL/SHM sidecars (no shell)."""
    for ext in ("", "-wal", "-shm"):
        p = Path(str(db_path) + ext)
        if p.exists():
            p.unlink()


def _integrity_ok(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
def test_real_replicate_restore_cycle_file_replica():
    """Full real cycle through pyInfra's own code: replicate -> delete -> restore.

    Uses a local *file* replica (portable file-replica config mode). No mocks:
    this drives the real litestream binary via Infra.start_litestream() and
    restore_if_needed().
    """
    assert _BINARY is not None
    work = _work_dir()
    try:
        db_path = work / "app.db"
        replica_dir = work / "replica"
        replica_dir.mkdir(parents=True, exist_ok=True)

        n_rows = 60
        ns = "real"

        # --- Phase 1: replicate real writes to the file replica ---------------
        infra = Infra(
            str(db_path),
            litestream=LitestreamConfig(
                replica_url=str(replica_dir),
                binary=_BINARY,
                auto_start=False,
                restore_if_missing=False,
            ),
        )
        try:
            infra.start_litestream()
            assert infra.litestream_status()["running"] is True

            for i in range(n_rows):
                infra.kv.set(ns, f"k{i}", f"val{i}", durability="strict")
            # also exercise the docs domain a little
            infra.docs.insert("realdocs", {"_id": "d1", "n": 1})

            # Wait until litestream has actually written data to the replica.
            assert _wait_until(
                lambda: _replica_populated(replica_dir), timeout=30.0
            ), "replica directory was never populated by litestream"
            # Give it a beat to flush the latest WAL frames to the replica.
            time.sleep(1.0)
        finally:
            infra.stop_litestream()
            infra.close()

        # --- Phase 2: destroy the local db ------------------------------------
        _delete_db_files(db_path)
        assert not db_path.exists()

        # --- Phase 3: restore through pyInfra's restore_if_needed() -----------
        infra2 = Infra(
            str(db_path),
            litestream=LitestreamConfig(
                replica_url=str(replica_dir),
                binary=_BINARY,
                auto_start=False,
                restore_if_missing=True,
            ),
        )
        try:
            assert db_path.exists(), "restore did not recreate the db file"
            # Data survival: every written row must be present.
            missing = [
                i
                for i in range(n_rows)
                if infra2.kv.get(ns, f"k{i}") != f"val{i}"
            ]
            assert not missing, f"rows lost after restore: {missing[:10]} ..."

            doc = infra2.docs.get("realdocs", "d1")
            assert doc is not None and doc.get("n") == 1, "doc lost after restore"
        finally:
            infra2.close()

        # Integrity intact after the real restore.
        assert _integrity_ok(db_path) == "ok"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_status_reports_running():
    """start_litestream -> running True with a pid; stop -> running False."""
    assert _BINARY is not None
    work = _work_dir()
    try:
        db_path = work / "app.db"
        replica_dir = work / "replica"
        replica_dir.mkdir(parents=True, exist_ok=True)

        infra = Infra(
            str(db_path),
            litestream=LitestreamConfig(
                replica_url=str(replica_dir),
                binary=_BINARY,
                auto_start=False,
                restore_if_missing=False,
            ),
        )
        try:
            infra.kv.set("s", "k", "v", durability="strict")
            infra.start_litestream()
            status = infra.litestream_status()
            assert status["running"] is True
            assert isinstance(status["pid"], int) and status["pid"] > 0

            infra.stop_litestream()
            assert infra.litestream_status()["running"] is False
        finally:
            infra.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_restore_skipped_when_db_present():
    """restore_if_missing=True but db exists -> restore_if_needed() is a no-op."""
    assert _BINARY is not None
    work = _work_dir()
    try:
        db_path = work / "app.db"
        replica_dir = work / "replica"
        replica_dir.mkdir(parents=True, exist_ok=True)

        # Create a db with real data first (no litestream involved yet).
        seed = Infra(str(db_path))
        try:
            seed.kv.set("keep", "k", "original", durability="strict")
        finally:
            seed.close()
        assert db_path.exists()

        # Now open with restore_if_missing=True. Since the db is present, the
        # restore path must NOT run / must not overwrite the existing data.
        from pyInfra.litestream import LitestreamProcess

        cfg = LitestreamConfig(
            replica_url=str(replica_dir),
            binary=_BINARY,
            restore_if_missing=True,
            auto_start=False,
        )
        proc = LitestreamProcess(str(db_path), cfg)
        assert proc.restore_if_needed() is False  # skipped, db present

        # Data is untouched.
        infra = Infra(
            str(db_path),
            litestream=LitestreamConfig(
                replica_url=str(replica_dir),
                binary=_BINARY,
                restore_if_missing=True,
                auto_start=False,
            ),
        )
        try:
            assert infra.kv.get("keep", "k") == "original"
        finally:
            infra.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
