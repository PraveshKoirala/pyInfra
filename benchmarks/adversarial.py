r"""Adversarial checks for pyInfra safety rails."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from uuid import uuid4

from pyInfra import Infra
from pyInfra.errors import BackpressureError, IdempotencyConflict


def fresh_db(label: str = "adversarial") -> Path:
    folder = Path(".bench")
    folder.mkdir(exist_ok=True)
    db = folder / f"{label}-{uuid4().hex}.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{db}{suffix}")
        if path.exists():
            path.unlink()
    return db


def expect_error(name: str, func, exc_type: type[Exception]) -> dict[str, object]:
    try:
        func()
    except exc_type as exc:
        return {"name": name, "passed": True, "error": type(exc).__name__}
    except Exception as exc:
        return {"name": name, "passed": False, "error": repr(exc)}
    return {"name": name, "passed": False, "error": "no error raised"}


def run() -> dict[str, object]:
    db = fresh_db()
    infra = Infra(str(db), max_payload_bytes=32, max_queue_depth=2, max_outbox_pending=2)
    results: list[dict[str, object]] = []

    results.append(expect_error("huge_kv_payload", lambda: infra.kv.set("x", "large", {"v": "x" * 100}), BackpressureError))

    infra.jobs.enqueue("q", "t", {"n": 1})
    infra.jobs.enqueue("q", "t", {"n": 2})
    results.append(expect_error("queue_depth_limit", lambda: infra.jobs.enqueue("q", "t", {"n": 3}), BackpressureError))

    infra.outbox.enqueue("kind", {"n": 1})
    infra.outbox.enqueue("kind", {"n": 2})
    results.append(expect_error("outbox_pending_limit", lambda: infra.outbox.enqueue("kind", {"n": 3}), BackpressureError))

    infra.idempotency.reserve("checkout", "req", fingerprint="a")
    results.append(
        expect_error(
            "idempotency_fingerprint_conflict",
            lambda: infra.idempotency.reserve("checkout", "req", fingerprint="b"),
            IdempotencyConflict,
        )
    )

    storm = Infra(str(fresh_db("storm")))
    storm.scheduler.every("storm", "1s", "noop", queue="storm", misfire_policy="catch_up_all")
    storm.scheduler._schedules["storm"] = storm.scheduler.get("storm").with_changes(next_run_at=0)
    count = storm.scheduler.tick(now=60_000)
    results.append({"name": "scheduler_catch_up_storm", "passed": count == 61, "count": count})
    storm.close()

    import_source = Infra(str(fresh_db("import-source")))
    job_id = import_source.jobs.enqueue("import", "duplicate", {"ok": True})
    export_path = Path(".bench") / "adversarial-jobs.jsonl"
    import_source.export("jobs", str(export_path))
    results.append(expect_error("import_conflict", lambda: import_source.import_records("jobs", str(export_path)), ValueError))
    import_source.close()

    corrupt_path = Path(".bench") / "corrupt.jsonl"
    corrupt_path.write_text("{not-json}\n", encoding="utf-8")
    results.append(expect_error("corrupt_jsonl", lambda: infra.import_records("jobs", str(corrupt_path)), json.JSONDecodeError))

    infra.close()
    return {
        "passed": all(item["passed"] for item in results),
        "checks": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report")
    args = parser.parse_args()
    result = run()
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
