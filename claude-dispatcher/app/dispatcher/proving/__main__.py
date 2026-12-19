"""The ``proving`` command: the same checks and runner the agents' broker
uses, for a person on the server. ``proving/proving`` at the top of the repo
runs it in the brokers image with the current folder mounted.

    proving check [DIR]             what up would run, or why it can't
    proving up [DIR] [--name N] [--ttl-days N]   (default: the rules' lifetime)
    proving ls
    proving logs NAME SERVICE [--lines 100]
    proving restart NAME
    proving down NAME
    proving reap                    take down expired stacks
    proving links [NAME]            links asked for, allowed or blocked
    proving link NAME CONTAINER:PORT    let a stack reach a real service's port
    proving unlink NAME CONTAINER:PORT  take that away (or refuse a request)

A link (links.py) is allowed by whoever runs `proving link`: that's you, on
the server, as root. Agents can only ask.

Stacks started here belong to "cli", which may manage any stack. With the
brokers' database settings (PGHOST and the rest, as `proving/proving` runs
it), ups keep their files and everything lands in the stack's history on the
dashboard, like the broker's.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import rules as rules_mod
from . import spec
from .runner import ProvingError, Runner, Settings, connect

OWNER = "cli"
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}


class _NoLog:
    """Without a database: nothing is kept."""

    def __getattr__(self, name):
        return lambda *a, **k: {} if name in ("expiry", "limits") else None


def proving_log():
    if not os.environ.get("PGHOST"):
        return _NoLog()
    from ..brokers.proving_log import ProvingLog

    return ProvingLog(os.environ.get("PROVING_DATABASE_URL", ""))


def proving_links(runner, plog):
    """Links need the database: they're never kept anywhere else."""
    if isinstance(plog, _NoLog):
        raise ProvingError("links need the brokers' database settings (run this as proving/proving does)")
    from ..brokers.proving_links import Links

    return Links(lambda: runner, lambda: plog)


def _target(text: str) -> tuple[str, int]:
    target, _, port = text.rpartition(":")
    if not target or not port.isdigit():
        raise ProvingError("give the real service as CONTAINER:PORT, such as freshrss:80")
    return target, int(port)


def settings_from_env() -> Settings:
    return Settings.from_env(os.environ)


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
            p.add_argument("--ttl-days", type=int, default=None)
    sub.add_parser("ls")
    p = sub.add_parser("logs")
    p.add_argument("name")
    p.add_argument("service")
    p.add_argument("--lines", type=int, default=100)
    for cmd in ("restart", "down"):
        sub.add_parser(cmd).add_argument("name")
    sub.add_parser("reap")
    sub.add_parser("links").add_argument("name", nargs="?")
    for cmd in ("link", "unlink"):
        p = sub.add_parser(cmd)
        p.add_argument("name")
        p.add_argument("target", metavar="CONTAINER:PORT")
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
            rules = rules_mod.current()
            if args.ttl_days is None:
                args.ttl_days = rules.lifetime_days
            if not 1 <= args.ttl_days <= rules.max_days:
                print(f"--ttl-days must be from 1 to {rules.max_days}", file=sys.stderr)
                return 2
        runner = Runner(connect(os.environ), settings)
        plog = proving_log()
        if args.cmd == "up":
            files = read_files(folder)
            allowed = () if isinstance(plog, _NoLog) else proving_links(runner, plog).allowed(name)
            text = runner.up(plan, files, OWNER, args.ttl_days * 86400, links=allowed, limits=plog.limits(name))
            plog.up(name, OWNER, OWNER, None, files, text)
            print(text)
        elif args.cmd == "ls":
            print(runner.ps(OWNER))
        elif args.cmd == "logs":
            print(runner.logs(args.name, args.service, args.lines, OWNER))
        elif args.cmd == "restart":
            text = runner.restart(args.name, OWNER)
            plog.event(args.name, OWNER, "restart", text)
            print(text)
        elif args.cmd == "down":
            text = runner.down(args.name, OWNER)
            plog.gone(args.name, OWNER, "down", text)
            if not isinstance(plog, _NoLog):
                proving_links(runner, plog).sync_quietly()
            print(text)
        elif args.cmd == "reap":
            gone = runner.reap(plog.expiry())
            for g in gone:
                plog.gone(g, "reaper", "expired", "Expired, so the reaper took it down.")
            if not isinstance(plog, _NoLog):
                proving_links(runner, plog).sync_quietly()
            print(f"Took down {', '.join(gone)}." if gone else "Nothing has expired.")
        elif args.cmd == "links":
            found = proving_links(runner, plog).of(args.name)
            for ln in found:
                d = ln["detail"]
                by = f" by {ln['by']}" if ln["by"] else f", asked by {d['requested_by']}"
                print(f"{d['stack']} -> {d['target']}:{d['port']}  {ln['state']}{by}"
                      + (f"  ({d['reason']})" if d["reason"] else ""))
            if not found:
                print("No links.")
        elif args.cmd == "link":
            target, port = _target(args.target)
            print(proving_links(runner, plog).grant(args.name, target, port, OWNER))
        elif args.cmd == "unlink":
            target, port = _target(args.target)
            links = proving_links(runner, plog)
            row = next((ln for ln in links.of(args.name)
                        if (ln["detail"]["target"], ln["detail"]["port"]) == (target, port)), None)
            if row is None:
                raise ProvingError(f"{args.name} has no link to {target}:{port}")
            print(links.answer(row["id"], False, OWNER))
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
