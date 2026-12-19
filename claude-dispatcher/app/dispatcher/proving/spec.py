"""What a proving stack's compose file may ask for.

A compose file is never handed to Docker or ``docker compose``. It's read
here into a ``Plan`` of plain values, and the runner builds each container's
settings from that alone, so anything this module doesn't know about can't
reach Docker. Every service gets the same fixed limits (no ``privileged``,
capabilities, devices, host mounts, host networking or published ports are
even expressible), and keys that would only matter outside a trial are
dropped with a note instead of refused, so a README's compose file mostly
works as it is.

Refused, with every problem listed at once: bind mounts, ``env_file``,
``caddy`` labels, untagged images, and any key not listed below. ``${VAR}``
is never expanded: values are taken literally. A Dockerfile isn't read:
whatever it does happens inside the proving daemon, behind its firewall.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

import yaml

from . import rules as rules_mod
from .rules import Rules

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")

# The defaults; what's in force comes from proving/rules.yaml (rules.py).
MAX_SERVICES = rules_mod.DEFAULT.max_services
MAX_FILES = rules_mod.DEFAULT.max_files
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
DEFAULT_MEMORY = rules_mod.DEFAULT.memory
MAX_MEMORY = rules_mod.DEFAULT.max_memory
DEFAULT_CPUS = rules_mod.DEFAULT.cpus
MAX_CPUS = rules_mod.DEFAULT.max_cpus

STACK_NAME = re.compile(r"[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,29}")
# Also the end of a container name and an image tag, so no doubled or trailing
# separators.
_SERVICE = re.compile(r"(?=.{1,40}$)[a-z0-9]+(?:[_-][a-z0-9]+)*")
_VOLUME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:@-]{0,254}")
_USER = re.compile(r"[A-Za-z0-9_.-]{1,64}(?::[A-Za-z0-9_.-]{1,64})?")
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
_UPSTREAMS = re.compile(r"\{\{\s*upstreams\s+(?:http\s+)?(\d{1,5})\s*\}\}")
_MEMORY = re.compile(r"(\d+(?:\.\d+)?)\s*([kmg]?)b?", re.I)

# The start of every stack container's name, which is how the proving
# ingress finds a routed service. No service name or alias may start with
# it, or one stack could answer to another's name.
RESERVED_PREFIX = "proving-"

TOP_KEYS = {"services", "volumes", "networks", "name", "version"}
SERVICE_KEYS = {"image", "build", "command", "entrypoint", "environment", "volumes", "depends_on", "working_dir",
                "user", "labels", "mem_limit", "cpus", "container_name", "hostname"}
# Kept out of a trial without fuss: the runner decides these.
IGNORED_SERVICE_KEYS = {
    "ports": "ports aren't published; the proving labels route the site through Caddy",
    "expose": "expose isn't needed: services in a stack reach each other by name",
    "restart": "every service restarts unless stopped",
    "networks": "each stack gets its own network",
    "deploy": "deploy is ignored; use mem_limit and cpus",
    "healthcheck": "healthchecks are ignored",
    "init": "init is ignored",
    "stop_grace_period": "stop_grace_period is ignored",
    "logging": "logs are capped at 3 x 10 MB per container",
    "platform": "platform is ignored",
    "pull_policy": "images are pulled on every up",
    "tty": "tty is ignored",
    "stdin_open": "stdin_open is ignored",
}
BUILD_KEYS = {"context", "dockerfile", "args"}


class SpecError(ValueError):
    """A compose file a proving stack can't run, with every reason."""

    def __init__(self, problems: list[str]):
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Build:
    context: str  # a folder inside the stack's files ("" for the top)
    dockerfile: str  # relative to the context
    args: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Mount:
    volume: str  # the name in the compose file
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class Route:
    host: str
    port: int


@dataclass(frozen=True)
class Service:
    name: str
    image: str | None
    build: Build | None
    command: tuple[str, ...] | str | None = None
    entrypoint: tuple[str, ...] | str | None = None
    environment: tuple[tuple[str, str], ...] = ()
    mounts: tuple[Mount, ...] = ()
    depends_on: tuple[str, ...] = ()
    working_dir: str | None = None
    user: str | None = None
    route: Route | None = None
    memory: int = DEFAULT_MEMORY
    cpus: float = DEFAULT_CPUS
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    name: str
    services: tuple[Service, ...]  # in start order
    volumes: tuple[str, ...]
    notes: tuple[str, ...] = field(default=())

    @property
    def urls(self) -> list[str]:
        return [f"https://{s.route.host}" for s in self.services if s.route]


def host_allowed(host: str, stack: str, domain: str) -> bool:
    """A stack may claim ``<stack>.<domain>`` and ``<word>-<stack>.<domain>``,
    nothing else: never another stack's name, a real service's or a deeper
    name the wildcard certificate wouldn't cover."""
    if host == f"{stack}.{domain}":
        return True
    prefix = host.removesuffix(f"-{stack}.{domain}")
    return prefix != host and re.fullmatch(r"[a-z0-9]{1,20}", prefix) is not None


def check_files(files: dict[str, bytes], rules: Rules | None = None) -> list[str]:
    rules = rules or rules_mod.current()
    problems = []
    if len(files) > rules.max_files:
        problems.append(f"{len(files)} files; a stack may have at most {rules.max_files}")
    if sum(len(v) for v in files.values()) > MAX_TOTAL_BYTES:
        problems.append(f"the files add up to more than {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
    for path, content in files.items():
        if not clean_path(path):
            problems.append(f"{path!r} isn't a relative path inside the stack")
        elif len(content) > MAX_FILE_BYTES:
            problems.append(f"{path} is over {MAX_FILE_BYTES // 1024} KB")
    return problems


def clean_path(path: str) -> str | None:
    """``path`` as a normal relative path, or None if it isn't one."""
    if not isinstance(path, str) or not path or len(path) > 200 or "\\" in path or "\0" in path:
        return None
    if path.startswith("/"):
        return None
    norm = posixpath.normpath(path)
    if norm == "." or norm.startswith("../") or norm == "..":
        return None
    return norm


def parse(name: str, files: dict[str, bytes], domain: str, rules: Rules | None = None) -> Plan:
    """The plan for stack ``name`` from its files, or SpecError. ``rules``:
    the proving rules (rules.py), the ones in force if not given."""
    rules = rules or rules_mod.current()
    problems: list[str] = []
    notes: list[str] = []
    if not isinstance(name, str) or not STACK_NAME.fullmatch(name):
        raise SpecError([f"{name!r} isn't a stack name: lowercase letters, digits and single dashes, "
                         "starting with a letter, at most 30 characters"])
    problems += check_files(files, rules)
    paths = {clean_path(p): p for p in files if clean_path(p)}
    compose_path = next((paths[c] for c in COMPOSE_FILES if c in paths), None)
    if compose_path is None:
        raise SpecError(problems + [f"no compose file ({', '.join(COMPOSE_FILES)})"])
    try:
        raw = yaml.safe_load(files[compose_path].decode())
    except (UnicodeDecodeError, yaml.YAMLError) as err:
        raise SpecError(problems + [f"{compose_path} isn't valid YAML: {err}"]) from err
    if not isinstance(raw, dict):
        raise SpecError(problems + [f"{compose_path} isn't a compose file"])

    for key in raw:
        if not isinstance(key, str) or (key not in TOP_KEYS and not key.startswith("x-")):
            problems.append(f"top-level {key!r} isn't supported (only services and volumes)")
    if "name" in raw or "networks" in raw:
        notes.append("top-level name and networks are ignored: the stack is proving-" + name)

    volumes_raw = raw.get("volumes") or {}
    volumes: list[str] = []
    if not isinstance(volumes_raw, dict):
        problems.append("top-level volumes must be a mapping of names")
    else:
        for vname, vconf in volumes_raw.items():
            if not isinstance(vname, str) or not _VOLUME.fullmatch(vname):
                problems.append(f"volume name {vname!r} isn't allowed")
            elif vconf not in (None, {}):
                problems.append(f"volume {vname}: driver, driver_opts, external and name aren't allowed; "
                                "declare it with no settings")
            else:
                volumes.append(vname)

    services_raw = raw.get("services")
    if not isinstance(services_raw, dict) or not services_raw:
        raise SpecError(problems + ["no services"])
    if len(services_raw) > rules.max_services:
        problems.append(f"{len(services_raw)} services; a stack may have at most {rules.max_services}")

    services: dict[str, Service] = {}
    for sname, sraw in services_raw.items():
        svc = _service(name, sname, sraw, paths, set(volumes), domain, problems, notes, rules)
        if svc:
            services[svc.name] = svc

    for svc in services.values():
        for dep in svc.depends_on:
            if dep not in services_raw:
                problems.append(f"service {svc.name}: depends_on names {dep!r}, which isn't a service")
    hosts = [s.route.host for s in services.values() if s.route]
    if len(hosts) != len(set(hosts)):
        problems.append("two services claim the same hostname")
    if not hosts and services:
        notes.append(f"no service has proving labels, so nothing is reachable at https://{name}.{domain}")

    if problems:
        raise SpecError(problems)
    order = _start_order(services)
    if order is None:
        raise SpecError(["depends_on has a cycle"])
    return Plan(name=name, services=tuple(services[s] for s in order), volumes=tuple(volumes),
                notes=tuple(dict.fromkeys(notes)))


def _service(stack: str, sname, sraw, paths: dict[str, str], volumes: set[str], domain: str,
             problems: list[str], notes: list[str], rules: Rules = rules_mod.DEFAULT) -> Service | None:
    if not isinstance(sname, str) or not _SERVICE.fullmatch(sname):
        problems.append(f"service name {sname!r} isn't allowed: lowercase letters and digits, with single - or _ "
                        "between them, at most 40 characters")
        return None
    if sname.startswith(RESERVED_PREFIX):
        problems.append(f"service name {sname} can't start with {RESERVED_PREFIX}")
        return None
    where = f"service {sname}"
    if not isinstance(sraw, dict):
        problems.append(f"{where}: expected a mapping")
        return None
    start = len(problems)
    for key in sraw:
        if key in IGNORED_SERVICE_KEYS:
            notes.append(f"{where}: {IGNORED_SERVICE_KEYS[key]}")
        elif key == "env_file":
            problems.append(f"{where}: env_file isn't allowed; put the variables under environment")
        elif key not in SERVICE_KEYS:
            problems.append(f"{where}: {key!r} isn't allowed in a proving stack")

    image = sraw.get("image")
    build = _build(where, sraw.get("build"), paths, problems) if "build" in sraw else None
    if build is None and "build" not in sraw:
        if not isinstance(image, str) or not _IMAGE.fullmatch(image):
            problems.append(f"{where}: needs an image (or a build)")
        elif ":" not in image.rsplit("/", 1)[-1] and "@" not in image:
            problems.append(f"{where}: image {image} needs a tag or digest (for example :latest)")
    elif image is not None:
        notes.append(f"{where}: image is ignored because it has a build")
        image = None

    route = _route(stack, where, sraw.get("labels"), domain, problems, notes)
    aliases = []
    for key in ("container_name", "hostname"):
        if key in sraw:
            value = sraw[key]
            if isinstance(value, str) and value.startswith(RESERVED_PREFIX):
                problems.append(f"{where}: {key} {value} can't start with {RESERVED_PREFIX}")
            elif isinstance(value, str) and _ALIAS.fullmatch(value):
                aliases.append(value)
                notes.append(f"{where}: {key} {value} becomes a name the other services can reach it by")
            else:
                problems.append(f"{where}: {key} {value!r} isn't a valid name")

    svc = Service(
        name=sname,
        image=image,
        build=build,
        command=_command(where, "command", sraw.get("command"), problems),
        entrypoint=_command(where, "entrypoint", sraw.get("entrypoint"), problems),
        environment=_environment(where, sraw.get("environment"), problems),
        mounts=_mounts(where, sraw.get("volumes"), volumes, problems),
        depends_on=_depends_on(where, sraw.get("depends_on"), problems),
        working_dir=_abs_path(where, "working_dir", sraw.get("working_dir"), problems),
        user=_user(where, sraw.get("user"), problems),
        route=route,
        memory=_memory(where, sraw.get("mem_limit"), problems, rules),
        cpus=_cpus(where, sraw.get("cpus"), problems, rules),
        aliases=tuple(dict.fromkeys(aliases)),
    )
    return svc if len(problems) == start else None


def _build(where: str, raw, paths: dict[str, str], problems: list[str]) -> Build | None:
    if isinstance(raw, str):
        raw = {"context": raw}
    if not isinstance(raw, dict):
        problems.append(f"{where}: build must be a folder or a mapping")
        return None
    if unknown := set(raw) - BUILD_KEYS:
        problems.append(f"{where}: build {', '.join(sorted(map(str, unknown)))} isn't allowed "
                        "(only context, dockerfile and args)")
        return None
    context_raw = str(raw.get("context", "."))
    context = "" if context_raw in (".", "./") else clean_path(context_raw)
    if context is None:
        problems.append(f"{where}: build context {context_raw!r} must be a folder inside the stack's files")
        return None
    dockerfile = clean_path(str(raw.get("dockerfile", "Dockerfile")))
    full = posixpath.join(context, dockerfile) if dockerfile and context else dockerfile
    if not dockerfile or full not in paths:
        problems.append(f"{where}: no {full or raw.get('dockerfile')} in the stack's files")
        return None
    args = raw.get("args") or {}
    if isinstance(args, list):
        args = dict(a.split("=", 1) if "=" in a else (a, "") for a in map(str, args))
    if not isinstance(args, dict):
        problems.append(f"{where}: build args must be a mapping")
        return None
    return Build(context=context, dockerfile=dockerfile,
                 args=tuple((str(k), "" if v is None else str(v)) for k, v in args.items()))


def _route(stack: str, where: str, raw, domain: str, problems: list[str], notes: list[str]) -> Route | None:
    if raw is None:
        return None
    if isinstance(raw, list):
        raw = dict(str(item).split("=", 1) if "=" in str(item) else (str(item), "") for item in raw)
    if not isinstance(raw, dict):
        problems.append(f"{where}: labels must be a mapping")
        return None
    host = port = None
    for key, value in raw.items():
        key, value = str(key), "" if value is None else str(value)
        if key == "caddy" or key.startswith(("caddy.", "caddy_")):
            problems.append(f"{where}: caddy labels aren't allowed; use the proving labels "
                            f'(proving: "http://{stack}.{domain}", proving.reverse_proxy: "{{{{upstreams 8080}}}}")')
        elif key == "proving":
            host = value.removeprefix("http://").rstrip("/")
            if not host_allowed(host, stack, domain):
                problems.append(f"{where}: the proving label must be http://{stack}.{domain} "
                                f"or http://<word>-{stack}.{domain}, not {value!r}")
                host = None
        elif key == "proving.reverse_proxy":
            m = _UPSTREAMS.fullmatch(value.strip())
            if not m or not 1 <= int(m.group(1)) <= 65535:
                problems.append(f'{where}: proving.reverse_proxy must be "{{{{upstreams <port>}}}}", not {value!r}')
            else:
                port = int(m.group(1))
        elif key.startswith(("proving.", "proving_")):
            problems.append(f"{where}: only the proving and proving.reverse_proxy labels are allowed, not {key}")
        else:
            notes.append(f"{where}: label {key} is ignored")
    if (host is None) != (port is None):
        if not any(p.startswith(where) and "proving" in p for p in problems):
            problems.append(f"{where}: proving and proving.reverse_proxy go together")
        return None
    return Route(host, port) if host else None


def _command(where: str, key: str, raw, problems: list[str]) -> tuple[str, ...] | str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list) and all(isinstance(x, (str, int, float)) for x in raw):
        return tuple(str(x) for x in raw)
    problems.append(f"{where}: {key} must be a string or a list of strings")
    return None


def _environment(where: str, raw, problems: list[str]) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        pairs = []
        for item in raw:
            k, _, v = str(item).partition("=")
            pairs.append((k, v))
    elif isinstance(raw, dict):
        pairs = [(str(k), "" if v is None else ("true" if v is True else "false" if v is False else str(v)))
                 for k, v in raw.items()]
    else:
        problems.append(f"{where}: environment must be a mapping or a list")
        return ()
    for k, _ in pairs:
        if not _ENV_KEY.fullmatch(k):
            problems.append(f"{where}: environment variable name {k!r} isn't valid")
    return tuple(pairs)


def _mounts(where: str, raw, volumes: set[str], problems: list[str]) -> tuple[Mount, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        problems.append(f"{where}: volumes must be a list")
        return ()
    mounts = []
    for item in raw:
        source = target = None
        read_only = False
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) == 1:
                problems.append(f"{where}: volume {item} needs a name (name:{item})")
                continue
            source, target = parts[0], parts[1]
            if len(parts) == 3 and parts[2] in ("ro", "rw"):
                read_only = parts[2] == "ro"
            elif len(parts) > 2:
                problems.append(f"{where}: volume {item!r} has options other than ro or rw")
                continue
        elif isinstance(item, dict):
            if item.get("type", "volume") != "volume" or set(item) - {"type", "source", "target", "read_only"}:
                problems.append(f"{where}: only named volumes are allowed (type: volume, source, target, read_only)")
                continue
            source, target, read_only = item.get("source"), item.get("target"), bool(item.get("read_only"))
        else:
            problems.append(f"{where}: volume {item!r} isn't understood")
            continue
        source = str(source or "")
        if source.startswith((".", "/", "~", "$")) or "/" in source:
            problems.append(f"{where}: {source}:{target} is a host mount, which proving stacks can't use; "
                            "use a named volume, or bake the file into an image with a build")
            continue
        if source not in volumes:
            problems.append(f"{where}: volume {source} isn't declared under the top-level volumes")
            continue
        if not isinstance(target, str) or not target.startswith("/") or ".." in target.split("/"):
            problems.append(f"{where}: volume target {target!r} must be an absolute path")
            continue
        mounts.append(Mount(source, target, read_only))
    return tuple(mounts)


def _depends_on(where: str, raw, problems: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(str(x) for x in raw)
    if isinstance(raw, dict):
        return tuple(str(x) for x in raw)
    problems.append(f"{where}: depends_on must be a list or a mapping")
    return ()


def _abs_path(where: str, key: str, raw, problems: list[str]) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.startswith("/"):
        problems.append(f"{where}: {key} must be an absolute path")
        return None
    return raw


def _user(where: str, raw, problems: list[str]) -> str | None:
    if raw is None:
        return None
    raw = str(raw)
    if not _USER.fullmatch(raw):
        problems.append(f"{where}: user {raw!r} isn't valid")
        return None
    return raw


def _memory(where: str, raw, problems: list[str], rules: Rules = rules_mod.DEFAULT) -> int:
    if raw is None:
        return rules.memory
    m = _MEMORY.fullmatch(str(raw).strip())
    if not m:
        problems.append(f"{where}: mem_limit {raw!r} isn't a size like 512m or 1g")
        return rules.memory
    value = float(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2).lower()]
    if value > rules.max_memory:
        problems.append(f"{where}: mem_limit {raw} is over the {rules_mod.size_text(rules.max_memory)} "
                        "a proving service may have")
    elif value < 16 * 1024 ** 2:
        problems.append(f"{where}: mem_limit {raw} is under 16m")
    return int(value)


def _cpus(where: str, raw, problems: list[str], rules: Rules = rules_mod.DEFAULT) -> float:
    if raw is None:
        return rules.cpus
    try:
        value = float(raw)
    except (TypeError, ValueError):
        problems.append(f"{where}: cpus {raw!r} isn't a number")
        return rules.cpus
    if not 0.1 <= value <= rules.max_cpus:
        problems.append(f"{where}: cpus must be from 0.1 to {rules.max_cpus:g}")
    return value


def _start_order(services: dict[str, Service]) -> list[str] | None:
    """Services ordered so each starts after what it depends on; None for a cycle."""
    order: list[str] = []
    state: dict[str, int] = {}

    def visit(name: str) -> bool:
        if state.get(name) == 2:
            return True
        if state.get(name) == 1:
            return False
        state[name] = 1
        for dep in services[name].depends_on:
            if not visit(dep):
                return False
        state[name] = 2
        order.append(name)
        return True

    for name in services:
        if not visit(name):
            return None
    return order
