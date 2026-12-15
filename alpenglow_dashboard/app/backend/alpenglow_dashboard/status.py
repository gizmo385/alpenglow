"""``GET /status``: a read-only summary of the server for things that aren't
the dashboard's own pages (a Home Screen widget, Home Assistant, a script).

It sits outside ``/api``, so ``AuthMiddleware`` doesn't ask for an identity or
a CSRF token. What keeps it private is Caddy: the dashboard's labels route
``/status`` to this container only for tailnet addresses (``remote_ip
100.64.0.0/10``) and only on the :443 site, never the public :10443 one.
Everyone else still meets oauth2-proxy.

It is built from the same functions as ``/api/overview``, ``/api/updates`` and
``/api/security`` (and their caches), so it can't disagree with the pages.
Nothing here asks Claude or Vikunja for anything new: a verdict's reason is
the sentence Claude wrote when it assessed the card. The whole answer is
cached for ``STATUS_CACHE_SECONDS`` (60) on top.

Left out on purpose: individual CVEs, card text, agent runs, logs, compose
files and anything that changes something. Those stay behind Keycloak.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter

from . import mock, models
from .integrations._common import AsyncTTLCache, env_url

router = APIRouter(tags=["status"])

_CACHE = AsyncTTLCache(ttl=float(os.environ.get("STATUS_CACHE_SECONDS", "60")))


def _service_url(sid: str) -> str:
    return f"{env_url('DASHBOARD_PUBLIC_URL', 'https://acbc.house')}/services/{sid}"


def _health(o: models.Overview) -> models.StatusHealth:
    return models.StatusHealth(
        services=o.services,
        monitors=models.StatusMonitors(up=o.monitors.up, total=o.monitors.total),
        backups=models.StatusBackups(ok=o.backups.ok, pgAt=o.backups.pgAt, kopiaAt=o.backups.kopiaAt),
        pools=[models.StatusPool(name=p.name, state=p.state, errors=p.errors) for p in o.storage.pools],
    )


def _security(s: models.SecuritySummary) -> models.StatusSecurity:
    return models.StatusSecurity(
        scannedAt=s.scannedAt,
        counts=s.counts,
        services=[
            models.StatusSecurityService(
                id=r.id, name=r.name, verdict=r.verdict or "Waiting for assessment",
                reason=r.verdictNote, assessedAt=r.verdictAt, open=r.open, worst=r.worst, kev=r.kev,
                exposure=r.tier, version=r.version, latestVersion=r.latestVersion, url=_service_url(r.id),
            )
            for r in s.services
        ],
    )


def _updates(u: models.Updates) -> models.StatusUpdates:
    rows = [e for e in u.services if not e.updated]  # updated: done, waiting for the tracker to rescan
    return models.StatusUpdates(
        lastChecked=u.lastUpdated,
        trackerAvailable=not u.trackerUnavailable,
        count=len({e.id for e in rows}),
        services=[
            models.StatusUpdate(
                id=e.id, name=e.name, image=e.image, current=e.currentVersion, latest=e.latestVersion,
                releasedAt=e.releasedAt, verdict=e.verdict, reason=e.verdictNote,
                securityVerdict=e.securityVerdict, url=_service_url(e.id),
            )
            for e in rows
        ],
    )


def build(overview: models.Overview, security: models.SecuritySummary, updates: models.Updates) -> models.Status:
    """Pure: the ``/status`` payload from the three page payloads."""
    return models.Status(
        generatedAt=datetime.now(timezone.utc).isoformat(),
        host=overview.meta.host,
        health=_health(overview),
        security=_security(security),
        updates=_updates(updates),
    )


async def _load() -> models.Status:
    # Imported here: these modules import a lot, and some import each other.
    from . import security
    from .integrations import overview, updates

    return build(await overview.get_overview(), await security.get_security(), await updates.get_updates())


def invalidate() -> None:
    _CACHE.invalidate()


@router.get("/status")
async def get_status() -> models.Status:
    if mock.mock_enabled():
        return await _load()
    return await _CACHE.get(_load)
