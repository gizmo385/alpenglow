"""Agents: the claude-dispatcher's agents and their runs, read-only.

The dispatcher (``/services/claude-dispatcher``) keeps every run in its run
table and serves it, with each agent's settings, at ``GET /agents``,
``GET /runs`` and ``GET /runs/{id}``. Those hold card text and Claude's
replies, so they need the dispatcher's ``RUNS_API_TOKEN``; the dashboard
reaches it over the ``board`` network with that token as
``CLAUDE_DISPATCHER_TOKEN`` and passes the answers on, in this API's
camelCase, to signed-in users:

- ``GET /api/agents``: agents, global limits and recent runs (filter with
  ``?agent=`` and ``?status=``).
- ``GET /api/agents/runs/{id}``: one run with Claude's reply, its steps so
  far (the timeline), its agent, a link to its Vikunja card and one to its
  logs in SigNoz.
- ``POST /api/agents/{name}/runs`` (admins, like every mutating route): start
  a run by hand with ``{"request": "..."}``, for agents whose ``agent.yaml``
  sets ``triggers.manual``. The signed-in user is sent as who asked. The
  dispatcher's daily limits apply; its refusals come back with their reason.
- ``POST /api/agents/sessions/{id}/pull-request`` (admins): open a draft
  pull request from a session's changes, or add them to the one it has.
- ``POST /api/agents/sessions/{id}/update-repo`` (admins): give a
  conversation a newer copy of its repo at its next message, with its
  changes so far merged onto it.
- ``POST /api/agents/sessions/{id}/permissions`` (admins): allow or keep
  blocked something the agent asked for, ``{"kind": "site", "subject":
  "pypi.org", "answer": "allow" | "block"}``, for that conversation only.
  The dispatcher knows the kinds and decides which agents may have them.
  ``.../sites`` and ``.../sites/block`` are the older, site-only spelling.

Without a token the routes answer ``{"enabled": false}``. Mock mode serves
fixtures.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import uuid
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import mock
from .integrations._common import env, env_url

log = logging.getLogger("alpenglow.agents")
router = APIRouter(prefix="/api/agents", tags=["agents"])

STATUSES = {"queued", "running", "done", "failed"}


def dispatcher_url() -> str:
    return env_url("CLAUDE_DISPATCHER_URL", "http://claude-dispatcher:8080")


def dispatcher_token() -> str:
    return env("CLAUDE_DISPATCHER_TOKEN")


def signoz_url() -> str:
    return env_url("SIGNOZ_PUBLIC_URL", "https://monitoring.acbc.house")


def vikunja_public_url() -> str | None:
    return env_url("VIKUNJA_PUBLIC_URL", "") or None


_CAMEL = re.compile(r"_([a-z])")


def camel(value):
    """snake_case keys to camelCase, all the way down."""
    if isinstance(value, dict):
        return {_CAMEL.sub(lambda m: m.group(1).upper(), k): camel(v) for k, v in value.items()}
    if isinstance(value, list):
        return [camel(v) for v in value]
    return value


def _ms(value: str | None) -> int | None:
    if not value:
        return None
    return int(dt.datetime.fromisoformat(value).timestamp() * 1000)


def signoz_logs_link(run: dict, session_runs: list[dict] | None = None) -> str:
    """SigNoz's Logs explorer filtered to one run (``job.id``), or to every run
    of its conversation, over the time they ran with five minutes either side."""
    runs = [r for r in session_runs or [] if re.fullmatch(r"[0-9a-f]{1,32}", str(r.get("id")))] or [run]
    ids = ", ".join(f"'{r['id']}'" for r in runs)
    expression = f"job.id IN ({ids})" if len(runs) > 1 else f"job.id = '{runs[0]['id']}'"
    query = {
        "queryType": "builder",
        "builder": {
            "queryData": [
                {
                    "dataSource": "logs",
                    "queryName": "A",
                    "aggregateOperator": "noop",
                    "aggregateAttribute": {"key": ""},
                    "filter": {"expression": expression},
                    "filters": {"items": [], "op": "AND"},
                    "expression": "A",
                    "disabled": False,
                    "orderBy": [{"columnName": "timestamp", "order": "asc"}],
                    "groupBy": [],
                    "having": [],
                    "stepInterval": 60,
                }
            ],
            "queryFormulas": [],
        },
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, ids)),
    }
    url = f"{signoz_url()}/logs/logs-explorer?compositeQuery={quote(json.dumps(query, separators=(',', ':')))}"
    now = int(dt.datetime.now(dt.UTC).timestamp() * 1000)
    starts = [_ms(r.get("started_at") or r.get("created_at")) for r in runs]
    start = min((t for t in starts if t), default=None)
    end = max(_ms(r.get("finished_at")) or now for r in runs)  # unfinished: up to now
    if start:
        pad = 5 * 60 * 1000
        url += f"&startTime={start - pad}&endTime={end + pad}"
    return url


def card_link(run: dict) -> str | None:
    base = vikunja_public_url()
    return f"{base}/tasks/{run['task_id']}" if base and run.get("task_id") else None


async def _call(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    token = dispatcher_token()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.request(
                method, f"{dispatcher_url()}{path}", params=params, json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as err:
        log.warning("claude-dispatcher unreachable: %s", err)
        raise HTTPException(status_code=502, detail="The claude-dispatcher isn't reachable.") from err
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=_detail(resp) or "Not found.")
    if resp.status_code in (403, 409, 422, 429):  # a refused run: say why
        raise HTTPException(status_code=resp.status_code, detail=_detail(resp) or "Refused.")
    if resp.status_code == 401:
        raise HTTPException(status_code=502, detail="The claude-dispatcher refused CLAUDE_DISPATCHER_TOKEN.")
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"The claude-dispatcher answered {resp.status_code}.")
    return resp.json()


def _detail(resp: httpx.Response) -> str | None:
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) else None


async def _get(path: str, params: dict | None = None) -> dict:
    return await _call("GET", path, params=params)


class StartRun(BaseModel):
    request: str
    # A session of an agent with `sessions: true` to reply in.
    session: str | None = None


@router.post("/{name}/runs", status_code=202)
async def start_run(name: str, body: StartRun, request: Request) -> dict:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        return {"id": "5a1b2c3d4e03" if body.session else "4f1c2a9b7e01"}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    if body.session is not None and not re.fullmatch(r"[0-9a-f]{12}", body.session):
        raise HTTPException(status_code=422, detail="Not a session id.")
    identity = getattr(request.state, "identity", None)
    payload = {"agent": name, "request": body.request, "requested_by": identity.user if identity else None}
    if body.session is not None:
        payload["session"] = body.session
    return await _call("POST", "/runs", body=payload)


class OpenPullRequest(BaseModel):
    # Written in the dialog; used for a new pull request only. Blank: the
    # dispatcher derives them from what was asked.
    title: str | None = None
    description: str | None = None
    # The conversation's page, for the footer.
    link: str | None = None


@router.post("/sessions/{session_id}/pull-request")
async def pull_request(session_id: str, request: Request, body: OpenPullRequest | None = None) -> dict:
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        return mock.open_pull_request()
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    identity = getattr(request.state, "identity", None)
    payload = {"requested_by": identity.user if identity else None, **(body.model_dump() if body else {})}
    return await _call("POST", f"/sessions/{session_id}/pull-request", body=payload)


@router.post("/sessions/{session_id}/update-repo")
async def update_repo(session_id: str, request: Request) -> dict:
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        return mock.update_repo()
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    identity = getattr(request.state, "identity", None)
    return await _call("POST", f"/sessions/{session_id}/update-repo",
                       body={"requested_by": identity.user if identity else None})


class AnswerPermission(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    kind: str
    subject: str
    answer: Literal["allow", "block"]
    # Allowed after the run that wanted it ended: continue the conversation.
    continue_run: bool = Field(False, alias="continue")


@router.post("/sessions/{session_id}/permissions")
async def answer_permission(session_id: str, body: AnswerPermission, request: Request) -> dict:
    """Answer a permission request of any kind for one conversation. The
    signed-in user is sent as who answered."""
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        if body.kind != "site":
            raise HTTPException(status_code=422, detail=f"unknown kind {body.kind!r} (known: site)")
        host = body.subject.strip().lower()
        (mock.approve_site if body.answer == "allow" else mock.block_site)(host)
        said = "allowed" if body.answer == "allow" else "kept blocked"
        return {"ok": True, "detail": f"{host} {said} for this conversation", "run": None}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    identity = getattr(request.state, "identity", None)
    payload = {"kind": body.kind, "subject": body.subject, "answer": body.answer,
               "by": identity.user if identity else None, "continue": body.continue_run}
    return await _call("POST", f"/sessions/{session_id}/permissions", body=payload)


class ApproveSite(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    host: str
    # Allowed after the run that wanted it ended: continue the conversation.
    continue_run: bool = Field(False, alias="continue")


class BlockSite(BaseModel):
    host: str


@router.post("/sessions/{session_id}/sites")
async def approve_site(session_id: str, body: ApproveSite, request: Request) -> dict:
    """Allow a site for one conversation; a request the proxy is holding goes through."""
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        mock.approve_site(body.host.strip().lower())
        return {"ok": True, "detail": f"{body.host} allowed for this conversation", "run": None}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    identity = getattr(request.state, "identity", None)
    payload = {"host": body.host, "approved_by": identity.user if identity else None, "continue": body.continue_run}
    return await _call("POST", f"/sessions/{session_id}/sites", body=payload)


@router.post("/sessions/{session_id}/sites/block")
async def block_site(session_id: str, body: BlockSite, request: Request) -> dict:
    """Keep a site blocked for one conversation; a request the proxy is holding is refused at once."""
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if mock.mock_enabled():
        mock.block_site(body.host.strip().lower())
        return {"ok": True, "detail": f"{body.host} kept blocked for this conversation"}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    identity = getattr(request.state, "identity", None)
    payload = {"host": body.host, "blocked_by": identity.user if identity else None}
    return await _call("POST", f"/sessions/{session_id}/sites/block", body=payload)


@router.get("")
async def agents(agent: str | None = None, status: str | None = None, limit: int = 100) -> dict:
    if mock.mock_enabled():
        return mock.agents(agent, status)
    if not dispatcher_token():
        return {"enabled": False}
    params: dict = {"limit": max(1, min(limit, 500))}
    if agent:
        params["profile"] = agent
    if status in STATUSES:
        params["status"] = status
    listing = await _get("/agents")
    runs = (await _get("/runs", params))["runs"]
    return camel({"enabled": True, **listing, "runs": runs, "signoz_url": signoz_url()})


@router.get("/runs/{run_id}")
async def run(run_id: str) -> dict:
    if mock.mock_enabled():
        found = mock.agent_run(run_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Not found.")
        return found
    if not dispatcher_token():
        return {"enabled": False}
    if not re.fullmatch(r"[0-9a-f]{1,32}", run_id):
        raise HTTPException(status_code=404, detail="Not found.")
    one = await _get(f"/runs/{run_id}")
    steps = (await _get(f"/runs/{run_id}/steps"))["steps"]
    listing = await _get("/agents")
    agent = next((a for a in listing["agents"] if a["name"] == one["profile"]), None)
    session = await _get(f"/sessions/{one['session_id']}") if one.get("session_id") else None
    return camel(
        {
            "enabled": True,
            "run": one,
            "steps": steps,
            "agent": agent,
            "session": session,
            "card_url": card_link(one),
            "logs_url": signoz_logs_link(one, (session or {}).get("runs")),
        }
    )
