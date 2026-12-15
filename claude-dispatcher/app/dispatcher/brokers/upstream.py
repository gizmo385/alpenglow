"""Relayed MCP servers: a third-party MCP server (Keycloak's, say) offered to
agents as a broker, with its credentials kept away from them.

The server runs in a container of its own next to the brokers
(``compose.yaml``, ``keycloak-mcp``), holding its own credentials, on a
network only the brokers share with it. The brokers speak to it over MCP's
streamable HTTP transport; a server that only speaks stdio gets
``mcp/stdio_bridge.py`` in front of it. Agents reach it the way they reach
any broker, ``mcp__<name>__<tool>`` through their egress proxy, so
everything the other brokers do still holds: a run token, the agent's
proxy, its grant, the per-run budget, redaction and the untrusted label.

On top of that, every tool of a relayed server is an action (actions.py):
each call waits for a person's yes, reads included. The dispatcher can't
tell a relayed server's reads from its writes, and a person seeing each call
is what lets an agent with web access have it at all (config.py,
_check_broker_agent).

The server's tool list is read from it when an agent asks (and kept for a
few minutes), then narrowed to the grant's ``allow``. A new upstream is an
entry in UPSTREAMS, a broker name in config.UPSTREAM_BROKERS and
config.BROKER_KEYS, and its container in compose.yaml.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

import httpx

log = logging.getLogger("brokers.upstream")

PROTOCOL_VERSION = "2025-06-18"
LIST_TTL = 300  # seconds a server's tool list is kept
TEXT_MAX = 60_000
CALL_TIMEOUT = 60


@dataclass(frozen=True)
class Upstream:
    name: str  # the broker's name: mcp__<name>__<tool>
    url_env: str  # the variable that holds its URL
    default_url: str
    # Tools never offered, whatever a grant says: a server's own way around
    # the dispatcher's rules (bulk changes from a file, say).
    never: frozenset[str] = frozenset()

    @property
    def url(self) -> str:
        return os.environ.get(self.url_env) or self.default_url


UPSTREAMS = {
    "keycloak": Upstream(
        name="keycloak", url_env="KEYCLOAK_MCP_URL", default_url="http://keycloak-mcp:8000/mcp",
        # Resets many passwords from a CSV in one call: one approval for many
        # changes a person can't read on a card.
        never=frozenset({"reset_passwords_batch"}),
    ),
}


class UpstreamError(Exception):
    pass


class Client:
    """A minimal MCP client over streamable HTTP: initialize once, then
    JSON-RPC requests, each answered as JSON or as a short event stream."""

    def __init__(self, url: str, transport: httpx.BaseTransport | None = None):
        self.url = url
        self.transport = transport
        self.session: str | None = None
        self.lock = threading.Lock()
        self.next_id = 0
        self._ready = False

    def _post(self, msg: dict) -> httpx.Response:
        headers = {"accept": "application/json, text/event-stream", "content-type": "application/json",
                   "mcp-protocol-version": PROTOCOL_VERSION}
        if self.session:
            headers["mcp-session-id"] = self.session
        try:
            with httpx.Client(transport=self.transport, timeout=CALL_TIMEOUT) as c:
                return c.post(self.url, content=json.dumps(msg), headers=headers)
        except httpx.HTTPError as err:
            raise UpstreamError(f"couldn't reach the server: {type(err).__name__}") from err

    def _request(self, method: str, params: dict) -> dict:
        self.next_id += 1
        rid = self.next_id
        resp = self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if resp.status_code == 404 and self.session:
            raise _SessionGone
        if resp.status_code >= 400:
            raise UpstreamError(f"the server answered {resp.status_code}")
        if sid := resp.headers.get("mcp-session-id"):
            self.session = sid
        for msg in _messages(resp):
            if msg.get("id") == rid:
                if "error" in msg:
                    raise UpstreamError(str((msg["error"] or {}).get("message") or "error")[:500])
                return msg.get("result") or {}
        raise UpstreamError("the server sent no answer")

    def _ensure(self) -> None:
        if self._ready:
            return
        self._request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                     "clientInfo": {"name": "claude-brokers", "version": "1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._ready = True

    def request(self, method: str, params: dict) -> dict:
        with self.lock:
            for attempt in (1, 2):
                try:
                    self._ensure()
                    return self._request(method, params)
                except _SessionGone:
                    # It restarted and forgot us: start over once.
                    self.session, self._ready = None, False
        raise UpstreamError("the server keeps forgetting its session")


class _SessionGone(Exception):
    pass


def _messages(resp: httpx.Response) -> Iterator[dict]:
    """JSON-RPC messages in a reply: one JSON body, or the data lines of an
    event stream."""
    kind = resp.headers.get("content-type", "")
    if kind.startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                try:
                    msg = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    yield msg
        return
    try:
        body = resp.json()
    except ValueError:
        return
    for msg in body if isinstance(body, list) else [body]:
        if isinstance(msg, dict):
            yield msg


def result_text(result: dict) -> tuple[str, bool]:
    """A tools/call result as text: its text parts, then any structured
    content as JSON. Images and other kinds are named, not passed."""
    parts = []
    for item in result.get("content") or []:
        if item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
        else:
            parts.append(f"[{item.get('type', 'content')} left out]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], indent=1, default=str))
    text = "\n".join(parts) or "(no output)"
    return text[:TEXT_MAX] + ("\n(cut short)" if len(text) > TEXT_MAX else ""), bool(result.get("isError"))


class UpstreamTools:
    """A relayed server's tools, shaped like a broker's ``{name: Tool}``
    (server.py only calls ``get`` and ``values``)."""

    def __init__(self, upstream: Upstream, Tool, ToolError, client: Client | None = None):  # noqa: N803
        self.upstream, self.Tool, self.ToolError = upstream, Tool, ToolError
        self.client = client or Client(upstream.url)
        self.cached: tuple[float, dict] | None = None
        self.lock = threading.Lock()

    def _tools(self) -> dict:
        with self.lock:
            if self.cached and time.monotonic() - self.cached[0] < LIST_TTL:
                return self.cached[1]
        try:
            listed = self.client.request("tools/list", {}).get("tools") or []
        except UpstreamError as err:
            log.warning("%s: couldn't list tools: %s", self.upstream.name, err)
            return self.cached[1] if self.cached else {}
        tools = {}
        for t in listed:
            name = t.get("name")
            if not isinstance(name, str) or name in self.upstream.never:
                continue
            tools[name] = self.Tool(
                name=name, description=str(t.get("description") or "")[:2000],
                schema=t.get("inputSchema") or {"type": "object"}, run=self._runner(name),
                describe=_describe(name))
        with self.lock:
            self.cached = (time.monotonic(), tools)
        return tools

    def _runner(self, name: str):
        def run(_profile, args: dict) -> str:
            try:
                result = self.client.request("tools/call", {"name": name, "arguments": args})
            except UpstreamError as err:
                raise self.ToolError(f"{self.upstream.name}: {err}") from err
            text, is_error = result_text(result)
            if is_error:
                raise self.ToolError(text)
            return text
        return run

    def get(self, name, default=None):
        return self._tools().get(name, default) if isinstance(name, str) else default

    def values(self):
        return self._tools().values()

    def __contains__(self, name) -> bool:
        return self.get(name) is not None


def _describe(name: str):
    """The approval card's line: the tool and its arguments, briefly."""
    def describe(args: dict) -> str:
        shown = ", ".join(f"{k}={json.dumps(v, default=str)[:60]}" for k, v in sorted(args.items()))
        return f"{name}({shown})"
    return describe
