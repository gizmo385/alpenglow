"""The brokers' HTTP service: each broker is an MCP server at
``/broker/<name>/mcp``, speaking JSON-RPC over plain POSTs (MCP's
streamable HTTP transport, without the optional server-sent events).

Run on a unix socket that egress proxies mount:

    uvicorn dispatcher.brokers.server:app --uds /run/brokers/broker.sock

A call is served only if all of these hold:

- ``Authorization: Bearer <run token>``, signed with ``BROKER_SECRET``, not
  expired, for a run that the run table says is still running, as that agent;
- ``X-Broker-Proxy`` is that agent's proxy key, which only its egress proxy
  adds, so a token copied out of one job is useless through another agent's
  proxy;
- the token's grant digest matches the grants loaded here, so a stale copy of
  agents/ fails closed;
- the agent's ``brokers:`` grants this broker, and the run is within its
  budget (policy.py).

What a call returns is redacted and labelled as untrusted. Each call is
logged as one JSON line (``docker logs``) with the run, agent, tool and
arguments, but not the results.

The same socket serves ``/proving/...`` for the dispatcher, which passes the
dashboard's Proving page through: every proving stack, its logs and kept
files, and restart, +7 days, take down and run again. Those need
``X-Dispatcher-Key`` (tokens.dispatcher_key), which no egress proxy relays.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from .. import config as config_mod
from ..config import Config, Profile
from . import docker_read, policy, proving, signoz, tokens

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
    # A run's (status, agent) from the run table, or None.
    run_lookup: Callable[[str], tuple[str, str] | None]
    brokers: dict[str, dict[str, Tool]]
    budgets: policy.Budgets
    proving_admin: object | None = None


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
            {"name": t.name, "description": t.description, "inputSchema": t.schema}
            for t in tools.values() if profile.brokers.allows(broker, t.name)
        ]})
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name"), params.get("arguments") or {}
        tool = tools.get(name) if isinstance(name, str) and profile.brokers.allows(broker, name) else None
        if tool is None or not isinstance(args, dict):
            return _rpc_error(rid, -32602, f"no tool {name!r}")
        usage, why = state.budgets.begin(run_id)
        if usage is None:
            log.warning(json.dumps({"run": run_id, "agent": profile.name, "broker": broker, "tool": name,
                                    "args": _logged_args(broker, args), "refused": why}, default=str))
            return _rpc_result(rid, {"content": [{"type": "text", "text": why}], "isError": True})
        token = proving.CURRENT_RUN.set(run_id)
        try:
            text, is_error = tool.run(profile, args), False
        except ToolError as err:
            text, is_error = str(err), True
        except Exception:
            log.exception("broker %s tool %s failed", broker, name)
            text, is_error = "The broker hit an error; it's in the brokers' logs.", True
        finally:
            proving.CURRENT_RUN.reset(token)
        text = policy.redact(text)
        if not is_error:
            text = policy.UNTRUSTED_NOTE + text
        text = state.budgets.end(usage, text)
        log.info(json.dumps({"run": run_id, "agent": profile.name, "broker": broker, "tool": name,
                             "args": _logged_args(broker, args), "error": is_error, "chars": len(text)}, default=str))
        return _rpc_result(rid, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return _rpc_error(rid, -32601, f"method {method!r} isn't supported")


BROKER_INSTRUCTIONS = {
    "signoz": "Read-only access to the home server's logs, traces and metrics in SigNoz. Start with `services` "
              "to see what's there, then narrow `logs` or `traces` by service, time window and a filter. For "
              "numbers, find a metric with `metric_names` and summarise it with `metrics`.",
    "docker": "Read-only access to the home server's containers on the main Docker daemon: list them, inspect "
              "one (environment variables are removed), and read its recent logs.",
    "proving": "Start throwaway trials of a service (proving stacks) at https://<name>.proving.acbc.house from a "
               "compose file, then check on them, read their logs and take them down. `up` returns the URL. "
               "Trials reach the internet but not the home network, and expire on their own. `link` asks a "
               "person to let a trial reach one port of a real service.",
}

# Which brokers this process serves (BROKERS, comma-separated; default all).
DEFAULT_BROKERS = "signoz,docker,proving"


class RunTable:
    """The one query the brokers make: a run's status and agent. Its own
    connection, as the claude_brokers role, which may read only those
    columns (create_brokers_role.sh)."""

    def __init__(self):
        import threading

        import psycopg

        self.psycopg = psycopg
        self.lock = threading.Lock()
        self.conn = None

    def lookup(self, run_id: str) -> tuple[str, str] | None:
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.conn is None or self.conn.closed:
                        self.conn = self.psycopg.connect("", autocommit=True)
                    row = self.conn.execute("SELECT status, profile FROM runs WHERE id = %s", (run_id,)).fetchone()
                    return (row[0], row[1]) if row else None
                except self.psycopg.OperationalError:
                    self.conn = None
                    if attempt == 2:
                        raise
        return None


def build_brokers(enabled: str = DEFAULT_BROKERS) -> dict[str, dict[str, Tool]]:
    makers = {"signoz": signoz.tools, "docker": docker_read.tools, "proving": proving.tools}
    names = [n.strip() for n in enabled.split(",") if n.strip()]
    if unknown := [n for n in names if n not in makers]:
        raise ValueError(f"BROKERS: no broker {', '.join(unknown)}")
    return {n: {t.name: t for t in makers[n](Tool, ToolError)} for n in names}


def _logged_args(broker: str, args: dict) -> dict:
    """Arguments as logged: a proving stack's files by path and size only."""
    if broker == "proving" and isinstance(args.get("files"), dict):
        return {**args, "files": {str(k): len(str(v)) for k, v in args["files"].items()}}
    return args


def create_app(state: State | None = None) -> FastAPI:
    holder: dict = {"state": state}

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        if holder["state"] is None:
            holder["state"] = State(
                cfg=config_mod.load(Path(os.environ.get("AGENTS_PATH", "/config/agents"))),
                secret=os.environ.get("BROKER_SECRET", ""),
                run_lookup=RunTable().lookup,
                brokers=build_brokers(os.environ.get("BROKERS", DEFAULT_BROKERS)),
                budgets=policy.Budgets(),
            )
            if "proving" in holder["state"].brokers:
                proving.start_reaper()
                holder["state"].proving_admin = proving.Admin(holder["state"].cfg)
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
        proxy = request.headers.get("x-broker-proxy", "")
        if not hmac.compare_digest(tokens.proxy_key(st.secret, claims.agent).encode(), proxy.encode(errors="replace")):
            log.warning("run %s (%s): call not from its agent's proxy", claims.run_id, claims.agent)
            return Response(status_code=403, content="not from this agent's egress proxy\n")
        profile = st.cfg.profiles.get(claims.agent)
        if profile is None or broker not in st.brokers or broker not in profile.brokers.names:
            log.warning("run %s (%s) refused broker %s", claims.run_id, claims.agent, broker)
            return Response(status_code=403, content=f"{claims.agent} may not use the {broker} broker\n")
        if claims.grants != profile.brokers.digest():
            log.error("run %s (%s): grants differ from agents/ here; restart the brokers", claims.run_id, claims.agent)
            return Response(status_code=403, content="the brokers' copy of agents/ differs from the dispatcher's\n")
        found = await run_in_threadpool(st.run_lookup, claims.run_id)
        if found is None or found[0] != "running" or found[1] != claims.agent:
            return Response(status_code=401, content="that run isn't running\n")
        body = await request.body()
        if len(body) > MAX_BODY:
            return Response(status_code=413)
        try:
            msg = json.loads(body)
        except ValueError:
            return Response(status_code=400, content="expected JSON-RPC\n")
        if not isinstance(msg, dict):
            return Response(status_code=400, content="one JSON-RPC message per request\n")
        reply = await run_in_threadpool(handle_rpc, st, broker, profile, claims.run_id, msg)
        if reply is None:
            return Response(status_code=202)
        return Response(content=json.dumps(reply), media_type="application/json")

    # ── proving stacks, for the dispatcher (the dashboard's Proving page) ──

    def admin(request: Request, name: str | None = None) -> proving.Admin:
        st: State = holder["state"]
        key = request.headers.get("x-dispatcher-key", "")
        if not st.secret or not hmac.compare_digest(tokens.dispatcher_key(st.secret).encode(), key.encode(errors="replace")):
            raise HTTPException(status_code=401)
        if st.proving_admin is None:
            raise HTTPException(status_code=404, detail="the proving broker isn't served here")
        if name is not None and not proving.spec.STACK_NAME.fullmatch(name):
            raise HTTPException(status_code=404, detail="no such stack")
        return st.proving_admin

    async def call(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except proving.ProvingError as err:
            raise HTTPException(status_code=409, detail=str(err)) from None

    async def who(request: Request) -> tuple[str, dict]:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        by = body.get("by")
        return (f"{by.strip()[:80]} (dashboard)" if isinstance(by, str) and by.strip() else "dashboard"), body

    @app.get("/proving")
    async def proving_overview(request: Request) -> dict:
        return await call(admin(request).overview)

    @app.get("/proving/stacks/{name}")
    async def proving_stack(name: str, request: Request) -> dict:
        return await call(admin(request, name).stack, name)

    @app.get("/proving/stacks/{name}/logs")
    async def proving_logs(name: str, request: Request, service: str = "", lines: int = 200) -> dict:
        a = admin(request, name)
        if not proving.spec._SERVICE.fullmatch(service):
            raise HTTPException(status_code=422, detail="service: the compose service's name")
        text = await call(a.logs, name, service, max(1, min(lines, proving.MAX_LOG_LINES)))
        return {"text": policy.redact(text)}

    @app.get("/proving/stacks/{name}/files")
    async def proving_files(name: str, request: Request, snapshot: int | None = None) -> dict:
        return await call(admin(request, name).files, name, snapshot)

    @app.get("/proving/links")
    async def proving_links(request: Request, runs: str = "") -> dict:
        """The links some runs asked for, as permission requests."""
        a = admin(request)
        ids = [r for r in runs.split(",") if r]
        if not ids or len(ids) > 50 or not all(re.fullmatch(r"[0-9a-f]{12}", r) for r in ids):
            raise HTTPException(status_code=422, detail="runs: up to 50 run ids, comma-separated")
        return {"links": await call(a.run_links, ids)}

    @app.post("/proving/links/{link_id}/answer")
    async def proving_link_answer(link_id: int, request: Request) -> dict:
        """A person allows a link or keeps it blocked. Only the dispatcher's
        key opens this, like every /proving route: no agent's token does."""
        a = admin(request)
        by, body = await who(request)
        if body.get("answer") not in ("allow", "block"):
            raise HTTPException(status_code=422, detail="answer must be allow or block")
        return {"ok": True, "detail": await call(a.answer_link, link_id, body["answer"] == "allow", by)}

    @app.post("/proving/stacks/{name}/restart")
    async def proving_restart(name: str, request: Request) -> dict:
        a = admin(request, name)
        by, _ = await who(request)
        return {"detail": await call(a.restart, name, by)}

    @app.post("/proving/stacks/{name}/down")
    async def proving_down(name: str, request: Request) -> dict:
        a = admin(request, name)
        by, _ = await who(request)
        return {"detail": await call(a.down, name, by)}

    @app.post("/proving/stacks/{name}/delete")
    async def proving_delete(name: str, request: Request) -> dict:
        a = admin(request, name)
        return {"detail": await call(a.delete, name)}

    @app.post("/proving/stacks/{name}/extend")
    async def proving_extend(name: str, request: Request) -> dict:
        a = admin(request, name)
        by, _ = await who(request)
        return {"expires": await call(a.extend, name, by)}

    @app.post("/proving/stacks/{name}/run-again")
    async def proving_run_again(name: str, request: Request) -> dict:
        a = admin(request, name)
        by, body = await who(request)
        snap = body.get("snapshot")
        snap = snap if isinstance(snap, int) and not isinstance(snap, bool) else None
        return {"detail": await call(a.run_again, name, by, snap)}

    return app


logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
app = create_app()
