# FROZEN
"""Real crash / fault-injection durability tests for pyInfra.

Unlike ``tests/test_prod_durability.py`` (which *simulates* a crash by closing
the SQLite handle without flushing), these tests spawn a **real child process**,
let it perform real durable writes, then **forcibly kill it** mid-write with
``proc.kill()``. On Windows that maps to ``TerminateProcess`` -- a forceful,
SIGKILL-equivalent termination with no cleanup, no atexit, no ``close()``,
no flush. We then reopen the database in this process and assert the durability
contract against a *durable journal* the child fsync'd after each acknowledged
write.

The durability contract under test (SQLite WAL, ``synchronous=NORMAL``):

* An **acknowledged STRICT write** (``set(..., durability="strict")`` returned)
  MUST be present after crash + reopen. With WAL + ``synchronous=NORMAL`` a
  committed transaction is only at risk on OS/power loss -- a mere process kill
  cannot lose it. So a process kill MUST preserve every acked strict write.
* After crash + reopen the DB MUST pass ``PRAGMA integrity_check`` (no
  corruption).
* An **EVENTUAL write flushed-and-acked** before the crash must survive; an
  unflushed eventual write MAY be absent (not asserted to survive).

Ground truth comes from ``tests/_crash_child.py``'s journal, which records
exactly what was acked (and fsyncs each record), so "missing acked strict write"
or "integrity failure" is a *real* durability bug, reported with a reproducing
seed -- never papered over by relaxing an assertion.

Run:  python -m pytest tests/test_crash_injection.py -q -s
"""

from __future__ import annotations

import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

try:
    from helpers import temp_folder  # noqa: F401 (kept for parity with suite)
except ImportError:
    from tests.helpers import temp_folder  # noqa: F401

from pyInfra import Infra


# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #
N_CYCLES = int(os.environ.get("CRASH_CYCLES", "30"))   # default N = 30
KILL_DELAY_MIN_MS = 50
KILL_DELAY_MAX_MS = 400
CHILD_MAX_WRITES = 100_000          # bound so an un-killed child still terminates
EVENTUAL_EVERY = 3
FLUSH_EVERY = 5
READY_TIMEOUT_S = 30.0              # generous: covers cold import on slow CI
BASE_SEED = int(os.environ.get("CRASH_SEED", "1337"))

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
_CHILD = Path(__file__).resolve().parent / "_crash_child.py"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _child_env() -> dict:
    """Environment for the child: ensure ``src`` is importable as ``pyInfra``."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [str(_SRC_DIR)] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _wait_for_ready(journal_path: Path, proc: subprocess.Popen, timeout: float) -> bool:
    """Block until the child writes its ``ready`` marker, or it dies / times out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if journal_path.exists():
            try:
                first = journal_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                first = []
            if first and first[0].strip() == "ready":
                return True
        if proc.poll() is not None:
            # Child exited before signalling ready -- let caller decide.
            return journal_path.exists() and "ready" in journal_path.read_text(
                encoding="utf-8"
            )
        time.sleep(0.005)
    return False


def _count_acked_strict(journal_path: Path) -> int:
    """Cheap count of journaled ``strict`` records currently on disk."""
    if not journal_path.exists():
        return 0
    n = 0
    try:
        for line in journal_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("strict "):
                n += 1
    except OSError:
        return 0
    return n


def _wait_for_acked_strict(
    journal_path: Path, proc: subprocess.Popen, minimum: int, timeout: float
) -> int:
    """Block until at least ``minimum`` strict writes are journaled (acked).

    Guarantees the subsequent kill lands *after* the child has produced real
    acknowledged strict writes, so the durability contract is genuinely
    exercised even when the child's first write lags behind a cold import.
    The kill is still mid-stream: the child loops up to ``CHILD_MAX_WRITES``.
    Returns the count observed (which may be < minimum if the child exited).
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        count = _count_acked_strict(journal_path)
        if count >= minimum:
            return count
        if proc.poll() is not None:
            return _count_acked_strict(journal_path)
        time.sleep(0.002)
    return _count_acked_strict(journal_path)


def _parse_journal(journal_path: Path):
    """Parse the child's durable journal into ground-truth structures.

    Returns ``(strict, eventual, flush_high_water)`` where:
      * ``strict``  : dict[int, str]  acked strict index -> value
      * ``eventual``: dict[int, str]  issued eventual index -> value
      * ``flush_high_water``: int     largest strict index ``i`` such that a
                                       ``flush@i`` marker was journaled, else -1.
    """
    strict: dict[int, str] = {}
    eventual: dict[int, str] = {}
    flush_high_water = -1
    if not journal_path.exists():
        return strict, eventual, flush_high_water
    for raw in journal_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line == "ready":
            continue
        if line.startswith("flush@"):
            try:
                n = int(line.split("@", 1)[1])
            except ValueError:
                continue
            flush_high_water = max(flush_high_water, n)
            continue
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        kind, idx_s, value = parts
        try:
            idx = int(idx_s)
        except ValueError:
            continue
        if kind == "strict":
            strict[idx] = value
        elif kind == "eventual":
            eventual[idx] = value
    return strict, eventual, flush_high_water


def _integrity_check(db_path: str) -> str:
    """Run ``PRAGMA integrity_check`` on a *separate* stdlib connection."""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def _run_crash_cycle(workdir: Path, namespace: str, seed: int):
    """Spawn the child, kill it mid-write, and return the parsed ground truth.

    Returns ``(db_path, strict, eventual, flush_high_water, was_killed)``.
    """
    rng = random.Random(seed)
    db_path = workdir / "db"
    journal_path = workdir / "journal.txt"

    proc = subprocess.Popen(
        [
            sys.executable,
            str(_CHILD),
            str(db_path),
            str(journal_path),
            namespace,
            str(CHILD_MAX_WRITES),
            str(EVENTUAL_EVERY),
            str(FLUSH_EVERY),
        ],
        cwd=str(_REPO_ROOT),
        env=_child_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    ready = _wait_for_ready(journal_path, proc, READY_TIMEOUT_S)
    if not ready and proc.poll() is None:
        proc.kill()
        proc.wait(timeout=10)
        pytest.fail(f"child never became ready within {READY_TIMEOUT_S}s (seed={seed})")

    # Ensure the cycle is non-degenerate: wait until the child has acked at least
    # one strict write, so the kill genuinely exercises the durability contract.
    # This does NOT relax the contract -- it only guarantees there is acked work
    # to verify (an empty cycle proves nothing). The kill is still mid-stream:
    # the child loops up to CHILD_MAX_WRITES, so plenty remains unwritten.
    _wait_for_acked_strict(journal_path, proc, minimum=1, timeout=READY_TIMEOUT_S)

    # Now let the child get further into the stream, then kill it forcefully at a
    # randomized offset so the kill lands at varied, unpredictable points.
    delay_ms = rng.randint(KILL_DELAY_MIN_MS, KILL_DELAY_MAX_MS)
    time.sleep(delay_ms / 1000.0)

    was_killed = False
    if proc.poll() is None:
        proc.kill()  # Windows: TerminateProcess -- forceful, no cleanup.
        was_killed = True
    proc.wait(timeout=10)

    strict, eventual, flush_high_water = _parse_journal(journal_path)
    return str(db_path), strict, eventual, flush_high_water, was_killed


def _cycle_workdir(root: Path, cycle: int) -> Path:
    d = root / f"cycle_{cycle:03d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
def test_strict_survives_process_kill():
    """For N cycles: real process kill mid-write, then reopen and verify that
    EVERY acknowledged strict write survived, integrity is intact, and every
    flushed-and-acked eventual write survived too.
    """
    cycles_run = 0
    cycles_with_acked_strict = 0
    cycles_killed = 0
    empty_cycles: list[int] = []
    violations: list[str] = []

    with temp_folder() as folder:
        root = Path(folder)
        for cycle in range(N_CYCLES):
            seed = BASE_SEED + cycle
            workdir = _cycle_workdir(root, cycle)
            ns = f"crash{cycle}"
            db_path, strict, eventual, flush_hw, was_killed = _run_crash_cycle(
                workdir, ns, seed
            )
            cycles_run += 1
            if was_killed:
                cycles_killed += 1

            # Guard against a degenerate cycle where the child was killed before
            # it acked any strict write: that proves nothing about durability,
            # so skip it (documented) -- we do NOT relax the durability check.
            if not strict:
                empty_cycles.append(cycle)
                continue
            cycles_with_acked_strict += 1

            # (a) No corruption after an abrupt kill.
            integ = _integrity_check(db_path)
            if integ != "ok":
                violations.append(
                    f"[cycle {cycle} seed {seed}] integrity_check='{integ}' "
                    f"(expected 'ok')"
                )
                continue  # corrupted DB: don't trust further reads this cycle

            # Reopen via the real library (this triggers WAL recovery).
            infra = Infra(db_path)
            try:
                # (b) Every acked STRICT write MUST be present & correct.
                for idx, expected in sorted(strict.items()):
                    got = infra.kv.get(ns, f"k{idx}")
                    if got != expected:
                        violations.append(
                            f"[cycle {cycle} seed {seed}] acked STRICT k{idx} "
                            f"expected {expected!r} got {got!r} "
                            f"(killed={was_killed}, acked_strict={len(strict)}, "
                            f"flush_hw={flush_hw})"
                        )

                # (c) Every eventual key flushed-and-acked before the crash MUST
                #     survive. An eventual e{i} is durable iff some flush@n with
                #     n >= i was journaled (flush persists all dirty writes).
                for idx, expected in sorted(eventual.items()):
                    if flush_hw >= idx:
                        got = infra.kv.get(ns, f"e{idx}")
                        if got != expected:
                            violations.append(
                                f"[cycle {cycle} seed {seed}] flushed EVENTUAL "
                                f"e{idx} expected {expected!r} got {got!r} "
                                f"(flush_hw={flush_hw})"
                            )
                    # else: unflushed eventual MAY be absent -- not asserted.
            finally:
                infra.close()

    # Report stats to -s capture before any failure.
    print(
        f"\n[strict_survives_process_kill] cycles_run={cycles_run} "
        f"killed={cycles_killed} with_acked_strict={cycles_with_acked_strict} "
        f"empty_cycles={empty_cycles}"
    )

    assert not violations, (
        "DURABILITY VIOLATION(S) -- acked writes lost or DB corrupted after a "
        "real process kill:\n" + "\n".join(violations)
    )
    # Make sure the test actually exercised the contract on real data.
    assert cycles_with_acked_strict >= 1, (
        "No cycle acked a strict write before the kill; the durability contract "
        f"was never exercised (empty_cycles={empty_cycles}). "
        "Increase KILL_DELAY_MIN_MS or CHILD readiness window."
    )


def test_wal_recovery_after_kill():
    """A ``-wal`` file must exist mid-run (writes are going through WAL), and
    reopening after a forceful kill must recover/checkpoint cleanly with data
    intact.
    """
    with temp_folder() as folder:
        root = Path(folder)
        workdir = _cycle_workdir(root, 0)
        db_path = workdir / "db"
        journal_path = workdir / "journal.txt"
        ns = "walrec"

        proc = subprocess.Popen(
            [
                sys.executable,
                str(_CHILD),
                str(db_path),
                str(journal_path),
                ns,
                str(CHILD_MAX_WRITES),
                str(EVENTUAL_EVERY),
                str(FLUSH_EVERY),
            ],
            cwd=str(_REPO_ROOT),
            env=_child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = _wait_for_ready(journal_path, proc, READY_TIMEOUT_S)
            assert ready, "child never became ready"

            # Wait for real acked strict writes before inspecting/killing, so the
            # WAL genuinely holds committed frames (not just an empty header).
            acked = _wait_for_acked_strict(
                journal_path, proc, minimum=3, timeout=READY_TIMEOUT_S
            )
            assert acked >= 1, "child acked no strict writes before kill (timing)"

            # Confirm a non-empty -wal file exists mid-run: the durable strict
            # writes live there pre-checkpoint (synchronous=NORMAL WAL).
            wal_path = Path(str(db_path) + "-wal")
            assert wal_path.exists() and wal_path.stat().st_size > 0, (
                "no non-empty -wal file appeared mid-run"
            )
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)

        strict, _eventual, _flush_hw = _parse_journal(journal_path)
        assert strict, "child acked no strict writes before kill (timing); rerun"

        # Integrity intact after the forceful kill.
        assert _integrity_check(str(db_path)) == "ok"

        # Reopen -> recovers the WAL; data is intact.
        infra = Infra(str(db_path))
        try:
            for idx, expected in sorted(strict.items()):
                assert infra.kv.get(ns, f"k{idx}") == expected, (
                    f"strict k{idx} lost after WAL recovery"
                )
            # Explicit checkpoint must succeed and integrity still ok.
            infra.checkpoint_wal("TRUNCATE")
        finally:
            infra.close()

        assert _integrity_check(str(db_path)) == "ok", (
            "integrity failed after checkpoint"
        )


def test_corrupt_wal_tail_is_handled():
    """Corrupt the *tail* of a ``-wal`` file, reopen, and assert SQLite never
    serves silently-corrupted data: it must either recover cleanly (committed
    prefix intact, integrity ok) OR raise a clear error -- but never report
    ``integrity_check == ok`` while returning wrong values.

    WAL format: a 32-byte header, then 24-byte frame headers each carrying a
    per-frame salt + cumulative checksum. SQLite recovers frames up to the first
    that fails its checksum and ignores the rest -- so flipping bytes in the WAL
    tail should make SQLite drop the damaged trailing frame(s) (treated as not
    durably committed), not corrupt the committed prefix and never serve wrong
    data.

    We obtain a *live, un-checkpointed* WAL the realistic way: spawn the real
    crash child and kill it. A forcefully-killed process never checkpoints, so it
    leaves a large populated ``-wal`` with genuine committed frames -- exactly the
    on-disk state a real crash produces. (A clean ``close()`` would checkpoint
    the WAL away, which is why we don't build the fixture that way.)
    """
    with temp_folder() as folder:
        root = Path(folder)
        workdir = _cycle_workdir(root, 0)
        ns = "waltail"
        # Reuse the real-crash machinery to leave a populated -wal on disk.
        db_path, strict, _eventual, _flush_hw, was_killed = _run_crash_cycle(
            workdir, ns, BASE_SEED + 9999
        )
        wal_path = Path(db_path + "-wal")

        if not was_killed or not strict:
            pytest.skip(
                "child was not killed mid-write or acked no strict writes "
                "(timing); cannot stage a WAL-tail-corruption fixture this run."
            )
        if not (wal_path.exists() and wal_path.stat().st_size > 32):
            pytest.skip(
                "no populated -wal survived the kill on this platform/SQLite "
                "build (it was checkpointed away); the WAL-tail-corruption "
                "scenario is not reproducible here without a live "
                "un-checkpointed WAL, so we skip rather than fake it."
            )

        # Ground truth: the genuine committed value for any key is "s-<idx>"
        # (the child's deterministic scheme), and the journal tells us exactly
        # which strict indices were acked.
        def expected_value(idx: int) -> str:
            return f"s-{idx}"

        # Flip the last 16 bytes of the WAL tail -- this damages the final
        # frame's checksum/payload so recovery must reject it (and anything after).
        data = bytearray(wal_path.read_bytes())
        for off in range(len(data) - 16, len(data)):
            data[off] ^= 0xFF
        wal_path.write_bytes(bytes(data))

        # Reopen via the REAL library (this drives WAL recovery on open). Either
        # it raises a clear error, or it recovers; in the recover case
        # integrity_check must be 'ok' AND every value served must be genuine.
        served_wrong_while_ok: list[str] = []
        recovered = False
        raised: Exception | None = None
        try:
            infra = Infra(db_path)
            try:
                integ = _integrity_check(db_path)
                if integ == "ok":
                    recovered = True
                    # Check every acked strict key: a key may legitimately be
                    # absent (its frame was the dropped tail), but if present it
                    # MUST hold the genuine committed value -- never a wrong one.
                    for idx in sorted(strict):
                        got = infra.kv.get(ns, f"k{idx}")
                        if got is not None and got != expected_value(idx):
                            served_wrong_while_ok.append(
                                f"k{idx}={got!r} (expected "
                                f"{expected_value(idx)!r})"
                            )
                else:
                    # integrity_check itself flagged corruption -> loud, not silent.
                    raised = sqlite3.DatabaseError(
                        f"integrity_check reported: {integ}"
                    )
            finally:
                infra.close()
        except sqlite3.DatabaseError as exc:
            raised = exc  # a clear, loud error is an acceptable outcome.

        assert raised is not None or recovered, (
            "reopen after WAL-tail corruption neither recovered cleanly nor "
            "raised a clear error"
        )
        assert not served_wrong_while_ok, (
            "SILENT CORRUPTION: integrity_check reported 'ok' but wrong values "
            "were served after WAL-tail corruption: "
            + ", ".join(served_wrong_while_ok)
        )


@pytest.mark.skip(
    reason=(
        "Disk-full fault injection is not reliably reproducible on Windows from "
        "user space: there is no portable, side-effect-free way to make ENOSPC "
        "happen for a single SQLite write without a dedicated small filesystem / "
        "quota (no tmpfs size cap, no loopback mount, no FUSE failure shim "
        "available here). Faking it (e.g. monkeypatching os.write) would not "
        "exercise SQLite's real ENOSPC handling, so we skip rather than assert a "
        "fabricated guarantee. STRICT-write durability under abrupt termination "
        "is covered by the real-process-kill tests above."
    )
)
def test_disk_full_is_handled():
    raise AssertionError("skipped")
