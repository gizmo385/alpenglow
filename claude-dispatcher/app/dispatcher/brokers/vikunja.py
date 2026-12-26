"""The Vikunja broker: read the board's cards, and add, change, comment on,
move and label one once a person says yes.

It calls Vikunja's REST API with an API token of its own (VIKUNJA_TOKEN in
.brokers_env), not the dispatcher's, over ``claude-brokers-vikunja``, a
network only the brokers and Vikunja share (../vikunja/compose.yaml creates
it). Make the token for a Vikunja bot user of its own that only the projects
agents may use are shared with: Vikunja then refuses the rest whatever the
broker does, the same second lock the other brokers have.

What an agent may touch is the projects its grant names
(``brokers.vikunja.projects``, ids, no wildcard): every call checks the
card's project against it. What it gets is curated: a card's title, text,
state, dates, labels, assignees by username, and its comments as plain
text, never attachments, reminders, share links or webhooks. Card text is
written by people and by agents from release notes and web pages, so the
reads are sensitive tools and come back labelled untrusted.

A card in a project that starts an agent (an agent's
``triggers.vikunja.projects``) is a request to that agent, written by the
person who made it. So in those projects the broker never creates a card or
changes a card's title or text, and no comment it posts starts with ``@``:
one agent can't start another through the board (the brokers review, L2).
Comments, state, dates, columns and labels there are still fine.

Every write goes in as escaped text (dispatcher/vikunja.py ``to_html``),
never as markup, and is an action (actions.py; broker_specs.py marks them).
There's no delete.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import date

import httpx

from ..config import Profile
from ..vikunja import to_html
from ..webhook import html_to_text

TIMEOUT = 15
TITLE_MAX = 250
TEXT_MAX = 900  # under actions.ARGS_SHOWN_MAX, so the whole of it fits a card
COMMENTS_SHOWN = 20
LABEL = re.compile(r"[^\x00-\x1f]{1,60}")
# What Vikunja means by "no due date".
NO_DATE = "0001-01-01T00:00:00Z"

# The projects that start an agent: the brokers' server sets it to read its
# current Config (agents/ can be reloaded). Unset, every project counts as
# one, so nothing that would be a request is written.
TRIGGER_PROJECTS: Callable[[], set[int]] | None = None


class VikunjaError(Exception):
    pass


class Api:
    """Vikunja's REST API with the broker's token."""

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        self.url, self.token, self.transport = url.rstrip("/"), token, transport

    def call(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None):
        if not self.token:
            raise VikunjaError("the broker has no Vikunja token (VIKUNJA_TOKEN)")
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT) as c:
                resp = c.request(method, f"{self.url}{path}", params=params, json=body,
                                 headers={"authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as err:
            raise VikunjaError(f"couldn't reach Vikunja: {type(err).__name__}") from err
        if resp.status_code in (401, 403):
            # Which route, so a person can tell which token permission is missing.
            route = re.sub(r"/\d+", "/{id}", path)
            raise VikunjaError(f"Vikunja refused the broker's token for {method} {route}: is the project shared "
                               "with its user, and does the token have this permission?")
        if resp.status_code == 404:
            raise VikunjaError("Vikunja has no such thing (or doesn't share it with the broker's user)")
        if resp.status_code >= 400:
            # Not Vikunja's message: it can echo what was sent.
            raise VikunjaError(f"Vikunja refused the call ({resp.status_code})")
        return resp.json() if resp.content else None


def api() -> Api:
    return Api(os.environ.get("VIKUNJA_URL", "http://vikunja:3456/api/v1"), os.environ.get("VIKUNJA_TOKEN", ""))


def _day(value) -> str | None:
    """A Vikunja timestamp as YYYY-MM-DD, or None for its zero date."""
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return None
    return value[:10]


def _names(items, key: str) -> list[str]:
    return [str(i.get(key)) for i in (items or []) if isinstance(i, dict) and i.get(key)]


def shown(task: dict) -> dict:
    return {
        "id": task.get("id"),
        "project": task.get("project_id"),
        "title": task.get("title"),
        "done": bool(task.get("done")),
        "description": html_to_text(task.get("description")),
        "priority": task.get("priority") or 0,
        "due": _day(task.get("due_date")),
        "labels": _names(task.get("labels"), "title"),
        "assignees": _names(task.get("assignees"), "username"),
        "created_by": (task.get("created_by") or {}).get("username"),
        "created": _day(task.get("created")),
        "updated": _day(task.get("updated")),
    }


def tools(Tool, ToolError, connect: Callable[[], Api] = api,  # noqa: N803
          triggers: Callable[[], set[int]] | None = None) -> list:
    """``triggers``: the projects that start an agent (the server passes a
    function over its current Config)."""

    def run(fn):
        def go(profile: Profile, args: dict) -> str:
            grant = profile.brokers.vikunja
            if grant is None:
                raise ToolError(f"{profile.name} may not use the vikunja broker")
            try:
                return fn(connect(), grant.projects, args)
            except VikunjaError as err:
                raise ToolError(str(err)) from err
        return go

    def starts_agent(project: int) -> bool:
        source = triggers or TRIGGER_PROJECTS
        return source is None or project in source()

    def positive(args: dict, key: str, what: str) -> int:
        v = args.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ToolError(f"{key}: {what}")
        return v

    def project_arg(args: dict, projects: tuple[int, ...]) -> int:
        p = positive(args, "project", "the project's id, as `projects` lists it")
        if p not in projects:
            raise ToolError(f"project: one of {', '.join(map(str, projects))}")
        return p

    def card(v: Api, projects: tuple[int, ...], args: dict) -> dict:
        tid = positive(args, "id", "the card's id, as `tasks` lists it")
        task = v.call("GET", f"/tasks/{tid}") or {}
        if task.get("project_id") not in projects:
            # The same answer as a card that isn't there: no probing other
            # projects' ids.
            raise ToolError(f"there's no card {tid} in your projects")
        return task

    def text(args: dict, key: str, most: int, required: bool = False) -> str | None:
        v = args.get(key)
        if v is None and not required:
            return None
        if not isinstance(v, str) or (required and not v.strip()):
            raise ToolError(f"{key}: some text")
        if len(v) > most:
            raise ToolError(f"{key}: at most {most} characters")
        return v.strip()

    def due(args: dict) -> str | None:
        if "due" not in args:
            return None
        v = args["due"]
        if v == "":
            return NO_DATE
        try:
            if isinstance(v, str) and len(v) == 10:
                return date.fromisoformat(v).isoformat() + "T00:00:00Z"
        except ValueError:
            pass
        raise ToolError('due: a date, YYYY-MM-DD, or "" for none')

    def priority(args: dict) -> int | None:
        if "priority" not in args:
            return None
        v = args["priority"]
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 5:
            raise ToolError("priority: 0 (unset) to 5 (do now)")
        return v

    def kanban(v: Api, project: int) -> tuple[int, dict[str, int]] | None:
        view = next((x for x in v.call("GET", f"/projects/{project}/views") or []
                     if x.get("view_kind") == "kanban"), None)
        if view is None:
            return None
        buckets = v.call("GET", f"/projects/{project}/views/{view['id']}/buckets") or []
        return view["id"], {str(b.get("title")): b["id"] for b in buckets}

    def unfiltered(views: list) -> dict | None:
        """A table or list view with no filter of its own. A project's List
        view often has ``done = false`` (Vikunja gives migrated projects
        one), which would hide finished cards whatever we ask for."""
        def own_filter(x: dict) -> str:
            f = x.get("filter")
            return str((f.get("filter") if isinstance(f, dict) else f) or "").strip()
        for kind in ("table", "list"):
            for x in views:
                if x.get("view_kind") == kind and not own_filter(x):
                    return x
        return None

    # ── reads ───────────────────────────────────────────────────────────

    def projects(v: Api, granted: tuple[int, ...], args: dict) -> str:
        rows = []
        for pid in granted:
            try:
                p = v.call("GET", f"/projects/{pid}") or {}
                board = kanban(v, pid)
            except VikunjaError as err:
                rows.append(f"{pid}\t-\t({err})\t-\t-")
                continue
            columns = ", ".join(board[1]) if board else "no Kanban view"
            rows.append("\t".join([str(pid), str(p.get("title") or "-"),
                                   html_to_text(p.get("description"))[:200].replace("\n", " ") or "-", columns,
                                   "yes" if starts_agent(pid) else "no"]))
        return "id\ttitle\tdescription\tcolumns\tstarts an agent\n" + "\n".join(rows)

    def tasks(v: Api, granted: tuple[int, ...], args: dict) -> str:
        pid = project_arg(args, granted)
        done = args.get("done", False)
        if not isinstance(done, bool):
            raise ToolError("done: true for finished cards, false (the default) for open ones")
        limit = args.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ToolError("limit: 1 to 100")
        search = text(args, "search", 100)
        view = unfiltered(v.call("GET", f"/projects/{pid}/views") or [])
        if view is None:
            raise ToolError(f"project {pid} has no table or list view without a filter to read its cards from")
        # Vikunja takes a search or a filter, not both: with a search, done
        # is checked here.
        params = {"per_page": 100 if search else limit, "sort_by": "id", "order_by": "desc"}
        if search:
            params["s"] = search
        else:
            params["filter"] = f"done = {'true' if done else 'false'}"
        found = [t for t in v.call("GET", f"/projects/{pid}/views/{view['id']}/tasks", params=params) or []
                 if isinstance(t, dict) and bool(t.get("done")) == done and t.get("project_id", pid) == pid][:limit]
        if not found:
            return f"No {'finished' if done else 'open'} cards in project {pid}" + (
                f" matching {json.dumps(search)}." if search else ".")
        rows = ["\t".join([str(t.get("id")), str(t.get("title")), str(t.get("priority") or 0),
                           _day(t.get("due_date")) or "-", ", ".join(_names(t.get("labels"), "title")) or "-",
                           _day(t.get("updated")) or "-"]) for t in found]
        return "id\ttitle\tpriority\tdue\tlabels\tupdated\n" + "\n".join(rows)

    def task(v: Api, granted: tuple[int, ...], args: dict) -> str:
        t = card(v, granted, args)
        try:
            comments = v.call("GET", f"/tasks/{t['id']}/comments", params={"order_by": "desc"}) or []
        except VikunjaError as err:
            # The card is still worth having without them.
            return json.dumps({"card": shown(t), "comments": f"couldn't read them: {err}"}, indent=1, default=str)
        recent = [{"by": (c.get("author") or {}).get("username"), "at": _day(c.get("created")),
                   "text": html_to_text(c.get("comment"))} for c in comments[:COMMENTS_SHOWN]][::-1]
        return json.dumps({"card": shown(t), "comments": recent}, indent=1, default=str)

    # ── writes (each one an action) ─────────────────────────────────────

    def create_task(v: Api, granted: tuple[int, ...], args: dict) -> str:
        pid = project_arg(args, granted)
        if starts_agent(pid):
            raise ToolError(f"project {pid} starts an agent, so a new card there would be a request to it: only "
                            "people add cards there")
        body: dict = {"title": text(args, "title", TITLE_MAX, required=True)}
        if (d := text(args, "description", TEXT_MAX)) is not None:
            body["description"] = to_html(d)
        if (d := due(args)) is not None:
            body["due_date"] = d
        if (p := priority(args)) is not None:
            body["priority"] = p
        made = v.call("PUT", f"/projects/{pid}/tasks", body=body) or {}
        return f"Added card {made.get('id')} ({body['title']}) to project {pid}."

    def update_task(v: Api, granted: tuple[int, ...], args: dict) -> str:
        t = card(v, granted, args)
        change: dict = {}
        if (title := text(args, "title", TITLE_MAX)) is not None:
            if not title:
                raise ToolError("title: some text")
            change["title"] = title
        if (d := text(args, "description", TEXT_MAX)) is not None:
            change["description"] = to_html(d)
        if "done" in args:
            if not isinstance(args["done"], bool):
                raise ToolError("done: true or false")
            change["done"] = args["done"]
        if (d := due(args)) is not None:
            change["due_date"] = d
        if (p := priority(args)) is not None:
            change["priority"] = p
        if not change:
            raise ToolError("nothing to change: give one or more of title, description, done, due, priority")
        if {"title", "description"} & set(change) and starts_agent(t["project_id"]):
            raise ToolError(f"card {t['id']} is in a project that starts an agent, where its title and text are "
                            "a person's request: comment instead")
        # Vikunja's update replaces the whole card: send it back whole.
        v.call("POST", f"/tasks/{t['id']}", body={**t, **change})
        said = [k if k != "due_date" else "due" for k in change]
        return f"Changed card {t['id']}: {', '.join(said)}."

    def comment(v: Api, granted: tuple[int, ...], args: dict) -> str:
        t = card(v, granted, args)
        body = text(args, "text", TEXT_MAX, required=True)
        if body.startswith("@"):
            raise ToolError("text: a comment can't start with @ (that's how a person asks an agent)")
        v.call("PUT", f"/tasks/{t['id']}/comments", body={"comment": to_html(body)})
        return f"Commented on card {t['id']}."

    def move_task(v: Api, granted: tuple[int, ...], args: dict) -> str:
        t = card(v, granted, args)
        column = text(args, "column", 100, required=True)
        board = kanban(v, t["project_id"])
        if board is None:
            raise ToolError(f"project {t['project_id']} has no Kanban view")
        view_id, buckets = board
        bucket = next((b for name, b in buckets.items() if name.casefold() == column.casefold()), None)
        if bucket is None:
            raise ToolError(f"column: one of {', '.join(buckets)}")
        v.call("POST", f"/projects/{t['project_id']}/views/{view_id}/buckets/{bucket}/tasks",
               body={"task_id": t["id"]})
        return f"Moved card {t['id']} to {column}."

    def label(v: Api, granted: tuple[int, ...], args: dict) -> str:
        t = card(v, granted, args)
        add, remove = args.get("add") or [], args.get("remove") or []
        for key, titles in (("add", add), ("remove", remove)):
            if not isinstance(titles, list) or len(titles) > 10 or \
                    not all(isinstance(x, str) and LABEL.fullmatch(x) for x in titles):
                raise ToolError(f"{key}: up to 10 label names")
        if not add and not remove:
            raise ToolError("give labels to add, remove or both")
        have = {str(x.get("title")): x["id"] for x in (t.get("labels") or []) if isinstance(x, dict)}
        for title in remove:
            if title in have:
                v.call("DELETE", f"/tasks/{t['id']}/labels/{have[title]}")
        for title in add:
            if title in have:
                continue
            existing = next((x for x in v.call("GET", "/labels", params={"s": title}) or []
                             if x.get("title") == title), None)
            label_id = existing["id"] if existing else (v.call("PUT", "/labels", body={"title": title}) or {})["id"]
            v.call("PUT", f"/tasks/{t['id']}/labels", body={"label_id": label_id})
        return f"Labels on card {t['id']}: added {', '.join(add) or 'none'}; removed {', '.join(remove) or 'none'}."

    # ── schemas ─────────────────────────────────────────────────────────

    none = {"type": "object", "properties": {}, "additionalProperties": False}
    an_id = {"type": "integer", "minimum": 1}
    fields = {
        "title": {"type": "string", "maxLength": TITLE_MAX},
        "description": {"type": "string", "maxLength": TEXT_MAX, "description": "Plain text."},
        "due": {"type": "string", "description": 'YYYY-MM-DD, or "" to clear it.'},
        "priority": {"type": "integer", "minimum": 0, "maximum": 5, "description": "0 unset, 5 do now."},
    }

    def quoted(a: dict, key: str) -> str:
        return json.dumps(a.get(key))

    return [
        Tool("projects", "The Vikunja projects you may use: id, title, description, the Kanban columns, and "
             "whether a new card there starts an agent.", none, run(projects)),
        Tool("tasks", "A project's cards, newest first: id, title, priority, due date, labels, last change. Open "
             "ones unless done is true; search looks in titles and descriptions.",
             {"type": "object", "properties": {"project": an_id, "done": {"type": "boolean"},
                                               "search": {"type": "string", "maxLength": 100},
                                               "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
              "required": ["project"], "additionalProperties": False}, run(tasks)),
        Tool("task", f"One card: its text, state, dates, labels and assignees, and its last {COMMENTS_SHOWN} "
             "comments.", {"type": "object", "properties": {"id": an_id}, "required": ["id"],
                           "additionalProperties": False}, run(task)),
        Tool("create_task", "Add a card to a project. Not in a project that starts an agent.",
             {"type": "object", "properties": {"project": an_id, **fields}, "required": ["project", "title"],
              "additionalProperties": False}, run(create_task),
             lambda a: f"Add a card {quoted(a, 'title')} to Vikunja project {a.get('project')}"),
        Tool("update_task", "Change a card's title, description, done, due date or priority. In a project that "
             "starts an agent, only done, due and priority.",
             {"type": "object", "properties": {"id": an_id, **fields, "done": {"type": "boolean"}},
              "required": ["id"], "additionalProperties": False}, run(update_task),
             lambda a: f"Change Vikunja card {a.get('id')}'s " + ", ".join(sorted(k for k in a if k != "id"))),
        Tool("comment", "Comment on a card, as plain text. It can't start with @.",
             {"type": "object", "properties": {"id": an_id, "text": {"type": "string", "maxLength": TEXT_MAX}},
              "required": ["id", "text"], "additionalProperties": False}, run(comment),
             lambda a: f"Comment on Vikunja card {a.get('id')}"),
        Tool("move_task", "Move a card to another column of its project's Kanban view (`projects` lists them).",
             {"type": "object", "properties": {"id": an_id, "column": {"type": "string", "maxLength": 100}},
              "required": ["id", "column"], "additionalProperties": False}, run(move_task),
             lambda a: f"Move Vikunja card {a.get('id')} to {quoted(a, 'column')}"),
        Tool("label", "Add labels to a card and remove others, by name. A label that doesn't exist yet is "
             "created.",
             {"type": "object", "properties": {"id": an_id,
                                               "add": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
                                               "remove": {"type": "array", "items": {"type": "string"},
                                                          "maxItems": 10}},
              "required": ["id"], "additionalProperties": False}, run(label),
             lambda a: f"Label Vikunja card {a.get('id')}: add {a.get('add') or []}, remove {a.get('remove') or []}"),
    ]
