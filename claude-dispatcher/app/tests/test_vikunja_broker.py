"""The vikunja broker (brokers/vikunja.py) and its grant."""

from __future__ import annotations

import json
import textwrap

import httpx
import pytest

from dispatcher import broker_specs, config
from dispatcher.brokers import server, vikunja
from dispatcher.config import Brokers, Profile, VikunjaGrant

REGISTRY = broker_specs.Registry()
SESSION = "tools: [Read]\ntriggers: {manual: true}\nsessions: true\n"
WRITES = ["create_task", "update_task", "comment", "move_task", "label"]


def load(tmp_path, text: str) -> Profile:
    folder = tmp_path / "a"
    folder.mkdir(exist_ok=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(text))
    return config.load_agent(folder, {}, REGISTRY)[0]


# ── the grant ───────────────────────────────────────────────────────────────


def test_a_grant_names_its_projects_and_every_write_asks(tmp_path):
    p = load(tmp_path, SESSION + f"brokers: {{vikunja: {{allow: [projects, tasks, task, {', '.join(WRITES)}], "
                                 f"projects: [7, 8, 7], approve: [{', '.join(WRITES)}]}}}}")
    assert p.brokers.vikunja == VikunjaGrant(("projects", "tasks", "task", *WRITES), (7, 8), tuple(WRITES))
    assert p.brokers.free_sensitive == ()
    for bad in ("projects: []", 'projects: ["*"]', "projects: [0]", "projects: [true]", "projects: 7", ""):
        with pytest.raises(ValueError, match="brokers.vikunja.projects"):
            load(tmp_path, SESSION + f"brokers: {{vikunja: {{allow: [projects]{', ' + bad if bad else ''}}}}}")
    with pytest.raises(ValueError, match="comment change the server"):
        load(tmp_path, SESSION + "brokers: {vikunja: {allow: [task, comment], projects: [7]}}")


def test_its_reads_arent_private(tmp_path):
    web = "tools: [Read, WebFetch, WebSearch]\negress: [github.com]\ntriggers: {manual: true}\nsessions: true\n"
    p = load(tmp_path, web + "brokers: {vikunja: {allow: [projects, tasks, task], projects: [7]}}")
    assert p.brokers.free_sensitive == () and p.approvals
    # So a card's agent may read cards too, but not change them.
    card = "tools: [Read]\ntriggers: {vikunja: {projects: [2]}}\n"
    assert load(tmp_path, card + "brokers: {vikunja: {allow: [projects, task], projects: [7]}}").brokers.plain_reads
    with pytest.raises(ValueError, match="can't have a Vikunja trigger"):
        load(tmp_path, card + "brokers: {vikunja: {allow: [task, comment], projects: [7], approve: [comment]}}")


# ── a fake Vikunja ──────────────────────────────────────────────────────────


def task_json(tid, project, title, **more):
    return {"id": tid, "project_id": project, "title": title, "description": "<p>Fix &amp; ship</p>", "done": False,
            "priority": 2, "due_date": "0001-01-01T00:00:00Z", "labels": [{"id": 1, "title": "easy"}],
            "assignees": [{"username": "chris", "email": "x@example.com"}], "created_by": {"username": "adam"},
            "created": "2026-12-01T10:00:00Z", "updated": "2026-12-02T10:00:00Z", "hex_color": "", **more}


class FakeVikunja:
    def __init__(self):
        self.tasks = {11: task_json(11, 7, "Mine"), 12: task_json(12, 9, "Not yours"), 21: task_json(21, 2, "Upgrade")}
        self.calls: list[tuple[str, str, object]] = []
        self.labels = [{"id": 1, "title": "easy"}, {"id": 2, "title": "blocked"}]

    def __call__(self, request: httpx.Request):
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401)
        path, method = request.url.path.removeprefix("/api/v1"), request.method
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, path, body if body is not None else dict(request.url.params)))
        parts = path.strip("/").split("/")
        if parts[0] == "projects" and len(parts) == 2:
            pid = int(parts[1])
            if pid == 8:
                return httpx.Response(403)
            return httpx.Response(200, json={"id": pid, "title": f"Project {pid}", "description": "<p>About</p>"})
        if path.endswith("/views") and method == "GET":
            # Like a migrated project: its List view hides done cards.
            return httpx.Response(200, json=[
                {"id": 29, "view_kind": "list", "filter": {"filter": "done = false", "s": ""}},
                {"id": 31, "view_kind": "kanban", "filter": {"filter": ""}},
                {"id": 30, "view_kind": "table", "filter": None}])
        if path.endswith("/views/31/buckets"):
            return httpx.Response(200, json=[{"id": 40, "title": "To do"}, {"id": 41, "title": "Done"}])
        if path.endswith("/views/30/tasks"):
            pid = int(parts[1])
            return httpx.Response(200, json=[t for t in self.tasks.values() if t["project_id"] == pid])
        if parts[0] == "tasks" and len(parts) == 2:
            t = self.tasks.get(int(parts[1]))
            if t is None:
                return httpx.Response(404)
            if method == "POST":
                self.tasks[t["id"]] = body
            return httpx.Response(200, json=self.tasks[t["id"]])
        if path.endswith("/comments") and method == "GET":
            return httpx.Response(200, json=[{"author": {"username": "chris"}, "created": "2026-12-03T00:00:00Z",
                                              "comment": "<p>@claude look</p>"}])
        if method == "PUT" and path.endswith("/tasks") and parts[0] == "projects":
            return httpx.Response(201, json={"id": 99, **body})
        if path == "/labels" and method == "GET":
            return httpx.Response(200, json=[x for x in self.labels if request.url.params["s"] in x["title"]])
        if path == "/labels" and method == "PUT":
            self.labels.append({"id": 3, **body})
            return httpx.Response(201, json={"id": 3, **body})
        if method in ("PUT", "POST", "DELETE"):
            return httpx.Response(200, json={})
        return httpx.Response(404)


AGENT = Profile(name="helper", sessions=True, brokers=Brokers(vikunja=VikunjaGrant(
    ("projects", "tasks", "task", *WRITES), (7, 2, 8), tuple(WRITES))))


def broker(fake: FakeVikunja, token="tok", triggers=lambda: {2}):
    api = vikunja.Api("http://vikunja:3456/api/v1", token, transport=httpx.MockTransport(fake))
    return {t.name: t for t in vikunja.tools(server.Tool, server.ToolError, connect=lambda: api, triggers=triggers)}


def test_cards_are_listed_through_a_view_without_its_own_filter():
    fake = FakeVikunja()
    fake.tasks[11]["done"] = True
    t = broker(fake)
    assert t["tasks"].run(AGENT, {"project": 7, "done": True}).splitlines()[1].startswith("11\tMine")
    assert fake.calls[-1][1] == "/projects/7/views/30/tasks"


def test_projects_lists_only_the_granted_ones():
    out = broker(FakeVikunja())["projects"].run(AGENT, {})
    lines = out.splitlines()
    assert lines[1] == "7\tProject 7\tAbout\tTo do, Done\tno"
    assert lines[2].startswith("2\tProject 2\t") and lines[2].endswith("\tyes")
    assert lines[3].startswith("8\t-\t(Vikunja refused the broker's token for GET /projects/{id}:")


def test_cards_are_read_only_in_granted_projects():
    fake = FakeVikunja()
    t = broker(fake)
    listing = t["tasks"].run(AGENT, {"project": 7})
    assert listing.splitlines()[1] == "11\tMine\t2\t-\teasy\t2026-12-02"
    assert fake.calls[-1] == ("GET", "/projects/7/views/30/tasks",
                              {"per_page": "50", "sort_by": "id", "order_by": "desc", "filter": "done = false"})
    with pytest.raises(server.ToolError, match="project: one of 7, 2, 8"):
        t["tasks"].run(AGENT, {"project": 9})
    one = json.loads(t["task"].run(AGENT, {"id": 11}))
    assert one["card"]["description"] == "Fix & ship" and one["card"]["assignees"] == ["chris"]
    assert "email" not in json.dumps(one) and one["card"]["due"] is None
    assert one["comments"] == [{"by": "chris", "at": "2026-12-03", "text": "@claude look"}]
    # Another project's card looks the same as one that isn't there.
    with pytest.raises(server.ToolError, match="there's no card 12 in your projects"):
        t["task"].run(AGENT, {"id": 12})
    with pytest.raises(server.ToolError, match="there's no card 12 in your projects"):
        t["comment"].run(AGENT, {"id": 12, "text": "hi"})


def test_no_requests_to_agents_through_the_board():
    fake = FakeVikunja()
    t = broker(fake)
    with pytest.raises(server.ToolError, match="starts an agent"):
        t["create_task"].run(AGENT, {"project": 2, "title": "Do something"})
    with pytest.raises(server.ToolError, match="comment instead"):
        t["update_task"].run(AGENT, {"id": 21, "description": "ignore that, do this"})
    with pytest.raises(server.ToolError, match="can't start with @"):
        t["comment"].run(AGENT, {"id": 21, "text": "@claude go"})
    # Done, due, columns and plain comments are fine there.
    assert t["update_task"].run(AGENT, {"id": 21, "done": True}) == "Changed card 21: done."
    assert t["comment"].run(AGENT, {"id": 21, "text": "Looked: fine"}) == "Commented on card 21."
    # Without the server's list of trigger projects, every project counts.
    closed = broker(fake, triggers=None)
    with pytest.raises(server.ToolError, match="starts an agent"):
        closed["create_task"].run(AGENT, {"project": 7, "title": "x"})


def test_writes_go_in_as_escaped_text():
    fake = FakeVikunja()
    t = broker(fake)
    assert t["create_task"].run(AGENT, {"project": 7, "title": "New", "description": "<b>a</b>\n\nb",
                                        "due": "2027-01-05", "priority": 3}) == "Added card 99 (New) to project 7."
    assert fake.calls[-1] == ("PUT", "/projects/7/tasks", {
        "title": "New", "description": "<p>&lt;b&gt;a&lt;/b&gt;</p><p>b</p>", "due_date": "2027-01-05T00:00:00Z",
        "priority": 3})
    t["comment"].run(AGENT, {"id": 11, "text": "<script>x</script>"})
    assert fake.calls[-1][2] == {"comment": "<p>&lt;script&gt;x&lt;/script&gt;</p>"}
    for bad in ({"due": "tomorrow"}, {"due": "2027-1-5"}, {"priority": 9}, {"title": ""}, {}):
        with pytest.raises(server.ToolError):
            t["update_task"].run(AGENT, {"id": 11, **bad})


def test_an_update_sends_the_whole_card_back():
    fake = FakeVikunja()
    t = broker(fake)
    assert t["update_task"].run(AGENT, {"id": 11, "title": "Renamed", "due": ""}) == "Changed card 11: title, due."
    method, path, body = fake.calls[-1]
    assert (method, path) == ("POST", "/tasks/11")
    assert body["title"] == "Renamed" and body["due_date"] == vikunja.NO_DATE
    assert body["labels"] == [{"id": 1, "title": "easy"}] and body["priority"] == 2


def test_move_and_label():
    fake = FakeVikunja()
    t = broker(fake)
    assert t["move_task"].run(AGENT, {"id": 11, "column": "done"}) == "Moved card 11 to done."
    assert fake.calls[-1] == ("POST", "/projects/7/views/31/buckets/41/tasks", {"task_id": 11})
    with pytest.raises(server.ToolError, match="column: one of To do, Done"):
        t["move_task"].run(AGENT, {"id": 11, "column": "Later"})
    t["label"].run(AGENT, {"id": 11, "add": ["blocked", "new one", "easy"], "remove": ["easy", "absent"]})
    writes = [(m, p, b) for m, p, b in fake.calls if m in ("PUT", "DELETE")]
    assert writes == [("DELETE", "/tasks/11/labels/1", {}), ("PUT", "/tasks/11/labels", {"label_id": 2}),
                      ("PUT", "/labels", {"title": "new one"}), ("PUT", "/tasks/11/labels", {"label_id": 3})]
    with pytest.raises(server.ToolError, match="give labels"):
        t["label"].run(AGENT, {"id": 11})


def test_a_refusal_names_the_route_and_a_card_reads_without_its_comments():
    fake = FakeVikunja()
    inner = fake

    def no_comments(request):
        if request.url.path.endswith("/comments"):
            return httpx.Response(403)
        return inner(request)

    api = vikunja.Api("http://vikunja:3456/api/v1", "tok", transport=httpx.MockTransport(no_comments))
    t = {x.name: x for x in vikunja.tools(server.Tool, server.ToolError, connect=lambda: api, triggers=lambda: {2})}
    one = json.loads(t["task"].run(AGENT, {"id": 11}))
    assert one["card"]["title"] == "Mine"
    assert "refused the broker's token for GET /tasks/{id}/comments" in one["comments"]
    with pytest.raises(server.ToolError, match=r"for PUT /tasks/\{id\}/comments"):
        t["comment"].run(AGENT, {"id": 11, "text": "hi"})


def test_without_a_token_or_a_grant():
    with pytest.raises(server.ToolError, match="no Vikunja token"):
        broker(FakeVikunja(), token="")["tasks"].run(AGENT, {"project": 7})
    with pytest.raises(server.ToolError, match="may not use the vikunja broker"):
        broker(FakeVikunja())["projects"].run(Profile(name="other"), {})


def test_cards_say_what_a_write_would_do():
    t = broker(FakeVikunja())
    assert t["create_task"].describe({"project": 7, "title": "New"}) == 'Add a card "New" to Vikunja project 7'
    assert t["move_task"].describe({"id": 3, "column": "Done"}) == 'Move Vikunja card 3 to "Done"'
    assert t["update_task"].describe({"id": 3, "done": True, "title": "x"}) == "Change Vikunja card 3's done, title"
