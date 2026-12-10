"""Proving stacks: the compose checks, the runner against a fake Docker, the
proving broker's tools and its place in agent.yaml."""

from __future__ import annotations

import json
import textwrap
from types import SimpleNamespace

import pytest

from dispatcher import config
from dispatcher.brokers import proving as proving_broker
from dispatcher.brokers import server
from dispatcher.config import Brokers, Profile, ProvingGrant
from dispatcher.proving import dockerfile, spec
from dispatcher.proving.runner import CAPABILITIES, LABEL_STACK, ProvingError, Runner, Settings

DOMAIN = "proving.acbc.house"

WEATHER = textwrap.dedent("""
    services:
      app:
        build: .
        environment:
          DATABASE_URL: postgres://weather:pw@db/weather
          PRICE: ${NOT_EXPANDED}
        labels:
          proving: "http://weather.proving.acbc.house"
          proving.reverse_proxy: "{{upstreams 8080}}"
        ports: ["8080:8080"]
        depends_on: [db]
        mem_limit: 1g
      db:
        image: postgres:17
        container_name: weather_db
        environment: [POSTGRES_PASSWORD=pw]
        volumes: [pgdata:/var/lib/postgresql/data]
        restart: always
    volumes:
      pgdata:
""")


def files(compose: str = WEATHER, **extra: str) -> dict[str, bytes]:
    out = {"compose.yaml": compose.encode(), "Dockerfile": b"FROM python:3.13-slim\n", "app.py": b"print(1)\n"}
    out.update({k.replace("__", "/"): v.encode() for k, v in extra.items()})
    return out


# ── spec ────────────────────────────────────────────────────────────────────


def test_a_readme_style_compose_file_becomes_a_plan():
    plan = spec.parse("weather", files(), DOMAIN)
    assert [s.name for s in plan.services] == ["db", "app"]  # db first: app depends on it
    db, app = plan.services
    assert app.build == spec.Build(context="", dockerfile="Dockerfile", bases=("python:3.13-slim",))
    assert app.image is None
    assert app.route == spec.Route("weather.proving.acbc.house", 8080)
    assert dict(app.environment)["PRICE"] == "${NOT_EXPANDED}"  # never interpolated
    assert app.memory == 1024 ** 3 and app.cpus == 1.0
    assert db.mounts == (spec.Mount("pgdata", "/var/lib/postgresql/data"),)
    assert db.aliases == ("weather_db",) and dict(db.environment) == {"POSTGRES_PASSWORD": "pw"}
    assert plan.volumes == ("pgdata",)
    assert plan.urls == ["https://weather.proving.acbc.house"]
    assert any("ports" in n for n in plan.notes) and any("restart" in n for n in plan.notes)


@pytest.mark.parametrize("compose, why", [
    ("services:\n  a:\n    image: nginx:1\n    volumes: ['./data:/data']\n", "host mount"),
    ("services:\n  a:\n    image: nginx:1\n    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n", "host mount"),
    ("services:\n  a:\n    image: nginx:1\n    volumes: [{type: bind, source: /etc, target: /x}]\n", "only named volumes"),
    ("services:\n  a:\n    image: nginx:1\n    volumes: ['data:/data']\n", "isn't declared"),
    ("services:\n  a:\n    image: nginx:1\n    volumes: ['d:/x']\nvolumes:\n  d:\n    driver_opts: {type: none, o: bind, device: /}\n",
     "driver_opts"),
    ("services:\n  a:\n    image: nginx:1\nvolumes:\n  d: {external: true}\n", "external"),
    ("services:\n  a:\n    image: nginx:1\n    privileged: true\n", "'privileged' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    cap_add: [SYS_ADMIN]\n", "'cap_add' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    network_mode: host\n", "'network_mode' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    network_mode: 'container:postgres'\n", "'network_mode' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    devices: [/dev/dri]\n", "'devices' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    volumes_from: [postgres]\n", "'volumes_from' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    use_api_socket: true\n", "'use_api_socket' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    security_opt: [seccomp:unconfined]\n", "'security_opt' isn't allowed"),
    ("services:\n  a:\n    image: nginx:1\n    env_file: .env\n", "env_file"),
    ("services:\n  a:\n    image: nginx\n", "needs a tag"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      caddy: '*.acbc.house'\n", "caddy labels"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://rss.acbc.house'\n"
     "      proving.reverse_proxy: '{{upstreams 80}}'\n", "proving label must be"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://other.proving.acbc.house'\n"
     "      proving.reverse_proxy: '{{upstreams 80}}'\n", "proving label must be"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://x.weather.proving.acbc.house'\n"
     "      proving.reverse_proxy: '{{upstreams 80}}'\n", "proving label must be"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://weather.proving.acbc.house:10443'\n"
     "      proving.reverse_proxy: '{{upstreams 80}}'\n", "proving label must be"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://weather.proving.acbc.house'\n", "go together"),
    ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving.tls: internal\n", "only the proving"),
    ("services:\n  a:\n    image: nginx:1\n    mem_limit: 8g\n", "over the 2g"),
    ("services:\n  a:\n    image: nginx:1\n    cpus: 16\n", "cpus must be"),
    ("services:\n  a:\n    build: {context: ., network: host}\n", "build network"),
    ("services:\n  a:\n    build: ../elsewhere\n", "inside the stack"),
    ("services:\n  a:\n    build: {context: ., dockerfile: Missing}\n", "no Missing"),
    ("services:\n  a:\n    image: nginx:1\n    depends_on: [ghost]\n", "isn't a service"),
    ("services:\n  a:\n    image: nginx:1\n    depends_on: [b]\n  b:\n    image: nginx:1\n    depends_on: [a]\n", "cycle"),
    ("include: [../caddy/compose.yaml]\nservices:\n  a:\n    image: nginx:1\n", "top-level 'include'"),
    ("secrets:\n  s: {file: /etc/shadow}\nservices:\n  a:\n    image: nginx:1\n", "top-level 'secrets'"),
    ("configs:\n  c: {file: /etc/passwd}\nservices:\n  a:\n    image: nginx:1\n", "top-level 'configs'"),
    ("services:\n  a:\n    extends: {file: ../x.yaml, service: y}\n    image: nginx:1\n", "'extends' isn't allowed"),
    ("services: {}\n", "no services"),
    # images only from the allowed registries: the daemon pulls from the host's network
    ("services:\n  a:\n    image: 192.168.1.5:8123/a:b\n", "isn't an allowed registry"),
    ("services:\n  a:\n    image: localhost/a:b\n", "isn't an allowed registry"),
    ("services:\n  a:\n    image: registry.lan/a:b\n", "isn't an allowed registry"),
    # names that would end up inside docker-proxy's own, or make a bad container name
    ("services:\n  docker-proxy:\n    image: nginx:1\n", "can't contain docker-proxy"),
    ("services:\n  a_-b:\n    image: nginx:1\n", "service name"),
    ("services:\n  a-:\n    image: nginx:1\n", "service name"),
    ("- not a mapping\n", "isn't a compose file"),
])
def test_refusals(compose, why):
    with pytest.raises(spec.SpecError) as err:
        spec.parse("weather", files(compose), DOMAIN)
    assert why in str(err.value), str(err.value)


@pytest.mark.parametrize("text, why", [
    ("FROM python:3.13\nADD https://example.com/x /x\n", "ADD isn't allowed"),
    ("FROM python:3.13\nADD app.tar /app\n", "ADD isn't allowed"),
    ("FROM python:3.13\nadd\thttp://192.168.1.1/ /x\n", "ADD isn't allowed"),
    ("FROM python:3.13\nAD\\\nD http://192.168.1.1/ /x\n", "ADD isn't allowed"),  # Docker joins AD\ and D
    ("FROM python:3.13\nRUN true \\\n# a comment\nADD http://192.168.1.1/ /x\n", "continued line with ADD"),
    ("\ufeffFROM python:3.13\nONBUILD RUN true\n", "ONBUILD isn't allowed"),
    ("# escape=`\nFROM python:3.13\n", "escape"),
    ("ARG BASE=alpenglow-dashboard\nFROM $BASE\n", "a variable isn't allowed"),
    ("FROM python:3.13\nCOPY --from=${SRC} /a /b\n", "a variable isn't allowed"),
    ("FROM --platform=linux/arm64 python:3.13\n", "FROM --platform isn't allowed"),
    ("FROM 127.0.0.1:5000/x:1\n", "isn't an allowed registry"),
    ("FROM python:3.13\nCOPY --from=registry.lan/secrets:1 / /x\n", "isn't an allowed registry"),
    ("RUN echo hi\n", "no FROM"),
])
def test_dockerfile_refusals(text, why):
    compose = "services:\n  a:\n    build: .\n"
    with pytest.raises(spec.SpecError) as err:
        spec.parse("weather", {**files(compose), "Dockerfile": text.encode()}, DOMAIN)
    assert why in str(err.value), str(err.value)


def test_dockerfile_bases_are_every_image_it_names():
    bases, problems = dockerfile.check(textwrap.dedent("""
        # syntax=docker/dockerfile:1
        FROM python:3.13-slim AS Build
        RUN pip install \\
              --no-cache-dir flask
        FROM build AS test
        FROM scratch
        COPY --from=build /app /app
        COPY --from=0 /a /b
        COPY --chown=1:1 --from=ghcr.io/astral-sh/uv:0.5 /uv /bin/uv
        COPY --from=later /x /y
        FROM alpine AS later
    """))
    # `later` isn't a stage yet where it's used, so Docker reads it as an image: so do we
    assert problems == [] and bases == ["python:3.13-slim", "ghcr.io/astral-sh/uv:0.5", "later", "alpine"]
    compose = "services:\n  a:\n    build: .\n"
    plan = spec.parse("w", {**files(compose), "Dockerfile": b"FROM alpine\nCOPY --from=busybox /bin/sh /sh\n"}, DOMAIN)
    assert plan.services[0].build.bases == ("alpine:latest", "busybox:latest")  # a full reference, so one tag is pulled


def test_registries_can_be_replaced():
    compose = "services:\n  a:\n    image: registry.example.org/a:1\n"
    with pytest.raises(spec.SpecError, match="isn't an allowed registry"):
        spec.parse("w", files(compose), DOMAIN)
    assert spec.parse("w", files(compose), DOMAIN, ("registry.example.org",))
    assert Settings.from_env({"PROVING_REGISTRIES": "a.io, b.io", "PROVING_DNS": "192.168.1.2"}) == \
        Settings(dns=("192.168.1.2",), registries=("a.io", "b.io"))
    assert spec.registry_of("nginx:1") == spec.registry_of("library/nginx:1") == "docker.io"
    assert spec.registry_of("ghcr.io/a/b:1") == "ghcr.io" and spec.registry_of("localhost/a:1") == "localhost"


def test_every_problem_is_listed_at_once():
    compose = "services:\n  a:\n    image: nginx\n    privileged: true\n    volumes: ['./x:/x']\n"
    with pytest.raises(spec.SpecError) as err:
        spec.parse("weather", files(compose), DOMAIN)
    assert len(err.value.problems) == 3


def test_names_paths_and_hosts():
    for bad in ["Weather", "1abc", "a--b", "a-", "-a", "a" * 31, "a_b", ""]:
        with pytest.raises(spec.SpecError, match="isn't a stack name"):
            spec.parse(bad, files(), DOMAIN)
    with pytest.raises(spec.SpecError, match="can't contain docker-proxy"):
        spec.parse("my-docker-proxy", files(), DOMAIN)
    with pytest.raises(spec.SpecError, match="isn't a relative path"):
        spec.parse("weather", {**files(), "../escape": b"x"}, DOMAIN)
    with pytest.raises(spec.SpecError, match="no compose file"):
        spec.parse("weather", {"Dockerfile": b"FROM x"}, DOMAIN)
    assert spec.host_allowed("weather.proving.acbc.house", "weather", DOMAIN)
    assert spec.host_allowed("api-weather.proving.acbc.house", "weather", DOMAIN)
    assert not spec.host_allowed("weather.acbc.house", "weather", DOMAIN)
    assert not spec.host_allowed("a.b-weather.proving.acbc.house", "weather", DOMAIN)
    assert not spec.host_allowed("other.proving.acbc.house", "weather", DOMAIN)
    assert spec.clean_path("src/../app.py") == "app.py"
    assert spec.clean_path("/etc/passwd") is None and spec.clean_path("a/../../b") is None


def test_build_context_in_a_subfolder():
    compose = "services:\n  web:\n    build: {context: web, dockerfile: Containerfile, args: {V: 1}}\n"
    plan = spec.parse("weather", files(compose, web__Containerfile="FROM x"), DOMAIN)
    assert plan.services[0].build == spec.Build("web", "Containerfile", (("V", "1"),), ("x:latest",))


# ── runner, against a fake Docker ───────────────────────────────────────────


class FakeContainer:
    def __init__(self, docker, kwargs):
        self.docker, self.kwargs = docker, kwargs
        self.name, self.labels = kwargs["name"], kwargs["labels"]
        self.status, self.attrs = "created", {"State": {"ExitCode": 0}}
        self.id = self.name

    def start(self):
        self.status = "running"

    def reload(self):
        pass

    def remove(self, force=False, v=False):
        self.docker.events.append(("remove container", self.name, v))
        self.docker.containers.items.remove(self)

    def restart(self, timeout=10):
        self.docker.events.append(("restart", self.name))

    def logs(self, tail=100, timestamps=False):
        return b"line 1\nline 2\n"


def _match(labels: dict, filters: dict | None) -> bool:
    want = (filters or {}).get("label")
    if not want:
        return True
    key, _, value = want.partition("=")
    return key in labels and (not value or labels[key] == value)


class FakeContainers:
    def __init__(self, docker):
        self.docker, self.items = docker, []

    def create(self, **kwargs):
        c = FakeContainer(self.docker, kwargs)
        self.items.append(c)
        return c

    def list(self, all=False, filters=None):
        return [c for c in self.items if _match(c.labels, filters)]


class FakeNetwork:
    def __init__(self, docker, name, labels, subnet):
        self.docker, self.name = docker, name
        self.attrs = {"Labels": labels, "IPAM": {"Config": [{"Subnet": subnet}] if subnet else []}}

    def remove(self):
        self.docker.events.append(("remove network", self.name))
        self.docker.networks.items.remove(self)


class FakeNetworks:
    def __init__(self, docker):
        self.docker = docker
        self.items = [FakeNetwork(docker, "proving", {}, "172.30.0.0/24"),
                      FakeNetwork(docker, "proving-build", {}, "172.30.255.0/24"),
                      FakeNetwork(docker, "postgres", {}, "172.18.0.0/16")]

    def list(self, names=None, filters=None):
        return [n for n in self.items if (not names or n.name in names) and _match(n.attrs["Labels"], filters)]

    def create(self, name, driver, ipam, labels, enable_ipv6=False):
        subnet = ipam["Config"][0]["Subnet"]
        self.items.append(FakeNetwork(self.docker, name, labels, subnet))


class FakeVolumes:
    def __init__(self, docker):
        self.docker, self.items = docker, []

    def list(self, filters=None):
        name = (filters or {}).get("name")
        return [v for v in self.items if (not name or v.name == name) and _match(v.attrs["Labels"], filters)]

    def create(self, name, labels):
        vol = SimpleNamespace(name=name, attrs={"Labels": labels})
        vol.remove = lambda force=False: (self.docker.events.append(("remove volume", name)), self.items.remove(vol))
        self.items.append(vol)


def fake_image(ref, labels=None, digests=("x@sha256:1",), size=1000, onbuild=None):
    return SimpleNamespace(id=f"sha256:{ref}", labels=labels or {}, attrs={
        "RepoDigests": list(digests), "Size": size, "Config": {"Labels": labels or {}, "OnBuild": onbuild}})


class FakeImages:
    """``local`` is what the daemon holds, by reference; ``registry`` is what
    a pull finds, for images that aren't just a plain one."""

    def __init__(self, docker):
        self.docker, self.built = docker, []
        self.local, self.registry = {}, {}

    def pull(self, ref):
        if ref in self.docker.unpullable:
            raise RuntimeError("429 Too Many Requests")
        self.docker.events.append(("pull", ref))
        self.local[ref] = self.registry.get(ref) or fake_image(ref)

    def get(self, ref):
        if ref not in self.local:
            raise RuntimeError("no such image")
        return self.local[ref]

    def list(self, filters=None):
        return [i for i in self.local.values() if _match(i.labels, filters)]

    def remove(self, image, force=False):
        self.docker.events.append(("remove image", image))
        for ref in [r for r, i in self.local.items() if image in (r, i.id)]:
            del self.local[ref]


class FakeResponse:
    status_code, text, closed = 200, "", False

    def close(self):
        self.closed = True


class FakeApi:
    """The low-level client: the build endpoint, as the runner calls it."""

    def __init__(self, docker):
        self.docker = docker
        self.chunks = None  # what a build streams back; None for a plain success
        self.responses = []

    def create_endpoint_config(self, aliases=None):
        return {"Aliases": aliases}

    def _url(self, path):
        return path

    def _post(self, url, data=None, params=None, headers=None, stream=False, timeout=None):
        import tarfile

        assert url == "/build" and stream
        with tarfile.open(fileobj=data) as tar:
            self.docker.images.built.append({**params, "names": sorted(tar.getnames()), "timeout": timeout})
        self.responses.append(FakeResponse())
        return self.responses[-1]

    def _stream_helper(self, response, decode=False):
        params = self.docker.images.built[-1]
        if self.chunks is not None:
            yield from self.chunks
            return
        yield {"stream": "Step 1/1 : FROM x\n"}
        tag = params["t"]
        self.docker.images.local[tag] = fake_image(tag, json.loads(params["labels"]), digests=())
        yield {"stream": f"Successfully tagged {tag}\n"}


class FakeDocker:
    def __init__(self):
        self.events = []
        self.unpullable = set()
        self.containers = FakeContainers(self)
        self.networks = FakeNetworks(self)
        self.volumes = FakeVolumes(self)
        self.images = FakeImages(self)
        self.api = FakeApi(self)


@pytest.fixture
def docker():
    return FakeDocker()


def make_runner(docker, now=1_000_000.0):
    return Runner(docker, Settings(dns=("192.168.1.2",)), now=lambda: now, sleep=lambda s: None)


def test_up_builds_every_container_itself(docker):
    r = make_runner(docker)
    report = r.up(spec.parse("weather", files(), DOMAIN), files(), "agent:assistant", 86400)
    assert "weather is up: https://weather.proving.acbc.house" in report and "- app: running" in report
    net = next(n for n in docker.networks.items if n.name == "proving-weather")
    assert net.attrs["IPAM"]["Config"][0]["Subnet"] == "172.30.1.0/24"
    assert net.attrs["Labels"] == {LABEL_STACK: "weather", "house.acbc.proving.owner": "agent:assistant",
                                   "house.acbc.proving.expires": str(1_000_000 + 86400),
                                   "house.acbc.proving.images": "postgres:17,python:3.13-slim"}
    assert [v.name for v in docker.volumes.items] == ["proving-weather_pgdata"]
    build = docker.images.built[0]
    assert build["networkmode"] == "proving-build" and build["t"] == "proving-weather_app:latest"
    assert build["pull"] == "0" and build["cpuquota"] == 200_000 and build["memory"] == build["memswap"]
    assert build["names"] == ["Dockerfile", "app.py", "compose.yaml"]
    assert docker.api.responses[0].closed
    # the build's base is pulled first, by the runner
    assert [e for e in docker.events if e[0] == "pull"] == [("pull", "postgres:17"), ("pull", "python:3.13-slim")]
    db, app = docker.containers.items
    for c in (db, app):
        k = c.kwargs
        assert k["cap_drop"] == ["ALL"] and k["cap_add"] == list(CAPABILITIES) and "NET_RAW" not in k["cap_add"]
        assert k["security_opt"] == ["no-new-privileges:true"] and k["privileged"] is False
        assert k["pids_limit"] == 512 and k["dns"] == ["192.168.1.2"]
        assert k["memswap_limit"] == k["mem_limit"]
        assert "ports" not in k and "volumes" not in k and "devices" not in k and "network_mode" not in k
    # made from the images that were checked, by id
    assert app.kwargs["image"] == "sha256:proving-weather_app:latest" and db.kwargs["image"] == "sha256:postgres:17"
    assert (app.name, db.name) == ("proving-weather_app", "proving-weather_db")
    assert app.kwargs["mem_limit"] == 1024 ** 3
    assert set(app.kwargs["networking_config"]) == {"proving-weather", "proving"}  # routed: joins the ingress
    assert app.labels["proving"] == "http://weather.proving.acbc.house"
    assert app.labels["proving.reverse_proxy"] == "{{upstreams 8080}}"
    # The ingress reads every proving.* label as Caddy config: only the route may be one.
    assert {k for k in app.labels if k.startswith("proving")} == {"proving", "proving.reverse_proxy"}
    assert not any(k.startswith("proving") for k in db.labels)
    assert db.kwargs["networking_config"] == {"proving-weather": {"Aliases": ["db", "weather_db"]}}
    mount = db.kwargs["mounts"][0]
    assert mount["Source"] == "proving-weather_pgdata" and mount["Type"] == "volume"


def test_up_again_replaces_containers_and_keeps_volumes(docker):
    r = make_runner(docker)
    plan = spec.parse("weather", files(), DOMAIN)
    r.up(plan, files(), "agent:assistant", 86400)
    docker.events.clear()
    r.up(plan, files(), "agent:assistant", 86400)
    assert ("remove network", "proving-weather") in docker.events
    assert not any(e[0] == "remove volume" for e in docker.events)
    assert len(docker.containers.items) == 2 and len(docker.volumes.items) == 1


def test_agents_only_touch_their_own_stacks(docker):
    r = make_runner(docker)
    plan = spec.parse("weather", files(), DOMAIN)
    r.up(plan, files(), "cli", 86400)
    for action in (lambda: r.up(plan, files(), "agent:assistant", 86400),
                   lambda: r.down("weather", "agent:assistant"),
                   lambda: r.restart("weather", "agent:assistant"),
                   lambda: r.logs("weather", "app", 10, "agent:assistant")):
        with pytest.raises(ProvingError, match="someone else"):
            action()
    assert r.ps("agent:assistant") == "No proving stacks."
    assert "weather (cli" in r.ps("cli")


def test_max_stacks(docker):
    r = make_runner(docker)
    for name in ("one", "two"):
        compose = "services:\n  a:\n    image: nginx:1\n"
        r.up(spec.parse(name, files(compose), DOMAIN), files(compose), "agent:assistant", 86400, max_stacks=2)
    with pytest.raises(ProvingError, match="already have 2"):
        r.up(spec.parse("three", files("services:\n  a:\n    image: nginx:1\n"), DOMAIN), files(), "agent:assistant",
             86400, max_stacks=2)
    # replacing one you have doesn't count as another
    r.up(spec.parse("one", files("services:\n  a:\n    image: nginx:1\n"), DOMAIN), files(), "agent:assistant",
         86400, max_stacks=2)


def test_down_and_reap_only_touch_proving_things(docker):
    real = FakeContainer(docker, {"name": "immich", "labels": {"com.docker.compose.project": "immich"}})
    docker.containers.items.append(real)
    r = make_runner(docker)
    r.up(spec.parse("weather", files(), DOMAIN), files(), "agent:assistant", 60)
    assert r.reap() == []  # not expired yet
    r.now = lambda: 1_000_000.0 + 61
    assert r.reap() == ["weather"]
    assert docker.containers.items == [real]
    assert [n.name for n in docker.networks.items] == ["proving", "proving-build", "postgres"]
    assert docker.volumes.items == []
    assert ("remove image", "sha256:proving-weather_app:latest") in docker.events
    assert ("remove image", "postgres:17") in docker.events and docker.images.local == {}
    assert ("remove container", "proving-weather_app", True) in docker.events  # with its unnamed volumes
    with pytest.raises(ProvingError, match="no proving stack"):
        r.down("immich", "cli")


def test_a_failed_pull_uses_the_local_copy_if_there_is_one(docker):
    compose = "services:\n  a:\n    image: nginx:1\n"
    docker.unpullable.add("nginx:1")
    r = make_runner(docker)
    with pytest.raises(ProvingError, match="couldn't pull nginx:1: 429"):
        r.up(spec.parse("one", files(compose), DOMAIN), files(compose), "cli", 60)
    assert not any(n.name == "proving-one" for n in docker.networks.items)  # nothing half-made
    docker.images.local["nginx:1"] = fake_image("nginx:1")
    assert "used the copy already here" in r.up(spec.parse("one", files(compose), DOMAIN), files(compose), "cli", 60)


ONE = "services:\n  a:\n    image: nginx:1\n"
BUILT = "services:\n  a:\n    build: .\n"


def up(r, name, compose=ONE, owner="cli", **kw):
    return r.up(spec.parse(name, files(compose), DOMAIN), files(compose), owner, 60, **kw)


@pytest.mark.parametrize("label", ["caddy", "caddy.reverse_proxy", "caddy_1", "proving", "proving.respond",
                                   "socket-proxy.allow.post.x", "prometheus.io/scrape",
                                   "com.docker.compose.project", "house.acbc.proving.stack"])
def test_an_image_with_labels_the_server_reads_is_refused(docker, label):
    """Docker copies an image's labels onto its containers, where Caddy, the
    proving ingress and docker-proxy would read them as config."""
    docker.images.registry["nginx:1"] = fake_image("nginx:1", {label: "x", "maintainer": "me"})
    with pytest.raises(ProvingError, match="carries labels"):
        up(make_runner(docker), "one")
    assert docker.containers.items == [] and "proving-one" not in [n.name for n in docker.networks.items]
    assert docker.images.local == {}  # and the image it pulled is gone again


def test_other_labels_are_fine(docker):
    docker.images.registry["nginx:1"] = fake_image("nginx:1", {"org.opencontainers.image.title": "nginx",
                                                               "maintainer": "x"})
    assert "one is up" in up(make_runner(docker), "one")


def test_a_built_image_is_checked_too(docker):
    def build_with_caddy_label(response, decode=False):
        tag = docker.images.built[-1]["t"]
        docker.images.local[tag] = fake_image(tag, {LABEL_STACK: "one", "caddy": "jellyfin.acbc.house"}, digests=())
        yield {"stream": "done"}

    docker.api._stream_helper = build_with_caddy_label
    with pytest.raises(ProvingError, match="built for a carries labels .*caddy"):
        up(make_runner(docker), "one", BUILT)
    assert docker.containers.items == [] and docker.images.local == {}


def test_a_base_image_with_onbuild_steps_or_too_big_is_refused(docker):
    docker.images.registry["python:3.13-slim"] = fake_image("python:3.13-slim", onbuild=["ADD http://192.168.1.1/ /x"])
    with pytest.raises(ProvingError, match="ONBUILD"):
        up(make_runner(docker), "one", BUILT)
    assert docker.images.built == []  # never reached the build
    docker.images.registry["nginx:1"] = fake_image("nginx:1", size=5 * 1024 ** 3)
    with pytest.raises(ProvingError, match="over the 4 GB"):
        up(make_runner(docker), "two")


def test_a_failed_pull_never_falls_back_to_an_image_built_here(docker):
    """A real service's own image has no registry digest: it can't stand in."""
    docker.unpullable.add("nginx:1")
    docker.images.local["nginx:1"] = fake_image("nginx:1", digests=())
    with pytest.raises(ProvingError, match="couldn't pull nginx:1"):
        up(make_runner(docker), "one")
    assert "nginx:1" in docker.images.local  # and it's left alone


def test_down_leaves_images_that_were_here_before(docker):
    docker.images.local["nginx:1"] = fake_image("nginx:1")
    r = make_runner(docker)
    up(r, "one")
    net = next(n for n in docker.networks.items if n.name == "proving-one")
    assert net.attrs["Labels"]["house.acbc.proving.images"] == ""
    r.down("one", "cli")
    assert "nginx:1" in docker.images.local


def test_images_pulled_for_a_stack_are_remembered_across_ups(docker):
    r = make_runner(docker)
    up(r, "one")
    up(r, "one", "services:\n  a:\n    image: redis:8\n")
    net = next(n for n in docker.networks.items if n.name == "proving-one")
    assert net.attrs["Labels"]["house.acbc.proving.images"] == "nginx:1,redis:8"
    r.down("one", "cli")
    assert docker.images.local == {}


def test_a_build_that_fails_or_runs_too_long_is_stopped_and_cleaned_up(docker):
    r = make_runner(docker)
    docker.api.chunks = [{"stream": "Step 2/2 : RUN false\n"}, {"error": "returned a non-zero code: 1"}]
    with pytest.raises(ProvingError, match="building a failed:\nStep 2/2 : RUN false\nreturned a non-zero code: 1"):
        up(r, "one", BUILT)
    assert docker.api.responses[-1].closed and docker.images.local == {}  # the base it pulled is gone too
    assert r.busy == {} and "failed: building a failed" in r.status_of("one", "cli")

    clock = {"t": 1_000_000.0}
    r.now = lambda: clock["t"]

    def endless():
        while True:
            clock["t"] += 60
            yield {"stream": "still going\n"}

    docker.api.chunks = endless()
    with pytest.raises(ProvingError, match="took over 15 minutes and was stopped"):
        up(r, "one", BUILT)
    assert docker.api.responses[-1].closed  # closing the connection is what stops the build
    assert docker.images.built[-1]["timeout"] == 300  # and a silent build times out by itself

    def stalls():
        yield {"stream": "Step 1/2\n"}
        raise TimeoutError("read timed out")

    docker.api.chunks = stalls()
    with pytest.raises(ProvingError, match="building a stopped: read timed out"):
        up(r, "one", BUILT)


def test_one_stack_cant_claim_anothers_address(docker):
    """`a-b` is both stack a-b's own address and a `<word>-b` of stack b."""
    routed = ("services:\n  a:\n    image: nginx:1\n    labels:\n      proving: 'http://{}.proving.acbc.house'\n"
              "      proving.reverse_proxy: '{{{{upstreams 80}}}}'\n")
    r = make_runner(docker)
    up(r, "a-b", routed.format("a-b"))
    with pytest.raises(ProvingError, match="a-b.proving.acbc.house is already the address of the a-b stack"):
        up(r, "b", routed.format("a-b"), owner="agent:assistant")
    up(r, "b", routed.format("b"), owner="agent:assistant")
    up(r, "a-b", routed.format("a-b"))  # its own address, on a second up, is fine
    # and no two stacks' containers or images share a name
    assert {c.name for c in docker.containers.items} == {"proving-a-b_a", "proving-b_a"}


def test_stacks_dont_wait_for_each_other_but_count_toward_the_limit(docker):
    import threading

    gate, started = threading.Event(), threading.Event()
    r = make_runner(docker)
    up(r, "old")
    r.sleep = lambda s: (started.set(), gate.wait(5))
    t = threading.Thread(target=lambda: up(r, "slow", owner="agent:assistant", max_stacks=2))
    t.start()
    assert started.wait(5)
    r.sleep = lambda s: None
    with pytest.raises(ProvingError, match="another change to slow is in progress"):
        r.down("slow", "cli")
    assert "old is gone" in r.down("old", "cli")  # another stack isn't held up
    up(r, "two", owner="agent:assistant", max_stacks=2)
    docker.networks.items = [n for n in docker.networks.items if n.name != "proving-slow"]  # as if still building
    with pytest.raises(ProvingError, match="already have 2 proving stacks \\(slow, two\\)"):
        up(r, "three", owner="agent:assistant", max_stacks=2)
    gate.set()
    t.join(5)
    assert r.busy == {}


def test_reap_sweeps_what_a_failed_up_left_behind(docker):
    r = make_runner(docker)
    up(r, "live", BUILT)
    docker.images.local["proving-gone_a:latest"] = fake_image("proving-gone_a:latest", {LABEL_STACK: "gone"}, ())
    docker.volumes.create("proving-gone_data", {LABEL_STACK: "gone"})
    docker.containers.create(name="proving-gone_a", labels={LABEL_STACK: "gone"})
    docker.images.local["proving-busy_a:latest"] = fake_image("proving-busy_a:latest", {LABEL_STACK: "busy"}, ())
    r.busy["busy"] = "cli"  # mid-up: its image has no network yet, and must stay
    assert r.reap() == []
    assert set(docker.images.local) == {"python:3.13-slim", "proving-live_a:latest", "proving-busy_a:latest"}
    assert docker.volumes.items == [] and [c.name for c in docker.containers.items] == ["proving-live_a"]


def test_up_needs_the_shared_network(docker):
    docker.networks.items = [n for n in docker.networks.items if n.name != "proving"]
    with pytest.raises(ProvingError, match="setup-network-and-firewall"):
        make_runner(docker).up(spec.parse("weather", files(), DOMAIN), files(), "cli", 60)


def test_a_build_needs_the_build_network(docker):
    docker.networks.items = [n for n in docker.networks.items if n.name != "proving-build"]
    assert "one is up" in up(make_runner(docker), "one")  # nothing to build: fine
    with pytest.raises(ProvingError, match="proving-build network doesn't exist"):
        up(make_runner(docker), "two", BUILT)


def test_subnets_are_allocated_around_used_ones(docker):
    docker.networks.items.append(FakeNetwork(docker, "proving-old", {LABEL_STACK: "old"}, "172.30.1.0/24"))
    make_runner(docker).up(spec.parse("weather", files(), DOMAIN), files(), "cli", 60)
    net = next(n for n in docker.networks.items if n.name == "proving-weather")
    assert net.attrs["IPAM"]["Config"][0]["Subnet"] == "172.30.2.0/24"


# ── the broker ──────────────────────────────────────────────────────────────

PROVER = Profile(name="assistant", allowed_tools=("Read", "WebFetch", "Bash"), egress=("github.com",), manual=True,
                 sessions=True, brokers=Brokers(proving=ProvingGrant(("up", "ps", "logs", "restart", "down"), 2, 3)))


def broker_tools(docker):
    r = make_runner(docker)
    return {t.name: t for t in proving_broker.tools(server.Tool, server.ToolError, get_runner=lambda: r)}, r


def test_broker_up_ps_logs_down(docker):
    tools, _ = broker_tools(docker)
    text = tools["up"].run(PROVER, {"name": "weather", "files": {k: v.decode() for k, v in files().items()}})
    assert "https://weather.proving.acbc.house" in text
    net = next(n for n in docker.networks.items if n.name == "proving-weather")
    assert net.attrs["Labels"]["house.acbc.proving.owner"] == "agent:assistant"
    assert net.attrs["Labels"]["house.acbc.proving.expires"] == str(1_000_000 + 3 * 86400)  # the grant's ttl_days
    assert "weather (agent:assistant" in tools["ps"].run(PROVER, {})
    assert "line 2" in tools["logs"].run(PROVER, {"name": "weather", "service": "app"})
    assert "gone" in tools["down"].run(PROVER, {"name": "weather"})


def test_broker_reports_refusals(docker):
    tools, _ = broker_tools(docker)
    with pytest.raises(server.ToolError, match="host mount"):
        tools["up"].run(PROVER, {"name": "x", "files": {"compose.yaml": "services:\n  a:\n    image: n:1\n"
                                                        "    volumes: ['/:/host']\n"}})
    for args, why in [({"name": "X", "files": {"a": "b"}}, "name:"), ({"name": "x", "files": "nope"}, "files:"),
                      ({"name": "x", "files": {"a": 1}}, "files:")]:
        with pytest.raises(server.ToolError, match=why):
            tools["up"].run(PROVER, args)
    with pytest.raises(server.ToolError, match="no proving stack"):
        tools["down"].run(PROVER, {"name": "nothing"})


def test_slow_up_returns_before_the_proxy_gives_up(docker):
    import threading

    gate = threading.Event()
    r = make_runner(docker)
    r.sleep = lambda s: gate.wait(5)
    tools = {t.name: t for t in proving_broker.tools(server.Tool, server.ToolError, get_runner=lambda: r, up_wait=0.05)}
    text = tools["up"].run(PROVER, {"name": "weather", "files": {k: v.decode() for k, v in files().items()}})
    assert "still starting" in text
    with pytest.raises(ProvingError, match="another change to weather is in progress"):
        r.down("weather", "cli")
    gate.set()


def test_proving_tools_over_mcp(docker):
    tools, _ = broker_tools(docker)
    state = server.State(cfg=config.Config(profiles={"assistant": PROVER}), secret="s",
                         run_lookup=lambda run: ("running", "assistant"), brokers={"proving": tools},
                         budgets=server.policy.Budgets())
    listed = server.handle_rpc(state, "proving", PROVER, "r1", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["up", "ps", "logs", "restart", "down"]
    assert server._logged_args("proving", {"name": "w", "files": {"compose.yaml": "abc"}}) == \
        {"name": "w", "files": {"compose.yaml": 3}}


def test_build_brokers_picks_what_this_process_serves():
    assert set(server.build_brokers()) == {"signoz", "docker", "proving"}
    assert set(server.build_brokers("proving")) == {"proving"}
    with pytest.raises(ValueError, match="no broker github"):
        server.build_brokers("github")


# ── agent.yaml and the dispatcher ───────────────────────────────────────────


def load(tmp_path, text: str):
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(text))
    return config.load_agent(folder, {})[0]


def test_proving_grant_sits_with_web_and_write_tools(tmp_path):
    p = load(tmp_path, """
        tools: [Read, Write, Bash, WebFetch, WebSearch]
        egress: [github.com]
        triggers: {manual: true}
        sessions: true
        brokers:
          proving: {allow: [up, ps, logs, down], max_stacks: 2, ttl_days: 3}
    """)
    assert p.brokers.proving == ProvingGrant(("up", "ps", "logs", "down"), 2, 3)
    assert p.brokers.names == ("proving",) and p.brokers.read_names == ()
    assert p.approvals  # site approvals still work: it reads nothing private


@pytest.mark.parametrize("text, why", [
    ("tools: [Read]\nbrokers:\n  proving: {allow: [up]}\n  docker: {allow: [logs], containers: ['*']}\n",
     "can't be combined"),
    ("tools: [Read]\ntriggers:\n  vikunja: {projects: [3]}\nbrokers:\n  proving: {allow: [up]}\n", "Vikunja"),
    ("brokers:\n  proving: {allow: [exec]}\n", "no tool exec"),
    ("brokers:\n  proving: {allow: [up], max_stacks: 50}\n", "whole number"),
    ("brokers:\n  proving: {allow: [up], privileged: true}\n", "unknown key"),
])
def test_proving_grant_refusals(tmp_path, text, why):
    with pytest.raises(ValueError, match=why):
        load(tmp_path, text)


def test_the_assistant_has_the_proving_broker():
    from pathlib import Path

    agents = Path(__file__).resolve().parents[2] / "agents"
    cfg = config.load(agents)
    assert cfg.profiles["assistant"].brokers.proving is not None
    assert "proving" not in cfg.profiles["ops"].brokers.names
    from dispatcher.main import agent_json

    assert json.dumps(agent_json(cfg.profiles["assistant"])["brokers"]["proving"])
