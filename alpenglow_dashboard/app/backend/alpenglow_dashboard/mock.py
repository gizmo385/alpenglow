"""Mock fixtures + MOCK_DATA=1 mode (work package A1).

Fixture data mirrors the REAL service directories in /services (ids = repo dir
names, images/hosts/tiers taken from the actual compose files at scaffold time).
Status/version/update flavor is borrowed from the design prototype. Every API
route serves from here while MOCK_DATA=1; real implementations (packages B1-B5)
replace these code paths but must keep this mode working.
"""

from __future__ import annotations

import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import models

SERVICES_ROOT = Path(os.environ.get("SERVICES_ROOT", "/services"))


def mock_enabled() -> bool:
    return os.environ.get("MOCK_DATA", "0") == "1"


def _ago(**kwargs) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat()


# ── fixture service table ─────────────────────────────────────────────────────
# One entry per real /services/<dir> that has a compose.yaml.
# Fields: name, cat, icon, desc, image, version, latest, releasedAgo (days),
#         changelog, status, uptime (s), url, tier, containers, tags,
#         restart, ports, memLimit
#
# SSO is no longer auto-detected (F1): it is expressed as user-maintained tags.
# "Keycloak SSO" renders as the accent key chip; "Identity provider" as the
# accent shield-star chip (mirrors the pre-F1 keycloak/self chip styles).

_D = "unless-stopped"

MOCK_SERVICES: dict[str, dict] = {
    # ── Media ──
    "immich": dict(
        name="Immich", cat="Media", icon="ph-images",
        desc="Self-hosted photo & video backup. OIDC login wired to Keycloak; ML jobs run on the shared GPU.",
        image="ghcr.io/immich-app/immich-server:release", version="v2.5.1",
        latest="v2.6.0", released=3, changelog="https://github.com/immich-app/immich/releases",
        status="up", uptime=1051200, url="https://photos.acbc.house", tier="public",
        urls=["https://photos.acbc.house", "https://photos-share.acbc.house"],
        containers=["immich_server", "immich_machine_learning", "immich_public_proxy"],
        tags=["GPU", "User data"],
        restart=_D, ports="2283", memLimit=None,
    ),
    "jellyfin": dict(
        name="Jellyfin", cat="Media", icon="ph-film-slate",
        desc="Media server with hardware transcoding via /dev/dri. Exposed publicly on :10443.",
        image="jellyfin/jellyfin:10.11.11", version="10.11.11",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://jellyfin.acbc.house", tier="public",
        containers=["jellyfin"], tags=["GPU", "Family"], restart=_D, ports="8096", memLimit=None,
    ),
    "music_assistant": dict(
        name="Music Assistant", cat="Media", icon="ph-music-notes",
        desc="Music library and streaming bridge for Home Assistant.",
        image="ghcr.io/music-assistant/server:latest", version="2.6.0",
        latest="2.7.1", released=6, changelog="https://github.com/music-assistant/server/releases",
        status="up", uptime=694800, url="https://music.acbc.house", tier="tailnet",
        containers=["music-assistant-server"], tags=[], restart=_D, ports="8095", memLimit=None,
    ),
    "immichframe": dict(
        name="ImmichFrame", cat="Media", icon="ph-monitor",
        desc="Digital photo-frame client pulling from Immich. Local network only.",
        image="ghcr.io/immichframe/immichframe:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=694800, url="https://immichframe.internal.acbc.house", tier="internal",
        containers=["immichframe"], tags=[], restart=_D, ports="8080", memLimit=None,
    ),
    # ── Productivity ──
    "nextcloud": dict(
        name="Nextcloud", cat="Productivity", icon="ph-cloud",
        desc="Files, calendar and contacts. Keycloak SSO via the user_oidc app.",
        image="nextcloud:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://nextcloud.acbc.house", tier="tailnet",
        containers=["nextcloud"], tags=["Keycloak SSO", "User data", "Critical"], restart=_D, ports="80", memLimit="2 GB",
    ),
    "linkwarden": dict(
        name="Linkwarden", cat="Productivity", icon="ph-bookmark-simple",
        desc="Bookmark & link archive. Uses Keycloak for authentication.",
        image="ghcr.io/linkwarden/linkwarden:latest", version="v2.13.1",
        latest="v2.14.0", released=4, changelog="https://github.com/linkwarden/linkwarden/releases",
        status="up", uptime=1051200, url="https://linkwarden.acbc.house", tier="tailnet",
        containers=["linkwarden"], tags=["Keycloak SSO"], restart=_D, ports="3000", memLimit=None,
    ),
    "tandoor": dict(
        name="Tandoor", cat="Productivity", icon="ph-cooking-pot",
        desc="Recipe manager and meal planner. Keycloak SSO enabled.",
        image="vabene1111/recipes:2.6.13", version="2.6.13",
        latest="2.7.0", released=2, changelog="https://github.com/TandoorRecipes/recipes/releases",
        status="up", uptime=1051200, url="https://recipes.acbc.house", tier="public",
        containers=["tandoor"], tags=["Keycloak SSO", "Family"], restart=_D, ports="8080", memLimit=None,
    ),
    "twenty": dict(
        name="Twenty", cat="Productivity", icon="ph-address-book",
        desc="Open-source CRM. Container exited after the last deploy — worker cannot reach Redis.",
        image="twentycrm/twenty:latest", version="v1.8.1",
        latest="v1.9.0", released=2, changelog="https://github.com/twentyhq/twenty/releases",
        status="down", uptime=None, url="https://crm.acbc.house", tier="tailnet",
        containers=["twenty-server-1", "twenty-worker-1"], tags=["Beta"], restart=_D, ports="3000", memLimit="2 GB",
    ),
    "freshrss": dict(
        name="FreshRSS", cat="Productivity", icon="ph-rss",
        desc="RSS aggregator serving feeds to the household readers.",
        image="freshrss/freshrss:latest", version="1.26.3",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://rss.acbc.house", tier="tailnet",
        containers=["freshrss"], tags=[], restart=_D, ports="80", memLimit=None,
    ),
    "youtube_rss_manager": dict(
        name="YouTube RSS", cat="Productivity", icon="ph-youtube-logo",
        desc="Turns YouTube subscriptions into clean RSS feeds for FreshRSS.",
        image="ghcr.io/gizmo385/youtube-rss-manager:sha-5c5381c", version="sha-5c5381c",
        # Pinned with `auto: {follow: latest}`: a new build, not a release.
        latest="sha-fdfa579", released=0.017, follow="latest",
        changelog="https://github.com/gizmo385/youtube-rss-manager/compare/5c5381c...fdfa579",
        status="up", uptime=464400, url="https://youtube-rss.acbc.house", tier="tailnet",
        redirects=["https://yt.acbc.house"],
        containers=["youtube_rss_manager"], tags=[], restart=_D, ports="8080", memLimit=None,
    ),
    "trek": dict(
        name="Trek", cat="Productivity", icon="ph-airplane-takeoff",
        desc="Trip and travel planner — replaced the intended AdventureLog deployment.",
        image="mauriceboe/trek:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=259200, url="https://travel.acbc.house", tier="tailnet",
        containers=["trek"], tags=["Family"], restart=_D, ports="3000", memLimit=None,
    ),
    "servo_bot": dict(
        name="Servo", cat="Productivity", icon="ph-robot",
        desc="Discord bot (gizmo385/servo). No web ingress — talks outbound to Discord.",
        image="ghcr.io/gizmo385/servo:master", version="master",
        latest=None, released=None, changelog=None,
        status="up", uptime=464400, url=None, tier="internal",
        containers=["servo"], tags=[], restart=_D, ports="—", memLimit=None,
    ),
    # ── Home ──
    "home_assistant": dict(
        name="Home Assistant", cat="Home", icon="ph-house-line",
        desc="Home automation hub. Vendored hass-oidc-auth plugin provides Keycloak login.",
        image="ghcr.io/home-assistant/home-assistant:stable", version="stable",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://home.acbc.house", tier="tailnet",
        containers=["home_assistant"], tags=["Host network"], restart=_D, ports="8123", memLimit=None,
    ),
    "motioneye": dict(
        name="motionEye", cat="Home", icon="ph-video-camera",
        desc="NVR frontend for the property cameras.",
        image="ghcr.io/motioneye-project/motioneye:latest", version="0.44.0",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://cameras.acbc.house", tier="tailnet",
        containers=["motioneye"], tags=[], restart=_D, ports="8765", memLimit=None,
    ),
    "mosquitto": dict(
        name="Mosquitto", cat="Home", icon="ph-broadcast",
        desc="MQTT broker bridging Zigbee/Z-Wave devices to Home Assistant. No web UI.",
        image="eclipse-mosquitto:2", version="2",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url=None, tier="internal",
        containers=["mosquitto"], tags=[], restart=_D, ports="1883", memLimit=None,
    ),
    "amniotic": dict(
        name="Amniotic", cat="Home", icon="ph-speaker-high",
        desc="Multi-channel ambient sound machine controlled through Home Assistant over MQTT.",
        image="fmtr/amniotic:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=694800, url=None, tier="internal",
        containers=["amniotic"], tags=[], restart=_D, ports="8007", memLimit=None,
    ),
    # ── Infrastructure ──
    "caddy": dict(
        name="Caddy", cat="Infrastructure", icon="ph-shield-check",
        desc="Reverse proxy and TLS termination. Reads routing from container labels (caddy-docker-proxy).",
        image="alpenglow/caddy (local build)", version="local",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url=None, tier="internal",
        containers=["caddy", "caddy-edge"], tags=["Critical"], restart=_D, ports="80/443/10443", memLimit=None,
    ),
    "postgres": dict(
        name="PostgreSQL", cat="Infrastructure", icon="ph-database",
        desc="Shared Postgres with pgvector. Backed up nightly via pg_dumpall.",
        image="alpenglow/postgres-pgvector (local build)", version="local",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url=None, tier="internal",
        containers=["postgres-postgres-1"], tags=["Critical", "Stateful"], restart="always", ports="5432", memLimit="4 GB",
    ),
    "redis": dict(
        name="Redis", cat="Infrastructure", icon="ph-lightning",
        desc="Cache and job queue shared across services.",
        image="redis:alpine", version="alpine",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url=None, tier="internal",
        containers=["redis-redis-1"], tags=["Stateful"], restart="always", ports="6379", memLimit="512 MB",
    ),
    "keycloak": dict(
        name="Keycloak", cat="Infrastructure", icon="ph-key",
        desc="The SSO identity provider itself — realm acbc.house backs every OIDC integration.",
        image="quay.io/keycloak/keycloak:26.6.4", version="26.6.4",
        latest="26.7.0", released=3, changelog="https://github.com/keycloak/keycloak/releases",
        status="up", uptime=1051200, url="https://sso.acbc.house", tier="public",
        containers=["keycloak-keycloak-1"], tags=["Identity provider", "Critical"], restart="always", ports="8080", memLimit=None,
    ),
    "pihole": dict(
        name="Pi-hole", cat="Infrastructure", icon="ph-funnel",
        desc="Network-wide DNS and ad-blocking, with dnscrypt-proxy upstream. Split-horizon DNS for acbc.house.",
        image="pihole/pihole:2026.05.0", version="2026.05.0",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://pihole.alpenglow.acbc.house", tier="management",
        containers=["pihole", "dnscrypt-proxy"], tags=["Critical"], restart=_D, ports="53/80", memLimit=None,
    ),
    "ollama": dict(
        name="Ollama", cat="Infrastructure", icon="ph-brain",
        desc="Local LLM runtime on the GPU. Powers the updates-tracker digest summaries.",
        image="ollama/ollama:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=694800, url=None, tier="internal",
        containers=["ollama"], tags=["GPU", "Experimental"], restart=_D, ports="11434", memLimit=None,
    ),
    "ddclient": dict(
        name="ddclient", cat="Infrastructure", icon="ph-globe-hemisphere-west",
        desc="Keeps the dynamic DNS record pointed at the current WAN IP.",
        image="lscr.io/linuxserver/ddclient:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url=None, tier="internal",
        containers=["ddclient"], tags=[], restart=_D, ports="—", memLimit=None,
    ),
    "copyparty": dict(
        name="Copyparty", cat="Infrastructure", icon="ph-folder-open",
        desc="Fast file server and drop-box for quick transfers, behind oauth2-proxy.",
        image="copyparty/ac:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=694800, url="https://files.alpenglow.acbc.house", tier="management",
        containers=["copyparty", "copyparty-oauth2-proxy"],
        tags=["Keycloak SSO"], restart=_D, ports="3923", memLimit=None,
    ),
    "attic": dict(
        name="Attic", cat="Infrastructure", icon="ph-package",
        desc="Self-hosted Nix binary cache server.",
        image="ghcr.io/zhaofengli/attic:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=464400, url="https://attic.alpenglow.acbc.house", tier="management",
        containers=["attic"], tags=["Experimental"], restart=_D, ports="8080", memLimit=None,
    ),
    "alpenglow_dashboard": dict(
        name="Alpenglow Dashboard", cat="Infrastructure", icon="ph-mountains",
        desc="This dashboard — at-a-glance health, updates and actions for every Alpenglow service.",
        image="alpenglow/dashboard (local build)", version="local",
        latest=None, released=None, changelog=None,
        status="up", uptime=3600, url="https://dashboard.alpenglow.acbc.house", tier="management",
        containers=["alpenglow_dashboard", "alpenglow-dashboard-oauth2-proxy"],
        tags=["Keycloak SSO"], restart=_D, ports="8080", memLimit=None,
    ),
    # ── Monitoring ──
    "beszel": dict(
        name="Beszel", cat="Monitoring", icon="ph-gauge",
        desc="Lightweight host & container resource monitoring with historical charts.",
        image="henrygd/beszel:latest", version="0.17.4",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://dash.alpenglow.acbc.house", tier="management",
        containers=["beszel", "beszel-agent"], tags=[], restart=_D, ports="8090", memLimit=None,
    ),
    "glances": dict(
        name="Glances", cat="Monitoring", icon="ph-chart-line",
        desc="Real-time system overview across CPU, disk, network and sensors.",
        image="nicolargo/glances:latest", version="5.0.0",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://glances.alpenglow.acbc.house", tier="management",
        containers=["glances"], tags=[], restart=_D, ports="61208", memLimit=None,
    ),
    "uptime_kuma": dict(
        name="Uptime Kuma", cat="Monitoring", icon="ph-heartbeat",
        desc="Uptime monitoring; receives webhook pings from backup and cron scripts.",
        image="louislam/uptime-kuma:2", version="2",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://uptime.alpenglow.acbc.house", tier="management",
        containers=["uptime_kuma"], tags=[], restart=_D, ports="3001", memLimit=None,
    ),
    "updates-tracker": dict(
        name="Updates Tracker", cat="Monitoring", icon="ph-arrows-clockwise",
        desc="Inspects running containers and checks GitHub for newer releases. Feeds this dashboard.",
        image="ghcr.io/gizmo385/image-updates-tracker:main", version="main",
        latest=None, released=None, changelog=None,
        status="up", uptime=464400, url="https://updates.alpenglow.acbc.house", tier="management",
        containers=["updates-tracker-release-feeds-1", "updates-tracker-bot-1"],
        tags=[], restart=_D, ports="8585", memLimit=None,
    ),
    "kopia": dict(
        name="Kopia", cat="Monitoring", icon="ph-archive",
        desc="File-level encrypted backups with a nightly verification pass.",
        image="kopia/kopia:latest", version="0.21.1",
        latest=None, released=None, changelog=None,
        status="up", uptime=1051200, url="https://kopia.alpenglow.acbc.house", tier="management",
        containers=["kopia"], tags=["Critical"], restart=_D, ports="51515", memLimit=None,
    ),
    "cup": dict(
        name="Cup", cat="Monitoring", icon="ph-coffee",
        desc="Lightweight checker for newer tags of running container images.",
        image="ghcr.io/sergi0g/cup:latest", version="latest",
        latest=None, released=None, changelog=None,
        status="up", uptime=259200, url="https://cup.alpenglow.acbc.house", tier="management",
        containers=["cup"], tags=[], restart=_D, ports="8000", memLimit=None,
    ),
}


# ── builders ──────────────────────────────────────────────────────────────────


def _summary(sid: str, s: dict) -> models.ServiceSummary:
    released = _ago(days=s["released"]) if s.get("released") is not None else None
    return models.ServiceSummary(
        id=sid,
        name=s["name"],
        category=s.get("category_override") or s["cat"],
        icon=s["icon"],
        description=s["desc"],
        image=s["image"],
        currentVersion=s["version"],
        latestVersion=s["latest"],
        releasedAt=released,
        changelogUrl=s["changelog"],
        status=s["status"],
        uptimeSeconds=s["uptime"],
        url=s["url"],
        urls=s.get("urls") or ([s["url"]] if s["url"] else []),
        redirectUrls=s.get("redirects") or [],
        tier=s["tier"],
        containers=[
            models.ContainerRef(name=c, status="running" if s["status"] != "down" else "exited")
            for c in s["containers"]
        ],
        tags=list(s["tags"]),
        restartPolicy=s["restart"],
        ports=s["ports"],
        memLimit=s["memLimit"],
    )


def mock_services() -> list[models.ServiceSummary]:
    return [_summary(sid, s) for sid, s in MOCK_SERVICES.items()]


def mock_service_detail(sid: str) -> models.ServiceDetail | None:
    s = MOCK_SERVICES.get(sid)
    if s is None:
        return None
    summary = _summary(sid, s)
    return models.ServiceDetail(
        **summary.model_dump(),
        composePath=f"/services/{sid}/compose.yaml",
        projectName=sid,
        primaryContainer=s["containers"][0] if s["containers"] else None,
    )


def mock_stats(sid: str) -> models.Stats | None:
    s = MOCK_SERVICES.get(sid)
    if s is None:
        return None
    seed = len(sid)
    now = time.time()
    down = s["status"] == "down"
    cpu_base = 0.0 if down else 4.0 + (seed % 7) * 2.5
    mem_base = 0.0 if down else (64 + (seed * 37) % 900) * 1024 * 1024
    cpu, mem = [], []
    for i in range(60):
        t = now - (59 - i) * 15
        wobble = 1 + 0.35 * math.sin(i * 0.6 + seed) + 0.12 * math.sin(i * 1.9 + seed * 2)
        cpu.append(models.StatPoint(t=t, v=round(max(0.0, cpu_base * wobble), 2)))
        mem.append(models.StatPoint(t=t, v=round(max(0.0, mem_base * (1 + 0.05 * math.sin(i * 0.4 + seed))))))
    return models.Stats(
        history=models.StatsHistory(cpu=cpu, mem=mem),
        current=models.StatsCurrent(
            cpuPct=None if down else cpu[-1].v,
            memUsed=None if down else mem[-1].v,
            memLimit=None,
            netIO=None if down else "1.2 MB / 340 kB",
            blockIO=None if down else "18 MB / 4 kB",
            pids=None if down else 6 + seed % 20,
            restarts=3 if down else 0,
        ),
    )


def mock_overview() -> models.Overview:
    services = mock_services()
    up = sum(1 for s in services if s.status != "down")
    down = len(services) - up
    updates = len(mock_updates().services)
    return models.Overview(
        services=models.OverviewServices(up=up, down=down, total=len(services)),
        updates=models.OverviewUpdates(count=updates, security=models.SecurityCounts(actNow=1, nextUpgrade=1, waitingUpstream=1, notAffected=1, waiting=1)),
        monitors=models.OverviewMonitors(
            up=23, total=24, note="1 in maintenance",
            monitors=[
                models.MonitorRef(name="Immich", status="down"),
                models.MonitorRef(name="Jellyfin", status="up"),
                models.MonitorRef(name="Postgres", status="up"),
                models.MonitorRef(name="dpool health", status="up"),
            ],
            url="https://uptime.alpenglow.acbc.house",
        ),
        backups=models.OverviewBackups(
            pgAgo=_ago(hours=3), kopiaAgo=_ago(hours=6),
            pgAt="2026-07-11 02:00 MDT", kopiaAt="2026-07-11 05:10 MDT",
            ok=True,
        ),
        host=models.OverviewHost(
            load1=0.62, load5=0.55, load15=0.48, cpuPct=18.0,
            memUsed=41.2 * 2**30, memTotal=64 * 2**30,
            swapUsed=0.3 * 2**30, swapTotal=8 * 2**30,
            cpuTemp=47.5, uptime=737378,
        ),
        storage=models.OverviewStorage(
            pools=[
                models.StoragePool(name="rpool", state="ONLINE", used=89 * 2**30,
                                   size=240 * 2**30, rawUsed=89 * 2**30,
                                   rawSize=240 * 2**30, scrubAgo=_ago(days=4), errors=0),
                models.StoragePool(name="dpool", state="ONLINE",
                                   used=1.9 * 2**40, size=7.1 * 2**40,
                                   rawUsed=2.9 * 2**40, rawSize=10.9 * 2**40,
                                   scrubAgo=_ago(days=4), errors=0),
            ],
            fs=[
                models.StorageFs(label="/data (dpool)", used=8.4 * 2**40, size=16 * 2**40, pct=52.0),
                models.StorageFs(label="/ (rpool)", used=89 * 2**30, size=240 * 2**30, pct=37.0),
            ],
        ),
        polledAt=datetime.now(timezone.utc).isoformat(),
        meta=models.OverviewMeta(host="alpenglow", branch="main"),
    )


def mock_host_charts() -> models.HostCharts:
    """Synthetic ~2h of one-minute host samples for the Overview chart card."""
    n = 120
    step = 60.0
    now = time.time()

    def series(base: float, amp: float, period: float, phase: float) -> list[models.StatPoint]:
        return [
            models.StatPoint(
                t=now - (n - 1 - i) * step,
                v=round(base + amp * math.sin(i / period + phase), 2),
            )
            for i in range(n)
        ]

    return models.HostCharts(
        cpu=series(18.0, 9.0, 7.0, 0.0),
        mem=series(52.0, 4.0, 11.0, 1.3),
        temp=series(47.0, 3.0, 9.0, 0.6),
        bandwidth=series(160_000, 90_000, 5.0, 2.1),
    )


def mock_beszel_containers(detail: models.ServiceDetail) -> list[models.BeszelContainer]:
    """Synthetic Beszel per-container stats for a service's containers.

    Only the running containers are "tracked" (mirrors Beszel, which reports
    stats for running containers), so stopped ones are omitted.
    """
    n = 60
    step = 60.0
    now = time.time()

    def series(base: float, amp: float, period: float, phase: float) -> list[models.StatPoint]:
        return [
            models.StatPoint(
                t=now - (n - 1 - j) * step,
                v=round(max(0.0, base + amp * math.sin(j / period + phase)), 2),
            )
            for j in range(n)
        ]

    out: list[models.BeszelContainer] = []
    for i, c in enumerate(detail.containers):
        if c.status == "down":
            continue
        cpu = round(0.5 + 2.3 * ((i * 7 + 3) % 9) / 3.0, 2)
        memory = round(80.0 + 90.0 * ((i * 5 + 2) % 7), 2)
        out.append(
            models.BeszelContainer(
                name=c.name,
                cpu=cpu,
                memory=memory,
                net=round(10.0 + i * 3.5, 1),
                status="running",
                image=detail.image,
                cpuHistory=series(cpu, 1.2 + i * 0.1, 6.0 + i, 0.4 * i),
                memHistory=series(memory, 20.0, 9.0 + i, 0.7 * i),
            )
        )
    return out


# What upgrades-board would report for a few of the mock updates.
_MOCK_VERDICTS = [
    ("Easy", "#2e7d32", "Bug-fix patch with no migrations or config changes."),
    ("Needs care", "#f9a825", "Changes the default database pool size; check your overrides first."),
    ("Waiting for assessment", "#9e9e9e", None),
]


def _mock_security(sid: str) -> dict:
    from . import security  # avoids an import cycle

    return security._mock_entry_fields().get(sid, {})


def mock_updates() -> models.Updates:
    entries = []
    for sid, s in MOCK_SERVICES.items():
        if not s["latest"]:
            continue
        verdict = {}
        if not s.get("follow") and len([e for e in entries if not e.source]) < len(_MOCK_VERDICTS):
            name, color, note = _MOCK_VERDICTS[len([e for e in entries if not e.source])]
            verdict = dict(verdict=name, verdictColor=color, verdictNote=note,
                           cardUrl=f"https://board.example/tasks/{len(entries) + 1}")
        entries.append(models.UpdateEntry(
            id=sid,
            name=s["name"],
            icon=s["icon"],
            image=s["image"],
            currentVersion=s["version"],
            latestVersion=s["latest"],
            updated=s.get("updated", False),
            releasedAt=_ago(days=s["released"]) if s.get("released") is not None else None,
            changelogUrl=s["changelog"],
            source="follow" if s.get("follow") else None,
            followTag=s.get("follow"),
            **verdict,
            **_mock_security(sid),
        ))
    if "mosquitto" in MOCK_SERVICES:  # a rebuilt tag (integrations/follows.py)
        s = MOCK_SERVICES["mosquitto"]
        entries.append(models.UpdateEntry(
            id="mosquitto", name=s["name"], icon=s["icon"], image="eclipse-mosquitto",
            currentVersion="2.1.2-alpine", latestVersion="2.1.2-alpine", releasedAt=_ago(days=2),
            changelogUrl=None, source="rebuild",
        ))
    # A Dockerfile base image (builds.py): Update repins it there and rebuilds.
    entries.append(models.UpdateEntry(
        id="cve-scanner", name="CVE Scanner", icon="ph-shield-check", image="anchore/syft",
        currentVersion="v1.57.2", latestVersion="v1.58.0", releasedAt=_ago(days=1),
        changelogUrl="https://github.com/anchore/syft/releases", baseImage=True,
        verdict="Easy", verdictColor="#2e7d32",
        verdictNote="New package catalogers; no CLI or output changes the scanner relies on.",
    ))
    return models.Updates(
        services=entries,
        lastUpdated=_ago(minutes=12),
        refreshing=False,
        trackerUnavailable=False,
    )


# Custom builds (builds.py): id → when its image was last built. Rebuilds in
# mock mode update it.
MOCK_BUILT_AT: dict[str, str] = {
    "alpenglow_dashboard": _ago(hours=26),
    "caddy": _ago(days=9),
    "claude-dispatcher": _ago(days=4),
    "cve-scanner": _ago(days=2),
    "postgres": _ago(days=21),
    "youtube_rss_manager": _ago(hours=7),
}

_MOCK_BUILDS = [
    ("alpenglow_dashboard", "Alpenglow Dashboard", "ph-squares-four", "./app", ["dashboard"],
     ["node:24-slim", "python:3.13-slim"]),
    ("caddy", "Caddy", "ph-globe", ".", ["caddy", "caddy-edge"], ["caddy:2.11.9-builder", "caddy:2.11.9"]),
    ("claude-dispatcher", "Claude Dispatcher", "ph-terminal-window", "./app", ["dispatcher"], ["python:3.13-slim"]),
    ("cve-scanner", "CVE Scanner", "ph-shield-check", "./app", ["scanner"],
     ["anchore/syft:v1.57.2", "anchore/grype:v0.122.1", "python:3.13-slim"]),
    ("postgres", "Postgres", "ph-database", ".", ["postgres"], ["postgres:17.10"]),
    ("youtube_rss_manager", "YouTube RSS", "ph-youtube-logo", "/home/chris/workspace/youtube-rss-manager",
     ["youtube_rss_downloader"], ["python:3.13-slim"]),
]


def mock_builds(rebuilding: dict[str, str], errors: dict[str, str]) -> models.CustomBuilds:
    return models.CustomBuilds(builds=[
        models.CustomBuild(
            id=sid, name=name, icon=icon, context=context, services=services, bases=bases,
            builtAt=MOCK_BUILT_AT.get(sid), rebuilding=rebuilding.get(sid), rebuildError=errors.get(sid),
        )
        for sid, name, icon, context, services, bases in _MOCK_BUILDS
    ])


def mock_action(sid: str, action: str) -> models.ActionResponse:
    return models.ActionResponse(accepted=True, jobId=f"mock-{action}-{sid}-{uuid.uuid4().hex[:8]}")


def mock_compose_text(sid: str) -> str | None:
    """Prefer the real compose.yaml from the repo checkout; fall back to a stub."""
    if sid not in MOCK_SERVICES:
        return None
    path = SERVICES_ROOT / sid / "compose.yaml"
    try:
        return path.read_text()
    except OSError:
        s = MOCK_SERVICES[sid]
        return (
            "# mock compose (real file unavailable at {})\n"
            "services:\n  {}:\n    image: {}\n    restart: {}\n".format(path, sid, s["image"], s["restart"])
        )


def mock_log_lines(sid: str) -> list[str]:
    s = MOCK_SERVICES.get(sid)
    if s is None:
        return []
    name = s["containers"][0] if s["containers"] else sid
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    if s["status"] == "down":
        return [
            f"{name} | {ts} [worker] connecting to redis at redis:6379",
            f"{name} | {ts} ECONNREFUSED redis:6379 — retry 1/5",
            f"{name} | {ts} ECONNREFUSED redis:6379 — retry 5/5",
            f"{name} | {ts} fatal: could not reach message queue, exiting",
            f"{name} | {ts} container exited with code 1",
        ]
    port = str(s["ports"]).split("/")[0]
    return [
        f"{name} | {ts} starting {sid} {s['version']}",
        f"{name} | {ts} loaded configuration from /config",
        f"{name} | {ts} listening on :{port}",
        f"{name} | {ts} GET /api/health 200 3ms",
        f"{name} | {ts} scheduled task \"housekeeping\" completed",
        f"{name} | {ts} GET /api/health 200 2ms",
    ]


# ── Agents (claude-dispatcher) ───────────────────────────────────────────────

_SECURITY_VERDICTS = [("Not affected", "2e7d32"), ("Waiting on upstream", "5c8fc2"), ("Next upgrade", "f9a825"),
                      ("Act now", "c62828")]
_UPGRADE_VERDICTS = [("Easy", "2e7d32"), ("Needs care", "f9a825"), ("Hold", "c62828")]


def _mock_agent(name: str, description: str, project: int, egress: list[str], verdicts) -> dict:
    return {
        "name": name,
        "description": description,
        "tools": ["WebSearch", "WebFetch", "Read", "Grep", "Glob"],
        "egress": ["api.anthropic.com", *egress],
        "model": None,
        "runtime": None,
        "customImage": False,
        "inputs": {"repo": {"name": "gizmo385/alpenglow", "ref": None, "paths": []}},
        "brokers": {"signoz": None, "docker": None},
        "limits": {"maxTurns": 30, "timeoutMinutes": 20, "memory": "2g", "cpus": 1.0, "runsPerDay": None,
                   "maxConcurrent": 1},
        "triggers": {"vikunja": {"projects": [project], "users": ["chris@acbc.house", "adam@acbc.house"]},
                     "manual": True},
        "output": {"vikunja": {"buckets": {"working": "Assessing", "replied": "Done"},
                               "verdicts": [{"name": v, "color": c} for v, c in verdicts]}},
    }


_MOCK_RUNS = [
    # id, agent, title, status, minutes ago, took (s), turns, cost, verdict
    ("4f1c2a9b7e01", "security", "Servo: 46 open security findings", "running", 2, None, None, None, None),
    ("a83e5d10c2f4", "upgrade", "tandoor: 2.1.3 → 2.1.4", "queued", 1, None, None, None, None),
    ("5a1b2c3d4e04", "assistant", "The pinned Linkwarden is 2.11 now, so drop the wget fallback there", "done", 2, 41, 5, 0.09, None),
    ("5a1b2c3d4e03", "assistant", "Do the same for Tandoor, and have the script flag any service that doesn't ask its own health endpoint", "done", 4, 96, 11, 0.27, None),
    ("5a1b2c3d4e02", "assistant", "Fix it there too, and keep the old path as a fallback in case the API route is missing on older builds of the image we still pin", "done", 6, 74, 9, 0.21, None),
    ("5a1b2c3d4e01", "assistant", "Why does Linkwarden's healthcheck use wget? It looks like the image ships curl too, and the API has a /health route we could hit instead of the login page", "done", 12, 58, 7, 0.16, None),
    ("7c2e91d04ab5", "ops", "Why did Immich restart last night?", "done", 20, 96, 11, 0.42, None),
    ("dcdeee175c3c", "security", "Servo: 46 open security findings", "done", 55, 212, 14, 0.61, "Waiting on upstream"),
    ("9b20e4c7a1d3", "upgrade", "jellyfin: 10.11.2 → 10.11.4", "done", 180, 141, 9, 0.38, "Easy"),
    ("1e7f9a3c5b28", "security", "Immich: 12 open security findings", "done", 300, 260, 18, 0.84, "Next upgrade"),
    ("6c4d8b2e0f17", "upgrade", "home-assistant: 2026.11.3 → 2026.12.0", "done", 1440, 330, 22, 1.12, "Needs care"),
    ("e2a9c7f5d3b1", "security", "Caddy: 3 open security findings", "failed", 1500, 1200, None, None, None),
    ("38b1f6d4a9e2", "security", "Vikunja: 7 open security findings", "done", 2900, 175, 11, 0.47, "Not affected"),
    ("7d5e3c1b9f40", "upgrade", "caddy: 2.10.2 → 2.11.0", "done", 4300, 205, 13, 0.55, "Hold"),
    # Earlier assistant conversations, one question each.
    ("6b2d4f8a1c03", "assistant", "Which services still pull :latest instead of a pinned tag?", "done", 1560, 64, 6, 0.12, None),
    ("6b2d4f8a1c02", "assistant", "Why is Jellyfin transcoding on the CPU when the GPU is passed through?", "done", 2880, 122, 10, 0.31, None),
    ("6b2d4f8a1c01", "assistant", "How much disk are the Immich thumbnails using, and can we move them to the HDD pool?", "failed", 5800, 300, 15, 0.22, None),
]

# MOCK_SESSION_STATE picks what became of the assistant session's changes
# (mockup of per-turn diffs): fresh (default), nochange (a 5th turn that
# changed nothing), pr-open (#61 has turns 2-3, turn 4 is new), pr-nothing-new
# (#61 has everything, turn 5 changed nothing), merged (#61 with turns 2-3 was
# merged, turn 4 came after), applied (turns 2-3 committed to the server).
_MOCK_SESSION_STATE = os.environ.get("MOCK_SESSION_STATE", "fresh")
if _MOCK_SESSION_STATE in ("nochange", "pr-nothing-new"):
    _MOCK_RUNS.insert(0, ("5a1b2c3d4e05", "assistant", "Does Tandoor's image have python, or should the check use wget only?",
                          "done", 1, 33, 4, 0.06, None))

# Started with the Run button rather than from a card.
_MOCK_MANUAL = {"a83e5d10c2f4", "9b20e4c7a1d3", "7c2e91d04ab5", "5a1b2c3d4e01", "5a1b2c3d4e02", "5a1b2c3d4e03", "5a1b2c3d4e04", "5a1b2c3d4e05"}

# One assistant session: a question, then a follow-up asking for a change.
_MOCK_SESSION = "5e55a1b2c3d4"


def _mock_session_of(rid: str) -> str:
    """The main session's runs share it; each earlier question is its own."""
    return _MOCK_SESSION if rid.startswith("5a1b2c3d4e") else f"5e55{rid}"
_MOCK_REQUESTS = {
    "5a1b2c3d4e01": "Why does Linkwarden's healthcheck use wget? Could it use the API's /health instead?",
    "5a1b2c3d4e02": "Fix it there too, and keep the old path as a fallback",
    "5a1b2c3d4e03": "Do the same for Tandoor, and have the script flag any service that doesn't ask its own health endpoint",
    "5a1b2c3d4e04": "The pinned Linkwarden is 2.11 now, so drop the wget fallback there",
    "5a1b2c3d4e05": "Does Tandoor's image have python, or should the check use wget only?",
}
_MOCK_CHANGES = {
    "5a1b2c3d4e02": (
        "diff --git a/linkwarden/compose.yaml b/linkwarden/compose.yaml\n"
        "index 3b1c2d4..9f8e7a6 100644\n"
        "--- a/linkwarden/compose.yaml\n"
        "+++ b/linkwarden/compose.yaml\n"
        "@@ -21,7 +21,8 @@ services:\n"
        "     healthcheck:\n"
        "-      test: [\"CMD\", \"wget\", \"-q\", \"--spider\", \"http://localhost:3000/\"]\n"
        "+      test: [\"CMD-SHELL\", \"node -e \\\"fetch('http://localhost:3000/api/v1/health')"
        ".then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))\\\" || wget -q --spider http://localhost:3000/\"]\n"
        "       interval: 30s\n"
        "       timeout: 5s\n"
        "+      start_period: 20s\n"
        "diff --git a/scripts/healthchecks.py b/scripts/healthchecks.py\n"
        "index 1a2b3c4..5d6e7f8 100644\n"
        "--- a/scripts/healthchecks.py\n"
        "+++ b/scripts/healthchecks.py\n"
        "@@ -8,14 +8,19 @@ from pathlib import Path\n"
        " import yaml\n"
        " \n"
        " REPO = Path(__file__).resolve().parent.parent\n"
        "-PROBE = \"wget -q --spider\"\n"
        "+# Prefer each service's own health endpoint; `/` only proves the proxy answers.\n"
        "+PROBES = {\n"
        "+    \"linkwarden\": \"/api/v1/health\",\n"
        "+    \"tandoor\": \"/api/health/\",\n"
        "+}\n"
        " \n"
        " \n"
        " def healthcheck_of(name: str, service: dict) -> list[str] | None:\n"
        "     \"\"\"The compose healthcheck test for a service, if it has one.\"\"\"\n"
        "-    test = service.get(\"healthcheck\", {}).get(\"test\")\n"
        "-    return test if isinstance(test, list) else None\n"
        "+    check = service.get(\"healthcheck\") or {}\n"
        "+    test = check.get(\"test\")\n"
        "+    if isinstance(test, str):\n"
        "+        return [\"CMD-SHELL\", test]\n"
        "+    return test if isinstance(test, list) else None\n"
        " \n"
        " \n"
        " def main() -> int:\n"
    ),
}

# Sites the assistant was refused, and the ones allowed from its run page
# (kept in memory, so the Allow button can be tried in mock mode).
# What each turn changed on its own (mockup of per-turn diffs): turn 2 is the
# whole of _MOCK_CHANGES["5a1b2c3d4e02"]; turns 3 and 4 build on it.
_NODE_PROBE = ("node -e \\\"fetch('http://localhost:3000/api/v1/health')"
               ".then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))\\\"")
_TANDOOR = (
    "diff --git a/tandoor/compose.yaml b/tandoor/compose.yaml\n"
    "index 4c5d6e7..8a9b0c1 100644\n"
    "--- a/tandoor/compose.yaml\n"
    "+++ b/tandoor/compose.yaml\n"
    "@@ -33,4 +33,6 @@ services:\n"
    "     healthcheck:\n"
    "-      test: [\"CMD\", \"wget\", \"-q\", \"--spider\", \"http://localhost:8080/\"]\n"
    "+      test: [\"CMD-SHELL\", \"python -c \\\"import urllib.request as u; u.urlopen('http://localhost:8080/api/health/')\\\""
    " || wget -q --spider http://localhost:8080/\"]\n"
    "       interval: 30s\n"
    "       timeout: 5s\n"
    "+      start_period: 30s\n"
)
_TURN3_SCRIPT = (
    "diff --git a/scripts/healthchecks.py b/scripts/healthchecks.py\n"
    "index 5d6e7f8..b7c8d9e 100644\n"
    "--- a/scripts/healthchecks.py\n"
    "+++ b/scripts/healthchecks.py\n"
    "@@ -24,13 +24,23 @@ def healthcheck_of(name: str, service: dict) -> list[str] | None:\n"
    "     return test if isinstance(test, list) else None\n"
    " \n"
    " \n"
    "+def missing_probe(name: str, test: list[str]) -> str | None:\n"
    "+    \"\"\"Why a service's healthcheck doesn't ask its own health endpoint, if it doesn't.\"\"\"\n"
    "+    path = PROBES.get(name)\n"
    "+    if path is None or any(path in part for part in test):\n"
    "+        return None\n"
    "+    return f\"{name}: the healthcheck doesn't ask {path}\"\n"
    "+\n"
    "+\n"
    " def main() -> int:\n"
    "     problems = []\n"
    "     for name, service in services():\n"
    "         test = healthcheck_of(name, service)\n"
    "         if test is None:\n"
    "             problems.append(f\"{name}: no healthcheck\")\n"
    "+        elif why := missing_probe(name, test):\n"
    "+            problems.append(why)\n"
    "     for p in problems:\n"
    "         print(p)\n"
    "     return 1 if problems else 0\n"
)
_TURN4 = (
    "diff --git a/linkwarden/compose.yaml b/linkwarden/compose.yaml\n"
    "index 9f8e7a6..2e3f4a5 100644\n"
    "--- a/linkwarden/compose.yaml\n"
    "+++ b/linkwarden/compose.yaml\n"
    "@@ -21,5 +21,5 @@ services:\n"
    "     healthcheck:\n"
    f"-      test: [\"CMD-SHELL\", \"{_NODE_PROBE} || wget -q --spider http://localhost:3000/\"]\n"
    f"+      test: [\"CMD-SHELL\", \"{_NODE_PROBE}\"]\n"
    "       interval: 30s\n"
    "       timeout: 5s\n"
    "       start_period: 20s\n"
)
_SCRIPT_SO_FAR = (
    "diff --git a/scripts/healthchecks.py b/scripts/healthchecks.py\n"
    "index 1a2b3c4..b7c8d9e 100644\n"
    "--- a/scripts/healthchecks.py\n"
    "+++ b/scripts/healthchecks.py\n"
    "@@ -8,25 +8,40 @@ from pathlib import Path\n"
    " import yaml\n"
    " \n"
    " REPO = Path(__file__).resolve().parent.parent\n"
    "-PROBE = \"wget -q --spider\"\n"
    "+# Prefer each service's own health endpoint; `/` only proves the proxy answers.\n"
    "+PROBES = {\n"
    "+    \"linkwarden\": \"/api/v1/health\",\n"
    "+    \"tandoor\": \"/api/health/\",\n"
    "+}\n"
    " \n"
    " \n"
    " def healthcheck_of(name: str, service: dict) -> list[str] | None:\n"
    "     \"\"\"The compose healthcheck test for a service, if it has one.\"\"\"\n"
    "-    test = service.get(\"healthcheck\", {}).get(\"test\")\n"
    "-    return test if isinstance(test, list) else None\n"
    "+    check = service.get(\"healthcheck\") or {}\n"
    "+    test = check.get(\"test\")\n"
    "+    if isinstance(test, str):\n"
    "+        return [\"CMD-SHELL\", test]\n"
    "+    return test if isinstance(test, list) else None\n"
    "+\n"
    "+\n"
    "+def missing_probe(name: str, test: list[str]) -> str | None:\n"
    "+    \"\"\"Why a service's healthcheck doesn't ask its own health endpoint, if it doesn't.\"\"\"\n"
    "+    path = PROBES.get(name)\n"
    "+    if path is None or any(path in part for part in test):\n"
    "+        return None\n"
    "+    return f\"{name}: the healthcheck doesn't ask {path}\"\n"
    " \n"
    " \n"
    " def main() -> int:\n"
    "     problems = []\n"
    "     for name, service in services():\n"
    "         test = healthcheck_of(name, service)\n"
    "         if test is None:\n"
    "             problems.append(f\"{name}: no healthcheck\")\n"
    "+        elif why := missing_probe(name, test):\n"
    "+            problems.append(why)\n"
    "     for p in problems:\n"
    "         print(p)\n"
    "     return 1 if problems else 0\n"
)
_LINKWARDEN_SO_FAR = (
    "diff --git a/linkwarden/compose.yaml b/linkwarden/compose.yaml\n"
    "index 3b1c2d4..2e3f4a5 100644\n"
    "--- a/linkwarden/compose.yaml\n"
    "+++ b/linkwarden/compose.yaml\n"
    "@@ -21,7 +21,8 @@ services:\n"
    "     healthcheck:\n"
    "-      test: [\"CMD\", \"wget\", \"-q\", \"--spider\", \"http://localhost:3000/\"]\n"
    f"+      test: [\"CMD-SHELL\", \"{_NODE_PROBE}\"]\n"
    "       interval: 30s\n"
    "       timeout: 5s\n"
    "+      start_period: 20s\n"
)
_MOCK_TURN_CHANGES = {
    "5a1b2c3d4e02": _MOCK_CHANGES["5a1b2c3d4e02"],
    "5a1b2c3d4e03": _TURN3_SCRIPT + _TANDOOR,
    "5a1b2c3d4e04": _TURN4,
}
_MOCK_CHANGES["5a1b2c3d4e03"] = _MOCK_CHANGES["5a1b2c3d4e02"].split("diff --git a/scripts")[0] + _SCRIPT_SO_FAR + _TANDOOR
_MOCK_CHANGES["5a1b2c3d4e04"] = _LINKWARDEN_SO_FAR + _SCRIPT_SO_FAR + _TANDOOR
_MOCK_CHANGES["5a1b2c3d4e05"] = _MOCK_CHANGES["5a1b2c3d4e04"]
if _MOCK_SESSION_STATE == "merged":
    # #61 (turns 2-3) was merged, so the repo copy started over from main.
    _MOCK_CHANGES["5a1b2c3d4e04"] = _TURN4


def _mock_session_history() -> tuple[list[dict], dict | None, dict]:
    """What became of the session's changes, per MOCK_SESSION_STATE: events
    between turns, the change since the last pull request or server commit,
    and the session fields that go with it."""
    pr = {"number": 61, "url": "https://github.com/gizmo385/alpenglow/pull/61"}
    by = "chris@acbc.house"
    state = _MOCK_SESSION_STATE
    if state == "pr-open":
        return ([{"kind": "pr-opened", "afterRun": "5a1b2c3d4e03", **pr, "by": by, "at": _ago(minutes=3)}],
                {"kind": "pr", **pr, "diff": _TURN4}, {"prNumber": 61, "prUrl": pr["url"]})
    if state == "pr-nothing-new":
        return ([{"kind": "pr-opened", "afterRun": "5a1b2c3d4e03", **pr, "by": by, "at": _ago(minutes=3)},
                 {"kind": "pr-updated", "afterRun": "5a1b2c3d4e04", **pr, "by": by, "at": _ago(minutes=2)}],
                {"kind": "pr", **pr, "diff": ""}, {"prNumber": 61, "prUrl": pr["url"]})
    if state == "merged":
        return ([{"kind": "pr-opened", "afterRun": "5a1b2c3d4e03", **pr, "by": by, "at": _ago(minutes=4)},
                 {"kind": "pr-merged", "afterRun": "5a1b2c3d4e03", **pr, "by": "gizmo385", "at": _ago(minutes=3)}],
                {"kind": "merged", **pr, "diff": _TURN4}, {})
    if state == "applied":
        return ([{"kind": "applied", "afterRun": "5a1b2c3d4e03", "commit": "c0ffee4d2b19a7", "by": by,
                  "at": _ago(minutes=3)}],
                {"kind": "applied", "commit": "c0ffee4d2b19a7", "diff": _TURN4},
                {"appliedCommit": "c0ffee4d2b19a7", "appliedBy": by, "appliedAt": _ago(minutes=3)})
    return [], None, {}

_MOCK_BLOCKED = {"5a1b2c3d4e02": {"ghcr.io": 2}}
_MOCK_APPROVED: list[dict] = []
_MOCK_KEPT_BLOCKED: list[dict] = []


_MOCK_PR: dict = {}


def open_pull_request() -> dict:
    created = not _MOCK_PR
    _MOCK_PR.update(number=61, url="https://github.com/gizmo385/alpenglow/pull/61")
    return {**_MOCK_PR, "created": created}


_MOCK_REPO_UPDATE: dict = {"asked": False}


def update_repo() -> dict:
    _MOCK_REPO_UPDATE["asked"] = True
    return {"ok": True, "detail": "the next message gets a newer copy"}


def block_site(host: str) -> None:
    _MOCK_APPROVED[:] = [s for s in _MOCK_APPROVED if s["host"] != host]
    if not any(s["host"] == host for s in _MOCK_KEPT_BLOCKED):
        _MOCK_KEPT_BLOCKED.append({"host": host, "blockedBy": "chris@acbc.house",
                                   "blockedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat()})


def approve_site(host: str) -> None:
    _MOCK_KEPT_BLOCKED[:] = [s for s in _MOCK_KEPT_BLOCKED if s["host"] != host]
    if not any(s["host"] == host for s in _MOCK_APPROVED):
        _MOCK_APPROVED.append({"host": host, "approvedBy": "chris@acbc.house",
                               "approvedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat()})


_MOCK_RESULTS = {
    "dcdeee175c3c": (
        "Verdict: Waiting on upstream. The two reachable findings are in OpenSSL 3.0.15 in the base image, and the "
        "newest Servo image still ships it.\n\n"
        "- CVE-2026-1102 (OpenSSL, High): affects TLS clients; Servo makes outbound TLS calls to fetch feeds, so it "
        "is reachable, but needs a malicious server. Fixed in Debian's 3.0.16-1, not yet in any Servo image.\n"
        "- The other 44 are in perl, ncurses and util-linux in the base image, which Servo never runs. Suggest one "
        "ignore entry per package in cve-scanner/ignore.yaml.\n"
        "- Servo is tailnet only, which keeps the exposure low."
    ),
    "e2a9c7f5d3b1": "Stopped after 20 minutes.",
    "5a1b2c3d4e01": (
        "It uses wget because the image had it when the healthcheck was written, and `/` is the only path that "
        "answers without signing in.\n\n"
        "- `linkwarden/compose.yaml` line 22 runs `wget -q --spider http://localhost:3000/`.\n"
        "- Linkwarden 2.9 added `GET /api/v1/health`, which checks the database too, so it's the better probe.\n"
        "- The image is Node-based, so `node -e \"fetch(...)\"` works without wget.\n\n"
        "Want me to switch it? I'd keep `/` as a fallback in case an older image is pinned."
    ),
    "5a1b2c3d4e02": (
        "Done: the healthcheck now asks `/api/v1/health` with Node's `fetch`, and falls back to the old `wget` on `/`.\n\n"
        "- I also added `start_period: 20s`, since the first check ran before migrations finished.\n"
        "- The diff is below. It isn't pushed anywhere until you open a pull request from it.\n\n"
        "The new check:\n\n"
        "```yaml\n"
        "healthcheck:\n"
        "  test: [\"CMD-SHELL\", \"node -e \\\"fetch('http://localhost:3000/api/v1/health')\\\" || wget -q --spider http://localhost:3000/\"]\n"
        "  interval: 30s\n"
        "  start_period: 20s  # migrations\n"
        "```"
    ),
    "5a1b2c3d4e03": (
        "Done: Tandoor's healthcheck now asks `/api/health/` with Python's `urllib`, falling back to `wget` on `/`, and "
        "`scripts/healthchecks.py` flags any service in `PROBES` whose healthcheck doesn't ask its endpoint.\n\n"
        "- Tandoor gets `start_period: 30s`; its first boot runs migrations too."
    ),
    "5a1b2c3d4e04": (
        "Done: Linkwarden's healthcheck only asks `/api/v1/health` now. 2.11 has had the route since 2.9, so the "
        "fallback could only hide a real failure."
    ),
    "5a1b2c3d4e05": (
        "It has python: Tandoor's image is `python:3.12-alpine` based, and `recipes/manage.py` runs at boot. "
        "The `urllib` check is fine, and I didn't change anything."
    ),
    "7c2e91d04ab5": (
        "Immich's server ran out of memory at 2:14 AM Mountain (09:14 UTC) while generating thumbnails for a big "
        "upload, and Docker restarted it.\n"
        "- `immich-server` shows OOMKilled and restart count 1; it came back healthy at 2:15 AM.\n"
        "- Its logs show the thumbnail job for 1,240 new photos starting at 2:02 AM, then nothing until the restart.\n"
        "- `immich/compose.yaml` caps it at 2g (`mem_limit`), and the machine-learning container shares that load.\n"
        "- To avoid a repeat, raise `mem_limit` to 4g in `immich/compose.yaml`, or lower the thumbnail job's "
        "concurrency in Immich's settings. See [the job docs](https://immich.app/docs/administration/jobs)."
    ),
}


def _mock_run(row, with_result: bool) -> dict:
    rid, agent, title, status, ago, took, turns, cost, verdict = row
    created = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=ago)
    started = created + timedelta(seconds=4) if status != "queued" else None
    finished = started + timedelta(seconds=took) if took is not None and started else None
    run = {
        "id": rid, "profile": agent, "trigger": "vikunja.task.created", "taskId": 100 + len(rid) + ago % 97,
        "title": title, "requestedBy": "chris@acbc.house", "status": status, "createdAt": created.isoformat(),
        "startedAt": started.isoformat() if started else None, "finishedAt": finished.isoformat() if finished else None,
        "turns": turns, "costUsd": cost, "verdict": verdict,
        "repo": "gizmo385/alpenglow@e03d6ba189ca" if status != "queued" else None,
    }
    if rid in _MOCK_MANUAL:
        run.update(trigger="dashboard", taskId=None)
    run["sessionId"] = _mock_session_of(rid) if agent == "assistant" else None
    if with_result:
        run["result"] = _MOCK_RESULTS.get(rid) or (f"Verdict: {verdict}. Looks fine." if verdict else None)
        run["request"] = _MOCK_REQUESTS.get(rid, title)
        run["changes"] = _MOCK_CHANGES.get(rid)
        run["blocked"] = _MOCK_BLOCKED.get(rid)
    return run


def _mock_agents() -> list[dict]:
    security = _mock_agent("security", "Assesses one service's open CVE findings, or answers a security question. Read-only tools and a copy of the alpenglow repo.", 5,
                           ["github.com", "api.osv.dev", "nvd.nist.gov", "cisa.gov", "api.first.org"],
                           _SECURITY_VERDICTS)
    upgrade = _mock_agent("upgrade", "Assesses one image upgrade. No repository, read-only tools.", 2,
                          ["github.com", "hub.docker.com", "api.osv.dev", "jellyfin.org", "home-assistant.io"],
                          _UPGRADE_VERDICTS)
    ops = _mock_agent("ops", "Investigates the home server from its logs, traces and containers. Read-only, no web "
                      "access.", 0, [], [])
    ops.update(tools=["Read", "Grep", "Glob"], egress=["api.anthropic.com"],
               brokers={"signoz": {"allow": ["services", "logs", "traces", "metric_names", "metrics"], "services": ["*"],
                                   "metrics": ["*"], "maxHours": 48},
                        "docker": {"allow": ["containers", "inspect", "logs"], "containers": ["*"],
                                   "logLines": 300}},
               triggers={"vikunja": {"projects": [], "users": []}, "manual": True}, sessions=True,
               output={"vikunja": {"buckets": {"working": "", "replied": ""}, "verdicts": []}})
    assistant = _mock_agent("assistant", "Answers questions about the home server and makes changes in a copy of "
                            "its repo. Replies continue the conversation.", 0,
                            ["github.com", "githubusercontent.com", "docs.docker.com"], [])
    assistant.update(tools=["Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Bash", "WebSearch", "WebFetch"],
                     limits={"maxTurns": 60, "timeoutMinutes": 30, "memory": "2g", "cpus": 2.0, "runsPerDay": 30,
                             "maxConcurrent": 1},
                     triggers={"vikunja": {"projects": [], "users": []}, "manual": True}, sessions=True, approvals=True,
                     output={"vikunja": {"buckets": {"working": "", "replied": ""}, "verdicts": []}})
    out = []
    for a in (security, upgrade, ops, assistant):
        mine = [r for r in _MOCK_RUNS if r[1] == a["name"]]
        week = [r for r in mine if r[4] < 7 * 1440]
        a["week"] = {"runs": len(week), "failed": sum(r[3] == "failed" for r in week),
                     "costUsd": round(sum(r[7] or 0 for r in week), 2)}
        a["runsToday"] = sum(r[4] < 600 for r in mine)
        a["lastRun"] = _mock_run(mine[0], with_result=False)
        out.append(a)
    return out


def agents(agent: str | None = None, status: str | None = None) -> dict:
    runs = [_mock_run(r, with_result=False) for r in _MOCK_RUNS
            if (not agent or r[1] == agent) and (not status or r[3] == status)]
    return {"enabled": True, "agents": _mock_agents(),
            "limits": {"jobsPerDay": 20, "maxConcurrent": 1, "runsToday": 4, "queued": 1, "running": 1},
            "runs": runs, "signozUrl": "https://monitoring.example"}


_STEPS = [
    (0, "start", None, "Started on claude-sonnet-4-6"),
    (4200, "think", None, "The card lists 46 findings. Most will be base-image packages; find the ones Servo can reach."),
    (6100, "tool", "WebFetch", "https://github.com/acbc/servo/blob/main/compose.yaml"),
    (9800, "tool", "WebSearch", "CVE-2026-1102 OpenSSL TLS client"),
    (15300, "tool", "WebFetch", "https://osv.dev/vulnerability/CVE-2026-1102"),
    (22900, "tool_error", None, "Egress proxy refused pypi.org: not on this agent's list"),
    (31000, "think", None, "Servo fetches feeds over TLS, so the OpenSSL client bug is reachable but needs a hostile server."),
    (48400, "tool", "WebFetch", "https://security-tracker.debian.org/tracker/CVE-2026-1102"),
    (205000, "text", None, "Verdict: Waiting on upstream. The two reachable findings are in OpenSSL 3.0.15…"),
    (212000, "end", None, "Finished"),
]


_OPS_STEPS = [
    (0, "start", None, "Started on claude-sonnet-4-6"),
    (3100, "tool", "mcp__docker__inspect", "immich-server"),
    (6400, "tool", "mcp__docker__logs", "immich-server"),
    (14800, "think", None, "OOMKilled at 09:14 UTC. Check what Immich was doing just before."),
    (17200, "tool", "mcp__signoz__logs", "immich"),
    (31000, "tool", "mcp__signoz__logs", "keycloak"),
    (31400, "tool_error", None, "keycloak isn't one of the services this agent may read"),
    (39800, "tool", "Read", "/work/repo/immich/compose.yaml"),
    (94000, "text", None, "Immich's server ran out of memory at 2:14 AM Mountain..."),
    (96000, "end", None, "Finished"),
]


_ASSIST_STEPS = [
    (0, "start", None, "Started on claude-sonnet-4-6 (resumed)"),
    (2600, "tool", "Read", "/work/repo/linkwarden/compose.yaml"),
    (9100, "tool", "Bash", "docker run --rm --entrypoint node ghcr.io/linkwarden/linkwarden -v"),
    (9400, "tool_error", None, "Egress proxy refused ghcr.io: not on this agent's list"),
    (15800, "think", None, "Can't check the image here; Node is in the base image per its Dockerfile on GitHub."),
    (21000, "tool", "WebFetch", "https://github.com/linkwarden/linkwarden/blob/main/Dockerfile"),
    (40200, "tool", "Edit", "/work/repo/linkwarden/compose.yaml"),
    (72000, "text", None, "Done: the healthcheck now asks /api/v1/health with Node's fetch..."),
    (74000, "end", None, "Finished"),
]


def _mock_steps(row) -> list[dict]:
    status = row[3]
    if status == "queued":
        return []
    steps = (_OPS_STEPS if row[1] == "ops" else _ASSIST_STEPS if row[1] == "assistant"
             else _STEPS if status == "done" else _STEPS[:5])
    return [{"seq": i, "atMs": at, "kind": k, "tool": tool, "text": text} for i, (at, k, tool, text) in enumerate(steps)]


# Broker calls the assistant asked a person for (claude-dispatcher
# brokers/actions.py): one still waiting, one allowed.
def _mock_actions() -> list[dict]:
    def one(i, broker, tool, summary, args, state, by=None, outcome="", sensitive=False):
        return {"kind": "action", "subject": f"#{i} {broker}.{tool}", "state": state, "since": _ago(minutes=3 + i),
                "until": None, "by": by, "id": i,
                "detail": {"broker": broker, "tool": tool, "summary": summary, "args": args, "agent": "assistant",
                           "runId": None, "answeredAt": _ago(minutes=2) if by else None, "outcome": outcome,
                           "sensitive": sensitive}}
    return [
        one(11, "uptime", "pause_monitor", "Pause monitor 4", '{\n "id": 4\n}', "allowed", "chris (dashboard)", "ran"),
        one(13, "keycloak", "create_client", 'Create the confidential client "abs" for https://abs.acbc.house',
            '{\n "client_id": "abs",\n "root_url": "https://abs.acbc.house"\n}', "allowed", "chris (dashboard)", "ran"),
        one(12, "uptime", "add_monitor", 'Add a http monitor "Linkwarden" for https://links.acbc.house',
            '{\n "name": "Linkwarden",\n "type": "http",\n "url": "https://links.acbc.house"\n}', "waiting"),
    ]


def agent_run(run_id: str) -> dict | None:
    row = next((r for r in _MOCK_RUNS if r[0] == run_id), None)
    if row is None:
        return None
    agent = next(a for a in _mock_agents() if a["name"] == row[1])
    session = None
    if row[1] == "assistant":
        sid = _mock_session_of(run_id)
        mine = sorted((r for r in _MOCK_RUNS if r[1] == "assistant" and _mock_session_of(r[0]) == sid), key=lambda r: -r[4])
        session = {"session": {"id": sid, "profile": "assistant", "requestedBy": "chris@acbc.house",
                               "createdAt": _mock_run(mine[0], False)["createdAt"],
                               "updatedAt": _mock_run(mine[-1], False)["createdAt"]},
                   "runs": [{**_mock_run(r, with_result=True), "changes": None,
                             "turnChanges": _MOCK_TURN_CHANGES.get(r[0], "")} for r in mine],
                   "sites": list(_MOCK_APPROVED), "blockedSites": list(_MOCK_KEPT_BLOCKED), "approvals": True, "pullRequests": True,
                   "actions": _mock_actions(),
                   "directApply": True,
                   "repo": {"copy": _mock_run(mine[-1], False).get("repo"), "behind": 2, "ref": None,
                            "changed": True, "source": "server", "edits": 1,
                            "updateRequested": _MOCK_REPO_UPDATE["asked"]}}
        session["session"].update(prNumber=_MOCK_PR.get("number"), prUrl=_MOCK_PR.get("url"))
        events, since, fields = _mock_session_history()
        session["session"].update(fields)
        session.update(events=events, since=since)
    return {"enabled": True, "run": _mock_run(row, with_result=True), "agent": agent, "session": session,
            "steps": _mock_steps(row),
            "cardUrl": None if row[0] in _MOCK_MANUAL else f"https://board.example/tasks/{row[0][:3]}", "logsUrl": "https://monitoring.example/logs"}


# ── Pull from GitHub (repo_pull.py) ───────────────────────────────────────────
# MOCK_REPO_PULL picks what the check finds: rebase (default), fast-forward,
# conflict, blocked (an Update's uncommitted pin in the way), up-to-date.

_MOCK_PULL_PATCH = """\
diff --git a/alpenglow_dashboard/compose.yaml b/alpenglow_dashboard/compose.yaml
index 3c1d2e4..8f0a9b1 100644
--- a/alpenglow_dashboard/compose.yaml
+++ b/alpenglow_dashboard/compose.yaml
@@ -26,6 +26,8 @@ services:
     environment:
       TZ: America/Denver
+      # Pull from GitHub fetches anonymously from here (repo_pull.py).
+      REPO_PULL_URL: https://github.com/gizmo385/alpenglow.git
     env_file:
       - path: .env
         required: true
diff --git a/freshrss/compose.yaml b/freshrss/compose.yaml
index 51be2a0..c4d77e9 100644
--- a/freshrss/compose.yaml
+++ b/freshrss/compose.yaml
@@ -1,6 +1,6 @@
 ---
 services:
   freshrss:
-    image: freshrss/freshrss:1.31.0@sha256:31b0acfcb8e11600aa6ce697ff8d9d7ea620c85d766e5e764f487b433d20d066
+    image: freshrss/freshrss:1.31.1@sha256:9a0c5e1f7b3d2c4e6a8b0d1f3e5c7a9b2d4f6e8a0c1b3d5f7e9a2c4b6d8f0e1a
     container_name: freshrss
     env_file:
       - path: ./.env
diff --git a/uptime_kuma/compose.yaml b/uptime_kuma/compose.yaml
index 7d2e1a0..e3b9c41 100644
--- a/uptime_kuma/compose.yaml
+++ b/uptime_kuma/compose.yaml
@@ -5,6 +5,12 @@ services:
     volumes:
       - ./data:/app/data
     restart: unless-stopped
+    healthcheck:
+      test: ["CMD", "extra/healthcheck"]
+      interval: 30s
+      timeout: 10s
+      retries: 3
+      start_period: 60s
     labels:
       caddy_0: "*.alpenglow.acbc.house"
       caddy_0.@uptime.host: "uptime.alpenglow.acbc.house"
diff --git a/versions.yaml b/versions.yaml
index 0b1f2c3..6d7e8f9 100644
--- a/versions.yaml
+++ b/versions.yaml
@@ -88,7 +88,7 @@ images:
   freshrss:
     image: freshrss/freshrss
-    tag: 1.31.0
-    digest: sha256:31b0acfcb8e11600aa6ce697ff8d9d7ea620c85d766e5e764f487b433d20d066
+    tag: 1.31.1
+    digest: sha256:9a0c5e1f7b3d2c4e6a8b0d1f3e5c7a9b2d4f6e8a0c1b3d5f7e9a2c4b6d8f0e1a
   uptime-kuma:
     image: louislam/uptime-kuma
"""

_MOCK_PULL_INCOMING = [
    ("6c1f0e2a9b8d7c6e5f4a3b2c1d0e9f8a7b6c5d4e", "Give Uptime Kuma a healthcheck (#103)", "Chris", 1.2),
    ("d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3", "Bump FreshRSS to 1.31.1 (#102)", "Chris", 3.5),
    ("a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0", "Dashboard: document where Pull from GitHub fetches from", "gizmo385", 5.0),
]

_MOCK_PULL_LOCAL = [
    ("4b825dc642cb6eb9a060e54bf8d69288fbee4904", "Slow Linkwarden's healthcheck to 60s", "Claude (assistant agent)", 20.0, False),
    ("9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d", "Pin freshrss to 1.31.1", "Alpenglow auto-update", 26.0, True),
]

_MOCK_PULL_HEAD = "2f6a1c9e0b7d4a8c3e5f1b2d6a9c0e7f4b8d1a3c"
_MOCK_PULL_UPSTREAM = _MOCK_PULL_INCOMING[0][0]


def _mock_pull_files() -> list[dict]:
    return [
        {"path": "alpenglow_dashboard/compose.yaml", "status": "modified", "added": 2, "removed": 0},
        {"path": "freshrss/compose.yaml", "status": "modified", "added": 1, "removed": 1},
        {"path": "uptime_kuma/compose.yaml", "status": "modified", "added": 6, "removed": 0},
        {"path": "versions.yaml", "status": "modified", "added": 2, "removed": 2},
    ]


def _mock_commit(sha: str, subject: str, author: str, hours: float, upstreamed: bool = False) -> dict:
    when = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return {"sha": sha, "subject": subject, "author": author, "date": when, "upstreamed": upstreamed}


def mock_repo_check() -> dict:
    scenario = os.environ.get("MOCK_REPO_PULL", "rebase")
    base = {"remote": "https://github.com/gizmo385/alpenglow.git", "branch": "main",
            "head": _MOCK_PULL_HEAD, "upstream": _MOCK_PULL_UPSTREAM, "incoming": [], "incomingTotal": 0,
            "local": [], "files": [], "services": [], "selfUpdate": False, "uncommitted": [], "patch": "",
            "patchTruncated": False, "problems": [], "canPull": False}
    if scenario == "up-to-date":
        return {**base, "upstream": _MOCK_PULL_HEAD, "mode": "up-to-date"}
    rebase = scenario in ("rebase", "conflict")
    problems = []
    if scenario == "conflict":
        problems = ["4b825dc Slow Linkwarden's healthcheck to 60s conflicts in linkwarden/compose.yaml"]
    elif scenario == "blocked":
        problems = ["versions.yaml has conflicting uncommitted edits"]
    return {
        **base,
        "mode": "rebase" if rebase else "fast-forward",
        "base": "7a3c9e1f0b2d4a6c8e0f1a3b5c7d9e1f3a5b7c9d",
        "incoming": [_mock_commit(*c) for c in _MOCK_PULL_INCOMING],
        "incomingTotal": len(_MOCK_PULL_INCOMING),
        "local": [_mock_commit(*c) for c in _MOCK_PULL_LOCAL] if rebase else [],
        "files": _mock_pull_files(),
        "services": ["alpenglow_dashboard", "freshrss", "uptime_kuma"],
        "selfUpdate": True,
        "uncommitted": ["versions.yaml"] if scenario == "blocked" else ["caddy/Caddyfile"],
        "patch": _MOCK_PULL_PATCH,
        "problems": problems,
        "canPull": not problems,
    }


def mock_repo_pull() -> dict:
    check = mock_repo_check()
    rebase = check["mode"] == "rebase"
    return {
        "mode": check["mode"], "from": _MOCK_PULL_HEAD, "now": "c0ffee1234567890abcdef1234567890abcdef12" if rebase else _MOCK_PULL_UPSTREAM,
        "incoming": check["incomingTotal"],
        "rebased": [{"old": c[0], "new": None if c[4] else "c0ffee1234567890abcdef1234567890abcdef12", "subject": c[1]}
                    for c in _MOCK_PULL_LOCAL] if rebase else [],
        "files": check["files"], "services": check["services"], "selfUpdate": True,
    }
