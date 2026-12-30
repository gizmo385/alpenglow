"""The updates, crowdsec and agents brokers, the grants that go with them,
and the dispatcher's /brokers/runs, which start_agent calls."""

from __future__ import annotations

import json
import textwrap
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from test_actions import DISPATCHER, RUN, agent_headers, mcp_call_raw
from test_brokers import SECRET, Runs

from dispatcher import broker_specs, config
from dispatcher.brokers import actions, agents, crowdsec, policy, server, tokens, updates
from dispatcher.config import AgentsGrant, Brokers, Config, Profile, ToolGrant

REGISTRY = broker_specs.Registry()


def load(tmp_path, text: str) -> Profile:
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(text))
    return config.load_agent(folder, {}, REGISTRY)[0]


def allowed(fn, by="chris (dashboard)", run="abcdefabcdef"):
    """Run a tool as an action a person allowed."""
    return actions._as_allowed(by, run, fn)


# ── grants ──────────────────────────────────────────────────────────────────

CARD = "tools: [Read, WebFetch]\negress: [github.com]\ntriggers: {vikunja: {projects: [2]}, manual: true}\n"


def test_a_card_may_start_an_agent_whose_brokers_only_read_public_things(tmp_path):
    p = load(tmp_path, CARD + "brokers: {updates: {allow: [updates, builds, security, findings, status]}}")
    assert p.brokers.plain_reads
    with pytest.raises(ValueError, match="can't have a Vikunja trigger unless"):
        load(tmp_path, CARD + "brokers: {updates: {allow: [updates, update], approve: [update]}}")
    with pytest.raises(ValueError, match="can't have a Vikunja trigger unless"):
        load(tmp_path, CARD + "brokers: {crowdsec: {allow: [decisions], approve: [decisions]}}")
    with pytest.raises(ValueError, match="can't have a Vikunja trigger unless"):
        load(tmp_path, CARD + "brokers: {uptime: {allow: [monitors], approve: [monitors]}}")
    with pytest.raises(ValueError, match="can't have a Vikunja trigger unless"):
        load(tmp_path, CARD + "brokers: {proving: {allow: [ps]}}")


SESSION = "tools: [Read]\ntriggers: {manual: true}\nsessions: true\n"


def test_writes_always_ask_and_crowdsec_reads_are_private(tmp_path):
    with pytest.raises(ValueError, match="update change the server"):
        load(tmp_path, SESSION + "brokers: {updates: {allow: [updates, update]}}")
    with pytest.raises(ValueError, match="unban change the server"):
        load(tmp_path, SESSION + "brokers: {crowdsec: {allow: [alerts, unban]}}")
    with pytest.raises(ValueError, match="start_agent change the server"):
        load(tmp_path, SESSION + "brokers: {agents: {allow: [start_agent], agents: [assistant]}}")
    web = "tools: [Read, WebFetch]\ntriggers: {manual: true}\nsessions: true\n"
    with pytest.raises(ValueError, match="crowdsec.alerts read private things without asking"):
        load(tmp_path, web + "brokers: {crowdsec: {allow: [alerts]}}")
    # The updates reads aren't private: free next to web access.
    assert load(tmp_path, web + "brokers: {updates: {allow: [updates, findings]}}").approvals


def test_the_agents_grant_names_agents_that_can_be_started(tmp_path):
    with pytest.raises(ValueError, match="list the agents it may start"):
        load(tmp_path, SESSION + "brokers: {agents: {allow: [agents]}}")
    root = tmp_path / "agents"
    for name, text in {
        "ops": SESSION + "brokers: {agents: {allow: [agents, start_agent], agents: [helper], "
                         "approve: [start_agent]}}",
        "helper": "tools: [Read]\n",
    }.items():
        (root / name).mkdir(parents=True)
        (root / name / "agent.yaml").write_text(text)
    with pytest.raises(config.ConfigError, match="helper has no triggers.manual"):
        config.load(root)
    (root / "helper" / "agent.yaml").write_text("tools: [Read]\ntriggers: {manual: true}\n")
    assert config.load(root).profiles["ops"].brokers.agents.agents == ("helper",)
    (root / "helper" / "agent.yaml").unlink()
    (root / "helper").rmdir()
    with pytest.raises(config.ConfigError, match="there's no agent helper"):
        config.load(root)


# ── updates ─────────────────────────────────────────────────────────────────

UPD = Profile(name="ops", sessions=True, brokers=Brokers(updates=ToolGrant(
    ("updates", "refresh", "builds", "security", "findings", "status", "update", "rebuild", "restart"),
    ("update", "rebuild", "restart"))))


class FakeDashboard:
    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, request: httpx.Request):
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401)
        path = request.url.path.removeprefix("/internal/brokers")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if path == "/updates":
            return httpx.Response(200, json={"lastUpdated": "2026-12-18T06:00:00Z", "trackerUnavailable": False,
                                             "services": [
                {"id": "immich", "image": "ghcr.io/immich-app/immich-server", "currentVersion": "v2.3.0",
                 "latestVersion": "v2.4.0", "releasedAt": "2026-12-10", "verdict": "Easy",
                 "changelogUrl": "https://github.com/immich-app/immich/releases"},
                {"id": "caddy", "image": "caddy-caddy", "currentVersion": "v2.11.9", "latestVersion": "v2.11.10",
                 "baseImage": True, "updateBlocked": "caddy runs caddy-caddy, built here"},
            ]})
        if path == "/services/caddy/update":
            return httpx.Response(200, json={"jobId": "pull-caddy-1"})
        if path == "/services/cve-scanner/rebuild":
            return httpx.Response(200, json={"jobId": "build-nocache-cve-scanner-1"})
        if path == "/services/beszel/restart":
            return httpx.Response(200, json={"jobId": "restart-beszel-1"})
        if path == "/services/busy/update":
            return httpx.Response(409, json={"detail": "busy: an action is already in flight"})
        return httpx.Response(404, json={"detail": "nope"})


def updates_tools(fake: FakeDashboard):
    d = updates.Dashboard("http://dash:8080", "tok", transport=httpx.MockTransport(fake))
    return {t.name: t for t in updates.tools(server.Tool, server.ToolError, connect=lambda: d)}


def test_updates_listing():
    t = updates_tools(FakeDashboard())
    text = t["updates"].run(UPD, {})
    assert "Tracker last checked: 2026-12-18T06:00:00Z" in text
    assert "immich\tghcr.io/immich-app/immich-server\tv2.3.0\tv2.4.0\trelease" in text
    assert "caddy\tcaddy-caddy\tv2.11.9\tv2.11.10\tbuilt here" in text and "Update can't apply this" in text


def test_update_and_rebuild_act_for_the_person_who_allowed_them():
    fake = FakeDashboard()
    t = updates_tools(fake)
    with pytest.raises(server.ToolError, match="only runs as an action"):
        t["update"].run(UPD, {"service": "caddy"})
    out = allowed(lambda: t["update"].run(UPD, {"service": "caddy"}))
    assert "Update of caddy started (job pull-caddy-1)" in out
    assert fake.calls[-1] == ("POST", "/services/caddy/update", {"by": "chris (dashboard)", "agent": "ops"})
    allowed(lambda: t["rebuild"].run(UPD, {"service": "cve-scanner", "fresh": True}))
    assert fake.calls[-1][2] == {"by": "chris (dashboard)", "agent": "ops", "noCache": True}
    with pytest.raises(server.ToolError, match="already in flight"):
        allowed(lambda: t["update"].run(UPD, {"service": "busy"}))
    with pytest.raises(server.ToolError, match="service:"):
        allowed(lambda: t["update"].run(UPD, {"service": "../caddy"}))
    assert t["update"].describe({"service": "caddy"}).endswith("(guarded: Caddy fronts every site)")
    assert "fresh base images" in t["rebuild"].describe({"service": "x", "fresh": True})


def test_restart_builds_and_creates_from_the_checkout():
    fake = FakeDashboard()
    t = updates_tools(fake)
    with pytest.raises(server.ToolError, match="only runs as an action"):
        t["restart"].run(UPD, {"service": "beszel"})
    out = allowed(lambda: t["restart"].run(UPD, {"service": "beszel"}))
    assert "Restart of beszel started (job restart-beszel-1)" in out
    assert fake.calls[-1] == ("POST", "/services/beszel/restart", {"by": "chris (dashboard)", "agent": "ops"})
    assert "create what doesn't exist yet" in t["restart"].describe({"service": "beszel"})
    assert t["restart"].describe({"service": "postgres"}).endswith("(guarded: the shared Postgres holds most "
                                                                  "services' data)")


def test_a_wrong_token_says_so():
    d = updates.Dashboard("http://dash:8080", "wrong", transport=httpx.MockTransport(FakeDashboard()))
    t = {x.name: x for x in updates.tools(server.Tool, server.ToolError, connect=lambda: d)}
    with pytest.raises(server.ToolError, match="refused the broker's token"):
        t["updates"].run(UPD, {})


def test_an_update_waits_for_a_person_and_runs_as_them():
    fake = FakeDashboard()
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=0.05)
    runs = Runs()
    runs.rows[RUN] = ("running", UPD.name)
    st = server.State(cfg=Config(profiles={UPD.name: UPD}, registry=REGISTRY), secret=SECRET, run_lookup=runs,
                      brokers={"updates": updates_tools(fake)}, budgets=policy.Budgets(), actions=acts)
    with TestClient(server.create_app(st)) as c:
        held = mcp_call_raw(c, "updates", "update", {"service": "caddy"}, agent_headers(UPD))
        assert held["isError"] and "still waiting" in held["content"][0]["text"]
        assert not [x for x in fake.calls if x[0] == "POST"]
        out = c.post("/actions/1/answer", json={"answer": "allow", "by": "Chris"}, headers=DISPATCHER).json()
    assert "Update of caddy started" in out["result"]
    assert fake.calls[-1][2] == {"by": "Chris (dashboard)", "agent": "ops"}


# ── crowdsec ────────────────────────────────────────────────────────────────

CS = Profile(name="ops", sessions=True, brokers=Brokers(crowdsec=ToolGrant(("alerts", "decisions", "unban"),
                                                                           ("unban",))))

ALERT = {
    "id": 7, "created_at": "2026-12-18T05:00:00Z", "scenario": "crowdsecurity/http-probing", "events_count": 12,
    "message": "Ip 203.0.113.9 performed 'crowdsecurity/http-probing' (12 events)",
    "source": {"scope": "Ip", "value": "203.0.113.9", "cn": "NL", "as_name": "Example Hosting"},
    "decisions": [{"id": 41, "type": "ban", "scope": "Ip", "value": "203.0.113.9", "origin": "crowdsec",
                   "scenario": "crowdsecurity/http-probing", "duration": "3h59m"}],
    "events": [{"meta": [{"key": "http_path", "value": "/.env"}, {"key": "http_user_agent", "value": "x"},
                         {"key": "cookie", "value": "session=abc"}]}],
}
CAPI = {"id": 8, "scenario": "update : +15000/-0 IPs", "source": {"scope": "crowdsecurity/community-blocklist"},
        "decisions": [{"id": 100 + i, "type": "ban", "scope": "Ip", "value": f"198.51.100.{i}", "origin": "CAPI",
                       "scenario": "crowdsecurity/ssh-bf", "duration": "160h"} for i in range(50)]}


class FakeLapi:
    def __init__(self):
        self.logins, self.calls, self.deleted = 0, [], []

    def __call__(self, request: httpx.Request):
        path = request.url.path
        if path == "/v1/watchers/login":
            body = json.loads(request.content)
            if (body["machine_id"], body["password"]) != ("claude-brokers", "pw"):
                return httpx.Response(403)
            self.logins += 1
            return httpx.Response(200, json={"code": 200, "token": "jwt", "expire": "2099-01-01T00:00:00Z"})
        if request.headers.get("authorization") != "Bearer jwt":
            return httpx.Response(401)
        params = dict(request.url.params)
        self.calls.append((request.method, path, params))
        if path == "/v1/alerts" and request.method == "GET":
            return httpx.Response(200, json=[ALERT] + ([CAPI] if params.get("include_capi") == "true" else []))
        if path == "/v1/decisions" and request.method == "DELETE":
            self.deleted.append(params["ip"])
            return httpx.Response(200, json={"nbDeleted": "1" if params["ip"] == "203.0.113.9" else "0"})
        return httpx.Response(404)


def crowdsec_tools(fake: FakeLapi):
    lapi = crowdsec.Lapi("http://crowdsec:8080", "claude-brokers", "pw", transport=httpx.MockTransport(fake))
    return {t.name: t for t in crowdsec.tools(server.Tool, server.ToolError, connect=lambda: lapi)}


def test_crowdsec_alerts_show_what_was_asked_for_and_not_cookies():
    fake = FakeLapi()
    t = crowdsec_tools(fake)
    out = json.loads(t["alerts"].run(CS, {"ip": "203.0.113.9", "hours": 48}))
    assert out[0]["source"] == "203.0.113.9 (NL, Example Hosting)"
    assert out[0]["sample_events"] == [{"http_path": "/.env", "http_user_agent": "x"}]
    assert fake.calls[-1][2] == {"since": "48h", "limit": "20", "include_capi": "false", "ip": "203.0.113.9"}
    t["alerts"].run(CS, {})
    assert fake.logins == 1  # the token is kept
    for bad in ({"ip": "203.0.113.0/24"}, {"hours": 0}, {"limit": 500}, {"scenario": "a b"}):
        with pytest.raises(server.ToolError):
            t["alerts"].run(CS, bad)


def test_crowdsec_decisions_on_one_ip_include_the_community_blocklist():
    fake = FakeLapi()
    t = crowdsec_tools(fake)
    one = t["decisions"].run(CS, {"ip": "198.51.100.3"})
    assert fake.calls[-1][2]["include_capi"] == "true"
    assert one.count("\n") == 1 and "198.51.100.3\tCAPI\tcrowdsecurity/ssh-bf" in one
    mine = t["decisions"].run(CS, {})
    assert fake.calls[-1][2]["include_capi"] == "false" and "203.0.113.9 (NL, Example Hosting)" in mine
    assert "No active decision on 192.0.2.1" in t["decisions"].run(CS, {"ip": "192.0.2.1"})


def test_crowdsec_unban():
    fake = FakeLapi()
    t = crowdsec_tools(fake)
    assert "Removed 1 decision(s) on 203.0.113.9" in t["unban"].run(CS, {"ip": "203.0.113.9"})
    assert "no decision on 192.0.2.1" in t["unban"].run(CS, {"ip": "192.0.2.1"})
    with pytest.raises(server.ToolError, match="one IPv4 or IPv6 address"):
        t["unban"].run(CS, {"ip": "0.0.0.0/0"})
    assert fake.deleted == ["203.0.113.9", "192.0.2.1"]
    assert t["unban"].describe({"ip": "203.0.113.9"}) == "Remove CrowdSec's bans on 203.0.113.9"


def test_crowdsec_without_a_login():
    lapi = crowdsec.Lapi("http://crowdsec:8080", "", "", transport=httpx.MockTransport(FakeLapi()))
    t = {x.name: x for x in crowdsec.tools(server.Tool, server.ToolError, connect=lambda: lapi)}
    with pytest.raises(server.ToolError, match="no CrowdSec machine login"):
        t["alerts"].run(CS, {})


# ── agents ──────────────────────────────────────────────────────────────────

OPS = Profile(name="ops", sessions=True, brokers=Brokers(agents=AgentsGrant(
    ("agents", "start_agent"), ("assistant",), ("start_agent",))))
HELPER = Profile(name="assistant", description="Makes changes in the repo.", manual=True, sessions=True,
                 models=("sonnet", "opus"))


class FakeDispatcher:
    def __init__(self):
        self.started = []

    def __call__(self, request: httpx.Request):
        if request.headers.get("x-brokers-key") != tokens.brokers_key(SECRET):
            return httpx.Response(401)
        self.started.append(json.loads(request.content))
        return httpx.Response(202, json={"id": "0123456789ab", "session": "ba9876543210"})


def agents_tools(fake: FakeDispatcher):
    d = agents.Dispatcher("http://claude-dispatcher:8080", SECRET, transport=httpx.MockTransport(fake))
    return {t.name: t for t in agents.tools(server.Tool, server.ToolError, connect=lambda: d,
                                            profiles=lambda: {"assistant": HELPER})}


def test_start_agent_runs_as_the_person_who_allowed_it():
    fake = FakeDispatcher()
    t = agents_tools(fake)
    assert "assistant\tMakes changes in the repo.\tsonnet, opus\tyes" in t["agents"].run(OPS, {})
    request = "Immich's ML container runs out of memory: raise its mem_limit in immich/compose.yaml. token=abc123def"
    with pytest.raises(server.ToolError, match="only runs as an action"):
        t["start_agent"].run(OPS, {"agent": "assistant", "request": request})
    out = allowed(lambda: t["start_agent"].run(OPS, {"agent": "assistant", "request": request}))
    assert "Started a run of assistant as chris (dashboard) (run 0123456789ab)" in out
    assert "/agents/runs/0123456789ab" in out
    [body] = fake.started
    assert body["agent"] == "assistant" and body["allowed_by"] == "chris (dashboard)"
    assert (body["by_agent"], body["by_run"]) == ("ops", "abcdefabcdef")
    assert "abc123def" not in body["request"]  # redacted, as the card showed it
    allowed(lambda: t["start_agent"].run(OPS, {"agent": "assistant", "request": request, "model": "openai/gpt-5"}))
    assert fake.started[-1]["model"] == "openai/gpt-5"
    for bad in ({"agent": "ops", "request": "x"}, {"agent": "assistant", "request": "  "},
                {"agent": "assistant", "request": "x" * 901}, {"agent": "assistant", "request": "x", "model": "A B"}):
        with pytest.raises(server.ToolError):
            allowed(lambda bad=bad: t["start_agent"].run(OPS, bad))
    assert "everything it says reaches assistant" in t["start_agent"].describe({"agent": "assistant"})


def test_the_dispatcher_starts_a_run_for_an_agent(monkeypatch):
    from test_dispatcher import make

    from dispatcher.main import create_app

    d, _, r = make(manual=True)
    ops = Profile(name="ops", brokers=Brokers(agents=AgentsGrant(("start_agent",), ("test",), ("start_agent",))))
    d.cfg.profiles["ops"] = ops
    key = {"x-brokers-key": tokens.brokers_key(SECRET)}
    body = {"agent": "test", "request": "Raise immich's mem_limit.", "allowed_by": "chris (dashboard)",
            "by_agent": "ops", "by_run": "abcdefabcdef"}
    with TestClient(create_app(d, "webhook", broker_secret=SECRET)) as client:
        assert client.post("/brokers/runs", json=body).status_code == 401
        assert client.post("/brokers/runs", json=body, headers={"x-brokers-key": "x"}).status_code == 401
        assert client.post("/brokers/runs", json={**body, "agent": "other"}, headers=key).status_code == 403
        assert client.post("/brokers/runs", json={**body, "by_agent": "test"}, headers=key).status_code == 403
        assert client.post("/brokers/runs", json={**body, "by_run": ""}, headers=key).status_code == 422
        resp = client.post("/brokers/runs", json=body, headers=key)
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["id"]
        for _ in range(100):
            if d.store.get(run_id).status in ("done", "failed"):
                break
            time.sleep(0.02)
    run = d.store.get(run_id)
    assert run.requested_by == "chris (dashboard)" and run.trigger == "dashboard"
    assert run.request.startswith("(Started by the ops agent, from its run abcdefabcdef, once chris (dashboard) "
                                  "allowed this request.)")
    assert "Raise immich's mem_limit." in r.prompts[0]


# ── repo ────────────────────────────────────────────────────────────────────


def test_request_update_asks_the_dispatcher_for_this_run():
    from dispatcher.brokers import proving, repo

    seen = []

    def fake(request: httpx.Request):
        if request.headers.get("x-brokers-key") != tokens.brokers_key(SECRET):
            return httpx.Response(401)
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "detail": "Update requested for the next turn."})

    d = agents.Dispatcher("http://claude-dispatcher:8080", SECRET, transport=httpx.MockTransport(fake))
    [tool] = repo.tools(server.Tool, server.ToolError, connect=lambda: d)
    me = Profile(name="assistant", sessions=True, brokers=Brokers(repo=ToolGrant(("request_update",))))
    token = proving.CURRENT_RUN.set("abcdefabcdef")
    try:
        assert tool.run(me, {}) == "Update requested for the next turn."
        with pytest.raises(server.ToolError, match="may not use the repo broker"):
            tool.run(Profile(name="other"), {})
    finally:
        proving.CURRENT_RUN.reset(token)
    assert seen == [("/brokers/repo-update", {"by_agent": "assistant", "by_run": "abcdefabcdef"})]


def test_the_dispatcher_marks_the_runs_conversation_for_an_update(tmp_path, monkeypatch):
    import asyncio

    from test_dispatcher import make

    from dispatcher import repos
    from dispatcher.jobs import JobResult
    from dispatcher.main import create_app
    from dispatcher.sessions import SessionFiles

    monkeypatch.setattr(repos, "fetch", lambda spec: repos.Snapshot("gizmo385/alpenglow", "a" * 40, b"T", 1))
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="gizmo385/alpenglow"),
                   brokers=Brokers(repo=ToolGrant(("request_update",))))
    d.sessions = SessionFiles(tmp_path / "sessions")
    run, _, _ = d.accept_manual("test", "hi", "chris")
    r.result = JobResult("Hi.", False, 1, 0.01, session_id="c1", state=b"WS")
    asyncio.run(d.handle_manual(run, "hi"))
    d.cfg.profiles["plain"] = Profile(name="plain", sessions=True)
    key = {"x-brokers-key": tokens.brokers_key(SECRET)}
    body = {"by_agent": "test", "by_run": run.id}
    with TestClient(create_app(d, "webhook", broker_secret=SECRET)) as client:
        assert client.post("/brokers/repo-update", json=body).status_code == 401
        assert client.post("/brokers/repo-update", json={**body, "by_agent": "plain"}, headers=key).status_code == 403
        assert client.post("/brokers/repo-update", json={**body, "by_run": "000000000000"}, headers=key).status_code == 404
        assert client.post("/brokers/repo-update", json={"by_agent": "test"}, headers=key).status_code == 422
        resp = client.post("/brokers/repo-update", json=body, headers=key)
        assert resp.status_code == 200 and resp.json()["detail"] == "Update requested for the next turn."
    sess = d.store.get_session(run.session_id)
    assert sess.refresh_mark and sess.refresh_by == "the test agent"
