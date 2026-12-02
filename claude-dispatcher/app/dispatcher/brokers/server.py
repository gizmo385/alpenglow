"""The brokers' HTTP service: each broker is an MCP server at
``/broker/<name>/mcp``, speaking JSON-RPC over plain POSTs (MCP's
streamable HTTP transport, without the optional server-sent events).

Run on a unix socket that egress proxies mount:

    uvicorn dispatcher.brokers.server:app --uds /run/brokers/broker.sock

Every call needs ``Authorization: Bearer <run token>``. The token names the
run and its agent; the agent's ``brokers:`` grant decides what the call may
touch. Each call is logged as one JSON line (``docker logs``), with the run
and agent but not the results.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request, Response

from .. import config as config_mod
from ..config import Config, Profile
from . import docker_read, signoz, tokens

log = logging.getLogger("brokers")

PROTOCOL_VERSION = "2025-06-18"
MAX_BODY = 256 * 1024


class ToolError(Exception):
    """A refused or failed call, reported to Claude as the tool's result."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable[[Profile, dict], str]


@dataclass
class State:
    cfg: Config
    secret: str
    run_active: Callable[[str], bool]
    brokers: dict[str, dict[str, Tool]]


def _rpc_result(rid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def handle_rpc(state: State, broker: str, profile: Profile, run_id: str, msg: dict) -> dict | None:
    """One JSON-RPC message; None for a notification (no reply)."""
    rid, method = msg.get("id"), msg.get("method")
    if rid is None:
        return None
    tools = state.brokers[broker]
    if method == "initialize":
        params = msg.get("params") or {}
        return _rpc_result(rid, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": f"claude-broker-{broker}", "version": "1"},
            "instructions": BROKER_INSTRUCTIONS[broker],
        })
    if method == "ping":
        return _rpc_result(rid, {})
    if method == "tools/list":
        return _rpc_result(rid, {"tools": [
            {"name": t.name, "description": t.description, "inputSchema": t.schema} for t in tools.values()
        ]})
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        tool = tools.get(name)
        if tool is None or not isinstance(args, dict):
            return _rpc_error(rid, -32602, f"no tool {name!r}")
        try:
            text, is_error = tool.run(profile, args), False
        except ToolError as err:
            text, is_error = str(err), True
        except Exception:
            log.exception("broker %s tool %s failed", broker, name)
            text, is_error = "The broker hit an error; it's in the brokers' logs.", True
        log.info(json.dumps({"run": run_id, "agent": profile.name, "broker": broker, "tool": name,
                             "args": args, "error": is_error, "chars": len(text)}, default=str))
        return _rpc_result(rid, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return _rpc_error(rid, -32601, f"method {method!r} isn't supported")


BROKER_INSTRUCTIONS = {
    "signoz": "Read-only access to the home server's logs and traces in SigNoz. Start with `services` to see "
              "what's there, then narrow `logs` or `traces` by service, time window and a filter.",
    "docker": "Read-only access to the home server's containers on the main Docker daemon: list them, inspect "
              "one (environment variables are removed), and read its recent logs.",
}


def build_brokers() -> dict[str, dict[str, Tool]]:
    return {
        "signoz": {t.name: t for t in signoz.tools(Tool, ToolError)},
        "docker": {t.name: t for t in docker_read.tools(Tool, ToolError)},
    }


def create_app(state: State | None = None) -> FastAPI:
    holder: dict = {"state": state}

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        if holder["state"] is None:
            from ..store import Store

            store = Store("")  # the run table, from the PG* variables

            def run_active(run_id: str) -> bool:
                run = store.get(run_id)
                return run is not None and run.status == "running"

            holder["state"] = State(
                cfg=config_mod.load(Path(os.environ.get("AGENTS_PATH", "/config/agents"))),
                secret=os.environ.get("BROKER_SECRET", ""),
                run_active=run_active,
                brokers=build_brokers(),
            )
            if not holder["state"].secret:
                log.error("BROKER_SECRET isn't set: every call will be refused")
        yield

    app = FastAPI(title="claude-brokers", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.api_route("/broker/{broker}/mcp", methods=["GET", "DELETE"])
    async def no_stream(broker: str) -> Response:
        # No server-sent events and no session state to delete.
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.post("/broker/{broker}/mcp")
    async def mcp(broker: str, request: Request) -> Response:
        st: State = holder["state"]
        header = request.headers.get("authorization", "")
        claims = tokens.verify(st.secret, header.removeprefix("Bearer ").strip()) if header.startswith("Bearer ") else None
        if claims is None:
            return Response(status_code=401, content="a valid run token is needed\n")
        profile = st.cfg.profiles.get(claims.agent)
        if profile is None or broker not in st.brokers or broker not in profile.brokers.names:
            log.warning("run %s (%s) refused broker %s", claims.run_id, claims.agent, broker)
            return Response(status_code=403, content=f"{claims.agent} may not use the {broker} broker\n")
        if not st.run_active(claims.run_id):
            return Response(status_code=401, content="that run has finished\n")
        body = await request.body()
        if len(body) > MAX_BODY:
            return Response(status_code=413)
        try:
            msg = json.loads(body)
        except ValueError:
            return Response(status_code=400, content="expected JSON-RPC\n")
        messages = msg if isinstance(msg, list) else [msg]
        replies = [r for m in messages if isinstance(m, dict)
                   if (r := handle_rpc(st, broker, profile, claims.run_id, m)) is not None]
        if not replies:
            return Response(status_code=202)
        out = replies if isinstance(msg, list) else replies[0]
        return Response(content=json.dumps(out), media_type="application/json")

    return app


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
app = create_app()
