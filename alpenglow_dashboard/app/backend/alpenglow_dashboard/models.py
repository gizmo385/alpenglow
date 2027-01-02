"""Pydantic response models — the locked API contract (work package A1).

These models are the single source of truth for the JSON shapes served by the
backend and consumed by the typed frontend client. They must not drift from the
"API contract" section of PLAN.md. Field names use camelCase to match the
frontend directly; Python code populates them via keyword arguments.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel

# ── shared enums ──────────────────────────────────────────────────────────────

Status = Literal["up", "down", "restarting", "updating"]
Tier = Literal["public", "tailnet", "internal", "management"]
ActionName = Literal["restart", "stop", "start", "pull"]


# ── GET /api/health ───────────────────────────────────────────────────────────


class Health(BaseModel):
    status: str
    version: str


# ── GET /api/me ───────────────────────────────────────────────────────────────


class Me(BaseModel):
    user: str
    groups: list[str]
    isAdmin: bool


# ── GET /api/csrf ─────────────────────────────────────────────────────────────


class Csrf(BaseModel):
    token: str


# ── GET /api/overview ─────────────────────────────────────────────────────────


class OverviewServices(BaseModel):
    up: int
    down: int
    total: int


class SecurityCounts(BaseModel):
    """Open Security cards by Claude's verdict (security/)."""

    actNow: int = 0
    nextUpgrade: int = 0
    waitingUpstream: int = 0
    notAffected: int = 0
    waiting: int = 0


class OverviewUpdates(BaseModel):
    count: Optional[int] = None  # None: tracker unavailable
    # None until the cve-scanner has written its first scan.
    security: Optional[SecurityCounts] = None


class MonitorRef(BaseModel):
    name: str
    status: str  # up | down | pending | maintenance | unknown


class OverviewMonitors(BaseModel):
    up: Optional[int]
    total: Optional[int]
    note: Optional[str]
    # Per-monitor drill-down: every real monitor with its status, plus the
    # public Kuma UI URL for the tile's external-link affordance. Empty list +
    # None url when Kuma can't be read (the tile degrades gracefully).
    monitors: list[MonitorRef] = []
    url: Optional[str] = None


class OverviewBackups(BaseModel):
    pgAgo: Optional[str]
    kopiaAgo: Optional[str]
    # Absolute local timestamps ("2026-07-11 02:00 MDT") for the tile tooltips;
    # None when the corresponding source file is missing.
    pgAt: Optional[str] = None
    kopiaAt: Optional[str] = None
    ok: Optional[bool]


class OverviewHost(BaseModel):
    load1: Optional[float]
    load5: Optional[float]
    load15: Optional[float]
    cpuPct: Optional[float]
    memUsed: Optional[float]
    memTotal: Optional[float]
    swapUsed: Optional[float]
    swapTotal: Optional[float]
    # CPU temperature (°C) and uptime (seconds) come from Beszel, not Glances;
    # None when Beszel is unconfigured/unreachable so the tile degrades.
    cpuTemp: Optional[float] = None
    uptime: Optional[float] = None


class StoragePool(BaseModel):
    name: str
    state: str
    # USABLE space (from `zfs list`) — what the operator actually cares about.
    # The bar meter uses these; on a raidz pool they already exclude parity.
    used: Optional[float]
    size: Optional[float]
    # RAW pool space (from `zpool list`) — allocated/total *including* parity,
    # surfaced as secondary context ("raw 2.95T / 10.9T incl. parity").
    rawUsed: Optional[float] = None
    rawSize: Optional[float] = None
    scrubAgo: Optional[str]
    errors: Optional[int]


class StorageFs(BaseModel):
    label: str
    used: Optional[float]
    size: Optional[float]
    pct: Optional[float]


class OverviewStorage(BaseModel):
    pools: list[StoragePool]
    fs: list[StorageFs]


class OverviewMeta(BaseModel):
    host: str
    branch: str


class Overview(BaseModel):
    services: OverviewServices
    updates: OverviewUpdates
    monitors: OverviewMonitors
    backups: OverviewBackups
    host: OverviewHost
    storage: OverviewStorage
    polledAt: str
    meta: OverviewMeta


# ── GET /api/services , GET /api/services/{id} ────────────────────────────────


class ContainerRef(BaseModel):
    name: str
    status: str


class ServiceSummary(BaseModel):
    id: str
    name: str
    category: str
    icon: str
    description: str
    image: str
    currentVersion: str
    latestVersion: Optional[str]
    releasedAt: Optional[str]
    changelogUrl: Optional[str]
    status: Status
    uptimeSeconds: Optional[int]
    url: Optional[str]  # the one to open
    urls: list[str] = []  # every host the service is served on, url first
    redirectUrls: list[str] = []  # hosts that only redirect to one of urls (old or alias names)
    tier: Tier
    containers: list[ContainerRef]
    tags: list[str]
    restartPolicy: str
    ports: str
    memLimit: Optional[str]


class ServiceDetail(ServiceSummary):
    # "summary + facts fields" — the extra facts surfaced only in the detail view.
    composePath: str
    projectName: str
    primaryContainer: Optional[str]


# ── GET /api/services/{id}/stats ──────────────────────────────────────────────


class StatPoint(BaseModel):
    t: float
    v: float


class StatsHistory(BaseModel):
    cpu: list[StatPoint]
    mem: list[StatPoint]


class StatsCurrent(BaseModel):
    cpuPct: Optional[float]
    memUsed: Optional[float]
    memLimit: Optional[float]
    netIO: Optional[str]
    blockIO: Optional[str]
    pids: Optional[int]
    restarts: Optional[int]


class Stats(BaseModel):
    history: StatsHistory
    current: StatsCurrent


# ── GET /api/host/charts ──────────────────────────────────────────────────────


class HostCharts(BaseModel):
    """Recent host time-series from Beszel for the Overview sparkline card.

    Each list is a series of ``StatPoint`` (``t`` epoch seconds, ``v`` value):
    ``cpu``/``mem`` in percent, ``temp`` in °C (the hottest sensor per sample),
    ``bandwidth`` in bytes/second (combined send+receive). Empty lists when
    Beszel is unconfigured or unreachable — the card degrades to a flat "—".
    """

    cpu: list[StatPoint]
    mem: list[StatPoint]
    temp: list[StatPoint]
    bandwidth: list[StatPoint]


# ── GET /api/services/{id}/beszel ─────────────────────────────────────────────


class BeszelContainer(BaseModel):
    """Live per-container stats from Beszel for one of a service's containers.

    ``cpu`` is a percentage, ``memory`` is mebibytes (Beszel's unit), ``net`` is
    Beszel's combined network figure. Fields are ``None`` when Beszel doesn't
    report them; the list is empty when Beszel is unconfigured/unreachable or the
    container isn't tracked, so the detail tab simply hides the section.
    """

    name: str
    cpu: Optional[float]
    memory: Optional[float]
    net: Optional[float]
    status: Optional[str]
    image: Optional[str]
    # Recent per-container history from Beszel's container_stats (cpu %, memory
    # MiB). Empty when Beszel has no history for this container.
    cpuHistory: list[StatPoint] = []
    memHistory: list[StatPoint] = []


# ── PUT /api/services/{id}/settings ───────────────────────────────────────────


class SettingsRequest(BaseModel):
    """Partial update of a service's persisted settings. Either field may be
    omitted; ``tags`` replaces the tag list, ``category`` sets/clears the
    per-service category override (``None`` = fall back to the metadata default).
    ``category`` is a three-state field: absent = leave unchanged, ``null`` =
    clear the override, a string = set it.
    """

    tags: Optional[list[str]] = None
    category: Optional[str] = None
    # distinguishes "category omitted" from "category: null" on the wire.
    model_config = {"extra": "forbid"}


class SettingsPayload(BaseModel):
    """The stored per-service settings echoed back after a PUT."""

    tags: list[str]
    category: Optional[str]


# ── GET /api/categories , category management (G1) ────────────────────────────


class CategoryInfo(BaseModel):
    """One category row for the sidebar/overview management surface.

    ``count`` is computed live from the current inventory. Categories that carry
    metadata (icon/order) but have zero members are still listed so their
    ordering/icon survives while empty.
    """

    name: str
    icon: str
    order: int
    count: int


class CategoryRenameRequest(BaseModel):
    name: str  # current category name
    to: str  # new category name
    model_config = {"extra": "forbid"}


class CategoryIconRequest(BaseModel):
    name: str
    icon: str
    model_config = {"extra": "forbid"}


class CategoryOrderRequest(BaseModel):
    """A full ordering of category names, top to bottom."""

    order: list[str]
    model_config = {"extra": "forbid"}


# ── GET /api/tags , cross-service tag management (G1) ──────────────────────────


class TagInfo(BaseModel):
    """One tag with its usage across services (for the tag-management panel)."""

    name: str
    count: int
    services: list[str]  # member service ids
    sso: bool = False  # renders/rendered as a special SSO accent chip


class TagRenameRequest(BaseModel):
    name: str  # current tag name
    to: str  # new tag name
    model_config = {"extra": "forbid"}


class TagDeleteRequest(BaseModel):
    name: str
    model_config = {"extra": "forbid"}


class TagMutationResult(BaseModel):
    """Echoed after a cross-service tag rename/delete: which services changed."""

    changed: list[str]  # service ids whose tag list changed


# ── POST /api/services/{id}/actions ───────────────────────────────────────────


class ActionRequest(BaseModel):
    action: ActionName
    confirm: Optional[bool] = False


class ActionResponse(BaseModel):
    accepted: bool
    jobId: str


class UpdateBatchRequest(BaseModel):
    services: list[str]
    confirm: Optional[bool] = False


class UpdateJob(BaseModel):
    service: str
    jobId: str


class UpdateRejected(BaseModel):
    service: str
    reason: str


class UpdateBatchResponse(BaseModel):
    jobs: list[UpdateJob]
    rejected: list[UpdateRejected]


# ── GET /api/updates ──────────────────────────────────────────────────────────


class UpdateEntry(BaseModel):
    id: str
    name: str
    icon: str
    image: str
    currentVersion: str
    latestVersion: str
    releasedAt: Optional[str]
    changelogUrl: Optional[str]
    # Claude's assessment from the upgrades board (upgrades-board/), when the
    # update has a card: verdict ("Easy", "Needs care", "Hold" or "Waiting for
    # assessment"), its one-sentence reason, the verdict colour and the card.
    verdict: Optional[str] = None
    verdictNote: Optional[str] = None
    verdictColor: Optional[str] = None
    cardUrl: Optional[str] = None
    # The service's Update has finished and the tracker hasn't rescanned yet.
    updated: bool = False
    # Why the service's last Update failed, until its next one.
    updateError: Optional[str] = None
    # The image is a base image in the service's Dockerfile: Update repins it
    # there and rebuilds, rather than pulling.
    baseImage: bool = False
    # Why Update can't apply this row, for an image the service builds itself
    # whose base versions.yaml doesn't pin (repin.blocked). Update fails with
    # this reason rather than pulling, which would change nothing.
    updateBlocked: Optional[str] = None
    # "follow" when the entry comes from a versions.yaml `auto: {follow: TAG}`
    # pin rather than a GitHub release: a new per-build image on that tag.
    # "rebuild" when the pinned tag itself now points at a different image.
    source: Optional[str] = None
    followTag: Optional[str] = None
    # Claude's verdict on the service's open Security card, if any (security/).
    securityVerdict: Optional[str] = None
    securityNote: Optional[str] = None
    securityColor: Optional[str] = None
    securityCardUrl: Optional[str] = None
    securityOpen: int = 0  # open findings on the service


class Updates(BaseModel):
    services: list[UpdateEntry]
    lastUpdated: Optional[str]
    refreshing: bool
    trackerUnavailable: bool = False


# ── GET /api/security , /api/services/{id}/security ───────────────────────────


class SecurityServiceRow(BaseModel):
    id: str
    name: str
    open: int
    worst: Optional[str]  # highest severity among open findings
    kev: bool  # any open finding is on CISA's known-exploited list
    verdict: Optional[str] = None
    verdictNote: Optional[str] = None
    verdictColor: Optional[str] = None
    verdictAt: Optional[str] = None  # when Claude gave the verdict
    verdictFailed: Optional[str] = None  # waiting, but the last assessment failed: why
    cardUrl: Optional[str] = None
    tier: Optional[str] = None  # public | tailnet | management | internal
    version: Optional[str] = None  # the version running, from the update tracker
    latestVersion: Optional[str] = None  # a newer release that is out, if any
    tracked: bool = False  # the update tracker follows it, so "no newer release" is known
    localBuild: bool = False  # an image is built on the server, so a rebuild picks up fixes
    rescanning: bool = False  # Reassess is waiting for the scanner


class SecuritySummary(BaseModel):
    scannedAt: Optional[str]  # None: the scanner hasn't written a scan yet
    dbBuilt: Optional[str] = None
    errors: list[str] = []
    counts: SecurityCounts
    services: list[SecurityServiceRow]
    images: int = 0
    unscanned: list[str] = []  # image refs the last scan couldn't read


class SecurityFinding(BaseModel):
    id: str
    aliases: list[str]
    severity: str
    package: str
    version: str
    type: str
    fixedIn: list[str]
    kev: bool
    epss: Optional[float]
    epssPercentile: Optional[float]
    url: Optional[str]
    summary: str
    image: str
    why: str  # why it cleared the bar: "known exploited", "high, fix available", …
    ignoredReason: Optional[str] = None


class SecurityImage(BaseModel):
    ref: str
    digest: Optional[str]
    localBuild: bool
    packages: Optional[int]
    error: Optional[str]
    containers: list[str]


class SecurityClosedCard(BaseModel):
    title: str
    url: Optional[str]


class ServiceSecurity(BaseModel):
    id: str
    scannedAt: Optional[str]
    tier: str
    images: list[SecurityImage]
    open: list[SecurityFinding]
    ignored: list[SecurityFinding]
    belowBar: int  # findings that didn't clear the bar (low severity, no fix, …)
    verdict: Optional[str] = None
    verdictNote: Optional[str] = None
    verdictColor: Optional[str] = None
    verdictAt: Optional[str] = None  # when Claude gave the verdict
    verdictFailed: Optional[str] = None  # waiting, but the last assessment failed: why
    reply: Optional[str] = None  # Claude's latest reply on the card
    cardUrl: Optional[str] = None
    canAsk: bool = False  # an open card exists to ask a follow-up on
    rescanning: bool = False  # Reassess is waiting for the scanner to look at the image again
    closed: list[SecurityClosedCard] = []


class SecurityAsk(BaseModel):
    question: str


# ── custom builds (builds.py) ─────────────────────────────────────────────────


class CustomBuild(BaseModel):
    """A /services dir whose compose file builds an image from a Dockerfile."""

    id: str
    name: str
    icon: str
    # The build context as written in compose.yaml ("./app", "/home/…").
    context: str
    # Compose services built from it (caddy builds two from one context).
    services: list[str] = []
    # Every FROM image across their Dockerfiles, in order, deduped. Empty when
    # the Dockerfile can't be read (e.g. a context outside /services).
    bases: list[str] = []
    # When the most recently built of its images was created.
    builtAt: Optional[str] = None
    # "cache" or "nocache" while a rebuild is running.
    rebuilding: Optional[Literal["cache", "nocache"]] = None
    # Why its last rebuild failed, until the next one.
    rebuildError: Optional[str] = None


class CustomBuilds(BaseModel):
    builds: list[CustomBuild] = []


class RebuildRequest(BaseModel):
    noCache: bool = False
    confirm: bool = False


# ── GET /status (read-only, tailnet-only; see status.py) ──────────────────────
# A stable contract for things other than the dashboard's own pages (a Home
# Screen widget, Home Assistant, a script): change these fields only together
# with ``Status.version``.


class StatusMonitors(BaseModel):
    up: Optional[int] = None  # None: Uptime Kuma couldn't be read
    total: Optional[int] = None


class StatusBackups(BaseModel):
    ok: Optional[bool] = None
    pgAt: Optional[str] = None
    kopiaAt: Optional[str] = None


class StatusPool(BaseModel):
    name: str
    state: str  # ONLINE, DEGRADED, ...
    errors: Optional[int] = None


class StatusHealth(BaseModel):
    services: OverviewServices
    monitors: StatusMonitors
    backups: StatusBackups
    pools: list[StatusPool] = []


class StatusSecurityService(BaseModel):
    id: str
    name: str
    verdict: str  # Act now | Next upgrade | Waiting on upstream | Not affected | Waiting for assessment
    reason: Optional[str] = None  # Claude's one line, from its last assessment
    assessedAt: Optional[str] = None
    open: int  # open findings
    worst: Optional[str] = None  # highest severity among them
    kev: bool = False  # any on CISA's known-exploited list
    exposure: Optional[str] = None  # public | tailnet | management | internal
    version: Optional[str] = None
    latestVersion: Optional[str] = None
    url: str  # the service's page in the dashboard


class StatusSecurity(BaseModel):
    scannedAt: Optional[str] = None  # None: no scan yet
    counts: SecurityCounts
    services: list[StatusSecurityService] = []  # most urgent first


class StatusUpdate(BaseModel):
    id: str
    name: str
    image: str
    current: str
    latest: str
    releasedAt: Optional[str] = None
    verdict: Optional[str] = None  # Easy | Needs care | Hold | Waiting for assessment; None: no card
    reason: Optional[str] = None
    securityVerdict: Optional[str] = None
    url: str


class StatusUpdates(BaseModel):
    lastChecked: Optional[str] = None
    trackerAvailable: bool
    count: int  # services with at least one pending image
    services: list[StatusUpdate] = []  # one row per pending image, flagged first


class Status(BaseModel):
    version: Literal[1] = 1
    generatedAt: str
    host: str
    health: StatusHealth
    security: StatusSecurity
    updates: StatusUpdates
