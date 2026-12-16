"""Every broker an agent can be granted, and what each of its tools is.

This is the one list the rest reads: config.py checks grants against it,
the brokers' server (brokers/server.py) serves what it names, the dashboard
gets it as the catalogue (``GET /brokers/catalogue``) for the agent editor,
and agent.yaml grants pick from it.

Two sorts of broker:

- **Native** ones (NATIVE below) are code in ``brokers/``: a module with a
  ``tools(Tool, ToolError)`` function, an entry in ``server.MAKERS``, and a
  BrokerSpec here. Each tool says whether it changes the server (``write``)
  and whether it returns something private (``sensitive``); those two flags
  decide when a person has to say yes (brokers/actions.py):

  * a write tool waits for a person on every call, whichever agent has it;
  * a sensitive tool may only be called without asking by an agent that
    can't send anything out (no egress, web or write tools, no proving).

- **Relayed** ones are third-party MCP servers (brokers/upstream.py), listed in
  ``agents/mcp-servers.yaml`` rather than in code: a name, a title, the URL
  the brokers reach it at, and tools never to offer. Their tools are whatever
  the server lists, and every call waits for a person, reads included.

Adding a native broker, step by step, is in agents/README.md ("Adding a
broker"); adding a relayed one is an entry in mcp-servers.yaml and its
container in compose.yaml.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

RELAYED_FILE = "mcp-servers.yaml"
RELAYED_KEYS = {"title", "description", "instructions", "url", "never", "token_env"}
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
# Broker names go in URLs (/broker/<name>/mcp) and tool names
# (mcp__<name>__<tool>); the egress proxy only relays [a-z]+.
NAME = re.compile(r"[a-z]{2,32}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    # It changes something on the server: every call waits for a person.
    write: bool = False
    # It returns something private (logs, records about people).
    sensitive: bool = False
    # It makes the server send requests where the agent says (an Uptime Kuma
    # monitor on any URL): a way to send data out, like egress hosts, even
    # with a person's yes, who can't tell data from a path on a card.
    outbound: bool = False


@dataclass(frozen=True)
class BrokerSpec:
    name: str
    title: str  # what a person calls it: "Uptime Kuma"
    description: str  # one line, for the editor and the dashboard
    instructions: str  # what Claude is told about it (MCP initialize)
    tools: tuple[ToolSpec, ...] = ()
    # The grant key that says what it covers ("containers", "services"), if any.
    scope: str | None = None
    # Grant keys beyond allow and approve (config.py parses them).
    keys: frozenset[str] = frozenset()
    # Relayed MCP servers only.
    relayed: bool = False
    url: str = ""
    never: frozenset[str] = frozenset()
    # The brokers' environment variable holding the token they send it
    # (Authorization: Bearer), so a server reachable by mistake still
    # refuses everyone else.
    token_env: str = ""

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(t.name for t in self.tools)

    @property
    def write_tools(self) -> frozenset[str]:
        return frozenset(t.name for t in self.tools if t.write)

    @property
    def sensitive_tools(self) -> frozenset[str]:
        return frozenset(t.name for t in self.tools if t.sensitive)

    @property
    def outbound_tools(self) -> frozenset[str]:
        return frozenset(t.name for t in self.tools if t.outbound)

    def catalogue(self) -> dict:
        """As the agent editor reads it."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            # A relayed server's tools are whatever it lists: "*".
            "tools": ["*"] if self.relayed else list(self.tool_names),
            "writeTools": sorted(self.write_tools),
            "sensitiveTools": sorted(self.sensitive_tools),
            "outboundTools": sorted(self.outbound_tools),
            # Every call of a relayed server's tools waits for a person.
            "relayed": self.relayed,
            "scope": self.scope,
        }


def _tools(*specs: str) -> tuple[ToolSpec, ...]:
    """"name" or "name:flag,flag", flags from write, sensitive, outbound."""
    out = []
    for s in specs:
        name, _, flags = s.partition(":")
        given = set(filter(None, flags.split(",")))
        if unknown := given - {"write", "sensitive", "outbound"}:
            raise ValueError(f"{name}: unknown flag(s) {', '.join(sorted(unknown))}")
        out.append(ToolSpec(name, write="write" in given, sensitive="sensitive" in given,
                            outbound="outbound" in given))
    return tuple(out)


NATIVE: tuple[BrokerSpec, ...] = (
    BrokerSpec(
        name="signoz", title="SigNoz", description="Logs, traces and metrics",
        instructions="Read-only access to the home server's logs, traces and metrics in SigNoz. Start with "
                     "`services` to see what's there, then narrow `logs` or `traces` by service, time window and a "
                     "filter. For numbers, find a metric with `metric_names` and summarise it with `metrics`.",
        tools=_tools("services:sensitive", "logs:sensitive", "traces:sensitive", "metric_names:sensitive",
                     "metrics:sensitive"),
        scope="services", keys=frozenset({"services", "metrics", "max_hours"}),
    ),
    BrokerSpec(
        name="docker", title="Docker", description="Containers: list, inspect, logs, start, stop and restart",
        instructions="The home server's containers on the main Docker daemon: list them, inspect one (environment "
                     "variables are removed) and read its recent logs, and, each only once a person approves the "
                     "call, start, stop or restart one.",
        tools=_tools("containers", "inspect:sensitive", "logs:sensitive", "start:write", "stop:write",
                     "restart:write"),
        scope="containers", keys=frozenset({"containers", "log_lines"}),
    ),
    BrokerSpec(
        name="proving", title="Proving stacks", description="Throwaway trials of a service, its own stacks only",
        instructions="Start throwaway trials of a service (proving stacks) at https://<name>.proving.acbc.house "
                     "from a compose file, then check on them, read their logs and take them down. `up` returns the "
                     "URL. Trials reach the internet but not the home network, and expire on their own. `link` asks "
                     "a person to let a trial reach one port of a real service.",
        # Only its own throwaway stacks: nothing private, and it asks a
        # person for links itself (brokers/proving_links.py).
        tools=_tools("up", "ps", "logs", "restart", "down"),
        keys=frozenset({"max_stacks", "ttl_days"}),
    ),
    BrokerSpec(
        name="uptime", title="Uptime Kuma", description="Monitors and their recent checks",
        instructions="Uptime Kuma, which watches whether the home server's services are up: list its monitors and "
                     "read one with its recent checks. Adding, changing, pausing, resuming or deleting a monitor "
                     "waits for a person's approval on each call.",
        tools=_tools("monitors", "monitor", "add_monitor:write,outbound", "edit_monitor:write,outbound",
                     "pause_monitor:write",
                     "resume_monitor:write", "delete_monitor:write"),
    ),
    BrokerSpec(
        name="keycloak", title="Keycloak", description="Clients for new services: list, read and create",
        instructions="Keycloak, the home server's single sign-on (realm acbc.house): list its clients and read "
                     "one, and create an OpenID Connect client for a new service, which waits for a person's "
                     "approval. A new client's URLs must be https on the home server's domains. You never see a "
                     "client's secret: after creating a confidential client, give the person the link to its "
                     "Credentials tab to copy it into the service's settings themselves.",
        tools=_tools("clients", "client", "create_client:write"),
    ),
)


@dataclass(frozen=True)
class Registry:
    """The native brokers and the relayed ones mcp-servers.yaml lists."""

    relayed: tuple[BrokerSpec, ...] = ()
    native: tuple[BrokerSpec, ...] = field(default=NATIVE)

    @property
    def all(self) -> tuple[BrokerSpec, ...]:
        return self.native + self.relayed

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(b.name for b in self.all)

    def get(self, name: str) -> BrokerSpec | None:
        return next((b for b in self.all if b.name == name), None)

    def catalogue(self) -> list[dict]:
        return [b.catalogue() for b in self.all]


NATIVE_BY_NAME = {b.name: b for b in NATIVE}


def load_relayed(path: Path) -> tuple[BrokerSpec, ...]:
    """The relayed MCP servers ``path`` (mcp-servers.yaml) lists; none if it
    doesn't exist. Raises ValueError for anything malformed."""
    return load_relayed_text(path.read_text()) if path.is_file() else ()


def load_relayed_text(text: str) -> tuple[BrokerSpec, ...]:
    """As load_relayed, from the file's text."""
    raw = yaml.safe_load(text)
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ValueError(f"{RELAYED_FILE}: expected a mapping of server names")
    out = []
    for name, entry in raw.items():
        where = f"{RELAYED_FILE}: {name}"
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f"{where}: a server's name is 2-32 lowercase letters")
        if name in NATIVE_BY_NAME:
            raise ValueError(f"{where}: that's a native broker's name")
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: expected a mapping")
        if unknown := set(entry) - RELAYED_KEYS:
            raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))}")
        url = str(entry.get("url") or "")
        if not re.fullmatch(r"https?://[A-Za-z0-9_.-]+(:\d+)?(/[^\s]*)?", url):
            raise ValueError(f"{where}: url: the http(s) address the brokers reach its MCP endpoint at")
        never = entry.get("never") or []
        if not isinstance(never, list) or not all(isinstance(t, str) and TOOL_NAME.fullmatch(t) for t in never):
            raise ValueError(f"{where}: never: a list of tool names")
        token_env = str(entry.get("token_env") or "")
        if not ENV_NAME.fullmatch(token_env):
            raise ValueError(f"{where}: token_env: the brokers' environment variable with the token it requires "
                             "(UPPER_CASE)")
        title = str(entry.get("title") or name)
        out.append(BrokerSpec(
            name=name, title=title, description=str(entry.get("description") or ""),
            instructions=" ".join(str(entry.get("instructions") or f"{title}, relayed by the brokers.").split())
            + " Every call, reads included, waits for a person's approval, so ask for what you need in as few "
              "calls as you can, and say why before you call.",
            relayed=True, url=url, never=frozenset(never), token_env=token_env,
        ))
    return tuple(out)
