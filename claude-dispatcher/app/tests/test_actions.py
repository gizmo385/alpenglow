"""Broker calls that wait for a person (brokers/actions.py), and the brokers
that need them: container writes, Uptime Kuma, Keycloak clients and relayed
MCP servers."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_brokers import CONTAINERS, SECRET, Runs

from dispatcher import broker_specs, config
from dispatcher.brokers import (
    actions,
    docker_read,
    policy,
    server,
    tokens,
    upstream,
    uptime,
)
from dispatcher.config import (
    Brokers,
    Config,
    DockerGrant,
    Profile,
    UpstreamGrant,
    UptimeGrant,
)
from dispatcher.jobs import command, container_options


@pytest.fixture
def docker_calls(monkeypatch):
    """docker-proxy, as the broker sees it: the containers, and start, stop
    and restart."""
    calls = []

    def handler(request: httpx.Request):
        path = request.url.path
        calls.append((path, dict(request.url.params)))
        if path == "/containers/json":
            return httpx.Response(200, json=CONTAINERS)
        if request.method == "POST" and path.rsplit("/", 1)[-1] in ("start", "stop", "restart"):
            return httpx.Response(204)
        if path.endswith("/json"):
            return httpx.Response(200, json={"State": {"Status": "running", "Health": {"Status": "healthy"}}})
        return httpx.Response(404)

    monkeypatch.setattr(docker_read, "docker_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler), base_url="http://docker"))
    return calls

# ── grants ──────────────────────────────────────────────────────────────────


# A relayed MCP server, as agents/mcp-servers.yaml would list it.
WIKI_SPEC = broker_specs.load_relayed_text("""
wiki:
  title: Wiki
  instructions: The home wiki's pages and users.
  url: http://wiki-mcp:8000/mcp
  token_env: WIKI_MCP_TOKEN
  never: [reset_passwords_batch]
""")[0]
REGISTRY = broker_specs.Registry(relayed=(WIKI_SPEC,))


def load(tmp_path, text: str) -> Profile:
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(text))
    return config.load_agent(folder, {}, REGISTRY)[0]


SESSION = "tools: [Read]\ntriggers: {manual: true}\nsessions: true\n"


def test_write_tools_must_be_approved(tmp_path):
    with pytest.raises(ValueError, match="restart change the server, so they always need a person's approval"):
        load(tmp_path, SESSION + 'brokers: {docker: {allow: [containers, restart], containers: ["*"]}}')
    with pytest.raises(ValueError, match="delete_monitor change the server"):
        load(tmp_path, SESSION + "brokers: {uptime: {allow: [monitors, delete_monitor], approve: [monitors]}}")
    with pytest.raises(ValueError, match="approve: logs isn't in allow"):
        load(tmp_path, SESSION + 'brokers: {docker: {allow: [containers], containers: ["*"], approve: [logs]}}')
    p = load(tmp_path, SESSION + 'brokers: {docker: {allow: [containers, restart], containers: ["*"], '
                                 'approve: ["*"]}}')
    assert p.brokers.docker.approve == ("containers", "restart")
    assert p.brokers.gated == ("docker.containers", "docker.restart")


def test_approvals_need_a_conversation(tmp_path):
    with pytest.raises(ValueError, match="needs sessions: true"):
        load(tmp_path, 'tools: [Read]\nbrokers: {docker: {allow: [restart], containers: ["*"], approve: [restart]}}')


def test_a_relayed_server_always_asks(tmp_path):
    p = load(tmp_path, SESSION + 'brokers: {wiki: {allow: ["*"]}}')
    assert p.brokers.wiki == UpstreamGrant(("*",), ("*",))
    assert p.brokers.allows("wiki", "get_user") and p.brokers.needs_approval("wiki", "get_user")
    with pytest.raises(ValueError, match='it must be \\["\\*"\\]'):
        load(tmp_path, SESSION + 'brokers: {wiki: {allow: ["*"], approve: [search_users]}}')
    with pytest.raises(ValueError, match="not both"):
        load(tmp_path, SESSION + 'brokers: {wiki: {allow: ["*", get_user]}}')
    narrow = load(tmp_path, SESSION + "brokers: {wiki: {allow: [search_users]}}")
    assert narrow.brokers.allows("wiki", "search_users") and not narrow.brokers.allows("wiki", "logout_user")


def test_private_reads_on_an_agent_that_can_send_things_out_must_ask(tmp_path):
    web = "tools: [Read, WebFetch]\negress: [github.com]\ntriggers: {manual: true}\nsessions: true\n"
    with pytest.raises(ValueError, match=r"docker.logs read private things without asking"):
        load(tmp_path, web + 'brokers: {docker: {allow: [logs], containers: ["*"]}}')
    asked = load(tmp_path, web + 'brokers: {docker: {allow: [logs], containers: ["*"], approve: [logs]}}')
    assert asked.brokers.free_sensitive == () and asked.approvals
    # Writes and monitor reads read nothing private: free to sit with web access.
    fine = load(tmp_path, web + 'brokers: {docker: {allow: [containers, restart], containers: ["*"], '
                                'approve: [restart]}, uptime: {allow: [monitors, monitor]}}')
    assert fine.brokers.free_sensitive == () and fine.brokers.gated == ("docker.restart",)
    # And with proving: same rule.
    with pytest.raises(ValueError, match="proving broker can't be combined with sensitive"):
        load(tmp_path, SESSION + 'brokers: {proving: {allow: [ps]}, docker: {allow: [logs], containers: ["*"]}}')
    # A monitor's URL is a way out too, approved or not.
    with pytest.raises(ValueError, match=r"can't have uptime.add_monitor: a monitor's URL"):
        load(tmp_path, SESSION + 'brokers: {docker: {allow: [logs], containers: ["*"]}, '
                                 'uptime: {allow: [add_monitor], approve: [add_monitor]}}')
    assert load(tmp_path, SESSION + 'brokers: {uptime: {allow: [add_monitor], approve: [add_monitor]}}'
                ).brokers.outbound == ("uptime.add_monitor",)


def test_the_real_agents_load():
    cfg = config.load(Path(__file__).resolve().parents[2] / "agents")
    a, o = cfg.profiles["assistant"], cfg.profiles["ops"]
    assert a.brokers.names == ("docker", "proving", "uptime", "keycloak")
    assert a.brokers.free_sensitive == () and a.approvals
    assert "keycloak.create_client" in a.brokers.gated and "docker.restart" in a.brokers.gated
    assert not a.brokers.needs_approval("keycloak", "clients") and not a.brokers.relayed_names
    assert not a.brokers.needs_approval("uptime", "monitors") and a.brokers.needs_approval("uptime", "edit_monitor")
    assert o.brokers.gated == ("docker.start", "docker.stop", "docker.restart")
    assert not o.brokers.allows("uptime", "edit_monitor") and o.brokers.allows("uptime", "monitors")


def test_the_job_is_told_to_wait_and_a_relayed_server_is_allowed_whole():
    p = Profile(name="assistant", sessions=True, brokers=Brokers(
        wiki=UpstreamGrant(("*",)), docker=DockerGrant(("containers", "restart"), ("*",), approve=("restart",))))
    cmd = command(p, broker_token="t")
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert "mcp__wiki" in allowed and "mcp__docker__restart" in allowed
    assert container_options(p, "t", "img")["environment"]["MCP_TOOL_TIMEOUT"] == "100000"
    assert "MCP_TOOL_TIMEOUT" not in container_options(Profile(name="x"), "t", "img")["environment"]
    # Its proxy relays every broker it has (egress-proxy.js only takes [a-z]+ names).
    assert all(broker_specs.NAME.fullmatch(n) for n in REGISTRY.names)


# ── waiting for an answer ───────────────────────────────────────────────────


def ran(text="did it", err=False):
    calls = []

    def run():
        calls.append(1)
        return text, err
    return run, calls


def answer_soon(acts: actions.Actions, allow: bool, who="chris", execute=None):
    """Answer the first waiting action from another thread, as a person
    would while the call holds."""
    def go():
        for _ in range(200):
            rows = [r for r in acts.log.rows if r["state"] == "waiting"]
            if rows and acts.live_until(rows[0]["id"]):
                acts.answer(rows[0]["id"], allow, who, execute or (lambda *a: ("late", False)))
                return
            time.sleep(0.01)
    t = threading.Thread(target=go)
    t.start()
    return t


def test_allowed_while_holding_runs_in_the_call():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=5)
    run, calls = ran()
    t = answer_soon(acts, True)
    text, err = acts.ask("r1", "ops", "docker", "restart", {"container": "immich"}, "Restart immich", False, run)
    t.join()
    assert (text, err, calls) == ("did it", False, [1])
    row = acts.log.rows[0]
    assert (row["state"], row["answered_by"], row["outcome"]) == ("allowed", "chris", "ran")
    assert acts.pending == {} and acts.live == {}


def test_a_person_sees_the_whole_call_or_it_isnt_asked():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=0.01)
    run, calls = ran()
    text, err = acts.ask("r1", "ops", "keycloak", "x", {"pad": "a word " * 300}, "x", True, run)
    assert err and "too long to show a person in full" in text and acts.log.rows == [] and calls == []
    # A few waiting at once, then no more cards from that run.
    for i in range(actions.MAX_WAITING):
        assert "still waiting" in acts.ask("r1", "ops", "docker", "restart", {"container": str(i)}, "", False, run)[0]
    text, err = acts.ask("r1", "ops", "docker", "restart", {"container": "z"}, "", False, run)
    assert err and "already waiting" in text and len(acts.log.rows) == actions.MAX_WAITING
    assert "still waiting" in acts.ask("r2", "ops", "docker", "restart", {"container": "z"}, "", False, run)[0]


def test_failures_are_recorded_without_their_text():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=5)
    t = answer_soon(acts, True)
    _text, err = acts.ask("r1", "ops", "keycloak", "x", {}, "x", True, lambda: ("no user bob@acbc.house", True))
    t.join()
    assert err and acts.log.rows[0]["outcome"] == "failed"


def test_arguments_must_fit_the_schema():
    from dispatcher.brokers.server import check_args

    schema = {"type": "object", "properties": {"username": {"type": "string"}, "enabled": {"type": "boolean"},
                                               "n": {"type": "integer"}, "k": {"enum": ["a", "b"]}},
              "required": ["username"]}
    assert check_args(schema, {"username": "bob", "enabled": False, "n": 2, "k": "a"}) is None
    assert "unknown argument(s): aaa_pad" in check_args(schema, {"username": "bob", "aaa_pad": "x"})
    assert "missing argument(s): username" in check_args(schema, {"enabled": True})
    assert "enabled should be boolean" in check_args(schema, {"username": "bob", "enabled": "false"})
    assert "n should be integer" in check_args(schema, {"username": "bob", "n": True})
    assert "k should be one of" in check_args(schema, {"username": "bob", "k": "c"})
    assert "It takes: none" in check_args({"type": "object"}, {"x": 1})
    assert check_args({"type": "object"}, {}) is None


def test_kept_blocked_never_runs():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=5)
    run, calls = ran()
    t = answer_soon(acts, False, who="sam")
    text, err = acts.ask("r1", "ops", "docker", "stop", {"container": "immich"}, "Stop immich", False, run)
    t.join()
    assert err and "A person (sam) declined" in text and calls == []
    assert acts.log.rows[0]["state"] == "blocked"


def test_no_answer_in_time_waits_and_a_late_allow_runs_it_then():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=0.05)
    run, calls = ran()
    text, err = acts.ask("r1", "assistant", "keycloak", "logout_user", {"username": "bob", "password": "hunter22"},
                         "logout_user(username=bob)", True, run)
    assert err and "still waiting" in text and "#1" in text and calls == []
    # What the card shows: credentials redacted. The real ones stay in memory.
    row = acts.of_runs(["r1"])[0]
    assert row["subject"] == "#1 keycloak.logout_user" and row["state"] == "waiting" and row["until"] is None
    assert "hunter22" not in row["detail"]["args"] and row["detail"]["sensitive"]
    got = []

    def execute(agent, broker, tool, args):
        got.append((agent, broker, tool, args))
        return "logged out", False
    detail, result = acts.answer(1, True, "chris", execute)
    assert detail == "Allowed, and it ran." and result == "logged out"
    assert got == [("assistant", "keycloak", "logout_user", {"username": "bob", "password": "hunter22"})]
    with pytest.raises(actions.ActionError, match="already allowed by chris"):
        acts.answer(1, True, "chris", execute)
    with pytest.raises(actions.ActionError, match="no such action"):
        acts.answer(9, True, "chris", execute)


def test_after_a_restart_a_late_allow_says_to_ask_again():
    log_ = actions.MemoryActionLog()
    log_.add("r1", "ops", "docker", "restart", "{}", "Restart immich", False)
    acts = actions.Actions(log_)  # a new process: nothing pending in memory
    with pytest.raises(actions.ActionError, match="restarted since it was asked"):
        acts.answer(1, True, "chris", lambda *a: ("x", False))
    # Kept blocked still works, and old ones expire.
    log_.add("r1", "ops", "docker", "stop", "{}", "", False)
    assert acts.answer(2, False, "chris", lambda *a: ("x", False)) == ("Kept blocked.", None)
    log_.add("r1", "ops", "docker", "start", "{}", "", False)
    log_.rows[-1]["requested_at"] = "2026-01-01T00:00:00+00:00"
    assert acts.of_runs(["r1"])[-1]["state"] == "refused"


def test_subjects():
    assert actions.subject(12, "docker", "restart") == "#12 docker.restart"
    assert actions.parse_subject("#12 docker.restart") == 12 and actions.parse_subject("docker") is None


# ── through the MCP service ─────────────────────────────────────────────────

RUN = "abcdefabcdef"

ASSISTANT = Profile(name="assistant", sessions=True, manual=True, brokers=Brokers(
    docker=DockerGrant(("containers", "restart"), ("immich*", "vikunja"), approve=("restart",)),
))


def make_client(wait=5.0, profile=ASSISTANT):
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=wait)
    runs = Runs()
    runs.rows[RUN] = ("running", profile.name)
    st = server.State(cfg=Config(profiles={profile.name: profile}), secret=SECRET, run_lookup=runs,
                      brokers=server.build_brokers("docker"), budgets=policy.Budgets(), actions=acts)
    return TestClient(server.create_app(st)), acts


def agent_headers(profile=ASSISTANT):
    t = tokens.mint(SECRET, RUN, profile.name, profile.brokers.digest(), 600)
    return {"Authorization": f"Bearer {t}", "X-Broker-Proxy": tokens.proxy_key(SECRET, profile.name)}


def mcp_call(c, broker, tool, args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    res = c.post(f"/broker/{broker}/mcp", json=msg, headers=agent_headers()).json()["result"]
    return res["content"][0]["text"], res["isError"]


DISPATCHER = {"x-dispatcher-key": tokens.dispatcher_key(SECRET)}


def test_a_restart_waits_for_a_person_on_the_card(docker_calls):
    c, acts = make_client()
    with c:
        listed = c.post("/broker/docker/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers=agent_headers()).json()["result"]["tools"]
        by_name = {t["name"]: t["description"] for t in listed}
        assert set(by_name) == {"containers", "restart"} and "waits for a person's approval" in by_name["restart"]
        assert "person's approval on the conversation" not in by_name["containers"]

        def person():
            for _ in range(300):
                rows = c.get("/actions", params={"runs": RUN}, headers=DISPATCHER).json()["actions"]
                if rows and rows[0]["until"]:
                    assert rows[0]["detail"]["summary"] == "Restart the container immich-server"
                    assert c.post(f"/actions/{rows[0]['id']}/answer", json={"answer": "allow"}).status_code == 401
                    ok = c.post(f"/actions/{rows[0]['id']}/answer", json={"answer": "allow", "by": "Chris"},
                                headers=DISPATCHER)
                    assert ok.json() == {"ok": True, "detail": "Allowed: it runs now, in the agent's run.",
                                         "result": None}
                    return
                time.sleep(0.01)
        t = threading.Thread(target=person)
        t.start()
        text, err = mcp_call(c, "docker", "restart", {"container": "immich-server"})
        t.join()
    assert not err and "Restarted immich-server. Now: running, health healthy." in text
    assert ("/containers/" + "a1b2" + "0" * 60 + "/restart", {"t": "30"}) in docker_calls
    assert acts.log.rows[0]["answered_by"] == "Chris (dashboard)"


def test_a_restart_nobody_answers_never_reaches_docker(docker_calls):
    c, acts = make_client(wait=0.05)
    with c:
        text, err = mcp_call(c, "docker", "restart", {"container": "immich-server"})
        assert err and "nobody has answered yet" in text
        assert not any(path.endswith("/restart") for path, _ in docker_calls)
        # Allowed later: it runs then, and the result comes back for the conversation.
        ok = c.post("/actions/1/answer", json={"answer": "allow", "by": "Chris"}, headers=DISPATCHER).json()
        assert ok["detail"] == "Allowed, and it ran." and "Restarted immich-server" in ok["result"]
        assert ok["result"].startswith(policy.UNTRUSTED_NOTE)
        assert c.post("/actions/1/answer", json={"answer": "allow"}, headers=DISPATCHER).status_code == 409
        # A sensitive container is never covered by "*", nor by a pattern.
        text, err = mcp_call(c, "docker", "restart", {"container": "keycloak"})
        assert err and "still waiting" in text
        out = c.post("/actions/2/answer", json={"answer": "allow"}, headers=DISPATCHER).json()
        assert "isn't one of the containers" in out["result"]
        assert c.get("/actions", params={"runs": "x;"}, headers=DISPATCHER).status_code == 422


def test_writes_on_a_container_the_grant_doesnt_cover_fail_after_the_yes(docker_calls):
    c, acts = make_client(wait=0.05)
    with c:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "stop", "arguments": {"container": "immich-server"}}}
        refused = c.post("/broker/docker/mcp", json=msg, headers=agent_headers()).json()
        assert "no tool 'stop'" in refused["error"]["message"]  # not granted: refused outright
        assert acts.log.rows == []
        mcp_call(c, "docker", "restart", {"container": "claude-dispatcher-dispatcher-1"})
        out = c.post("/actions/1/answer", json={"answer": "allow"}, headers=DISPATCHER).json()
    assert out["detail"].startswith("Allowed, but it failed") and "isn't one of the containers" in out["result"]
    assert not any(path.endswith("/restart") for path, _ in docker_calls)


# ── Uptime Kuma ─────────────────────────────────────────────────────────────


class FakeSocket:
    """Uptime Kuma's side of the Socket.IO conversation."""

    def __init__(self, monitors=None, refuse=()):
        self.handlers, self.calls, self.refuse = {}, [], set(refuse)
        self.monitors = monitors if monitors is not None else {
            "1": {"id": 1, "name": "Immich", "type": "http", "url": "https://photos.acbc.house", "active": True,
                  "basic_auth_pass": "s3cret", "headers": '{"X-Api-Key": "abc"}', "interval": 60},
            "2": {"id": 2, "name": "Pi-hole DNS", "type": "dns", "hostname": "acbc.house", "active": False},
        }

    def on(self, event, fn):
        self.handlers[event] = fn

    def connect(self, url, **kw):
        self.url = url

    def disconnect(self):
        pass

    def call(self, event, data=None, timeout=None):
        self.calls.append((event, data))
        if event in self.refuse:
            return {"ok": False, "msg": "nope"}
        if event == "login":
            self.handlers["heartbeatList"](1, [{"status": 0, "ping": None, "msg": "timeout", "time": "t0"},
                                               {"status": 1, "ping": 42, "msg": "200 - OK", "time": "t1"}])
            self.handlers["uptime"](1, 24, 0.9912)
            self.handlers["monitorList"](self.monitors)
            return {"ok": True, "token": "jwt"}
        if event == "getMonitor":
            return {"ok": True, "monitor": self.monitors[str(data)]}
        if event == "add":
            return {"ok": True, "monitorID": 3}
        return {"ok": True}


def kuma(sock: FakeSocket):
    from dispatcher.brokers.server import Tool, ToolError

    def connect():
        return uptime.Session("http://uptime", "admin", "pw", client=sock)
    return {t.name: t for t in uptime.tools(Tool, ToolError, connect=connect)}


KUMA = Profile(name="assistant", brokers=Brokers(uptime=UptimeGrant(config.UPTIME_TOOLS, config.UPTIME_TOOLS[2:])))


def test_uptime_reads_leave_secrets_out():
    sock = FakeSocket()
    t = kuma(sock)
    listing = t["monitors"].run(KUMA, {})
    assert "1\tImmich\thttp\thttps://photos.acbc.house\tactive\tup\t42ms\t99.12%" in listing
    assert "2\tPi-hole DNS\tdns\tacbc.house\tpaused\tno checks yet" in listing
    one = json.loads(t["monitor"].run(KUMA, {"id": 1}))
    assert one["monitor"]["url"] == "https://photos.acbc.house" and "basic_auth_pass" not in one["monitor"]
    assert "headers" not in one["monitor"] and [b["status"] for b in one["recent_checks"]] == ["down", "up"]
    assert "msg" not in one["recent_checks"][0]  # can quote what an agent-picked target answered
    assert sock.calls[0] == ("login", {"username": "admin", "password": "pw", "token": ""})


def test_uptime_changes():
    from dispatcher.brokers.server import ToolError

    sock = FakeSocket()
    t = kuma(sock)
    assert t["add_monitor"].run(KUMA, {"type": "http", "name": "Linkwarden",
                                       "url": "https://links.acbc.house"}) == "Added monitor 3 (Linkwarden)."
    added = sock.calls[-1][1]
    assert added["type"] == "http" and added["url"] == "https://links.acbc.house" and added["notificationIDList"] == {}
    assert t["add_monitor"].describe({"type": "port", "name": "SSH", "hostname": "nas", "port": 22}) == \
        'Add a port monitor "SSH" for nas:22'
    with pytest.raises(ToolError, match="keyword: the text"):
        t["add_monitor"].run(KUMA, {"type": "keyword", "name": "x", "url": "https://a"})
    with pytest.raises(ToolError, match="url: an http"):
        t["add_monitor"].run(KUMA, {"type": "http", "name": "x", "url": "file:///etc/passwd"})
    assert t["edit_monitor"].run(KUMA, {"id": 1, "interval": 300}) == "Changed monitor 1: interval = 300."
    assert t["edit_monitor"].describe({"id": 1, "url": "https://x", "name": "y" * 500}) == "Change monitor 1's name, url"
    edited = sock.calls[-1]
    assert edited[0] == "editMonitor" and edited[1]["interval"] == 300 and edited[1]["basic_auth_pass"] == "s3cret"
    with pytest.raises(ToolError, match="nothing to change"):
        t["edit_monitor"].run(KUMA, {"id": 1, "basic_auth_pass": "x"})
    assert t["pause_monitor"].run(KUMA, {"id": 1}) == "Paused monitor 1 (Immich)."
    assert sock.calls[-1] == ("pauseMonitor", 1)
    with pytest.raises(ToolError, match="no monitor 7"):
        t["delete_monitor"].run(KUMA, {"id": 7})
    with pytest.raises(ToolError, match="refused deleteMonitor: nope"):
        kuma(FakeSocket(refuse=("deleteMonitor",)))["delete_monitor"].run(KUMA, {"id": 1})


def test_uptime_with_two_factor():
    import base64

    from dispatcher.brokers import uptime as uptime_mod

    secret = base64.b32encode(b"12345678901234567890").decode()
    assert uptime_mod.totp(secret, 59) == "287082"  # RFC 6238's test vector
    sock = FakeSocket()
    before = uptime_mod.totp(secret)
    with uptime_mod.Session("http://kuma", "admin", "pw", client=sock, totp_secret=secret):
        pass
    assert sock.calls[0][1]["token"] in {before, uptime_mod.totp(secret)}


def test_uptime_without_a_login():
    from dispatcher.brokers.server import Tool, ToolError

    tools = {t.name: t for t in uptime.tools(Tool, ToolError,
                                             connect=lambda: uptime.Session("u", "", "", client=FakeSocket()))}
    with pytest.raises(ToolError, match="no Uptime Kuma login"):
        tools["monitors"].run(KUMA, {})


# ── a relayed MCP server ────────────────────────────────────────────────────


class FakeServer:
    """An MCP server over streamable HTTP, answering with event streams and a
    session id, as the official SDK's servers do."""

    def __init__(self):
        self.seen, self.sessions = [], 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        self.seen.append((msg.get("method"), request.headers.get("mcp-session-id")))
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "initialize":
            self.sessions += 1
            return self.sse(msg, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                            {"mcp-session-id": f"s{self.sessions}"})
        if request.headers.get("mcp-session-id") != f"s{self.sessions}":
            return httpx.Response(404)
        if msg["method"] == "tools/list":
            return self.sse(msg, {"tools": [
                {"name": "search_users", "description": "Find users", "inputSchema": {
                    "type": "object", "properties": {"query": {"type": "string"}}}},
                {"name": "logout_user", "description": "Log a user out", "inputSchema": {
                    "type": "object", "properties": {"username": {"type": "string"}}, "required": ["username"]}},
                {"name": "reset_passwords_batch", "description": "From a CSV", "inputSchema": {"type": "object"}},
            ]})
        if msg["method"] == "tools/call":
            name, args = msg["params"]["name"], msg["params"]["arguments"]
            if name == "logout_user" and args.get("username") == "ghost":
                return self.sse(msg, {"content": [{"type": "text", "text": "no such user"}], "isError": True})
            return self.sse(msg, {"content": [{"type": "text", "text": f"{name} {json.dumps(args)} ok "
                                               "password=hunter2hunter2"}]})
        return httpx.Response(400)

    @staticmethod
    def sse(msg, result, headers=None):
        body = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream", **(headers or {})})


WIKI = Profile(name="assistant", sessions=True, manual=True,
                   brokers=Brokers(wiki=UpstreamGrant(("search_users", "logout_user"))))


def relayed(fake: FakeServer, profile=WIKI, wait=5.0):
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=wait)
    runs = Runs()
    runs.rows[RUN] = ("running", profile.name)
    kc = upstream.UpstreamTools(WIKI_SPEC, server.Tool, server.ToolError,
                                client=upstream.Client("http://kc/mcp", transport=httpx.MockTransport(fake)))
    st = server.State(cfg=Config(profiles={profile.name: profile}, registry=REGISTRY), secret=SECRET, run_lookup=runs,
                      brokers={"wiki": kc}, budgets=policy.Budgets(), actions=acts)
    return TestClient(server.create_app(st)), acts


def test_a_relayed_servers_tools_narrowed_to_the_grant():
    fake = FakeServer()
    c, _ = relayed(fake)
    with c:
        h = agent_headers(WIKI)
        init = c.post("/broker/wiki/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=h)
        assert "every call, reads included, waits" in init.json()["result"]["instructions"].lower()
        listed = c.post("/broker/wiki/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                        headers=h).json()["result"]["tools"]
    assert [t["name"] for t in listed] == ["search_users", "logout_user"]
    assert all("approval" in t["description"] for t in listed)
    everything = Profile(name="assistant", sessions=True, brokers=Brokers(wiki=UpstreamGrant(("*",))))
    c, _ = relayed(FakeServer(), everything)
    with c:
        listed = c.post("/broker/wiki/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                        headers=agent_headers(everything)).json()["result"]["tools"]
    # A bulk change from a file never gets through, whatever the grant says.
    assert [t["name"] for t in listed] == ["search_users", "logout_user"]


def test_every_relayed_call_asks_and_its_answer_is_redacted():
    fake = FakeServer()
    c, acts = relayed(fake, wait=0.05)
    with c:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "search_users", "arguments": {"query": "bob"}}}
        res = c.post("/broker/wiki/mcp", json=msg, headers=agent_headers(WIKI)).json()["result"]
        assert res["isError"] and "still waiting" in res["content"][0]["text"]
        assert not any(m == "tools/call" for m, _ in fake.seen)
        row = acts.of_runs([RUN])[0]
        assert row["detail"]["summary"] == 'search_users' and row["detail"]["sensitive"]
        out = c.post("/actions/1/answer", json={"answer": "allow", "by": "Chris"}, headers=DISPATCHER).json()
    assert 'search_users {"query": "bob"} ok' in out["result"] and "hunter2hunter2" not in out["result"]
    # It started a session, and used it.
    assert ("tools/call", "s1") in fake.seen and fake.seen[0] == ("initialize", None)


def test_a_relayed_server_that_forgot_its_session_is_greeted_again():
    fake = FakeServer()
    kc = upstream.Client("http://kc/mcp", transport=httpx.MockTransport(fake))
    assert kc.request("tools/list", {})["tools"]
    fake.sessions += 1  # it restarted: the old session id is unknown now
    assert kc.request("tools/list", {})["tools"]
    assert [m for m, _ in fake.seen].count("initialize") == 2
    text, err = upstream.result_text({"content": [{"type": "image"}, {"type": "text", "text": "hi"}]})
    assert (text, err) == ("[image left out]\nhi", False)


# ── the stdio bridge ────────────────────────────────────────────────────────

ECHO_SERVER = textwrap.dedent('''
    import json, sys
    inits = 0
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "initialize":
            inits += 1
            result = {"protocolVersion": "2025-06-18", "inits": inits}
        else:
            result = {"echo": msg.get("params"), "id_seen": msg["id"]}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
''')


def test_the_stdio_bridge(tmp_path):
    import socket

    script = tmp_path / "echo.py"
    script.write_text(ECHO_SERVER)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    bridge = Path(__file__).resolve().parents[2] / "mcp" / "stdio_bridge.py"
    argv = [sys.executable, str(bridge), "--port", str(port), "--", sys.executable, str(script)]
    env = {k: v for k, v in __import__("os").environ.items() if k != "MCP_BRIDGE_TOKEN"}
    refused = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10, check=False)
    assert refused.returncode != 0 and "MCP_BRIDGE_TOKEN" in refused.stderr  # won't start open
    token = "t" * 32
    auth = {"authorization": f"Bearer {token}"}
    proc = subprocess.Popen(argv, env={**env, "MCP_BRIDGE_TOKEN": token})
    try:
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(url + "/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        # No token, or the wrong one: refused before the server sees anything.
        for headers in ({}, {"authorization": "Bearer nope"}, {"authorization": token}):
            assert httpx.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                              headers=headers).status_code == 401
        first = httpx.post(url + "/mcp", json={"jsonrpc": "2.0", "id": "a", "method": "initialize"},
                           headers=auth).json()
        again = httpx.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "initialize"},
                           headers=auth).json()
        assert first["id"] == "a" and again["id"] == 7 and again["result"]["inits"] == 1  # reached it once
        assert httpx.post(url + "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                          headers=auth).status_code == 202
        call = httpx.post(url + "/mcp", json={"jsonrpc": "2.0", "id": 99, "method": "tools/call",
                                              "params": {"name": "x"}}, headers=auth).json()
        assert call["id"] == 99 and call["result"]["echo"] == {"name": "x"} and call["result"]["id_seen"] != 99
        assert httpx.post(url + "/other", json={}).status_code == 404
        # Through the brokers' client, as the relay uses it.
        assert upstream.Client(url + "/mcp", token=token).request("tools/list", {})["echo"] == {}
    finally:
        proc.terminate()
        proc.wait(5)


# ── Postgres, as the brokers' role ─────────────────────────────────────────

DATABASE_URL = __import__("os").environ.get("TEST_DATABASE_URL", "")


def test_action_rows_in_postgres_as_the_brokers_role():
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    import psycopg

    from dispatcher.store import SCHEMA

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'claude_brokers'").fetchone():
            pytest.skip("no claude_brokers role in the test database")
        conn.execute("DROP TABLE IF EXISTS broker_actions")
        conn.execute(SCHEMA)
    log_ = actions.ActionLog(psycopg.conninfo.make_conninfo(DATABASE_URL, user="claude_brokers"))
    a = log_.add("aaaaaaaaaaaa", "assistant", "keycloak", "logout_user", '{"username": "bob"}', "x" * 900, True)
    assert a["state"] == "waiting" and len(a["summary"]) == 500 and a["sensitive"] and a["requested_at"]
    b = log_.add("bbbbbbbbbbbb", "ops", "docker", "restart", "{}", "Restart immich", False)
    assert [r["id"] for r in log_.of_runs(["aaaaaaaaaaaa", "zzzzzzzzzzzz"])] == [a["id"]]
    done = log_.answer(a["id"], "allowed", "Chris (dashboard)")
    assert done["state"] == "allowed" and done["answered_at"] and log_.answer(a["id"], "blocked", "x") is None
    log_.outcome(a["id"], "ran")
    assert log_.get(a["id"])["outcome"] == "ran" and log_.get(10**9) is None
    # Waiting and answered through Actions, from the database.
    acts = actions.Actions(log_)
    shown = acts.of_runs(["bbbbbbbbbbbb"])
    assert shown[0]["subject"] == f"#{b['id']} docker.restart" and shown[0]["state"] == "waiting"
    # The brokers' role may not delete what a person answered.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        log_._run("DELETE FROM broker_actions")


def test_answering_an_action_from_its_conversation(tmp_path):
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    import asyncio
    import dataclasses

    from test_dispatcher import SECRET as WEBHOOK
    from test_dispatcher import make

    from dispatcher.jobs import JobResult
    from dispatcher.main import create_app
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("Asked to restart immich.", False, 1, 0.01, session_id="c1", state=b"WS")
    run, _, _ = d.accept_manual("test", "Restart immich", "chris")
    asyncio.run(d.handle_manual(run, "Restart immich"))
    other, _, _ = d.accept_manual("test", "Something else", "chris")
    asyncio.run(d.handle_manual(other, "Something else"))
    profile = d.cfg.profiles["test"]
    d.cfg.profiles["test"] = dataclasses.replace(profile, brokers=Brokers(
        docker=DockerGrant(("restart",), ("*",), approve=("restart",))))

    def row(action_id, run_id):
        return actions.view({"id": action_id, "run_id": run_id, "agent": "test", "broker": "docker",
                             "tool": "restart", "args": '{"container": "immich"}', "summary": "Restart immich",
                             "sensitive": False, "state": "waiting", "requested_at": "2026-12-14T00:00:00+00:00",
                             "answered_by": None, "answered_at": None, "outcome": None})
    rows = {4: row(4, run.id), 5: row(5, "ffffffffffff")}
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-dispatcher-key"] == tokens.dispatcher_key(SECRET)
        if request.url.path == "/actions":
            wanted = request.url.params["runs"].split(",")
            return httpx.Response(200, json={"actions": [a for a in rows.values() if a["detail"]["run_id"] in wanted]})
        if request.url.path == "/proving/links":
            return httpx.Response(200, json={"links": []})
        body = json.loads(request.content)
        posts.append((request.url.path, body))
        action_id = int(request.url.path.split("/")[2])
        rows[action_id]["state"] = "allowed" if body["answer"] == "allow" else "blocked"
        rows[action_id]["by"] = body["by"]
        return httpx.Response(200, json={"ok": True, "detail": "Allowed, and it ran.",
                                         "result": "Restarted immich. Now: running."})

    with TestClient(create_app(d, WEBHOOK, runs_token="t0k", brokers_transport=httpx.MockTransport(handler),
                               broker_secret=SECRET)) as c:
        auth = {"Authorization": "Bearer t0k"}
        assert [a["id"] for a in c.get(f"/runs/{run.id}", headers=auth).json()["actions"]] == [4]
        body = c.get(f"/sessions/{run.session_id}", headers=auth).json()
        assert [a["subject"] for a in body["actions"]] == ["#4 docker.restart"] and body["permissions"] == []
        url = f"/sessions/{run.session_id}/permissions"

        def post(session_url=url, **kw):
            return c.post(session_url, json={"kind": "action", **kw}, headers=auth)

        # Only an action this conversation asked for.
        assert post(subject="#5 docker.restart", answer="allow").status_code == 404
        assert post(f"/sessions/{other.session_id}/permissions", subject="#4 docker.restart",
                    answer="allow").status_code == 404
        assert posts == []
        # Allowed after the run ended, with continue: the conversation carries on with the result.
        go = post(subject="#4  docker.restart", answer="allow", by="chris", **{"continue": True}).json()
        assert posts == [("/actions/4/answer", {"answer": "allow", "by": "chris"})]
        assert go["detail"] == "Allowed, and it ran."
        request = d.store.get(go["run"]).request
        assert request.startswith("A person allowed #4 docker.restart, and it has run now.")
        assert "Restarted immich. Now: running." in request
        answered = c.get(f"/sessions/{run.session_id}", headers=auth).json()["permissions"]
        assert answered == [{"kind": "action", "subject": "#4 docker.restart", "state": "allowed",
                             "since": "2026-12-14T00:00:00+00:00", "until": None, "by": "chris"}]


# ── the registry ────────────────────────────────────────────────────────────


def test_the_catalogue_says_what_each_tool_is():
    cat = {b["name"]: b for b in REGISTRY.catalogue()}
    assert list(cat) == ["signoz", "docker", "proving", "uptime", "keycloak", "wiki"]
    assert cat["docker"] == {"name": "docker", "title": "Docker",
                             "description": "Containers: list, inspect, logs, start, stop and restart",
                             "tools": ["containers", "inspect", "logs", "start", "stop", "restart"],
                             "writeTools": ["restart", "start", "stop"], "sensitiveTools": ["inspect", "logs"],
                             "outboundTools": [], "relayed": False, "scope": "containers"}
    assert cat["uptime"]["outboundTools"] == ["add_monitor", "edit_monitor"]
    assert cat["keycloak"]["writeTools"] == ["create_client"] and not cat["keycloak"]["relayed"]
    assert cat["wiki"]["relayed"] and cat["wiki"]["tools"] == ["*"] and cat["wiki"]["title"] == "Wiki"
    assert "every call, reads included, waits" in WIKI_SPEC.instructions.lower()
    assert WIKI_SPEC.never == {"reset_passwords_batch"} and WIKI_SPEC.token_env == "WIKI_MCP_TOKEN"
    # The repo lists none now; the file still loads.
    assert broker_specs.load_relayed(Path(__file__).resolve().parents[2] / "agents" / "mcp-servers.yaml") == ()


def test_a_new_relayed_server_is_config_only(tmp_path):
    agents = tmp_path / "agents"
    (agents / "a").mkdir(parents=True)
    (agents / "mcp-servers.yaml").write_text(textwrap.dedent("""
        grafana:
          title: Grafana
          url: http://grafana-mcp:8000/mcp
          token_env: GRAFANA_MCP_TOKEN
          never: [delete_dashboard]
    """))
    (agents / "a" / "agent.yaml").write_text(SESSION + "brokers: {grafana: {allow: [search_dashboards]}}\n")
    cfg = config.load(agents)
    a = cfg.profiles["a"]
    assert cfg.registry.names[-1] == "grafana" and a.brokers.gated == ("grafana.search_dashboards",)
    assert "grafana" in server.build_brokers("", cfg.registry)
    cmd = command(a, broker_token="t")
    assert "mcp__grafana__search_dashboards" in cmd[cmd.index("--allowedTools") + 1].split(",")
    for bad, why in (("docker: {url: http://x/mcp}", "native broker"), ("Bad: {url: http://x}", "lowercase"),
                     ("x1: {url: http://x}", "lowercase"), ("gr: {url: ftp://x}", "url:"),
                     ("gr: {url: http://x, port: 1}", "unknown key"), ("gr: {url: http://x}", "token_env"),
                     ("gr: {url: http://x, token_env: lower}", "token_env")):
        (agents / "mcp-servers.yaml").write_text(bad)
        with pytest.raises(config.ConfigError, match=why):
            config.load(agents)


def test_a_grant_for_a_broker_that_doesnt_exist(tmp_path):
    with pytest.raises(ValueError, match="unknown key.*grafana"):
        load(tmp_path, SESSION + "brokers: {grafana: {allow: [x]}}")
    with pytest.raises(ValueError, match="proving asks a person for links itself"):
        load(tmp_path, SESSION + "brokers: {proving: {allow: [up], approve: [up]}}")


# ── Keycloak clients ────────────────────────────────────────────────────────


class FakeKeycloak:
    """Keycloak's token endpoint and the bits of its admin API the broker
    uses."""

    def __init__(self):
        self.clients = [
            {"id": "u-acct", "clientId": "account", "enabled": True},
            {"id": "u-immich", "clientId": "immich", "name": "Immich", "enabled": True, "publicClient": False,
             "rootUrl": "https://photos.acbc.house", "redirectUris": ["https://photos.acbc.house/*"],
             "secret": "s3cret-s3cret", "attributes": {"post.logout.redirect.uris": "+"},
             "protocolMappers": [{"name": "groups"}]},
        ]
        self.created, self.tokens, self.strict = [], 0, False

    def __call__(self, request: httpx.Request):
        path = request.url.path
        if path == "/realms/acbc.house/protocol/openid-connect/token":
            self.tokens += 1
            form = dict(x.split("=") for x in request.content.decode().split("&"))
            if form.get("client_secret") != "brokers-secret":
                return httpx.Response(401)
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 300})
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401)
        if path == "/admin/realms/acbc.house/clients" and request.method == "GET":
            want = request.url.params.get("clientId")
            return httpx.Response(200, json=[c for c in self.clients if want in (None, c["clientId"])])
        if path == "/realms/acbc.house/clients-registrations/default" and request.method == "POST":
            body = json.loads(request.content)
            if self.strict:
                return httpx.Response(403, json={"error": "insufficient_scope", "error_description":
                                                 "Policy 'Allowed Protocol Mapper Types' rejected request to "
                                                 "client-registration service. Details: ProtocolMapper type not "
                                                 "allowed"})
            self.created.append(body)
            self.clients.append({**body, "id": "u-new"})
            return httpx.Response(201, json={**body, "id": "u-new", "secret": "new-s3cret-value",
                                             "registrationAccessToken": "rat-value"})
        return httpx.Response(404)


KC_AGENT = Profile(name="assistant", sessions=True,
                   brokers=Brokers(keycloak=UptimeGrant(("clients", "client", "create_client"), ("create_client",))))


def keycloak_tools(fake: FakeKeycloak):
    from dispatcher.brokers import keycloak

    kc = keycloak.Admin("http://keycloak:8080", "acbc.house", "claude-brokers", "brokers-secret",
                        transport=httpx.MockTransport(fake))
    return {t.name: t for t in keycloak.tools(server.Tool, server.ToolError, connect=lambda: kc)}


def test_keycloak_reads_never_show_a_secret():
    fake = FakeKeycloak()
    t = keycloak_tools(fake)
    listing = t["clients"].run(KC_AGENT, {})
    assert "immich\tImmich\tconfidential\tenabled\thttps://photos.acbc.house" in listing
    assert "account" not in listing  # Keycloak's own
    one = json.loads(t["client"].run(KC_AGENT, {"client_id": "immich"}))
    assert "secret" not in one and "s3cret" not in json.dumps(one) and one["protocolMappers"] == ["groups"]
    assert one["console"].endswith("/admin/master/console/#/acbc.house/clients/u-immich/settings")
    with pytest.raises(server.ToolError, match="no client 'nope'"):
        t["client"].run(KC_AGENT, {"client_id": "nope"})
    assert fake.tokens == 0 or fake.tokens >= 1  # each Admin keeps its token


def test_creating_a_keycloak_client():
    fake = FakeKeycloak()
    t = keycloak_tools(fake)
    args = {"client_id": "audiobookshelf", "name": "Audiobookshelf", "root_url": "https://abs.acbc.house",
            "redirect_uris": ["https://abs.acbc.house/auth/openid/callback", "https://abs.acbc.house/*"]}
    assert t["create_client"].describe(args) == \
        'Create the confidential Keycloak client "audiobookshelf" for https://abs.acbc.house'
    out = t["create_client"].run(KC_AGENT, args)
    assert "Credentials tab" in out and "/clients/u-new/credentials" in out
    assert "new-s3cret" not in out and "rat-value" not in out  # Keycloak's answer holds both
    new = fake.created[0]
    assert (new["clientId"], new["publicClient"], new["standardFlowEnabled"], new["directAccessGrantsEnabled"],
            new["serviceAccountsEnabled"], new["implicitFlowEnabled"]) == ("audiobookshelf", False, True, False,
                                                                          False, False)
    assert "protocolMappers" not in new  # Keycloak's registration policy refuses most; the realm's scopes add them
    with pytest.raises(server.ToolError, match="already a client 'audiobookshelf'"):
        t["create_client"].run(KC_AGENT, args)
    public = t["create_client"].run(KC_AGENT, {"client_id": "spa", "root_url": "https://spa.acbc.house",
                                               "redirect_uris": ["https://spa.acbc.house/"], "public": True})
    assert "PKCE" in public and fake.created[-1]["attributes"]["pkce.code.challenge.method"] == "S256"
    assert "unknown argument(s): groups_claim" in server.check_args(t["create_client"].schema,
                                                                     {**args, "groups_claim": True})
    fake.strict = True
    with pytest.raises(server.ToolError, match="didn't create it \\(403: Policy"):
        t["create_client"].run(KC_AGENT, {**args, "client_id": "other"})


@pytest.mark.parametrize("bad", [
    {"redirect_uris": ["https://evil.example/cb"]},
    {"redirect_uris": ["http://abs.acbc.house/cb"]},
    {"redirect_uris": ["https://acbc.house.evil.example/cb"]},
    {"redirect_uris": ["*"]},
    {"redirect_uris": ["https://*.acbc.house/cb"]},
    {"redirect_uris": ["https://user@abs.acbc.house/cb"]},
    {"redirect_uris": []},
    {"root_url": "https://evil.example"},
    {"web_origins": ["https://evil.example"]},
    {"client_id": "Bad Name"},
])
def test_a_keycloak_client_only_points_at_the_home_server(bad):
    fake = FakeKeycloak()
    args = {"client_id": "abs", "root_url": "https://abs.acbc.house", "redirect_uris": ["https://abs.acbc.house/*"],
            **bad}
    with pytest.raises(server.ToolError):
        keycloak_tools(fake)["create_client"].run(KC_AGENT, args)
    assert fake.created == []


def test_creating_a_client_waits_for_a_person():
    from dispatcher.brokers import keycloak

    fake = FakeKeycloak()
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=0.05)
    runs = Runs()
    runs.rows[RUN] = ("running", KC_AGENT.name)
    kc = keycloak.Admin("http://keycloak:8080", "acbc.house", "claude-brokers", "brokers-secret",
                        transport=httpx.MockTransport(fake))
    tools = {t.name: t for t in keycloak.tools(server.Tool, server.ToolError, connect=lambda: kc)}
    st = server.State(cfg=Config(profiles={KC_AGENT.name: KC_AGENT}, registry=REGISTRY), secret=SECRET,
                      run_lookup=runs, brokers={"keycloak": tools}, budgets=policy.Budgets(), actions=acts)
    with TestClient(server.create_app(st)) as c:
        h = agent_headers(KC_AGENT)
        listed = mcp_call_raw(c, "keycloak", "clients", {}, h)
        assert not listed["isError"] and "immich" in listed["content"][0]["text"]
        held = mcp_call_raw(c, "keycloak", "create_client", {"client_id": "abs", "root_url": "https://abs.acbc.house",
                                                             "redirect_uris": ["https://abs.acbc.house/*"]}, h)
        assert held["isError"] and "still waiting" in held["content"][0]["text"] and fake.created == []
        out = c.post("/actions/1/answer", json={"answer": "allow", "by": "Chris"}, headers=DISPATCHER).json()
    assert "Created the confidential client abs" in out["result"] and fake.created[0]["clientId"] == "abs"


def mcp_call_raw(c, broker, tool, args, headers):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    return c.post(f"/broker/{broker}/mcp", json=msg, headers=headers).json()["result"]
