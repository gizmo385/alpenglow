"""Links from a proving stack to a real service's port: the relay, the
runner's forwarders, asking and answering through the broker, the brokers'
and the dispatcher's routes, and the rows in Postgres."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from dispatcher.brokers import proving, server, tokens
from dispatcher.brokers.proving_links import Links, target_info, view
from dispatcher.proving import links as L
from dispatcher.proving import rules as rules_mod
from dispatcher.proving import spec
from dispatcher.proving.links import Link, parse_subject, read_list, write_list
from dispatcher.proving.relay import Relay
from dispatcher.proving.runner import LABEL_LINK, LINK_IMAGE_CONTAINER, ProvingError
from test_proving import DOMAIN, ONE, FakeDocker, files, make_runner
from test_proving_admin import NOW, SECRET, MemLog, Profiles, _Err, _Tool, brokers_client

# ── a link ───────────────────────────────────────────────────────────────


def test_a_link_names_one_stack_one_container_and_one_port():
    link = Link("abs", "youtube_rss-web-1", 8000)
    assert link.subject == "abs -> youtube_rss-web-1:8000" and parse_subject(link.subject) == link
    assert link.socket_name == "youtube_rss-web-1_8000.sock"
    # Its own name, and one a client that refuses underscores in host names can use.
    assert link.aliases == ("youtube_rss-web-1", "youtube-rss-web-1") and link.address == "youtube-rss-web-1:8000"
    assert Link("abs", "freshrss", 80).aliases == ("freshrss",)
    for bad in (("Abs", "x", 80), ("abs", "../x", 80), ("abs", "x/y", 80), ("abs", "x", 0), ("abs", "x", 70000),
                ("abs", "x", "80"), ("abs", "x", True), ("a" * 31, "x", 80), ("abs", "", 80)):
        with pytest.raises(ValueError):
            Link(*bad)
    for bad in ("abs -> x", "abs x:80", "abs -> x:80 extra", "abs -> ../../etc:80"):
        with pytest.raises(ValueError):
            parse_subject(bad)


def test_the_relays_list_round_trips_and_drops_what_isnt_a_link(tmp_path):
    path = tmp_path / "conf" / "links.json"
    write_list(path, [Link("b", "x", 2), Link("a", "x", 1), Link("a", "x", 1)])
    assert read_list(path) == [Link("a", "x", 1), Link("b", "x", 2)]
    assert not list(path.parent.glob("*.tmp"))
    path.write_text(json.dumps({"links": [{"stack": "a", "target": "../../etc", "port": 1}, {"stack": "a"}, "x",
                                          {"stack": "ok", "target": "t", "port": 9}]}))
    assert read_list(path) == [Link("ok", "t", 9)]
    path.write_text("[]")
    assert read_list(path) == []


# ── the relay ────────────────────────────────────────────────────────────


def test_the_relay_passes_a_links_socket_to_its_target_and_nothing_else(tmp_path):
    async def go():
        async def echo(reader, writer):
            writer.write(b"target says: " + await reader.read(100))
            await writer.drain()
            writer.close()

        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = target.sockets[0].getsockname()[1]
        asked = []

        async def connect(host, p):
            asked.append((host, p))
            return await asyncio.open_connection("127.0.0.1", p)

        relay = Relay(tmp_path / "sock", connect=connect)
        (tmp_path / "sock" / "stale").mkdir(parents=True)
        (tmp_path / "sock" / "stale" / "old_1.sock").write_text("")
        relay.clear()
        assert not (tmp_path / "sock" / "stale").exists()

        link = Link("abs", "youtube-rss", port)
        await relay.apply([link])
        sock = tmp_path / "sock" / "abs" / f"youtube-rss_{port}.sock"
        assert sock.is_socket()
        # The proving user's group may connect; nobody else may even look.
        assert oct(sock.parent.stat().st_mode & 0o777) == "0o750" and sock.stat().st_mode & 0o007 == 0
        assert [p.name for p in (tmp_path / "sock").iterdir()] == ["abs"]

        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(b"hello")
        await writer.drain()
        writer.write_eof()
        assert await reader.read() == b"target says: hello"
        writer.close()
        assert asked == [("youtube-rss", port)]  # the link's own target, by name

        # Taken off the list: the socket goes, and so does the stack's folder.
        await relay.apply([])
        assert not sock.exists() and not sock.parent.exists() and relay.servers == {}
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(str(sock))
        target.close()

    asyncio.run(go())


def test_the_relay_keeps_its_links_when_the_list_cant_be_read(tmp_path):
    async def go():
        relay = Relay(tmp_path / "sock")
        conf = tmp_path / "links.json"
        stop = asyncio.Event()
        task = asyncio.create_task(relay.run(conf, stop))

        async def until(cond):
            for _ in range(300):
                if cond():
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("timed out")

        write_list(conf, [Link("abs", "t", 80)])
        await until(lambda: Link("abs", "t", 80) in relay.servers)
        conf.write_text("{ half a file")  # never happens with write_list, but must not close or open anything
        await asyncio.sleep(1.2)
        assert list(relay.servers) == [Link("abs", "t", 80)]
        write_list(conf, [Link("other", "t", 81)])
        await until(lambda: list(relay.servers) == [Link("other", "t", 81)])
        stop.set()
        await task
        assert relay.servers == {} and not any((tmp_path / "sock").iterdir())

    asyncio.run(go())


# ── the runner's forwarders ──────────────────────────────────────────────


class LinkDocker(FakeDocker):
    """With the image links are made from on the proving daemon."""

    def __init__(self, link_image=True):
        super().__init__()
        base = self.containers.get
        self.containers.get = lambda name: (
            SimpleNamespace(name=name, attrs={"Image": "sha256:socat"})
            if name == LINK_IMAGE_CONTAINER and link_image else base(name))


def up_one(r, name="one", owner="agent:assistant", links=()):
    return r.up(spec.parse(name, files(ONE), DOMAIN), files(ONE), owner, 3600, links=links)


def test_a_link_is_a_forwarder_that_only_gets_its_own_stacks_sockets():
    docker = LinkDocker()
    r = make_runner(docker)
    up_one(r)
    link = Link("one", "youtube_rss", 8000)
    assert r.link(link, "dashboard") == "one can reach youtube_rss:8000 now, at youtube-rss:8000."
    fwd = next(c for c in docker.containers.items if LABEL_LINK in c.labels)
    k = fwd.kwargs
    assert k["name"] == "proving-one__link_youtube_rss_8000" and k["image"] == "sha256:socat"
    assert k["entrypoint"] == ["socat"]
    assert k["command"] == ["TCP-LISTEN:8000,fork,reuseaddr,max-children=32",
                            "UNIX-CONNECT:/links/youtube_rss_8000.sock"]
    [mount] = k["mounts"]
    assert (mount["Source"], mount["Target"], mount["Type"], mount["ReadOnly"]) == (
        "/var/lib/proving-links/one", "/links", "bind", True)
    assert k["network"] == "proving-one" and k["cap_drop"] == ["ALL"] and "cap_add" not in k
    assert k["read_only"] and not k["privileged"] and k["security_opt"] == ["no-new-privileges:true"]
    assert k["mem_limit"] == k["memswap_limit"] == 32 * 1024 * 1024 and k["pids_limit"] == 64
    assert sorted(k["networking_config"]["proving-one"]["Aliases"]) == ["youtube-rss", "youtube_rss"]
    assert fwd.status == "running" and fwd.labels[LABEL_LINK] == "youtube_rss:8000"

    # It isn't one of the stack's services anywhere a service is listed.
    assert [c.name for c in r.services("one")] == ["proving-one_a"]
    assert r.links("one") == [{"target": "youtube_rss", "port": 8000, "address": "youtube-rss:8000",
                               "state": "running"}]
    [described] = r.describe()
    assert [s["name"] for s in described["services"]] == ["a"] and described["links"] == r.links("one")
    assert "linked to youtube_rss:8000: connect to youtube-rss:8000" in r.ps("dashboard")
    assert r.restart("one", "dashboard") == "Restarted a in one."
    with pytest.raises(ProvingError, match="no service called"):
        r.logs("one", "youtube_rss", 10, "dashboard")

    # Linking again replaces the forwarder; unlinking and down take it away.
    r.link(link, "dashboard")
    assert sum(LABEL_LINK in c.labels for c in docker.containers.items) == 1
    assert r.unlink(link, "dashboard") is True and r.unlink(link, "dashboard") is False
    r.link(link, "dashboard")
    r.down("one", "dashboard")
    assert docker.containers.items == []


def test_an_up_makes_the_allowed_links_again_and_skips_what_it_cant():
    docker = LinkDocker()
    r = make_runner(docker)
    mine, clash, theirs = Link("one", "freshrss", 80), Link("one", "a", 80), Link("other", "freshrss", 80)
    report = up_one(r, links=(mine, clash, theirs))
    made = sorted(c.labels[LABEL_LINK] for c in docker.containers.items if LABEL_LINK in c.labels)
    assert made == ["freshrss:80"]  # not another stack's, and not one that would answer to a service's name
    assert "the link to a:80 isn't connected: this version has a service called a" in report
    up_one(r, links=(mine,))  # a second up replaces the forwarder with the rest
    assert sum(LABEL_LINK in c.labels for c in docker.containers.items) == 1
    up_one(r)  # no longer allowed: it isn't made again
    assert not any(LABEL_LINK in c.labels for c in docker.containers.items)


def test_what_stops_a_link_from_being_made():
    docker = LinkDocker()
    r = make_runner(docker)
    up_one(r, owner="agent:assistant")
    with pytest.raises(ProvingError, match="no proving stack called nope"):
        r.link(Link("nope", "freshrss", 80), "dashboard")
    with pytest.raises(ProvingError, match="belongs to someone else"):
        r.link(Link("one", "freshrss", 80), "agent:ops")
    with pytest.raises(ProvingError, match="has a service called a"):
        r.link(Link("one", "a", 80), "dashboard")
    assert r.busy == {}

    # The relay hasn't made the stack's socket folder: wait a little, then say so.
    slept = []
    r.sleep = slept.append
    real = docker.containers.create
    docker.containers.create = lambda **kw: (_ for _ in ()).throw(
        RuntimeError("invalid mount config for type bind: bind source path does not exist: /var/lib/x"))
    with pytest.raises(ProvingError, match="link relay hasn't opened this link"):
        r.link(Link("one", "freshrss", 80), "dashboard")
    assert sum(slept) == 10 and r.busy == {}
    docker.containers.create = real

    missing = make_runner(LinkDocker(link_image=False))
    up_one(missing)
    with pytest.raises(ProvingError, match="proving-link-image is missing"):
        missing.link(Link("one", "freshrss", 80), "dashboard")


# ── asking and answering ─────────────────────────────────────────────────


class LinkLog(MemLog):
    """MemLog with ProvingLog's link rows."""

    def __init__(self):
        super().__init__()
        self.rows: list[dict] = []

    def link_request(self, stack, target, port, requested_by, run_id, reason, info, state="waiting"):
        for row in self.rows:
            if (row["stack"], row["target"], row["port"]) == (stack, target, port):
                return dict(row)
        row = {"id": len(self.rows) + 1, "stack": stack, "target": target, "port": port, "state": state,
               "requested_by": requested_by, "run_id": run_id, "reason": reason, "info": info,
               "requested_at": "2026-12-12T00:00:00+00:00",
               "answered_by": requested_by if state != "waiting" else None, "answered_at": None}
        self.rows.append(row)
        return dict(row)

    def links(self, stack=None, run_ids=None, state=None):
        return [dict(r) for r in self.rows if (stack is None or r["stack"] == stack)
                and (run_ids is None or r["run_id"] in run_ids) and (state is None or r["state"] == state)]

    def link(self, link_id):
        return next((dict(r) for r in self.rows if r["id"] == link_id), None)

    def link_answer(self, link_id, state, who):
        for row in self.rows:
            if row["id"] == link_id:
                row.update(state=state, answered_by=who, answered_at="2026-12-12T00:01:00+00:00")
                return dict(row)
        return None

    def links_keep(self, live):
        before = len(self.rows)
        self.rows = [r for r in self.rows if r["stack"] in live]
        return before - len(self.rows)


def container(name, project="", networks=("caddy",), labels=None, state="running", ports=()):
    return {"Names": [f"/{name}"], "Image": f"img/{name}:1", "State": state,
            "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": name, **(labels or {})},
            "NetworkSettings": {"Networks": {n: {} for n in networks}},
            "Ports": [{"PrivatePort": p, "Type": "tcp"} for p in ports]}


SERVER = [
    container("youtube-rss", "youtube_rss_manager", ("caddy", "postgres"), ports=(8000,)),
    container("glances", "glances", labels={"caddy.forward_auth": "oauth2-proxy:4180"}),
    container("postgres", "postgres", ("postgres",)),
    container("keycloak", "keycloak", ("caddy", "postgres")),
    container("alpenglow_dashboard", "alpenglow_dashboard", ("caddy", "board")),
    container("homeassistant", "home_assistant", ("caddy", "mosquitto")),
    container("jellyfin", "jellyfin"),
    container("freshrss", "freshrss", ("caddy", "postgres")),
]


def test_which_containers_a_link_may_reach():
    info = target_info("youtube-rss", SERVER)
    assert info == {"image": "img/youtube-rss:1", "project": "youtube_rss_manager", "service": "youtube-rss",
                    "running": True, "ports": [8000], "guarded": False}
    assert target_info("glances", SERVER)["guarded"] is True  # Caddy's login isn't in a link's way
    with pytest.raises(ProvingError, match="no container called nope"):
        target_info("nope", SERVER)
    with pytest.raises(ProvingError, match="isn't on the caddy network"):
        target_info("lonely", [container("lonely", "db", ("postgres",))])
    for name in ("postgres", "keycloak", "alpenglow_dashboard"):
        with pytest.raises(ProvingError, match="never linked"):
            target_info(name, SERVER)
    # Whatever it's called, a container of one of those projects is never linked.
    with pytest.raises(ProvingError, match="never linked"):
        target_info("innocent", [container("innocent", "caddy")])
    assert {"caddy", "keycloak", "alpenglow_dashboard", "crowdsec", "kopia", "pihole", "signoz"} <= set(rules_mod.DEFAULT.never_link)


@pytest.fixture
def linked(tmp_path):
    docker = LinkDocker()
    r = make_runner(docker, now=NOW)
    plog = LinkLog()
    links = Links(lambda: r, lambda: plog, containers=lambda: SERVER, list_file=str(tmp_path / "conf" / "links.json"))
    up_one(r, "abs", "agent:assistant")
    return SimpleNamespace(docker=docker, r=r, plog=plog, links=links, list=tmp_path / "conf" / "links.json")


def forwarders(docker):
    return sorted(c.labels[LABEL_LINK] for c in docker.containers.items if LABEL_LINK in c.labels)


def test_an_agent_can_only_ask_and_a_person_allows(linked):
    s = linked
    asked = s.links.request("abs", "youtube-rss", 8000, "agent:assistant", "aaaaaaaaaaaa", "To import a feed.")
    assert asked["kind"] == "link" and asked["subject"] == "abs -> youtube-rss:8000" and asked["state"] == "waiting"
    assert set(asked) == {"kind", "subject", "state", "since", "until", "by", "id", "detail"}
    assert asked["detail"]["reason"] == "To import a feed." and asked["detail"]["run_id"] == "aaaaaaaaaaaa"
    assert asked["detail"]["address"] == "youtube-rss:8000" and asked["detail"]["project"] == "youtube_rss_manager"
    # Asking connects nothing and opens nothing.
    assert forwarders(s.docker) == [] and not s.list.exists()
    assert s.plog.events("abs")[0]["action"] == "link-asked"
    # Asking again changes nothing and isn't logged twice.
    again = s.links.request("abs", "youtube-rss", 8000, "agent:assistant", "bbbbbbbbbbbb", "Please?")
    assert again["id"] == asked["id"] and again["detail"]["reason"] == "To import a feed."
    assert [e["action"] for e in s.plog.events("abs")].count("link-asked") == 1

    text = s.links.answer(asked["id"], True, "Chris (dashboard)")
    assert text == "abs can reach youtube-rss:8000 now, at youtube-rss:8000."
    assert read_list(s.list) == [Link("abs", "youtube-rss", 8000)] and forwarders(s.docker) == ["youtube-rss:8000"]
    [row] = s.links.of("abs")
    assert row["state"] == "allowed" and row["by"] == "Chris (dashboard)"
    assert s.links.allowed("abs") == (Link("abs", "youtube-rss", 8000),)
    assert s.plog.events("abs")[0]["who"] == "Chris (dashboard)" and s.plog.events("abs")[0]["action"] == "link-allowed"

    # Revoked: the list, the forwarder and the next up all lose it; asking again doesn't bring it back.
    assert s.links.answer(asked["id"], False, "Chris (dashboard)") == "abs can't reach youtube-rss:8000."
    assert read_list(s.list) == [] and forwarders(s.docker) == [] and s.links.allowed("abs") == ()
    assert s.links.request("abs", "youtube-rss", 8000, "agent:assistant", "c" * 12, "Again?")["state"] == "blocked"
    assert read_list(s.list) == [] and forwarders(s.docker) == []


def test_what_an_agent_cant_ask_for(linked):
    s = linked
    ask = lambda stack, target, port=80, owner="agent:assistant": s.links.request(  # noqa: E731
        stack, target, port, owner, "aaaaaaaaaaaa", "why")
    for target, why in (("keycloak", "never linked"), ("alpenglow_dashboard", "never linked"),
                        ("postgres", "never linked"), ("nope", "no container called"), ("../x", "not a container")):
        with pytest.raises(ProvingError, match=why):
            ask("abs", target)
    with pytest.raises(ProvingError, match="no proving stack called ghost"):
        ask("ghost", "freshrss")
    with pytest.raises(ProvingError, match="belongs to someone else"):
        ask("abs", "freshrss", owner="agent:ops")
    with pytest.raises(ProvingError, match="not a port"):
        ask("abs", "freshrss", 0)
    assert s.plog.rows == []
    for target in ("freshrss", "jellyfin", "homeassistant"):
        ask("abs", target)
    with pytest.raises(ProvingError, match="already has 3 links"):
        ask("abs", "youtube-rss", 8000)
    assert ask("abs", "freshrss")["state"] == "waiting"  # one it already asked for is fine


def test_an_answer_checks_the_target_and_the_stack_as_they_are_now(linked):
    s = linked
    asked = s.links.request("abs", "freshrss", 80, "agent:assistant", "aaaaaaaaaaaa", "why")
    gone = [c for c in SERVER if c["Names"] != ["/freshrss"]]
    s.links.containers = lambda: gone
    with pytest.raises(ProvingError, match="no container called freshrss"):
        s.links.answer(asked["id"], True, "Chris")
    s.links.containers = lambda: [container("freshrss", "keycloak")]
    with pytest.raises(ProvingError, match="never linked"):
        s.links.answer(asked["id"], True, "Chris")
    assert s.links.of("abs")[0]["state"] == "waiting" and not s.list.exists() and forwarders(s.docker) == []
    s.links.containers = lambda: SERVER
    s.r.down("abs", "dashboard")
    with pytest.raises(ProvingError, match="isn't running any more"):
        s.links.answer(asked["id"], True, "Chris")
    s.links.sync()
    with pytest.raises(ProvingError, match="request is gone"):
        s.links.answer(asked["id"], True, "Chris")


def test_links_end_with_their_stack_and_come_back_with_an_up(linked):
    s = linked
    up_one(s.r, "other", "cli")
    a = s.links.request("abs", "freshrss", 80, "agent:assistant", "aaaaaaaaaaaa", "why")
    s.links.answer(a["id"], True, "Chris")
    assert s.links.grant("other", "jellyfin", 8096, "cli") == "other can reach jellyfin:8096 now, at jellyfin:8096."
    assert read_list(s.list) == [Link("abs", "freshrss", 80), Link("other", "jellyfin", 8096)]
    # A person's link from the command line is allowed outright, and can undo a block.
    assert s.links.of("other")[0]["state"] == "allowed" and s.links.of("other")[0]["by"] == "cli"
    s.links.answer(s.links.of("other")[0]["id"], False, "cli")
    s.links.grant("other", "jellyfin", 8096, "cli")
    assert s.links.of("other")[0]["state"] == "allowed"

    # An up replaces every container, and the allowed link is made again.
    up_one(s.r, "abs", "agent:assistant", links=s.links.allowed("abs"))
    assert forwarders(s.docker) == ["freshrss:80", "jellyfin:8096"]

    s.r.down("abs", "dashboard")
    s.links.sync()
    assert read_list(s.list) == [Link("other", "jellyfin", 8096)] and s.links.of("abs") == []
    # While a stack is being replaced (busy, its network gone for a moment) its links are kept.
    s.r.busy["other"] = "cli"
    net = next(n for n in s.docker.networks.items if n.name == "proving-other")
    s.docker.networks.items.remove(net)
    s.links.sync()
    assert read_list(s.list) == [Link("other", "jellyfin", 8096)]


def test_without_the_database_no_link_is_guessed(linked):
    s = linked
    s.links.get_log = lambda: (_ for _ in ()).throw(RuntimeError("no database"))
    assert s.links.allowed("abs") == ()
    s.links.sync_quietly()  # logged, never raised: a down still goes through
    assert s.list.parent.is_dir() and not s.list.exists()


# ── the broker's tool, the brokers' routes and the dashboard's view ──────


def agent_tools(s):
    made = proving.tools(_Tool, _Err, get_runner=lambda: s.r, get_log=lambda: s.plog, get_links=lambda: s.links)
    return {t.name: t.run for t in made}


def test_the_link_tool_asks_and_never_allows(linked):
    s = linked
    profile = Profiles().profiles["assistant"]
    tools = agent_tools(s)
    token = proving.CURRENT_RUN.set("aaaaaaaaaaaa")
    try:
        said = tools["link"](profile, {"name": "abs", "container": "youtube-rss", "port": 8000,
                                       "reason": "To import a feed."})
    finally:
        proving.CURRENT_RUN.reset(token)
    assert said.startswith("Asked. A person has to allow it") and "youtube-rss:8000" in said
    assert s.plog.rows[0]["state"] == "waiting" and s.plog.rows[0]["run_id"] == "aaaaaaaaaaaa"
    assert forwarders(s.docker) == [] and not s.list.exists()
    assert "abs: link to youtube-rss:8000 waiting for a person to allow it" in tools["ps"](profile, {})
    for bad in ({"name": "abs", "container": "youtube-rss", "port": "8000", "reason": "x"},
                {"name": "abs", "container": "youtube-rss", "port": 8000, "reason": " "},
                {"name": "abs", "container": "keycloak", "port": 8080, "reason": "x"}):
        with pytest.raises(_Err):
            tools["link"](profile, bad)
    # No tool an agent has answers a link.
    assert set(tools) == {"up", "ps", "logs", "restart", "down", "link"}

    s.links.answer(1, True, "Chris (dashboard)")
    assert "already allowed" in tools["link"](profile, {"name": "abs", "container": "youtube-rss", "port": 8000,
                                                         "reason": "again"})
    assert "linked to youtube-rss:8000" in tools["ps"](profile, {})
    s.links.answer(1, False, "Chris (dashboard)")
    assert "kept youtube-rss:8000 blocked" in tools["link"](profile, {"name": "abs", "container": "youtube-rss",
                                                                      "port": 8000, "reason": "again"})
    # Its own up connects what's allowed, and its down ends its links.
    s.links.answer(1, True, "Chris (dashboard)")
    tools["up"](profile, {"name": "abs", "files": {k: v.decode() for k, v in files(ONE).items()}})
    assert forwarders(s.docker) == ["youtube-rss:8000"]
    tools["down"](profile, {"name": "abs"})
    assert s.plog.rows == [] and read_list(s.list) == []


def test_the_brokers_routes_for_links_need_the_dispatchers_key(linked):
    s = linked
    admin = proving.Admin(Profiles(), get_runner=lambda: s.r, get_log=lambda: s.plog, now=lambda: NOW,
                          get_links=lambda: s.links)
    c = brokers_client(admin)
    asked = s.links.request("abs", "glances", 61208, "agent:assistant", "aaaaaaaaaaaa", "why")
    h = {"x-dispatcher-key": tokens.dispatcher_key(SECRET)}
    answer = f"/proving/links/{asked['id']}/answer"
    # An agent's proxy key opens nothing here.
    for headers in ({}, {"x-dispatcher-key": tokens.proxy_key(SECRET, "assistant")}):
        assert c.post(answer, json={"answer": "allow"}, headers=headers).status_code == 401
        assert c.get("/proving/links", params={"runs": "aaaaaaaaaaaa"}, headers=headers).status_code == 401
    assert forwarders(s.docker) == []

    [waiting] = c.get("/proving", headers=h).json()["link_requests"]
    assert waiting["subject"] == "abs -> glances:61208" and waiting["detail"]["guarded"] is True
    assert c.get("/proving/stacks/abs", headers=h).json()["links"][0]["id"] == asked["id"]
    assert c.get("/proving/links", params={"runs": "aaaaaaaaaaaa,bbbbbbbbbbbb"}, headers=h).json()["links"][0][
        "state"] == "waiting"
    assert c.get("/proving/links", params={"runs": "cccccccccccc"}, headers=h).json() == {"links": []}
    assert c.get("/proving/links", params={"runs": "x; DROP"}, headers=h).status_code == 422
    assert c.post(answer, json={"answer": "maybe"}, headers=h).status_code == 422
    ok = c.post(answer, json={"answer": "allow", "by": "Chris"}, headers=h)
    assert ok.json() == {"ok": True, "detail": "abs can reach glances:61208 now, at glances:61208."}
    assert s.links.of("abs")[0]["by"] == "Chris (dashboard)" and forwarders(s.docker) == ["glances:61208"]
    assert c.get("/proving", headers=h).json()["stacks"][0]["links"][0]["target"] == "glances"
    assert c.post(answer, json={"answer": "block", "by": "Chris"}, headers=h).status_code == 200
    assert forwarders(s.docker) == []
    assert c.post("/proving/links/999/answer", json={"answer": "allow"}, headers=h).status_code == 409
    # Taken down from the dashboard: its links go with it.
    c.post(answer, json={"answer": "allow"}, headers=h)
    assert c.post("/proving/stacks/abs/down", headers=h, json={}).status_code == 200
    assert s.plog.rows == [] and read_list(s.list) == []


# ── the dispatcher: a run's links, and answering one as a permission ─────


def link_row(link_id=4, state="waiting", run_id="aaaaaaaaaaaa"):
    return view({"id": link_id, "stack": "abs", "target": "youtube-rss", "port": 8000, "state": state,
                 "requested_by": "agent:assistant", "run_id": run_id, "reason": "To import a feed.", "info": {},
                 "requested_at": "2026-12-12T00:00:00+00:00", "answered_by": None, "answered_at": None})


def test_the_dispatcher_relays_a_links_answer_and_nothing_else_about_links():
    from dispatcher.main import create_app

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    c = TestClient(create_app(dispatcher=object(), secret="x", runs_token="t0k",
                              brokers_transport=httpx.MockTransport(handler), broker_secret=SECRET))
    auth = {"Authorization": "Bearer t0k"}
    assert c.post("/proving/links/4/answer", json={"answer": "allow"}).status_code == 401
    assert c.post("/proving/links/4/answer", json={"answer": "allow", "by": "Chris"}, headers=auth).status_code == 200
    assert seen[-1].url.path == "/proving/links/4/answer" and json.loads(seen[-1].content)["by"] == "Chris"
    n = len(seen)
    for method, path in (("get", "/proving/links/4/answer"), ("get", "/proving/links"), ("post", "/proving/links"),
                         ("post", "/proving/links/x/answer"), ("post", "/proving/links/4/answer/more")):
        assert getattr(c, method)(path, headers=auth).status_code == 404
    assert len(seen) == n


DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


def test_a_runs_links_and_answering_one_from_its_conversation(tmp_path):
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    from dispatcher.jobs import JobResult
    from dispatcher.main import create_app
    from dispatcher.sessions import SessionFiles
    from test_dispatcher import SECRET as WEBHOOK, make

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("Asked for a link.", False, 1, 0.01, session_id="c1", state=b"WS")
    run, _, _ = d.accept_manual("test", "Try audiobookshelf", "chris")
    asyncio.run(d.handle_manual(run, "Try audiobookshelf"))
    other, _, _ = d.accept_manual("test", "Something else", "chris")
    asyncio.run(d.handle_manual(other, "Something else"))
    # The test agent may ask for links (a proving grant).
    profile = d.cfg.profiles["test"]
    d.cfg.profiles["test"] = dataclasses_replace_brokers(profile)

    rows = {4: link_row(4, run_id=run.id), 5: link_row(5, run_id="ffffffffffff")}
    rows[5]["subject"] = "theirs -> freshrss:80"
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-dispatcher-key"] == tokens.dispatcher_key(SECRET)
        if request.url.path == "/proving/links":
            wanted = request.url.params["runs"].split(",")
            return httpx.Response(200, json={"links": [ln for ln in rows.values()
                                                       if ln["detail"]["run_id"] in wanted]})
        posts.append((request.url.path, json.loads(request.content)))
        link_id = int(request.url.path.split("/")[3])
        rows[link_id]["state"] = "allowed" if posts[-1][1]["answer"] == "allow" else "blocked"
        rows[link_id]["by"] = posts[-1][1]["by"]
        return httpx.Response(200, json={"ok": True, "detail": "abs can reach youtube-rss:8000 now."})

    with TestClient(create_app(d, WEBHOOK, runs_token="t0k", brokers_transport=httpx.MockTransport(handler),
                               broker_secret=SECRET)) as c:
        auth = {"Authorization": "Bearer t0k"}
        assert d.permissions.names() == ["action", "link", "site"]
        assert [ln["id"] for ln in c.get(f"/runs/{run.id}", headers=auth).json()["links"]] == [4]
        body = c.get(f"/sessions/{run.session_id}", headers=auth).json()
        assert [ln["subject"] for ln in body["links"]] == ["abs -> youtube-rss:8000"]
        assert body["permissions"] == []  # nothing answered yet
        url = f"/sessions/{run.session_id}/permissions"

        def post(session_url=url, **kw):
            return c.post(session_url, json={"kind": "link", **kw}, headers=auth)

        # Only a link this conversation asked for, written as a link.
        assert post(subject="theirs -> freshrss:80", answer="allow").status_code == 404
        assert post(f"/sessions/{other.session_id}/permissions", subject="abs -> youtube-rss:8000",
                    answer="allow").status_code == 404
        assert post(subject="rm -rf", answer="allow").status_code == 404
        assert posts == []
        ok = post(subject="abs  ->  youtube-rss:8000", answer="allow", by="chris")
        assert ok.json() == {"ok": True, "detail": "abs can reach youtube-rss:8000 now.", "run": None}
        assert posts == [("/proving/links/4/answer", {"answer": "allow", "by": "chris"})]
        answered = c.get(f"/sessions/{run.session_id}", headers=auth).json()["permissions"]
        assert answered == [{"kind": "link", "subject": "abs -> youtube-rss:8000", "state": "allowed",
                             "since": "2026-12-12T00:00:00+00:00", "until": None, "by": "chris"}]
        assert post(subject="abs -> youtube-rss:8000", answer="block", by="chris").status_code == 200
        assert posts[-1] == ("/proving/links/4/answer", {"answer": "block", "by": "chris"})
        # Allowed with continue once the run is over: the conversation carries on, knowing where to connect.
        go = post(subject="abs -> youtube-rss:8000", answer="allow", by="chris", **{"continue": True}).json()
        assert d.store.get(go["run"]).request == (
            "abs -> youtube-rss:8000 is allowed now: connect to youtube-rss:8000. Carry on from where you stopped.")


def dataclasses_replace_brokers(profile):
    """The profile with a proving grant."""
    import dataclasses

    from dispatcher.config import ProvingGrant

    fields = {f.name for f in dataclasses.fields(ProvingGrant)}
    grant = ProvingGrant(**{k: v for k, v in {"allow": (), "max_stacks": 3, "ttl_days": 7}.items() if k in fields})
    return dataclasses.replace(profile, brokers=profile.brokers.replace(proving=grant))


# ── Postgres, as the brokers' role ───────────────────────────────────────


def test_link_rows_in_postgres_as_the_brokers_role():
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    import psycopg

    from dispatcher.brokers.proving_log import ProvingLog
    from dispatcher.store import SCHEMA

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'claude_brokers'").fetchone():
            pytest.skip("no claude_brokers role in the test database")
        conn.execute("DROP TABLE IF EXISTS proving_links")
        conn.execute(SCHEMA)
    plog = ProvingLog(psycopg.conninfo.make_conninfo(DATABASE_URL, user="claude_brokers"))
    a = plog.link_request("abs", "youtube-rss", 8000, "agent:assistant", "aaaaaaaaaaaa", "why " * 300,
                          {"image": "x", "guarded": True})
    assert a["state"] == "waiting" and a["answered_by"] is None and len(a["reason"]) == 500
    assert a["info"] == {"image": "x", "guarded": True}
    # Asking again returns the row as it is.
    assert plog.link_request("abs", "youtube-rss", 8000, "agent:ops", "bbbbbbbbbbbb", "other", {})["id"] == a["id"]
    b = plog.link_request("other", "jellyfin", 8096, "cli", None, "", {}, state="allowed")
    assert b["state"] == "allowed" and b["answered_by"] == "cli" and b["answered_at"]
    assert [r["id"] for r in plog.links()] == [a["id"], b["id"]]
    assert [r["id"] for r in plog.links(run_ids=["aaaaaaaaaaaa", "zzzzzzzzzzzz"])] == [a["id"]]
    assert plog.links(run_ids=[]) == [] and [r["id"] for r in plog.links(state="allowed")] == [b["id"]]
    assert plog.links("abs", state="allowed") == []
    done = plog.link_answer(a["id"], "allowed", "Chris (dashboard)")
    assert done["state"] == "allowed" and done["answered_by"] == "Chris (dashboard)" and done["answered_at"]
    assert plog.link(a["id"])["state"] == "allowed" and plog.link(10**9) is None
    assert plog.link_answer(10**9, "allowed", "x") is None
    assert plog.links_keep({"other"}) == 1 and [r["stack"] for r in plog.links()] == ["other"]
    assert plog.links_keep(set()) == 1 and plog.links() == []
    assert view(b)["subject"] == "other -> jellyfin:8096"
