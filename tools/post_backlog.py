"""Post docs/backlog/*.md to GitHub as issues, in filename order.

Each file: YAML-ish frontmatter (title, labels, milestone) + markdown body.
Idempotence: refuses to run if the repo already has issues (this script is for
seeding a fresh tracker, not syncing). Requires an authenticated `gh` CLI.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = "PraveshKoirala/pyInfra"
BACKLOG = Path(__file__).resolve().parent.parent / "docs" / "backlog"

LABELS = {
    "meta": ("6f42c1", "Process/protocol — read before contributing"),
    "agent-guidance": ("0e8a16", "Extra guardrails for autonomous contributors"),
    "epic": ("3e4b9e", "Tracking issue for a multi-issue effort"),
    "sidecar": ("1d76db", "Multiprocess sidecar harness"),
    "needs-council": ("b60205", "Design doc + 3-reviewer sign-off before code"),
    "formal-methods": ("5319e7", "Touches or extends the Z3 formal suite"),
    "hardening": ("d93f0b", "Operational robustness"),
    "api-stability": ("fbca04", "1.0 API surface and compatibility"),
    "new-domain": ("0052cc", "A new infra.* domain (full rigor loop)"),
    "release": ("c2e0c6", "Packaging, publishing, community"),
}

MILESTONES = [
    "Multiprocess sidecar",
    "1.0 readiness",
    "Operational hardening",
    "Domain completeness",
]


def gh() -> str:
    exe = shutil.which("gh") or r"C:\Program Files\GitHub CLI\gh.exe"
    if not Path(exe).exists():
        sys.exit("gh CLI not found")
    return exe


def run(args: list[str], ok_codes: tuple[int, ...] = (0,)) -> str:
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode not in ok_codes:
        sys.exit(f"FAILED ({proc.returncode}): {' '.join(args[:6])}...\n{proc.stderr}")
    return proc.stdout


def parse(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    if not match:
        sys.exit(f"{path.name}: missing frontmatter")
    meta: dict = {"body": match.group(2).strip()}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip().strip('"')
    return meta


def main() -> None:
    exe = gh()

    existing = run([exe, "issue", "list", "--repo", REPO, "--state", "all",
                    "--limit", "1", "--json", "number"])
    if existing.strip() not in ("", "[]"):
        sys.exit("Repo already has issues — refusing to seed twice.")

    for name, (color, desc) in LABELS.items():
        run([exe, "api", f"repos/{REPO}/labels", "-f", f"name={name}",
             "-f", f"color={color}", "-f", f"description={desc}"], ok_codes=(0, 1))

    for title in MILESTONES:
        run([exe, "api", f"repos/{REPO}/milestones", "-f", f"title={title}"],
            ok_codes=(0, 1))

    for path in sorted(BACKLOG.glob("*.md")):
        meta = parse(path)
        args = [exe, "issue", "create", "--repo", REPO,
                "--title", meta["title"], "--body", meta["body"]]
        for label in [x.strip() for x in meta.get("labels", "").split(",") if x.strip()]:
            args += ["--label", label]
        milestone = meta.get("milestone", "none")
        if milestone and milestone != "none":
            args += ["--milestone", milestone]
        url = run(args).strip()
        print(f"{path.name} -> {url}")
        time.sleep(2)  # stay clear of secondary rate limits


if __name__ == "__main__":
    main()
