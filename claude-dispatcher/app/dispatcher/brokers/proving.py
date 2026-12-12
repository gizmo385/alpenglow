"""The proving broker: lets an agent start, look at and take down proving
stacks (``dispatcher/proving``), and nothing else.

Unlike the other brokers it changes things, but never on the main Docker
daemon: proving stacks run on a rootless daemon of their own, reached
through ``proving-api`` (PROVING_DOCKER_HOST), and the runner refuses any
daemon that isn't rootless. On top of that, a compose file is parsed into a
plan and every container's settings are built from it (spec.py, runner.py),
every image is checked before a container is made from it, only things
labelled as proving stacks are ever changed, and an agent can only change
the stacks it started. Only agents with ``brokers.proving`` see these tools.
The host's firewall keeps everything the proving daemon does off the LAN.

An agent's grant (``brokers.proving`` in agent.yaml) sets how many stacks it
may have at once and how long they live. Expired stacks are taken down by
the reaper, which runs inside the brokers service.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
import time

from ..config import Profile, ProvingGrant
from ..proving import spec
from ..proving.runner import ProvingError, Runner, Settings, connect
from .proving_log import ProvingLog, decode_files

log = logging.getLogger("brokers.proving")

UP_WAIT_SECONDS = 70  # the egress proxy gives a broker call 90
REAP_EVERY_SECONDS = 600
MAX_LOG_LINES = 300

_runner: Runner | None = None
_runner_lock = threading.Lock()
_log: ProvingLog | None = None

# The run a tool call is for (server.handle_rpc sets it), so an up's files
# and events can name the run that made them.
CURRENT_RUN: contextvars.ContextVar[str | None] = contextvars.ContextVar("proving_run", default=None)
# When the reaper last went through, and why its last pass failed (None if
# it didn't), for the dashboard.
reaped_at: float | None = None
reap_error: str | None = None


def settings_from_env() -> Settings:
    return Settings.from_env(os.environ)


def runner() -> Runner:
    global _runner
    with _runner_lock:
        if _runner is None:
            _runner = Runner(connect(os.environ), settings_from_env())
        return _runner


def proving_log() -> ProvingLog:
    """The stacks' files and history, in the dispatcher's database as the
    claude_brokers role (libpq's PG* variables)."""
    global _log
    with _runner_lock:
        if _log is None:
            _log = ProvingLog(os.environ.get("PROVING_DATABASE_URL", ""))
        return _log


def owner(profile: Profile) -> str:
    return f"agent:{profile.name}"


def reap_once(r: Runner, plog: ProvingLog) -> list[str]:
    """Take down expired stacks (minding expiries someone moved), record
    them, and prune old files."""
    global reaped_at
    gone = r.reap(plog.expiry())
    for name in gone:
        plog.gone(name, "reaper", "expired", "Expired, so the reaper took it down.")
    plog.prune(set(r.stacks()))
    reaped_at = time.time()
    return gone


def start_reaper(get_runner=runner, every: float = REAP_EVERY_SECONDS, get_log=proving_log) -> threading.Thread:
    """Reap now, then every ``every`` seconds."""

    def loop():
        global reap_error
        stop = threading.Event()
        while True:
            try:
                if gone := reap_once(get_runner(), get_log()):
                    log.info("reaped expired proving stacks: %s", ", ".join(gone))
                reap_error = None
            except Exception as err:
                log.exception("reaping proving stacks failed")
                reap_error = f"{type(err).__name__}: {str(err)[:200]}"
            if stop.wait(every):
                return

    t = threading.Thread(target=loop, name="proving-reaper", daemon=True)
    t.start()
    return t


def tools(Tool, ToolError, get_runner=runner, up_wait: float = UP_WAIT_SECONDS, get_log=proving_log) -> list:
    def grant(profile: Profile) -> ProvingGrant:
        g = profile.brokers.proving
        if g is None:
            raise ToolError("this agent has no proving grant")
        return g

    def name_arg(args: dict) -> str:
        name = args.get("name")
        if not isinstance(name, str) or not spec.STACK_NAME.fullmatch(name):
            raise ToolError("name: lowercase letters, digits and single dashes, starting with a letter, "
                            "at most 30 characters")
        return name

    def up(profile: Profile, args: dict) -> str:
        g = grant(profile)
        name = name_arg(args)
        raw = args.get("files")
        if not isinstance(raw, dict) or not raw or not all(isinstance(v, str) for v in raw.values()):
            raise ToolError("files: an object mapping each path (compose.yaml, Dockerfile, code) to its text")
        files = {str(k): v.encode() for k, v in raw.items()}
        r = get_runner()
        try:
            plan = spec.parse(name, files, r.settings.domain)
        except spec.SpecError as err:
            raise ToolError("Can't run this as a proving stack:\n" + "\n".join(f"- {p}" for p in err.problems))
        result: dict = {}
        run_id = CURRENT_RUN.get()

        def work():
            try:
                result["text"] = r.up(plan, files, owner(profile), g.ttl_days * 86400, g.max_stacks)
                get_log().up(name, owner(profile), owner(profile), run_id, files, result["text"])
            except ProvingError as err:
                result["error"] = str(err)
            except Exception as err:
                log.exception("proving up %s failed", name)
                result["error"] = f"up failed: {type(err).__name__}: {str(err)[:300]}"

        t = threading.Thread(target=work, name=f"proving-up-{name}", daemon=True)
        t.start()
        t.join(up_wait)
        if t.is_alive():
            return (f"{name} is still starting ({r.status_of(name, owner(profile)) or 'working'}). "
                    "Call ps in a minute to see when it's ready.")
        if "error" in result:
            raise ToolError(result["error"])
        return result["text"]

    def ps(profile: Profile, args: dict) -> str:
        grant(profile)
        return get_runner().ps(owner(profile))

    def logs(profile: Profile, args: dict) -> str:
        grant(profile)
        service = args.get("service")
        if not isinstance(service, str) or not spec._SERVICE.fullmatch(service):
            raise ToolError("service: the compose service's name")
        lines = args.get("lines", 100)
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
            raise ToolError("lines: a whole number above 0")
        try:
            return get_runner().logs(name_arg(args), service, min(lines, MAX_LOG_LINES), owner(profile))
        except ProvingError as err:
            raise ToolError(str(err)) from err

    def restart(profile: Profile, args: dict) -> str:
        grant(profile)
        name = name_arg(args)
        try:
            text = get_runner().restart(name, owner(profile))
        except ProvingError as err:
            raise ToolError(str(err)) from err
        get_log().event(name, owner(profile), "restart", text, CURRENT_RUN.get())
        return text

    def down(profile: Profile, args: dict) -> str:
        grant(profile)
        name = name_arg(args)
        try:
            text = get_runner().down(name, owner(profile))
        except ProvingError as err:
            raise ToolError(str(err)) from err
        get_log().gone(name, owner(profile), "down", text)
        return text

    name_schema = {"type": "string", "description": "The stack's name; its site is https://<name>.proving.acbc.house."}
    return [
        Tool("up", "Start a proving stack from a compose file, or replace it with a new version (volumes are kept). "
             "Pass every file it needs: compose.yaml, and for a service with `build`, its Dockerfile and code. "
             "Route a service with the labels `proving: \"http://<name>.proving.acbc.house\"` and "
             "`proving.reverse_proxy: \"{{upstreams <port>}}\"`. Named volumes only: no host mounts, published "
             "ports, privileged mode or caddy labels. Returns the URL and each service's state, or why it can't "
             "run.",
             {"type": "object", "properties": {
                 "name": name_schema,
                 "files": {"type": "object", "additionalProperties": {"type": "string"},
                           "description": "Path (relative to the stack's folder) to the file's text."},
             }, "required": ["name", "files"], "additionalProperties": False}, up),
        Tool("ps", "Your proving stacks: URL, each service's state, when it expires, and how its last up went.",
             {"type": "object", "properties": {}, "additionalProperties": False}, ps),
        Tool("logs", "A service's most recent log lines, with timestamps.",
             {"type": "object", "properties": {
                 "name": name_schema, "service": {"type": "string"},
                 "lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES},
             }, "required": ["name", "service"], "additionalProperties": False}, logs),
        Tool("restart", "Restart a stack's containers without rebuilding them.",
             {"type": "object", "properties": {"name": name_schema}, "required": ["name"],
              "additionalProperties": False}, restart),
        Tool("down", "Take a stack down: its containers, network, volumes and built images.",
             {"type": "object", "properties": {"name": name_schema}, "required": ["name"],
              "additionalProperties": False}, down),
    ]


# ── for the dashboard ───────────────────────────────────────────────────
# Through the dispatcher, which serves them to the dashboard's admins
# (server.py's /proving routes, which only the dispatcher's key opens). The
# person is "dashboard" to the runner, which may manage every stack, and is
# named in the history.

EXTEND_DAYS = 7
MAX_DAYS_AHEAD = 30


class Admin:
    def __init__(self, cfg, get_runner=runner, get_log=proving_log, now=time.time):
        self.cfg, self.get_runner, self.get_log, self.now = cfg, get_runner, get_log, now
        # Run again in progress: name -> error text once it fails.
        self.starting: dict[str, str | None] = {}

    def overview(self) -> dict:
        r, plog = self.get_runner(), self.get_log()
        stacks = r.describe(plog.expiry())
        live = {s["name"] for s in stacks}
        try:
            past = plog.past(live)
            for s in stacks:  # the run that started it, for a link
                ups = plog.ups(s["name"])
                s["run_id"] = ups[0]["run_id"] if ups else None
        except Exception:
            log.exception("couldn't read proving stacks' history")
            past = []
        return {"daemon": r.daemon(), "reaped_at": reaped_at, "reap_error": reap_error, "stacks": stacks, "past": past,
                "limits": {p.name: p.brokers.proving.max_stacks for p in self.cfg.profiles.values()
                           if p.brokers.proving is not None}}

    def stack(self, name: str) -> dict:
        r, plog = self.get_runner(), self.get_log()
        found = next((s for s in r.describe(plog.expiry()) if s["name"] == name), None)
        ups = plog.ups(name)
        if found is None and not ups:
            raise ProvingError(f"there's no proving stack called {name}")
        return {"stack": found, "ups": ups, "events": plog.events(name),
                "failed": self.starting.get(name)}

    def logs(self, name: str, service: str, lines: int) -> str:
        return self.get_runner().logs(name, service, lines, "dashboard")

    def files(self, name: str, snapshot_id: int | None) -> dict:
        snap = self.get_log().snapshot(name, snapshot_id)
        if snap is None:
            raise ProvingError(f"no files are kept for {name}")
        return snap

    def restart(self, name: str, who: str) -> str:
        text = self.get_runner().restart(name, "dashboard")
        self.get_log().event(name, who, "restart", text)
        return text

    def down(self, name: str, who: str) -> str:
        text = self.get_runner().down(name, "dashboard")
        self.get_log().gone(name, who, "down", text)
        return text

    def extend(self, name: str, who: str, days: int = EXTEND_DAYS) -> int:
        r, plog = self.get_runner(), self.get_log()
        stack = r.stacks().get(name)
        if stack is None:
            raise ProvingError(f"there's no proving stack called {name}")
        now = self.now()
        current = max(stack["expires"], plog.expiry().get(name, 0))
        until = int(min(max(current, now) + days * 86400, now + MAX_DAYS_AHEAD * 86400))
        if until <= current:
            raise ProvingError(f"{name} already runs {MAX_DAYS_AHEAD} days from now, the most it may")
        plog.extend(name, until, who)
        plog.event(name, who, "extend", f"Expiry moved to {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(until))}.")
        return until

    def run_again(self, name: str, who: str, snapshot_id: int | None = None) -> str:
        """Start a stack again from kept files, for whoever started it, with
        a week to live. Returns at once; the stack page shows how it goes."""
        r, plog = self.get_runner(), self.get_log()
        if name in r.stacks() or name in r.busy or name in self.starting and self.starting[name] is None:
            raise ProvingError(f"{name} is already running")
        snap = plog.snapshot(name, snapshot_id)
        if snap is None:
            raise ProvingError(f"no files are kept for {name}")
        files = decode_files(snap["files"])
        if any(e.get("omitted") for e in snap["files"]):
            raise ProvingError(f"some of {name}'s files were too big to keep, so it can't be started from them")
        try:
            plan = spec.parse(name, files, r.settings.domain)
        except spec.SpecError as err:
            raise ProvingError("Can't run this as a proving stack: " + "; ".join(err.problems)) from err
        stack_owner = snap["owner"]
        max_stacks, ttl_days = None, EXTEND_DAYS
        if stack_owner.startswith("agent:"):
            profile = self.cfg.profiles.get(stack_owner.removeprefix("agent:"))
            grant = profile.brokers.proving if profile else None
            if grant is None:
                raise ProvingError(f"{stack_owner} may no longer have proving stacks")
            max_stacks, ttl_days = grant.max_stacks, grant.ttl_days
        self.starting[name] = None

        def work():
            try:
                text = r.up(plan, files, stack_owner, ttl_days * 86400, max_stacks)
                plog.up(name, stack_owner, who, snap.get("run_id"), files, "Run again from kept files.\n" + text)
                self.starting.pop(name, None)
            except Exception as err:
                why = str(err) if isinstance(err, ProvingError) else f"{type(err).__name__}: {str(err)[:300]}"
                if not isinstance(err, ProvingError):
                    log.exception("run again of %s failed", name)
                self.starting[name] = why
                plog.event(name, who, "failed", f"Run again failed: {why}")

        threading.Thread(target=work, name=f"proving-again-{name}", daemon=True).start()
        return f"Starting {name} again from its files."
