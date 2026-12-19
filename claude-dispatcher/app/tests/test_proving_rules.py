"""The proving rules (proving/rules.yaml, dispatcher/proving/rules.py), what
reads them, and the dashboard's Settings and Files tabs (expiry, limits,
links and deploys from the dashboard)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from dispatcher.brokers import tokens
from dispatcher.brokers.proving_links import caddy_route, linkable
from dispatcher.proving import rules as R
from dispatcher.proving import spec
from dispatcher.proving.runner import ProvingError
from test_proving import DOMAIN, ONE, files
from test_proving_admin import NOW, SECRET, brokers_client, setup  # noqa: F401 (fixture)

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def rules_file(tmp_path, monkeypatch):
    path = tmp_path / "rules.yaml"
    monkeypatch.setenv("PROVING_RULES", str(path))
    R._cache.key = None
    yield path
    R._cache.key = None


def write(path: Path, text: str) -> None:
    path.write_text(text)
    # A new mtime even within the filesystem's resolution.
    t = time.time() + len(text) / 1000
    import os

    os.utime(path, (t, t))


def test_the_repos_file_is_the_defaults():
    assert R.parse((REPO / "proving" / "rules.yaml").read_text()) == R.DEFAULT


def test_every_problem_is_listed():
    with pytest.raises(R.RulesError) as err:
        R.parse("service:\n  memory: lots\n  cpus: 8\n  max_cpus: 2\n  colour: red\nlinks:\n  never: [ok, 'no way']\n"
                "nope: {}\n")
    joined = "\n".join(err.value.problems)
    assert "service.memory: 'lots' isn't a size" in joined
    assert "service.colour isn't a setting" in joined
    assert "links.never must be a list" in joined
    assert "'nope' isn't a section" in joined
    assert "service.cpus can't be more than service.max_cpus" in joined


def test_sizes_and_leaving_keys_out():
    r = R.parse("service:\n  max_memory: 4g\nlinks:\n  never: []\nexpiry:\n  keep_files_days: 60\n")
    assert r.max_memory == 4 * R.GB and r.memory == R.DEFAULT.memory
    assert r.never_link == () and r.keep_files_days == 60
    assert R.size_text(r.max_memory) == "4g" and R.size_words(512 * R.MB) == "512 MB"
    assert R.parse("") == R.DEFAULT


def test_current_follows_the_file_and_keeps_the_last_good_one(rules_file):
    assert R.current() == R.DEFAULT  # no file: the defaults
    write(rules_file, "stack:\n  max_services: 2\n")
    assert R.current().max_services == 2 and R.load_error() is None
    write(rules_file, "stack:\n  max_services: many\n")
    assert R.current().max_services == 2  # a bad edit loosens nothing
    assert "max_services" in R.load_error()


def test_spec_and_links_read_the_rules(rules_file):
    write(rules_file, "service:\n  memory: 256m\n  max_memory: 1g\nstack:\n  max_services: 1\n")
    plan = spec.parse("one", files(ONE), DOMAIN)
    assert plan.services[0].memory == 256 * R.MB
    with pytest.raises(spec.SpecError, match="over the 1g"):
        spec.parse("one", files("services:\n  a:\n    image: nginx:1\n    mem_limit: 2g\n"), DOMAIN)
    with pytest.raises(spec.SpecError, match="at most 1"):
        spec.parse("two", files("services:\n  a:\n    image: nginx:1\n  b:\n    image: nginx:1\n"), DOMAIN)


def container(name, project, networks=("caddy",), labels=None, ports=()):
    return {"Names": [f"/{name}"], "Image": "img", "State": "running",
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": name, **(labels or {})},
            "NetworkSettings": {"Networks": {n: {} for n in networks}},
            "Ports": [{"PrivatePort": p, "Type": "tcp"} for p in ports]}


def test_linkable_services_come_with_caddys_port(rules_file):
    write(rules_file, "links:\n  never: [postgres]\n")
    abs_labels = {"caddy": "*.acbc.house", "caddy.@audiobookshelf.host": "podcasts.acbc.house",
                  "caddy.reverse_proxy": "@audiobookshelf {{upstreams http 80}}"}
    assert caddy_route(abs_labels) == ("podcasts.acbc.house", 80)
    assert caddy_route({"caddy": "rss.acbc.house", "caddy.reverse_proxy": "{{upstreams 8000}}"}) == \
        ("rss.acbc.house", 8000)
    found = linkable([
        container("audiobookshelf", "audiobookshelf", labels=abs_labels, ports=(80, 443)),
        container("db", "postgres"),
        container("lonely", "lonely", networks=("other",)),
        container("mqtt", "mosquitto", ports=(1883,)),
        container("redis", "redis", labels={"caddy": "r.acbc.house", "caddy.reverse_proxy": "{{upstreams 6379}}"}),
    ])
    by = {f["container"]: f for f in found}
    assert set(by) == {"audiobookshelf", "mqtt", "redis"}  # redis is linkable once it's off the list
    assert by["audiobookshelf"]["port"] == 80 and by["audiobookshelf"]["host"] == "podcasts.acbc.house"
    assert by["mqtt"]["port"] == 1883 and by["mqtt"]["host"] is None  # its one port


def test_set_expiry_sooner_or_later_within_the_rules(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 7 * 86400)
    assert admin.set_expiry("one", int(NOW + 3600), "Chris") == NOW + 3600
    assert r.describe(plog.expiry())[0]["expires"] == NOW + 3600
    with pytest.raises(ProvingError, match="at least 10 minutes"):
        admin.set_expiry("one", int(NOW + 60), "Chris")
    with pytest.raises(ProvingError, match="at most 30 days"):
        admin.set_expiry("one", int(NOW + 40 * 86400), "Chris")
    assert plog.events("one")[0]["action"] == "expiry"


def test_set_limits_changes_the_container_and_is_kept(setup, monkeypatch):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600)
    seen = []
    monkeypatch.setattr(r, "set_limits", lambda name, svc, mem, cpus, owner: seen.append((svc, mem, cpus)) or "ok")
    admin.set_limits("one", {"a": {"memory": 1024 * R.MB, "cpus": 2}}, "Chris")
    assert seen == [("a", 1024 * R.MB, 2.0)] and plog.limits("one") == {"a": (1024 * R.MB, 2.0)}
    with pytest.raises(ProvingError, match="memory must be"):
        admin.set_limits("one", {"a": {"memory": "1g", "cpus": 1}}, "Chris")


def test_runner_refuses_limits_past_the_rules(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600)
    with pytest.raises(ProvingError, match="memory must be from 16m to 2g"):
        r.set_limits("one", "a", 3 * R.GB, 1, "dashboard")
    with pytest.raises(ProvingError, match="CPUs must be from 0.1 to 2"):
        r.set_limits("one", "a", R.GB, 4, "dashboard")


def test_a_kept_limit_is_used_by_the_next_up(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600, limits={"a": (R.GB, 1.5)})
    [app] = [c for c in docker.containers.list() if c.labels.get("house.acbc.proving.service") == "a"]
    assert app.kwargs["mem_limit"] == R.GB and app.kwargs["nano_cpus"] == int(1.5e9)
    # Never past the rules, whatever was kept.
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600, limits={"a": (8 * R.GB, 9)})
    [app] = [c for c in docker.containers.list() if c.labels.get("house.acbc.proving.service") == "a"]
    assert app.kwargs["mem_limit"] == 2 * R.GB and app.kwargs["nano_cpus"] == int(2e9)


def test_deploy_ups_the_edited_files_and_keeps_the_expiry(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "agent:assistant", 3600)
    admin.set_expiry("one", int(NOW + 2 * 86400), "Chris")
    edited = ONE + "  b:\n    image: redis:7\n"
    assert "Deploying one" in admin.deploy("one", {"compose.yaml": edited}, "Chris (dashboard)")
    end = time.time() + 3
    while admin.starting.get("one", "") is None and time.time() < end:
        time.sleep(0.02)
    assert "one" not in admin.starting
    [stack] = r.describe(plog.expiry())
    assert {s["name"] for s in stack["services"]} == {"a", "b"}
    assert stack["owner"] == "agent:assistant" and stack["expires"] == NOW + 2 * 86400
    assert plog.ups("one")[0]["owner"] == "agent:assistant"
    with pytest.raises(ProvingError, match="Can't run this"):
        admin.deploy("one", {"compose.yaml": "services:\n  a:\n    image: nginx\n"}, "Chris")


def test_the_new_routes(setup, rules_file):
    docker, r, plog, admin = setup
    c = brokers_client(admin)
    h = {"x-dispatcher-key": tokens.dispatcher_key(SECRET)}
    got = c.get("/proving/rules", headers=h).json()
    assert got["rules"]["max_links"] == 3 and got["grants"] == {"assistant": {"max_stacks": 3, "ttl_days": 7}}
    bad = c.post("/proving/rules/validate", headers=h, json={"text": "stack:\n  max_services: 0\n"}).json()
    assert bad["ok"] is False and "max_services" in bad["problems"][0]
    assert c.post("/proving/rules/validate", headers=h, json={"text": "links:\n  never: []\n"}).json()["ok"]
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600)
    resp = c.post("/proving/stacks/one/expiry", headers=h, json={"expires": NOW + 7200, "by": "Chris"})
    assert resp.status_code == 200 and resp.json()["expires"] == NOW + 7200
    assert c.post("/proving/stacks/one/limits", headers=h, json={"services": "a"}).status_code == 422
    assert c.post("/proving/stacks/one/link", headers=h, json={"target": "x"}).status_code == 422
