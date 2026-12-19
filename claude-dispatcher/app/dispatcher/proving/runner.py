"""Runs proving stacks on the proving daemon: a rootless Docker daemon of
its own, run by the ``proving`` user (proving/README.md). Nothing here ever
talks to the main daemon, and ``up`` refuses a daemon that isn't rootless,
so a stack can't land next to the real services by mistake. An escape from
a stack's container is that unprivileged user, the daemon's disk is its
own, and the host's firewall rule for that user covers everything the
daemon does: containers, builds, ``ADD <url>`` and image pulls alike.

Every container's settings are built here from a ``spec.Plan``, never taken
from the compose file, so each one gets the same limits: Docker's default
capabilities minus NET_RAW, MKNOD and AUDIT_WRITE, no-new-privileges, a
memory (with no extra swap), CPU and process cap, capped logs, named volumes
only, and no published ports. ``up`` also refuses a daemon that can't
enforce those caps (a rootless daemon needs cgroup delegation for them).

An image brings settings of its own, so every image is looked at before a
container is made from it (``_vet``), and the container is made from the
image that was looked at, by id. Docker copies an image's labels onto its
containers, where the proving ingress would read ``proving`` ones as Caddy
config, so an image carrying any is refused. So is one over the size limit.

What belongs to a stack is found by its labels, and only things carrying
``house.acbc.proving.stack`` are ever stopped, removed or restarted. Each
stack has its own network (``proving-<name>``), so its services find each
other by name without seeing other stacks. The proving ingress is attached
to the network of every stack with a routed service and reaches that
service by its container name; it listens on a unix socket only, so a stack
has nothing of it to connect to. Image builds run on the daemon's default
bridge, which no stack is on, with a time limit and a memory and CPU cap.

A stack's network is its record: it carries the owner, the expiry and the
images pulled for it, and is recreated on every ``up``. One stack changes at
a time, but different stacks don't wait for each other.
"""

from __future__ import annotations

import io
import posixpath
import tarfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from .links import FORWARDER_SOCKET_DIR, HOST_SOCKET_DIR, Link
from . import rules as rules_mod
from .spec import Plan, clean_path

# Not under "proving.": the proving ingress reads every label with that
# prefix as Caddy config.
LABEL_STACK = "house.acbc.proving.stack"
LABEL_OWNER = "house.acbc.proving.owner"
LABEL_EXPIRES = "house.acbc.proving.expires"
LABEL_SERVICE = "house.acbc.proving.service"
# On the network: the images pulled for the stack that weren't here before,
# comma-separated, so down can take them away again.
LABEL_IMAGES = "house.acbc.proving.images"
# On a container: the image as the compose file named it ("built here" for a
# build), since the container itself is made from an image id.
LABEL_IMAGE_REF = "house.acbc.proving.image"
# On a link's forwarder (links.py), in place of LABEL_SERVICE: "target:port".
LABEL_LINK = "house.acbc.proving.link"
# The container on the proving daemon whose image forwarders are made from
# (proving/ingress.compose.yaml starts it once, so the image is pinned and
# pulled like every other).
LINK_IMAGE_CONTAINER = "proving-link-image"
LINK_MEMORY = 32 * 1024 * 1024
LINK_CONNECTIONS = 32
# How long a new link waits for the relay to make its socket folder.
LINK_WAIT_SECONDS = 10

# Labels the proving ingress reads as Caddy config (`proving`), or that are
# this module's own record. A container gets its image's labels, so an image
# with any of these isn't run. `caddy` too: the proving daemon has no main
# Caddy, but an image that carries Caddy config has no business in a trial.
RESERVED_LABELS = ("caddy", "proving", "house.acbc.proving.")

# Docker's defaults, minus raw sockets, device nodes and the audit log.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID", "SETPCAP",
                "NET_BIND_SERVICE", "SYS_CHROOT", "SETFCAP")
# Processes, build limits, image size and log size come from the proving
# rules (rules.py, proving/rules.yaml), read at each use.
LOG_LINES_MAX = 500
LINE_MAX = 1000
SETTLE_SECONDS = 4


class ProvingError(Exception):
    """A refused or failed action, worded for whoever asked."""


@dataclass(frozen=True)
class Settings:
    domain: str = "proving.acbc.house"
    # DNS servers for trials, e.g. the server's LAN IP for Pi-hole. Empty
    # leaves Docker's default.
    dns: tuple[str, ...] = ()
    # Stack networks are <prefix>.<1-254>.0/24, inside the proving daemon.
    subnet_prefix: str = "172.30"
    # The proving ingress's container (proving/ingress.compose.yaml).
    ingress: str = "proving-ingress"

    @classmethod
    def from_env(cls, env) -> Settings:
        def listed(key: str) -> tuple[str, ...]:
            return tuple(v.strip() for v in env.get(key, "").split(",") if v.strip())

        return cls(domain=env.get("PROVING_DOMAIN", cls.domain), dns=listed("PROVING_DNS"),
                   subnet_prefix=env.get("PROVING_SUBNET_PREFIX", cls.subnet_prefix))


# Where the proving daemon's API is: proving-api, a filtered proxy in front
# of the rootless daemon's socket (claude-dispatcher/compose.yaml).
DEFAULT_DOCKER_HOST = "tcp://proving-api:2375"


def connect(env):
    """A client for the proving daemon (never the main one: DOCKER_HOST is
    not read)."""
    import docker

    return docker.DockerClient(base_url=env.get("PROVING_DOCKER_HOST", DEFAULT_DOCKER_HOST), version="auto",
                               timeout=900)


# Owners that stand for a person: the command line on the server, and the
# dashboard (a signed-in admin, through the dispatcher). They manage every
# stack; an agent only its own.
PEOPLE = ("cli", "dashboard")


def effective_expiry(label: int, moved: int | None) -> int:
    """A stack's expiry: one a person set since its last up, or else the
    one its network was labelled with at that up."""
    return int(moved) if moved else int(label or 0)


def may_manage(owner: str, stack_owner: str) -> bool:
    return owner in PEOPLE or owner == stack_owner


class Runner:
    def __init__(self, client, settings: Settings | None = None, now=time.time, sleep=time.sleep):
        self.client = client
        self.settings = settings or Settings()
        self.now = now
        self.sleep = sleep
        # Held only for bookkeeping, never across a build or a pull.
        self.guard = threading.Lock()
        # The stacks being changed right now: name -> owner.
        self.busy: dict[str, str] = {}
        # How each stack's last up or down went: name -> (owner, text).
        self.status: dict[str, tuple[str, str]] = {}

    def status_of(self, name: str, owner: str) -> str | None:
        found = self.status.get(name)
        return found[1] if found and may_manage(owner, found[0]) else None

    # ── reading ─────────────────────────────────────────────────────────

    def stacks(self) -> dict[str, dict]:
        """Every stack, from its network's labels: owner, expires, images, network."""
        found = {}
        for net in self.client.networks.list(filters={"label": LABEL_STACK}):
            labels = net.attrs.get("Labels") or {}
            name = labels.get(LABEL_STACK)
            if name and net.name == f"proving-{name}":
                found[name] = {"owner": labels.get(LABEL_OWNER, ""),
                               "expires": int(labels.get(LABEL_EXPIRES, "0") or 0),
                               "images": [i for i in labels.get(LABEL_IMAGES, "").split(",") if i],
                               "network": net}
        return found

    def containers(self, name: str) -> list:
        """Everything of a stack: its services and its links' forwarders."""
        return self.client.containers.list(all=True, filters={"label": f"{LABEL_STACK}={name}"})

    def services(self, name: str) -> list:
        """A stack's own containers, by service name."""
        return sorted((c for c in self.containers(name) if LABEL_LINK not in c.labels),
                      key=lambda c: c.labels.get(LABEL_SERVICE, ""))

    def links(self, name: str) -> list[dict]:
        """A stack's links as they run: the forwarders there are."""
        out = []
        for c in self.containers(name):
            target, _, port = c.labels.get(LABEL_LINK, "").rpartition(":")
            if target and port.isdigit():
                link = Link(name, target, int(port))
                out.append({"target": target, "port": int(port), "address": link.address, "state": c.status})
        return sorted(out, key=lambda ln: (ln["target"], ln["port"]))

    def _stack(self, name: str, owner: str) -> dict:
        stack = self.stacks().get(name)
        if stack is None:
            raise ProvingError(f"there's no proving stack called {name}")
        if not may_manage(owner, stack["owner"]):
            raise ProvingError(f"{name} belongs to someone else ({stack['owner']}), so you can't change it")
        return stack

    def ps(self, owner: str) -> str:
        stacks = {n: s for n, s in self.stacks().items() if may_manage(owner, s["owner"])}
        working = {n: st for n, (who, st) in self.status.items()
                   if n not in stacks and may_manage(owner, who) and not st.startswith("removed")}
        if not stacks and not working:
            return "No proving stacks."
        lines = []
        for name in sorted(stacks):
            s = stacks[name]
            urls, services = [], []
            for c in self.services(name):
                host = c.labels.get("proving", "").removeprefix("http://")
                if host:
                    urls.append(f"https://{host}")
                services.append(f"{c.labels.get(LABEL_SERVICE, c.name)} {c.status}")
            expires = datetime.fromtimestamp(s["expires"], UTC).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(f"{name} ({s['owner']}, expires {expires}): {', '.join(urls) or 'no URL'}")
            lines.append("  " + (", ".join(services) or "no containers"))
            for ln in self.links(name):
                lines.append(f"  linked to {ln['target']}:{ln['port']}: connect to {ln['address']} "
                             f"(forwarder {ln['state']})")
            last = self.status_of(name, owner)
            if last and not last.startswith("ready"):
                lines.append(f"  last up: {last}")
        for name, st in sorted(working.items()):
            lines.append(f"{name}: {st}")
        return "\n".join(lines)

    def logs(self, name: str, service: str, lines: int, owner: str) -> str:
        self._stack(name, owner)
        lines = max(1, min(int(lines), LOG_LINES_MAX))
        for c in self.containers(name):
            if c.labels.get(LABEL_SERVICE) == service:
                raw = c.logs(tail=lines, timestamps=True)
                text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
                out = [ln[:LINE_MAX] for ln in text.splitlines()[-lines:]]
                return "\n".join(out) or f"{service} has written no logs."
        raise ProvingError(f"{name} has no service called {service}")

    def describe(self, expiry=None) -> list[dict]:
        """Every stack as data, for the dashboard: owner, expiry (``expiry``
        maps a name to one someone set, which replaces the label's), its
        sites, and each service's state and limits."""
        expiry = expiry or {}
        out = []
        for name, s in sorted(self.stacks().items()):
            services, urls = [], []
            for c in self.services(name):
                attrs = c.attrs or {}
                state = attrs.get("State") or {}
                host_cfg = attrs.get("HostConfig") or {}
                host = c.labels.get("proving", "").removeprefix("http://")
                if host:
                    urls.append(f"https://{host}")
                services.append({
                    "name": c.labels.get(LABEL_SERVICE, c.name),
                    "image": c.labels.get(LABEL_IMAGE_REF) or (attrs.get("Config") or {}).get("Image") or "",
                    "state": c.status,
                    "exit_code": state.get("ExitCode"),
                    "oom_killed": bool(state.get("OOMKilled")),
                    "started_at": _iso(state.get("StartedAt")),
                    "finished_at": _iso(state.get("FinishedAt")),
                    "restarts": int(attrs.get("RestartCount") or 0),
                    "url": f"https://{host}" if host else None,
                    "memory": int(host_cfg.get("Memory") or 0) or None,
                    "cpus": (int(host_cfg.get("NanoCpus") or 0) / 1e9) or None,
                })
            expires = effective_expiry(s["expires"], expiry.get(name))
            out.append({"name": name, "owner": s["owner"], "expires": expires, "urls": urls,
                        "services": services, "links": self.links(name),
                        "working": self._working(name), "last_up": self._last(name)})
        # Being started for the first time: nothing to read yet but how far it got.
        for name, who in sorted(self.busy.items()):
            if not any(st["name"] == name for st in out):
                out.append({"name": name, "owner": who, "expires": 0, "urls": [], "services": [], "links": [],
                            "working": self._working(name) or "starting", "last_up": None})
        return out

    def _working(self, name: str) -> str | None:
        """What a change to the stack is doing right now, if one is running."""
        return (self.status.get(name) or ("", "working"))[1] if name in self.busy else None

    def _last(self, name: str) -> str | None:
        """How the last up or down went, unless it simply worked."""
        found = self.status.get(name)
        return found[1] if found and found[1] != "ready" and name not in self.busy else None

    def daemon(self) -> dict:
        """How the proving daemon is: reachable, rootless, enforcing limits,
        and whether the ingress runs."""
        try:
            info = self.client.info()
        except Exception as err:
            return {"reachable": False, "error": _short(err)[:200]}
        ingress = self._ingress()
        return {
            "reachable": True,
            "rootless": "name=rootless" in (info.get("SecurityOptions") or []),
            "limits": all(info.get(k) for k in ("MemoryLimit", "CpuCfsQuota", "PidsLimit")),
            "ingress": bool(ingress) and getattr(ingress, "status", "running") == "running",
            "version": info.get("ServerVersion"),
            "containers": info.get("Containers"),
            "images": info.get("Images"),
        }

    # ── changing ────────────────────────────────────────────────────────

    def _begin(self, name: str, owner: str) -> None:
        """Take stack ``name`` for one change; call with the guard held."""
        if name in self.busy:
            raise ProvingError(f"another change to {name} is in progress; try again in a minute")
        self.busy[name] = owner

    def _end(self, name: str) -> None:
        with self.guard:
            self.busy.pop(name, None)

    def up(self, plan: Plan, files: dict[str, bytes], owner: str, ttl_seconds: int,
           max_stacks: int | None = None, links: tuple[Link, ...] = (),
           limits: dict[str, tuple[int | None, float | None]] | None = None) -> str:
        """Start (or replace) a stack. Volumes are kept across ups. ``links``
        are the links a person has allowed it (links.py): their forwarders
        are made again, since an up replaces every container."""
        name = plan.name
        with self.guard:
            existing = self.stacks().get(name)
            if existing and not may_manage(owner, existing["owner"]):
                raise ProvingError(f"{name} belongs to someone else ({existing['owner']}); pick another name")
            if not existing and max_stacks is not None:
                # Counting the ones still being built, so starting several
                # at once doesn't get past the limit.
                mine = {n for n, st in self.stacks().items() if st["owner"] == owner}
                mine |= {n for n, who in self.busy.items() if who == owner}
                if len(mine) >= max_stacks:
                    raise ProvingError(f"you already have {len(mine)} proving stacks ({', '.join(sorted(mine))}), "
                                       f"the most allowed; take one down first")
            self._begin(name, owner)
        pulled: list[str] = []
        try:
            return self._up(plan, files, owner, ttl_seconds, existing, pulled, links, limits or {})
        except Exception as err:
            text = str(err) if isinstance(err, ProvingError) else type(err).__name__
            self.status[name] = (owner, f"failed: {text}")
            if name not in self.stacks():
                # Nothing of the stack is left to find these by later.
                self._drop_images(name, pulled)
            raise
        finally:
            self._end(name)

    def _up(self, plan: Plan, files: dict[str, bytes], owner: str, ttl_seconds: int, existing: dict | None,
            pulled: list[str], links: tuple[Link, ...] = (),
            limits: dict[str, tuple[int | None, float | None]] | None = None) -> str:
        name = plan.name
        self._check_daemon()
        routed = any(svc.route for svc in plan.services)
        if routed and self._ingress() is None:
            raise ProvingError(f"the proving ingress ({self.settings.ingress}) isn't running on the proving daemon; "
                               "start it (proving/README.md, Setup)")
        hosts = {svc.route.host for svc in plan.services if svc.route}
        for c in self.client.containers.list(all=True, filters={"label": LABEL_STACK}):
            theirs = c.labels.get("proving", "").removeprefix("http://")
            if theirs in hosts and c.labels.get(LABEL_STACK) != name:
                raise ProvingError(f"{theirs} is already the address of the {c.labels.get(LABEL_STACK)} stack; "
                                   "pick another name")
        self.status[name] = (owner, "checking")

        # Images first, so a failed build leaves the old version running.
        images: dict[str, str] = {}
        notes = list(plan.notes)
        for svc in plan.services:
            if svc.build:
                self.status[name] = (owner, f"building {svc.name}")
                images[svc.name] = self._build(name, svc, files, notes, pulled)
            else:
                self.status[name] = (owner, f"pulling {svc.image}")
                image = self._pull(svc.image, notes, pulled)
                self._vet(image, svc.image)
                images[svc.name] = image.id

        self.status[name] = (owner, "replacing the old containers" if existing else "creating the network")
        for c in self.containers(name):
            c.remove(force=True, v=True)
        if existing:
            self._remove_network(existing["network"])
        expires = int(self.now() + ttl_seconds)
        labels = {LABEL_STACK: name, LABEL_OWNER: owner, LABEL_EXPIRES: str(expires)}
        net_name = f"proving-{name}"
        kept = sorted({*(existing["images"] if existing else ()), *pulled})
        self._create_network(net_name, {**labels, LABEL_IMAGES: ",".join(kept)})
        if routed:
            self._attach_ingress(net_name)

        for vol in plan.volumes:
            vname = f"proving-{name}_{vol}"
            if not self.client.volumes.list(filters={"name": vname, "label": f"{LABEL_STACK}={name}"}):
                self.client.volumes.create(name=vname, labels={LABEL_STACK: name})

        for svc in plan.services:
            self.status[name] = (owner, f"starting {svc.name}")
            container = self._create_container(name, svc, images[svc.name], net_name, labels,
                                               (limits or {}).get(svc.name))
            container.start()

        taken = {n for svc in plan.services for n in (svc.name, *svc.aliases)}
        for link in links:
            if link.stack != name:
                continue
            if clash := taken & set(link.aliases):
                notes.append(f"the link to {link.target}:{link.port} isn't connected: this version has a service "
                             f"called {sorted(clash)[0]}, the name the link answers to")
                continue
            try:
                self._start_forwarder(link, net_name, labels)
            except ProvingError as err:
                notes.append(f"the link to {link.target}:{link.port} isn't connected: {err}")

        self.status[name] = (owner, "settling")
        self.sleep(SETTLE_SECONDS)
        report = [f"{name} is up: {', '.join(plan.urls) or 'no URL (no service has proving labels)'}"]
        for c in self.services(name):
            c.reload()
            svc_name = c.labels.get(LABEL_SERVICE, c.name)
            state = c.attrs.get("State") or {}
            line = f"- {svc_name}: {c.status}"
            if c.status != "running":
                line += f" (exit {state.get('ExitCode')}{', out of memory' if state.get('OOMKilled') else ''})"
                tail = c.logs(tail=20).decode(errors="replace").splitlines()
                line += "\n  " + "\n  ".join(t[:LINE_MAX] for t in tail[-20:]) if tail else ""
            report.append(line)
        report.append(f"Expires {datetime.fromtimestamp(expires, UTC):%Y-%m-%d %H:%M UTC}.")
        report += [f"Note: {n}" for n in notes]
        self.status[name] = (owner, "ready")
        return "\n".join(report)

    def down(self, name: str, owner: str) -> str:
        with self.guard:
            self._begin(name, owner)
        try:
            stack = self._stack(name, owner)
            self._remove(name, stack)
            self.status[name] = (owner, "removed")
            return f"{name} is gone, with its volumes and the images built or pulled for it."
        finally:
            self._end(name)

    def restart(self, name: str, owner: str) -> str:
        self._stack(name, owner)
        names = []
        for c in self.containers(name):
            c.restart(timeout=10)
            if LABEL_LINK not in c.labels:
                names.append(c.labels.get(LABEL_SERVICE, c.name))
        return f"Restarted {', '.join(sorted(names)) or 'nothing'} in {name}."

    def set_limits(self, name: str, service: str, memory: int, cpus: float, owner: str) -> str:
        """Change a running service's memory and CPUs in place (no restart),
        within the proving rules."""
        rules = rules_mod.current()
        if not 16 * 1024 * 1024 <= memory <= rules.max_memory:
            raise ProvingError(f"memory must be from 16m to {rules_mod.size_text(rules.max_memory)}")
        if not 0.1 <= cpus <= rules.max_cpus:
            raise ProvingError(f"CPUs must be from 0.1 to {rules.max_cpus:g}")
        self._stack(name, owner)
        for c in self.services(name):
            if c.labels.get(LABEL_SERVICE) == service:
                try:
                    # The API directly: docker-py's update() can't set NanoCpus,
                    # which is how the container was made.
                    api = self.client.api
                    resp = api._post_json(api._url("/containers/{0}/update", c.id),
                                          data={"Memory": memory, "MemorySwap": memory, "NanoCpus": int(cpus * 1e9)})
                    api._raise_for_status(resp)
                except Exception as err:
                    raise ProvingError(f"couldn't change {service}'s limits: {_short(err)[:300]}") from err
                return f"{service} now has {rules_mod.size_text(memory)} and {cpus:g} CPUs."
        raise ProvingError(f"{name} has no service called {service}")

    def link(self, link: Link, owner: str) -> str:
        """Connect a stack to a real service's port, which a person allowed
        (links.py): a forwarder on the stack's network that answers to the
        target's name. The relay must already have the link in its list."""
        name = link.stack
        with self.guard:
            self._begin(name, owner)
        try:
            stack = self._stack(name, owner)
            taken = {n for c in self.services(name) for n in (c.labels.get(LABEL_SERVICE), c.name) if n}
            if clash := taken & set(link.aliases):
                raise ProvingError(f"{name} has a service called {sorted(clash)[0]}, the name the link would "
                                   "answer to; rename it and up again")
            labels = {LABEL_STACK: name, LABEL_OWNER: stack["owner"], LABEL_EXPIRES: str(stack["expires"])}
            self._start_forwarder(link, f"proving-{name}", labels)
            return f"{name} can reach {link.target}:{link.port} now, at {link.address}."
        finally:
            self._end(name)

    def unlink(self, link: Link, owner: str) -> bool:
        """Take a link's forwarder away. True if there was one."""
        found = False
        for c in self.containers(link.stack):
            if c.labels.get(LABEL_LINK) == f"{link.target}:{link.port}":
                c.remove(force=True, v=True)
                found = True
        return found

    def _link_image(self) -> str:
        try:
            holder = self.client.containers.get(LINK_IMAGE_CONTAINER)
            image = (holder.attrs or {}).get("Image")
        except Exception:
            image = None
        if not image:
            raise ProvingError(f"the image links are made from isn't on the proving daemon ({LINK_IMAGE_CONTAINER} "
                               "is missing); start the ingress project again (proving/README.md, Setup)")
        return image

    def _start_forwarder(self, link: Link, net_name: str, stack_labels: dict):
        """A link's forwarder: every connection to the target's name and port
        on the stack's network goes into the link's unix socket, and nowhere
        else. It gets its own stack's socket folder, read-only, and nothing
        of the trial's."""
        import docker.types

        image = self._link_image()
        self.unlink(link, "")
        sock = f"{FORWARDER_SOCKET_DIR}/{link.socket_name}"
        container = None
        waited = 0.0
        while True:
            try:
                container = self.client.containers.create(
                    image=image,
                    # `__` can't be in a service's name, so no service is called this.
                    name=f"proving-{link.stack}__link_{link.target}_{link.port}",
                    entrypoint=["socat"],
                    command=[f"TCP-LISTEN:{link.port},fork,reuseaddr,max-children={LINK_CONNECTIONS}",
                             f"UNIX-CONNECT:{sock}"],
                    labels={**stack_labels, LABEL_LINK: f"{link.target}:{link.port}",
                            "com.docker.compose.project": f"proving-{link.stack}"},
                    network=net_name,
                    networking_config={net_name: self.client.api.create_endpoint_config(aliases=list(link.aliases))},
                    # Root in here is the proving user outside, whose group may open the socket.
                    mounts=[docker.types.Mount(target=FORWARDER_SOCKET_DIR,
                                               source=f"{HOST_SOCKET_DIR}/{link.stack}", type="bind",
                                               read_only=True)],
                    read_only=True,
                    mem_limit=LINK_MEMORY,
                    memswap_limit=LINK_MEMORY,
                    nano_cpus=int(0.25 * 1e9),
                    pids_limit=LINK_CONNECTIONS * 2,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    privileged=False,
                    restart_policy={"Name": "unless-stopped"},
                    log_config=docker.types.LogConfig(type="json-file", config={"max-size": "1m", "max-file": "1"}),
                )
                break
            except Exception as err:
                # The relay makes the folder when it reads its list, a moment after it's written.
                if "bind source path does not exist" not in str(err) or waited >= LINK_WAIT_SECONDS:
                    if "bind source path does not exist" in str(err):
                        raise ProvingError("the link relay hasn't opened this link (is proving-links running? "
                                           "proving/README.md, Links)") from err
                    raise ProvingError(f"couldn't make the link's forwarder: {_short(err)}") from err
                self.sleep(0.5)
                waited += 0.5
        container.start()
        return container

    def reap(self, expiry=None) -> list[str]:
        """Take down every stack past its expiry, and anything labelled for a
        stack that no longer exists (what a failed up or a crash left behind).
        ``expiry`` maps a name to an expiry someone set on the dashboard
        (+N days, or a date on the Settings tab), which replaces the one in
        the network's labels, since those can't change. Returns the expired
        stacks' names."""
        gone = []
        now = self.now()
        expiry = expiry or {}
        for name, stack in self.stacks().items():
            expires = effective_expiry(stack["expires"], expiry.get(name))
            if not stack["expires"] or expires >= now:
                continue
            with self.guard:
                if name in self.busy:
                    continue
                self.busy[name] = stack["owner"]
            try:
                self._remove(name, stack)
                self.status[name] = (stack["owner"], "removed (expired)")
                gone.append(name)
            finally:
                self._end(name)
        # A recreated ingress has lost its place on the stacks' networks.
        for name in self.stacks():
            if name not in self.busy and any(c.labels.get("proving") for c in self.containers(name)):
                _quietly(lambda name=name: self._attach_ingress(f"proving-{name}"))
        # With the guard held, so no up can start between looking and removing.
        with self.guard:
            live = set(self.stacks()) | set(self.busy)
            for c in self.client.containers.list(all=True, filters={"label": LABEL_STACK}):
                if c.labels.get(LABEL_STACK) not in live:
                    _quietly(lambda c=c: c.remove(force=True, v=True))
            for vol in self.client.volumes.list(filters={"label": LABEL_STACK}):
                if ((vol.attrs or {}).get("Labels") or {}).get(LABEL_STACK) not in live:
                    _quietly(lambda vol=vol: vol.remove(force=True))
            for image in self.client.images.list(filters={"label": LABEL_STACK}):
                if (image.labels or {}).get(LABEL_STACK) not in live:
                    _quietly(lambda image=image: self.client.images.remove(image.id, force=True))
        return gone

    # ── pieces ──────────────────────────────────────────────────────────

    def _remove(self, name: str, stack: dict) -> None:
        for c in self.containers(name):
            # v: with the unnamed volumes an image's VOLUME lines made.
            c.remove(force=True, v=True)
        self._remove_network(stack["network"])
        for vol in self.client.volumes.list(filters={"label": f"{LABEL_STACK}={name}"}):
            vol.remove(force=True)
        self._drop_images(name, stack["images"])

    def _check_daemon(self) -> None:
        """Refuse any daemon but a rootless one that enforces the caps."""
        info = self.client.info()
        if "name=rootless" not in (info.get("SecurityOptions") or []):
            raise ProvingError("this Docker daemon isn't rootless, and proving stacks only run on the proving "
                               "daemon; check PROVING_DOCKER_HOST (proving/README.md)")
        missing = [what for key, what in (("MemoryLimit", "memory"), ("CpuCfsQuota", "CPU"), ("PidsLimit", "process"))
                   if not info.get(key)]
        if missing:
            raise ProvingError(f"the proving daemon can't enforce {', '.join(missing)} limits (cgroup delegation "
                               "is missing); rerun proving/setup-host.sh")

    def _ingress(self):
        try:
            return self.client.containers.get(self.settings.ingress)
        except Exception:
            return None

    def _attach_ingress(self, net_name: str) -> None:
        """Put the ingress on a stack's network, so it can reach the routed
        service by name. Fine if it's there already."""
        try:
            self.client.networks.get(net_name).connect(self.settings.ingress)
        except Exception as err:
            if "already exists" not in str(err):
                raise ProvingError(f"couldn't attach the proving ingress to {net_name}: {_short(err)}") from err

    def _remove_network(self, network) -> None:
        _quietly(lambda: network.disconnect(self.settings.ingress, force=True))
        network.remove()

    def _drop_images(self, name: str, pulled: list[str]) -> None:
        """Remove the images built for a stack, and the ones pulled for it
        unless something else uses them."""
        for image in self.client.images.list(filters={"label": f"{LABEL_STACK}={name}"}):
            # Still used by a container elsewhere: the next reap tries again.
            _quietly(lambda image=image: self.client.images.remove(image.id, force=True))
        for ref in pulled:
            # Not forced: Docker refuses while any container, a real
            # service's included, uses the image.
            _quietly(lambda ref=ref: self.client.images.remove(ref))

    def _image(self, ref: str):
        try:
            return self.client.images.get(ref)
        except Exception:
            return None

    def _pull(self, ref: str, notes: list[str], pulled: list[str]):
        """Pull ``ref`` and return the image. ``pulled`` gains it if it wasn't
        here before, so it can be removed with the stack."""
        had = self._image(ref)
        try:
            self.client.images.pull(ref)
        except Exception as err:
            # A registry hiccup (Docker Hub's rate limit) needn't stop a
            # stack whose image is already here. Only for an image that came
            # from a registry: one built here (another stack's) has no
            # digest and is never a stand-in.
            if had is None or not (had.attrs or {}).get("RepoDigests"):
                raise ProvingError(f"couldn't pull {ref}: {_short(err)}") from err
            notes.append(f"couldn't pull {ref} ({_short(err)[:120]}); used the copy already here")
        image = self._image(ref)
        if image is None:
            raise ProvingError(f"couldn't pull {ref}: it isn't here after the pull")
        if had is None and ref not in pulled:
            pulled.append(ref)
        return image

    def _vet(self, image, what: str, built_for: str | None = None) -> None:
        """Refuse an image that would bring something past the rules.
        ``built_for`` is the stack an image was just built for: it carries
        that stack's label, put there by the build."""
        attrs = image.attrs or {}
        config = attrs.get("Config") or {}
        labels = config.get("Labels") or {}
        bad = sorted(k for k in labels if k.startswith(RESERVED_LABELS)
                     and not (built_for and k == LABEL_STACK and labels[k] == built_for))
        if bad:
            raise ProvingError(f"{what} carries labels the proving ingress reads as its own "
                               f"({', '.join(bad[:5])}), so it can't run as a proving stack")
        most = rules_mod.current().max_image_bytes
        if int(attrs.get("Size") or 0) > most:
            raise ProvingError(f"{what} is over the {rules_mod.size_words(most)} a proving image may be")

    def _create_network(self, net_name: str, labels: dict) -> None:
        import docker.types

        prefix = self.settings.subnet_prefix
        with self.guard:  # two ups at once mustn't pick the same subnet
            used = set()
            for net in self.client.networks.list():
                for cfg in ((net.attrs.get("IPAM") or {}).get("Config") or []):
                    subnet = cfg.get("Subnet", "")
                    if subnet.startswith(prefix + "."):
                        used.add(subnet)
            free = next((f"{prefix}.{i}.0/24" for i in range(1, 255) if f"{prefix}.{i}.0/24" not in used), None)
            if free is None:
                raise ProvingError("no free subnet for another proving stack; take some down")
            ipam = docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=free)])
            self.client.networks.create(net_name, driver="bridge", ipam=ipam, labels=labels, enable_ipv6=False)

    def _build(self, name: str, svc, files: dict[str, bytes], notes: list[str], pulled: list[str]) -> str:
        """Build a service's image and return its id."""
        import json

        rules = rules_mod.current()
        tag = f"proving-{name}_{svc.name}:latest"
        context = svc.build.context
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for path, content in sorted(files.items()):
                rel = clean_path(path)
                if rel is None:
                    continue
                if context:
                    if not rel.startswith(context + "/"):
                        continue
                    rel = posixpath.relpath(rel, context)
                info = tarfile.TarInfo(rel)
                info.size, info.mode, info.mtime = len(content), 0o644, 0
                tar.addfile(info, io.BytesIO(content))
        buf.seek(0)
        params = {
            "t": tag, "dockerfile": svc.build.dockerfile, "rm": "1", "forcerm": "1",
            # A base image that's already here is used as it is, so a
            # registry's rate limit doesn't fail the build; one that isn't
            # is pulled.
            "pull": "0",
            # No networkmode: the daemon's default bridge, which no stack's
            # container is on and where containers can't reach each other
            # (`icc: false` in the proving daemon's config).
            "labels": json.dumps({LABEL_STACK: name}),
            "memory": rules.build_memory, "memswap": rules.build_memory,
            "cpuperiod": 100_000, "cpuquota": int(rules.build_cpus * 100_000),
        }
        if svc.build.args:
            params["buildargs"] = json.dumps(dict(svc.build.args))
        # The API directly, not images.build: for the CPU cap, and to hold
        # the response, since closing it is what stops a build.
        api = self.client.api
        build_seconds, idle_seconds = rules.build_minutes * 60, rules.build_idle_minutes * 60
        deadline = self.now() + build_seconds
        log: list[str] = []
        response = api._post(api._url("/build"), data=buf, params=params, stream=True,
                             headers={"Content-Type": "application/tar"}, timeout=idle_seconds)
        try:
            if response.status_code >= 400:
                raise ProvingError(f"building {svc.name} failed: {response.text[:500]}")
            for chunk in api._stream_helper(response, decode=True):
                line = str(chunk.get("stream") or chunk.get("error") or "").rstrip()
                if line:
                    log.append(line)
                    del log[:-60]
                if chunk.get("error"):
                    tail = "\n".join(log)[-3000:]
                    raise ProvingError(f"building {svc.name} failed:\n{tail}")
                if self.now() > deadline:
                    raise ProvingError(f"building {svc.name} took over {rules.build_minutes} minutes and was stopped")
        except ProvingError:
            raise
        except Exception as err:  # a read timeout: nothing printed for too long
            raise ProvingError(f"building {svc.name} stopped: {_short(err)[:200]} (a build may print nothing for "
                               f"at most {rules.build_idle_minutes} minutes)") from err
        finally:
            response.close()  # unfinished, this drops the connection and Docker stops the build
        image = self._image(tag)
        if image is None:
            raise ProvingError(f"building {svc.name} failed:\n" + "\n".join(log)[-3000:])
        self._vet(image, f"the image built for {svc.name}", built_for=name)
        return image.id

    def _create_container(self, name: str, svc, image: str, net_name: str, stack_labels: dict,
                          limits: tuple[int | None, float | None] | None = None):
        import docker.types

        s = self.settings
        rules = rules_mod.current()
        memory, cpus = svc.memory, svc.cpus
        if limits:  # set on the stack's Settings tab, kept across ups (within the rules)
            memory = min(limits[0] or memory, rules.max_memory)
            cpus = min(limits[1] or cpus, rules.max_cpus)
        log_file_mb = max(1, rules.log_mb // 3)
        labels = {**stack_labels, LABEL_SERVICE: svc.name,
                  LABEL_IMAGE_REF: svc.image or f"built here ({svc.build.dockerfile})",
                  # So `docker compose -p proving-<name> ps` and the dashboard group it.
                  "com.docker.compose.project": f"proving-{name}", "com.docker.compose.service": svc.name}
        endpoints = {net_name: self.client.api.create_endpoint_config(aliases=[svc.name, *svc.aliases])}
        if svc.route:
            labels["proving"] = f"http://{svc.route.host}"
            # By name, not `{{upstreams}}`: the ingress resolves it on the
            # stack's own network, which it's attached to. No other stack
            # can answer to this name (spec.py keeps `proving-` names out).
            labels["proving.reverse_proxy"] = f"proving-{name}_{svc.name}:{svc.route.port}"
        return self.client.containers.create(
            image=image,  # an id: the image that was checked, whatever its tag points at now
            # `_` can't be in a stack's name, so no two stacks share a name.
            name=f"proving-{name}_{svc.name}",
            command=list(svc.command) if isinstance(svc.command, tuple) else svc.command,
            entrypoint=list(svc.entrypoint) if isinstance(svc.entrypoint, tuple) else svc.entrypoint,
            environment=dict(svc.environment),
            working_dir=svc.working_dir,
            user=svc.user,
            labels=labels,
            network=net_name,
            networking_config=endpoints,
            mounts=[docker.types.Mount(target=m.target, source=f"proving-{name}_{m.volume}", type="volume",
                                       read_only=m.read_only) for m in svc.mounts],
            mem_limit=memory,
            memswap_limit=memory,  # the same as mem_limit: no swap on top
            nano_cpus=int(cpus * 1e9),
            pids_limit=rules.processes,
            cap_drop=["ALL"],
            cap_add=list(CAPABILITIES),
            security_opt=["no-new-privileges:true"],
            privileged=False,
            restart_policy={"Name": "unless-stopped"},
            log_config=docker.types.LogConfig(type="json-file", config={"max-size": f"{log_file_mb}m",
                                                                                 "max-file": "3"}),
            dns=list(s.dns) or None,
        )


def _iso(value) -> str | None:
    """Docker's zero time means never."""
    if not value or str(value).startswith("0001-"):
        return None
    return str(value)


def _quietly(action) -> None:
    try:
        action()
    except Exception:
        pass


def _short(err: Exception) -> str:
    text = getattr(err, "explanation", None) or str(err)
    return str(text)[:500]
