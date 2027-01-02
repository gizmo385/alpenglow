"""Proving stacks: the throwaway trials at ``https://<name>.proving.acbc.house``
(``proving/README.md``), for the Proving page.

They run on a Docker daemon of their own that the dashboard never touches.
The claude-dispatcher passes these routes through to its brokers service,
which holds that daemon and each stack's history and kept files
(``claude-dispatcher/app/dispatcher/brokers/proving.py``). The dashboard
reaches the dispatcher as it does for Agents, with ``CLAUDE_DISPATCHER_TOKEN``,
and answers in camelCase:

- ``GET /api/proving``: the daemon's state, every stack (owner, expiry,
  sites, each service's state and limits) and the ones taken down whose
  files are still kept.
- ``GET /api/proving/stacks/{name}``: one stack, the ups whose files are
  kept, and what was done to it and by whom.
- ``GET /api/proving/stacks/{name}/logs?service=&lines=``: a service's log.
- ``GET /api/proving/stacks/{name}/files?snapshot=``: the files of the last
  up (or of one up), by path.
- ``POST /api/proving/stacks/{name}/restart|extend|down|run-again|delete`` (admins,
  like every mutating route): the signed-in user is sent as who did it.
- ``POST /api/proving/stacks/{name}/expiry`` ``{expires}`` (unix seconds),
  ``/limits`` ``{services: {name: {memory, cpus}}}``, ``/link`` ``{target,
  port}`` and ``/deploy`` ``{files}`` (admins): the stack's Settings and
  Files tabs. A link added here is allowed at once: an admin is a person.
- ``GET /api/proving/stacks/{name}/linkable``: the real services it could
  be linked to, each with the port Caddy sends its traffic to.
- ``POST /api/proving/links/{id}/answer`` (admins): allow a link from a stack
  to a real service's port, or keep it blocked (which also takes an allowed
  one away), ``{"answer": "allow" | "block"}``. A stack's links come with the
  stack; the ones waiting for an answer also come with the overview.

Without a token the routes answer ``{"enabled": false}``. Mock mode serves
fixtures.
"""

from __future__ import annotations

import datetime as dt
import logging
import re

import httpx
from fastapi import APIRouter, HTTPException, Request
from typing import Literal

from pydantic import BaseModel

from . import mock
from .agents import camel, dispatcher_token, dispatcher_url

log = logging.getLogger("alpenglow.proving")
router = APIRouter(prefix="/api/proving", tags=["proving"])

STACK = re.compile(r"[a-z][a-z0-9-]{0,29}")
SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")


def _name(name: str) -> str:
    if not STACK.fullmatch(name):
        raise HTTPException(status_code=404, detail="No such stack.")
    return name


async def _call(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=35) as client:
            resp = await client.request(method, f"{dispatcher_url()}/proving{path}", params=params, json=body,
                                        headers={"Authorization": f"Bearer {dispatcher_token()}"})
    except httpx.HTTPError as err:
        log.warning("claude-dispatcher unreachable: %s", err)
        raise HTTPException(status_code=502, detail="The claude-dispatcher isn't reachable.") from err
    detail = None
    try:
        payload = resp.json()
        detail = payload.get("detail") if isinstance(payload, dict) else None
    except ValueError:
        payload = None
    if resp.status_code == 401:
        raise HTTPException(status_code=502, detail="The claude-dispatcher refused CLAUDE_DISPATCHER_TOKEN.")
    if resp.status_code in (404, 409, 422, 503) and isinstance(detail, str):
        # 409: the broker refused (no such stack, already running, ...); 503:
        # the dispatcher can't reach the brokers.
        raise HTTPException(status_code=resp.status_code, detail=detail)
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="The claude-dispatcher has no proving routes; update it.")
    if resp.status_code >= 400 or not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail=f"The claude-dispatcher answered {resp.status_code}.")
    return payload


def _who(request: Request) -> dict:
    identity = getattr(request.state, "identity", None)
    return {"by": identity.user if identity else None}


@router.get("")
async def overview() -> dict:
    if mock.mock_enabled():
        return {"enabled": True, **camel(mock_overview())}
    if not dispatcher_token():
        return {"enabled": False}
    return {"enabled": True, **camel(await _call("GET", ""))}


@router.get("/stacks/{name}")
async def stack(name: str) -> dict:
    _name(name)
    if mock.mock_enabled():
        found = mock_stack(name)
        if found is None:
            raise HTTPException(status_code=409, detail=f"there's no proving stack called {name}")
        return camel(found)
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    return camel(await _call("GET", f"/stacks/{name}"))


@router.get("/stacks/{name}/logs")
async def logs(name: str, service: str, lines: int = 200) -> dict:
    _name(name)
    if not SERVICE.fullmatch(service):
        raise HTTPException(status_code=422, detail="Not a service name.")
    if mock.mock_enabled():
        return {"text": MOCK_LOGS.get(service, f"{service} has written no logs.")}
    return await _call("GET", f"/stacks/{name}/logs", params={"service": service, "lines": max(1, min(lines, 300))})


@router.get("/stacks/{name}/files")
async def files(name: str, snapshot: int | None = None) -> dict:
    _name(name)
    if mock.mock_enabled():
        found = mock_stack(name)
        if not found or not found["ups"]:
            raise HTTPException(status_code=409, detail=f"no files are kept for {name}")
        return camel({**found["ups"][0], "files": MOCK_FILES.get(name, MOCK_FILES["weather-tracker"])})
    params = {"snapshot": snapshot} if snapshot is not None else None
    return camel(await _call("GET", f"/stacks/{name}/files", params=params))


class Expiry(BaseModel):
    expires: int


class Limit(BaseModel):
    memory: int
    cpus: float


class Limits(BaseModel):
    services: dict[str, Limit]


class NewLink(BaseModel):
    target: str
    port: int


class Deploy(BaseModel):
    files: dict[str, str]


@router.get("/stacks/{name}/linkable")
async def linkable(name: str) -> dict:
    _name(name)
    if mock.mock_enabled():
        return camel({"services": MOCK_LINKABLE})
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    return camel(await _call("GET", f"/stacks/{name}/linkable"))


async def _setting(name: str, what: str, request: Request, payload: dict, mock_answer: dict) -> dict:
    _name(name)
    if mock.mock_enabled():
        return mock_answer
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    return camel(await _call("POST", f"/stacks/{name}/{what}", body={**_who(request), **payload}))


@router.post("/stacks/{name}/expiry")
async def set_expiry(name: str, body: Expiry, request: Request) -> dict:
    return await _setting(name, "expiry", request, {"expires": body.expires}, {"expires": body.expires})


@router.post("/stacks/{name}/limits")
async def set_limits(name: str, body: Limits, request: Request) -> dict:
    if not body.services or not all(SERVICE.fullmatch(s) for s in body.services):
        raise HTTPException(status_code=422, detail="Not a service name.")
    services = {s: {"memory": v.memory, "cpus": v.cpus} for s, v in body.services.items()}
    return await _setting(name, "limits", request, {"services": services}, {"detail": "Limits changed (mock)."})


@router.post("/stacks/{name}/link")
async def add_link(name: str, body: NewLink, request: Request) -> dict:
    if not SERVICE.fullmatch(body.target) or not 0 < body.port < 65536:
        raise HTTPException(status_code=422, detail="A container's name and a port.")
    if mock.mock_enabled():
        _name(name)
        found = MOCK_LINKS.setdefault(name, [])
        found.append(_link(100 + len(found), name, body.target, body.port, "allowed", by="dev@localhost (dashboard)"))
        return {"detail": f"{name} can reach {body.target}:{body.port} now (mock)."}
    return await _setting(name, "link", request, {"target": body.target, "port": body.port}, {})


@router.post("/stacks/{name}/deploy")
async def deploy(name: str, body: Deploy, request: Request) -> dict:
    if not body.files or sum(len(v) for v in body.files.values()) > 8 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="files: each path to its text, at most 8 MB in all.")
    if mock.mock_enabled():
        _name(name)
        MOCK_FILES[name] = [_f(p, t) for p, t in sorted(body.files.items())]
        return {"detail": f"Deploying {name} with the edited files (mock)."}
    return await _setting(name, "deploy", request, {"files": body.files}, {})


class Action(BaseModel):
    # Run again: which up's files (default: the last).
    snapshot: int | None = None


@router.post("/stacks/{name}/{action}")
async def act(name: str, action: str, request: Request, body: Action | None = None) -> dict:
    _name(name)
    if action not in ("restart", "extend", "down", "run-again", "delete"):
        raise HTTPException(status_code=404, detail="No such action.")
    if mock.mock_enabled():
        return {"detail": f"{action} {name} (mock)", "expires": None}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    payload = _who(request)
    if action == "run-again" and body and body.snapshot is not None:
        payload["snapshot"] = body.snapshot
    return camel(await _call("POST", f"/stacks/{name}/{action}", body=payload))


class LinkAnswer(BaseModel):
    answer: Literal["allow", "block"]


@router.post("/links/{link_id}/answer")
async def answer_link(link_id: int, body: LinkAnswer, request: Request) -> dict:
    """Allow a link or keep it blocked. Only a signed-in admin gets here;
    agents can ask for a link but have no way to this route."""
    if not 0 < link_id < 10**12:
        raise HTTPException(status_code=404, detail="No such link.")
    if mock.mock_enabled():
        for found in MOCK_LINKS.values():
            for ln in found:
                if ln["id"] == link_id:
                    ln["state"], ln["by"] = ("allowed" if body.answer == "allow" else "blocked"), "chris@acbc.house"
        return {"ok": True, "detail": f"{body.answer} (mock)"}
    if not dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")
    return await _call("POST", f"/links/{link_id}/answer", body={**_who(request), "answer": body.answer})


# ── mock mode ────────────────────────────────────────────────────────────────


def _at(**kwargs) -> str:
    return (dt.datetime.now(dt.UTC) + dt.timedelta(**kwargs)).isoformat()


def _ts(**kwargs) -> int:
    return int((dt.datetime.now(dt.UTC) + dt.timedelta(**kwargs)).timestamp())


def _svc(name, image, state="running", started=dict(hours=-10), url=None, memory=512, restarts=0, exit_code=0):
    return {"name": name, "image": image, "state": state, "exit_code": exit_code, "oom_killed": False,
            "started_at": _at(**started), "finished_at": None if state == "running" else _at(seconds=-40),
            "restarts": restarts, "url": url, "memory": memory * 1024 * 1024, "cpus": 1.0}


def _mock_stacks() -> list[dict]:
    d = "proving.acbc.house"
    return [
        {"name": "audiobookshelf", "owner": "cli", "expires": _ts(days=1, hours=4), "run_id": None,
         "urls": [f"https://audiobookshelf.{d}"], "working": None, "last_up": None,
         "services": [_svc("audiobookshelf", "ghcr.io/advplyr/audiobookshelf:2.19.4", started=dict(days=-2),
                           url=f"https://audiobookshelf.{d}")]},
        {"name": "paperless-trial", "owner": "agent:assistant", "expires": _ts(days=6, hours=23), "run_id": "c0ffee421abc",
         "urls": [f"https://paperless-trial.{d}"], "working": None, "last_up": None,
         "services": [
             _svc("broker", "redis:8.12.2", started=dict(minutes=-32)),
             _svc("db", "postgres:17.6", started=dict(minutes=-32)),
             _svc("webserver", "built here (Dockerfile)", state="restarting", url=f"https://paperless-trial.{d}",
                  memory=1024, restarts=6, exit_code=1),
         ]},
        {"name": "weather-tracker", "owner": "agent:assistant", "expires": _ts(days=6, hours=13), "run_id": "beef412abcde",
         "urls": [f"https://api-weather-tracker.{d}", f"https://weather-tracker.{d}"], "working": None, "last_up": None,
         "services": [
             _svc("api", "built here (Dockerfile)", url=f"https://api-weather-tracker.{d}"),
             _svc("redis", "redis:8.12.2"),
             _svc("web", "built here (Dockerfile)", url=f"https://weather-tracker.{d}"),
             _svc("worker", "built here (Dockerfile)"),
         ]},
    ]


def _link(link_id, stack, target, port, state, reason="", by=None, guarded=False, run_id=None) -> dict:
    plain = re.sub(r"[^a-z0-9-]+", "-", target.lower()).strip("-")
    return {"id": link_id, "kind": "link", "subject": f"{stack} -> {target}:{port}", "state": state,
            "since": _at(minutes=-12), "until": None, "by": by,
            "detail": {"stack": stack, "target": target, "port": port, "address": f"{plain}:{port}", "reason": reason,
                       "requested_by": "agent:assistant" if run_id else "cli", "run_id": run_id,
                       "answered_at": _at(minutes=-3) if by else None, "image": "", "project": target.split("-")[0],
                       "guarded": guarded}}


# Links asked for or answered, by stack. Answers in mock mode land here.
MOCK_LINKS: dict[str, list[dict]] = {
    "audiobookshelf": [
        _link(7, "audiobookshelf", "youtube_rss_manager-youtube_rss_manager-1", 8000, "allowed",
              by="dev@localhost (dashboard)"),
    ],
    "weather-tracker": [
        _link(9, "weather-tracker", "homeassistant", 8123, "waiting", run_id="beef412abcde",
              reason="To read the outdoor temperature sensor and compare it with the forecast."),
        _link(10, "weather-tracker", "glances", 61208, "waiting", run_id="beef412abcde", guarded=True,
              reason="To show the server's load next to the weather."),
    ],
}


def _ups(name: str) -> list[dict]:
    runs = {"paperless-trial": "c0ffee421abc", "weather-tracker": "beef412abcde"}
    owner = "cli" if name in ("audiobookshelf", "n8n-flows", "example") else "agent:assistant"
    n = len(MOCK_FILES.get(name, MOCK_FILES["weather-tracker"]))
    return [{"id": 40 + i, "owner": owner, "run_id": runs.get(name), "at": _at(minutes=-31 - 20 * i),
             "bytes": 14_200, "files": n} for i in range(2 if name == "paperless-trial" else 1)]


def mock_overview() -> dict:
    return {
        "daemon": {"reachable": True, "rootless": True, "limits": True, "ingress": True, "version": "29.9.3",
                   "containers": 7, "images": 9},
        "reaped_at": dt.datetime.now(dt.UTC).timestamp() - 240,
        "stacks": _mock_stacks(),
        "past": [
            {"stack": "example", "owner": "cli", "run_id": None, "last_up": _at(days=-9), "files": 3,
             "gone_at": _at(days=-2), "how": "expired", "who": "reaper", "kept_until": _at(days=28)},
            {"stack": "n8n-flows", "owner": "cli", "run_id": None, "last_up": _at(days=-6), "files": 9,
             "gone_at": _at(days=-4), "how": "down", "who": "dev@localhost (dashboard)", "kept_until": _at(days=26)},
        ],
        "limits": {"assistant": 3},
        "link_requests": [ln for found in MOCK_LINKS.values() for ln in found if ln["state"] == "waiting"],
    }


def mock_stack(name: str) -> dict | None:
    found = next((s for s in _mock_stacks() if s["name"] == name), None)
    if found is None and name not in ("example", "n8n-flows"):
        return None
    events = [
        {"at": _at(minutes=-31), "who": "agent:assistant", "action": "up", "run_id": "c0ffee421abc",
         "detail": f"{name} is up: https://{name}.proving.acbc.house"},
    ]
    if name == "paperless-trial":
        events = [
            {"at": _at(minutes=-5), "who": "dev@localhost (dashboard)", "action": "extend", "run_id": None,
             "detail": "Expiry moved to 2026-12-19 05:31 UTC."},
            {"at": _at(minutes=-18), "who": "agent:assistant", "action": "restart", "run_id": "c0ffee421abc",
             "detail": "Restarted broker, db, webserver in paperless-trial."},
            *events,
            {"at": _at(minutes=-51), "who": "agent:assistant", "action": "up", "run_id": "c0ffee421abc",
             "detail": "paperless-trial is up: https://paperless-trial.proving.acbc.house"},
        ]
    return {"stack": found, "ups": _ups(name), "events": events, "failed": None,
            "links": MOCK_LINKS.get(name, []) if found else []}


MOCK_LOGS = {
    "webserver": "\n".join([
        "2026-12-12T05:57:58Z [init-start]   paperless-ngx docker container starting...",
        "2026-12-12T05:57:59Z [init-db-wait] Waiting for postgresql to report ready",
        "2026-12-12T05:58:01Z [init-db-wait] Connected to PostgreSQL",
        "2026-12-12T05:58:01Z [init-migrations] Apply database migrations...",
        "2026-12-12T05:58:03Z Traceback (most recent call last):",
        '2026-12-12T05:58:03Z   File "/usr/src/paperless/src/manage.py", line 10, in <module>',
        "2026-12-12T05:58:03Z     execute_from_command_line(sys.argv)",
        '2026-12-12T05:58:03Z django.db.utils.OperationalError: connection to server at "db" (172.30.4.3), '
        'port 5432 failed: FATAL:  password authentication failed for user "paperless"',
    ]),
}

_COMPOSE = """services:
  webserver:
    build: .
    depends_on: [db, broker]
    environment:
      PAPERLESS_REDIS: redis://broker:6379
      PAPERLESS_DBHOST: db
      PAPERLESS_DBPASS: paperless
    volumes:
      - data:/usr/src/paperless/data
      - media:/usr/src/paperless/media
    labels:
      proving: "http://paperless-trial.proving.acbc.house"
      proving.reverse_proxy: "{{upstreams 8000}}"

  db:
    image: postgres:17.6
    environment:
      POSTGRES_DB: paperless
      POSTGRES_USER: paperless
      POSTGRES_PASSWORD: paperles
    volumes:
      - pgdata:/var/lib/postgresql/data

  broker:
    image: redis:8.12.2

volumes:
  data:
  media:
  pgdata:
"""

_DOCKERFILE = """# Paperless with the extra OCR languages baked in
FROM ghcr.io/paperless-ngx/paperless-ngx:2.17.1

RUN apt-get update \\
 && apt-get install -y --no-install-recommends tesseract-ocr-deu \\
 && rm -rf /var/lib/apt/lists/*

COPY scripts/ /usr/src/paperless/scripts/
EXPOSE 8000
"""

_SEED = '''"""Load the sample receipts so the OCR has something to chew on."""

import pathlib

import requests

API = "http://localhost:8000/api"


def upload(path: pathlib.Path, token: str) -> int:
    with path.open("rb") as f:
        r = requests.post(f"{API}/documents/post_document/", headers={"Authorization": f"Token {token}"},
                          files={"document": f}, timeout=30)
    r.raise_for_status()
    return len(r.content)
'''


def _f(path: str, text: str) -> dict:
    return {"path": path, "size": len(text.encode()), "text": text}


MOCK_FILES = {
    "paperless-trial": [_f("compose.yaml", _COMPOSE), _f("Dockerfile", _DOCKERFILE),
                        _f("README.md", "# paperless-trial\n\nA quick look at **Paperless-ngx** OCR.\n"),
                        _f("scripts/seed-receipts.py", _SEED),
                        {"path": "scripts/receipts/sample-01.png", "size": 48213, "b64": "iVBORw0KGgo="}],
    "weather-tracker": [_f("compose.yaml", "services:\n  web:\n    build: .\n"), _f("Dockerfile", "FROM python:3.13-slim\n"),
                        _f("app.py", "print('weather')\n")],
}

# Real services a stack could link to, as the brokers list them.
MOCK_LINKABLE = [
    {"container": "audiobookshelf", "project": "audiobookshelf", "service": "audiobookshelf",
     "host": "podcasts.acbc.house", "port": 80, "ports": [80], "running": True, "guarded": False},
    {"container": "freshrss", "project": "freshrss", "service": "freshrss", "host": "news.acbc.house", "port": 80,
     "ports": [80], "running": True, "guarded": False},
    {"container": "homeassistant", "project": "home_assistant", "service": "homeassistant",
     "host": "home.acbc.house", "port": 8123, "ports": [8123], "running": True, "guarded": False},
    {"container": "immich_server", "project": "immich", "service": "immich-server", "host": "photos.acbc.house",
     "port": 2283, "ports": [2283], "running": True, "guarded": False},
    {"container": "glances", "project": "glances", "service": "glances", "host": "glances.acbc.house",
     "port": 61208, "ports": [61208], "running": True, "guarded": True},
    {"container": "vikunja", "project": "vikunja", "service": "vikunja", "host": "tasks.acbc.house", "port": 3456,
     "ports": [3456], "running": True, "guarded": False},
    {"container": "youtube_rss_manager-youtube_rss_manager-1", "project": "youtube_rss_manager",
     "service": "youtube_rss_manager", "host": "rss.acbc.house", "port": 8000, "ports": [8000], "running": True,
     "guarded": False},
    {"container": "mosquitto", "project": "mosquitto", "service": "mosquitto", "host": None, "port": 1883,
     "ports": [1883, 9001], "running": True, "guarded": False},
]
