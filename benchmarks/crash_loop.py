"""Repeat crash matrix runs and summarize pass rate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from capacity import run_crash_check


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--report")
    args = parser.parse_args()

    failures = []
    results = []
    for index in range(args.runs):
        result = run_crash_check()
        results.append(result)
        for mode, checks in result.items():
            for name, value in checks.items():
                if name == "claimed_job_requeued" and mode != "claimed":
                    continue
                if name == "claimed_outbox_requeued" and mode != "claimed":
                    continue
                if name == "eventual_kv_survived" and mode == "unflushed":
                    if value is not False:
                        failures.append({"run": index, "mode": mode, "check": name, "value": value})
                    continue
                if value not in (True, "ok"):
                    failures.append({"run": index, "mode": mode, "check": name, "value": value})

    summary = {"runs": args.runs, "failures": failures, "passed": not failures, "results": results}
    text = json.dumps(summary, indent=2, sort_keys=True)
    print(text)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
