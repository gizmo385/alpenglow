"""Per-project egress settings and the dispatcher bridge share the gateway CLI."""
import asyncio
import json
import os
import subprocess
import sys
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import actions, audit, inventory, mock

router = APIRouter(prefix="/api/services")
Mode = Literal["watch", "listed", "none"]
WRITES = {"add_site", "remove_site", "set_mode", "enroll", "detach"}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=128)
    op: Literal["add_site", "remove_site", "set_mode", "enroll", "detach"]
    mode: Mode | None = None
    site: str | None = Field(default=None, min_length=1, max_length=253)
    confirm: bool = False


def invoke(payload: dict):
    root = inventory.services_root()
    folder = root / "egress-gateway"
    if mock.mock_enabled() or not (folder / "state/policy/gateway.json").is_file():
        raise HTTPException(503, "Gateway policy unavailable. Run setup-account.sh and egress apply on the host.")
    # Match the policy directory owner and include the history reader group.
    # No dashboard secrets or Docker access are needed for routine policy edits.
    owner = (folder / "state/policy").stat()
    kw = {}
    if os.geteuid() == 0:
        if not owner.st_uid:
            raise HTTPException(503, "Run setup-account.sh as the checkout owner first.")
        gid = (folder / "state/history").stat().st_gid
        kw = dict(user=owner.st_uid, group=gid, extra_groups=[root.stat().st_gid])
    env = {"PATH": os.environ["PATH"], "HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"}
    membership = payload["op"] in ("enroll", "detach")
    if membership and os.environ.get("DOCKER_HOST"):
        env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
    try:
        result = subprocess.run([sys.executable, str(folder / "egress"), "request"],
                                cwd=folder, input=json.dumps(payload), capture_output=True,
                                env=env, text=True, timeout=720 if membership else 20, **kw)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise HTTPException(503, "Gateway command unavailable. Check the service before retrying.") from err
    if result.returncode:
        message = result.stderr.strip()
        raise HTTPException(409, message[:500] if message.startswith("egress:") else
                            "Gateway operation failed. Check the configuration and file permissions.")
    return json.loads(result.stdout)


async def execute(payload: dict, user: str):
    op = payload["op"]
    if (op == "set_mode" and not payload.get("mode")) or (op in ("add_site", "remove_site") and not payload.get("site")):
        raise HTTPException(422, "Missing mode or site")
    target = payload.get("service", "egress-gateway")
    action = "egress " + op + " " + str(payload.get("site") if op.endswith("_site") else payload.get("mode") or "")
    try:
        result = await asyncio.to_thread(invoke, payload)
    except Exception:
        if op in WRITES:
            await audit.record(user, target, action.strip(), "failed")
        raise
    if op in WRITES:
        await audit.record(user, target, action.strip(), "succeeded")
    return result


def members(project: str):
    repo = inventory.scan_repo().get(project)
    if not repo:
        raise HTTPException(404, "Unknown project")
    names = dict(repo.services)
    # The test fixture is nested and has no separate dashboard page.
    if project == "egress-gateway" and (repo.compose_path.parent / "test/compose.yaml").is_file():
        names["egress-test"] = {}
    return names


def reason(project, service, name):
    if sum(name in r.services for r in inventory.scan_repo().values()) > 1:
        return "This Compose service name is shared by multiple projects."
    if project in {"egress-gateway", "alpenglow_dashboard", "docker-proxy"}:
        return "Network membership for this infrastructure project is managed on the host."
    if service.get("network_mode") or service.get("extends"):
        return "This network configuration requires manual setup."
    return None


@router.get("/{project}/egress")
async def page(project: str, request: Request):
    if not request.state.identity.is_admin:
        raise HTTPException(403, "Egress policy and history require administrator access")
    names = members(project)
    managed = await execute({"op": "detail", "names": list(names), "project": project}, actions._request_user(request))
    return {"services": [{"name": n, "policy": managed.get(n), "membershipReason": reason(project, svc, n)}
                         for n, svc in names.items()]}


@router.post("/{project}/egress")
async def change(project: str, body: Change, request: Request):
    names = members(project)
    if body.service not in names:
        raise HTTPException(404, "This service does not belong to this project")
    payload = body.model_dump(exclude_none=True, exclude={"confirm"})
    payload["project"] = project
    if body.op in ("enroll", "detach"):
        if why := reason(project, names[body.service], body.service):
            raise HTTPException(409, why)
        if not body.confirm:
            raise HTTPException(409, "Confirm recreation before continuing")
        user = actions._request_user(request)
        action = f"egress {body.op} {body.service}"
        job = await actions._register(project, action, user)
        if not job:
            raise HTTPException(409, "Another action is running for this service")
        try:
            async with actions._service_lock(project):
                result = await asyncio.to_thread(invoke, payload)
        except BaseException:
            await actions._finish(project, action, user, job, False, "Network change failed")
            raise
        await actions._finish(project, action, user, job, True, "")
        return result
    return await execute(payload, actions._request_user(request))
