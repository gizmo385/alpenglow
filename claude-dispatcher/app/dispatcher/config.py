"""agents/: one folder per agent, and which Vikunja project starts which.

An agent's ``agent.yaml`` is everything it is allowed to do, and its
``prompt.md`` is its instructions. Cards never choose their agent: the
project they're in does, and only these files (reviewed in git) map projects
to agents. See ``agents/README.md`` for the format.

Internally an agent's settings are still a ``Profile``, and its name is still
the ``profile`` on runs, telemetry, networks and containers, so dashboards and
queries from before agents/ keep working.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# Always reachable: the model API. Everything else is per agent.
BASE_EGRESS = ("api.anthropic.com",)

AGENT_FILE = "agent.yaml"
PROMPT_FILE = "prompt.md"
DEFAULTS_FILE = "defaults.yaml"
IMAGE_DIR = "image"

AGENT_KEYS = {
    "description", "tools", "egress", "model", "models", "limits", "runtime", "triggers", "output", "brokers", "inputs", "sessions",
    "direct_apply", "routing",
}
DEFAULTS_KEYS = {"limits", "runtime"}
LIMIT_KEYS = {"max_turns", "timeout_minutes", "memory", "cpus", "runs_per_day", "max_concurrent"}
TRIGGER_KEYS = {"vikunja", "manual"}
VIKUNJA_TRIGGER_KEYS = {"projects", "users"}
OUTPUT_KEYS = {"vikunja"}
VIKUNJA_OUTPUT_KEYS = {"buckets", "verdicts"}
BUCKET_KEYS = {"working", "replied"}
INPUTS_KEYS = {"repo"}
BROKER_KEYS = {"signoz", "docker", "proving", "uptime", "keycloak"}
SIGNOZ_KEYS = {"allow", "services", "metrics", "max_hours", "approve"}
DOCKER_KEYS = {"allow", "containers", "log_lines", "approve"}
PROVING_KEYS = {"allow", "max_stacks", "ttl_days"}
UPTIME_KEYS = {"allow", "approve"}
UPSTREAM_KEYS = {"allow", "approve"}
# The tools each broker has; a grant's `allow` picks from these.
SIGNOZ_TOOLS = ("services", "logs", "traces", "metric_names", "metrics")
SIGNOZ_METRIC_TOOLS = {"metric_names", "metrics"}
DOCKER_TOOLS = ("containers", "inspect", "logs", "start", "stop", "restart")
PROVING_TOOLS = ("up", "ps", "logs", "restart", "down")
UPTIME_TOOLS = ("monitors", "monitor", "add_monitor", "edit_monitor", "pause_monitor", "resume_monitor",
                "delete_monitor")
# Brokers that relay a third-party MCP server (brokers/upstream.py). Their
# tools come from that server, so `allow` names them (or "*"), and every one of
# them waits for a person: the dispatcher can't tell its reads from its writes.
UPSTREAM_BROKERS = ("keycloak",)

# Tools that change something on the server. They always wait for a person's
# yes (brokers/actions.py), whichever agent has them: `approve` must list them.
WRITE_TOOLS = {
    "docker": frozenset({"start", "stop", "restart"}),
    "uptime": frozenset({"add_monitor", "edit_monitor", "pause_monitor", "resume_monitor", "delete_monitor"}),
}
# Tools that return private things (logs anyone can write into, which also
# carry credentials and personal data; a container's health-check output; a
# relayed server's records). An agent that can send things out (egress, web
# or write tools, proving stacks) may only have these behind a person's yes,
# so that a person decides, call by call, what it gets to see.
SENSITIVE_TOOLS = {
    "signoz": frozenset(SIGNOZ_TOOLS),
    "docker": frozenset({"inspect", "logs"}),
}
REPO_KEYS = {"name", "ref", "paths"}
ROUTING_KEYS = {"when", "examples"}
ROUTING_MAX_EXAMPLES = 20
ROUTING_MAX_CHARS = 800

# Names its containers, networks and run tokens.
_AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REF = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,199}")


@dataclass(frozen=True)
class RepoInput:
    """A GitHub repo copied into the job's /work/repo (see repos.py)."""

    repo: str  # owner/name
    ref: str = ""  # branch, tag or commit; empty = the default branch
    paths: tuple[str, ...] = ()  # folders to copy; empty = all of it


@dataclass(frozen=True)
class SignozGrant:
    """Read logs, traces and metrics through the SigNoz broker."""

    # Which of the broker's tools it may call: services, logs, traces,
    # metric_names, metrics.
    allow: tuple[str, ...] = ()
    # service.name values or globs; "*" for all but the sensitive ones
    # (brokers/policy.py), which must be named one by one.
    services: tuple[str, ...] = ()
    # Metric names or globs, for metric_names and metrics. Many metrics
    # (host, Caddy, Pi-hole) have no service.name, so they're granted by
    # name instead of by service.
    metrics: tuple[str, ...] = ()
    max_hours: int = 24  # the widest time window one query may cover
    # Tools that wait for a person's yes on each call (brokers/actions.py).
    approve: tuple[str, ...] = ()


@dataclass(frozen=True)
class DockerGrant:
    """Look at containers through the Docker broker: list, inspect without
    the environment, and logs."""

    # Which of the broker's tools it may call: containers, inspect, logs.
    allow: tuple[str, ...] = ()
    # Names or globs; "*" for all but the sensitive ones (brokers/policy.py),
    # which must be named one by one.
    containers: tuple[str, ...] = ()
    log_lines: int = 300  # the most log lines one call returns
    # Tools that wait for a person's yes on each call. start, stop and
    # restart always do.
    approve: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProvingGrant:
    """Start, look at and take down proving stacks (brokers/proving.py): a
    compose file run as https://<name>.proving.acbc.house. Only its own
    stacks, and only within the proving rules (dispatcher/proving)."""

    # Which of the broker's tools it may call: up, ps, logs, restart, down.
    allow: tuple[str, ...] = ()
    max_stacks: int = 3  # how many it may have at once
    ttl_days: int = 7  # how long a stack lives after its last up


@dataclass(frozen=True)
class UptimeGrant:
    """Uptime Kuma's monitors (brokers/uptime.py): list them and read one,
    and add, change, pause, resume or delete one, each of those only once a
    person says yes."""

    allow: tuple[str, ...] = ()
    approve: tuple[str, ...] = ()


@dataclass(frozen=True)
class UpstreamGrant:
    """A third-party MCP server, relayed by the brokers (brokers/upstream.py).
    ``allow`` names its tools, or is ``("*",)`` for every one it lists;
    ``approve`` is always ``("*",)``."""

    allow: tuple[str, ...] = ()
    approve: tuple[str, ...] = ("*",)


@dataclass(frozen=True)
class Routing:
    """How the router (router.py) tells this agent apart from the others,
    when someone mentions the Discord bot with a question instead of picking
    an agent."""

    when: str  # what kind of request it's for, in a sentence or two
    examples: tuple[str, ...] = ()  # requests it should get


BROKER_NAMES = ("signoz", "docker", "proving", "uptime", "keycloak")


@dataclass(frozen=True)
class Brokers:
    signoz: SignozGrant | None = None
    docker: DockerGrant | None = None
    proving: ProvingGrant | None = None
    uptime: UptimeGrant | None = None
    keycloak: UpstreamGrant | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(n for n in BROKER_NAMES if getattr(self, n) is not None)

    def allows(self, broker: str, tool: str) -> bool:
        grant = getattr(self, broker, None) if broker in BROKER_NAMES else None
        if grant is None:
            return False
        return tool in grant.allow or (broker in UPSTREAM_BROKERS and "*" in grant.allow)

    def needs_approval(self, broker: str, tool: str) -> bool:
        """Whether each call of ``tool`` waits for a person (brokers/actions.py).
        Write tools and relayed servers' tools always do, whatever the grant
        says; config loading refuses a grant that says otherwise anyway."""
        if broker in UPSTREAM_BROKERS or tool in WRITE_TOOLS.get(broker, ()):
            return True
        approve = getattr(getattr(self, broker, None), "approve", ())
        return tool in approve or "*" in approve

    @property
    def gated(self) -> tuple[str, ...]:
        """``broker.tool`` for every granted tool that waits for a person."""
        out = []
        for name in self.names:
            grant = getattr(self, name)
            for tool in grant.allow:
                if self.needs_approval(name, tool):
                    out.append(f"{name}.{tool}")
        return tuple(out)

    @property
    def free_sensitive(self) -> tuple[str, ...]:
        """``broker.tool`` for every granted tool that returns something
        private without a person's yes on the call. An agent with any is
        assumed prompt-injected and kept from sending anything out
        (_check_broker_agent)."""
        return tuple(f"{name}.{tool}" for name in self.names for tool in getattr(self, name).allow
                     if tool in SENSITIVE_TOOLS.get(name, ()) and not self.needs_approval(name, tool))

    @property
    def read_names(self) -> tuple[str, ...]:
        """The brokers with a sensitive tool granted without approval."""
        return tuple(dict.fromkeys(t.split(".")[0] for t in self.free_sensitive))

    def digest(self) -> str:
        """A short hash of the grants. It goes in each run's broker token, so
        brokers running with an older or newer copy of agents/ refuse it
        instead of serving a different grant."""
        return hashlib.sha256(repr(self).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Profile:
    name: str
    description: str = ""
    allowed_tools: tuple[str, ...] = ("Read", "Grep", "Glob", "WebSearch")
    egress: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()  # Vikunja usernames; empty = anyone on the project
    model: str | None = None
    # Other models a person may pick for a run or a conversation (Claude
    # Code's --model: an alias like "opus" or a full model id).
    models: tuple[str, ...] = ()
    max_turns: int = 30
    timeout_minutes: int = 15
    memory: str = "2g"
    cpus: float = 1.0
    runtime: str | None = None  # e.g. "runsc" for gVisor, when installed on the job daemon
    instructions: str = ""
    # The agent's own image/ folder, built FROM the shared job image. None
    # runs the shared job image as it is.
    image_dir: Path | None = None
    # Kanban columns (bucket titles) to move the card to while a job runs and
    # once Claude has replied. Empty leaves the card where it is.
    working_bucket: str = ""
    replied_bucket: str = ""
    # Verdicts Claude's reply may start with ("Verdict: Easy"). Each one found
    # becomes a "Verdict: <name>" label on the card, replacing older ones.
    verdicts: tuple[str, ...] = ()
    # Limits for this agent, on top of the global JOBS_PER_DAY and
    # MAX_CONCURRENT_JOBS. runs_per_day counts from midnight UTC.
    runs_per_day: int | None = None
    max_concurrent: int = 1
    # Whether it can be started by hand from the dashboard's Run button.
    manual: bool = False
    # A repo snapshot to copy into /work/repo before the job starts.
    repo: RepoInput | None = None
    # Credential brokers it may call, and what each lets it do (brokers/).
    brokers: Brokers = field(default_factory=Brokers)
    # Whether a run from the dashboard opens a session that can be replied
    # to: the next run resumes the conversation and the workspace.
    sessions: bool = False
    # Whether a session's reviewed diff may be applied to the server's own
    # checkout of the repo (the dashboard's Apply to server, which commits it
    # there locally and never pushes). Needs sessions and inputs.repo.
    direct_apply: bool = False
    # Whether a mention of the Discord bot may be routed to it, and how the
    # router tells it apart (router.py). None: only picked by name.
    routing: Routing | None = None

    @property
    def approvals(self) -> bool:
        """Whether sites it was refused can be approved from a run's page, for
        that conversation. Not for agents with the read-only brokers: a site
        would be a way to send out what they read (a sensitive tool behind a
        person's yes is fine: that person decides what it reads). And only one
        run at a time, since every run of an agent shares its egress proxy, and
        with it the approvals."""
        return self.sessions and not self.brokers.free_sensitive and self.max_concurrent == 1

    @property
    def all_egress(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(BASE_EGRESS + self.egress))

    def allows(self, username: str | None) -> bool:
        return not self.allowed_users or (username or "") in self.allowed_users


@dataclass(frozen=True)
class Config:
    profiles: dict[str, Profile]
    projects: dict[int, str] = field(default_factory=dict)

    def profile_for(self, project_id: int | None) -> Profile | None:
        name = self.projects.get(project_id or -1)
        return self.profiles.get(name) if name else None


class ConfigError(Exception):
    pass


def _tuple(v) -> tuple[str, ...]:
    if v is None:
        return ()
    if not isinstance(v, list):
        raise TypeError(f"expected a list, got {v!r}")
    return tuple(str(x) for x in v)


def _bool(v, where: str) -> bool:
    if not isinstance(v, bool):
        raise TypeError(f"{where}: expected true or false, got {v!r}")
    return v


def _mapping(v, where: str, allowed: set[str]) -> dict:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise TypeError(f"{where}: expected a mapping, got {v!r}")
    if unknown := set(v) - allowed:
        raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))}")
    return v


def _repo_input(inputs: dict) -> RepoInput | None:
    raw = _mapping(inputs.get("repo"), "inputs.repo", REPO_KEYS)
    if not raw:
        return None
    name = str(raw.get("name", ""))
    if not _REPO_NAME.fullmatch(name) or ".." in name:
        raise ValueError(f"inputs.repo.name: expected owner/name, got {name!r}")
    ref = str(raw.get("ref") or "")
    if ref and (not _REF.fullmatch(ref) or ".." in ref):
        raise ValueError(f"inputs.repo.ref: {ref!r} isn't a branch, tag or commit")
    paths = []
    for p in _tuple(raw.get("paths")):
        clean = posixpath.normpath(p.strip("/"))
        if not p.strip("/") or clean == "." or clean.startswith("..") or clean.startswith("/"):
            raise ValueError(f"inputs.repo.paths: {p!r} isn't a folder inside the repo")
        paths.append(clean)
    return RepoInput(repo=name, ref=ref, paths=tuple(paths))


def _int(v, where: str, low: int, high: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise ValueError(f"{where}: expected a whole number from {low} to {high}, got {v!r}")
    return v


def _allow(raw, where: str, known: tuple[str, ...]) -> tuple[str, ...]:
    allow = _tuple(raw)
    if not allow:
        raise ValueError(f"{where}.allow: list the tools it may call ({', '.join(known)})")
    if bad := [t for t in allow if t not in known]:
        raise ValueError(f"{where}.allow: no tool {', '.join(bad)} (it has {', '.join(known)})")
    return tuple(t for t in known if t in allow)


def _approve(raw, where: str, broker: str, allow: tuple[str, ...]) -> tuple[str, ...]:
    """Which of the granted tools wait for a person on every call. Write tools
    must be listed: nothing changes the server without a person's yes."""
    approve = _tuple(raw)
    if "*" in approve:
        return tuple(allow)
    if bad := [t for t in approve if t not in allow]:
        raise ValueError(f"{where}.approve: {', '.join(bad)} isn't in allow")
    if missing := [t for t in allow if t in WRITE_TOOLS.get(broker, ()) and t not in approve]:
        raise ValueError(f"{where}.approve: {', '.join(missing)} change the server, so they always need a "
                         "person's approval; list them here")
    return tuple(t for t in allow if t in approve)


def _upstream(raw, name: str) -> UpstreamGrant:
    where = f"brokers.{name}"
    u = _mapping(raw, where, UPSTREAM_KEYS)
    allow = _tuple(u.get("allow"))
    if not allow:
        raise ValueError(f'{where}.allow: list the tools it may call, by the name its server gives them, or "*"')
    if "*" in allow and len(allow) > 1:
        raise ValueError(f'{where}.allow: "*" or a list of tools, not both')
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", t) for t in allow if t != "*"):
        raise ValueError(f"{where}.allow: tool names are letters, digits, _ and -")
    if _tuple(u.get("approve", ["*"])) != ("*",):
        raise ValueError(f'{where}.approve: every tool of a relayed MCP server waits for a person; it must be ["*"]')
    return UpstreamGrant(allow=allow, approve=("*",))


def _brokers(raw) -> Brokers:
    if raw is None or raw == []:  # `brokers: []`, as every agent had before brokers existed
        return Brokers()
    raw = _mapping(raw, "brokers", BROKER_KEYS)
    signoz = docker = proving = uptime = keycloak = None
    if "signoz" in raw:
        s = _mapping(raw["signoz"], "brokers.signoz", SIGNOZ_KEYS)
        services = _tuple(s.get("services"))
        if not services:
            raise ValueError('brokers.signoz.services: list the services it may read (globs; "*" for all)')
        allow = _allow(s.get("allow"), "brokers.signoz", SIGNOZ_TOOLS)
        metrics = _tuple(s.get("metrics"))
        if SIGNOZ_METRIC_TOOLS & set(allow) and not metrics:
            raise ValueError('brokers.signoz.metrics: list the metrics it may read (globs; "*" for all)')
        if metrics and not SIGNOZ_METRIC_TOOLS & set(allow):
            raise ValueError("brokers.signoz.metrics: allow metric_names or metrics too, or leave it out")
        signoz = SignozGrant(
            allow=allow,
            services=services,
            metrics=metrics,
            max_hours=_int(s.get("max_hours", 24), "brokers.signoz.max_hours", 1, 24 * 14),
            approve=_approve(s.get("approve"), "brokers.signoz", "signoz", allow),
        )
    if "docker" in raw:
        d = _mapping(raw["docker"], "brokers.docker", DOCKER_KEYS)
        containers = _tuple(d.get("containers"))
        if not containers:
            raise ValueError('brokers.docker.containers: list the containers it may see (globs; "*" for all)')
        allow = _allow(d.get("allow"), "brokers.docker", DOCKER_TOOLS)
        docker = DockerGrant(
            allow=allow,
            containers=containers, log_lines=_int(d.get("log_lines", 300), "brokers.docker.log_lines", 1, 2000),
            approve=_approve(d.get("approve"), "brokers.docker", "docker", allow),
        )
    if "proving" in raw:
        p = _mapping(raw["proving"], "brokers.proving", PROVING_KEYS)
        proving = ProvingGrant(
            allow=_allow(p.get("allow"), "brokers.proving", PROVING_TOOLS),
            max_stacks=_int(p.get("max_stacks", 3), "brokers.proving.max_stacks", 1, 10),
            ttl_days=_int(p.get("ttl_days", 7), "brokers.proving.ttl_days", 1, 30),
        )
    if "uptime" in raw:
        u = _mapping(raw["uptime"], "brokers.uptime", UPTIME_KEYS)
        allow = _allow(u.get("allow"), "brokers.uptime", UPTIME_TOOLS)
        uptime = UptimeGrant(allow=allow, approve=_approve(u.get("approve"), "brokers.uptime", "uptime", allow))
    if "keycloak" in raw:
        keycloak = _upstream(raw["keycloak"], "keycloak")
    return Brokers(signoz=signoz, docker=docker, proving=proving, uptime=uptime, keycloak=keycloak)


def _routing(raw) -> Routing | None:
    if raw is None:
        return None
    r = _mapping(raw, "routing", ROUTING_KEYS)
    when = " ".join(str(r.get("when") or "").split())
    if not when:
        raise ValueError("routing.when: say in a sentence or two what requests it's for")
    if len(when) > ROUTING_MAX_CHARS:
        raise ValueError(f"routing.when: keep it under {ROUTING_MAX_CHARS} characters")
    examples = tuple(" ".join(e.split()) for e in _tuple(r.get("examples")))
    if len(examples) > ROUTING_MAX_EXAMPLES:
        raise ValueError(f"routing.examples: at most {ROUTING_MAX_EXAMPLES}")
    if any(not e or len(e) > ROUTING_MAX_CHARS for e in examples):
        raise ValueError(f"routing.examples: each one a request of up to {ROUTING_MAX_CHARS} characters")
    return Routing(when=when, examples=examples)


def _read_yaml(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text()) if path.exists() else None
    return raw or {}


# Tools a broker agent may not have: each is a way to send what it has read
# somewhere, or to act on it.
BROKER_AGENT_REFUSED_TOOLS = {"WebFetch", "WebSearch", "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit"}


def _check_broker_agent(profile: Profile, projects: tuple[int, ...]) -> None:
    """An agent that can read something private without asking (the
    sensitive tools, SENSITIVE_TOOLS) reads text anyone can write, so it's
    assumed to be prompt-injected: it must have no way to send what it reads
    anywhere but its answer on the run page.

    Behind a person's yes (``approve``), a sensitive tool may sit with web
    access and write tools: the person sees each call before it runs and
    decides what the agent gets to read. The proving broker returns only
    the agent's own throwaway stacks, so it may sit with web access and
    write tools, but never with a sensitive tool that needs no yes, since
    starting a stack is itself a way to send data out. No agent with a
    broker may have a Vikunja trigger: card comments would steer it."""
    if projects or profile.allowed_users:
        raise ValueError("an agent with brokers can't have a Vikunja trigger: card comments would steer it, "
                         "and its reply would land on a card")
    if profile.brokers.gated and not profile.sessions:
        raise ValueError(f"approve: {', '.join(profile.brokers.gated)} wait for a person, who answers on the "
                         "conversation's page, so the agent needs sessions: true")
    free = profile.brokers.free_sensitive
    if not free:
        return
    why = f" ({', '.join(free)} read private things without asking; list them in approve to allow this)"
    if profile.brokers.proving:
        raise ValueError("the proving broker can't be combined with sensitive broker tools: starting a "
                         "stack would be a way to send out what they read" + why)
    if profile.egress:
        raise ValueError("an agent with brokers can't have egress hosts: they'd be a way to send out what it reads"
                         + why)
    if bad := sorted(BROKER_AGENT_REFUSED_TOOLS & set(profile.allowed_tools)):
        raise ValueError(f"an agent with brokers can't have {', '.join(bad)}" + why)


_MODEL = re.compile(r"[a-z0-9][a-z0-9.\-\[\]]{0,63}")


def allows_model(profile: "Profile", model: str) -> bool:
    """Whether a person may run ``profile`` with ``model``."""
    return model in profile.models or model == profile.model


def _models(raw) -> tuple[str, ...]:
    models = _tuple(raw)
    for m in models:
        if not _MODEL.fullmatch(m):
            raise ValueError(f"models: {m!r} isn't a model name (an alias like opus, or a model id)")
    return models


def load_agent(folder: Path, defaults: dict) -> tuple[Profile, tuple[int, ...]]:
    """One agent and the Vikunja projects that start it."""
    name = folder.name
    if not _AGENT_NAME.fullmatch(name):
        raise ValueError("an agent's folder name must be lowercase letters, digits, - and _")
    raw = _mapping(_read_yaml(folder / AGENT_FILE), AGENT_FILE, AGENT_KEYS)
    limits = {
        **_mapping(defaults.get("limits"), "defaults limits", LIMIT_KEYS),
        **_mapping(raw.get("limits"), "limits", LIMIT_KEYS),
    }
    triggers = _mapping(raw.get("triggers"), "triggers", TRIGGER_KEYS)
    vikunja_in = _mapping(triggers.get("vikunja"), "triggers.vikunja", VIKUNJA_TRIGGER_KEYS)
    output = _mapping(raw.get("output"), "output", OUTPUT_KEYS)
    vikunja_out = _mapping(output.get("vikunja"), "output.vikunja", VIKUNJA_OUTPUT_KEYS)
    buckets = _mapping(vikunja_out.get("buckets"), "output.vikunja.buckets", BUCKET_KEYS)
    inputs = _mapping(raw.get("inputs"), "inputs", INPUTS_KEYS)
    prompt = folder / PROMPT_FILE
    image_dir = folder / IMAGE_DIR
    if image_dir.exists() and not (image_dir / "Dockerfile").is_file():
        raise ValueError(f"{IMAGE_DIR}/ has no Dockerfile")
    profile = Profile(
        name=name,
        description=str(raw.get("description", "")),
        allowed_tools=_tuple(raw["tools"]) if "tools" in raw else Profile.allowed_tools,
        egress=_tuple(raw.get("egress")),
        allowed_users=_tuple(vikunja_in.get("users")),
        model=raw.get("model"),
        models=_models(raw.get("models")),
        max_turns=int(limits.get("max_turns", Profile.max_turns)),
        timeout_minutes=int(limits.get("timeout_minutes", Profile.timeout_minutes)),
        memory=str(limits.get("memory", Profile.memory)),
        cpus=float(limits.get("cpus", Profile.cpus)),
        runtime=raw.get("runtime", defaults.get("runtime")),
        instructions=prompt.read_text() if prompt.exists() else "",
        image_dir=image_dir if image_dir.is_dir() else None,
        working_bucket=str(buckets.get("working", "")),
        replied_bucket=str(buckets.get("replied", "")),
        verdicts=_tuple(vikunja_out.get("verdicts")),
        runs_per_day=int(limits["runs_per_day"]) if limits.get("runs_per_day") is not None else None,
        max_concurrent=int(limits.get("max_concurrent", Profile.max_concurrent)),
        manual=_bool(triggers.get("manual", False), "triggers.manual"),
        repo=_repo_input(inputs),
        brokers=_brokers(raw.get("brokers")),
        sessions=_bool(raw.get("sessions", False), "sessions"),
        direct_apply=_bool(raw.get("direct_apply", False), "direct_apply"),
        routing=_routing(raw.get("routing")),
    )
    projects = tuple(int(p) for p in _tuple(vikunja_in.get("projects")))
    if profile.brokers.names:
        _check_broker_agent(profile, projects)
    if profile.sessions:
        if not profile.manual:
            raise ValueError("sessions: needs triggers.manual, since sessions start from the dashboard")
        if projects:
            raise ValueError("sessions: can't be combined with a Vikunja trigger yet")
        # Brokers are fine: an agent with a read-only broker already has no
        # egress, no write tools and no cards (_check_broker_agent), so what
        # it read riding along into later replies can only reach its
        # answers, same as before. The proving broker reads nothing private.
    if profile.routing and not profile.manual:
        raise ValueError("routing: needs triggers.manual, since a routed run is started like the dashboard's Run button")
    if profile.direct_apply and not (profile.sessions and profile.repo):
        raise ValueError("direct_apply: needs sessions: true and inputs.repo, since it applies a conversation's repo copy")
    return profile, projects


def load(path: Path) -> Config:
    """Every agent under ``path`` (a folder holding one folder per agent)."""
    if not path.is_dir():
        raise ConfigError(f"{path} isn't a folder of agents")
    try:
        defaults = _mapping(_read_yaml(path / DEFAULTS_FILE), DEFAULTS_FILE, DEFAULTS_KEYS)
    except ValueError as err:
        raise ConfigError(str(err)) from err
    profiles: dict[str, Profile] = {}
    projects: dict[int, str] = {}
    for folder in sorted(p for p in path.iterdir() if (p / AGENT_FILE).is_file()):
        try:
            profile, agent_projects = load_agent(folder, defaults)
        except (TypeError, ValueError, yaml.YAMLError) as err:
            raise ConfigError(f"agent {folder.name}: {err}") from err
        profiles[profile.name] = profile
        for project_id in agent_projects:
            if project_id in projects:
                raise ConfigError(
                    f"project {project_id} starts both {projects[project_id]} and {profile.name}; a project picks one agent"
                )
            projects[project_id] = profile.name
    return Config(profiles=profiles, projects=projects)
