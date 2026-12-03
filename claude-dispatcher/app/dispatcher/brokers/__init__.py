"""Credential brokers: narrow, read-only actions a job may ask for, with the
credential (or the network access) held here and never in the job.

The brokers run as their own service next to the dispatcher (``compose.yaml``,
``brokers``), on the main Docker daemon, where they can reach docker-proxy and
SigNoz. Jobs run on the rootless job daemon and can't, so the agent's egress
proxy relays ``/broker/<name>/mcp`` to the brokers' unix socket, which is the
one thing it mounts (``egress-proxy.js``).

Each broker is an MCP server over HTTP (``server.py``), so Claude sees its
actions as ordinary tools (``mcp__docker__logs``). A call needs the run's
token (``tokens.py``), minted by the dispatcher for one run of one agent; it
stops working when the run ends. What a call may touch comes from that agent's
``brokers:`` in ``agent.yaml``, read here from the same reviewed files.
"""
