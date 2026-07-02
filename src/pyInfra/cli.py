"""Small operational CLI for pyInfra databases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .infra import Infra


def print_json(value: object) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(prog="pyinfra-rt")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("health", "verify", "snapshot"):
        command = sub.add_parser(name)
        command.add_argument("db")

    backup = sub.add_parser("backup")
    backup.add_argument("db")
    backup.add_argument("path")

    export = sub.add_parser("export")
    export.add_argument("db")
    export.add_argument("domain")
    export.add_argument("path")

    imp = sub.add_parser("import")
    imp.add_argument("db")
    imp.add_argument("domain")
    imp.add_argument("path")
    imp.add_argument("--mode", choices=["insert", "upsert", "replace"], default="insert")

    prune = sub.add_parser("prune")
    prune.add_argument("db")
    prune.add_argument("--older-than", required=True)
    prune.add_argument("--domain", default="all")

    args = parser.parse_args()
    infra = Infra(args.db)
    try:
        if args.command == "health":
            print_json(infra.health())
        elif args.command == "verify":
            print_json(infra.verify())
        elif args.command == "snapshot":
            print_json(infra.admin.snapshot())
        elif args.command == "backup":
            infra.backup(args.path)
            print_json({"backup": str(Path(args.path)), "status": "ok"})
        elif args.command == "export":
            count = infra.export(args.domain, args.path)
            print_json({"domain": args.domain, "path": args.path, "records": count})
        elif args.command == "import":
            count = infra.import_records(args.domain, args.path, mode=args.mode)
            print_json({"domain": args.domain, "path": args.path, "records": count, "mode": args.mode})
        elif args.command == "prune":
            print_json(infra.prune(older_than=args.older_than, domain=args.domain))
    finally:
        infra.close()


if __name__ == "__main__":
    main()
