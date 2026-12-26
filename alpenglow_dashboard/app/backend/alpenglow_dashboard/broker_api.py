"""The routes the Claude dispatcher's ``updates`` broker calls
(claude-dispatcher/app/dispatcher/brokers/updates.py): pending updates and
their refresh, locally built services, CVE findings, and Update, Rebuild and
Restart on one service.

They're the same code as the Updates, Builds and Security pages, behind a
bearer token instead of a person's login: ``BROKERS_API_TOKEN``, which only
the brokers hold (``.brokers_env``), over ``claude-brokers-dashboard``, a
network only the brokers and the dashboard share. Without the token they're
off (404). Paths start with ``/internal``, so the login middleware (auth.py)
doesn't apply; the token does instead.

Update, Rebuild and Restart only arrive here after a person allowed that one call
on the agent's page (the broker makes them actions, brokers/actions.py), so
that answer stands in for the dashboard's ``confirm`` on guarded services.
The audit log names both: ``chris (allowed for the ops agent)``.
"""

from __future__ import annotations

import hmac
import json
import os
import re

from fastapi import APIRouter, HTTPException, Request
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import actions, audit, builds, egress, inventory, security
from .integrations import updates

router = APIRouter(prefix="/internal/brokers", tags=["brokers"])

# Who is named in the audit log: the person who allowed the call, and the agent.
_BY = re.compile(r"[\w .@+()-]{1,100}")
_AGENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# The newest audit lines a status read returns.
_AUDIT_LINES = 5


def token() -> str:
    return os.environ.get("BROKERS_API_TOKEN", "").strip()


def _check(request: Request) -> None:
    expected = token()
    if not expected:
        raise HTTPException(404)
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
        raise HTTPException(401)


def _service(service_id: str) -> str:
    if service_id not in inventory.scan_repo():
        raise HTTPException(404, f"there's no service {service_id!r}")
    return service_id


class Caller(BaseModel):
    by: str  # the person who allowed the call
    agent: str  # the agent that asked


class RebuildCall(Caller):
    noCache: bool = False


def _user(body: Caller) -> str:
    if not _BY.fullmatch(body.by) or not _AGENT.fullmatch(body.agent):
        raise HTTPException(422, "by: who allowed it; agent: the agent's name")
    return f"{body.by} (allowed for the {body.agent} agent)"


@router.get("/updates")
async def get_updates(request: Request) -> dict:
    _check(request)
    return (await updates.get_updates()).model_dump()


@router.post("/updates/refresh")
async def refresh_updates(request: Request) -> dict:
    _check(request)
    return (await updates.refresh_updates()).model_dump()


@router.get("/builds")
async def get_builds(request: Request) -> dict:
    _check(request)
    return (await builds.get_builds()).model_dump()


@router.get("/security")
async def get_security(request: Request) -> dict:
    _check(request)
    return (await security.get_security()).model_dump()


@router.get("/services/{service_id}/security")
async def get_service_security(service_id: str, request: Request) -> dict:
    _check(request)
    return (await security.get_service_security(_service(service_id))).model_dump()


@router.get("/services/{service_id}/status")
async def get_status(service_id: str, request: Request) -> dict:
    """Whether an Update or Rebuild is running, how the last one went, and
    the service's newest audit lines."""
    _check(request)
    sid = _service(service_id)
    updated, update_error = actions.update_outcome(sid)
    return {
        "service": sid,
        "busy": actions.busy_status(sid),
        "updated": updated,
        "updateError": update_error,
        "rebuilding": builds._REBUILDING.get(sid),
        "rebuildError": builds._REBUILD_ERRORS.get(sid),
        "audit": _audit_tail(sid),
    }


@router.post("/services/{service_id}/update")
async def post_update(service_id: str, body: Caller, request: Request) -> dict:
    _check(request)
    sid, user = _service(service_id), _user(body)
    result = await actions.start_updates([sid], user)
    if result.rejected:
        raise HTTPException(409, f"{sid}: {result.rejected[0].reason}")
    return {"jobId": result.jobs[0].jobId}


@router.post("/services/{service_id}/rebuild")
async def post_rebuild(service_id: str, body: RebuildCall, request: Request) -> dict:
    _check(request)
    sid, user = _service(service_id), _user(body)
    return {"jobId": (await builds.start_rebuild(sid, body.noCache, user)).jobId}


@router.post("/services/{service_id}/restart")
async def post_restart(service_id: str, body: Caller, request: Request) -> dict:
    """The service page's Restart: build what's built here, create what
    doesn't exist yet, and recreate the rest, from the server's checkout."""
    _check(request)
    sid, user = _service(service_id), _user(body)
    return {"jobId": await actions.start_action(sid, "restart", user)}


def _audit_tail(service_id: str) -> list[dict]:
    path = audit.audit_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-2000:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("service") == service_id:
            out.append({k: entry.get(k) for k in ("ts", "user", "action", "outcome", "stderr")})
            if len(out) == _AUDIT_LINES:
                break
    return out


class EgressCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["list_services", "get_policy", "seen", "add_site", "remove_site", "set_mode"]
    service: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=128)
    mode: egress.Mode | None = None
    site: str | None = Field(default=None, min_length=1, max_length=253)
    by: str | None = None
    agent: str | None = None


@router.post("/egress")
async def egress_call(body: EgressCall, request: Request):
    _check(request)
    if body.op != "list_services" and not body.service:
        raise HTTPException(422, "Missing service")
    user = "broker"
    if body.op in egress.WRITES:
        user = _user(Caller(by=body.by or "", agent=body.agent or ""))
    payload = body.model_dump(exclude_none=True, exclude={"agent", "by"})
    return {"result": await egress.execute(payload, user)}
