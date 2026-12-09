"""The Docker broker: look at the main daemon's containers, never change them.

It reaches Docker through docker-proxy with the ``docker-broker`` profile
(``../docker-proxy/profiles.yaml``), which also lets the proving broker run
proving stacks; this broker only ever lists, inspects and reads logs. On top
of that, it only shows containers whose names the
agent's ``brokers.docker.containers`` grant covers (policy.py keeps the
sensitive ones out of ``"*"``), never returns environment variables (compose
files put secrets there), and caps what logs return.

Docker accepts an ID prefix wherever it takes a name, so a name is never
passed through: it's looked up in the container list first, checked against
the grant by its real name, and Docker is then asked by full ID.

No exec, no restart, no create: creating a container is root on the host, and
exec is close to it.
"""

from __future__ import annotations

import json
import os
import re
import time

import httpx

from ..config import DockerGrant, Profile
from .policy import DENIED_CONTAINERS, text_ok, permitted

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
LINE_MAX = 2000  # characters kept of one log line
LOG_BYTES_MAX = 2 * 1024 * 1024  # read at most this much of a log response
TEXT_MAX = 60_000  # characters one call returns


def docker_client() -> httpx.Client:
    host = os.environ.get("DOCKER_HOST", "tcp://docker-proxy:2375")
    if host.startswith("unix://"):
        return httpx.Client(transport=httpx.HTTPTransport(uds=host.removeprefix("unix://")), base_url="http://docker",
                            timeout=20)
    return httpx.Client(base_url=host.replace("tcp://", "http://", 1), timeout=20)


def allowed(grant: DockerGrant, name: str) -> bool:
    return permitted(name, grant.containers, DENIED_CONTAINERS)


def demux(raw: bytes) -> list[str]:
    """Docker's log stream for a container without a TTY: frames of an
    8-byte header (stream, 0, 0, 0, size) and that many bytes. A TTY
    container's logs are plain text."""
    if len(raw) < 8 or raw[0] not in (0, 1, 2) or raw[1:4] != b"\0\0\0":
        return raw.decode(errors="replace").splitlines()
    out, i = bytearray(), 0
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        out += raw[i + 8:i + 8 + size]
        i += 8 + size
    return out.decode(errors="replace").splitlines()


def curated(info: dict) -> dict:
    """What inspect may show: no environment, no full labels, no host paths
    beyond where things are mounted."""
    state = info.get("State") or {}
    cfg = info.get("Config") or {}
    host = info.get("HostConfig") or {}
    labels = cfg.get("Labels") or {}
    return {
        "name": (info.get("Name") or "").lstrip("/"),
        "image": cfg.get("Image"),
        "created": info.get("Created"),
        "state": {k: state.get(k) for k in ("Status", "Running", "Restarting", "OOMKilled", "ExitCode", "Error",
                                            "StartedAt", "FinishedAt")},
        "health": (state.get("Health") or {}).get("Status"),
        "last_health_checks": [
            {"start": h.get("Start"), "exit": h.get("ExitCode"), "output": (h.get("Output") or "")[:300]}
            for h in ((state.get("Health") or {}).get("Log") or [])[-3:]
        ],
        "restart_count": info.get("RestartCount"),
        "restart_policy": (host.get("RestartPolicy") or {}).get("Name"),
        "memory_limit": host.get("Memory"),
        "networks": sorted(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys()),
        "mounts": [{"to": m.get("Destination"), "type": m.get("Type"), "rw": m.get("RW")}
                   for m in info.get("Mounts") or []],
        "compose": {k.removeprefix("com.docker.compose."): v for k, v in labels.items()
                    if k in ("com.docker.compose.project", "com.docker.compose.service",
                             "com.docker.compose.project.working_dir")},
    }


def tools(Tool, ToolError) -> list:  # noqa: N803 - the server's classes, passed in to avoid an import cycle
    def grant(profile: Profile) -> DockerGrant:
        if profile.brokers.docker is None:
            raise ToolError(f"{profile.name} may not use the docker broker")
        return profile.brokers.docker

    def get(path: str, params: dict | None = None) -> httpx.Response:
        try:
            with docker_client() as c:
                resp = c.get(path, params=params)
        except httpx.HTTPError as err:
            raise ToolError(f"couldn't reach docker-proxy: {err}") from err
        if resp.status_code == 404:
            raise ToolError("no such container")
        if resp.status_code >= 400:
            raise ToolError(f"Docker answered {resp.status_code}")
        return resp

    def listing() -> list[tuple[str, dict]]:
        return [(((c.get("Names") or ["?"])[0]).lstrip("/"), c) for c in get("/containers/json", {"all": "1"}).json()]

    def resolve(g: DockerGrant, args: dict) -> tuple[str, str]:
        """(name, full id) of the container named exactly ``container``."""
        name = str(args.get("container", "")).lstrip("/")
        if not NAME.fullmatch(name):
            raise ToolError("container: give a container's name, as `containers` lists it")
        for real, c in listing():
            if real == name:
                if not allowed(g, real):
                    break
                return real, str(c.get("Id"))
        raise ToolError(f"{name} isn't one of the containers this agent may look at")

    def containers(profile: Profile, args: dict) -> str:
        g = grant(profile)
        rows = [f"{name}\t{c.get('Image')}\t{c.get('State')}\t{c.get('Status')}"
                for name, c in listing() if allowed(g, name)]
        if not rows:
            return "No containers this agent may look at."
        return "name\timage\tstate\tstatus\n" + "\n".join(sorted(rows))

    def inspect(profile: Profile, args: dict) -> str:
        g = grant(profile)
        name, cid = resolve(g, args)
        info = get(f"/containers/{cid}/json").json()
        if (info.get("Name") or "").lstrip("/") != name:
            raise ToolError("the container changed while looking it up; try again")
        return json.dumps(curated(info), indent=1)

    def read_logs(cid: str, params: dict) -> bytes:
        try:
            with docker_client() as c, c.stream("GET", f"/containers/{cid}/logs", params=params) as resp:
                if resp.status_code >= 400:
                    raise ToolError(f"Docker answered {resp.status_code}")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf += chunk
                    if len(buf) >= LOG_BYTES_MAX:
                        break
                return bytes(buf[:LOG_BYTES_MAX])
        except httpx.HTTPError as err:
            raise ToolError(f"couldn't reach docker-proxy: {err}") from err

    def logs(profile: Profile, args: dict) -> str:
        g = grant(profile)
        _name, cid = resolve(g, args)
        lines = args.get("lines", 100)
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
            raise ToolError("lines: a whole number above 0")
        lines = min(lines, g.log_lines)
        params = {"stdout": "1", "stderr": "1", "timestamps": "1", "tail": str(lines)}
        since = args.get("since_minutes")
        if since is not None:
            if not isinstance(since, int) or isinstance(since, bool) or since < 1:
                raise ToolError("since_minutes: a whole number above 0")
            params["since"] = str(int(time.time()) - since * 60)
        text = demux(read_logs(cid, params))
        contains = str(args.get("contains") or "")
        if contains and not text_ok(contains):
            raise ToolError("contains: no matching on what redaction hides (password=, token:, Bearer …, a URL's password)")
        if contains:
            text = [ln for ln in text if contains.lower() in ln.lower()]
        if not text:
            return "No log lines." + (f" (Filtered to lines containing {contains!r}.)" if contains else "")
        note = f"Last {lines} lines" + (f", filtered to those containing {contains!r}" if contains else "") + ":\n"
        out = note + "\n".join(ln[:LINE_MAX] for ln in text)
        return out[:TEXT_MAX] + ("\n(cut short)" if len(out) > TEXT_MAX else "")

    return [
        Tool("containers", "List the containers this agent may look at: name, image, state and status.",
             {"type": "object", "properties": {}, "additionalProperties": False}, containers),
        Tool("inspect", "One container's state, health checks, restart count, image, networks and mounts. "
             "Environment variables are never shown.",
             {"type": "object", "properties": {"container": {"type": "string"}}, "required": ["container"],
              "additionalProperties": False}, inspect),
        Tool("logs", "A container's most recent log lines, with timestamps. Optionally only the last "
             "`since_minutes`, and only lines containing `contains` (case-insensitive, applied to those lines).",
             {"type": "object", "properties": {
                 "container": {"type": "string"},
                 "lines": {"type": "integer", "minimum": 1, "description": "How many lines from the end."},
                 "since_minutes": {"type": "integer", "minimum": 1},
                 "contains": {"type": "string"},
             }, "required": ["container"], "additionalProperties": False}, logs),
    ]
