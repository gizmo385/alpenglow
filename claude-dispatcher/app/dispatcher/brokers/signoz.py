"""The SigNoz broker: read logs and traces, nothing else.

SigNoz runs with its own login off, behind Keycloak, so the only way in for a
script is straight to ``signoz-signoz-0:8080`` on ``signoz-network``, where
anything that can connect is an admin. The brokers service is on that
network; this module is what makes it read-only: it only ever sends
``POST /api/v5/query_range`` with queries it builds itself, the same shape
``signoz/dashboards/dashboards.py`` uses.

A grant lists the ``service.name`` values an agent may read (policy.py keeps
the sensitive ones out of ``"*"``) and how far back one query reaches. The
service limit is enforced twice: as a clause on the resource attribute, with
Claude's own filter ANDed in as one bracketed group and refused unless its
brackets and quotes balance (and refused if it could guess at redacted text); and on the way out, where any row whose service
isn't granted, or can't be told, is dropped.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time

import httpx

from ..config import Profile, SignozGrant
from .policy import DENIED_SERVICES, WILDCARDS, filter_ok, permitted

log = logging.getLogger("brokers.signoz")

MAX_ROWS = 200
TEXT_MAX = 60_000
FIELD_MAX = 1500
SERVICE = re.compile(r"[A-Za-z0-9_.:/@-]{1,200}")


def signoz_url() -> str:
    return os.environ.get("SIGNOZ_URL", "http://signoz-signoz-0:8080").rstrip("/")


def signoz_client() -> httpx.Client:
    return httpx.Client(base_url=signoz_url(), timeout=60)


def balanced(expr: str) -> bool:
    """Whether a filter's brackets close within it, outside quoted strings,
    and every quote is closed."""
    depth, quote, i = 0, "", 0
    while i < len(expr):
        ch = expr[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0 and not quote


SERVICE_FIELD = "resource.service.name"


def row_service(row: dict) -> str | None:
    """A result row's service.name, wherever this SigNoz version puts it."""
    data = row.get("data") if isinstance(row.get("data"), dict) else row
    for container in (data, data.get("resources_string") or {}, data.get("resource") or {}, data.get("resources") or {}):
        if isinstance(container, dict):
            for key in ("service.name", "serviceName", "resource.service.name"):
                if isinstance(container.get(key), str):
                    return container[key]
    return None


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def tools(Tool, ToolError) -> list:  # noqa: N803 - the server's classes, passed in to avoid an import cycle
    def grant(profile: Profile) -> SignozGrant:
        if profile.brokers.signoz is None:
            raise ToolError(f"{profile.name} may not use the signoz broker")
        return profile.brokers.signoz

    def window(g: SignozGrant, args: dict) -> tuple[int, int]:
        minutes = args.get("minutes", 60)
        if not isinstance(minutes, int) or minutes < 1:
            raise ToolError("minutes: a whole number above 0")
        if minutes > g.max_hours * 60:
            raise ToolError(f"minutes: this agent may look back at most {g.max_hours} hours")
        end = int(time.time() * 1000)
        ago = args.get("ending_minutes_ago", 0)
        if not isinstance(ago, int) or ago < 0 or ago + minutes > g.max_hours * 60:
            raise ToolError(f"ending_minutes_ago: the window must stay within the last {g.max_hours} hours")
        end -= ago * 60_000
        return end - minutes * 60_000, end

    def where(g: SignozGrant, args: dict, extra: list[str] = ()) -> str:
        clauses = list(extra)
        service = args.get("service")
        if service is not None:
            service = str(service)
            if not SERVICE.fullmatch(service):
                raise ToolError("service: a service.name, as `services` lists it")
            if not permitted(service, g.services, DENIED_SERVICES):
                raise ToolError(f"{service} isn't one of the services this agent may read")
            clauses.append(f"{SERVICE_FIELD} = {_quote(service)}")
        elif any(WILDCARDS & set(s) for s in g.services):
            raise ToolError("service: name the service to read (see `services`)")
        else:
            clauses.append(f"{SERVICE_FIELD} IN ({', '.join(_quote(s) for s in g.services)})")
        user = str(args.get("filter") or "").strip()
        if user:
            if not balanced(user) or len(user) > 1000:
                raise ToolError("filter: its brackets and quotes must balance (and stay under 1000 characters)")
            if not filter_ok(user):
                raise ToolError("filter: no REGEXP, LIKE or MATCH, no <, > or BETWEEN on strings, and no matching on what "
                                "redaction hides (password=, token:, Bearer …, a URL's password); use CONTAINS")
            clauses.append(user)
        return " AND ".join(f"({c})" for c in clauses)

    def limit(args: dict, default: int = 50) -> int:
        n = args.get("limit", default)
        if not isinstance(n, int) or n < 1:
            raise ToolError("limit: a whole number above 0")
        return min(n, MAX_ROWS)

    def query(start: int, end: int, request_type: str, spec: dict) -> list[dict]:
        body = {
            "schemaVersion": "v1", "start": start, "end": end, "requestType": request_type,
            "compositeQuery": {"queries": [{"type": "builder_query", "spec": {"name": "A", "stepInterval": 60,
                                                                               "disabled": False, **spec}}]},
        }
        try:
            with signoz_client() as c:
                resp = c.post("/api/v5/query_range", json=body)
        except httpx.HTTPError as err:
            raise ToolError(f"couldn't reach SigNoz: {err}") from err
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200:
            # The detail goes to the brokers' log, not back to the model.
            log.warning("SigNoz answered %s: %s", resp.status_code, resp.text[:1000])
            hint = " Check the filter's syntax." if resp.status_code == 400 else ""
            raise ToolError(f"SigNoz refused the query ({resp.status_code}).{hint}")
        return ((data.get("data") or {}).get("data") or {}).get("results") or []

    def rows_text(g: SignozGrant, results: list[dict], fields: list[str]) -> str:
        rows = []
        for res in results:
            rows.extend(res.get("rows") or [])
        kept, dropped = [], 0
        for row in rows:
            service = row_service(row)
            if service is None or not permitted(service, g.services, DENIED_SERVICES):
                dropped += 1
            else:
                kept.append(row)
        if dropped:
            log.warning("dropped %d rows outside the grant or without a service.name", dropped)
        if not kept:
            return "No matches." + (f" ({dropped} rows weren't from a granted service.)" if dropped else "")
        out = []
        for row in kept:
            data = row.get("data") if isinstance(row.get("data"), dict) else row
            first = [str(row.get("timestamp") or data.get("timestamp") or "")]
            first += [str(data.get(f)) for f in fields if data.get(f) not in (None, "")]
            rest = {k: v for k, v in data.items() if k not in fields and k != "timestamp" and v not in (None, "", {}, [])}
            line = " | ".join(first)
            if rest:
                line += " | " + json.dumps(rest, default=str)[:FIELD_MAX]
            out.append(line)
        text = "\n".join(out)
        if dropped:
            text += f"\n({dropped} rows weren't from a granted service and were left out.)"
        return text[:TEXT_MAX] + ("\n(cut short)" if len(text) > TEXT_MAX else "")

    def services(profile: Profile, args: dict) -> str:
        g = grant(profile)
        start, end = window(g, args)
        results = query(start, end, "scalar", {
            "signal": "logs",
            "filter": {"expression": ""},
            "aggregations": [{"expression": "count()"}],
            "groupBy": [{"name": "service.name", "signal": "", "fieldContext": "resource", "fieldDataType": "string"}],
            "order": [{"key": {"name": "count()"}, "direction": "desc"}],
            "limit": MAX_ROWS,
        })
        lines = []
        for res in results:
            for row in res.get("data") or []:
                if isinstance(row, list) and row and isinstance(row[0], str):
                    if permitted(row[0], g.services, DENIED_SERVICES):
                        lines.append("\t".join(str(v) for v in row))
        return ("service\tlog lines\n" + "\n".join(lines)) if lines else "No granted services had logs in that window."

    def logs(profile: Profile, args: dict) -> str:
        g = grant(profile)
        start, end = window(g, args)
        extra = []
        if args.get("errors_only"):
            extra.append("severity_text IN ('ERROR', 'FATAL')")
        results = query(start, end, "raw", {
            "signal": "logs",
            "filter": {"expression": where(g, args, extra)},
            "order": [{"key": {"name": "timestamp"}, "direction": "desc"}],
            "limit": limit(args),
        })
        return rows_text(g, results, ["severity_text", "body"])

    def traces(profile: Profile, args: dict) -> str:
        g = grant(profile)
        start, end = window(g, args)
        extra = []
        if args.get("errors_only"):
            extra.append("has_error = true")
        slow = args.get("min_duration_ms")
        if slow is not None:
            if not isinstance(slow, int) or slow < 0:
                raise ToolError("min_duration_ms: a whole number")
            extra.append(f"duration_nano > {slow * 1_000_000}")
        results = query(start, end, "raw", {
            "signal": "traces",
            "filter": {"expression": where(g, args, extra)},
            "order": [{"key": {"name": "timestamp"}, "direction": "desc"}],
            "limit": limit(args),
        })
        return rows_text(g, results, ["service.name", "name", "duration_nano", "has_error", "trace_id"])

    window_props = {
        "minutes": {"type": "integer", "minimum": 1, "description": "How far back the window reaches. Default 60."},
        "ending_minutes_ago": {"type": "integer", "minimum": 0, "description": "End the window this long ago. Default 0."},
    }
    filter_props = {
        "service": {"type": "string", "description": "One service.name. Required unless the grant lists exact names."},
        "filter": {"type": "string", "description": "A SigNoz filter expression, e.g. body CONTAINS 'timeout'."},
        "errors_only": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "description": "Default 50."},
    }
    return [
        Tool("services", "The services with logs in a time window, busiest first, with their line counts.",
             {"type": "object", "properties": window_props, "additionalProperties": False}, services),
        Tool("logs", "Log lines, newest first: time, severity, body and attributes.",
             {"type": "object", "properties": {**window_props, **filter_props}, "additionalProperties": False}, logs),
        Tool("traces", "Spans, newest first: service, operation, duration and whether it failed.",
             {"type": "object", "properties": {**window_props, **filter_props,
                                               "min_duration_ms": {"type": "integer", "minimum": 0}},
              "additionalProperties": False}, traces),
    ]
