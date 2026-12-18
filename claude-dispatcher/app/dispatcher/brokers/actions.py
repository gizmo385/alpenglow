"""Broker calls that wait for a person's yes ("actions").

A grant's ``approve`` (agents/README.md, Brokers) names tools that never run
on an agent's say-so alone: every call becomes an action that a person allows
or keeps blocked from the run page or the Discord bot, through the same
permission card as sites and links (``dispatcher/permissions.py``, kind
``action``). Write tools (restart a container, change a monitor, create a
Keycloak client) are always actions, whatever the
grant says.

How one goes::

    agent calls mcp__uptime__pause_monitor {id: 4}
      -> the broker records the action (state waiting) and holds the call
         for up to WAIT_SECONDS, which is under the egress proxy's relay
         timeout (egress-proxy.js BROKER_TIMEOUT_MS)
      -> a person taps Allow: the call runs and its result goes back to the
         agent as if nothing had happened, or Keep blocked: the agent is
         told a person declined
      -> nobody answers in time: the agent is told it's waiting and to stop
         there. The action stays on the page. Allowing it later runs it
         then, and the dispatcher continues the conversation with the
         result (``Kind.continue_reply``).

Only the dispatcher's key answers (``/actions/{id}/answer`` in server.py), and
agents never hold it. A call's arguments are kept in this process's memory
only, never in the database, since they can hold secrets (a password to set):
the database has them redacted, for the card. So an action asked for before
the brokers restarted can no longer run; allowing it says to ask again.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from . import policy

log = logging.getLogger("brokers.actions")

KIND = "action"
# How long a call waits for an answer before the agent is told to stop and
# wait. Under the egress proxy's 90 s relay timeout, with room to run the
# call once it's allowed.
WAIT_SECONDS = 75
# A waiting action can be answered for this long; after that it's refused.
KEEP_HOURS = 24
# The longest a call's arguments may be, as a person sees them. A longer
# call is refused rather than shown cut short: a person must see all of what
# they allow, and the Discord card (agents_bot/render.py) holds about this.
ARGS_SHOWN_MAX = 1000
# Calls a run may have waiting for a person at once. Many cards at once
# invite allowing them by habit.
MAX_WAITING = 3
OUTCOME_MAX = 500

WAITING_TEXT = (
    "This action needs a person's approval, and nobody has answered yet. It is still waiting on the "
    "conversation's page as action #{id}. Don't call it again and don't try another way around it: stop here "
    "and say what you asked to do and why. If a person allows it later, it runs then and the conversation "
    "continues with its result."
)
TOO_LONG_TEXT = (
    "This call's arguments are too long to show a person in full ({n} characters, at most {max}), so it wasn't "
    "asked for. Make it smaller: fewer or shorter arguments, or several smaller calls."
)
TOO_MANY_TEXT = (
    "{n} actions from this run are already waiting for a person, so this one wasn't asked for. Stop here and "
    "say what you're waiting on."
)
DECLINED_TEXT = "A person ({by}) declined this action (#{id}). Don't try it again or another way around it."


# While an allowed action runs: who allowed it (as the card recorded them)
# and the run that asked. A tool that acts for a person reads them: the
# updates broker names both in the dashboard's audit log, and start_agent
# starts its run as that person. Unset outside an allowed action.
APPROVED_BY: contextvars.ContextVar[str | None] = contextvars.ContextVar("approved_by", default=None)
ASKING_RUN: contextvars.ContextVar[str | None] = contextvars.ContextVar("asking_run", default=None)


def approved() -> tuple[str, str | None]:
    """(who allowed the action running now, the run that asked it). Raises
    if nothing allowed it: a tool that acts for a person must be an action."""
    by = APPROVED_BY.get()
    if not by:
        raise RuntimeError("this tool only runs as an action a person allowed")
    return by, ASKING_RUN.get()


def _as_allowed(by: str, run_id: str | None, fn: Callable[[], tuple[str, bool]]) -> tuple[str, bool]:
    tokens = APPROVED_BY.set(by or "someone"), ASKING_RUN.set(run_id)
    try:
        return fn()
    finally:
        APPROVED_BY.reset(tokens[0])
        ASKING_RUN.reset(tokens[1])


def shown_args(args: dict) -> str:
    """The arguments as a person sees them: JSON, credentials redacted."""
    return policy.redact(json.dumps(args, indent=1, sort_keys=True, default=str))


def subject(action_id: int, broker: str, tool: str) -> str:
    return f"#{action_id} {broker}.{tool}"


def parse_subject(text: str) -> int | None:
    """The action's id from its subject ("#12 uptime.pause_monitor"), or None."""
    head = text.strip().split(" ", 1)[0]
    if head.startswith("#") and head[1:].isdigit():
        return int(head[1:])
    return None


def view(row: dict, live_until: str | None = None) -> dict:
    """An action's row in the shape every permission request has
    (permissions.py), with the action's own details under ``detail``."""
    return {
        "kind": KIND,
        "subject": subject(row["id"], row["broker"], row["tool"]),
        "state": row["state"],
        "since": row["requested_at"],
        "until": live_until,
        "by": row.get("answered_by"),
        "id": row["id"],
        "detail": {
            "broker": row["broker"], "tool": row["tool"], "summary": row.get("summary") or "",
            "args": row.get("args") or "", "agent": row["agent"], "run_id": row.get("run_id"),
            "answered_at": row.get("answered_at"), "outcome": row.get("outcome") or "",
            # Its result goes back to an agent that may be able to send things
            # out: the card says so.
            "sensitive": bool(row.get("sensitive")),
        },
    }


# ── where actions are kept ──────────────────────────────────────────────────


class ActionLog:
    """The ``broker_actions`` table (store.py creates it and grants the
    brokers' role on it). An answer decides whether something changes on the
    server, so a failed read or write is an error, never a guess."""

    _COLS = ("id, run_id, agent, broker, tool, args, summary, sensitive, state, requested_at, answered_by, "
             "answered_at, outcome")

    def __init__(self, dsn: str = ""):
        self.dsn = dsn
        self.lock = threading.Lock()
        self.conn = None

    def _run(self, sql: str, params: tuple = (), fetch: str | None = None):
        import psycopg
        from psycopg.rows import dict_row

        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.conn is None or self.conn.closed:
                        self.conn = psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)
                    cur = self.conn.execute(sql, params)
                    if fetch == "one":
                        row = cur.fetchone()
                        return _row(row) if row else None
                    if fetch == "all":
                        return [_row(r) for r in cur.fetchall()]
                    return None
                except psycopg.OperationalError:
                    self.conn = None
                    if attempt == 2:
                        raise

    def add(self, run_id: str, agent: str, broker: str, tool: str, args: str, summary: str, sensitive: bool) -> dict:
        return self._run(
            f"INSERT INTO broker_actions (run_id, agent, broker, tool, args, summary, sensitive, state, requested_at) "
            f"VALUES (%s, %s, %s, %s, %s, %s, %s, 'waiting', now()) RETURNING {self._COLS}",
            (run_id, agent, broker, tool, args, summary[:500], sensitive), fetch="one")

    def get(self, action_id: int) -> dict | None:
        return self._run(f"SELECT {self._COLS} FROM broker_actions WHERE id = %s", (action_id,), fetch="one")

    def of_runs(self, run_ids: list[str]) -> list[dict]:
        return self._run(f"SELECT {self._COLS} FROM broker_actions WHERE run_id = ANY(%s::text[]) "
                         "ORDER BY requested_at, id", (list(run_ids),), fetch="all")

    def answer(self, action_id: int, state: str, who: str) -> dict | None:
        """``allowed``, ``blocked`` or ``refused``, only while it's waiting."""
        return self._run(f"UPDATE broker_actions SET state = %s, answered_by = %s, answered_at = now() "
                         f"WHERE id = %s AND state = 'waiting' RETURNING {self._COLS}",
                         (state, who, action_id), fetch="one")

    def outcome(self, action_id: int, text: str) -> None:
        self._run("UPDATE broker_actions SET outcome = %s WHERE id = %s", (text[:OUTCOME_MAX], action_id))


class MemoryActionLog:
    """ActionLog's interface over a list, for tests and for a brokers
    process run without a database."""

    def __init__(self):
        self.rows: list[dict] = []
        self.lock = threading.Lock()

    def add(self, run_id, agent, broker, tool, args, summary, sensitive) -> dict:
        with self.lock:
            row = {"id": len(self.rows) + 1, "run_id": run_id, "agent": agent, "broker": broker, "tool": tool,
                   "args": args, "summary": summary[:500], "sensitive": sensitive, "state": "waiting",
                   "requested_at": _now().isoformat(), "answered_by": None, "answered_at": None, "outcome": None}
            self.rows.append(row)
            return dict(row)

    def get(self, action_id: int) -> dict | None:
        with self.lock:
            return next((dict(r) for r in self.rows if r["id"] == action_id), None)

    def of_runs(self, run_ids: list[str]) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.rows if r["run_id"] in run_ids]

    def answer(self, action_id: int, state: str, who: str) -> dict | None:
        with self.lock:
            for r in self.rows:
                if r["id"] == action_id and r["state"] == "waiting":
                    r.update(state=state, answered_by=who, answered_at=_now().isoformat())
                    return dict(r)
        return None

    def outcome(self, action_id: int, text: str) -> None:
        with self.lock:
            for r in self.rows:
                if r["id"] == action_id:
                    r["outcome"] = text[:OUTCOME_MAX]


# ── waiting and answering ───────────────────────────────────────────────────


class ActionError(Exception):
    """An answer that can't be applied (gone, already answered, expired)."""


@dataclass
class _Live:
    """A call that's holding for its answer right now."""

    until: dt.datetime
    event: threading.Event = field(default_factory=threading.Event)
    allow: bool = False
    by: str = ""


# (agent, broker, tool, args) -> (text, is_error): runs a call as the broker
# would for that agent. server.py passes it in.
Execute = Callable[[str, str, str, dict], tuple[str, bool]]


class Actions:
    def __init__(self, log_: ActionLog | MemoryActionLog, wait_seconds: float = WAIT_SECONDS):
        self.log = log_
        self.wait_seconds = wait_seconds
        self.lock = threading.Lock()
        self.live: dict[int, _Live] = {}
        # The real arguments of actions still waiting, by id. Memory only.
        self.pending: dict[int, tuple[str, str, str, dict, str]] = {}

    def ask(self, run_id: str, agent: str, broker: str, tool: str, args: dict, summary: str, sensitive: bool,
            execute: Callable[[], tuple[str, bool]]) -> tuple[str, bool]:
        """Record the call, hold it for an answer, and run it if allowed.
        Returns what the agent is told, and whether that's an error."""
        shown = shown_args(args)
        if len(shown) > ARGS_SHOWN_MAX:
            return TOO_LONG_TEXT.format(n=len(shown), max=ARGS_SHOWN_MAX), True
        with self.lock:
            waiting = sum(1 for p in self.pending.values() if p[4] == run_id)
        if waiting >= MAX_WAITING:
            return TOO_MANY_TEXT.format(n=waiting), True
        row = self.log.add(run_id, agent, broker, tool, shown, summary, sensitive)
        action_id = row["id"]
        live = _Live(until=_now() + dt.timedelta(seconds=self.wait_seconds))
        with self.lock:
            self.live[action_id] = live
            self.pending[action_id] = (agent, broker, tool, args, run_id)
        log.info(json.dumps({"action": action_id, "run": run_id, "agent": agent, "broker": broker, "tool": tool,
                             "state": "waiting"}))
        live.event.wait(self.wait_seconds)
        with self.lock:
            self.live.pop(action_id, None)
            answered = live.event.is_set()
            if answered:
                self.pending.pop(action_id, None)
        if not answered:
            return WAITING_TEXT.format(id=action_id), True
        if not live.allow:
            return DECLINED_TEXT.format(by=live.by or "someone", id=action_id), True
        text, is_error = _as_allowed(live.by, run_id, execute)
        self._record(action_id, text, is_error)
        return text, is_error

    def answer(self, action_id: int, allow: bool, who: str, execute: Execute) -> tuple[str, str | None]:
        """A person's answer. Returns (what to tell them, the result for the
        conversation if it ran here rather than in a holding call)."""
        row = self.log.get(action_id)
        if row is None:
            raise ActionError("there's no such action")
        if row["state"] != "waiting":
            raise ActionError(f"that action was already {row['state']}"
                              + (f" by {row['answered_by']}" if row.get("answered_by") else ""))
        if _age_hours(row["requested_at"]) > KEEP_HOURS:
            self.log.answer(action_id, "refused", "nobody, in time")
            with self.lock:
                self.pending.pop(action_id, None)
            raise ActionError(f"that action waited more than {KEEP_HOURS} hours; ask the agent again")
        if self.log.answer(action_id, "allowed" if allow else "blocked", who) is None:
            raise ActionError("someone else answered it first")
        log.info(json.dumps({"action": action_id, "by": who, "state": "allowed" if allow else "blocked"}))
        with self.lock:
            live = self.live.get(action_id)
            if live is not None:
                # The call is holding: it picks the answer up and runs (or not)
                # inside the agent's own run.
                live.allow, live.by = allow, who
                live.event.set()
                return ("Allowed: it runs now, in the agent's run." if allow else "Kept blocked."), None
            pending = self.pending.pop(action_id, None)
        if not allow:
            return "Kept blocked.", None
        if pending is None:
            self.log.outcome(action_id, "couldn't run: the brokers restarted since it was asked")
            raise ActionError("the brokers restarted since it was asked, and its arguments went with them; "
                              "ask the agent again")
        agent, broker, tool, args, run_id = pending
        text, is_error = _as_allowed(who, run_id, lambda: execute(agent, broker, tool, args))
        self._record(action_id, text, is_error)
        return ("Allowed, and it ran." if not is_error else "Allowed, but it failed: " + text[:200]), text

    def live_until(self, action_id: int) -> str | None:
        with self.lock:
            live = self.live.get(action_id)
        return live.until.isoformat() if live else None

    def of_runs(self, run_ids: list[str]) -> list[dict]:
        out = []
        for row in self.log.of_runs(run_ids):
            if row["state"] == "waiting" and _age_hours(row["requested_at"]) > KEEP_HOURS:
                row = self.log.answer(row["id"], "refused", "nobody, in time") or row
            out.append(view(row, self.live_until(row["id"]) if row["state"] == "waiting" else None))
        return out

    def _record(self, action_id: int, text: str, is_error: bool) -> None:
        # Only whether it worked, never what it returned or why it failed:
        # either can be private (an error can name a host or a user). The
        # conversation has the text.
        try:
            self.log.outcome(action_id, "failed" if is_error else "ran")
        except Exception:
            log.exception("couldn't record what action %s did", action_id)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _age_hours(when) -> float:
    t = when if isinstance(when, dt.datetime) else dt.datetime.fromisoformat(str(when))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.UTC)
    return (_now() - t).total_seconds() / 3600


def _row(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, dt.datetime) else v) for k, v in row.items()}
