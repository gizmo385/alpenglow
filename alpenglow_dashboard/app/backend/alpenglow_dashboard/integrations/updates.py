"""image-updates-tracker client + routes (work package B4, upstream D1).

Talks to the tracker's live ``GET /api/updates`` (added in D1, deployed at
``updates-tracker-release-feeds-1:8585`` / ``updates.alpenglow.acbc.house``).
Real shape (verified live):

    {"services": [{"name","owner","repo","image","current_version",
                   "latest_version","has_updates","html_url","image_url",
                   "releases":[{"tag","url","published_at"}]}],
     "last_updated": <unix float>, "refreshing": bool}

Matching tracker entries → service dirs is by **image ref with the tag
stripped**: e.g. tracker ``ghcr.io/immich-app/immich-machine-learning:release``
and compose ``ghcr.io/immich-app/immich-machine-learning:${IMMICH_VERSION:-release}``
both normalise to ``ghcr.io/immich-app/immich-machine-learning``. A dir can own
several images (immich also carries ``alangrainger/immich-public-proxy``, signoz
both ``signoz/signoz`` and ``signoz/signoz-otel-collector``), so each compose
image maps to its dir and a dir can have several pending updates. Unmatched
tracker entries are logged, not served. Entries with ``has_updates=false`` are
ignored.

``GET /api/updates`` returns only *matched* pending updates (contract ``Updates``),
one entry per image: a dir with two pending images has two entries sharing its
``id``, since Update works on the whole dir (see ``repin.targets``).
Connection failure / 404 → empty list + ``trackerUnavailable=True``.
``service_enrichment()`` reuses the same cached fetch to hand inventory the
``latestVersion``/``releasedAt``/``changelogUrl`` per dir, from its primary
update (inventory calls it on every request — caching is required).

Pinned images that follow a moving tag (``auto: {follow: latest}``) have no
releases for the tracker to report; their new builds come from
:mod:`.follows` and are listed alongside, with ``source="follow"``.

Each entry also carries Claude's verdict when the Upgrades board has a card for
it (see ``alpenglow_dashboard.upgrades``), matched by the tracker's
``owner/repo``. Vikunja being down only drops the verdicts; the list still
renders.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

import httpx
from fastapi import APIRouter, HTTPException

from .. import inventory, mock, models
from . import follows as follows_mod
from ._common import DEFAULT_TIMEOUT, AsyncTTLCache, env_url, tracker_pending

router = APIRouter(prefix="/api", tags=["updates"])
log = logging.getLogger("alpenglow.updates")

# Cache the raw tracker payload; both the route and service_enrichment() (called
# per inventory request) read through it.
_CACHE = AsyncTTLCache(ttl=30.0, stale_while_revalidate=True)

# How often rescan() checks on the tracker, and how long it waits (a scan
# normally takes ~8s, and one already running has to finish first).
_RESCAN_POLL = 2.0
_RESCAN_TIMEOUT = 120.0

_ICON_DEFAULT = "ph-cube"


def _base_url() -> str:
    return env_url("UPDATES_TRACKER_URL", "http://updates-tracker-release-feeds-1:8585")


# ── image-ref normalisation ───────────────────────────────────────────────────


def normalize_image(ref: str) -> str:
    """Strip the tag/digest from an image ref, leaving ``registry/path``.

    Handles registry ports (``host:5000/img``) and env-var tags
    (``twentycrm/twenty:${TAG:-latest}``) by only treating a colon in the *last*
    path segment as the tag separator. A ``@sha256:`` digest is also stripped.
    """
    ref = str(ref).strip().strip("'\"")
    if not ref:
        return ref
    ref = ref.split("@", 1)[0]  # drop digest
    # split registry/host from the rest to protect a ":port"
    if "/" in ref:
        prefix, last = ref.rsplit("/", 1)
    else:
        prefix, last = "", ref
    if ":" in last:
        last = last.split(":", 1)[0]
    return f"{prefix}/{last}" if prefix else last


# ── tracker fetch (cached) ────────────────────────────────────────────────────


async def _fetch_tracker() -> Optional[dict]:
    """Fetch the raw tracker payload, or ``None`` on unavailability (404/error)."""
    url = f"{_base_url()}/api/updates"
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


async def _tracker_cached() -> Optional[dict]:
    payload = await _CACHE.get(_fetch_tracker)
    # A payload with a scan in flight is stale by definition. The tracker's
    # ``/refresh`` is asynchronous — it returns the moment the scan *starts* and
    # the scan itself runs for ~8s — so caching a ``refreshing`` snapshot for the
    # full TTL would leave the UI's poll showing "Checking…" for up to ``ttl``
    # seconds after the tracker had actually finished. Drop it and let the next
    # call re-read; this only bypasses the cache for the seconds a scan is live.
    if isinstance(payload, dict) and payload.get("refreshing"):
        _CACHE.invalidate()
    return payload


# ── verdicts (Upgrades board) ─────────────────────────────────────────────────


async def _annotations_cached() -> dict:
    from .. import upgrades  # avoids an import cycle

    return await upgrades.annotations_by_repo()


def _verdict_fields(entry: dict, annotations: dict) -> dict[str, Optional[str]]:
    from ..upgrades.verdicts import GROUPS

    ann = annotations.get(f"{entry.get('owner')}/{entry.get('repo')}".lower())
    if not ann:
        return {}
    color = next((g["color"] for g in GROUPS if g["name"] == ann.group), None)
    return {"verdict": ann.group, "verdictNote": ann.note or None,
            "verdictColor": color, "cardUrl": ann.url}


# ── matching ──────────────────────────────────────────────────────────────────


def _image_to_dir() -> dict[str, str]:
    """``normalized_image → service_dir_id`` from the repo compose scan.

    First writer wins so a shared image (oauth2-proxy) doesn't get clobbered;
    but since matching only cares about images the tracker reports (real app
    images, not sidecars), collisions are harmless in practice.
    """
    mapping: dict[str, str] = {}
    for sid, repo in inventory.scan_repo().items():
        for svc in repo.services.values():
            if isinstance(svc, dict) and svc.get("image"):
                norm = normalize_image(str(svc["image"]))
                if norm:
                    mapping.setdefault(norm, sid)
    return mapping


def _newest_release(entry: dict) -> Optional[dict]:
    releases = entry.get("releases")
    if not isinstance(releases, list) or not releases:
        return None
    # tracker already orders newest-first; be defensive and pick max published_at
    def key(r: dict) -> str:
        return str(r.get("published_at") or "") if isinstance(r, dict) else ""

    dated = [r for r in releases if isinstance(r, dict)]
    if not dated:
        return None
    return max(dated, key=key)


def _match_entries(payload: dict) -> tuple[dict[str, list[dict]], list[str]]:
    """Return ``({dir_id: [tracker_entry, ...]}, unmatched_names)`` for pending updates.

    Only real updates are considered (``tracker_pending``: ``has_updates=true``,
    and a latest that isn't the version running). An image is matched to the
    dir whose compose file names it, and to every dir whose Dockerfile builds
    FROM it (those entries carry ``_base_image``; Update rebuilds them). An
    image a dir builds itself (``caddy-caddy``) goes to that dir, marked
    ``_built_image``: Update can't move it (repin.blocked). A dir can have several
    (signoz owns both ``signoz/signoz`` and ``signoz/signoz-otel-collector``);
    the entry whose ``repo`` matches the dir id comes first, as the dir's
    "primary" update, then the rest in tracker order.
    """
    services = payload.get("services")
    if not isinstance(services, list):
        return {}, []
    from .. import builds  # avoids an import cycle

    img_map = _image_to_dir()
    base_map = builds.base_image_dirs()
    built_map = builds.built_image_dirs()
    matched: dict[str, list[dict]] = {}
    unmatched: list[str] = []
    for entry in services:
        if not isinstance(entry, dict) or not tracker_pending(entry):
            continue
        norm = normalize_image(str(entry.get("image", "")))
        sid = img_map.get(norm)
        if sid is not None:
            matched.setdefault(sid, []).append(entry)
        elif norm in built_map:
            sid = built_map[norm]
            matched.setdefault(sid, []).append({**entry, "_built_image": True})
        # A Dockerfile's base image updates every dir that builds FROM it.
        for base_sid in base_map.get(norm, []):
            if base_sid != sid:
                matched.setdefault(base_sid, []).append({**entry, "_base_image": True})
        if sid is None and norm not in base_map:
            unmatched.append(f"{entry.get('name')} ({entry.get('image')})")
    for sid, entries in matched.items():
        entries.sort(key=lambda e: str(e.get("repo") or "") != sid)  # stable
    return matched, unmatched


def running_versions(payload: Optional[dict]) -> dict[str, str]:
    """``{dir_id: version running}`` for every service the tracker follows,
    pending update or not. The dir's own repo wins when it has several images."""
    services = (payload or {}).get("services")
    if not isinstance(services, list):
        return {}
    img_map = _image_to_dir()
    out: dict[str, str] = {}
    for entry in services:
        if not isinstance(entry, dict):
            continue
        sid = img_map.get(normalize_image(str(entry.get("image", ""))))
        if sid is None:
            continue
        version = str(entry.get("current_version") or "")
        if sid not in out or str(entry.get("repo") or "") == sid:
            out[sid] = version
    return out


def _match_follows(
    pending: list[follows_mod.FollowUpdate],
) -> dict[str, list[follows_mod.FollowUpdate]]:
    """``{dir_id: [follow update, ...]}``; ones no compose file uses are logged."""
    img_map = _image_to_dir()
    matched: dict[str, list[follows_mod.FollowUpdate]] = {}
    for f in pending:
        sid = img_map.get(normalize_image(f.name))
        if sid is None:
            log.info("updates: followed image %s isn't used by any service dir", f.name)
            continue
        matched.setdefault(sid, []).append(f)
    return matched


def _entry_fields(entry: dict) -> dict[str, Optional[str]]:
    rel = _newest_release(entry)
    # The image tag the tracker found in the registry is what Update will pull
    # (26.10.10 for ClickHouse's release v26.10.10.3-stable); the release name
    # is the fallback when the tracker couldn't check.
    latest = entry.get("latest_tag") or entry.get("latest_version")
    return {
        "latestVersion": (str(latest) if latest else None),
        "releasedAt": (str(rel.get("published_at")) if rel and rel.get("published_at") else None),
        "changelogUrl": (str(entry.get("html_url")) if entry.get("html_url") else None),
    }


def _last_updated_iso(payload: dict) -> Optional[str]:
    from datetime import datetime, timezone

    ts = payload.get("last_updated")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return None


# ── public API for inventory ──────────────────────────────────────────────────


async def service_enrichment() -> dict[str, dict]:
    """``{dir_id: {latestVersion, releasedAt, changelogUrl}}`` for pending updates.

    Cached via the shared tracker fetch; safe to call per inventory request.
    Empty dict when the tracker is unavailable.
    """
    payload = await _tracker_cached()
    out: dict[str, dict] = {}
    for sid, pending in _match_follows(await follows_mod.pending()).items():
        f = pending[0]
        latest = f"{f.latest} (rebuilt)" if f.rebuild else f.latest
        out[sid] = {"latestVersion": latest, "releasedAt": f.built_at, "changelogUrl": f.compare_url}
    if payload is None:
        return out
    matched, unmatched = _match_entries(payload)
    if unmatched:
        log.info("updates: %d tracker entries unmatched to a service dir: %s",
                 len(unmatched), ", ".join(unmatched))
    out.update({sid: _entry_fields(entries[0]) for sid, entries in matched.items()})
    return out


# ── metadata for update entries ───────────────────────────────────────────────


def _meta_for(sid: str) -> tuple[str, str]:
    """(display name, icon) for a dir, from metadata.yaml with sane defaults."""
    meta = inventory.load_metadata().get(sid, {})
    name = meta.get("name") or sid.replace("_", " ").replace("-", " ").title()
    icon = meta.get("icon") or _ICON_DEFAULT
    return name, icon


def _follow_entries(pending: list[follows_mod.FollowUpdate]) -> list[models.UpdateEntry]:
    from .. import actions  # avoids an import cycle

    entries = []
    for sid, found in sorted(_match_follows(pending).items()):
        name, icon = _meta_for(sid)
        updated, update_error = actions.update_outcome(sid)
        for f in found:
            entries.append(models.UpdateEntry(
                id=sid,
                name=name,
                icon=icon,
                image=f.name,
                currentVersion=f.current,
                latestVersion=f.latest,
                releasedAt=f.built_at,
                changelogUrl=f.compare_url,
                updated=updated,
                updateError=update_error,
                source="rebuild" if f.rebuild else "follow",
                followTag=None if f.rebuild else f.follow_tag,
            ))
    return entries


def _without_superseded(entries: list[models.UpdateEntry]) -> list[models.UpdateEntry]:
    """Drop a rebuild of the current tag when the same image has a new release:
    Update moves to the release, which is newer anyway."""
    released = {(e.id, normalize_image(e.image)) for e in entries if e.source is None}
    return [e for e in entries
            if not (e.source == "rebuild" and (e.id, normalize_image(e.image)) in released)]


def _build_updates(payload: dict, annotations: Optional[dict] = None,
                   pending_follows: Optional[list[follows_mod.FollowUpdate]] = None,
                   security: Optional[dict[str, dict]] = None) -> models.Updates:
    from .. import actions  # avoids an import cycle

    matched, unmatched = _match_entries(payload)
    if unmatched:
        log.info("updates: %d tracker entries unmatched to a service dir: %s",
                 len(unmatched), ", ".join(unmatched))
    from .. import repin  # avoids an import cycle

    entries: list[models.UpdateEntry] = []
    pins = _pins()
    for sid, tracker_entries in sorted(matched.items()):
        name, icon = _meta_for(sid)
        updated, update_error = actions.update_outcome(sid)
        for entry in tracker_entries:
            fields = _entry_fields(entry)
            latest = fields["latestVersion"]
            if not latest:
                continue  # UpdateEntry.latestVersion is required
            entries.append(
                models.UpdateEntry(
                    id=sid,
                    name=name,
                    icon=icon,
                    # A pinned container's ref ends in @sha256:…, which is no use to read.
                    image=str(entry.get("image", "")).split("@", 1)[0],
                    currentVersion=str(entry.get("current_version") or "—"),
                    latestVersion=latest,
                    releasedAt=fields["releasedAt"],
                    changelogUrl=fields["changelogUrl"],
                    updated=updated,
                    updateError=update_error,
                    baseImage=bool(entry.get("_base_image") or entry.get("_built_image")),
                    updateBlocked=repin.blocked(sid, entry, pins) if pins is not None else None,
                    **_verdict_fields(entry, annotations or {}),
                )
            )
    entries += _follow_entries(pending_follows or [])
    entries = _with_security(_without_superseded(entries), security or {})
    return models.Updates(
        services=entries,
        lastUpdated=_last_updated_iso(payload),
        refreshing=bool(payload.get("refreshing")),
        trackerUnavailable=False,
    )


def _pins() -> Optional[dict[str, dict]]:
    """versions.yaml's pins, or None if it can't be read (no row is then
    marked as one Update can't move)."""
    from .. import repin  # avoids an import cycle

    try:
        return repin.load_pins(repin.repo_root())
    except Exception:  # noqa: BLE001 - only a hint on the row
        log.exception("updates: couldn't read versions.yaml")
        return None


def _with_security(entries: list[models.UpdateEntry], security: dict[str, dict]) -> list[models.UpdateEntry]:
    """Add each service's Security verdict, and put flagged services first.

    Flagged rows go Act now, then Next upgrade, then waiting, then Waiting
    on upstream and Not affected; the rest keep their order.
    """
    from ..security.verdicts import ACT_NOW, NEXT_UPGRADE, NOT_AFFECTED, UPSTREAM

    rank = {ACT_NOW: 0, NEXT_UPGRADE: 1, UPSTREAM: 3, NOT_AFFECTED: 3}
    out = [e.model_copy(update=security[e.id]) if e.id in security else e for e in entries]

    def key(e: models.UpdateEntry) -> int:
        if not e.securityVerdict:
            return 4
        return rank.get(e.securityVerdict, 2)

    return sorted(out, key=key)


async def _security_cached() -> dict[str, dict]:
    from .. import security  # avoids an import cycle

    try:
        return await security.entry_fields()
    except Exception:
        log.exception("updates: couldn't read security findings")
        return {}


# ── routes ────────────────────────────────────────────────────────────────────


@router.get("/updates")
async def get_updates() -> models.Updates:
    if mock.mock_enabled():
        return mock.mock_updates()
    payload = await _tracker_cached()
    pending = await follows_mod.pending()
    security = await _security_cached()
    if payload is None:
        return models.Updates(services=_with_security(_follow_entries(pending), security), lastUpdated=None,
                              refreshing=False, trackerUnavailable=True)
    return _build_updates(payload, await _annotations_cached(), pending, security)


async def _proxy_refresh() -> Optional[dict]:
    """POST the tracker's ``/refresh``; return its ``/api/updates`` snapshot after.

    Returns ``None`` when the tracker is unavailable.
    """
    base = _base_url()
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            resp = await client.post(f"{base}/refresh")
            if resp.status_code >= 400:
                return None
    except httpx.HTTPError:
        return None
    _CACHE.invalidate()
    return await _fetch_tracker()


def display_name(sid: str) -> str:
    """A service's name for people to read, or its id if that can't be read."""
    try:
        return _meta_for(sid)[0]
    except Exception:  # noqa: BLE001 - only a label
        return sid


async def pending_versions() -> dict[str, list[str]]:
    """Each service's pending updates as ``current → latest``, for the summary."""
    payload = await _tracker_cached()
    versions = {sid: [f"{f.current} (rebuilt)" if f.rebuild else f"{f.current} → {f.latest}" for f in found]
                for sid, found in _match_follows(await follows_mod.pending()).items()}
    if not payload:
        return versions
    for sid, entries in _match_entries(payload)[0].items():
        labels = [
            f"{entry.get('current_version') or '?'} → {_entry_fields(entry)['latestVersion']}"
            for entry in entries
        ]
        if len(entries) > 1:  # say which image is which
            labels = [
                f"{str(entry.get('image', '')).split('@')[0].split(':')[0].rsplit('/', 1)[-1]} {label}"
                for entry, label in zip(entries, labels)
            ]
        versions[sid] = versions.get(sid, []) + labels
    return versions


async def rescan() -> None:
    """Start a tracker scan and wait for it to finish.

    The tracker refuses ``/refresh`` while a scan is running, and that scan may
    have read the old versions, so keep asking until a new one starts.
    """
    base = _base_url()
    deadline = time.monotonic() + _RESCAN_TIMEOUT
    started = False
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
            while time.monotonic() < deadline:
                if started:
                    resp = await client.get(f"{base}/status")
                    resp.raise_for_status()
                    if not resp.json().get("refreshing"):
                        return
                else:
                    resp = await client.post(f"{base}/refresh")
                    resp.raise_for_status()
                    started = bool(resp.json().get("started"))
                await asyncio.sleep(_RESCAN_POLL)
            log.warning("tracker rescan still not finished after %.0fs", _RESCAN_TIMEOUT)
    except (httpx.HTTPError, ValueError) as err:
        log.warning("tracker rescan failed: %s", err)
    finally:
        _CACHE.invalidate()


@router.post("/updates/refresh")
async def refresh_updates() -> models.Updates:
    if mock.mock_enabled():
        result = mock.mock_updates()
        result.refreshing = True
        return result
    follows_mod.invalidate()
    payload = await _proxy_refresh()
    pending = await follows_mod.pending()
    if payload is None:
        return models.Updates(services=_follow_entries(pending), lastUpdated=None, refreshing=False,
                              trackerUnavailable=True)
    result = _build_updates(payload, await _annotations_cached(), pending, await _security_cached())
    result.refreshing = True
    return result
