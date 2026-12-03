"""The SigNoz broker: read logs, traces and metrics, nothing else.

SigNoz runs with its own login off, behind Keycloak, so the only way in for a
script is straight to ``signoz-signoz-0:8080`` on ``signoz-network``, where
anything that can connect is an admin. The brokers service is on that
network; this module is what makes it read-only: it only ever sends
``POST /api/v5/query_range`` with queries it builds itself, the same shape
``signoz/dashboards/dashboards.py`` uses, and ``POST /api/v1/metrics`` (the
metrics explorer's list of metric names) for ``metric_names``.

A grant lists the ``service.name`` values an agent may read (policy.py keeps
the sensitive ones out of ``"*"``) and how far back one query reaches. The
service limit is enforced twice: as a clause on the resource attribute, with
Claude's own filter ANDed in as one bracketed group and refused unless its
brackets and quotes balance (and refused if it could guess at redacted text); and on the way out, where any row whose service
isn't granted, or can't be told, is dropped.

Metrics are granted by metric name instead (``metrics:`` in the grant), since
host, Caddy and Pi-hole metrics have no service.name. They come back as a
short summary per series, never raw points, and a series labelled with a
sensitive service or container is dropped unless the grant names it.
"""

from __future__ import annotations

import json
import logging
import math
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
METRIC = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
LABEL = re.compile(r"[A-Za-z0-9_.]{1,100}")
MAX_SERIES = 20
MAX_POINTS = 60
# Labels that name a service or container: a series carrying a sensitive one
# is dropped, as its logs would be.
SERVICE_LABELS = {"service.name", "container.name", "container_name", "service_name", "name"}
# stat -> (timeAggregation, spaceAggregation or None for `across`)
STATS = {
    "avg": ("avg", None), "min": ("min", None), "max": ("max", None), "sum": ("sum", None),
    "latest": ("latest", None), "count": ("count", None), "rate": ("rate", None), "increase": ("increase", None),
    "p50": ("", "p50"), "p90": ("", "p90"), "p95": ("", "p95"), "p99": ("", "p99"),
}
ACROSS = ("sum", "avg", "max", "min")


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


def _num(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _fmt(n: float) -> str:
    return f"{n:.4g}" if abs(n) < 1e6 else f"{n:.3e}"


def series_of(results: list[dict]) -> list[tuple[dict, list[tuple[int, float]]]]:
    """(labels, [(timestamp ms, value)]) for each series in a time_series
    result, in the v5 shape or the older flat one."""
    out = []

    def add(series: list) -> None:
        for one in series or []:
            if not isinstance(one, dict):
                continue
            raw = one.get("labels") or {}
            if isinstance(raw, list):
                labels = {str((l.get("key") or {}).get("name", "")): str(l.get("value", ""))
                          for l in raw if isinstance(l, dict)}
            elif isinstance(raw, dict):
                labels = {str(k): str(v) for k, v in raw.items()}
            else:
                labels = {}
            points = []
            for v in one.get("values") or []:
                if isinstance(v, dict) and (n := _num(v.get("value"))) is not None:
                    points.append((int(_num(v.get("timestamp")) or 0), n))
            out.append((labels, sorted(points)))

    for res in results:
        if not isinstance(res, dict):
            continue
        for agg in res.get("aggregations") or []:
            if isinstance(agg, dict):
                add(agg.get("series"))
        add(res.get("series"))
    return out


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

    def metric_grant(g: SignozGrant, name) -> str:
        name = str(name or "")
        if not METRIC.fullmatch(name):
            raise ToolError("metric: a metric name, as `metric_names` lists it")
        if not permitted(name, g.metrics, ()):
            raise ToolError(f"{name} isn't one of the metrics this agent may read")
        return name

    def series_ok(g: SignozGrant, labels: dict) -> bool:
        named = ("*",) + tuple(s for s in g.services if not WILDCARDS & set(s))
        return all(permitted(v, named, DENIED_SERVICES) for k, v in labels.items() if k in SERVICE_LABELS)

    def metric_names(profile: Profile, args: dict) -> str:
        g = grant(profile)
        start, end = window(g, args)
        search = str(args.get("search") or "").strip().lower()
        body = {"offset": 0, "limit": 500, "orderBy": {"columnName": "samples", "order": "desc"},
                "start": start, "end": end, "filters": {"items": [], "op": "AND"}}
        try:
            with signoz_client() as c:
                resp = c.post("/api/v1/metrics", json=body)
        except httpx.HTTPError as err:
            raise ToolError(f"couldn't reach SigNoz: {err}") from err
        try:
            data = resp.json()
        except ValueError:
            data = {}
        found = ((data.get("data") or {}).get("metrics") if isinstance(data.get("data"), dict) else None)
        if resp.status_code != 200 or not isinstance(found, list):
            log.warning("SigNoz metrics list answered %s: %s", resp.status_code, resp.text[:1000])
            raise ToolError("SigNoz didn't list its metrics. The dashboards in the repo "
                            "(signoz/dashboards/dashboards.py) name the ones they use; query one with `metrics`.")
        lines = []
        for m in found:
            if not isinstance(m, dict):
                continue
            name = str(m.get("metric_name") or m.get("metricName") or "")
            if not METRIC.fullmatch(name) or not permitted(name, g.metrics, ()):
                continue
            if search and search not in name.lower():
                continue
            lines.append("\t".join([name, str(m.get("type") or ""), str(m.get("unit") or ""),
                                    str(m.get("description") or "")[:200]]))
        if not lines:
            return "No granted metrics" + (f" matching {search!r}" if search else "") + " in that window."
        return "metric\ttype\tunit\tdescription\n" + "\n".join(lines[:MAX_ROWS])

    def metrics(profile: Profile, args: dict) -> str:
        g = grant(profile)
        start, end = window(g, args)
        name = metric_grant(g, args.get("metric"))
        stat = args.get("stat", "avg")
        if stat not in STATS:
            raise ToolError(f"stat: one of {', '.join(STATS)}")
        across = args.get("across", "sum")
        if across not in ACROSS:
            raise ToolError(f"across: one of {', '.join(ACROSS)}")
        by = args.get("by") or []
        if not isinstance(by, list) or len(by) > 3 or not all(isinstance(b, str) and LABEL.fullmatch(b) for b in by):
            raise ToolError("by: up to 3 label names, like service.name or host")
        time_agg, space_agg = STATS[stat]
        user = str(args.get("filter") or "").strip()
        if user:
            if not balanced(user) or len(user) > 1000:
                raise ToolError("filter: its brackets and quotes must balance (and stay under 1000 characters)")
            if not filter_ok(user):
                raise ToolError("filter: no REGEXP, LIKE or MATCH, no <, > or BETWEEN on strings, and no matching "
                                "on what redaction hides (password=, token:, Bearer …, a URL's password)")
        minutes = (end - start) // 60_000
        step = max(60, -(-minutes * 60 // MAX_POINTS) // 60 * 60)
        results = query(start, end, "time_series", {
            "signal": "metrics",
            "stepInterval": step,
            "aggregations": [{"metricName": name, "temporality": "", "timeAggregation": time_agg,
                              "spaceAggregation": space_agg or across, "reduceTo": "avg"}],
            "filter": {"expression": user},
            "groupBy": [{"name": b, "signal": "", "fieldContext": "", "fieldDataType": "string"} for b in by],
            "order": [{"key": {"name": "__result"}, "direction": "desc"}] if by else [],
            "limit": MAX_SERIES,
        })
        all_series = series_of(results)
        kept = [(lb, pts) for lb, pts in all_series if series_ok(g, lb)]
        dropped = len(all_series) - len(kept)
        if not kept:
            return "No data." + (f" ({dropped} series were from services this agent can't read.)" if dropped else "")
        what = f"{name}, {stat}" + ("" if space_agg else " (summed across series)" if across == "sum" else f" ({across} across series)")
        out = [f"{what}, one point per {step // 60} min, times UTC"]
        for labels, pts in kept[:MAX_SERIES]:
            head = ", ".join(f"{k}={v}" for k, v in sorted(labels.items())) or "all"
            if not pts:
                out.append(f"{head}: no points")
                continue
            vals = [v for _, v in pts]
            peak_t = max(pts, key=lambda p: p[1])[0]
            out.append(f"{head}: min {_fmt(min(vals))} avg {_fmt(sum(vals) / len(vals))} max {_fmt(max(vals))} "
                       f"(at {time.strftime('%m-%d %H:%M', time.gmtime(peak_t / 1000))}) last {_fmt(vals[-1])}")
            stride = max(1, -(-len(pts) // 24))
            out.append("  " + " ".join(f"{time.strftime('%H:%M', time.gmtime(t / 1000))}={_fmt(v)}"
                                       for t, v in pts[::stride]))
        if dropped:
            out.append(f"({dropped} series were from services this agent can't read and were left out.)")
        return "\n".join(out)[:TEXT_MAX]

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
        Tool("metric_names", "The metrics SigNoz has in a time window, busiest first, with type, unit and "
             "description. `search` narrows by name.",
             {"type": "object", "properties": {**window_props, "search": {"type": "string"}},
              "additionalProperties": False}, metric_names),
        Tool("metrics", "One metric over a time window: a summary (min, avg, max and when, last) and a short "
             "series for each group. Rates are per second.",
             {"type": "object", "properties": {
                 **window_props,
                 "metric": {"type": "string", "description": "A metric name, as `metric_names` lists it."},
                 "stat": {"type": "string", "enum": list(STATS),
                          "description": "Per series over time. rate/increase for counters, p50-p99 for "
                                         "histograms, avg/max/latest for gauges. Default avg."},
                 "across": {"type": "string", "enum": list(ACROSS),
                            "description": "How series are combined into each group. Default sum."},
                 "by": {"type": "array", "items": {"type": "string"}, "maxItems": 3,
                        "description": "Labels to group by, e.g. [\"service.name\"]. The 20 largest groups."},
                 "filter": {"type": "string", "description": "A SigNoz filter on labels, e.g. state = 'used'."},
             }, "required": ["metric"], "additionalProperties": False}, metrics),
    ]
