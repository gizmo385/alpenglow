"""The Uptime Kuma broker: read its monitors, and add, change, pause, resume
or delete one once a person says yes.

Uptime Kuma has no REST API for this: its own web page drives it over
Socket.IO, logged in as its one admin user. The broker does the same, with
that login in its own environment (UPTIME_KUMA_USERNAME,
UPTIME_KUMA_PASSWORD and, with two-factor on, UPTIME_KUMA_TOTP_SECRET in
.brokers_env), on the network it shares with Uptime
Kuma (``claude-brokers-uptime``, compose.yaml). One connection per call.

What an agent gets is curated, not Uptime Kuma's whole record: never a
monitor's credentials, headers, body, or notification settings. What it may
change is a short list of fields on a few monitor types (EDITABLE), and
every change is an action (actions.py, broker_specs.py marks them write).

Built against Uptime Kuma 2.x's socket events (``login``, ``monitorList``,
``heartbeatList``, ``add``, ``editMonitor``, ``getMonitor``,
``pauseMonitor``, ``resumeMonitor``, ``deleteMonitor``). Those are internal to
Uptime Kuma and can change between versions: check them on an upgrade.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import threading
import time
from collections.abc import Callable

from ..config import Profile

TIMEOUT = 15
STATUS = {0: "down", 1: "up", 2: "pending", 3: "maintenance"}
TYPES = ("http", "keyword", "port", "ping", "dns")
# What a person can see of a monitor: no credentials, headers, bodies,
# notification or proxy settings.
SHOWN = ("id", "name", "description", "type", "active", "url", "method", "hostname", "port", "keyword",
         "invertKeyword", "interval", "retryInterval", "maxretries", "timeout", "upsideDown", "ignoreTls",
         "accepted_statuscodes", "dns_resolve_type", "dns_resolve_server", "parent", "tags")
# What an agent may set, with its JSON schema.
EDITABLE = {
    "name": {"type": "string", "minLength": 1, "maxLength": 150},
    "description": {"type": "string", "maxLength": 500},
    "url": {"type": "string", "pattern": "^https?://", "maxLength": 2000},
    "keyword": {"type": "string", "maxLength": 500},
    "hostname": {"type": "string", "maxLength": 255},
    "port": {"type": "integer", "minimum": 1, "maximum": 65535},
    "interval": {"type": "integer", "minimum": 20, "maximum": 86400, "description": "Seconds between checks."},
    "maxretries": {"type": "integer", "minimum": 0, "maximum": 10},
    "parent": {"type": "integer", "minimum": 1, "description": "The id of a group monitor to put it in."},
}
# Uptime Kuma 2.x's defaults for a new monitor (its edit page's), so the
# server's validation finds every field it expects.
NEW_MONITOR = {
    "url": "https://", "method": "GET", "interval": 60, "retryInterval": 60, "resendInterval": 0, "maxretries": 0,
    "timeout": 48, "notificationIDList": {}, "ignoreTls": False, "upsideDown": False, "packetSize": 56,
    "expiryNotification": False, "maxredirects": 10, "accepted_statuscodes": ["200-299"], "dns_resolve_type": "A",
    "dns_resolve_server": "1.1.1.1", "docker_container": "", "docker_host": None, "proxyId": None,
    "mqttUsername": "", "mqttPassword": "", "mqttTopic": "", "mqttSuccessMessage": "", "mqttCheckType": "keyword",
    "authMethod": None, "oauth_auth_method": "client_secret_basic", "httpBodyEncoding": "json",
    "kafkaProducerBrokers": [], "kafkaProducerSaslOptions": {"mechanism": "None"}, "kafkaProducerSsl": False,
    "kafkaProducerAllowAutoTopicCreation": False, "gamedigGivenPortOnly": True, "remote_browser": None,
    "rabbitmqNodes": [], "rabbitmqUsername": "", "rabbitmqPassword": "", "conditions": [], "description": "",
    "parent": None, "keyword": "", "invertKeyword": False, "hostname": "", "port": None, "active": True,
}


class KumaError(Exception):
    pass


class Session:
    """One logged-in Socket.IO connection to Uptime Kuma."""

    def __init__(self, url: str, username: str, password: str, client=None, totp_secret: str = ""):
        self.totp_secret = totp_secret
        if client is None:
            import socketio

            client = socketio.Client(reconnection=False)
        self.sio, self.url, self.username, self.password = client, url, username, password
        self.monitors: dict | None = None
        self.beats: dict[str, list] = {}
        self.uptime: dict[str, float] = {}
        self.ready = threading.Event()
        client.on("monitorList", self._monitor_list)
        client.on("heartbeatList", self._heartbeats)
        client.on("uptime", self._uptime)

    def _monitor_list(self, data):
        self.monitors = data or {}
        self.ready.set()

    def _heartbeats(self, monitor_id, data, overwrite=False):
        self.beats[str(monitor_id)] = list(data or [])

    def _uptime(self, monitor_id, period, percent):
        if str(period) == "24":
            self.uptime[str(monitor_id)] = percent

    def __enter__(self) -> Session:
        if not self.username or not self.password:
            raise KumaError("the broker has no Uptime Kuma login (UPTIME_KUMA_USERNAME, UPTIME_KUMA_PASSWORD)")
        try:
            self.sio.connect(self.url, transports=["websocket"], wait_timeout=TIMEOUT)
        except Exception as err:
            raise KumaError(f"couldn't reach Uptime Kuma: {type(err).__name__}") from err
        token = totp(self.totp_secret) if self.totp_secret else ""
        answer = self.call("login", {"username": self.username, "password": self.password, "token": token})
        if answer.get("tokenRequired"):
            raise KumaError("Uptime Kuma asks for a two-factor code; put the login's TOTP secret in "
                            "UPTIME_KUMA_TOTP_SECRET")
        if not self.ready.wait(TIMEOUT):
            raise KumaError("Uptime Kuma didn't send its monitors")
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.sio.disconnect()
        except Exception:
            pass

    def call(self, event: str, data=None) -> dict:
        try:
            answer = self.sio.call(event, data, timeout=TIMEOUT)
        except Exception as err:
            raise KumaError(f"Uptime Kuma didn't answer {event}: {type(err).__name__}") from err
        if not isinstance(answer, dict) or not answer.get("ok", False) and not answer.get("tokenRequired"):
            msg = answer.get("msg") if isinstance(answer, dict) else None
            raise KumaError(f"Uptime Kuma refused {event}: {msg or 'no reason given'}")
        return answer


def totp(secret: str, at: float | None = None) -> str:
    """The current six-digit code for a base32 TOTP secret (RFC 6238, 30 s
    steps, SHA-1: what Uptime Kuma's two-factor uses)."""
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    digest = hmac.new(key, struct.pack(">Q", int((time.time() if at is None else at) // 30)), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def session() -> Session:
    return Session(os.environ.get("UPTIME_KUMA_URL", "http://uptime_kuma:3001"),
                   os.environ.get("UPTIME_KUMA_USERNAME", ""), os.environ.get("UPTIME_KUMA_PASSWORD", ""),
                   totp_secret=os.environ.get("UPTIME_KUMA_TOTP_SECRET", ""))


def shown(monitor: dict) -> dict:
    out = {k: monitor.get(k) for k in SHOWN if k in monitor}
    if isinstance(out.get("tags"), list):
        out["tags"] = [t.get("name") for t in out["tags"] if isinstance(t, dict)]
    return out


def target(m: dict) -> str:
    if m.get("type") in ("http", "keyword", "json-query"):
        return str(m.get("url") or "")
    host = str(m.get("hostname") or "")
    return f"{host}:{m['port']}" if m.get("port") and host else host


def tools(Tool, ToolError, connect: Callable[[], Session] = session) -> list:  # noqa: N803
    def with_session(fn):
        def run(profile: Profile, args: dict) -> str:
            if profile.brokers.uptime is None:
                raise ToolError(f"{profile.name} may not use the uptime broker")
            try:
                with connect() as s:
                    return fn(s, args)
            except KumaError as err:
                raise ToolError(str(err)) from err
        return run

    def monitor_id(args: dict) -> int:
        mid = args.get("id")
        if not isinstance(mid, int) or isinstance(mid, bool) or mid < 1:
            raise ToolError("id: the monitor's number, as `monitors` lists it")
        return mid

    def existing(s: Session, mid: int) -> dict:
        found = (s.monitors or {}).get(str(mid))
        if found is None:
            raise ToolError(f"there's no monitor {mid}")
        return found

    def fields(args: dict) -> dict:
        out = {k: args[k] for k in EDITABLE if k in args}
        for k, v in out.items():
            want = EDITABLE[k]["type"]
            if (want == "integer") != (isinstance(v, int) and not isinstance(v, bool)) or \
                    (want == "string" and not isinstance(v, str)):
                raise ToolError(f"{k}: expected a {want}")
        if "url" in out and not str(out["url"]).startswith(("http://", "https://")):
            raise ToolError("url: an http:// or https:// address")
        if "interval" in out and not 20 <= out["interval"] <= 86400:
            raise ToolError("interval: 20 to 86400 seconds")
        return out

    def in_group(s: Session, change: dict) -> None:
        # A new monitor starts with parent None (NEW_MONITOR): no group.
        if change.get("parent") is not None:
            group = (s.monitors or {}).get(str(change["parent"]))
            if group is None or group.get("type") != "group":
                raise ToolError(f"parent: {change['parent']} isn't a group monitor (`monitors` lists them)")

    def monitors(s: Session, args: dict) -> str:
        rows = []
        for mid, m in sorted((s.monitors or {}).items(), key=lambda kv: int(kv[0])):
            beats = s.beats.get(str(mid)) or []
            last = beats[-1] if beats else {}
            up = s.uptime.get(str(mid))
            rows.append("\t".join([
                str(mid), str(m.get("name")), str(m.get("type")), target(m),
                "active" if m.get("active") else "paused",
                STATUS.get(last.get("status"), "no checks yet"),
                f"{last.get('ping')}ms" if last.get("ping") is not None else "-",
                f"{up * 100:.2f}%" if isinstance(up, (int, float)) else "-",
            ]))
        if not rows:
            return "No monitors."
        return "id\tname\ttype\ttarget\tactive\tlast check\tping\tuptime 24h\n" + "\n".join(rows)

    def monitor(s: Session, args: dict) -> str:
        mid = monitor_id(args)
        existing(s, mid)
        m = s.call("getMonitor", mid).get("monitor") or {}
        # Not a check's message: it can quote what the target answered, and
        # an agent picks targets (add_monitor), so it'd be a way to read
        # internal pages.
        beats = [{"time": b.get("time"), "status": STATUS.get(b.get("status"), b.get("status")),
                  "ping": b.get("ping")}
                 for b in (s.beats.get(str(mid)) or [])[-10:]]
        return json.dumps({"monitor": shown(m), "recent_checks": beats}, indent=1, default=str)

    def add_monitor(s: Session, args: dict) -> str:
        kind = args.get("type")
        if kind not in TYPES:
            raise ToolError(f"type: one of {', '.join(TYPES)}")
        new = {**NEW_MONITOR, "type": kind, **fields(args)}
        in_group(s, new)
        if not new.get("name"):
            raise ToolError("name: give it one")
        if kind in ("http", "keyword") and new["url"] == "https://":
            raise ToolError("url: the address to check")
        if kind == "keyword" and not new.get("keyword"):
            raise ToolError("keyword: the text the page must contain")
        if kind in ("port", "ping", "dns") and not new.get("hostname"):
            raise ToolError("hostname: the host to check")
        if kind == "port" and not new.get("port"):
            raise ToolError("port: the port to check")
        answer = s.call("add", new)
        return f"Added monitor {answer.get('monitorID')} ({new['name']})."

    def edit_monitor(s: Session, args: dict) -> str:
        mid = monitor_id(args)
        existing(s, mid)
        change = fields(args)
        if not change:
            raise ToolError(f"nothing to change: give one or more of {', '.join(EDITABLE)}")
        in_group(s, change)
        if change.get("parent") == mid:
            raise ToolError("parent: a monitor can't be in itself")
        current = s.call("getMonitor", mid).get("monitor") or {}
        s.call("editMonitor", {**current, **change, "id": mid})
        return f"Changed monitor {mid}: " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in change.items()) + "."

    def simple(event: str, done: str):
        def run(s: Session, args: dict) -> str:
            mid = monitor_id(args)
            name = existing(s, mid).get("name")
            s.call(event, mid)
            return f"{done} monitor {mid} ({name})."
        return run

    one = {"type": "object", "properties": {"id": {"type": "integer", "minimum": 1}}, "required": ["id"],
           "additionalProperties": False}
    settable = dict(EDITABLE)

    return [
        Tool("monitors", "Every monitor: id, name, type, what it checks, whether it's active, its last check, "
             "ping and 24-hour uptime.", {"type": "object", "properties": {}, "additionalProperties": False},
             with_session(monitors)),
        Tool("monitor", "One monitor's settings (never its credentials, headers or body) and its last 10 checks.",
             one, with_session(monitor)),
        Tool("add_monitor", f"Add a monitor of type {', '.join(TYPES)}. http needs url; keyword needs url and "
             "keyword; port needs hostname and port; ping and dns need hostname. It starts active, with no "
             "notifications.",
             {"type": "object", "properties": {"type": {"type": "string", "enum": list(TYPES)}, **settable},
              "required": ["type", "name"], "additionalProperties": False}, with_session(add_monitor),
             lambda a: f"Add a {a.get('type')} monitor {json.dumps(a.get('name'))} for "
                       f"{a.get('url') or a.get('hostname') or '?'}" + (f":{a['port']}" if a.get("port") else "")),
        Tool("edit_monitor", f"Change some of a monitor's settings: {', '.join(EDITABLE)}.",
             {"type": "object", "properties": {"id": {"type": "integer", "minimum": 1}, **settable},
              "required": ["id"], "additionalProperties": False}, with_session(edit_monitor),
             lambda a: f"Change monitor {a.get('id')}'s " + ", ".join(sorted(k for k in a if k != "id"))),
        Tool("pause_monitor", "Pause a monitor: it stops checking (and alerting) until resumed.", one,
             with_session(simple("pauseMonitor", "Paused")), lambda a: f"Pause monitor {a.get('id')}"),
        Tool("resume_monitor", "Resume a paused monitor.", one,
             with_session(simple("resumeMonitor", "Resumed")), lambda a: f"Resume monitor {a.get('id')}"),
        Tool("delete_monitor", "Delete a monitor and its history of checks. This can't be undone.", one,
             with_session(simple("deleteMonitor", "Deleted")),
             lambda a: f"Delete monitor {a.get('id')} and its history (can't be undone)"),
    ]
