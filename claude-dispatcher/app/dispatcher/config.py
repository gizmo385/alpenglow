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

from .broker_specs import NATIVE_BY_NAME, Registry

# Always reachable: the model API. Everything else is per agent.
BASE_EGRESS = ("api.anthropic.com",)

AGENT_FILE = "agent.yaml"
PROMPT_FILE = "prompt.md"
DEFAULTS_FILE = "defaults.yaml"
IMAGE_DIR = "image"

AGENT_KEYS = {
    "description", "tools", "egress", "provider", "background_model", "model", "models", "limits", "runtime",
    "triggers", "output", "brokers", "inputs", "sessions", "direct_apply", "routing",
}
DEFAULTS_KEYS = {"limits", "runtime"}
LIMIT_KEYS = {"max_turns", "timeout_minutes", "memory", "cpus", "runs_per_day", "max_concurrent"}
TRIGGER_KEYS = {"vikunja", "manual"}
VIKUNJA_TRIGGER_KEYS = {"projects", "users"}
OUTPUT_KEYS = {"vikunja"}
VIKUNJA_OUTPUT_KEYS = {"buckets", "verdicts"}
BUCKET_KEYS = {"working", "replied"}
INPUTS_KEYS = {"repo"}
# Grant keys every broker takes; a broker's own extras are its spec's `keys`
# (broker_specs.py).
GRANT_KEYS = {"allow", "approve"}
# The native brokers' tools, by name (broker_specs.NATIVE has them, with what
# each one is). Kept as names for the code that predates the registry.
SIGNOZ_TOOLS = NATIVE_BY_NAME["signoz"].tool_names
SIGNOZ_METRIC_TOOLS = {"metric_names", "metrics"}
DOCKER_TOOLS = NATIVE_BY_NAME["docker"].tool_names
PROVING_TOOLS = NATIVE_BY_NAME["proving"].tool_names
UPTIME_TOOLS = NATIVE_BY_NAME["uptime"].tool_names
# Tools that change something on the server: they always wait for a person's
# yes (brokers/actions.py), whichever agent has them, and `approve` must list
# them.
WRITE_TOOLS = {b.name: b.write_tools for b in NATIVE_BY_NAME.values() if b.write_tools}
# Tools that return private things (logs anyone can write into, which also
# carry credentials and personal data; a container's health-check output).
# An agent that can send things out (egress, web or write tools, proving
# stacks) may only have these behind a person's yes, so that a person
# decides, call by call, what it gets to see.
SENSITIVE_TOOLS = {b.name: b.sensitive_tools for b in NATIVE_BY_NAME.values() if b.sensitive_tools}
# Tools that make a service send requests where the agent says.
OUTBOUND_TOOLS = {b.name: b.outbound_tools for b in NATIVE_BY_NAME.values() if b.outbound_tools}
REPO_KEYS = {"name", "ref", "paths", "auto_update", "source"}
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
    # A conversation's copy is updated at any turn that starts behind its
    # branch, rather than only when someone asks (sessions only).
    auto_update: bool = False
    # Where the copy comes from: "github" (its commit on GitHub) or "server"
    # (the server's own checkout, through the dashboard; repos.py).
    source: str = "github"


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
class EgressGrant:
    allow: tuple[str, ...] = ()
    services: tuple[str, ...] = ()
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
class ToolGrant:
    """A broker with nothing to say beyond which tools (Uptime Kuma, and any
    native broker without extra keys)."""

    allow: tuple[str, ...] = ()
    approve: tuple[str, ...] = ()


# The name Uptime Kuma's grant had before the registry.
UptimeGrant = ToolGrant


@dataclass(frozen=True)
class AgentsGrant:
    """Start runs of other agents (brokers/agents.py), each call only once a
    person allows it, with the request they read on the card."""

    allow: tuple[str, ...] = ()
    # The agents it may start: each must have triggers.manual (load checks).
    agents: tuple[str, ...] = ()
    approve: tuple[str, ...] = ()


@dataclass(frozen=True)
class VikunjaGrant:
    """Read and, with a person's yes, change cards on the board
    (brokers/vikunja.py), in the projects it names."""

    allow: tuple[str, ...] = ()
    # Vikunja project ids. No wildcard: each project is a visible choice.
    projects: tuple[int, ...] = ()
    approve: tuple[str, ...] = ()


@dataclass(frozen=True)
class Routing:
    """How the router (router.py) tells this agent apart from the others,
    when someone mentions the Discord bot with a question instead of picking
    an agent."""

    when: str  # what kind of request it's for, in a sentence or two
    examples: tuple[str, ...] = ()  # requests it should get


class Brokers:
    """An agent's broker grants, by broker name: ``brokers.docker`` is its
    Docker grant, or None. Built from agent.yaml against the registry
    (broker_specs.py), so it holds only brokers that exist."""

    __slots__ = ("_grants",)

    def __init__(self, **grants):
        native = [n for n in NATIVE_BY_NAME if grants.get(n) is not None]
        others = [n for n in grants if n not in NATIVE_BY_NAME and grants[n] is not None]
        object.__setattr__(self, "_grants", tuple((n, grants[n]) for n in native + others))

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return dict(self._grants).get(name)

    def __setattr__(self, name, value):
        raise AttributeError("Brokers is immutable")

    def __eq__(self, other) -> bool:
        return isinstance(other, Brokers) and self._grants == other._grants

    def __hash__(self) -> int:
        return hash(self._grants)

    def __repr__(self) -> str:
        return "Brokers(" + ", ".join(f"{n}={g!r}" for n, g in self._grants) + ")"

    def items(self) -> tuple:
        return self._grants

    def replace(self, **grants) -> Brokers:
        return Brokers(**{**dict(self._grants), **grants})

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(n for n, _ in self._grants)

    def allows(self, broker: str, tool: str) -> bool:
        grant = getattr(self, broker, None) if isinstance(broker, str) else None
        if grant is None:
            return False
        return tool in grant.allow

    def needs_approval(self, broker: str, tool: str) -> bool:
        """Whether each call of ``tool`` waits for a person (brokers/actions.py).
        Write tools always do, whatever the grant says; config loading
        refuses a grant that says otherwise anyway."""
        grant = getattr(self, broker, None)
        if tool in WRITE_TOOLS.get(broker, ()):
            return True
        approve = getattr(grant, "approve", ())
        return tool in approve or "*" in approve

    @property
    def gated(self) -> tuple[str, ...]:
        """``broker.tool`` for every granted tool that waits for a person."""
        return tuple(f"{name}.{tool}" for name, grant in self._grants for tool in grant.allow
                     if self.needs_approval(name, tool))

    @property
    def free_sensitive(self) -> tuple[str, ...]:
        """``broker.tool`` for every granted tool that returns something
        private without a person's yes on the call. An agent with any is
        assumed prompt-injected and kept from sending anything out
        (_check_broker_agent)."""
        return tuple(f"{name}.{tool}" for name, grant in self._grants for tool in grant.allow
                     if tool in SENSITIVE_TOOLS.get(name, ()) and not self.needs_approval(name, tool))

    @property
    def outbound(self) -> tuple[str, ...]:
        """``broker.tool`` for every granted tool that sends requests where
        the agent says, approved or not."""
        return tuple(f"{name}.{tool}" for name, grant in self._grants for tool in grant.allow
                     if tool in OUTBOUND_TOOLS.get(name, ()))

    @property
    def plain_reads(self) -> bool:
        """Whether every granted tool only reads something that isn't
        private, and nothing waits for a person: no write, sensitive or
        outbound tool, no approve, and no proving stacks. Such grants may
        sit with a Vikunja trigger (_check_broker_agent): a card's text can
        steer the agent, but only into reading what it may read anyway."""
        for name, grant in self._grants:
            if name == "proving" or getattr(grant, "approve", ()):
                return False
            flagged = WRITE_TOOLS.get(name, frozenset()) | SENSITIVE_TOOLS.get(name, frozenset()) \
                | OUTBOUND_TOOLS.get(name, frozenset())
            if set(grant.allow) & flagged:
                return False
        return True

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
    provider: str = "anthropic"
    background_model: str | None = None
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
        base = BASE_EGRESS if self.provider == "anthropic" else ()
        return tuple(dict.fromkeys(base + self.egress))

    def allows(self, username: str | None) -> bool:
        return not self.allowed_users or (username or "") in self.allowed_users


@dataclass(frozen=True)
class Config:
    profiles: dict[str, Profile]
    projects: dict[int, str] = field(default_factory=dict)
    # The brokers that exist (broker_specs.py).
    registry: Registry = field(default_factory=Registry)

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
    auto_update = _bool(raw.get("auto_update", False), "inputs.repo.auto_update")
    source = str(raw.get("source") or "github")
    if source not in ("github", "server"):
        raise ValueError(f"inputs.repo.source: github or server, not {source!r}")
    if source == "server" and ref:
        raise ValueError("inputs.repo.ref: the server's checkout has one branch; leave ref out with source: server")
    return RepoInput(repo=name, ref=ref, paths=tuple(paths), auto_update=auto_update, source=source)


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


def _brokers(raw, registry: Registry | None = None) -> Brokers:
    """An agent's ``brokers:``, checked against the brokers that exist."""
    registry = registry or Registry()
    if raw is None or raw == []:  # `brokers: []`, as every agent had before brokers existed
        return Brokers()
    raw = _mapping(raw, "brokers", set(registry.names))
    grants = {}
    for name, value in raw.items():
        spec = registry.get(name)
        where = f"brokers.{name}"
        g = _mapping(value, where, GRANT_KEYS | spec.keys)
        allow = _allow(g.get("allow"), where, spec.tool_names)
        approve = _approve(g.get("approve"), where, name, allow)
        if name == "signoz":
            services = _tuple(g.get("services"))
            if not services:
                raise ValueError('brokers.signoz.services: list the services it may read (globs; "*" for all)')
            metrics = _tuple(g.get("metrics"))
            if SIGNOZ_METRIC_TOOLS & set(allow) and not metrics:
                raise ValueError('brokers.signoz.metrics: list the metrics it may read (globs; "*" for all)')
            if metrics and not SIGNOZ_METRIC_TOOLS & set(allow):
                raise ValueError("brokers.signoz.metrics: allow metric_names or metrics too, or leave it out")
            grants[name] = SignozGrant(
                allow=allow, services=services, metrics=metrics,
                max_hours=_int(g.get("max_hours", 24), "brokers.signoz.max_hours", 1, 24 * 14), approve=approve)
        elif name == "egress":
            services = _tuple(g.get("services"))
            if services != ("*",) and (not services or any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", n) for n in services)):
                raise ValueError("brokers.egress.services: name each permitted service explicitly or use * alone")
            grants[name] = EgressGrant(allow=allow, services=services, approve=approve)
        elif name == "docker":
            containers = _tuple(g.get("containers"))
            if not containers:
                raise ValueError('brokers.docker.containers: list the containers it may see (globs; "*" for all)')
            grants[name] = DockerGrant(
                allow=allow, containers=containers,
                log_lines=_int(g.get("log_lines", 300), "brokers.docker.log_lines", 1, 2000), approve=approve)
        elif name == "agents":
            targets = _tuple(g.get("agents"))
            if not targets:
                raise ValueError("brokers.agents.agents: list the agents it may start")
            if bad := [t for t in targets if not _AGENT_NAME.fullmatch(t)]:
                raise ValueError(f"brokers.agents.agents: {', '.join(bad)} isn't an agent's name")
            grants[name] = AgentsGrant(allow=allow, agents=targets, approve=approve)
        elif name == "vikunja":
            ids = g.get("projects")
            if not isinstance(ids, list) or not ids or \
                    any(not isinstance(i, int) or isinstance(i, bool) or i < 1 for i in ids):
                raise ValueError("brokers.vikunja.projects: list the Vikunja project ids it may use")
            grants[name] = VikunjaGrant(allow=allow, projects=tuple(dict.fromkeys(ids)), approve=approve)
        elif name == "proving":
            if approve:
                raise ValueError("brokers.proving.approve: proving asks a person for links itself; leave it out")
            grants[name] = ProvingGrant(
                allow=allow,
                max_stacks=_int(g.get("max_stacks", 3), "brokers.proving.max_stacks", 1, 10),
                ttl_days=_int(g.get("ttl_days", 7), "brokers.proving.ttl_days", 1, 30))
        else:
            # A native broker with no keys of its own: which tools, and
            # which of them ask.
            grants[name] = ToolGrant(allow=allow, approve=approve)
    return Brokers(**grants)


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
    broker may have a Vikunja trigger, unless all it can do is read things
    that aren't private (Brokers.plain_reads): card comments would steer it,
    and its reply would land on a card."""
    if (projects or profile.allowed_users) and not profile.brokers.plain_reads:
        raise ValueError("an agent with brokers can't have a Vikunja trigger unless they only read things that "
                         "aren't private (no write, sensitive or outbound tools, no approve, no proving): card "
                         "comments would steer it, and its reply would land on a card")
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
    if out := profile.brokers.outbound:
        raise ValueError(f"an agent with sensitive broker tools can't have {', '.join(out)}: a monitor's URL "
                         "would be a way to send out what it reads, and a person can't tell data from a path on "
                         "the card" + why)
    if bad := sorted(BROKER_AGENT_REFUSED_TOOLS & set(profile.allowed_tools)):
        raise ValueError(f"an agent with brokers can't have {', '.join(bad)}" + why)


# Shared by agent defaults, selectable models, the agents broker and LiteLLM.
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")


def model_name(value: object, where: str) -> str:
    if not isinstance(value, str) or not MODEL_NAME.fullmatch(value):
        raise ValueError(f"{where}: {value!r} isn't a model name")
    return value


def allows_model(profile: "Profile", model: str) -> bool:
    """Whether a person may run ``profile`` with ``model``."""
    return model in profile.models or model == profile.model


def _models(raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("models: expected a list")
    return tuple(model_name(m, "models") for m in raw)


def load_agent(folder: Path, defaults: dict, registry: Registry | None = None) -> tuple[Profile, tuple[int, ...]]:
    """One agent and the Vikunja projects that start it. ``registry``: the
    brokers that exist (the native ones if unset)."""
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
        provider=raw.get("provider", "anthropic"),
        background_model=model_name(raw["background_model"], "background_model")
        if raw.get("background_model") is not None else None,
        model=model_name(raw["model"], "model") if raw.get("model") is not None else None,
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
        brokers=_brokers(raw.get("brokers"), registry),
        sessions=_bool(raw.get("sessions", False), "sessions"),
        direct_apply=_bool(raw.get("direct_apply", False), "direct_apply"),
        routing=_routing(raw.get("routing")),
    )
    if profile.provider not in ("anthropic", "litellm"):
        raise ValueError("provider must be anthropic or litellm")
    if profile.provider == "anthropic":
        if profile.background_model is not None:
            raise ValueError("background_model requires provider: litellm")
        for model in (profile.model, *profile.models):
            if model and not re.fullmatch(r"(?:sonnet|opus|haiku|opusplan|fable|claude-[a-z0-9.-]+)(?:\[1m\])?",
                                          model.lower()):
                raise ValueError(f"{model} isn't an Anthropic model. Choose provider: litellm for gateway models")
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
        registry = Registry()
    except (ValueError, yaml.YAMLError) as err:
        raise ConfigError(str(err)) from err
    profiles: dict[str, Profile] = {}
    projects: dict[int, str] = {}
    for folder in sorted(p for p in path.iterdir() if (p / AGENT_FILE).is_file()):
        try:
            profile, agent_projects = load_agent(folder, defaults, registry)
        except (TypeError, ValueError, yaml.YAMLError) as err:
            raise ConfigError(f"agent {folder.name}: {err}") from err
        profiles[profile.name] = profile
        for project_id in agent_projects:
            if project_id in projects:
                raise ConfigError(
                    f"project {project_id} starts both {projects[project_id]} and {profile.name}; a project picks one agent"
                )
            projects[project_id] = profile.name
    for profile in profiles.values():
        grant = profile.brokers.agents
        for target in grant.agents if grant else ():
            other = profiles.get(target)
            if other is None:
                raise ConfigError(f"agent {profile.name}: brokers.agents.agents: there's no agent {target}")
            if not other.manual:
                raise ConfigError(f"agent {profile.name}: brokers.agents.agents: {target} has no triggers.manual, "
                                  "so it can't be started by hand or by another agent")
    return Config(profiles=profiles, projects=projects, registry=registry)
