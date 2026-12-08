"""The proving broker: lets an agent start, look at and take down proving
stacks (``dispatcher/proving``), and nothing else.

Unlike the other brokers it changes things, so it runs as its own service
(``proving-broker`` in compose.yaml) with its own socket and the
``docker-proving`` docker-proxy profile, and the read-only brokers never
get that access. Creating containers is root on the host whatever the proxy
allows, so what keeps an agent to proving stacks is this code and the
runner's: a compose file is parsed into a plan and every container's
settings are built from it (spec.py, runner.py), only things labelled as
proving stacks are ever changed, and an agent can only change the stacks it
started. The proving firewall keeps the stacks themselves off the LAN.

An agent's grant (``brokers.proving`` in agent.yaml) sets how many stacks it
may have at once and how long they live. Expired stacks are taken down by
the reaper, which runs inside this service.
"""

from __future__ import annotations

import logging
import os
import threading

from ..config import Profile, ProvingGrant
from ..proving import spec
from ..proving.runner import ProvingError, Runner, Settings

log = logging.getLogger("brokers.proving")

UP_WAIT_SECONDS = 70  # the egress proxy gives a broker call 90
REAP_EVERY_SECONDS = 600
MAX_LOG_LINES = 300

_runner: Runner | None = None
_runner_lock = threading.Lock()


def settings_from_env() -> Settings:
    return Settings(
        domain=os.environ.get("PROVING_DOMAIN", Settings.domain),
        dns=tuple(d.strip() for d in os.environ.get("PROVING_DNS", "").split(",") if d.strip()),
        subnet_prefix=os.environ.get("PROVING_SUBNET_PREFIX", Settings.subnet_prefix),
    )


def runner() -> Runner:
    global _runner
    with _runner_lock:
        if _runner is None:
            import docker

            _runner = Runner(docker.DockerClient(base_url=os.environ.get("DOCKER_HOST", "tcp://docker-proxy:2375"),
                                                 version="auto", timeout=900), settings_from_env())
        return _runner


def owner(profile: Profile) -> str:
    return f"agent:{profile.name}"


def start_reaper(get_runner=runner, every: float = REAP_EVERY_SECONDS) -> threading.Thread:
    def loop():
        stop = threading.Event()
        while not stop.wait(every):
            try:
                if gone := get_runner().reap():
                    log.info("reaped expired proving stacks: %s", ", ".join(gone))
            except Exception:
                log.exception("reaping proving stacks failed")

    t = threading.Thread(target=loop, name="proving-reaper", daemon=True)
    t.start()
    return t


def tools(Tool, ToolError, get_runner=runner, up_wait: float = UP_WAIT_SECONDS) -> list:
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

        def work():
            try:
                result["text"] = r.up(plan, files, owner(profile), g.ttl_days * 86400, g.max_stacks)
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
        try:
            return get_runner().restart(name_arg(args), owner(profile))
        except ProvingError as err:
            raise ToolError(str(err)) from err

    def down(profile: Profile, args: dict) -> str:
        grant(profile)
        try:
            return get_runner().down(name_arg(args), owner(profile))
        except ProvingError as err:
            raise ToolError(str(err)) from err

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
