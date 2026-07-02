"""Crash-injection child process for tests/test_crash_injection.py.

This program is spawned by the parent test, then *forcibly killed* mid-run
(``proc.kill()`` -> ``TerminateProcess`` on Windows, SIGKILL-equivalent). Its
job is to do real durable work and to leave behind a *durable journal* recording
exactly which writes were acknowledged before the kill, so the parent can assert
the durability contract against ground truth rather than guesswork.

Protocol
--------
- argv[1] = db_path        (SQLite database file)
- argv[2] = journal_path   (append-only file this process fsyncs after each ack)
- argv[3] = namespace      (KV namespace to write into)
- argv[4] = max_writes     (bound, in case we are never killed)
- argv[5] = eventual_every (interleave an EVENTUAL write every N strict writes)
- argv[6] = flush_every    (call flush() every N strict writes)

Journal line formats (one per line, newline-terminated, fsync'd):
- ``strict <i> <value>``   an acknowledged STRICT write of key ``k{i}``
- ``eventual <i> <value>`` an EVENTUAL write that has been issued (memory only)
- ``flush@<n>``            ``infra.flush()`` returned after the n-th strict write

Value scheme is deterministic and self-describing so the parent can recompute
the expected value for any index without parsing it out of the journal:
    strict key   k{i}   -> value  "s-{i}"
    eventual key e{i}   -> value  "e-{i}"

The journal is the source of truth for "what was acked". We open it unbuffered
and ``os.fsync`` after every record, so a record present in the journal means
the corresponding library call had already *returned* before the crash.
"""

from __future__ import annotations

import os
import sys
import time


def _journal_writer(path: str):
    # Line-buffered text would still sit in the C stdlib buffer; we want bytes +
    # explicit fsync so a journaled record is genuinely on disk before we move on.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)

    def write(line: str) -> None:
        os.write(fd, (line + "\n").encode("utf-8"))
        os.fsync(fd)

    return write


def main() -> int:
    db_path = sys.argv[1]
    journal_path = sys.argv[2]
    namespace = sys.argv[3]
    max_writes = int(sys.argv[4])
    eventual_every = int(sys.argv[5]) if len(sys.argv) > 5 else 3
    flush_every = int(sys.argv[6]) if len(sys.argv) > 6 else 5

    journal = _journal_writer(journal_path)

    # Imported here so any import cost happens before the parent starts its
    # randomized kill timer (the parent waits for a readiness marker).
    from pyInfra import Infra

    infra = Infra(db_path)

    # Signal readiness: the DB is open and we are about to start writing. The
    # parent waits for this marker before arming its kill timer so that every
    # cycle has a fair chance to ack >= 1 strict write.
    journal("ready")

    i = 0
    eventual_pending = 0
    try:
        while i < max_writes:
            # --- STRICT write: must survive a process kill once it returns. ---
            value = f"s-{i}"
            infra.kv.set(namespace, f"k{i}", value, durability="strict")
            # set() has returned -> the write is acknowledged and (per WAL +
            # synchronous=NORMAL) committed. Record that fact durably.
            journal(f"strict {i} {value}")

            # --- Interleave an EVENTUAL write (memory only until flush). ---
            if eventual_every > 0 and i % eventual_every == 0:
                evalue = f"e-{i}"
                infra.kv.set(namespace, f"e{i}", evalue)  # default = eventual
                journal(f"eventual {i} {evalue}")
                eventual_pending += 1

            # --- Occasionally flush eventual writes and journal the marker. ---
            if flush_every > 0 and i > 0 and i % flush_every == 0 and eventual_pending:
                infra.flush()
                # flush() returned -> all eventual writes issued *so far* are now
                # committed in SQLite. Mark the high-water strict index.
                journal(f"flush@{i}")
                eventual_pending = 0

            i += 1
            # Tiny sleep keeps the loop from finishing before the randomized kill
            # window, so the kill lands mid-stream where it is interesting.
            time.sleep(0.002)
    finally:
        # If we reach max_writes without being killed, close cleanly so the run
        # is still a valid (if less dramatic) durability sample.
        try:
            infra.close()
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
