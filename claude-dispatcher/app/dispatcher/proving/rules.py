"""The proving rules: the limits every proving stack runs under, and which
real services a stack may never be linked to.

They live in ``proving/rules.yaml`` at the top of the repo, which the
dashboard's Proving rules page edits (a commit on the server's checkout or a
pull request, like the agent editor). The brokers mount that folder and read
the file again whenever it changes, so a save takes effect without a restart:
for new ups, builds, links and extensions. Containers already running keep
the limits they were made with.

A missing file means the defaults below. A file that doesn't parse is
ignored with an error in the log, and the last good version (or the
defaults) stays in force, so a bad edit can't loosen anything by accident.

What isn't here, because it's what keeps a stack in its sandbox rather than
a limit: the firewall, the separate daemon, the refused compose keys, the
capabilities and no-new-privileges. Those stay in code.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import yaml

log = logging.getLogger("dispatcher.proving.rules")

MB = 1024 * 1024
GB = 1024 * MB

# Bounds on what the file may say, so a typo can't make a stack unbounded or
# unstartable. Generous: these are sanity checks, not policy.
MIN_MEMORY = 16 * MB
MAX_SERVICE_MEMORY = 64 * GB
MAX_SERVICE_CPUS = 64.0
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([kmg]?)b?", re.I)


class RulesError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Rules:
    # Each service, unless its compose file asks for more (up to the max).
    memory: int = 512 * MB
    max_memory: int = 2 * GB
    cpus: float = 1.0
    max_cpus: float = 2.0
    processes: int = 512
    log_mb: int = 30
    # Each stack.
    max_services: int = 8
    max_files: int = 200
    max_image_bytes: int = 4 * GB
    # Each image build.
    build_memory: int = 2 * GB
    build_cpus: float = 2.0
    build_minutes: int = 15
    build_idle_minutes: int = 5
    # Expiry. Agents' own lifetime is in their grant (agent.yaml).
    lifetime_days: int = 7
    extend_days: int = 7
    max_days: int = 30
    keep_files_days: int = 30
    # Links to real services.
    max_links: int = 3
    never_link: tuple[str, ...] = ("caddy", "keycloak", "alpenglow_dashboard", "crowdsec", "kopia", "pihole",
                                   "signoz", "docker-proxy", "postgres", "redis", "claude-dispatcher")

    def to_json(self) -> dict:
        out = asdict(self)
        out["never_link"] = list(self.never_link)
        return out


DEFAULT = Rules()


def size_text(n: int) -> str:
    """512m, 2g: how the file writes a size."""
    if n % GB == 0:
        return f"{n // GB}g"
    if n % MB == 0:
        return f"{n // MB}m"
    return str(n)


def size_words(n: int) -> str:
    """4 GB, 512 MB: how a message says a size."""
    return f"{n / GB:g} GB" if n >= GB else f"{n / MB:g} MB"


def _size(value, where: str, problems: list[str]) -> int | None:
    m = _SIZE.fullmatch(str(value).strip()) if isinstance(value, (str, int, float)) else None
    if not m or isinstance(value, bool):
        problems.append(f"{where}: {value!r} isn't a size like 512m or 2g")
        return None
    return int(float(m.group(1)) * {"": 1, "k": 1024, "m": MB, "g": GB}[m.group(2).lower()])


def _int(value, where: str, lo: int, hi: int, problems: list[str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        problems.append(f"{where}: {value!r} isn't a whole number")
        return None
    if not lo <= value <= hi:
        problems.append(f"{where}: {value} must be from {lo} to {hi}")
        return None
    return value


def _num(value, where: str, lo: float, hi: float, problems: list[str]) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{where}: {value!r} isn't a number")
        return None
    if not lo <= value <= hi:
        problems.append(f"{where}: {value:g} must be from {lo:g} to {hi:g}")
        return None
    return float(value)


# section -> key in the file -> (field, kind, bounds)
LAYOUT: dict[str, dict[str, tuple[str, str, tuple]]] = {
    "service": {
        "memory": ("memory", "size", (MIN_MEMORY, MAX_SERVICE_MEMORY)),
        "max_memory": ("max_memory", "size", (MIN_MEMORY, MAX_SERVICE_MEMORY)),
        "cpus": ("cpus", "num", (0.1, MAX_SERVICE_CPUS)),
        "max_cpus": ("max_cpus", "num", (0.1, MAX_SERVICE_CPUS)),
        "processes": ("processes", "int", (16, 100_000)),
        "logs_mb": ("log_mb", "int", (3, 3000)),
    },
    "stack": {
        "max_services": ("max_services", "int", (1, 64)),
        "max_files": ("max_files", "int", (1, 5000)),
        "max_image": ("max_image_bytes", "size", (64 * MB, 256 * GB)),
    },
    "build": {
        "memory": ("build_memory", "size", (64 * MB, MAX_SERVICE_MEMORY)),
        "cpus": ("build_cpus", "num", (0.1, MAX_SERVICE_CPUS)),
        "timeout_minutes": ("build_minutes", "int", (1, 24 * 60)),
        "idle_minutes": ("build_idle_minutes", "int", (1, 24 * 60)),
    },
    "expiry": {
        "lifetime_days": ("lifetime_days", "int", (1, 365)),
        "extend_days": ("extend_days", "int", (1, 365)),
        "max_days": ("max_days", "int", (1, 365)),
        "keep_files_days": ("keep_files_days", "int", (1, 3650)),
    },
    "links": {
        "max_per_stack": ("max_links", "int", (0, 50)),
        "never": ("never_link", "names", ()),
    },
}


def from_dict(raw) -> Rules:
    """Rules from the file's parsed YAML; a key left out keeps its default.
    Every problem is listed at once."""
    if raw is None:
        return DEFAULT
    if not isinstance(raw, dict):
        raise RulesError(["the rules file must be a mapping of sections"])
    problems: list[str] = []
    values: dict = {}
    for section, body in raw.items():
        if section not in LAYOUT:
            problems.append(f"{section!r} isn't a section (only {', '.join(LAYOUT)})")
            continue
        if body is None:
            continue
        if not isinstance(body, dict):
            problems.append(f"{section} must be a mapping")
            continue
        for key, value in body.items():
            spec = LAYOUT[section].get(key)
            if spec is None:
                problems.append(f"{section}.{key} isn't a setting")
                continue
            name, kind, bounds = spec
            where = f"{section}.{key}"
            if kind == "size":
                got = _size(value, where, problems)
                if got is not None and not bounds[0] <= got <= bounds[1]:
                    problems.append(f"{where}: {value} must be from {size_text(bounds[0])} to {size_text(bounds[1])}")
                    got = None
            elif kind == "int":
                got = _int(value, where, *bounds, problems)
            elif kind == "num":
                got = _num(value, where, *bounds, problems)
            else:
                if value is None:
                    value = []
                if not isinstance(value, list) or not all(isinstance(v, str) and _NAME.fullmatch(v) for v in value):
                    problems.append(f"{where} must be a list of service or container names")
                    got = None
                else:
                    got = tuple(dict.fromkeys(value))
            if got is not None:
                values[name] = got
    rules = Rules(**{**{f.name: getattr(DEFAULT, f.name) for f in fields(Rules)}, **values})
    if rules.memory > rules.max_memory:
        problems.append("service.memory can't be more than service.max_memory")
    if rules.cpus > rules.max_cpus:
        problems.append("service.cpus can't be more than service.max_cpus")
    if rules.lifetime_days > rules.max_days:
        problems.append("expiry.lifetime_days can't be more than expiry.max_days")
    if rules.extend_days > rules.max_days:
        problems.append("expiry.extend_days can't be more than expiry.max_days")
    if problems:
        raise RulesError(problems)
    return rules


def parse(text: str) -> Rules:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise RulesError([f"isn't valid YAML: {err}"]) from err
    return from_dict(raw)


def default_path() -> Path:
    """``PROVING_RULES``, or ``proving/rules.yaml`` in the repo this code is in
    (the command line runs from a checkout)."""
    env = os.environ.get("PROVING_RULES")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[4] / "proving" / "rules.yaml"


class _Cache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.key: tuple | None = None
        self.rules: Rules = DEFAULT
        self.error: str | None = None


_cache = _Cache()


def current(path: Path | None = None) -> Rules:
    """The rules in force: the file as it is now, re-read when it changes."""
    p = path or default_path()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), None, None)
    with _cache.lock:
        if key == _cache.key:
            return _cache.rules
        _cache.key = key
        if key[1] is None:
            _cache.rules, _cache.error = DEFAULT, None
            return DEFAULT
        try:
            _cache.rules, _cache.error = parse(p.read_text()), None
        except (OSError, UnicodeDecodeError) as err:
            _cache.error = f"couldn't read {p}: {err}"
            log.error("proving rules: %s; keeping the last good rules", _cache.error)
        except RulesError as err:
            _cache.error = f"{p} has problems: {'; '.join(err.problems)}"
            log.error("proving rules: %s; keeping the last good rules", _cache.error)
        return _cache.rules


def load_error() -> str | None:
    """Why the file on disk isn't the one in force, if it isn't."""
    current()
    return _cache.error


def file_text(path: Path | None = None) -> str | None:
    try:
        return (path or default_path()).read_text()
    except OSError:
        return None
