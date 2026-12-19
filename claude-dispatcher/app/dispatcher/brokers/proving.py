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
from ..proving import rules as rules_mod
from ..proving import spec
from ..proving.runner import ProvingError, Runner, Settings, connect, effective_expiry
from .proving_links import Links, linkable, main_containers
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


_links: Links | None = None


def proving_links() -> Links:
    """Links from stacks to real services (proving_links.py)."""
    global _links
    with _runner_lock:
        if _links is None:
            _links = Links(runner, proving_log)
        return _links


def _links_for(get_runner, get_log):
    """The shared Links for the real runner and log; one of its own for
    anything else (tests)."""
    if get_runner is runner and get_log is proving_log:
        return proving_links
    own = Links(get_runner, get_log)
    return lambda: own


def owner(profile: Profile) -> str:
    return f"agent:{profile.name}"


def reap_once(r: Runner, plog: ProvingLog, links: Links | None = None) -> list[str]:
    """Take down expired stacks (minding expiries someone moved), record
    them, prune old files, and close the links of stacks that are gone."""
    global reaped_at
    gone = r.reap(plog.expiry())
    for name in gone:
        plog.gone(name, "reaper", "expired", "Expired, so the reaper took it down.")
    plog.prune(set(r.stacks()))
    if links is not None:
        links.sync_quietly()
    reaped_at = time.time()
    return gone


def start_reaper(get_runner=runner, every: float = REAP_EVERY_SECONDS, get_log=proving_log,
                 get_links=None) -> threading.Thread:
    """Reap now, then every ``every`` seconds."""
    get_links = get_links or _links_for(get_runner, get_log)

    def loop():
        global reap_error
        stop = threading.Event()
        # The relay's list, right from the start, even if the first reap
        # fails: a restart may have missed a change.
        get_links().sync_quietly()
        while True:
            try:
                if gone := reap_once(get_runner(), get_log(), get_links()):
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


def tools(Tool, ToolError, get_runner=runner, up_wait: float = UP_WAIT_SECONDS, get_log=proving_log,
          get_links=None) -> list:
    get_links = get_links or _links_for(get_runner, get_log)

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
                result["text"] = r.up(plan, files, owner(profile), g.ttl_days * 86400, g.max_stacks,
                                      links=get_links().allowed(name), limits=get_log().limits(name))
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
        r = get_runner()
        text = r.ps(owner(profile))
        try:
            mine = {n for n, s in r.stacks().items() if s["owner"] == owner(profile)}
            pending = [ln for ln in get_links().of() if ln["detail"]["stack"] in mine and ln["state"] != "allowed"]
        except Exception:
            log.exception("couldn't read link requests for ps")
            pending = []
        for ln in pending:
            d = ln["detail"]
            said = "waiting for a person to allow it" if ln["state"] == "waiting" else "a person kept it blocked"
            text += f"\n{d['stack']}: link to {d['target']}:{d['port']} {said}"
        return text

    def link(profile: Profile, args: dict) -> str:
        grant(profile)
        name = name_arg(args)
        target, port = args.get("container"), args.get("port")
        reason = args.get("reason")
        if not isinstance(target, str) or not isinstance(port, int) or isinstance(port, bool):
            raise ToolError("container: the real service's container name; port: the port it listens on")
        if not isinstance(reason, str) or not reason.strip():
            raise ToolError("reason: one sentence on what the stack needs it for (a person reads it)")
        try:
            asked = get_links().request(name, target, port, owner(profile), CURRENT_RUN.get(), reason.strip())
        except ProvingError as err:
            raise ToolError(str(err)) from err
        except Exception as err:
            log.exception("asking for a link failed")
            raise ToolError(f"couldn't ask for the link: {type(err).__name__}") from err
        d = asked["detail"]
        if asked["state"] == "allowed":
            return f"{name} is already allowed to reach {d['target']}:{d['port']}: connect to {d['address']}."
        if asked["state"] == "blocked":
            return (f"A person kept {d['target']}:{d['port']} blocked for {name}. Don't ask again; tell them what "
                    "you can't do without it.")
        return (f"Asked. A person has to allow it (they see it on this run's page, in Discord and on the stack's "
                f"page); you can't. Once they do, {name} reaches it at {d['address']}, with no restart. ps shows "
                "whether it's connected. Say that you're waiting on them.")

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
        get_links().sync_quietly()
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
        Tool("link", "Ask a person to let one of your stacks reach one port of a real service on the server, to "
             "try an integration. Stacks can't reach the home network otherwise. This only asks: a person allows "
             "it or keeps it blocked, and you can't. The stack then connects to the address this returns (the "
             "container's name), straight to that port, not through its public URL. Ask for the one port you "
             "need, and only when the trial can't be judged without it.",
             {"type": "object", "properties": {
                 "name": name_schema,
                 "container": {"type": "string", "description": "The real service's container name, as the docker "
                               "tools list it."},
                 "port": {"type": "integer", "minimum": 1, "maximum": 65535},
                 "reason": {"type": "string", "description": "One sentence a person reads before deciding."},
             }, "required": ["name", "container", "port", "reason"], "additionalProperties": False}, link),
    ]


# ── for the dashboard ───────────────────────────────────────────────────
# Through the dispatcher, which serves them to the dashboard's admins
# (server.py's /proving routes, which only the dispatcher's key opens). The
# person is "dashboard" to the runner, which may manage every stack, and is
# named in the history.

# How far +N days moves an expiry, and how far ahead one may be: the proving
# rules' extend_days and max_days (rules.py).
MAX_DEPLOY_FILES_BYTES = 8 * 1024 * 1024


class Admin:
    def __init__(self, cfg, get_runner=runner, get_log=proving_log, now=time.time, get_links=None):
        self.cfg, self.get_runner, self.get_log, self.now = cfg, get_runner, get_log, now
        self.get_links = get_links or _links_for(get_runner, get_log)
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
        try:
            asked = self.get_links().of(state="waiting")
        except Exception:
            log.exception("couldn't read link requests")
            asked = []
        return {"daemon": r.daemon(), "reaped_at": reaped_at, "reap_error": reap_error, "stacks": stacks, "past": past,
                # Links waiting for a person, on any stack.
                "link_requests": asked,
                "limits": {p.name: p.brokers.proving.max_stacks for p in self.cfg.profiles.values()
                           if p.brokers.proving is not None}}

    def stack(self, name: str) -> dict:
        r, plog = self.get_runner(), self.get_log()
        found = next((s for s in r.describe(plog.expiry()) if s["name"] == name), None)
        ups = plog.ups(name)
        if found is None and not ups:
            raise ProvingError(f"there's no proving stack called {name}")
        return {"stack": found, "ups": ups, "events": plog.events(name),
                "failed": self.starting.get(name),
                # Asked for, allowed or kept blocked (proving_links.py).
                "links": self.get_links().of(name) if found is not None else []}

    def run_links(self, run_ids: list[str]) -> list[dict]:
        """The links some runs asked for, for their page and the Discord bot."""
        return self.get_links().of(run_ids=run_ids)

    def answer_link(self, link_id: int, allow: bool, who: str) -> str:
        return self.get_links().answer(link_id, allow, who)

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
        self.get_links().sync_quietly()
        return text

    def delete(self, name: str) -> str:
        """Clear out what's kept of a stack that's already down."""
        r, plog = self.get_runner(), self.get_log()
        if name in r.stacks() or name in r.busy or self.starting.get(name, "") is None:
            raise ProvingError(f"{name} is still running; take it down first")
        if not plog.ups(name) and not plog.events(name):
            raise ProvingError(f"nothing is kept for {name}")
        plog.forget(name)
        self.starting.pop(name, None)
        self.get_links().sync_quietly()
        return f"Deleted what was kept of {name}."

    def extend(self, name: str, who: str, days: int | None = None) -> int:
        r, plog = self.get_runner(), self.get_log()
        rules = rules_mod.current()
        days = days or rules.extend_days
        stack = r.stacks().get(name)
        if stack is None:
            raise ProvingError(f"there's no proving stack called {name}")
        now = self.now()
        current = effective_expiry(stack["expires"], plog.expiry().get(name))
        until = int(min(max(current, now) + days * 86400, now + rules.max_days * 86400))
        if until <= current:
            raise ProvingError(f"{name} already runs {rules.max_days} days from now, the most it may")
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
        max_stacks, ttl_days = None, rules_mod.current().lifetime_days
        if stack_owner.startswith("agent:"):
            profile = self.cfg.profiles.get(stack_owner.removeprefix("agent:"))
            grant = profile.brokers.proving if profile else None
            if grant is None:
                raise ProvingError(f"{stack_owner} may no longer have proving stacks")
            max_stacks, ttl_days = grant.max_stacks, grant.ttl_days
        self.starting[name] = None

        def work():
            try:
                text = r.up(plan, files, stack_owner, ttl_days * 86400, max_stacks,
                            links=self.get_links().allowed(name), limits=plog.limits(name))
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

    # ── the Settings and Files tabs, and the Proving rules page ─────────

    def rules(self) -> dict:
        """The rules in force, the defaults, why the file isn't in force if
        it isn't, and each agent's own share (from its grant)."""
        return {"rules": rules_mod.current().to_json(), "defaults": rules_mod.DEFAULT.to_json(),
                "error": rules_mod.load_error(),
                "grants": {p.name: {"max_stacks": p.brokers.proving.max_stacks, "ttl_days": p.brokers.proving.ttl_days}
                           for p in self.cfg.profiles.values() if p.brokers.proving is not None}}

    @staticmethod
    def validate_rules(text: str) -> dict:
        """Whether a proposed rules file would load, with the same loader."""
        try:
            return {"ok": True, "rules": rules_mod.parse(text).to_json(), "problems": []}
        except rules_mod.RulesError as err:
            return {"ok": False, "rules": None, "problems": err.problems}

    def set_expiry(self, name: str, until: int, who: str) -> int:
        """Take a stack down at ``until`` (unix seconds): sooner or later
        than now, up to the rules' max_days ahead."""
        r, plog = self.get_runner(), self.get_log()
        if name not in r.stacks():
            raise ProvingError(f"there's no proving stack called {name}")
        now = self.now()
        most = rules_mod.current().max_days
        if until < now + 600:
            raise ProvingError("pick a time at least 10 minutes from now (Take down removes it at once)")
        if until > now + most * 86400 + 3600:
            raise ProvingError(f"a stack may run at most {most} days from now")
        until = int(min(until, now + most * 86400))
        plog.extend(name, until, who)
        plog.event(name, who, "expiry", f"Expiry set to {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(until))}.")
        return until

    def set_limits(self, name: str, services: dict, who: str) -> list[str]:
        """Change services' memory and CPUs now, and keep them for later ups."""
        r, plog = self.get_runner(), self.get_log()
        done = []
        for service, want in services.items():
            if not isinstance(service, str) or not isinstance(want, dict):
                raise ProvingError("limits: {service: {memory, cpus}}")
            memory, cpus = want.get("memory"), want.get("cpus")
            if isinstance(memory, bool) or not isinstance(memory, int):
                raise ProvingError(f"{service}: memory must be a number of bytes")
            if isinstance(cpus, bool) or not isinstance(cpus, (int, float)):
                raise ProvingError(f"{service}: cpus must be a number")
            text = r.set_limits(name, service, memory, float(cpus), "dashboard")
            plog.set_limits(name, service, memory, float(cpus), who)
            plog.event(name, who, "limits", text)
            done.append(text)
        return done

    def linkable(self, name: str) -> list[dict]:
        """Real services this stack could be linked to, for the picker."""
        if name not in self.get_runner().stacks():
            raise ProvingError(f"there's no proving stack called {name}")
        return linkable(main_containers())

    def add_link(self, name: str, target: str, port, who: str) -> str:
        """A person links a stack to a real service from the Settings tab:
        allowed and connected at once, like `proving link` on the server."""
        if len(self.get_log().links(name)) >= rules_mod.current().max_links and not any(
                (r["target"], r["port"]) == (target, port) for r in self.get_log().links(name)):
            raise ProvingError(f"{name} already has {rules_mod.current().max_links} links, the most the rules allow")
        return self.get_links().grant(name, target, port, who)

    def deploy(self, name: str, raw: dict, who: str) -> str:
        """Up a running stack again with edited files (the Files tab), as the
        stack's owner, keeping its expiry and its links. Returns at once;
        the stack page shows how it goes."""
        r, plog = self.get_runner(), self.get_log()
        stack = r.stacks().get(name)
        if stack is None:
            raise ProvingError(f"there's no proving stack called {name}")
        if name in r.busy or self.starting.get(name, "") is None:
            raise ProvingError(f"{name} is being changed; try again in a minute")
        if not isinstance(raw, dict) or not raw or not all(isinstance(k, str) and isinstance(v, str)
                                                           for k, v in raw.items()):
            raise ProvingError("files: each path to its text")
        files = {k: v.encode() for k, v in raw.items()}
        if sum(len(v) for v in files.values()) > MAX_DEPLOY_FILES_BYTES:
            raise ProvingError("the files are too big to deploy from here")
        try:
            plan = spec.parse(name, files, r.settings.domain)
        except spec.SpecError as err:
            raise ProvingError("Can't run this as a proving stack: " + "; ".join(err.problems)) from err
        now = self.now()
        expires = effective_expiry(stack["expires"], plog.expiry().get(name))
        ttl = max(int(expires - now), 600)
        stack_owner = stack["owner"]
        self.starting[name] = None

        def work():
            try:
                text = r.up(plan, files, stack_owner, ttl, None, links=self.get_links().allowed(name),
                            limits=plog.limits(name))
                plog.up(name, stack_owner, who, None, files, "Deployed edited files from the dashboard.\n" + text)
                self.starting.pop(name, None)
            except Exception as err:
                why = str(err) if isinstance(err, ProvingError) else f"{type(err).__name__}: {str(err)[:300]}"
                if not isinstance(err, ProvingError):
                    log.exception("deploy of %s failed", name)
                self.starting[name] = why
                plog.event(name, who, "failed", f"Deploy failed: {why}")

        threading.Thread(target=work, name=f"proving-deploy-{name}", daemon=True).start()
        return f"Deploying {name} with the edited files."
