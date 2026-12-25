"""Tests for the egress command. Run: uv run --with pytest --with ruamel.yaml pytest egress-gateway"""

import importlib.machinery
import importlib.util
import ipaddress
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import network_check
import smoke

loader = importlib.machinery.SourceFileLoader("egress_cli", str(HERE / "egress"))
spec = importlib.util.spec_from_loader("egress_cli", loader)
egress = importlib.util.module_from_spec(spec)
loader.exec_module(egress)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "egress-gateway").mkdir()
    monkeypatch.setattr(egress, "ROOT", tmp_path)
    monkeypatch.setattr(egress, "CONFIG", tmp_path / "egress-gateway" / "egress.yaml")
    monkeypatch.setattr(egress, "STATE", tmp_path / "egress-gateway" / "state")
    monkeypatch.setattr(egress, "docker_subnets", lambda: set())
    return tmp_path


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


GOOD_COMPOSE = """\
services:
  freshrss:
    image: freshrss/freshrss:1.31.0
    volumes:
      - type: bind
        source: /run/egress-firewall/block-172.31.0.0-16.ready
        target: /run/egress-firewall.ready
        read_only: true
        bind:
          create_host_path: false
    networks:
      caddy: {}
      egress-freshrss:
        gw_priority: 10
networks:
  caddy:
    external: true
  egress-freshrss:
    name: egress-freshrss
    ipam:
      config:
        - subnet: 172.31.2.0/24
"""


def config(services: str) -> str:
    return "block: 172.31.0.0/16\nservices:\n" + services


def test_validate_catches_bad_entries():
    data = egress.yaml().load(config(
        "  a:\n    mode: open\n    subnet: 172.31.1.0/24\n"
        "  b:\n    mode: watch\n    subnet: 10.9.0.0/24\n"
        "  c:\n    mode: listed\n    subnet: 172.31.1.128/25\n    sites: ['*.example.com', 1.2.3.4, ok.example.com]\n"
    ))
    problems = "\n".join(egress.validate(data))
    assert "services.a.mode" in problems
    assert "isn't inside the block" in problems
    assert "overlaps a's" in problems
    assert "'*.example.com'" in problems and "'1.2.3.4'" in problems
    assert "ok.example.com" not in problems


def test_free_subnet_skips_taken_ones_and_docker_ones():
    data = egress.yaml().load(config("  a:\n    mode: watch\n    subnet: 172.31.1.0/24\n"))
    assert str(egress.free_subnet(data)) == "172.31.2.0/24"
    assert str(egress.free_subnet(data, {ipaddress.IPv4Network("172.31.2.0/23")})) == "172.31.4.0/24"


def test_check_passes_a_matching_compose_file(repo):
    write(repo / "freshrss" / "compose.yaml", GOOD_COMPOSE)
    data = egress.yaml().load(config("  freshrss:\n    mode: watch\n    subnet: 172.31.2.0/24\n"))
    assert egress.check(data) == []


@pytest.mark.parametrize("change, expected", [
    (("create_host_path: false", "create_host_path: true"), "readiness bind"),
    (("read_only: true", "read_only: false"), "readiness bind"),
    (("block-172.31.0.0-16.ready", "172.31.3.0-24.ready"), "readiness bind"),
    (("type: bind", "type: volume"), "readiness bind"),
    (("gw_priority: 10", "gw_priority: 0"), "needs the highest gw_priority"),
    (("caddy: {}", "caddy: {gw_priority: 20}"), "needs the highest gw_priority"),
    (("subnet: 172.31.2.0/24", "subnet: 172.31.3.0/24"), "needs exactly the subnet 172.31.2.0/24"),
    (("    name: egress-freshrss\n", ""), "needs `name: egress-freshrss`"),
    (("    name: egress-freshrss\n", "    name: egress-freshrss\n    enable_ipv6: true\n"), "can't have IPv6"),
    (("      egress-freshrss:\n        gw_priority: 10\n", ""), "isn't on egress-freshrss"),
])
def test_check_flags_compose_mistakes(repo, change, expected):
    write(repo / "freshrss" / "compose.yaml", GOOD_COMPOSE.replace(*change))
    data = egress.yaml().load(config("  freshrss:\n    mode: watch\n    subnet: 172.31.2.0/24\n"))
    assert any(expected in p for p in egress.check(data)), egress.check(data)


def test_check_flags_a_service_nobody_defines(repo):
    data = egress.yaml().load(config("  ghost:\n    mode: none\n    subnet: 172.31.2.0/24\n"))
    assert "no compose file" in egress.check(data)[0]


def test_add_then_apply_writes_both_state_files(repo, capsys):
    write(egress.CONFIG, "# kept\n" + config("  {}\n").replace("services:\n  {}\n", "services: {}\n"))
    assert egress.main(["add", "freshrss", "--mode", "listed"]) == 0
    text = egress.CONFIG.read_text()
    assert text.startswith("# kept") and "freshrss:" in text and "172.31.1.0/24" in text
    snippet = capsys.readouterr().out
    assert "egress-freshrss" in snippet
    assert "/run/egress-firewall/block-172.31.0.0-16.ready" in snippet
    assert "create_host_path: false" in snippet
    write(repo / "freshrss" / "compose.yaml", GOOD_COMPOSE.replace("172.31.2.0", "172.31.1.0"))
    assert egress.main(["apply"]) == 0
    assert not (egress.STATE / "history").exists()
    assert not (egress.STATE / "policy" / "firewall.conf").exists()
    assert (egress.STATE / "firewall.conf").read_text().splitlines()[1:] == ["BLOCK=172.31.0.0/16"]
    assert '"mode": "listed"' in (egress.STATE / "policy" / "gateway.json").read_text()


def test_apply_writes_nothing_when_check_fails(repo):
    write(egress.CONFIG, config("  freshrss:\n    mode: watch\n    subnet: 172.31.2.0/24\n"))
    assert egress.main(["apply"]) == 1
    assert not (egress.STATE / "policy" / "gateway.json").exists()


def test_seen_add_puts_watched_sites_on_the_list(repo):
    write(egress.CONFIG, config("  freshrss:\n    mode: watch\n    subnet: 172.31.2.0/24\n    sites: [github.com]\n"))
    write(egress.STATE / "history" / "seen.json", '{"freshrss": {"github.com": {"count": 3, "last": "2026-12-21T08:00:00Z"},'
          ' "feeds.example.org": {"count": 1, "last": "2026-12-21T08:00:00Z"}}}')
    assert egress.main(["seen", "freshrss", "--add"]) == 0
    sites = egress.load()["services"]["freshrss"]["sites"]
    assert list(sites) == ["github.com", "feeds.example.org"]


@pytest.mark.parametrize("subnet, valid", [
    ("10.0.0.0/8", True), ("10.0.0.0/30", True),
    ("10.0.0.0/31", False), ("10.0.0.0/32", False),
    ("10.0.0.0/255.255.255.0", False),
])
def test_gateway_subnet_contract(subnet, valid):
    data = {"block": "10.0.0.0/8", "services": {"app": {"mode": "watch", "subnet": subnet}}}
    problems = egress.validate(data)
    if not valid:
        assert any("prefix" in p for p in problems)
        return
    assert not problems
    import json
    import subprocess
    subprocess.run(
        ["node", "-e", "require('./gateway.js').loadConfig(require('fs').readFileSync(0, 'utf8'))"],
        cwd=HERE, input=json.dumps(egress.gateway_config(data)), text=True, check=True,
    )


def test_static_block_and_overlap_check():
    data = egress.yaml().load(config("  app: {mode: watch, subnet: 172.31.1.0/24}\n"))
    static = egress.firewall_config(data)
    for mode in egress.MODES:
        data["services"]["app"]["mode"] = mode
        assert static == egress.firewall_config(data)
    assert static == egress.firewall_config({"block": data["block"], "services": {}})
    name = "egress-app"
    bridge = {"Name": name, "Driver": "bridge", "Labels": {"com.docker.compose.network": name},
              "IPAM": {"Config": [{"Subnet": "172.31.1.0/24"}]}}

    def errors(net, pool="10.0.0.0/8"):
        return network_check.conflicts(data["block"], data["services"], [net], [{"Base": pool}])

    assert not errors(bridge)
    assert errors(bridge, "172.28.0.0/14")
    assert errors(dict(bridge, Labels={}))
    assert errors(dict(bridge, Name="unrelated"))
    for cidr in ("172.31.98.0/24", "172.30.0.0/15", "172.31.1.32/28"):
        assert errors(dict(bridge, Name="foreign", IPAM={"Config": [{"Subnet": cidr}]}))
    assert not errors(dict(bridge, Name="foreign", IPAM={"Config": [{"Subnet": "10.0.2.0/24"}]}))


def test_docker_inventory_failure_stops_check(monkeypatch):
    monkeypatch.setattr(network_check, "docker", lambda *args: "")
    with pytest.raises(ValueError, match="no networks"):
        network_check.inspect("172.31.0.0/16", {})


def test_policy_operations_preserve_firewall_and_scope(repo):
    write(egress.CONFIG, config("  freshrss: {mode: watch, subnet: 172.31.2.0/24}\n"))
    write(repo / "freshrss" / "compose.yaml", GOOD_COMPOSE)
    assert egress.main(["apply"]) == 0
    firewall = egress.STATE / "firewall.conf"
    stamp = firewall.stat().st_mtime_ns

    def call(op, **kw):
        return egress.control({"op": op, "service": "freshrss", **kw}, {"freshrss"})

    with pytest.raises(egress.Problem, match="unavailable"):
        egress.control({"op": "get_policy", "service": "freshrss"}, set())
    assert call("list_services") == ["freshrss"]
    with pytest.raises(egress.Problem):
        call("add_site", site="192.168.0.1")
    with pytest.raises(egress.Problem):
        call("set_mode", mode="open")
    call("add_site", site="EXAMPLE.com")
    call("set_mode", mode="listed")
    assert call("get_policy") == {"mode": "listed", "sites": ["example.com"], "subnet": "172.31.2.0/24"}
    assert call("seen")["total"] == 0
    call("remove_site", site="example.com")
    assert call("get_policy")["sites"] == []
    assert firewall.stat().st_mtime_ns == stamp
    with egress.exclusive(), pytest.raises(egress.Problem, match="in progress"):
        call("set_mode", mode="none")
    write(egress.CONFIG, egress.CONFIG.read_text().replace("listed", "none"))
    with pytest.raises(egress.Problem, match="differs"):
        call("set_mode", mode="watch")


def test_test_policy_is_restored_even_on_interrupt(tmp_path):
    path = tmp_path / "gateway.json"
    old = {"services": {"egress-test": {"mode": "none", "sites": []}, "other": {"mode": "listed"}}}
    path.write_text(json.dumps(old))
    with pytest.raises(KeyboardInterrupt):
        with smoke.temporary_modes(path, egress.write, True) as (_, switch):
            switch("watch")
            changed = json.loads(path.read_text())["services"]
            assert changed["egress-test"]["mode"] == "watch"
            assert changed["other"] == old["services"]["other"]
            raise KeyboardInterrupt
    assert path.read_text() == json.dumps(old)


def test_live_suite_requires_actual_policy_denials(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path, history = tmp_path / "gateway.json", tmp_path / "seen.json"
    original = json.dumps({"services": {"egress-test": {"subnet": "172.31.1.0/24", "mode": "none", "sites": []}}})
    path.write_text(original)
    decisions = []
    drop_logs = False

    def fake(cmd, **kwargs):
        assert cmd[0] == "docker"
        if cmd[1] == "network":
            return SimpleNamespace(stdout=json.dumps([{"Containers": {"id": {
                "Name": "egress-test", "IPv4Address": "172.31.1.2/24"}}}]))
        if cmd[1] == "logs":
            return SimpleNamespace(stdout="" if drop_logs else json.dumps(decisions[-1]))
        assert cmd[1:4] == ["exec", "egress-test", "curl"]
        mode = json.loads(path.read_text())["services"]["egress-test"]["mode"]
        scheme, host = cmd[-1].split("://")
        deny = mode == "none" or (mode == "listed" and host == "github.com")
        decisions.append({"service": "egress-test", "host": host, "kind": "tls" if scheme == "https" else "http",
                          "verdict": "deny" if deny else "watch" if mode == "watch" else "allow",
                          "why": "mode none" if mode == "none" else "not on the list"})
        if mode == "watch":
            history.write_text('{"egress-test":{"example.com":{"count":1}}}')
        return SimpleNamespace(returncode=1 if deny else 0)

    monkeypatch.setattr(smoke.subprocess, "run", fake)
    smoke.run(path, history, egress.write, True, False)
    assert len(decisions) == 12
    assert path.read_text() == original
    drop_logs = True
    with pytest.raises(RuntimeError, match="expected deny"):
        smoke.run(path, history, egress.write, False, False)


@pytest.mark.parametrize("fail", [False, True])
def test_dashboard_network_membership(repo, monkeypatch, fail):
    import enrollment
    from types import SimpleNamespace

    compose = repo / "reader" / "compose.yaml"
    write(compose, "services:\n  reader:\n    image: example\n    networks: [caddy, postgres]\n    volumes: [data:/data]\n"
          "  helper: {image: helper}\nnetworks:\n  caddy: {external: true}\n  postgres: {external: true}\nvolumes: {data: {}}\n")
    write(egress.CONFIG, config("  {}\n"))
    assert egress.main(["apply"]) == 0
    old = {p: p.read_text() for p in (egress.CONFIG, compose, egress.live_policy())}
    calls = []
    monkeypatch.setattr(network_check, "inspect", lambda *a: [])
    removed = []

    def docker(_, op, *args):
        if op == "ls":
            return "egress-reader\n"
        if op == "inspect":
            return json.dumps([{"Name": "egress-reader", "Id": "bridge-id", "Driver": "bridge",
                                "Labels": {"com.docker.compose.network": "egress-reader"},
                                "IPAM": {"Config": [{"Subnet": "172.31.1.0/24"}]}}])
        assert op == "rm"
        removed.append(args)

    monkeypatch.setattr(network_check, "docker", docker)

    def run(cmd, **kwargs):
        if "up" in cmd:
            calls.append(cmd)
            assert "--no-deps" in cmd and cmd[-1] == "reader"
            if fail and len(calls) == 1:
                raise enrollment.subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(stdout="reader\n")

    monkeypatch.setattr(enrollment.subprocess, "run", run)
    payload = {"op": "enroll", "project": "reader", "service": "reader"}
    if fail:
        with pytest.raises(enrollment.subprocess.CalledProcessError):
            enrollment.change(egress, payload)
        assert all(p.read_text() == text for p, text in old.items())
        assert len(calls) == 2
        assert removed == [("bridge-id",)]
        return
    enrollment.change(egress, payload)
    assert egress.read_policy()["services"]["reader"]["mode"] == "watch"
    assert egress.check(egress.load()) == []
    enrollment.change(egress, {**payload, "op": "detach"})
    assert not egress.read_policy()["services"]
    doc = egress.yaml().load(compose.read_text())
    assert list(doc["services"]["reader"]["networks"]) == ["caddy", "postgres"]
    assert doc["services"]["reader"]["volumes"] == ["data:/data"]
    assert doc["services"]["helper"] == {"image": "helper"}
    assert len(calls) == 2
    assert removed == [("bridge-id",)]
