"""Composed /api/overview route (work package B4).

Assembles the overview tile from every B4 integration plus the B1 inventory
counts. Each integration is awaited independently and *isolated*: any one
failing degrades its own fields to nulls (or an empty list) and never propagates
— ``/api/overview`` must never 500 because a dependency is down. Under
``MOCK_DATA=1`` the A1 mock payload is served unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone

from fastapi import APIRouter

from .. import inventory, mock, models
from . import beszel, glances, kuma, zfs
from ._common import within
from . import updates as updates_mod

router = APIRouter(prefix="/api", tags=["overview"])
log = logging.getLogger("alpenglow.overview")


async def _safe(coro, fallback):
    """Await ``coro``; on any exception return ``fallback`` (degrade, never 500)."""
    try:
        return await coro
    except Exception:
        return fallback


async def _service_counts() -> models.OverviewServices:
    try:
        details = await inventory.build_inventory()
    except Exception:
        return models.OverviewServices(up=0, down=0, total=0)
    total = len(details)
    up = sum(1 for d in details if d.status != "down")
    return models.OverviewServices(up=up, down=total - up, total=total)


async def _updates_count() -> models.OverviewUpdates:
    # None when the tracker can't be read, so the tile shows "—" rather than
    # claiming everything is up to date.
    from .. import security  # avoids an import cycle

    try:
        sec = await within(security.counts(), inventory.ENRICHMENT_WAIT, None)
    except Exception:
        sec = None
    try:
        if await updates_mod._tracker_cached() is None:
            return models.OverviewUpdates(count=None, security=sec)
        # Cold cache: show "—" for a poll rather than hold the whole overview.
        enrich = await within(updates_mod.service_enrichment(), inventory.ENRICHMENT_WAIT, None)
    except Exception:
        return models.OverviewUpdates(count=None, security=sec)
    if enrich is None:
        return models.OverviewUpdates(count=None, security=sec)
    return models.OverviewUpdates(count=len(enrich), security=sec)


async def _storage() -> models.OverviewStorage:
    pools = await _safe(zfs.pools(), [])
    fs = await _safe(glances.fs_stats(), [])
    return models.OverviewStorage(pools=pools, fs=fs)


async def _host() -> models.OverviewHost:
    """Glances host stats, enriched with Beszel's CPU temp + uptime.

    Both sources are isolated: Glances failing yields a nulled host, and Beszel
    failing simply leaves ``cpuTemp``/``uptime`` at ``None`` — neither propagates.
    """
    host, info = await asyncio.gather(
        _safe(
            glances.host_stats(),
            models.OverviewHost(
                load1=None, load5=None, load15=None, cpuPct=None,
                memUsed=None, memTotal=None, swapUsed=None, swapTotal=None,
            ),
        ),
        _safe(beszel.host_info(), None),
    )
    if info is not None:
        host.cpuTemp = info.cpu_temp
        host.uptime = info.uptime
    return host


def _meta() -> models.OverviewMeta:
    try:
        return inventory.sidebar_meta()
    except Exception:
        return models.OverviewMeta(host="alpenglow", branch="main")


async def _prewarm() -> None:
    """Fill the slow caches (registry lookups, the tracker, Vikunja) at startup,
    so the first page load after a deploy or restart doesn't wait on them."""
    from .. import security  # avoids an import cycle

    try:
        await asyncio.gather(
            updates_mod.service_enrichment(),
            security.counts(),
            get_overview(),
        )
        log.info("overview: caches warmed")
    except Exception:  # noqa: BLE001 - only a head start; requests still load on demand
        log.warning("overview: prewarm failed", exc_info=True)


@contextlib.asynccontextmanager
async def lifespan(app):
    task = None if mock.mock_enabled() else asyncio.create_task(_prewarm(), name="alpenglow-prewarm")
    try:
        yield
    finally:
        if task:
            task.cancel()


@router.get("/overview")
async def get_overview() -> models.Overview:
    if mock.mock_enabled():
        return mock.mock_overview()

    services, updates, monitors, backups, host, storage = await asyncio.gather(
        _service_counts(),
        _updates_count(),
        _safe(
            kuma.monitors(),
            models.OverviewMonitors(
                up=None, total=None, note=None, monitors=[], url=None
            ),
        ),
        _safe(
            kuma.backups(),
            models.OverviewBackups(
                pgAgo=None, kopiaAgo=None, pgAt=None, kopiaAt=None, ok=None
            ),
        ),
        _host(),
        _storage(),
    )

    return models.Overview(
        services=services,
        updates=updates,
        monitors=monitors,
        backups=backups,
        host=host,
        storage=storage,
        polledAt=datetime.now(timezone.utc).isoformat(),
        meta=_meta(),
    )


@router.get("/host/charts")
async def get_host_charts() -> models.HostCharts:
    """Recent host time-series (Beszel) for the Overview sparkline card.

    Always 200s: Beszel being down/unconfigured yields empty series, which the
    card renders as a flat "—" rather than erroring.
    """
    if mock.mock_enabled():
        return mock.mock_host_charts()
    return await _safe(
        beszel.host_charts(),
        models.HostCharts(cpu=[], mem=[], temp=[], bandwidth=[]),
    )
