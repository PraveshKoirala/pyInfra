"""Run CrossHair concolic checking over formal/concolic/contracts.py and capture
its output verbatim.

This invokes::

    python -m crosshair check formal/concolic/contracts.py

CrossHair symbolically executes each contracted function and reports any concrete
input that violates a post-condition. We print its stdout/stderr verbatim and
exit with crosshair's exit code (0 = no contract violations found).

If crosshair fails to run on this interpreter (e.g. an unsupported Python), we
report the EXACT failure honestly and exit nonzero -- we never fabricate a pass.
The contracts file and this runner remain runnable on a supported interpreter.
"""

from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TARGET = os.path.join("formal", "concolic", "contracts.py")


def main() -> int:
    print(f"Python: {sys.version}")
    print(f"Target: {TARGET}")
    # Probe import first so we can report cleanly if crosshair is missing.
    try:
        import crosshair  # noqa: F401

        print(f"crosshair-tool imported OK (version {getattr(crosshair, '__version__', '?')})")
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"crosshair import FAILED: {exc!r}")
        print("Install with: python -m pip install crosshair-tool")
        return 2

    cmd = [
        sys.executable, "-m", "crosshair", "check",
        "--report_all",                     # show results for every postcondition
        "--per_condition_timeout", "8",
        TARGET,
    ]
    print("Running:", " ".join(cmd))
    print("-" * 70)
    try:
        proc = subprocess.run(
            cmd, cwd=REPO, capture_output=True, text=True, timeout=600
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover
        print(f"crosshair TIMED OUT after {exc.timeout}s")
        return 3
    except Exception as exc:  # pragma: no cover
        print(f"crosshair invocation FAILED: {exc!r}")
        return 4

    print("STDOUT:")
    print(proc.stdout if proc.stdout else "(empty)")
    print("STDERR:")
    print(proc.stderr if proc.stderr else "(empty)")
    print("-" * 70)
    print(f"crosshair exit code = {proc.returncode}")
    if proc.returncode == 0:
        print("RESULT: no contract violations found (all post-conditions held).")
    else:
        print("RESULT: crosshair reported issues or could not complete -- see output above.")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
