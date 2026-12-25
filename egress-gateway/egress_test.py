"""Tests for the egress command. Run: uv run --with pytest --with ruamel.yaml pytest egress-gateway"""

import importlib.machinery
import importlib.util
import ipaddress
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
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
        source: /run/egress-firewall/172.31.2.0-24.ready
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
    (("172.31.2.0-24.ready", "172.31.3.0-24.ready"), "readiness bind"),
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
    assert "/run/egress-firewall/172.31.1.0-24.ready" in snippet
    assert "create_host_path: false" in snippet
    write(repo / "freshrss" / "compose.yaml", GOOD_COMPOSE.replace("172.31.2.0", "172.31.1.0"))
    assert egress.main(["apply"]) == 0
    assert not (egress.STATE / "history").exists()
    assert not (egress.STATE / "policy" / "firewall.conf").exists()
    assert (egress.STATE / "firewall.conf").read_text().splitlines()[1:] == ["BLOCK=172.31.0.0/16", "172.31.1.0/24 listed"]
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
