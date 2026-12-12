"""Links: one proving stack reaching one port of one real service, because a
person said it may.

Proving stacks can't reach the home network (the proving daemon's firewall
rule) and share nothing with the real services' Docker daemon. A link is the
one deliberate way through, for trying an integration: the stack ``abs`` may
open TCP connections to port 8000 of the container ``youtube-rss`` on the
main daemon, and nothing else.

How a connection travels, with no network path between the two daemons::

    trial container            (proving daemon, the stack's own network)
      -> forwarder container   "proving-abs__link_...", answers to the
                               target's name on that network (runner.py)
      -> a unix socket         /var/lib/proving-links/abs/<target>_<port>.sock,
                               the only thing mounted into the forwarder
      -> the relay             (main daemon, relay.py), which listens on that
                               socket and connects to the target over the
                               caddy network

The relay only makes sockets for links in its list, and the list is written
by the brokers from what a person allowed (brokers/proving.py). Which stack
may use a link is decided by which folder its forwarder gets: only its own.
The firewall isn't touched, and nothing listens on the network.

What a link doesn't do: it reaches the target's port directly, not through
Caddy, so a login Caddy adds in front of a service (forward_auth) isn't in
the way, and the target sees the relay's address on the caddy network.
Whatever login the target has itself is the protection that's left. The
card a person answers says so.

A trial that broke out of its container would be the proving user, who can
open every link's socket that's currently allowed, for any stack; still
nothing that isn't linked.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

# A container's name on the main daemon, as `docker ps` shows it.
TARGET = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
STACK = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")

# The network the relay shares with the real services: the one Caddy reaches
# them on. A container that isn't on it can't be linked (the databases, the
# Docker proxies, the dispatcher).
RELAY_NETWORK = "caddy"

# Compose projects (service folders) whose containers are never linked,
# whoever asks and whoever answers: the edge, logins, the dashboard (which
# can change the server), the firewall's brain, the backups, the LAN's DNS
# and the logs of everything.
NEVER = frozenset({"caddy", "keycloak", "alpenglow_dashboard", "crowdsec", "kopia", "pihole", "signoz",
                   "docker-proxy", "postgres", "redis", "claude-dispatcher"})

# At most this many links (waiting or allowed) for one stack.
MAX_PER_STACK = 3

# Where the forwarders find their stack's sockets, on the server and inside
# a forwarder.
HOST_SOCKET_DIR = "/var/lib/proving-links"
FORWARDER_SOCKET_DIR = "/links"


@dataclass(frozen=True)
class Link:
    stack: str
    target: str  # the container's name on the main daemon
    port: int

    def __post_init__(self) -> None:
        if not STACK.fullmatch(self.stack) or len(self.stack) > 30:
            raise ValueError(f"not a stack name: {self.stack!r}")
        if not TARGET.fullmatch(self.target):
            raise ValueError(f"not a container name: {self.target!r}")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= 65535:
            raise ValueError(f"not a port: {self.port!r}")

    @property
    def subject(self) -> str:
        """How a permission request names it (permissions.py)."""
        return f"{self.stack} -> {self.target}:{self.port}"

    @property
    def socket_name(self) -> str:
        return f"{self.target}_{self.port}.sock"

    @property
    def aliases(self) -> tuple[str, ...]:
        """The names the forwarder answers to on the stack's network: the
        target's own, and one without underscores for clients that won't
        take them in a host name."""
        plain = re.sub(r"[^a-z0-9-]+", "-", self.target.lower()).strip("-")
        return tuple(dict.fromkeys((self.target, plain))) if plain else (self.target,)

    @property
    def address(self) -> str:
        """What the trial connects to."""
        return f"{self.aliases[-1]}:{self.port}"


SUBJECT = re.compile(r"(?P<stack>\S+) -> (?P<target>[^\s:]+):(?P<port>\d{1,5})")


def parse_subject(subject: str) -> Link:
    m = SUBJECT.fullmatch(subject.strip())
    if not m:
        raise ValueError("a link is written 'stack -> container:port'")
    return Link(m["stack"], m["target"], int(m["port"]))


def write_list(path: str | os.PathLike, links: list[Link]) -> None:
    """Replace the relay's list, all at once."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"links": [{"stack": ln.stack, "target": ln.target, "port": ln.port}
                                         for ln in sorted(set(links), key=lambda ln: ln.subject)]}, indent=1) + "\n")
    os.replace(tmp, path)


def read_list(path: str | os.PathLike) -> list[Link]:
    """The relay's list. Entries that aren't links are left out, so one bad
    line can't open or close anything else."""
    raw = json.loads(Path(path).read_text())
    links = []
    for entry in raw.get("links") or [] if isinstance(raw, dict) else []:
        try:
            links.append(Link(entry["stack"], entry["target"], entry["port"]))
        except (KeyError, TypeError, ValueError):
            continue
    return links
