"""Asking for, answering and keeping a proving stack's links (proving/links.py).

An agent can ask (the proving broker's ``link`` tool); only a person can
answer, from the dashboard, Discord or the server's command line. Nothing an
agent can call allows a link, and a compose file can't ask for one.

``Links`` is the one place that changes them, so the three things that make
a link stay in step: its row (``proving_links``), the relay's list, and the
forwarder on the stack's network. The row is the record; the other two are
made from it, and made again whenever they could have drifted (an up, the
reaper's pass, a restart).
"""

from __future__ import annotations

import logging
import os
import re
import threading

from ..permissions import request as permission_request
from ..proving import links as L
from ..proving import rules as rules_mod
from ..proving.links import Link
from ..proving.runner import ProvingError, may_manage

log = logging.getLogger("brokers.proving_links")

KIND = "link"
# The relay's list, in a folder only the brokers write (compose.yaml).
DEFAULT_LIST = "/run/brokers/proving-links/links.json"


def main_containers() -> list[dict]:
    """Every container on the main daemon, through the brokers' read-only
    docker-proxy."""
    import httpx

    from .docker_read import docker_client

    try:
        with docker_client() as c:
            resp = c.get("/containers/json", params={"all": "1"})
    except httpx.HTTPError as err:
        raise ProvingError(f"couldn't ask Docker about the real services: {err}") from err
    if resp.status_code >= 400:
        raise ProvingError(f"Docker answered {resp.status_code} when asked about the real services")
    return resp.json()


def target_info(target: str, containers: list[dict]) -> dict:
    """What a link to ``target`` would reach, or why there can't be one."""
    found = next((c for c in containers if target in [n.lstrip("/") for n in c.get("Names") or []]), None)
    if found is None:
        raise ProvingError(f"there's no container called {target} on the server; use its name as `docker ps` "
                           "shows it")
    labels = found.get("Labels") or {}
    project = labels.get("com.docker.compose.project", "")
    never = set(rules_mod.current().never_link)
    if project in never or target in never:
        raise ProvingError(f"{target} is part of {project or target}, which is never linked to a proving stack")
    networks = sorted(((found.get("NetworkSettings") or {}).get("Networks") or {}))
    if L.RELAY_NETWORK not in networks:
        raise ProvingError(f"{target} isn't on the {L.RELAY_NETWORK} network, which is as far as links reach")
    return {
        "image": str(found.get("Image") or ""),
        "project": project,
        "service": labels.get("com.docker.compose.service", ""),
        "running": found.get("State") == "running",
        "ports": sorted({int(p["PrivatePort"]) for p in found.get("Ports") or []
                         if p.get("Type", "tcp") == "tcp" and p.get("PrivatePort")}),
        # Caddy asks someone else who the visitor is before letting them in.
        # A link doesn't pass Caddy, so that check isn't in the way.
        "guarded": any("forward_auth" in f"{k} {v}" for k, v in labels.items() if k.startswith("caddy")),
    }


_UPSTREAM_PORT = re.compile(r"\{\{\s*upstreams\s+(?:https?\s+)?(\d{1,5})\s*\}\}")


def caddy_route(labels: dict) -> tuple[str | None, int | None]:
    """The host Caddy serves a container at and the port it sends traffic
    to, from its caddy labels (``caddy.@x.host``, ``caddy.reverse_proxy:
    "@x {{upstreams http 80}}"``), so a person can link to a service by
    name without looking up its port."""
    host = port = None
    for k, v in sorted(labels.items()):
        if not k.startswith("caddy"):
            continue
        v = str(v)
        if k.endswith(".host") and host is None:
            host = v.split()[0] if v.split() else None
        elif k.endswith("reverse_proxy") and port is None:
            m = _UPSTREAM_PORT.search(v)
            if m and 1 <= int(m.group(1)) <= 65535:
                port = int(m.group(1))
    if host is None:
        plain = str(labels.get("caddy", "")).split(",")[0].strip()
        host = plain if plain and "*" not in plain else None
    return host, port


def linkable(containers: list[dict]) -> list[dict]:
    """The real services a stack could be linked to: containers on the
    relay's network outside the rules' never list, each with the host and
    port Caddy serves it at (the port to link to), and its other ports."""
    never = set(rules_mod.current().never_link)
    out = []
    for c in containers:
        names = [n.lstrip("/") for n in c.get("Names") or []]
        if not names:
            continue
        labels = c.get("Labels") or {}
        project = labels.get("com.docker.compose.project", "")
        if project in never or names[0] in never:
            continue
        if L.RELAY_NETWORK not in ((c.get("NetworkSettings") or {}).get("Networks") or {}):
            continue
        host, port = caddy_route(labels)
        ports = sorted({int(p["PrivatePort"]) for p in c.get("Ports") or []
                        if p.get("Type", "tcp") == "tcp" and p.get("PrivatePort")})
        out.append({"container": names[0], "project": project, "service": labels.get("com.docker.compose.service", ""),
                    "host": host, "port": port or (ports[0] if len(ports) == 1 else None), "ports": ports,
                    "running": c.get("State") == "running",
                    "guarded": any("forward_auth" in f"{k} {v}" for k, v in labels.items() if k.startswith("caddy"))})
    return sorted(out, key=lambda x: (x["port"] is None, x["project"] or x["container"], x["container"]))


def view(row: dict) -> dict:
    """A link's row in the shape every permission request has
    (permissions.py), with the link's own details under ``detail``."""
    link = Link(row["stack"], row["target"], int(row["port"]))
    info = row.get("info") or {}
    out = permission_request(KIND, link.subject, row["state"], row["requested_at"], None, row.get("answered_by"))
    out["id"] = row["id"]
    out["detail"] = {
        "stack": link.stack, "target": link.target, "port": link.port, "address": link.address,
        "reason": row.get("reason") or "", "requested_by": row["requested_by"], "run_id": row.get("run_id"),
        "answered_at": row.get("answered_at"),
        "image": info.get("image", ""), "project": info.get("project", ""), "guarded": bool(info.get("guarded")),
    }
    return out


class Links:
    def __init__(self, get_runner, get_log, containers=main_containers, list_file: str | None = None):
        self.get_runner, self.get_log, self.containers = get_runner, get_log, containers
        self.list_file = list_file or os.environ.get("PROVING_LINKS_FILE", DEFAULT_LIST)
        self.lock = threading.Lock()

    # ── reading ─────────────────────────────────────────────────────────

    def of(self, stack: str | None = None, run_ids: list[str] | None = None, state: str | None = None) -> list[dict]:
        return [view(r) for r in self.get_log().links(stack, run_ids, state)]

    def allowed(self, stack: str) -> tuple[Link, ...]:
        """The links an up of ``stack`` connects again. Without the
        database there are none: a link is never guessed."""
        try:
            rows = self.get_log().links(stack, state="allowed")
        except Exception:
            log.exception("couldn't read %s's links; it comes up without them", stack)
            return ()
        return tuple(Link(r["stack"], r["target"], int(r["port"])) for r in rows)

    # ── asking ──────────────────────────────────────────────────────────

    def _check(self, stack: str, target: str, port, owner: str) -> tuple[Link, dict]:
        try:
            link = Link(stack, target, port)
        except ValueError as err:
            raise ProvingError(str(err)) from err
        found = self.get_runner().stacks().get(stack)
        if found is None:
            raise ProvingError(f"there's no proving stack called {stack}; start it first")
        if not may_manage(owner, found["owner"]):
            raise ProvingError(f"{stack} belongs to someone else ({found['owner']})")
        return link, target_info(target, self.containers())

    def request(self, stack: str, target: str, port, owner: str, run_id: str | None, reason: str) -> dict:
        """An agent asks. Nothing is connected; the request waits for a person."""
        link, info = self._check(stack, target, port, owner)
        plog = self.get_log()
        rows = plog.links(stack)
        if not any((r["target"], r["port"]) == (link.target, link.port) for r in rows) \
                and len(rows) >= rules_mod.current().max_links:
            raise ProvingError(f"{stack} already has {len(rows)} links asked for or allowed, the most one stack "
                               "may have")
        row = plog.link_request(link.stack, link.target, link.port, owner, run_id, reason, info)
        if row["state"] == "waiting" and row.get("run_id") == run_id:
            plog.event(stack, owner, "link-asked", f"Asked to reach {link.target}:{link.port}. {reason}".strip(),
                       run_id)
        return view(row)

    def grant(self, stack: str, target: str, port, who: str) -> str:
        """A person links a stack outright (the command line)."""
        link, info = self._check(stack, target, port, "cli")
        row = self.get_log().link_request(link.stack, link.target, link.port, who, None, "", info, state="allowed")
        return self.answer(row["id"], True, who)

    # ── answering (a person only) ───────────────────────────────────────

    def answer(self, link_id: int, allow: bool, who: str) -> str:
        """Allow a link and connect it, or keep it blocked (which also takes
        an allowed one away). ``who`` is the person."""
        plog, runner = self.get_log(), self.get_runner()
        row = plog.link(link_id)
        if row is None:
            raise ProvingError("that link request is gone (its stack was taken down)")
        link = Link(row["stack"], row["target"], int(row["port"]))
        if not allow:
            plog.link_answer(link_id, "blocked", who)
            self.sync()
            runner.unlink(link, "dashboard")
            plog.event(link.stack, who, "link-blocked", f"{link.target}:{link.port} is blocked for this stack.")
            return f"{link.stack} can't reach {link.target}:{link.port}."
        if link.stack not in runner.stacks():
            raise ProvingError(f"{link.stack} isn't running any more")
        # As it is now, not as it was when asked: it may have gone, or moved.
        target_info(link.target, self.containers())
        plog.link_answer(link_id, "allowed", who)
        self.sync()
        text = runner.link(link, "dashboard")
        plog.event(link.stack, who, "link-allowed", text)
        return text

    # ── keeping the relay's list right ──────────────────────────────────

    def sync(self) -> None:
        """Write the relay's list from the allowed links of stacks that
        exist, and forget the links of stacks that don't. If the links can't
        be read, the list is left as it is."""
        runner, plog = self.get_runner(), self.get_log()
        with self.lock:
            live = set(runner.stacks()) | set(runner.busy)
            if gone := plog.links_keep(live):
                log.info("forgot %d links of stacks that are gone", gone)
            rows = plog.links(state="allowed")
            L.write_list(self.list_file, [Link(r["stack"], r["target"], int(r["port"])) for r in rows
                                          if r["stack"] in live])

    def sync_quietly(self) -> None:
        try:
            # The relay waits for this folder, whether or not there's a list yet.
            os.makedirs(os.path.dirname(self.list_file), exist_ok=True)
        except OSError:
            log.exception("couldn't make the folder for the link relay's list")
        try:
            self.sync()
        except Exception:
            log.exception("couldn't bring the link relay's list up to date")
