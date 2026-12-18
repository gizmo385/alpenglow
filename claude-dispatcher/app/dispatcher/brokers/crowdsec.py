"""The CrowdSec broker: read its alerts and active decisions (bans), and
remove the decisions on one IP once a person says yes.

It logs in to CrowdSec's Local API as a machine of its own
(CROWDSEC_MACHINE_ID and CROWDSEC_MACHINE_PASSWORD in .brokers_env, made
with ``cscli machines add``), over ``claude-brokers-crowdsec``, a network
only the brokers and CrowdSec share (../crowdsec/compose.yaml creates it).
A machine's token can read alerts and delete decisions, which is what
cscli itself uses; the broker sends only the requests below, which it builds.

Alerts are about other people: their IPs, where they are, and what they
asked the server for (the request paths and user agents in an alert's
events, which anyone on the internet can write). So both reads are
sensitive tools: an agent that can send things out must ask a person for
each. The removal is a write, so it's always an action.

Removing a ban isn't the same as allowing an IP for good: the same scenario
can ban it again, and a community blocklist entry comes back with the next
pull. The `home` allowlist (../crowdsec/allowlist.sh) is the lasting fix,
and a reviewed change.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
from datetime import UTC, datetime

import httpx

from ..config import Profile

TIMEOUT = 15
MAX_ALERTS = 50
# Decisions shown per alert: a community blocklist alert carries thousands.
MAX_DECISIONS = 10
MAX_HOURS = 24 * 14
# What an alert's event meta may show: what was asked for, never cookies or
# other headers a scenario happened to keep.
EVENT_META = ("target_fqdn", "http_verb", "http_path", "http_status", "http_user_agent", "log_type", "service",
              "target_user", "source_ip")
SCENARIO = re.compile(r"[A-Za-z0-9_./-]{1,128}")


class CrowdsecError(Exception):
    pass


class Lapi:
    """CrowdSec's Local API as the brokers' machine, with its token kept
    until shortly before it expires."""

    def __init__(self, url: str, machine_id: str, password: str, transport: httpx.BaseTransport | None = None):
        self.url, self.machine_id, self.password = url.rstrip("/"), machine_id, password
        self.transport = transport
        self.lock = threading.Lock()
        self.token: tuple[str, float] | None = None

    def _token(self, c: httpx.Client) -> str:
        with self.lock:
            if self.token and time.monotonic() < self.token[1]:
                return self.token[0]
        if not self.machine_id or not self.password:
            raise CrowdsecError("the broker has no CrowdSec machine login (CROWDSEC_MACHINE_ID, "
                                "CROWDSEC_MACHINE_PASSWORD)")
        resp = c.post(f"{self.url}/v1/watchers/login",
                      json={"machine_id": self.machine_id, "password": self.password, "scenarios": []})
        if resp.status_code != 200:
            raise CrowdsecError(f"CrowdSec refused the broker's machine login ({resp.status_code}); is it "
                                "registered (cscli machines add) and validated?")
        body = resp.json()
        token = str(body.get("token") or "")
        if not token:
            raise CrowdsecError("CrowdSec's login gave no token")
        lifetime = 3600.0
        try:
            expire = datetime.fromisoformat(str(body.get("expire")).replace("Z", "+00:00"))
            lifetime = (expire - datetime.now(UTC)).total_seconds()
        except ValueError:
            pass
        with self.lock:
            self.token = (token, time.monotonic() + max(10.0, lifetime - 60))
        return token

    def request(self, method: str, path: str, params: dict | None = None) -> httpx.Response:
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT) as c:
                resp = c.request(method, f"{self.url}/v1{path}", params=params,
                                 headers={"authorization": f"Bearer {self._token(c)}"})
                if resp.status_code == 401:  # the token expired early: once more
                    with self.lock:
                        self.token = None
                    resp = c.request(method, f"{self.url}/v1{path}", params=params,
                                     headers={"authorization": f"Bearer {self._token(c)}"})
                return resp
        except httpx.HTTPError as err:
            raise CrowdsecError(f"couldn't reach CrowdSec: {type(err).__name__}") from err


_LAPI: Lapi | None = None


def lapi() -> Lapi:
    global _LAPI
    if _LAPI is None:
        _LAPI = Lapi(os.environ.get("CROWDSEC_URL", "http://crowdsec:8080"),
                     os.environ.get("CROWDSEC_MACHINE_ID", ""), os.environ.get("CROWDSEC_MACHINE_PASSWORD", ""))
    return _LAPI


def _cell(v) -> str:
    return " ".join(str(v).split())[:300] if v not in (None, "") else "-"


def tools(Tool, ToolError, connect=lapi) -> list:  # the server's classes, passed in
    def get(profile: Profile, path: str, params: dict) -> list:
        if profile.brokers.crowdsec is None:
            raise ToolError(f"{profile.name} may not use the crowdsec broker")
        try:
            resp = connect().request("GET", path, params)
        except CrowdsecError as err:
            raise ToolError(str(err)) from err
        if resp.status_code != 200:
            raise ToolError(f"CrowdSec answered {resp.status_code}")
        body = resp.json()
        return body if isinstance(body, list) else []

    def ip_arg(args: dict, required: bool) -> str | None:
        raw = args.get("ip")
        if raw is None and not required:
            return None
        try:
            return str(ipaddress.ip_address(str(raw).strip()))
        except ValueError:
            raise ToolError("ip: one IPv4 or IPv6 address") from None

    def hours(args: dict, default: int) -> int:
        h = args.get("hours", default)
        if not isinstance(h, int) or isinstance(h, bool) or not 1 <= h <= MAX_HOURS:
            raise ToolError(f"hours: 1 to {MAX_HOURS}")
        return h

    def limit(args: dict, default: int) -> int:
        n = args.get("limit", default)
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_ALERTS:
            raise ToolError(f"limit: 1 to {MAX_ALERTS}")
        return n

    def matches(d: dict, ip: str | None) -> bool:
        if ip is None:
            return True
        value = str(d.get("value") or "")
        try:
            return ipaddress.ip_address(ip) in ipaddress.ip_network(value, strict=False)
        except ValueError:
            return False

    def decision(d: dict) -> dict:
        return {k: d.get(k) for k in ("id", "type", "scope", "value", "origin", "scenario", "duration", "until",
                                      "simulated") if d.get(k) not in (None, "")}

    def source(a: dict) -> str:
        s = a.get("source") or {}
        where = ", ".join(x for x in (s.get("cn"), s.get("as_name")) if x)
        return f"{s.get('value') or s.get('ip') or '?'}" + (f" ({where})" if where else "")

    def alerts(profile: Profile, args: dict) -> str:
        ip = ip_arg(args, False)
        params = {"since": f"{hours(args, 24)}h", "limit": limit(args, 20), "include_capi": "false"}
        if ip:
            params["ip"] = ip
        scenario = args.get("scenario")
        if scenario is not None:
            if not isinstance(scenario, str) or not SCENARIO.fullmatch(scenario):
                raise ToolError("scenario: a scenario's name, like crowdsecurity/http-probing")
            params["scenario"] = scenario
        found = get(profile, "/alerts", params)
        if not found:
            return "No alerts" + (f" for {ip}" if ip else "") + f" in the last {params['since']}."
        out = []
        for a in found:
            events = []
            for e in (a.get("events") or [])[:5]:
                meta = {m.get("key"): m.get("value") for m in e.get("meta") or [] if isinstance(m, dict)}
                events.append({k: meta[k] for k in EVENT_META if k in meta})
            decisions = [decision(d) for d in a.get("decisions") or []]
            out.append({"id": a.get("id"), "at": a.get("created_at") or a.get("start_at"),
                        "scenario": a.get("scenario"), "source": source(a), "events_count": a.get("events_count"),
                        "simulated": a.get("simulated") or None, "message": _cell(a.get("message")),
                        "decisions": decisions[:MAX_DECISIONS], "sample_events": events})

        return json.dumps(out, indent=1, default=str)

    def decisions(profile: Profile, args: dict) -> str:
        ip = ip_arg(args, False)
        params = {"has_active_decision": "true", "limit": limit(args, MAX_ALERTS)}
        if ip:
            # One IP: the community blocklist too, to say whether it's on it.
            params.update(ip=ip, include_capi="true")
        else:
            params["include_capi"] = "false"
        rows = []
        for a in get(profile, "/alerts", params):
            for d in a.get("decisions") or []:
                if matches(d, ip) and len(rows) < 200:
                    rows.append("\t".join(_cell(x) for x in (
                        d.get("id"), d.get("type"), d.get("value"), d.get("origin"), d.get("scenario"),
                        d.get("until") or d.get("duration"), source(a) if not ip else a.get("id"))))
        if not rows:
            return (f"No active decision on {ip}, from this server's scenarios or the community blocklist."
                    if ip else "No active decisions from this server's own scenarios (the community blocklist "
                               "isn't listed without an ip).")
        return (("id\ttype\tvalue\torigin\tscenario\tuntil\t" + ("alert" if ip else "source") + "\n")
                + "\n".join(rows))

    def unban(profile: Profile, args: dict) -> str:
        ip = ip_arg(args, True)
        if profile.brokers.crowdsec is None:
            raise ToolError(f"{profile.name} may not use the crowdsec broker")
        try:
            resp = connect().request("DELETE", "/decisions", {"ip": ip})
        except CrowdsecError as err:
            raise ToolError(str(err)) from err
        if resp.status_code != 200:
            raise ToolError(f"CrowdSec answered {resp.status_code}")
        n = str((resp.json() or {}).get("nbDeleted") or "0")
        if n == "0":
            return f"There was no decision on {ip} to remove."
        return (f"Removed {n} decision(s) on {ip}. Caddy's bouncer stops refusing it at its next pull (within "
                "about 10 seconds). It isn't allowlisted: the same scenario can ban it again, and a community "
                "blocklist entry returns with the next pull. For good, add it to the home allowlist "
                "(crowdsec/allowlist.sh), as a reviewed change.")

    ip_only = {"type": "object", "properties": {"ip": {"type": "string"}}, "required": ["ip"],
               "additionalProperties": False}
    return [
        Tool("alerts", f"CrowdSec's recent alerts from this server's own scenarios (not the community blocklist): "
             f"when, which scenario, the source IP with its country and network, its decisions, and up to 5 of "
             f"the requests that set it off. Filter by ip and scenario; hours back (default 24, up to "
             f"{MAX_HOURS}); limit (default 20, up to {MAX_ALERTS}).",
             {"type": "object", "properties": {"ip": {"type": "string"}, "scenario": {"type": "string"},
                                               "hours": {"type": "integer"}, "limit": {"type": "integer"}},
              "additionalProperties": False}, alerts),
        Tool("decisions", "Active decisions (bans) and what they came from. With ip, every decision on that "
             "address, the community blocklist's included; without, the ones from this server's own scenarios.",
             {"type": "object", "properties": {"ip": {"type": "string"}, "limit": {"type": "integer"}},
              "additionalProperties": False}, decisions),
        Tool("unban", "Remove every active decision on one IP, so Caddy stops refusing it. It isn't allowlisted: "
             "it can be banned again.", ip_only, unban,
             lambda a: f"Remove CrowdSec's bans on {a.get('ip')}"),
    ]
