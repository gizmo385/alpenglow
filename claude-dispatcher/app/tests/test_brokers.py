"""The credential brokers: tokens, grants, the MCP service and both brokers,
and how the dispatcher hands them to a job."""

from __future__ import annotations

import json
import textwrap

import httpx
import pytest
from fastapi.testclient import TestClient

from dispatcher import config
from dispatcher.brokers import docker_read, policy, server, signoz, tokens
from dispatcher.config import Brokers, Config, DockerGrant, Profile, SignozGrant
from dispatcher.jobs import Runner, command, container_options

SECRET = "broker-secret"


# ── tokens ──────────────────────────────────────────────────────────────────


def test_tokens_round_trip_and_refuse_tampering():
    t = tokens.mint(SECRET, "abc123", "ops", "g1", 60, now=1000)
    c = tokens.verify(SECRET, t, now=1030)
    assert (c.run_id, c.agent, c.expires, c.grants) == ("abc123", "ops", 1060, "g1")
    assert tokens.verify(SECRET, t, now=1061) is None  # expired
    assert tokens.verify("other", t, now=1030) is None
    payload, sig = t.split(".")
    forged = tokens.mint("attacker", "abc123", "admin", "g1", 60, now=1000).split(".")[0]
    assert tokens.verify(SECRET, f"{forged}.{sig}", now=1030) is None
    for junk in ["", "x", "a.b.c", f"{payload}.é", f"{payload}.{sig}x"]:
        assert tokens.verify(SECRET, junk, now=1030) is None  # never raises
    assert tokens.verify("", t, now=1030) is None
    with pytest.raises(ValueError):
        tokens.mint("", "r", "a", "g", 60)
    assert tokens.proxy_key(SECRET, "ops") != tokens.proxy_key(SECRET, "upgrade")


# ── grants ──────────────────────────────────────────────────────────────────


def load_brokers(tmp_path, text: str) -> Brokers:
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text("tools: [Read, Grep, Glob]\n" + text)
    return config.load_agent(folder, {})[0].brokers


def test_broker_grants_in_agent_yaml(tmp_path):
    b = load_brokers(tmp_path, textwrap.dedent("""
        brokers:
          signoz: {allow: [traces, logs], services: [immich, "caddy*"], max_hours: 6}
          docker: {allow: [containers], containers: ["immich*"], log_lines: 50}
    """))
    assert b.signoz == SignozGrant(("logs", "traces"), ("immich", "caddy*"), max_hours=6)  # in the broker's order
    assert b.docker == DockerGrant(("containers",), ("immich*",), 50)
    assert b.allows("docker", "containers") and not b.allows("docker", "logs") and not b.allows("github", "x")
    assert b.names == ("signoz", "docker")
    assert load_brokers(tmp_path, "brokers: []\n") == Brokers()
    assert Brokers().names == ()
    assert b.digest() != Brokers(signoz=b.signoz).digest()
    for bad, why in [
        ("brokers:\n  signoz: {services: ['*']}\n", "list the tools"),
        ("brokers:\n  signoz: {allow: [logs]}\n", "list the services"),
        ("brokers:\n  docker: {allow: [logs]}\n", "list the containers"),
        ("brokers:\n  docker: {allow: [exec], containers: ['*']}\n", "no tool exec"),
        ("brokers:\n  signoz: {allow: [inspect], services: ['*']}\n", "no tool inspect"),
        ("brokers:\n  github: {}\n", "unknown key"),
        ("brokers:\n  signoz: {allow: [logs], services: ['*'], max_hours: 0}\n", "whole number"),
        ("brokers:\n  docker: {allow: [logs], containers: ['*'], exec: true}\n", "unknown key"),
    ]:
        with pytest.raises(ValueError, match=why):
            load_brokers(tmp_path, bad)


def test_broker_agents_cant_send_what_they_read(tmp_path):
    """An agent with brokers is assumed prompt-injected: no egress, no
    WebSearch, and no Vikunja trigger. Checked at load. Tools that only get
    out through its proxy (which then allows no sites) or a person's pull
    request are fine."""
    folder = tmp_path / "a"
    folder.mkdir()
    grant = "brokers:\n  docker: {allow: [logs], containers: ['*']}\n"
    for extra, why in [
        ("tools: [Read]\negress: [example.com]\n", "egress"),
        ("", "WebSearch"),  # the default tools include it
        ("tools: [Read]\ntriggers:\n  vikunja: {projects: [3]}\n", "Vikunja"),
    ]:
        (folder / "agent.yaml").write_text(extra + grant)
        with pytest.raises(ValueError, match=why):
            config.load_agent(folder, {})
    (folder / "agent.yaml").write_text("tools: [Read, Grep, Glob, WebFetch, Bash, Write, Edit]\n" + grant)
    profile = config.load_agent(folder, {})[0]
    # Its proxy allows no sites and holds none for a person.
    assert profile.brokers.docker is not None and profile.egress == () and not profile.approvals


def test_star_never_covers_sensitive_names():
    d = policy.DENIED_SERVICES
    assert policy.permitted("immich", ("*",), d)
    for name in ["claude-code", "claude-egress", "keycloak", "signoz-oauth2-proxy", "sudo", "sshd", "postgres",
                 "sshd-session", "su", "systemd-logind", "polkitd", "crowdsec", "beszel-socket-proxy",
                 "Claude-Code", "KEYCLOAK"]:
        assert not policy.permitted(name, ("*",), d), name
        assert policy.permitted(name, (name,), d)  # named one by one
    assert not policy.permitted("keycloak", ("k*",), d)
    assert not policy.permitted("vikunja", ("immich",), d)


def test_redaction():
    text = policy.redact(
        "GET /f?authsecret=gHRVMlDX&page=2 password=hunter22 key: sk-ant-api03-abcdefghijkl "
        "ghp_abcdefghijklmnopqrstuvwxyz0123 eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlc2ln ok"
    )
    for secret in ["gHRVMlDX", "hunter22", "sk-ant", "ghp_", "eyJhbGci"]:
        assert secret not in text, secret
    assert "page=2" in text and text.endswith("ok")
    cases = {
        "Authorization: Bearer abcdefghijklmnopqrst": "abcdefghijklmnop",
        "authorization: Token hunter2hunter2": "hunter2hunter2",
        "Proxy-Authorization: Basic dXNlcjpwYXNz": "dXNlcjpwYXNz",
        "Cookie: session=s3ss10nv4lue; theme=dark": "s3ss10nv4lue",
        "set-cookie: auth=abc123def456; Path=/": "abc123def456",
        "connecting to postgresql://immich:pg-pass-1@db:5432/immich": "pg-pass-1",
        "redis://default:r3d1spw@redis:6379": "r3d1spw",
        "request id 0123456789abcdef0123456789abcdef done": "0123456789abcdef0123456789abcdef",
        "POST /api/webhook/Ab3dEf6hIj9kLm2nOp5q": "Ab3dEf6hIj9kLm2nOp5q",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----": "b3BlbnNzaC1rZXk",
        "aws AKIAABCDEFGHIJKLMNOP used": "AKIAABCDEFGHIJKLMNOP",
        "secret tail aB3_dE6-gH9_jK2-mN5_pQ8-sT1_vW4-yZ7_bC0-eF3": "aB3_dE6-gH9_jK2",
        "client_secret: \"Zx9Yw8Vu7Ts6\"": "Zx9Yw8Vu7Ts6",
    }
    for line, secret in cases.items():
        assert secret not in policy.redact(line), line
    # The scheme and the line before it survive.
    assert policy.redact("Authorization: Bearer abcdefghijklmnopqrst") == "Authorization: [redacted]"
    assert policy.redact("postgresql://immich:pw@db/x") == "postgresql://immich:[redacted]@db/x"
    assert policy.redact("GET /healthz 200 12ms") == "GET /healthz 200 12ms"


def test_filters_cant_read_around_redaction():
    for bad in ["body CONTAINS 'password='", "body CONTAINS 'password=a'", "body CONTAINS 'token: x'",
                "body CONTAINS 'api_key=1'", "body CONTAINS 'Authorization: B'", "body CONTAINS 'Cookie:'",
                "body CONTAINS 'Bearer a'", "body CONTAINS '://vikunja:a'", "body CONTAINS 'private key'",
                "body REGEXP 'x'", "body like '%a%'", "attr ILIKE 'x'", "body NOT LIKE 'x'",
                "url.full >= 'postgres://'", "url.full between 'a' AND 'b'", "body < \"m\""]:
        assert not policy.filter_ok(bad), bad
    for ok in ["body CONTAINS 'timeout'", "severity_text = 'WARN'", "body CONTAINS 'monkey'",
               "body CONTAINS 'invalid token'", "body CONTAINS 'looks like'", "body CONTAINS 'secret rotation'",
               "status >= 500", "status BETWEEN 500 AND 599", "duration_nano > 1000", "body CONTAINS 'http://vikunja/api'"]:
        assert policy.filter_ok(ok), ok
    # Plain text to look for: the same shapes, but "like" is just a word.
    assert policy.text_ok("looks like a timeout") and not policy.text_ok("password=hun")


def test_budgets():
    b = policy.Budgets(calls=2, chars=10)
    u, _ = b.begin("r")
    assert b.begin("r") == (None, "One broker call at a time: wait for the last one to finish.")
    assert b.end(u, "12345") == "12345"
    u, _ = b.begin("r")
    assert b.end(u, "1234567890").startswith("12345\n(cut short")
    assert b.begin("r")[0] is None  # out of calls
    assert b.begin("other")[0] is not None


# ── the MCP service ─────────────────────────────────────────────────────────

OPS = Profile(
    name="ops",
    brokers=Brokers(signoz=SignozGrant(("services", "logs", "traces", "metric_names", "metrics"), ("immich", "caddy*"),
                                       metrics=("container.*", "system.*")),
                    docker=DockerGrant(("containers", "inspect", "logs"), ("immich*", "vikunja"), 5)),
)
PLAIN = Profile(name="upgrade")


class Runs:
    def __init__(self):
        self.rows = {"run1": ("running", "ops"), "done1": ("done", "ops"), "up1": ("running", "upgrade")}

    def __call__(self, run_id):
        return self.rows.get(run_id)


def client(budgets=None):
    st = server.State(
        cfg=Config(profiles={"ops": OPS, "upgrade": PLAIN}),
        secret=SECRET,
        run_lookup=Runs(),
        brokers=server.build_brokers(),
        budgets=budgets or policy.Budgets(),
    )
    return TestClient(server.create_app(st))


def headers(run="run1", agent="ops", grants=None, proxy=None):
    grants = grants if grants is not None else (OPS.brokers.digest() if agent == "ops" else PLAIN.brokers.digest())
    t = tokens.mint(SECRET, run, agent, grants, 600)
    return {"Authorization": f"Bearer {t}", "X-Broker-Proxy": proxy if proxy is not None else tokens.proxy_key(SECRET, agent)}


def rpc(c, broker, method, params=None, h=None, rid=1):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
    return c.post(f"/broker/{broker}/mcp", json=msg, headers=h if h is not None else headers())


def call(c, broker, tool, args=None, h=None):
    r = rpc(c, broker, "tools/call", {"name": tool, "arguments": args or {}}, h)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res["content"][0]["text"], res["isError"]


def test_who_may_call():
    with client() as c:
        assert rpc(c, "docker", "ping", h={}).status_code == 401
        assert rpc(c, "docker", "ping", h={"Authorization": "Bearer junk"}).status_code == 401
        # A token copied out of the ops job, presented through another agent's proxy.
        assert rpc(c, "docker", "ping", h=headers(proxy=tokens.proxy_key(SECRET, "upgrade"))).status_code == 403
        assert rpc(c, "docker", "ping", h=headers(proxy="")).status_code == 403
        # An agent without the broker, and a broker that doesn't exist.
        assert rpc(c, "docker", "ping", h=headers(run="up1", agent="upgrade")).status_code == 403
        assert rpc(c, "github", "ping").status_code == 403
        # The brokers' agents/ differs from the dispatcher's: fail closed.
        assert rpc(c, "docker", "ping", h=headers(grants="stale")).status_code == 403
        # A finished run, an unknown run, and a run of a different agent.
        assert rpc(c, "docker", "ping", h=headers(run="done1")).status_code == 401
        assert rpc(c, "docker", "ping", h=headers(run="nope")).status_code == 401
        ok = rpc(c, "docker", "ping")
        assert ok.status_code == 200 and ok.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
        # One message per request: no batches.
        batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(3)]
        assert c.post("/broker/docker/mcp", json=batch, headers=headers()).status_code == 400
        assert c.get("/broker/docker/mcp", headers=headers()).status_code == 405


def test_mcp_handshake_and_tool_list():
    with client() as c:
        init = rpc(c, "signoz", "initialize", {"protocolVersion": "2025-03-26"}).json()["result"]
        assert init["protocolVersion"] == "2025-03-26" and "tools" in init["capabilities"]
        note = c.post("/broker/signoz/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                      headers=headers())
        assert note.status_code == 202
        names = [t["name"] for t in rpc(c, "docker", "tools/list").json()["result"]["tools"]]
        assert names == ["containers", "inspect", "logs"]
        assert rpc(c, "docker", "tools/call", {"name": "exec", "arguments": {}}).json()["error"]["code"] == -32602


# ── docker ──────────────────────────────────────────────────────────────────

CONTAINERS = [
    {"Id": "3f9a" + "0" * 60, "Names": ["/keycloak"], "Image": "keycloak:26", "State": "running", "Status": "Up"},
    {"Id": "a1b2" + "0" * 60, "Names": ["/immich-server"], "Image": "immich:2", "State": "running", "Status": "Up 2h"},
    {"Id": "c3d4" + "0" * 60, "Names": ["/vikunja"], "Image": "vikunja", "State": "exited", "Status": "Exited (1)"},
    {"Id": "dead" + "0" * 60, "Names": ["/claude-dispatcher-dispatcher-1"], "Image": "x", "State": "running",
     "Status": "Up"},
]


def frame(text: str, stream: int = 1) -> bytes:
    data = text.encode()
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


@pytest.fixture
def docker_calls(monkeypatch):
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.url.path, dict(request.url.params)))
        path = request.url.path
        if path == "/containers/json":
            return httpx.Response(200, json=CONTAINERS)
        if path.endswith("/json"):
            cid = path.split("/")[2]
            c = next(c for c in CONTAINERS if c["Id"] == cid)
            return httpx.Response(200, json={
                "Name": c["Names"][0], "Config": {"Image": c["Image"], "Env": ["DB_PASSWORD=hunter2"],
                                                  "Labels": {"com.docker.compose.service": "server",
                                                             "caddy.basicauth": "secret-hash"}},
                "State": {"Status": "running", "Health": {"Status": "healthy", "Log": []}},
                "RestartCount": 3, "Mounts": [{"Source": "/srv/immich", "Destination": "/data", "RW": True}],
            })
        if path.endswith("/logs"):
            lines = b"".join(frame(f"2026-12-02T01:00:0{i}Z line {i} {'ERROR' if i % 2 else 'ok'}\n") for i in range(5))
            return httpx.Response(200, content=lines)
        return httpx.Response(404)

    monkeypatch.setattr(docker_read, "docker_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler), base_url="http://docker"))
    return calls


def test_docker_lists_only_granted_containers(docker_calls):
    with client() as c:
        text, err = call(c, "docker", "containers")
    assert not err and "immich-server" in text and "vikunja" in text
    assert "keycloak" not in text and "claude-dispatcher" not in text
    assert text.startswith(policy.UNTRUSTED_NOTE)


def test_docker_inspect_by_exact_name_without_env(docker_calls):
    with client() as c:
        text, err = call(c, "docker", "inspect", {"container": "immich-server"})
        assert not err
        info = json.loads(text.removeprefix(policy.UNTRUSTED_NOTE))
        assert info["name"] == "immich-server" and info["restart_count"] == 3
        assert "hunter2" not in text and "Env" not in text and "basicauth" not in text and "/srv/immich" not in text
        # Docker is asked by full id, never by the string the agent gave.
        assert docker_calls[-1][0] == "/containers/a1b2" + "0" * 60 + "/json"
        # A hex string matching a glob, which Docker would read as keycloak's id prefix.
        for name in ["3f9a", "a1b2", "immich", "keycloak", "../keycloak", "immich-server/../keycloak"]:
            text, err = call(c, "docker", "inspect", {"container": name})
            assert err, name
        assert not any(p.startswith("/containers/3f9a") for p, _ in docker_calls)


def test_docker_logs_are_capped(docker_calls):
    with client() as c:
        text, err = call(c, "docker", "logs", {"container": "vikunja", "lines": 500, "contains": "error"})
        refused, refused_err = call(c, "docker", "logs", {"container": "vikunja", "contains": "token="})
    assert refused_err and "redaction" in refused
    assert not err
    assert docker_calls[-1][1]["tail"] == "5"  # the grant's log_lines, not the 500 asked for
    assert "line 1 ERROR" in text and "line 2 ok" not in text


# ── signoz ──────────────────────────────────────────────────────────────────


@pytest.fixture
def signoz_calls(monkeypatch):
    calls = []
    reply = {"status": 200, "body": None}

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        calls.append((request.method, request.url.path, body))
        if reply["status"] != 200:
            return httpx.Response(reply["status"], json={"error": {"message": "secret internal detail"}})
        if request.url.path == "/api/v1/metrics":
            return httpx.Response(200, json={"status": "success", "data": {"metrics": [
                {"metric_name": "container.memory.usage.total", "type": "Gauge", "unit": "bytes", "description": "mem"},
                {"metric_name": "system.cpu.time", "type": "Sum", "unit": "s", "description": "cpu"},
                {"metric_name": "caddy_http_requests_total", "type": "Sum", "unit": "", "description": "reqs"},
            ]}})
        if body["requestType"] == "time_series":
            def s(name, *vals):
                return {"labels": [{"key": {"name": "service.name"}, "value": name}],
                        "values": [{"timestamp": 1_764_720_000_000 + i * 60_000, "value": v} for i, v in enumerate(vals)]}
            return httpx.Response(200, json={"data": {"data": {"results": [{"queryName": "A", "aggregations": [
                {"index": 0, "series": [s("immich", 1, 5, 3), s("claude-code", 9, 9, 9), s("vikunja", 2, 2)]}]}]}}})
        if body["requestType"] == "scalar":
            return httpx.Response(200, json={"data": {"data": {"results": [{
                "columns": [{"name": "service.name"}, {"name": "count()"}],
                "data": [["immich", 120], ["claude-code", 9000], ["caddy", 40]],
            }]}}})
        rows = reply["body"] or [
            {"timestamp": "t1", "data": {"body": "upload failed", "severity_text": "ERROR",
                                         "resources_string": {"service.name": "immich"}}},
            {"timestamp": "t2", "data": {"body": "prompt text", "resources_string": {"service.name": "claude-code"}}},
            {"timestamp": "t3", "data": {"body": "no service at all"}},
        ]
        return httpx.Response(200, json={"data": {"data": {"results": [{"rows": rows}]}}})

    monkeypatch.setattr(signoz, "signoz_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler), base_url="http://signoz"))
    return calls, reply


def test_signoz_only_sends_query_range(signoz_calls):
    calls, _ = signoz_calls
    with client() as c:
        call(c, "signoz", "services")
        call(c, "signoz", "logs", {"service": "immich"})
        call(c, "signoz", "traces", {"service": "caddy", "errors_only": True, "min_duration_ms": 500})
        call(c, "signoz", "metrics", {"metric": "system.cpu.time"})
        call(c, "signoz", "metric_names")
    assert {(m, p) for m, p, _ in calls} == {("POST", "/api/v5/query_range"), ("POST", "/api/v1/metrics")}


def test_signoz_service_limit(signoz_calls):
    calls, _ = signoz_calls
    with client() as c:
        text, err = call(c, "signoz", "services")
        assert not err and "immich" in text and "caddy" in text and "claude-code" not in text
        text, err = call(c, "signoz", "logs", {"service": "immich", "filter": "body CONTAINS 'failed'"})
        assert not err
        expr = calls[-1][2]["compositeQuery"]["queries"][0]["spec"]["filter"]["expression"]
        assert expr == "(resource.service.name = 'immich') AND (body CONTAINS 'failed')"
        # Rows from other services, or with no service.name, are dropped on the way out too.
        assert "upload failed" in text and "prompt text" not in text and "no service at all" not in text
        assert "2 rows weren't from a granted service" in text
        # The grant has a glob, so a service must be named; and named ones are checked.
        assert call(c, "signoz", "logs", {})[1]
        assert call(c, "signoz", "logs", {"service": "claude-code"})[1]
        assert call(c, "signoz", "logs", {"service": "keycloak"})[1]
        # A filter can't break out of its brackets.
        for bad in ["x) OR (true", "body = 'a", "((x)", "x)) OR ((1=1"]:
            text, err = call(c, "signoz", "logs", {"service": "immich", "filter": bad})
            assert err and "balance" in text, bad
        # A filter can't match on credential words.
        text, err = call(c, "signoz", "logs", {"service": "immich", "filter": "body CONTAINS 'password='"})
        assert err and "redaction" in text
        # The window is capped by the grant.
        assert call(c, "signoz", "logs", {"service": "immich", "minutes": 25 * 60})[1]


def test_signoz_errors_dont_echo_detail(signoz_calls):
    _, reply = signoz_calls
    reply["status"] = 400
    with client() as c:
        text, err = call(c, "signoz", "logs", {"service": "immich"})
    assert err and "secret internal detail" not in text and "400" in text


def test_balanced():
    assert signoz.balanced("body CONTAINS 'a)b' AND (x = \"(\")")
    assert signoz.balanced("a = 'it\\'s'")
    assert not signoz.balanced("a = 'it\\'s")
    assert not signoz.balanced(")(")


# ── the dispatcher's side ───────────────────────────────────────────────────


def test_job_gets_the_brokers_as_mcp_servers():
    cmd = command(OPS, broker_token="tok123")
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert {"mcp__signoz__logs", "mcp__docker__inspect"} <= set(allowed) and "mcp__docker" not in allowed
    cfg = json.loads(cmd[cmd.index("--mcp-config") + 1])
    assert cfg["mcpServers"]["docker"] == {
        "type": "http", "url": "http://claude-egress-ops:3128/broker/docker/mcp",
        "headers": {"Authorization": "Bearer tok123"},
    }
    assert "--strict-mcp-config" in cmd
    disallowed = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert "Bash" in disallowed and "WebFetch" in disallowed and "Read" not in disallowed
    assert "Agent" in disallowed
    plain = command(PLAIN)
    assert "--mcp-config" not in plain
    opts = container_options(OPS, "t", "img")
    assert opts["environment"]["NO_PROXY"] == "claude-egress-ops"


def test_only_broker_agents_proxies_mount_the_socket():
    r = Runner("tok", images=None, client=object(), broker_secret=SECRET, broker_dir="/var/lib/claude-brokers")
    env = r._broker_proxy_env(OPS)
    assert env == {"BROKER_SOCKET": "/brokers/broker.sock", "BROKER_NAMES": "signoz,docker",
                   "BROKER_PROXY_KEY": tokens.proxy_key(SECRET, "ops")}
    assert r._broker_proxy_env(PLAIN) == {}


def test_a_broker_agent_without_a_secret_fails_cleanly():
    r = Runner("tok", images=None, client=object())
    result = r.run(OPS, "hi", run_id="r1")
    assert result.is_error and "BROKER_SECRET" in result.text


def test_risky_tools_were_checked_against_this_claude_code_version():
    """RISKY_TOOLS was checked against this Claude Code's tool names. When
    the version changes, check its tool list for new tools that can write,
    fetch or run things, add them, then update this pin."""
    from pathlib import Path

    from dispatcher.jobs import RISKY_TOOLS

    dockerfile = Path(__file__).resolve().parents[2] / "job" / "Dockerfile"
    assert "ARG CLAUDE_CODE_VERSION=2.1.309\n" in dockerfile.read_text()
    assert {"Bash", "WebFetch", "WebSearch", "Write", "Edit", "Agent"} <= set(RISKY_TOOLS)


def test_allow_narrows_a_grant_to_some_tools(docker_calls):
    narrow = Profile(name="ops", brokers=Brokers(docker=DockerGrant(("containers",), ("immich*",), 5)))
    st = server.State(cfg=Config(profiles={"ops": narrow}), secret=SECRET, run_lookup=Runs(),
                      brokers=server.build_brokers(), budgets=policy.Budgets())
    h = headers(grants=narrow.brokers.digest())
    with TestClient(server.create_app(st)) as c:
        listed = rpc(c, "docker", "tools/list", h=h).json()["result"]["tools"]
        assert [t["name"] for t in listed] == ["containers"]
        assert not call(c, "docker", "containers", h=h)[1]
        before = len(docker_calls)
        for tool in ["inspect", "logs"]:
            r = rpc(c, "docker", "tools/call", {"name": tool, "arguments": {"container": "immich-server"}}, h)
            assert "error" in r.json(), tool
        assert len(docker_calls) == before  # refused before reaching Docker
    cmd = command(narrow, broker_token="t")
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert "mcp__docker__containers" in allowed and "mcp__docker__logs" not in allowed


def test_signoz_metrics(signoz_calls):
    calls, reply = signoz_calls
    with client() as c:
        text, err = call(c, "signoz", "metric_names")
        assert not err and "container.memory.usage.total" in text and "system.cpu.time" in text
        assert "caddy_http" not in text  # not in the grant's metrics
        assert "system.cpu" in call(c, "signoz", "metric_names", {"search": "CPU"})[0]
        assert calls[-1][:2] == ("POST", "/api/v1/metrics")

        text, err = call(c, "signoz", "metrics", {"metric": "container.memory.usage.total", "stat": "max",
                                                  "by": ["service.name"], "filter": "state = 'used'"})
        assert not err, text
        spec = calls[-1][2]["compositeQuery"]["queries"][0]["spec"]
        assert calls[-1][2]["requestType"] == "time_series"
        assert spec["aggregations"][0] == {"metricName": "container.memory.usage.total", "temporality": "",
                                           "timeAggregation": "max", "spaceAggregation": "sum", "reduceTo": "avg"}
        assert spec["filter"]["expression"] == "state = 'used'" and spec["groupBy"][0]["name"] == "service.name"
        assert "service.name=immich: min 1 avg 3 max 5" in text and "vikunja" in text
        assert "claude-code" not in text and "1 series were from services" in text

        p95 = call(c, "signoz", "metrics", {"metric": "system.cpu.time", "stat": "p95"})
        assert not p95[1]
        agg = calls[-1][2]["compositeQuery"]["queries"][0]["spec"]["aggregations"][0]
        assert (agg["timeAggregation"], agg["spaceAggregation"]) == ("", "p95")

        for bad in [{"metric": "caddy_http_requests_total"}, {"metric": "a b"}, {"metric": "system.cpu.time", "stat": "x"},
                    {"metric": "system.cpu.time", "by": ["a", "b", "c", "d"]},
                    {"metric": "system.cpu.time", "by": ["x) OR (1"]},
                    {"metric": "system.cpu.time", "filter": "x) OR (true"},
                    {"metric": "system.cpu.time", "filter": "url >= 'a'"},
                    {"metric": "system.cpu.time", "minutes": 25 * 60}]:
            assert call(c, "signoz", "metrics", bad)[1], bad
        # The step keeps a long window to about 60 points.
        call(c, "signoz", "metrics", {"metric": "system.cpu.time", "minutes": 24 * 60})
        assert calls[-1][2]["compositeQuery"]["queries"][0]["spec"]["stepInterval"] == 1440

        reply["status"] = 500
        text, err = call(c, "signoz", "metric_names")
        assert err and "dashboards.py" in text and "secret internal detail" not in text


def test_metrics_grant(tmp_path):
    b = load_brokers(tmp_path, "brokers:\n  signoz: {allow: [metrics], services: ['*'], metrics: ['system.*']}\n")
    assert b.signoz.metrics == ("system.*",)
    for bad, why in [
        ("brokers:\n  signoz: {allow: [metrics], services: ['*']}\n", "list the metrics"),
        ("brokers:\n  signoz: {allow: [logs], services: ['*'], metrics: ['*']}\n", "allow metric_names or metrics"),
    ]:
        with pytest.raises(ValueError, match=why):
            load_brokers(tmp_path, bad)
