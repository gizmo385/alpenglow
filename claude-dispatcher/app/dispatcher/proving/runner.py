"""Runs proving stacks on the main Docker daemon.

Every container's settings are built here from a ``spec.Plan``, never taken
from the compose file, so each one gets the same limits: Docker's default
capabilities minus NET_RAW, MKNOD and AUDIT_WRITE, no-new-privileges, a
memory (with no extra swap), CPU and process cap, capped logs, named volumes
only, and no published ports.

An image brings settings of its own, so every image is looked at before a
container is made from it (``_vet``), and the container is made from the
image that was looked at, by id. Docker copies an image's labels onto its
containers, where the main Caddy (``caddy``), the proving ingress
(``proving``) and docker-proxy (``socket-proxy.``) would read them as
config, so an image carrying any of those is refused. So is one over the
size limit, and a base image with ``ONBUILD`` steps. Images come only from
the allowed registries (spec.py), and a build never pulls for itself: the
runner pulls each base first (dockerfile.py).

What belongs to a stack is found by its labels, and only things carrying
``house.acbc.proving.stack`` are ever stopped, removed or restarted, so nothing here can
touch a real service. Each stack has its own network (``proving-<name>``,
a /24 from the proving range), so its services find each other by name
without seeing other stacks. A service with a route also joins the shared
``proving`` network, where only the proving ingress can reach it (the
network has no container-to-container traffic, and the firewall lets the
ingress through). Image builds run on ``proving-build``, which is the same
but with no ingress, so the proving firewall covers them and they reach
nothing but the internet. A build has a time limit and a memory and CPU cap.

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

from .spec import DEFAULT_REGISTRIES, Plan, clean_path

# Not under "proving.": the proving ingress reads every label with that
# prefix as Caddy config.
LABEL_STACK = "house.acbc.proving.stack"
LABEL_OWNER = "house.acbc.proving.owner"
LABEL_EXPIRES = "house.acbc.proving.expires"
LABEL_SERVICE = "house.acbc.proving.service"
# On the network: the images pulled for the stack that weren't here before,
# comma-separated, so down can take them away again.
LABEL_IMAGES = "house.acbc.proving.images"

# Labels something on the server reads as config or as its own record: the
# main Caddy, the proving ingress, docker-proxy, SigNoz's Alloy agent, the
# dashboard (compose project names) and this module. A container gets its
# image's labels, so an image with any of these isn't run.
RESERVED_LABELS = ("caddy", "proving", "socket-proxy.", "prometheus.io/", "com.docker.compose.",
                   "house.acbc.proving.")

# Docker's defaults, minus raw sockets, device nodes and the audit log.
CAPABILITIES = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID", "SETPCAP",
                "NET_BIND_SERVICE", "SYS_CHROOT", "SETFCAP")
PIDS_LIMIT = 512
BUILD_MEMORY = 2 * 1024 * 1024 * 1024
BUILD_CPUS = 2
# A build is stopped after BUILD_SECONDS in all, or when it has printed
# nothing for BUILD_SILENT_SECONDS.
BUILD_SECONDS = 15 * 60
BUILD_SILENT_SECONDS = 5 * 60
MAX_IMAGE_BYTES = 4 * 1024 * 1024 * 1024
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
    # Where image builds run: <prefix>.255.0/24, also made by the setup script.
    build_network: str = "proving-build"
    # The registries images may come from (spec.DEFAULT_REGISTRIES).
    registries: tuple[str, ...] = DEFAULT_REGISTRIES

    @classmethod
    def from_env(cls, env) -> Settings:
        def listed(key: str) -> tuple[str, ...]:
            return tuple(v.strip() for v in env.get(key, "").split(",") if v.strip())

        return cls(domain=env.get("PROVING_DOMAIN", cls.domain), dns=listed("PROVING_DNS"),
                   subnet_prefix=env.get("PROVING_SUBNET_PREFIX", cls.subnet_prefix),
                   registries=listed("PROVING_REGISTRIES") or cls.registries)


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

    def _begin(self, name: str, owner: str) -> None:
        """Take stack ``name`` for one change; call with the guard held."""
        if name in self.busy:
            raise ProvingError(f"another change to {name} is in progress; try again in a minute")
        self.busy[name] = owner

    def _end(self, name: str) -> None:
        with self.guard:
            self.busy.pop(name, None)

    def up(self, plan: Plan, files: dict[str, bytes], owner: str, ttl_seconds: int,
           max_stacks: int | None = None) -> str:
        """Start (or replace) a stack. Volumes are kept across ups."""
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
            return self._up(plan, files, owner, ttl_seconds, existing, pulled)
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
            pulled: list[str]) -> str:
        name, s = plan.name, self.settings
        needed = [s.shared_network] + ([s.build_network] if any(svc.build for svc in plan.services) else [])
        for net_name in needed:
            if not [n for n in self.client.networks.list(names=[net_name]) if n.name == net_name]:
                raise ProvingError(f"the {net_name} network doesn't exist; run proving/setup-network-and-firewall.sh")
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
            existing["network"].remove()
        expires = int(self.now() + ttl_seconds)
        labels = {LABEL_STACK: name, LABEL_OWNER: owner, LABEL_EXPIRES: str(expires)}
        net_name = f"proving-{name}"
        kept = sorted({*(existing["images"] if existing else ()), *pulled})
        self._create_network(net_name, {**labels, LABEL_IMAGES: ",".join(kept)})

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
            names.append(c.labels.get(LABEL_SERVICE, c.name))
        return f"Restarted {', '.join(sorted(names)) or 'nothing'} in {name}."

    def reap(self) -> list[str]:
        """Take down every stack past its expiry, and anything labelled for a
        stack that no longer exists (what a failed up or a crash left behind).
        Returns the expired stacks' names."""
        gone = []
        now = self.now()
        for name, stack in self.stacks().items():
            if not stack["expires"] or stack["expires"] >= now:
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
        stack["network"].remove()
        for vol in self.client.volumes.list(filters={"label": f"{LABEL_STACK}={name}"}):
            vol.remove(force=True)
        self._drop_images(name, stack["images"])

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
            # from a registry: one built on this server (a real service's)
            # has no digest and is never a stand-in.
            if had is None or not (had.attrs or {}).get("RepoDigests"):
                raise ProvingError(f"couldn't pull {ref}: {_short(err)}") from err
            notes.append(f"couldn't pull {ref} ({_short(err)[:120]}); used the copy already here")
        image = self._image(ref)
        if image is None:
            raise ProvingError(f"couldn't pull {ref}: it isn't here after the pull")
        if had is None and ref not in pulled:
            pulled.append(ref)
        return image

    def _vet(self, image, what: str, base: bool = False, built_for: str | None = None) -> None:
        """Refuse an image that would bring something past the rules.
        ``built_for`` is the stack an image was just built for: it carries
        that stack's label, put there by the build."""
        attrs = image.attrs or {}
        config = attrs.get("Config") or {}
        labels = config.get("Labels") or {}
        bad = sorted(k for k in labels if k.startswith(RESERVED_LABELS)
                     and not (built_for and k == LABEL_STACK and labels[k] == built_for))
        if bad:
            raise ProvingError(f"{what} carries labels the server reads as its own ({', '.join(bad[:5])}), "
                               "so it can't run as a proving stack")
        if base and config.get("OnBuild"):
            raise ProvingError(f"{what} has ONBUILD steps, which would run unread in the build; use another base")
        if int(attrs.get("Size") or 0) > MAX_IMAGE_BYTES:
            raise ProvingError(f"{what} is over the {MAX_IMAGE_BYTES // 1024 ** 3} GB a proving image may be")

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

        for base in svc.build.bases:
            self._vet(self._pull(base, notes, pulled), base, base=True)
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
            # Never pulls: every base was pulled and checked above, so FROM
            # and COPY --from use exactly those.
            "pull": "0",
            "networkmode": self.settings.build_network,
            "labels": json.dumps({LABEL_STACK: name}),
            "memory": BUILD_MEMORY, "memswap": BUILD_MEMORY,
            "cpuperiod": 100_000, "cpuquota": BUILD_CPUS * 100_000,
        }
        if svc.build.args:
            params["buildargs"] = json.dumps(dict(svc.build.args))
        # The API directly, not images.build: for the CPU cap, and to hold
        # the response, since closing it is what stops a build.
        api = self.client.api
        deadline = self.now() + BUILD_SECONDS
        log: list[str] = []
        response = api._post(api._url("/build"), data=buf, params=params, stream=True,
                             headers={"Content-Type": "application/tar"}, timeout=BUILD_SILENT_SECONDS)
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
                    raise ProvingError(f"building {svc.name} took over {BUILD_SECONDS // 60} minutes and was stopped")
        except ProvingError:
            raise
        except Exception as err:  # a read timeout: nothing printed for too long
            raise ProvingError(f"building {svc.name} stopped: {_short(err)[:200]} (a build may print nothing for "
                               f"at most {BUILD_SILENT_SECONDS // 60} minutes)") from err
        finally:
            response.close()  # unfinished, this drops the connection and Docker stops the build
        image = self._image(tag)
        if image is None:
            raise ProvingError(f"building {svc.name} failed:\n" + "\n".join(log)[-3000:])
        self._vet(image, f"the image built for {svc.name}", built_for=name)
        return image.id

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
            mem_limit=svc.memory,
            memswap_limit=svc.memory,  # the same as mem_limit: no swap on top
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


def _quietly(action) -> None:
    try:
        action()
    except Exception:
        pass


def _short(err: Exception) -> str:
    text = getattr(err, "explanation", None) or str(err)
    return str(text)[:500]
