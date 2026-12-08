"""Runs proving stacks on the main Docker daemon.

Every container's settings are built here from a ``spec.Plan``, never taken
from the compose file, so each one gets the same limits: Docker's default
capabilities minus NET_RAW, MKNOD and AUDIT_WRITE, no-new-privileges, a
memory, CPU and process cap, capped logs, named volumes only, and no
published ports.

What belongs to a stack is found by its labels, and only things carrying
``house.acbc.proving.stack`` are ever stopped, removed or restarted, so nothing here can
touch a real service. Each stack has its own network (``proving-<name>``,
a /24 from the proving range), so its services find each other by name
without seeing other stacks. A service with a route also joins the shared
``proving`` network, where the proving ingress reaches it. Image builds run
on the shared network too, so the proving firewall covers them.

A stack's network is its record: it carries the owner and the expiry, and is
recreated on every ``up``.
"""

from __future__ import annotations

import io
import posixpath
import tarfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from .spec import Plan, clean_path

# Not under "proving.": the proving ingress reads every label with that
# prefix as Caddy config.
LABEL_STACK = "house.acbc.proving.stack"
LABEL_OWNER = "house.acbc.proving.owner"
LABEL_EXPIRES = "house.acbc.proving.expires"
LABEL_SERVICE = "house.acbc.proving.service"

# Docker's defaults, minus raw sockets, device nodes and the audit log.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID", "SETPCAP",
                "NET_BIND_SERVICE", "SYS_CHROOT", "SETFCAP")
PIDS_LIMIT = 512
BUILD_MEMORY = 2 * 1024 * 1024 * 1024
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
    # Stack networks are <prefix>.<1-254>.0/24; the shared network, made by
    # setup-network-and-firewall.sh, is <prefix>.0.0/24.
    subnet_prefix: str = "172.30"
    shared_network: str = "proving"


def may_manage(owner: str, stack_owner: str) -> bool:
    """The command line (a person on the server) manages every stack; an
    agent only its own."""
    return owner == "cli" or owner == stack_owner


class Runner:
    def __init__(self, client, settings: Settings | None = None, now=time.time, sleep=time.sleep):
        self.client = client
        self.settings = settings or Settings()
        self.now = now
        self.sleep = sleep
        self.lock = threading.Lock()
        # How each stack's last up or down went: name -> (owner, text).
        self.status: dict[str, tuple[str, str]] = {}

    def status_of(self, name: str, owner: str) -> str | None:
        found = self.status.get(name)
        return found[1] if found and may_manage(owner, found[0]) else None

    # ── reading ─────────────────────────────────────────────────────────

    def stacks(self) -> dict[str, dict]:
        """Every stack, from its network's labels: owner, expires, network."""
        found = {}
        for net in self.client.networks.list(filters={"label": LABEL_STACK}):
            labels = net.attrs.get("Labels") or {}
            name = labels.get(LABEL_STACK)
            if name and net.name == f"proving-{name}":
                found[name] = {"owner": labels.get(LABEL_OWNER, ""),
                               "expires": int(labels.get(LABEL_EXPIRES, "0") or 0), "network": net}
        return found

    def containers(self, name: str) -> list:
        return self.client.containers.list(all=True, filters={"label": f"{LABEL_STACK}={name}"})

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
            for c in sorted(self.containers(name), key=lambda c: c.labels.get(LABEL_SERVICE, "")):
                host = c.labels.get("proving", "").removeprefix("http://")
                if host:
                    urls.append(f"https://{host}")
                services.append(f"{c.labels.get(LABEL_SERVICE, c.name)} {c.status}")
            expires = datetime.fromtimestamp(s["expires"], UTC).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(f"{name} ({s['owner']}, expires {expires}): {', '.join(urls) or 'no URL'}")
            lines.append("  " + (", ".join(services) or "no containers"))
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

    # ── changing ────────────────────────────────────────────────────────

    def up(self, plan: Plan, files: dict[str, bytes], owner: str, ttl_seconds: int,
           max_stacks: int | None = None) -> str:
        """Start (or replace) a stack. Volumes are kept across ups."""
        if not self.lock.acquire(blocking=False):
            raise ProvingError("another proving change is in progress; try again in a minute")
        try:
            return self._up(plan, files, owner, ttl_seconds, max_stacks)
        except ProvingError as err:
            self._set(plan.name, owner, f"failed: {err}")
            raise
        except Exception as err:
            self._set(plan.name, owner, f"failed: {type(err).__name__}")
            raise
        finally:
            self.lock.release()

    def _set(self, name: str, owner: str, text: str) -> None:
        """Record progress, unless the stack is someone else's."""
        stack = self.stacks().get(name) if text.startswith("failed") else None
        if stack is None or may_manage(owner, stack["owner"]):
            self.status[name] = (owner, text)

    def _up(self, plan: Plan, files: dict[str, bytes], owner: str, ttl_seconds: int, max_stacks: int | None) -> str:
        name, s = plan.name, self.settings
        shared = [n for n in self.client.networks.list(names=[s.shared_network]) if n.name == s.shared_network]
        if not shared:
            raise ProvingError(f"the {s.shared_network} network doesn't exist; run proving/setup-network-and-firewall.sh")
        stacks = self.stacks()
        existing = stacks.get(name)
        if existing and not may_manage(owner, existing["owner"]):
            raise ProvingError(f"{name} belongs to someone else ({existing['owner']}); pick another name")
        if not existing and max_stacks is not None:
            mine = [n for n, st in stacks.items() if st["owner"] == owner]
            if len(mine) >= max_stacks:
                raise ProvingError(f"you already have {len(mine)} proving stacks ({', '.join(sorted(mine))}), "
                                   f"the most allowed; take one down first")
        self.status[name] = (owner, "checking")

        # Images first, so a failed build leaves the old version running.
        images: dict[str, str] = {}
        notes = list(plan.notes)
        for svc in plan.services:
            if svc.build:
                self.status[name] = (owner, f"building {svc.name}")
                images[svc.name] = self._build(name, svc, files)
            else:
                self.status[name] = (owner, f"pulling {svc.image}")
                try:
                    self.client.images.pull(svc.image)
                except Exception as err:
                    # A registry hiccup (Docker Hub's rate limit) needn't stop
                    # a stack whose image is already here.
                    if not self._have_image(svc.image):
                        raise ProvingError(f"couldn't pull {svc.image}: {_short(err)}") from err
                    notes.append(f"couldn't pull {svc.image} ({_short(err)[:120]}); used the copy already here")
                images[svc.name] = svc.image

        self.status[name] = (owner, "replacing the old containers" if existing else "creating the network")
        for c in self.containers(name):
            c.remove(force=True)
        if existing:
            existing["network"].remove()
        expires = int(self.now() + ttl_seconds)
        labels = {LABEL_STACK: name, LABEL_OWNER: owner, LABEL_EXPIRES: str(expires)}
        net_name = f"proving-{name}"
        self._create_network(net_name, labels)

        for vol in plan.volumes:
            vname = f"proving-{name}_{vol}"
            if not self.client.volumes.list(filters={"name": vname, "label": f"{LABEL_STACK}={name}"}):
                self.client.volumes.create(name=vname, labels={LABEL_STACK: name})

        for svc in plan.services:
            self.status[name] = (owner, f"starting {svc.name}")
            container = self._create_container(name, svc, images[svc.name], net_name, labels)
            container.start()

        self.status[name] = (owner, "settling")
        self.sleep(SETTLE_SECONDS)
        report = [f"{name} is up: {', '.join(plan.urls) or 'no URL (no service has proving labels)'}"]
        for c in sorted(self.containers(name), key=lambda c: c.labels.get(LABEL_SERVICE, "")):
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
        if not self.lock.acquire(blocking=False):
            raise ProvingError("another proving change is in progress; try again in a minute")
        try:
            stack = self._stack(name, owner)
            self._remove(name, stack["network"])
            self.status[name] = (owner, "removed")
            return f"{name} is gone, with its volumes and images."
        finally:
            self.lock.release()

    def restart(self, name: str, owner: str) -> str:
        self._stack(name, owner)
        names = []
        for c in self.containers(name):
            c.restart(timeout=10)
            names.append(c.labels.get(LABEL_SERVICE, c.name))
        return f"Restarted {', '.join(sorted(names)) or 'nothing'} in {name}."

    def reap(self) -> list[str]:
        """Take down every stack past its expiry. Returns their names."""
        gone = []
        now = self.now()
        for name, stack in self.stacks().items():
            if stack["expires"] and stack["expires"] < now and self.lock.acquire(blocking=False):
                try:
                    self._remove(name, stack["network"])
                    self.status[name] = (stack["owner"], "removed (expired)")
                    gone.append(name)
                finally:
                    self.lock.release()
        return gone

    # ── pieces ──────────────────────────────────────────────────────────

    def _remove(self, name: str, network) -> None:
        for c in self.containers(name):
            c.remove(force=True)
        network.remove()
        for vol in self.client.volumes.list(filters={"label": f"{LABEL_STACK}={name}"}):
            vol.remove(force=True)
        for image in self.client.images.list(filters={"label": f"{LABEL_STACK}={name}"}):
            try:
                self.client.images.remove(image.id, force=True)
            except Exception:  # still used by a container elsewhere; the next reap tries again
                pass

    def _have_image(self, ref: str) -> bool:
        try:
            self.client.images.get(ref)
            return True
        except Exception:
            return False

    def _create_network(self, net_name: str, labels: dict) -> None:
        import docker.types

        prefix = self.settings.subnet_prefix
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
        self.client.networks.create(net_name, driver="bridge", ipam=ipam, labels=labels)

    def _build(self, name: str, svc, files: dict[str, bytes]) -> str:
        import docker.errors

        tag = f"proving-{name}-{svc.name}:latest"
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
        try:
            self.client.images.build(
                fileobj=buf, custom_context=True, tag=tag, dockerfile=svc.build.dockerfile, rm=True, forcerm=True,
                pull=True, network_mode=self.settings.shared_network, labels={LABEL_STACK: name},
                buildargs=dict(svc.build.args) or None,
                container_limits={"memory": BUILD_MEMORY, "memswap": BUILD_MEMORY},
            )
        except docker.errors.BuildError as err:
            log = [str(chunk.get("stream") or chunk.get("error") or "").rstrip() for chunk in (err.build_log or [])]
            tail = "\n".join(line for line in log if line)[-3000:]
            raise ProvingError(f"building {svc.name} failed: {err.msg}\n{tail}") from err
        except docker.errors.APIError as err:
            raise ProvingError(f"building {svc.name} failed: {_short(err)}") from err
        return tag

    def _create_container(self, name: str, svc, image: str, net_name: str, stack_labels: dict):
        import docker.types

        s = self.settings
        labels = {**stack_labels, LABEL_SERVICE: svc.name,
                  # So `docker compose -p proving-<name> ps` and the dashboard group it.
                  "com.docker.compose.project": f"proving-{name}", "com.docker.compose.service": svc.name}
        endpoints = {net_name: self.client.api.create_endpoint_config(aliases=[svc.name, *svc.aliases])}
        if svc.route:
            labels["proving"] = f"http://{svc.route.host}"
            labels["proving.reverse_proxy"] = f"{{{{upstreams {svc.route.port}}}}}"
            endpoints[s.shared_network] = self.client.api.create_endpoint_config()
        return self.client.containers.create(
            image=image,
            name=f"proving-{name}-{svc.name}",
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
            mem_limit=svc.memory,
            nano_cpus=int(svc.cpus * 1e9),
            pids_limit=PIDS_LIMIT,
            cap_drop=["ALL"],
            cap_add=list(CAPABILITIES),
            security_opt=["no-new-privileges:true"],
            privileged=False,
            restart_policy={"Name": "unless-stopped"},
            log_config=docker.types.LogConfig(type="json-file", config={"max-size": "10m", "max-file": "3"}),
            dns=list(s.dns) or None,
        )


def _short(err: Exception) -> str:
    text = getattr(err, "explanation", None) or str(err)
    return str(text)[:500]
