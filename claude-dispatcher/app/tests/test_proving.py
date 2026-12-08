"""Proving stacks: the compose checks, the runner against a fake Docker, the
proving broker's tools and its place in agent.yaml."""

from __future__ import annotations

import json
import textwrap
from types import SimpleNamespace

import pytest

from dispatcher import config
from dispatcher.brokers import proving as proving_broker
from dispatcher.brokers import server, tokens
from dispatcher.config import Brokers, Profile, ProvingGrant
from dispatcher.jobs import Runner as JobRunner
from dispatcher.proving import spec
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
    assert app.build == spec.Build(context="", dockerfile="Dockerfile") and app.image is None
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
    ("- not a mapping\n", "isn't a compose file"),
])
def test_refusals(compose, why):
    with pytest.raises(spec.SpecError) as err:
        spec.parse("weather", files(compose), DOMAIN)
    assert why in str(err.value), str(err.value)


def test_every_problem_is_listed_at_once():
    compose = "services:\n  a:\n    image: nginx\n    privileged: true\n    volumes: ['./x:/x']\n"
    with pytest.raises(spec.SpecError) as err:
        spec.parse("weather", files(compose), DOMAIN)
    assert len(err.value.problems) == 3


def test_names_paths_and_hosts():
    for bad in ["Weather", "1abc", "a--b", "a-", "-a", "a" * 31, "a_b", ""]:
        with pytest.raises(spec.SpecError, match="isn't a stack name"):
            spec.parse(bad, files(), DOMAIN)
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
    assert plan.services[0].build == spec.Build("web", "Containerfile", (("V", "1"),))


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

    def remove(self, force=False):
        self.docker.events.append(("remove container", self.name))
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
                      FakeNetwork(docker, "postgres", {}, "172.18.0.0/16")]

    def list(self, names=None, filters=None):
        return [n for n in self.items if (not names or n.name in names) and _match(n.attrs["Labels"], filters)]

    def create(self, name, driver, ipam, labels):
        subnet = ipam["Config"][0]["Subnet"]
        self.items.append(FakeNetwork(self.docker, name, labels, subnet))


class FakeVolumes:
    def __init__(self, docker):
        self.docker, self.items = docker, []

    def list(self, filters=None):
        name = (filters or {}).get("name")
        return [v for v in self.items if (not name or v.name == name) and _match(v.labels, filters)]

    def create(self, name, labels):
        vol = SimpleNamespace(name=name, labels=labels)
        vol.remove = lambda force=False: (self.docker.events.append(("remove volume", name)), self.items.remove(vol))
        self.items.append(vol)


class FakeImages:
    def __init__(self, docker):
        self.docker, self.built = docker, []

    def pull(self, ref):
        if ref in self.docker.unpullable:
            raise RuntimeError("429 Too Many Requests")
        self.docker.events.append(("pull", ref))

    def get(self, ref):
        if ref not in self.docker.local:
            raise RuntimeError("no such image")

    def build(self, **kwargs):
        import tarfile

        with tarfile.open(fileobj=kwargs["fileobj"]) as tar:
            kwargs["names"] = sorted(tar.getnames())
        self.built.append(kwargs)

    def list(self, filters=None):
        return [SimpleNamespace(id=b["tag"]) for b in self.built if _match(b["labels"], filters)]

    def remove(self, image_id, force=False):
        self.docker.events.append(("remove image", image_id))


class FakeDocker:
    def __init__(self):
        self.events = []
        self.unpullable, self.local = set(), set()
        self.containers = FakeContainers(self)
        self.networks = FakeNetworks(self)
        self.volumes = FakeVolumes(self)
        self.images = FakeImages(self)
        self.api = SimpleNamespace(create_endpoint_config=lambda aliases=None: {"Aliases": aliases})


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
                                   "house.acbc.proving.expires": str(1_000_000 + 86400)}
    assert [v.name for v in docker.volumes.items] == ["proving-weather_pgdata"]
    build = docker.images.built[0]
    assert build["network_mode"] == "proving" and build["tag"] == "proving-weather-app:latest"
    assert build["names"] == ["Dockerfile", "app.py", "compose.yaml"]
    assert ("pull", "postgres:17") in docker.events
    db, app = docker.containers.items
    for c in (db, app):
        k = c.kwargs
        assert k["cap_drop"] == ["ALL"] and k["cap_add"] == list(CAPABILITIES) and "NET_RAW" not in k["cap_add"]
        assert k["security_opt"] == ["no-new-privileges:true"] and k["privileged"] is False
        assert k["pids_limit"] == 512 and k["dns"] == ["192.168.1.2"]
        assert "ports" not in k and "volumes" not in k and "devices" not in k and "network_mode" not in k
    assert app.kwargs["image"] == "proving-weather-app:latest" and app.kwargs["mem_limit"] == 1024 ** 3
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
    assert [n.name for n in docker.networks.items] == ["proving", "postgres"]
    assert docker.volumes.items == []
    assert ("remove image", "proving-weather-app:latest") in docker.events
    with pytest.raises(ProvingError, match="no proving stack"):
        r.down("immich", "cli")


def test_a_failed_pull_uses_the_local_copy_if_there_is_one(docker):
    compose = "services:\n  a:\n    image: nginx:1\n"
    docker.unpullable.add("nginx:1")
    r = make_runner(docker)
    with pytest.raises(ProvingError, match="couldn't pull nginx:1: 429"):
        r.up(spec.parse("one", files(compose), DOMAIN), files(compose), "cli", 60)
    assert not any(n.name == "proving-one" for n in docker.networks.items)  # nothing half-made
    docker.local.add("nginx:1")
    assert "used the copy already here" in r.up(spec.parse("one", files(compose), DOMAIN), files(compose), "cli", 60)


def test_up_needs_the_shared_network(docker):
    docker.networks.items = [n for n in docker.networks.items if n.name != "proving"]
    with pytest.raises(ProvingError, match="setup-network-and-firewall"):
        make_runner(docker).up(spec.parse("weather", files(), DOMAIN), files(), "cli", 60)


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
    with pytest.raises(ProvingError, match="in progress"):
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
    assert set(server.build_brokers()) == {"signoz", "docker"}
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


def test_proxy_relays_the_proving_broker_to_its_own_socket():
    r = JobRunner("tok", images=None, client=object(), broker_secret="s", broker_dir="/var/lib/claude-brokers")
    assert r._broker_proxy_env(PROVER) == {
        "BROKER_SOCKET": "/brokers/broker.sock", "BROKER_NAMES": "proving",
        "BROKER_PROXY_KEY": tokens.proxy_key("s", "assistant"), "BROKER_SOCKETS": "proving=/brokers/proving.sock",
    }


def test_the_assistant_has_the_proving_broker():
    from pathlib import Path

    agents = Path(__file__).resolve().parents[2] / "agents"
    cfg = config.load(agents)
    assert cfg.profiles["assistant"].brokers.proving is not None
    assert "proving" not in cfg.profiles["ops"].brokers.names
    from dispatcher.main import agent_json

    assert json.dumps(agent_json(cfg.profiles["assistant"])["brokers"]["proving"])
