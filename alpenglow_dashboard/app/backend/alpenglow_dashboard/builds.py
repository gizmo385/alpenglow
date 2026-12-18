"""Custom builds: services built from a local Dockerfile, and their Rebuild.

These have no upstream image to track, so they never appear in the update
queue. ``GET /api/builds`` lists them (from each compose service's ``build:``
key) with their Dockerfiles' ``FROM`` images and when each was last built;
``POST /api/builds/{id}/rebuild`` runs ``docker compose build`` (``--pull
--no-cache`` with ``noCache``) and then ``up -d`` for the built services only.

A rebuild shares the action engine's busy registry, locks and audit log
(:mod:`actions`), so it can't overlap an Update or restart of the same service,
and the confirm guardrail applies to the same guarded services.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

from . import actions, inventory, mock, models

log = logging.getLogger("alpenglow.builds")

router = APIRouter(prefix="/api/builds", tags=["builds"])

# service id → "cache" / "nocache" while its rebuild runs.
_REBUILDING: dict[str, str] = {}
# service id → why its last rebuild failed, until the next one.
_REBUILD_ERRORS: dict[str, str] = {}

_FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", re.IGNORECASE)


def _build_spec(svc: dict) -> Optional[tuple[str, str]]:
    """(context, dockerfile) of a compose service's ``build:``, else ``None``."""
    build = svc.get("build") if isinstance(svc, dict) else None
    if isinstance(build, str):
        return build, "Dockerfile"
    if isinstance(build, dict):
        return str(build.get("context") or "."), str(build.get("dockerfile") or "Dockerfile")
    return None


def dockerfile_bases(path: Path) -> list[str]:
    """The images a Dockerfile builds FROM, skipping its own earlier stages."""
    try:
        text = path.read_text()
    except OSError:
        return []
    bases: list[str] = []
    stages: set[str] = set()
    for line in text.splitlines():
        m = _FROM.match(line)
        if not m:
            continue
        image, stage = m.group(1), m.group(2)
        if image.lower() not in stages and image.lower() != "scratch" and image not in bases:
            bases.append(image)
        if stage:
            stages.add(stage.lower())
    return bases


def _image_name(repo: inventory.RepoService, name: str, svc: dict) -> str:
    """The tag compose gives a built image: ``image:`` if set, else project-service."""
    image = svc.get("image")
    return str(image) if image else f"{repo.project_name}-{name}"


async def _built_at(images: list[str]) -> Optional[str]:
    """When the newest of these images was created, or ``None`` if unknown."""
    import aiodocker

    newest: Optional[str] = None
    try:
        docker = aiodocker.Docker()
    except Exception:  # noqa: BLE001 - no socket: just no date
        return None
    try:
        for image in images:
            try:
                created = (await docker.images.inspect(image)).get("Created")
            except Exception:  # noqa: BLE001 - not built yet, or gone
                continue
            if created and (newest is None or created > newest):
                newest = created
    finally:
        try:
            await docker.close()
        except Exception:  # noqa: BLE001
            pass
    return newest


def service_bases(repo: inventory.RepoService) -> dict[str, list[str]]:
    """``{compose service: [FROM images]}`` for the services this dir builds."""
    out: dict[str, list[str]] = {}
    for name, svc in repo.services.items():
        spec = _build_spec(svc)
        if spec is None:
            continue
        context, dockerfile = spec
        ctx = Path(context).expanduser()
        if not ctx.is_absolute():
            ctx = repo.compose_path.parent / ctx
        out[name] = dockerfile_bases(ctx / dockerfile)
    return out


def base_image_dirs() -> dict[str, list[str]]:
    """``{normalized base image: [service dirs that build FROM it]}``.

    How a release of a Dockerfile's base image finds the services it updates:
    their containers run the locally built image, so no compose ``image:``
    names it.
    """
    from .integrations.updates import normalize_image  # avoids an import cycle

    out: dict[str, list[str]] = {}
    for sid, repo in inventory.scan_repo().items():
        for bases in service_bases(repo).values():
            for base in bases:
                dirs = out.setdefault(normalize_image(base), [])
                if sid not in dirs:
                    dirs.append(sid)
    return out


def built_image_dirs() -> dict[str, str]:
    """``{normalized image: service dir}`` for the images services build here
    (``caddy-caddy``, or a built service's ``image:``). The tracker can follow
    one (its OCI labels come from the base image), and its release belongs
    to the dir that builds it."""
    from .integrations.updates import normalize_image  # avoids an import cycle

    out: dict[str, str] = {}
    for sid, repo in inventory.scan_repo().items():
        for name, svc in repo.services.items():
            if _build_spec(svc) is not None:
                out.setdefault(normalize_image(_image_name(repo, name, svc)), sid)
    return out


def services_built_from(service_id: str, image_names: list[str]) -> list[str]:
    """The compose services of this dir whose Dockerfile builds FROM any of these
    images (versions.yaml keys, or any ref of them)."""
    from .integrations.updates import normalize_image  # avoids an import cycle

    repo = inventory.scan_repo().get(service_id)
    if repo is None:
        return []
    wanted = {normalize_image(n) for n in image_names}
    return [svc for svc, bases in service_bases(repo).items()
            if any(normalize_image(b) in wanted for b in bases)]


def scan() -> list[tuple[inventory.RepoService, models.CustomBuild, list[str]]]:
    """Every service dir with a built compose service: (repo, build, image tags)."""
    from .integrations.updates import _meta_for  # avoids an import cycle

    found = []
    for sid, repo in inventory.scan_repo().items():
        services: list[str] = []
        contexts: list[str] = []
        bases: list[str] = []
        images: list[str] = []
        for name, svc_bases in service_bases(repo).items():
            svc = repo.services[name]
            context = _build_spec(svc)[0]
            services.append(name)
            if context not in contexts:
                contexts.append(context)
            images.append(_image_name(repo, name, svc))
            for base in svc_bases:
                if base not in bases:
                    bases.append(base)
        if not services:
            continue
        display, icon = _meta_for(sid)
        found.append((repo, models.CustomBuild(
            id=sid, name=display, icon=icon, context=", ".join(contexts),
            services=services, bases=bases,
            rebuilding=_REBUILDING.get(sid), rebuildError=_REBUILD_ERRORS.get(sid),
        ), images))
    return found


@router.get("")
async def get_builds() -> models.CustomBuilds:
    if mock.mock_enabled():
        return mock.mock_builds(_REBUILDING, _REBUILD_ERRORS)
    found = scan()
    dates = await asyncio.gather(*(_built_at(images) for _, _, images in found))
    for (_, build, _), built_at in zip(found, dates):
        build.builtAt = built_at
    return models.CustomBuilds(builds=[b for _, b, _ in found])


async def _rebuild_job(sid: str, services: list[str], action: str, user: str, job_id: str) -> None:
    ok, detail = False, ""
    try:
        async with actions._get_semaphore(), actions._service_lock(sid):
            actions._current_job.set((user, job_id))
            ok, detail = await actions._run_commands(sid, action, services)
    except Exception as exc:  # never let the background task die unaudited
        detail = f"{type(exc).__name__}: {exc}"
    finally:
        _REBUILDING.pop(sid, None)
        if not ok:
            _REBUILD_ERRORS[sid] = detail[-500:] or "Rebuild failed"
        await actions._finish(sid, action, user, job_id, ok, detail)


async def _mock_rebuild(sid: str) -> None:
    await asyncio.sleep(3.0)
    _REBUILDING.pop(sid, None)
    mock.MOCK_BUILT_AT[sid] = datetime.now(timezone.utc).isoformat()


@router.post("/{service_id}/rebuild")
async def post_rebuild(request: Request, service_id: str, payload: models.RebuildRequest) -> models.ActionResponse:
    action = "build-nocache" if payload.noCache else "build"
    if service_id in actions.GUARDED_SERVICES and not payload.confirm:
        raise HTTPException(status_code=409, detail=f"rebuilding '{service_id}' requires confirm=true")

    if mock.mock_enabled():
        if service_id not in mock.MOCK_BUILT_AT:
            raise HTTPException(status_code=404, detail=f"'{service_id}' isn't built from a Dockerfile")
        if service_id in _REBUILDING:
            raise HTTPException(status_code=409, detail=f"'{service_id}' is already rebuilding")
        _REBUILDING[service_id] = "nocache" if payload.noCache else "cache"
        _REBUILD_ERRORS.pop(service_id, None)
        asyncio.get_running_loop().create_task(_mock_rebuild(service_id))
        return mock.mock_action(service_id, action)

    return await start_rebuild(service_id, payload.noCache, actions._request_user(request))


async def start_rebuild(service_id: str, no_cache: bool, user: str) -> models.ActionResponse:
    """Register and start a rebuild, as ``user``: 404 if the service isn't
    built here, 409 if it's busy. The caller has dealt with GUARDED_SERVICES'
    confirm."""
    action = "build-nocache" if no_cache else "build"
    match = next((b for _, b, _ in scan() if b.id == service_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"'{service_id}' isn't built from a Dockerfile")
    job_id = await actions._register(service_id, action, user)
    if job_id is None:
        raise HTTPException(status_code=409, detail=f"an action is already in flight for '{service_id}'")
    _REBUILDING[service_id] = "nocache" if no_cache else "cache"
    _REBUILD_ERRORS.pop(service_id, None)
    asyncio.get_running_loop().create_task(
        _rebuild_job(service_id, match.services, action, user, job_id)
    )
    return models.ActionResponse(accepted=True, jobId=job_id)
