"""The dashboard's view of proving stacks: the runner's description of them,
the broker's Admin actions, the brokers' /proving routes, the dispatcher's
relay to them, and the history kept in Postgres."""

from __future__ import annotations

import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from dispatcher.brokers import proving, server, tokens
from dispatcher.brokers.proving_log import ProvingLog, decode_files, encode_files
from dispatcher.proving import spec
from dispatcher.proving.runner import ProvingError, may_manage
from test_proving import DOMAIN, ONE, FakeDocker, files, make_runner

SECRET = "s3cret"


class MemLog:
    """ProvingLog's interface, in memory."""

    def __init__(self):
        self.snaps, self.events_, self.expiries, self.limits_ = [], [], {}, {}

    def set_limits(self, stack, service, memory, cpus, who):
        self.limits_.setdefault(stack, {})[service] = (memory, cpus)

    def limits(self, stack):
        return dict(self.limits_.get(stack, {}))

    def links(self, stack=None, run_ids=None, state=None):
        return []

    def up(self, stack, owner, who, run_id, files, text):
        self.snaps.append({"id": len(self.snaps) + 1, "stack": stack, "owner": owner, "run_id": run_id,
                           "at": "2026-12-12T00:00:00+00:00", "bytes": 1, "files": encode_files(files)})
        self.expiries.pop(stack, None)
        self.event(stack, who, "up", text, run_id)

    def event(self, stack, who, action, detail="", run_id=None):
        self.events_.append({"stack": stack, "who": who, "action": action, "detail": detail, "run_id": run_id})

    def gone(self, stack, who, action, detail=""):
        self.expiries.pop(stack, None)
        self.event(stack, who, action, detail)

    def extend(self, stack, until, who):
        self.expiries[stack] = until

    def forget(self, stack):
        self.snaps = [s for s in self.snaps if s["stack"] != stack]
        self.events_ = [e for e in self.events_ if e["stack"] != stack]
        self.expiries.pop(stack, None)

    def prune(self, live):
        pass

    def expiry(self):
        return dict(self.expiries)

    def ups(self, stack):
        return [s for s in reversed(self.snaps) if s["stack"] == stack]

    def snapshot(self, stack, snapshot_id=None):
        mine = self.ups(stack)
        if snapshot_id is not None:
            mine = [s for s in mine if s["id"] == snapshot_id]
        return mine[0] if mine else None

    def events(self, stack, limit=100):
        return [e for e in reversed(self.events_) if e["stack"] == stack][:limit]

    def past(self, live):
        return [{"stack": s} for s in {x["stack"] for x in self.snaps} - live]


class Profiles:
    def __init__(self, max_stacks=3, ttl_days=7):
        grant = type("G", (), {"max_stacks": max_stacks, "ttl_days": ttl_days})()
        brokers = type("B", (), {"proving": grant})()
        self.profiles = {"assistant": type("P", (), {"name": "assistant", "brokers": brokers})()}


NOW = 1_000_000.0


@pytest.fixture
def setup():
    docker = FakeDocker()
    r = make_runner(docker, now=NOW)
    plog = MemLog()
    admin = proving.Admin(Profiles(), get_runner=lambda: r, get_log=lambda: plog, now=lambda: NOW)
    return docker, r, plog, admin


def wait_for(cond, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_people_manage_every_stack_and_agents_their_own():
    assert may_manage("dashboard", "agent:assistant") and may_manage("cli", "agent:assistant")
    assert may_manage("agent:assistant", "agent:assistant")
    assert not may_manage("agent:assistant", "dashboard") and not may_manage("agent:ops", "agent:assistant")


def test_describe_and_expiry_moved_later(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "agent:assistant", 3600)
    [stack] = r.describe()
    assert stack["name"] == "one" and stack["owner"] == "agent:assistant" and stack["expires"] == NOW + 3600
    assert stack["working"] is None and stack["last_up"] is None
    [svc] = stack["services"]
    assert svc["state"] == "running" and svc["image"] == "nginx:1"
    assert r.describe({"one": NOW + 9999})[0]["expires"] == NOW + 9999
    # A person may also move it sooner (the Settings tab).
    assert r.describe({"one": NOW + 60})[0]["expires"] == NOW + 60


def test_reap_minds_a_moved_expiry(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 60)
    r.now = lambda: NOW + 120
    assert r.reap({"one": NOW + 3600}) == []
    assert r.reap({}) == ["one"]


def test_extend_is_capped_and_recorded(setup):
    docker, r, plog, admin = setup
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "agent:assistant", 86400)
    until = admin.extend("one", "Chris (dashboard)")
    assert until == NOW + 8 * 86400 and plog.expiries["one"] == until
    for _ in range(4):
        admin.extend("one", "Chris (dashboard)")
    assert plog.expiries["one"] == NOW + 30 * 86400
    with pytest.raises(ProvingError, match="most it may"):
        admin.extend("one", "Chris (dashboard)")
    with pytest.raises(ProvingError, match="no proving stack"):
        admin.extend("nope", "x")


def test_down_from_the_dashboard_keeps_the_files_and_records_who(setup):
    docker, r, plog, admin = setup
    tool = {t.name: t for t in proving.tools(_Tool, _Err, get_runner=lambda: r, get_log=lambda: plog)}
    profile = type("P", (), {"name": "assistant", "brokers": Profiles().profiles["assistant"].brokers})()
    token = proving.CURRENT_RUN.set("run42")
    try:
        tool["up"].run(profile, {"name": "one", "files": {k: v.decode() for k, v in files(ONE).items()}})
    finally:
        proving.CURRENT_RUN.reset(token)
    assert plog.snaps[0]["run_id"] == "run42" and plog.snaps[0]["owner"] == "agent:assistant"
    admin.down("one", "Chris (dashboard)")
    assert r.stacks() == {}
    assert plog.events("one")[0] == {"stack": "one", "who": "Chris (dashboard)", "action": "down",
                                     "detail": plog.events("one")[0]["detail"], "run_id": None}
    assert "compose.yaml" in [f["path"] for f in admin.files("one", None)["files"]]


def test_delete_clears_what_is_kept_of_a_stack_that_is_down(setup):
    docker, r, plog, admin = setup
    plog.up("one", "agent:assistant", "agent:assistant", "run1", files(ONE), "one is up")
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "agent:assistant", 3600)
    with pytest.raises(ProvingError, match="take it down first"):
        admin.delete("one")
    admin.down("one", "Chris (dashboard)")
    assert "Deleted" in admin.delete("one")
    assert plog.ups("one") == [] and plog.events("one") == []
    with pytest.raises(ProvingError, match="nothing is kept"):
        admin.delete("one")


def test_run_again_restarts_from_the_files_for_its_owner(setup):
    docker, r, plog, admin = setup
    plog.up("one", "agent:assistant", "agent:assistant", "run1", files(ONE), "one is up")
    assert "Starting one again" in admin.run_again("one", "Chris (dashboard)")
    wait_for(lambda: "one" in r.stacks() and "one" not in admin.starting)
    assert r.stacks()["one"]["owner"] == "agent:assistant"
    assert plog.events("one")[0]["who"] == "Chris (dashboard)" and plog.events("one")[0]["action"] == "up"
    with pytest.raises(ProvingError, match="already running"):
        admin.run_again("one", "x")


def test_run_again_minds_the_agents_limit(setup):
    docker, r, plog, admin = setup
    admin.cfg = Profiles(max_stacks=1)
    r.up(spec.parse("two", files(ONE), DOMAIN), files(ONE), "agent:assistant", 3600)
    plog.up("one", "agent:assistant", "agent:assistant", None, files(ONE), "")
    admin.run_again("one", "Chris (dashboard)")
    wait_for(lambda: admin.starting.get("one"))
    assert "most allowed" in admin.starting["one"] and plog.events("one")[0]["action"] == "failed"


def test_files_round_trip_text_and_bytes():
    raw = {"compose.yaml": b"services: {}\n", "logo.png": b"\x89PNG\x00\x01"}
    enc = encode_files(raw)
    assert enc[0]["text"] == "services: {}\n" and "b64" in enc[1]
    assert decode_files(enc) == raw


# ── the brokers' /proving routes ─────────────────────────────────────────


class _Err(Exception):
    pass


class _Tool:
    def __init__(self, name, description, schema, run):
        self.name, self.run = name, run


def brokers_client(admin):
    st = server.State(cfg=None, secret=SECRET, run_lookup=lambda run: None, brokers={}, budgets=None,
                      proving_admin=admin)
    return TestClient(server.create_app(st))


def test_proving_routes_need_the_dispatchers_key(setup):
    docker, r, plog, admin = setup
    c = brokers_client(admin)
    assert c.get("/proving").status_code == 401
    assert c.get("/proving", headers={"x-dispatcher-key": tokens.proxy_key(SECRET, "assistant")}).status_code == 401
    h = {"x-dispatcher-key": tokens.dispatcher_key(SECRET)}
    body = c.get("/proving", headers=h).json()
    assert body["stacks"] == [] and body["daemon"]["rootless"] and body["limits"] == {"assistant": 3}
    assert c.get("/proving/stacks/nope", headers=h).status_code == 409
    assert c.get("/proving/stacks/BAD..name", headers=h).status_code == 404
    r.up(spec.parse("one", files(ONE), DOMAIN), files(ONE), "cli", 3600)
    assert c.post("/proving/stacks/one/restart", headers=h, json={"by": "Chris"}).status_code == 200
    assert plog.events("one")[0]["who"] == "Chris (dashboard)"
    logs = c.get("/proving/stacks/one/logs", params={"service": "a"}, headers=h)
    assert logs.status_code == 200 and "line 1" in logs.json()["text"]
    assert c.post("/proving/stacks/one/down", headers=h, json={}).status_code == 200
    assert r.stacks() == {}


# ── the dispatcher's relay ───────────────────────────────────────────────


def test_the_dispatcher_relays_only_proving_paths_with_its_key():
    from dispatcher.main import create_app

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    app = create_app(dispatcher=object(), secret="x", runs_token="t0k",
                     brokers_transport=httpx.MockTransport(handler), broker_secret=SECRET)
    c = TestClient(app)
    auth = {"Authorization": "Bearer t0k"}
    assert c.get("/proving").status_code == 401
    assert c.get("/proving", headers=auth).json()["path"] == "/proving"
    assert seen[-1].headers["x-dispatcher-key"] == tokens.dispatcher_key(SECRET)
    assert c.get("/proving/stacks/one/logs?service=web", headers=auth).status_code == 200
    assert seen[-1].url.params["service"] == "web"
    assert c.post("/proving/stacks/one/down", headers=auth, json={"by": "Chris"}).status_code == 200
    assert json.loads(seen[-1].content) == {"by": "Chris"}
    n = len(seen)
    assert c.get("/proving/stacks/one/down", headers=auth).status_code == 404  # changes are POSTs
    assert c.post("/proving/stacks/one/logs", headers=auth).status_code == 404
    assert c.get("/proving/stacks/one/files/x", headers=auth).status_code == 404
    assert len(seen) == n


def test_the_relay_keeps_its_connection_pool_open_between_calls():
    """Closing a client closes its transport: a client per call cut off other
    calls in flight on the shared pool, the dashboard's intermittent 502s."""
    from dispatcher.main import create_app

    class Transport(httpx.MockTransport):
        closed = 0

        async def aclose(self) -> None:
            Transport.closed += 1

    app = create_app(dispatcher=object(), secret="x", runs_token="t0k",
                     brokers_transport=Transport(lambda r: httpx.Response(200, json={})), broker_secret=SECRET)
    c = TestClient(app)
    auth = {"Authorization": "Bearer t0k"}
    for _ in range(3):
        assert c.get("/proving", headers=auth).status_code == 200
    assert Transport.closed == 0


# ── Postgres, as the brokers' role ───────────────────────────────────────

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture
def pglog():
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    import psycopg

    from dispatcher.store import SCHEMA

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'claude_brokers'").fetchone():
            pytest.skip("no claude_brokers role in the test database")
        conn.execute("DROP TABLE IF EXISTS proving_snapshots, proving_events, proving_expiry")
        conn.execute(SCHEMA)
    as_brokers = psycopg.conninfo.make_conninfo(DATABASE_URL, user="claude_brokers")
    return ProvingLog(as_brokers)


def test_the_log_in_postgres_as_the_brokers_role(pglog):
    pglog.up("one", "agent:assistant", "agent:assistant", "run1", files(ONE), "one is up")
    pglog.up("one", "agent:assistant", "agent:assistant", "run2", {"compose.yaml": b"v2"}, "again")
    pglog.event("one", "Chris (dashboard)", "restart", "Restarted web in one.")
    pglog.extend("one", 2_000_000_000, "Chris (dashboard)")
    assert pglog.expiry() == {"one": 2_000_000_000}
    ups = pglog.ups("one")
    assert [u["run_id"] for u in ups] == ["run2", "run1"] and ups[0]["files"] == 1
    assert decode_files(pglog.snapshot("one")["files"]) == {"compose.yaml": b"v2"}
    assert decode_files(pglog.snapshot("one", ups[1]["id"])["files"]) == files(ONE)
    assert pglog.past({"one"}) == []
    pglog.gone("one", "reaper", "expired", "Expired.")
    assert pglog.expiry() == {}
    [past] = pglog.past(set())
    assert past["stack"] == "one" and past["how"] == "expired" and past["kept_until"] > past["gone_at"]
    assert [e["action"] for e in pglog.events("one")] == ["expired", "restart", "up", "up"]
    pglog.prune(set())  # within the time kept: nothing goes
    assert len(pglog.ups("one")) == 2


def test_the_reaper_runs_at_once_and_reports_a_failed_pass(setup):
    docker, r, plog, admin = setup
    proving.reaped_at = proving.reap_error = None
    proving.start_reaper(get_runner=lambda: r, every=3600, get_log=lambda: plog)
    wait_for(lambda: proving.reaped_at is not None)
    assert proving.reap_error is None and admin.overview()["reap_error"] is None

    def broken():
        raise RuntimeError("proving-api unreachable")

    proving.start_reaper(get_runner=broken, every=3600, get_log=lambda: plog)
    wait_for(lambda: proving.reap_error is not None)
    assert "unreachable" in admin.overview()["reap_error"]
