"""The updates broker: pending image updates, services built here, CVE
findings, and Update, Rebuild and Restart on one service once a person says
yes.

It calls the dashboard's ``/internal/brokers`` routes
(alpenglow_dashboard/app/backend/alpenglow_dashboard/broker_api.py), which
run the same code as its Updates, Builds and Security pages, with
``BROKERS_API_TOKEN`` from .brokers_env as a bearer token, over
``claude-brokers-dashboard``, a network only the brokers and the dashboard
share (../alpenglow_dashboard/compose.yaml creates it). The dashboard holds
the Docker access and the server's checkout; the broker holds neither.

``update``, ``rebuild`` and ``restart`` change the server, so they're always actions
(actions.py): they run only once a person allows that call, and the
dashboard's audit log names that person and the agent. Update is the
Updates page's: repin what versions.yaml pins, rebuild what's built FROM a
repinned base (``build --pull``), pull and recreate. Nothing is rolled back
on a failure. Restart is the service page's: ``up -d --build
--force-recreate`` from the checkout, so it builds what's built here, creates
compose services that don't exist yet (a service just added), and recreates
the rest. Unlike the Docker broker's restart, which only restarts containers
that already exist as they were defined, it applies the checkout's compose
and Dockerfile changes. All three start a job and return at once; ``status``
says how it went.

Nothing here is private in the way logs are (versions, CVE ids, build
dates), so none of it is a sensitive tool: an agent with web access may read
it without asking.
"""

from __future__ import annotations

import json
import os
import re

import httpx

from ..config import Profile
from . import actions

TIMEOUT = 30
# A refresh only starts the tracker's check, but give it longer; still under
# the egress proxy's 90 s relay timeout (egress-proxy.js BROKER_TIMEOUT_MS).
REFRESH_TIMEOUT = 60
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# The dashboard asks for confirm on these: say why on the approval card.
GUARDED = {
    "caddy": "Caddy fronts every site",
    "postgres": "the shared Postgres holds most services' data",
    "alpenglow_dashboard": "the dashboard recreates itself",
}
# The most findings one `findings` call lists.
MAX_FINDINGS = 60


class DashboardError(Exception):
    pass


class Dashboard:
    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        self.url, self.token, self.transport = url.rstrip("/"), token, transport

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = TIMEOUT) -> dict:
        if not self.token:
            raise DashboardError("the broker has no dashboard token (BROKERS_API_TOKEN in .brokers_env)")
        try:
            with httpx.Client(transport=self.transport, timeout=timeout) as c:
                resp = c.request(method, f"{self.url}/internal/brokers{path}", json=body,
                                 headers={"authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as err:
            raise DashboardError(f"couldn't reach the dashboard: {type(err).__name__}") from err
        if resp.status_code in (401, 404) and path in ("/updates", "/builds", "/security"):
            raise DashboardError("the dashboard refused the broker's token (BROKERS_API_TOKEN, the same in "
                                 "the dashboard's .env and .brokers_env)")
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = None
            raise DashboardError(str(detail or f"the dashboard answered {resp.status_code}"))
        return resp.json()


def dashboard() -> Dashboard:
    return Dashboard(os.environ.get("DASHBOARD_URL", "http://alpenglow_dashboard:8080"),
                     os.environ.get("BROKERS_API_TOKEN", ""))


def _cell(v) -> str:
    return " ".join(str(v).split()) if v not in (None, "") else "-"


def tools(Tool, ToolError, connect=dashboard) -> list:  # the server's classes, passed in
    def call(profile: Profile, method: str, path: str, body: dict | None = None, timeout: float = TIMEOUT) -> dict:
        if profile.brokers.updates is None:
            raise ToolError(f"{profile.name} may not use the updates broker")
        try:
            return connect().call(method, path, body, timeout)
        except DashboardError as err:
            raise ToolError(str(err)) from err

    def service(args: dict) -> str:
        sid = args.get("service")
        if not isinstance(sid, str) or not SERVICE.fullmatch(sid):
            raise ToolError("service: the service's folder name, as `updates` or `builds` lists it (immich, caddy)")
        return sid

    def listing(body: dict) -> str:
        if body.get("trackerUnavailable"):
            head = "The update tracker isn't answering, so only followed tags are listed."
        else:
            head = f"Tracker last checked: {_cell(body.get('lastUpdated'))}" + (
                " (checking again now; read `updates` in a minute)" if body.get("refreshing") else "")
        rows = []
        for e in body.get("services") or []:
            kind = {"rebuild": "rebuilt tag", "follow": "new build"}.get(e.get("source") or "", "release")
            if e.get("baseImage"):
                kind = "base image (rebuilds)" if not e.get("updateBlocked") else "built here"
            state = ("updated" if e.get("updated") else f"last Update failed: {_cell(e.get('updateError'))[:200]}"
                     if e.get("updateError") else "")
            rows.append("\t".join(_cell(x) for x in (
                e.get("id"), e.get("image"), e.get("currentVersion"), e.get("latestVersion"), kind,
                e.get("releasedAt"), e.get("verdict"), e.get("securityVerdict"), state,
                e.get("updateBlocked") and f"Update can't apply this: {e['updateBlocked']}",
                e.get("changelogUrl"))))
        if not rows:
            return head + "\nNothing pending."
        return (head + "\nservice\timage\trunning\tlatest\tkind\treleased\tupgrade verdict\tsecurity verdict\t"
                "state\tnote\tchangelog\n" + "\n".join(rows))

    def updates(profile: Profile, args: dict) -> str:
        return listing(call(profile, "GET", "/updates"))

    def refresh(profile: Profile, args: dict) -> str:
        return listing(call(profile, "POST", "/updates/refresh", timeout=REFRESH_TIMEOUT))

    def builds(profile: Profile, args: dict) -> str:
        rows = ["\t".join(_cell(x) for x in (
            b.get("id"), ", ".join(b.get("services") or []), ", ".join(b.get("bases") or []), b.get("builtAt"),
            b.get("rebuilding") and f"rebuilding ({b['rebuilding']})",
            b.get("rebuildError") and f"last rebuild failed: {_cell(b['rebuildError'])[:200]}"))
            for b in call(profile, "GET", "/builds").get("builds") or []]
        if not rows:
            return "No service is built here."
        return "service\tbuilt services\tFROM\tbuilt at\tstate\tnote\n" + "\n".join(rows)

    def security(profile: Profile, args: dict) -> str:
        body = call(profile, "GET", "/security")
        if not body.get("scannedAt"):
            return "The CVE scanner hasn't written a scan yet."
        counts = body.get("counts") or {}
        head = (f"Scanned {body['scannedAt']} (vulnerability database {_cell(body.get('dbBuilt'))}), "
                f"{body.get('images', 0)} images. Services by Claude's verdict: "
                + ", ".join(f"{k} {v}" for k, v in counts.items() if isinstance(v, int)))
        if body.get("errors"):
            head += "\nScanner errors: " + "; ".join(_cell(e)[:200] for e in body["errors"][:5])
        if body.get("unscanned"):
            head += "\nCouldn't scan: " + ", ".join(body["unscanned"][:20])
        rows = ["\t".join(_cell(x) for x in (
            s.get("id"), s.get("tier"), s.get("open"), s.get("worst"), "yes" if s.get("kev") else "no",
            s.get("version"), s.get("latestVersion"), "yes" if s.get("localBuild") else "no",
            s.get("verdict"), s.get("verdictNote")))
            for s in body.get("services") or []]
        if not rows:
            return head + "\nNo service has open findings."
        return (head + "\nservice\ttier\topen\tworst\tknown exploited\trunning\tlatest\tbuilt here\tverdict"
                "\tnote\n" + "\n".join(rows))

    def findings(profile: Profile, args: dict) -> str:
        sid = service(args)
        body = call(profile, "GET", f"/services/{sid}/security")
        out = {
            "service": sid, "scanned_at": body.get("scannedAt"), "tier": body.get("tier"),
            "verdict": body.get("verdict"), "verdict_note": body.get("verdictNote"),
            "verdict_at": body.get("verdictAt"), "latest_reply": (body.get("reply") or "")[:2000] or None,
            "images": [{k: i.get(k) for k in ("ref", "localBuild", "packages", "error")}
                       for i in body.get("images") or []],
            "open": [{k: f.get(k) for k in ("id", "aliases", "severity", "package", "version", "type", "fixedIn",
                                            "kev", "epss", "why", "image", "summary")}
                     for f in (body.get("open") or [])[:MAX_FINDINGS]],
            "ignored": [{k: f.get(k) for k in ("id", "package", "ignoredReason")}
                        for f in (body.get("ignored") or [])[:20]],
            "below_the_bar": body.get("belowBar"),
        }
        if len(body.get("open") or []) > MAX_FINDINGS:
            out["more_open"] = len(body["open"]) - MAX_FINDINGS
        return json.dumps(out, indent=1, default=str)

    def status(profile: Profile, args: dict) -> str:
        return json.dumps(call(profile, "GET", f"/services/{service(args)}/status"), indent=1, default=str)

    def acting(profile: Profile) -> dict:
        try:
            by, _run = actions.approved()
        except RuntimeError as err:
            raise ToolError(str(err)) from err
        return {"by": by[:100], "agent": profile.name}

    def update(profile: Profile, args: dict) -> str:
        sid = service(args)
        job = call(profile, "POST", f"/services/{sid}/update", acting(profile))
        return (f"Update of {sid} started (job {job.get('jobId')}): it repins what versions.yaml pins, rebuilds "
                "what's built FROM a repinned image, then pulls and recreates. Nothing is rolled back if it fails, "
                "and the new pins are left uncommitted in the server's checkout. Call `status` in a minute or two "
                "to see how it went.")

    def rebuild(profile: Profile, args: dict) -> str:
        sid = service(args)
        fresh = bool(args.get("fresh"))
        job = call(profile, "POST", f"/services/{sid}/rebuild", {**acting(profile), "noCache": fresh})
        how = "with fresh base images and no cache" if fresh else "from the cache"
        return (f"Rebuild of {sid} started {how} (job {job.get('jobId')}), then its built containers are "
                "recreated. Call `status` in a minute or two to see how it went.")

    def restart(profile: Profile, args: dict) -> str:
        sid = service(args)
        job = call(profile, "POST", f"/services/{sid}/restart", acting(profile))
        return (f"Restart of {sid} started (job {job.get('jobId')}): it builds what's built here from the cache, "
                "creates compose services that don't exist yet, and recreates every container from the server's "
                "checkout. Call `status` in a minute or two to see how it went.")

    def guarded(sid) -> str:
        why = GUARDED.get(str(sid))
        return f" (guarded: {why})" if why else ""

    one = {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"],
           "additionalProperties": False}
    none = {"type": "object", "properties": {}, "additionalProperties": False}
    return [
        Tool("updates", "Pending image updates, one row per image: running and latest version, whether it's a "
             "release, a rebuilt tag or a Dockerfile base image, Claude's upgrade and security verdicts, and how "
             "the service's last Update went.", none, updates),
        Tool("refresh", "Ask the update tracker to check every image again now (the Updates page's Check for "
             "updates), and list what's pending. A full check takes a minute or so; `updates` shows the result.",
             none, refresh),
        Tool("builds", "Services whose images are built here from a Dockerfile: their built services, the images "
             "they're built FROM, when they were last built, and any rebuild running or failed.", none, builds),
        Tool("security", "The nightly CVE scan: when it ran, open findings by severity, and each service's open "
             "findings with Claude's verdict on them.", none, security),
        Tool("findings", "One service's open CVE findings (up to 60): id, severity, package and version, fixed "
             "in, known exploited, EPSS, which image; Claude's verdict and latest reply on its card; and its "
             "ignored findings.", one, findings),
        Tool("status", "Whether an Update or Rebuild of a service is running, how its last one went, and its "
             "newest lines in the dashboard's audit log.", one, status),
        Tool("update", "Update one service, as the Updates page's Update button does: repin its pending releases "
             "in versions.yaml, rebuild containers built FROM a repinned base image, then pull and recreate. It "
             "starts a job and returns; `status` says how it went. Nothing is rolled back on failure. An update "
             "the tracker lists as \"built here\" can't be applied this way.", one, update,
             lambda a: f"Update {a.get('service')}: repin its pending releases, pull or rebuild, and recreate it"
                       + guarded(a.get("service"))),
        Tool("rebuild", "Rebuild one service built here from its Dockerfile, then recreate its built containers. "
             "fresh: true pulls its base images again and skips the cache (to pick up a base image's security "
             "fixes); otherwise a cached build.",
             {"type": "object", "properties": {"service": {"type": "string"}, "fresh": {"type": "boolean"}},
              "required": ["service"], "additionalProperties": False}, rebuild,
             lambda a: f"Rebuild {a.get('service')} "
                       + ("with fresh base images, no cache" if a.get("fresh") else "from the cache")
                       + " and recreate it" + guarded(a.get("service"))),
        Tool("restart", "Restart one service as the dashboard's Restart button does, from the server's checkout: "
             "build its images built here (from the cache), create compose services that don't exist yet (a "
             "service just added, or one new to its compose file), and recreate all its containers, so compose "
             "and Dockerfile changes take effect. No newer images are pulled for tags already here (that's "
             "`update`). It starts a job and returns; `status` says how it went.", one, restart,
             lambda a: f"Restart {a.get('service')} from the server's checkout: build what's built here, create "
                       "what doesn't exist yet, and recreate its containers" + guarded(a.get("service"))),
    ]
