"""Scoped policy operations via the dashboard or an explicitly scoped local socket."""
import json
import socket

from . import actions, updates

SOCKET = "/run/egress-control/policy.sock"


def exchange(request):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(8)
        client.connect(SOCKET)
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as stream:
            return json.loads(stream.readline(256 * 1024))


def tools(Tool, ToolError):
    def make(name, description, fields, summary=None):
        def run(profile, args):
            grant = profile.brokers.egress
            if not grant or name not in grant.allow:
                raise ToolError("not granted")
            all_managed = grant.services == ("*",)
            if not all_managed and name != "list_services" and args.get("service") not in grant.services:
                raise ToolError("service outside this grant")
            request = {**args, "op": name}
            if summary:
                try:
                    by, _ = actions.approved()
                except RuntimeError as err:
                    raise ToolError(str(err)) from err
            # Wildcard means the dashboard's current managed inventory. A
            # named grant keeps its existing second, socket-side allowlist.
            if all_managed:
                if summary:
                    request.update(by=by[:100], agent=profile.name)
                try:
                    reply = updates.dashboard().call("POST", "/egress", request)
                except updates.DashboardError as err:
                    raise ToolError(str(err)) from err
                return json.dumps(reply["result"])
            try:
                reply = exchange(request)
            except (OSError, ValueError) as err:
                raise ToolError("Egress control unavailable. Check the socket and egress serve.") from err
            if "error" in reply:
                raise ToolError(reply["error"])
            result = reply["result"]
            if name == "list_services":
                result = sorted(set(result).intersection(grant.services))
            return json.dumps(result)

        schema = {"type": "object", "properties": {k: {"type": "string"} for k in fields},
                  "required": list(fields), "additionalProperties": False}
        if "mode" in fields:
            schema["properties"]["mode"]["enum"] = ["watch", "listed", "none"]
        return Tool(name, description, schema, run, summary)

    return [
        make("list_services", "List managed services visible to you.", ()),
        make("get_policy", "Show one service's current mode, subnet and sites.", ("service",)),
        make("seen", "Up to 100 recent watch-mode destinations, with counts and timestamps.", ("service",)),
        make("add_site", "Add a domain and all subdomains to the listed policy.", ("service", "site"),
             lambda a: f"Add {a['site']} and subdomains to {a['service']}'s allowed sites"),
        make("remove_site", "Remove a listed domain. A parent entry can still allow it.", ("service", "site"),
             lambda a: f"Remove {a['site']} from {a['service']}'s allowed sites"),
        make("set_mode", "Set watch, listed or none for new public web connections.", ("service", "mode"),
             lambda a: f"Set {a['service']} to {a['mode']} (watch allows all named web traffic)"),
    ]
