"""Broker calls that wait for a person (brokers/actions.py), and the brokers
that need them: Uptime Kuma."""

from __future__ import annotations

import json
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_brokers import SECRET, Runs

from dispatcher import broker_specs, config
from dispatcher.brokers import (
    actions,
    policy,
    server,
    tokens,
    uptime,
)
from dispatcher.config import (
    Brokers,
    Config,
    Profile,
    UptimeGrant,
)
from dispatcher.jobs import command, container_options

# ── grants ──────────────────────────────────────────────────────────────────


REGISTRY = broker_specs.Registry()


def load(tmp_path, text: str) -> Profile:
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(text))
    return config.load_agent(folder, {}, REGISTRY)[0]


SESSION = "tools: [Read]\ntriggers: {manual: true}\nsessions: true\n"


def test_write_tools_must_be_approved(tmp_path):
    with pytest.raises(ValueError, match="pause_monitor change the server, so they always need a person's approval"):
        load(tmp_path, SESSION + "brokers: {uptime: {allow: [monitors, pause_monitor]}}")
    with pytest.raises(ValueError, match="delete_monitor change the server"):
        load(tmp_path, SESSION + "brokers: {uptime: {allow: [monitors, delete_monitor], approve: [monitors]}}")
    with pytest.raises(ValueError, match="approve: logs isn't in allow"):
        load(tmp_path, SESSION + 'brokers: {docker: {allow: [containers], containers: ["*"], approve: [logs]}}')
    p = load(tmp_path, SESSION + "brokers: {uptime: {allow: [monitors, pause_monitor], approve: ['*']}}")
    assert p.brokers.uptime.approve == ("monitors", "pause_monitor")
    assert p.brokers.gated == ("uptime.monitors", "uptime.pause_monitor")
    # A read can ask too.
    logs = load(tmp_path, SESSION + 'brokers: {docker: {allow: [containers, logs], containers: ["*"], '
                                    'approve: [logs]}}')
    assert logs.brokers.gated == ("docker.logs",)


def test_approvals_need_a_conversation(tmp_path):
    with pytest.raises(ValueError, match="needs sessions: true"):
        load(tmp_path, "tools: [Read]\nbrokers: {uptime: {allow: [pause_monitor], approve: [pause_monitor]}}")


def test_private_reads_on_an_agent_that_can_send_things_out_must_ask(tmp_path):
    web = "tools: [Read, WebFetch]\negress: [github.com]\ntriggers: {manual: true}\nsessions: true\n"
    with pytest.raises(ValueError, match=r"docker.logs read private things without asking"):
        load(tmp_path, web + 'brokers: {docker: {allow: [logs], containers: ["*"]}}')
    asked = load(tmp_path, web + 'brokers: {docker: {allow: [logs], containers: ["*"], approve: [logs]}}')
    assert asked.brokers.free_sensitive == () and asked.approvals
    # Writes and monitor reads read nothing private: free to sit with web access.
    fine = load(tmp_path, web + 'brokers: {docker: {allow: [containers], containers: ["*"]}, '
                                'uptime: {allow: [monitors, monitor, pause_monitor], approve: [pause_monitor]}}')
    assert fine.brokers.free_sensitive == () and fine.brokers.gated == ("uptime.pause_monitor",)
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
    assert a.brokers.names == ("proving", "uptime")
    assert a.brokers.free_sensitive == () and a.approvals
    assert a.brokers.gated == tuple(f"uptime.{t}" for t in config.UPTIME_TOOLS[2:])
    assert not a.brokers.needs_approval("uptime", "monitors") and a.brokers.needs_approval("uptime", "edit_monitor")
    assert o.brokers.gated == ()
    assert not o.brokers.allows("uptime", "edit_monitor") and o.brokers.allows("uptime", "monitors")


def test_the_job_is_told_to_wait():
    p = Profile(name="assistant", sessions=True, brokers=Brokers(
        uptime=UptimeGrant(("monitors", "pause_monitor"), ("pause_monitor",))))
    cmd = command(p, broker_token="t")
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert "mcp__uptime__pause_monitor" in allowed and "mcp__uptime__monitors" in allowed
    assert container_options(p, "t", "img")["environment"]["MCP_TOOL_TIMEOUT"] == "100000"
    assert "MCP_TOOL_TIMEOUT" not in container_options(Profile(name="x"), "t", "img")["environment"]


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
    text, err = acts.ask("r1", "ops", "uptime", "pause_monitor", {"container": "immich"}, "Pause monitor 1", False, run)
    t.join()
    assert (text, err, calls) == ("did it", False, [1])
    row = acts.log.rows[0]
    assert (row["state"], row["answered_by"], row["outcome"]) == ("allowed", "chris", "ran")
    assert acts.pending == {} and acts.live == {}


def test_a_person_sees_the_whole_call_or_it_isnt_asked():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=0.01)
    run, calls = ran()
    text, err = acts.ask("r1", "ops", "uptime", "x", {"pad": "a word " * 300}, "x", True, run)
    assert err and "too long to show a person in full" in text and acts.log.rows == [] and calls == []
    # A few waiting at once, then no more cards from that run.
    for i in range(actions.MAX_WAITING):
        assert "still waiting" in acts.ask("r1", "ops", "uptime", "pause_monitor", {"container": str(i)}, "", False, run)[0]
    text, err = acts.ask("r1", "ops", "uptime", "pause_monitor", {"container": "z"}, "", False, run)
    assert err and "already waiting" in text and len(acts.log.rows) == actions.MAX_WAITING
    assert "still waiting" in acts.ask("r2", "ops", "uptime", "pause_monitor", {"container": "z"}, "", False, run)[0]


def test_failures_are_recorded_without_their_text():
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=5)
    t = answer_soon(acts, True)
    _text, err = acts.ask("r1", "ops", "uptime", "x", {}, "x", True, lambda: ("no user bob@acbc.house", True))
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
    text, err = acts.ask("r1", "assistant", "uptime", "edit_monitor", {"username": "bob", "password": "hunter22"},
                         "logout_user(username=bob)", True, run)
    assert err and "still waiting" in text and "#1" in text and calls == []
    # What the card shows: credentials redacted. The real ones stay in memory.
    row = acts.of_runs(["r1"])[0]
    assert row["subject"] == "#1 uptime.edit_monitor" and row["state"] == "waiting" and row["until"] is None
    assert "hunter22" not in row["detail"]["args"] and row["detail"]["sensitive"]
    got = []

    def execute(agent, broker, tool, args):
        got.append((agent, broker, tool, args))
        return "logged out", False
    detail, result = acts.answer(1, True, "chris", execute)
    assert detail == "Allowed, and it ran." and result == "logged out"
    assert got == [("assistant", "uptime", "edit_monitor", {"username": "bob", "password": "hunter22"})]
    with pytest.raises(actions.ActionError, match="already allowed by chris"):
        acts.answer(1, True, "chris", execute)
    with pytest.raises(actions.ActionError, match="no such action"):
        acts.answer(9, True, "chris", execute)


def test_after_a_restart_a_late_allow_says_to_ask_again():
    log_ = actions.MemoryActionLog()
    log_.add("r1", "ops", "uptime", "pause_monitor", "{}", "Pause monitor 1", False)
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
    assert actions.subject(12, "uptime", "pause_monitor") == "#12 uptime.pause_monitor"
    assert actions.parse_subject("#12 uptime.pause_monitor") == 12 and actions.parse_subject("docker") is None


# ── through the MCP service ─────────────────────────────────────────────────

RUN = "abcdefabcdef"

ASSISTANT = Profile(name="assistant", sessions=True, manual=True, brokers=Brokers(
    uptime=UptimeGrant(("monitors", "pause_monitor"), ("pause_monitor",)),
))


def make_client(wait=5.0, profile=ASSISTANT, sock=None):
    acts = actions.Actions(actions.MemoryActionLog(), wait_seconds=wait)
    runs = Runs()
    runs.rows[RUN] = ("running", profile.name)
    sock = sock or FakeSocket()
    st = server.State(cfg=Config(profiles={profile.name: profile}), secret=SECRET, run_lookup=runs,
                      brokers={"uptime": kuma(sock)}, budgets=policy.Budgets(), actions=acts)
    return TestClient(server.create_app(st)), acts


def agent_headers(profile=ASSISTANT):
    t = tokens.mint(SECRET, RUN, profile.name, profile.brokers.digest(), 600)
    return {"Authorization": f"Bearer {t}", "X-Broker-Proxy": tokens.proxy_key(SECRET, profile.name)}


def mcp_call(c, broker, tool, args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    res = c.post(f"/broker/{broker}/mcp", json=msg, headers=agent_headers()).json()["result"]
    return res["content"][0]["text"], res["isError"]


DISPATCHER = {"x-dispatcher-key": tokens.dispatcher_key(SECRET)}


def test_a_change_waits_for_a_person_on_the_card():
    sock = FakeSocket()
    c, acts = make_client(sock=sock)
    with c:
        listed = c.post("/broker/uptime/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers=agent_headers()).json()["result"]["tools"]
        by_name = {t["name"]: t["description"] for t in listed}
        assert set(by_name) == {"monitors", "pause_monitor"} and "person's approval" in by_name["pause_monitor"]
        assert "person's approval on the conversation" not in by_name["monitors"]

        def person():
            for _ in range(300):
                rows = c.get("/actions", params={"runs": RUN}, headers=DISPATCHER).json()["actions"]
                if rows and rows[0]["until"]:
                    assert rows[0]["detail"]["summary"] == "Pause monitor 1"
                    assert c.post(f"/actions/{rows[0]['id']}/answer", json={"answer": "allow"}).status_code == 401
                    ok = c.post(f"/actions/{rows[0]['id']}/answer", json={"answer": "allow", "by": "Chris"},
                                headers=DISPATCHER)
                    assert ok.json() == {"ok": True, "detail": "Allowed: it runs now, in the agent's run.",
                                         "result": None}
                    return
                time.sleep(0.01)
        t = threading.Thread(target=person)
        t.start()
        text, err = mcp_call(c, "uptime", "pause_monitor", {"id": 1})
        t.join()
    assert not err and "Paused monitor 1 (Immich)." in text
    assert ("pauseMonitor", 1) in sock.calls
    assert acts.log.rows[0]["answered_by"] == "Chris (dashboard)"


def test_a_change_nobody_answers_never_reaches_uptime_kuma():
    sock = FakeSocket()
    c, acts = make_client(wait=0.05, sock=sock)
    with c:
        text, err = mcp_call(c, "uptime", "pause_monitor", {"id": 1})
        assert err and "nobody has answered yet" in text
        assert not any(event == "pauseMonitor" for event, _ in sock.calls)
        # Allowed later: it runs then, and the result comes back for the conversation.
        ok = c.post("/actions/1/answer", json={"answer": "allow", "by": "Chris"}, headers=DISPATCHER).json()
        assert ok["detail"] == "Allowed, and it ran." and "Paused monitor 1" in ok["result"]
        assert ok["result"].startswith(policy.UNTRUSTED_NOTE)
        assert c.post("/actions/1/answer", json={"answer": "allow"}, headers=DISPATCHER).status_code == 409
        # Checked again when it runs: a monitor that isn't there fails after the yes.
        text, err = mcp_call(c, "uptime", "pause_monitor", {"id": 7})
        assert err and "still waiting" in text
        out = c.post("/actions/2/answer", json={"answer": "allow"}, headers=DISPATCHER).json()
        assert out["detail"].startswith("Allowed, but it failed") and "no monitor 7" in out["result"]
        assert c.get("/actions", params={"runs": "x;"}, headers=DISPATCHER).status_code == 422


def test_a_tool_the_grant_leaves_out_is_refused_outright():
    c, acts = make_client(wait=0.05)
    with c:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "delete_monitor", "arguments": {"id": 1}}}
        refused = c.post("/broker/uptime/mcp", json=msg, headers=agent_headers()).json()
        assert "no tool 'delete_monitor'" in refused["error"]["message"]
        assert acts.log.rows == []


# ── Uptime Kuma ─────────────────────────────────────────────────────────────


class FakeSocket:
    """Uptime Kuma's side of the Socket.IO conversation."""

    def __init__(self, monitors=None, refuse=()):
        self.handlers, self.calls, self.refuse = {}, [], set(refuse)
        self.monitors = monitors if monitors is not None else {
            "1": {"id": 1, "name": "Immich", "type": "http", "url": "https://photos.acbc.house", "active": True,
                  "basic_auth_pass": "s3cret", "headers": '{"X-Api-Key": "abc"}', "interval": 60},
            "2": {"id": 2, "name": "Pi-hole DNS", "type": "dns", "hostname": "acbc.house", "active": False},
            "9": {"id": 9, "name": "Primary Services", "type": "group", "active": True},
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
    t["add_monitor"].run(KUMA, {"type": "http", "name": "Files", "url": "https://files.acbc.house", "parent": 9})
    assert sock.calls[-1][1]["parent"] == 9
    with pytest.raises(ToolError, match="parent: 2 isn't a group"):
        t["add_monitor"].run(KUMA, {"type": "http", "name": "x", "url": "https://a", "parent": 2})
    assert t["edit_monitor"].run(KUMA, {"id": 1, "parent": 9}) == "Changed monitor 1: parent = 9."
    with pytest.raises(ToolError, match="isn't a group"):
        t["edit_monitor"].run(KUMA, {"id": 1, "parent": 1})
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
    a = log_.add("aaaaaaaaaaaa", "assistant", "docker", "logs", '{"container": "immich"}', "x" * 900, True)
    assert a["state"] == "waiting" and len(a["summary"]) == 500 and a["sensitive"] and a["requested_at"]
    b = log_.add("bbbbbbbbbbbb", "ops", "uptime", "pause_monitor", "{}", "Pause monitor 1", False)
    assert [r["id"] for r in log_.of_runs(["aaaaaaaaaaaa", "zzzzzzzzzzzz"])] == [a["id"]]
    done = log_.answer(a["id"], "allowed", "Chris (dashboard)")
    assert done["state"] == "allowed" and done["answered_at"] and log_.answer(a["id"], "blocked", "x") is None
    log_.outcome(a["id"], "ran")
    assert log_.get(a["id"])["outcome"] == "ran" and log_.get(10**9) is None
    # Waiting and answered through Actions, from the database.
    acts = actions.Actions(log_)
    shown = acts.of_runs(["bbbbbbbbbbbb"])
    assert shown[0]["subject"] == f"#{b['id']} uptime.pause_monitor" and shown[0]["state"] == "waiting"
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
        uptime=UptimeGrant(("pause_monitor",), ("pause_monitor",))))

    def row(action_id, run_id):
        return actions.view({"id": action_id, "run_id": run_id, "agent": "test", "broker": "uptime",
                             "tool": "pause_monitor", "args": '{"id": 1}', "summary": "Pause monitor 1",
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
        assert [a["subject"] for a in body["actions"]] == ["#4 uptime.pause_monitor"] and body["permissions"] == []
        url = f"/sessions/{run.session_id}/permissions"

        def post(session_url=url, **kw):
            return c.post(session_url, json={"kind": "action", **kw}, headers=auth)

        # Only an action this conversation asked for.
        assert post(subject="#5 uptime.pause_monitor", answer="allow").status_code == 404
        assert post(f"/sessions/{other.session_id}/permissions", subject="#4 uptime.pause_monitor",
                    answer="allow").status_code == 404
        assert posts == []
        # Allowed after the run ended, with continue: the conversation carries on with the result.
        go = post(subject="#4  uptime.pause_monitor", answer="allow", by="chris", **{"continue": True}).json()
        assert posts == [("/actions/4/answer", {"answer": "allow", "by": "chris"})]
        assert go["detail"] == "Allowed, and it ran."
        request = d.store.get(go["run"]).request
        assert request.startswith("A person allowed #4 uptime.pause_monitor, and it has run now.")
        assert "Restarted immich. Now: running." in request
        answered = c.get(f"/sessions/{run.session_id}", headers=auth).json()["permissions"]
        assert answered == [{"kind": "action", "subject": "#4 uptime.pause_monitor", "state": "allowed",
                             "since": "2026-12-14T00:00:00+00:00", "until": None, "by": "chris"}]


# ── the registry ────────────────────────────────────────────────────────────


def test_the_catalogue_says_what_each_tool_is():
    cat = {b["name"]: b for b in REGISTRY.catalogue()}
    assert list(cat) == ["signoz", "docker", "proving", "uptime"]
    assert cat["docker"] == {"name": "docker", "title": "Docker", "description": "Containers: list, inspect and logs",
                             "tools": ["containers", "inspect", "logs"], "writeTools": [],
                             "sensitiveTools": ["inspect", "logs"], "outboundTools": [], "scope": "containers"}
    assert cat["uptime"]["outboundTools"] == ["add_monitor", "edit_monitor"]
    assert cat["uptime"]["writeTools"] == sorted(config.UPTIME_TOOLS[2:])


def test_a_grant_for_a_broker_that_doesnt_exist(tmp_path):
    with pytest.raises(ValueError, match="unknown key.*grafana"):
        load(tmp_path, SESSION + "brokers: {grafana: {allow: [x]}}")
    with pytest.raises(ValueError, match="proving asks a person for links itself"):
        load(tmp_path, SESSION + "brokers: {proving: {allow: [up], approve: [up]}}")
