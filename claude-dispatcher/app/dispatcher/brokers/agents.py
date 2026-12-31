"""The agents broker: list the agents this one may start, and start a run
of one with a request, once a person allows that call.

So an ops investigation can hand a fix to the assistant: ops calls
``start_agent`` with the assistant and a request, the run page (and the
Discord bot) shows the whole request on an approval card, and only once a
person allows it does the broker ask the dispatcher to start the run, as
that person, within the usual limits. The new run's request starts with a
line saying which agent and run asked for it, and who allowed it.

The request is a way to pass what the asking agent read to an agent that
may be able to send things out (the assistant has web access): ops reads
private logs without asking. That's why every call is an action and the
person sees all of it (actions.ARGS_SHOWN_MAX keeps it short enough to
read whole), and why the grant names the agents it may start. The request
is redacted the same way the card shows it, so what runs is what was read.

The broker reaches the dispatcher's ``/brokers/runs`` over
``claude-brokers-dispatcher``, a network only the two share, with a key
derived from BROKER_SECRET (tokens.brokers_key). The dispatcher checks the
grant again before starting anything.
"""

from __future__ import annotations

import os
import re

import httpx

from ..config import MODEL_NAME, Profile
from . import actions, policy

TIMEOUT = 20
AGENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# Under actions.ARGS_SHOWN_MAX with the other arguments: a person reads all of it.
MAX_REQUEST = 900


class DispatcherError(Exception):
    pass


class Dispatcher:
    def __init__(self, url: str, secret: str, transport: httpx.BaseTransport | None = None):
        self.url, self.secret, self.transport = url.rstrip("/"), secret, transport

    def start(self, body: dict) -> dict:
        return self.post("/brokers/runs", body)

    def post(self, path: str, body: dict) -> dict:
        from .tokens import brokers_key

        if not self.secret:
            raise DispatcherError("BROKER_SECRET isn't set")
        try:
            with httpx.Client(transport=self.transport, timeout=TIMEOUT) as c:
                resp = c.post(f"{self.url}{path}", json=body,
                              headers={"x-brokers-key": brokers_key(self.secret)})
        except httpx.HTTPError as err:
            raise DispatcherError(f"couldn't reach the dispatcher: {type(err).__name__}") from err
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = None
            raise DispatcherError(f"the dispatcher refused: {detail or resp.status_code}")
        return resp.json()


def dispatcher() -> Dispatcher:
    return Dispatcher(os.environ.get("DISPATCHER_URL", "http://claude-dispatcher:8080"),
                      os.environ.get("BROKER_SECRET", ""))


# The agents there are now, by name: the brokers' server sets it to read its
# current Config (agents/ can be reloaded), for `agents` to describe them.
PROFILES = None


def public_url() -> str:
    return os.environ.get("DASHBOARD_PUBLIC_URL", "https://acbc.house").rstrip("/")


def tools(Tool, ToolError, connect=dispatcher, profiles=None) -> list:  # the server's classes, passed in
    """``profiles``: the agents there are, for their descriptions (the
    server passes a function returning its current Config's)."""

    def grant(profile: Profile):
        g = profile.brokers.agents
        if g is None:
            raise ToolError(f"{profile.name} may not use the agents broker")
        return g

    def agents(profile: Profile, args: dict) -> str:
        g = grant(profile)
        source = profiles or PROFILES
        known = source() if source else {}
        rows = []
        for name in g.agents:
            p = known.get(name)
            models = ", ".join(dict.fromkeys([*([p.model] if p and p.model else []), *(p.models if p else ())]))
            rows.append("\t".join([name, (p.description if p else "") or "-", models or "its default",
                                   "yes" if p and p.sessions else "no"]))
        return "agent\twhat it does\tmodels\treplies continue it\n" + "\n".join(rows)

    def start_agent(profile: Profile, args: dict) -> str:
        g = grant(profile)
        target = args.get("agent")
        if not isinstance(target, str) or target not in g.agents:
            raise ToolError(f"agent: one of {', '.join(g.agents)}")
        request = args.get("request")
        if not isinstance(request, str) or not request.strip():
            raise ToolError("request: what the agent should do, in your own words")
        if len(request) > MAX_REQUEST:
            raise ToolError(f"request: at most {MAX_REQUEST} characters, so a person can read all of it")
        model = args.get("model")
        if model is not None and (not isinstance(model, str) or not MODEL_NAME.fullmatch(model)):
            raise ToolError("model: one of the agent's models, or leave it out")
        try:
            by, run_id = actions.approved()
        except RuntimeError as err:
            raise ToolError(str(err)) from err
        body = {"agent": target, "request": policy.redact(request.strip()), "allowed_by": by,
                "by_agent": profile.name, "by_run": run_id or "unknown"}
        if model:
            body["model"] = model
        try:
            started = connect().start(body)
        except DispatcherError as err:
            raise ToolError(str(err)) from err
        run = started.get("id")
        return (f"Started a run of {target} as {by} (run {run}): {public_url()}/agents/runs/{run}. It works on its "
                "own and answers on that page; you won't see its answer here, so say in your reply that you "
                "handed this on and where to follow it.")

    return [
        Tool("agents", "The agents you may start with start_agent: what each does, the models it can use, and "
             "whether replies continue its conversation.", {"type": "object", "properties": {},
                                                             "additionalProperties": False}, agents),
        Tool("start_agent", f"Start a run of another agent (`agents` lists them) with a request, as the person "
             f"who allows it: they read the whole request on the approval card first. Write it for that agent, "
             f"which sees none of this conversation: what to do, and what you found that it needs. At most "
             f"{MAX_REQUEST} characters; no secrets or private data it doesn't need. It answers on its own page, "
             "not here.",
             {"type": "object", "properties": {"agent": {"type": "string"}, "request": {"type": "string"},
                                               "model": {"type": "string"}},
              "required": ["agent", "request"], "additionalProperties": False}, start_agent,
             lambda a: f"Start a run of the {a.get('agent')} agent, as you, with the request below. Read all of "
                       f"it: everything it says reaches {a.get('agent')}"),
    ]
