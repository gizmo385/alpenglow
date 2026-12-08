"""The ``proving`` command: the same checks and runner the agents' broker
uses, for a person on the server. ``proving/proving`` at the top of the repo
runs it in the proving-broker image with the current folder mounted.

    proving check [DIR]             what up would run, or why it can't
    proving up [DIR] [--name N] [--ttl-days 7]
    proving ls
    proving logs NAME SERVICE [--lines 100]
    proving restart NAME
    proving down NAME
    proving reap                    take down expired stacks

Stacks started here belong to "cli", which may manage any stack.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import spec
from .runner import ProvingError, Runner, Settings

OWNER = "cli"
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}


def settings_from_env() -> Settings:
    return Settings(
        domain=os.environ.get("PROVING_DOMAIN", Settings.domain),
        dns=tuple(d.strip() for d in os.environ.get("PROVING_DNS", "").split(",") if d.strip()),
        subnet_prefix=os.environ.get("PROVING_SUBNET_PREFIX", Settings.subnet_prefix),
    )


def read_files(folder: Path) -> dict[str, bytes]:
    files = {}
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file() or path.is_symlink():
            continue
        files[rel.as_posix()] = path.read_bytes()
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="proving", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("check", "up"):
        p = sub.add_parser(cmd)
        p.add_argument("dir", nargs="?", default=".")
        p.add_argument("--name", help="the stack's name (default: the folder's)")
        if cmd == "up":
            p.add_argument("--ttl-days", type=int, default=7)
    sub.add_parser("ls")
    p = sub.add_parser("logs")
    p.add_argument("name")
    p.add_argument("service")
    p.add_argument("--lines", type=int, default=100)
    for cmd in ("restart", "down"):
        sub.add_parser(cmd).add_argument("name")
    sub.add_parser("reap")
    args = ap.parse_args(argv)

    settings = settings_from_env()
    try:
        if args.cmd in ("check", "up"):
            folder = Path(args.dir).resolve()
            name = args.name or folder.name
            plan = spec.parse(name, read_files(folder), settings.domain)
            if args.cmd == "check":
                print(f"OK: {name} would run {', '.join(s.name for s in plan.services)}"
                      f"{' at ' + ', '.join(plan.urls) if plan.urls else ''}")
                for note in plan.notes:
                    print(f"note: {note}")
                return 0
            if not 1 <= args.ttl_days <= 30:
                print("--ttl-days must be from 1 to 30", file=sys.stderr)
                return 2
        import docker

        runner = Runner(docker.from_env(timeout=900), settings)
        if args.cmd == "up":
            print(runner.up(plan, read_files(folder), OWNER, args.ttl_days * 86400))
        elif args.cmd == "ls":
            print(runner.ps(OWNER))
        elif args.cmd == "logs":
            print(runner.logs(args.name, args.service, args.lines, OWNER))
        elif args.cmd == "restart":
            print(runner.restart(args.name, OWNER))
        elif args.cmd == "down":
            print(runner.down(args.name, OWNER))
        elif args.cmd == "reap":
            gone = runner.reap()
            print(f"Took down {', '.join(gone)}." if gone else "Nothing has expired.")
    except spec.SpecError as err:
        print("Can't run this as a proving stack:", file=sys.stderr)
        for problem in err.problems:
            print(f"- {problem}", file=sys.stderr)
        return 1
    except ProvingError as err:
        print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
