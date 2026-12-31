"""The run table: every job the dispatcher accepts, in Postgres.

It's the record of what ran, who asked, and how it went, and it's what the
limits are counted from, so they survive a restart. The dashboard reads it
through ``GET /runs``. It lives in its own database on the shared Postgres
(``postgres/create_service_db.sh claude_dispatcher``), so the nightly
``pg_dumpall`` backs it up with everything else.

A run goes queued → running → done or failed. A run that was still queued or
running when the dispatcher stopped is marked failed on the next start: its
container died with the dispatcher's connection to it, and nothing will
finish it.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
from dataclasses import asdict, dataclass

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .gateway import GatewayUsage

log = logging.getLogger("dispatcher.store")

RESULT_MAX_CHARS = 20_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    seq          BIGSERIAL UNIQUE,
    id           TEXT PRIMARY KEY,
    profile      TEXT NOT NULL,
    trigger      TEXT NOT NULL,
    task_id      BIGINT,
    title        TEXT NOT NULL DEFAULT '',
    requested_by TEXT,
    status       TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_at   TIMESTAMPTZ NOT NULL,
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    turns        INTEGER,
    cost_usd     DOUBLE PRECISION,
    verdict      TEXT,
    result       TEXT
);
CREATE INDEX IF NOT EXISTS runs_created ON runs (created_at);
-- One active run per card: a second webhook for a busy card can't insert.
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active_per_task
    ON runs (task_id) WHERE status IN ('queued', 'running');
-- What each run did, from Claude Code's stream-json output (steps.py).
CREATE TABLE IF NOT EXISTS run_steps (
    run_id  TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
    seq     INTEGER NOT NULL,
    at_ms   INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    tool    TEXT,
    text    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, seq)
);
-- The repo snapshot a run read, as owner/name@commit (repos.py).
ALTER TABLE runs ADD COLUMN IF NOT EXISTS repo TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS total_tokens BIGINT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS cost_basis TEXT;
-- A gateway run stays pending while cost_due_at is set, even with a partial total.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS gateway_url TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS cost_due_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS runs_cost_due ON runs (gateway_url, cost_due_at)
    WHERE cost_due_at IS NOT NULL;
-- Sessions: runs of an agent with `sessions: true` that continue one
-- conversation. The workspace and transcript between runs are a file in
-- SESSIONS_PATH; this keeps what's needed to resume.
CREATE TABLE IF NOT EXISTS sessions (
    id             TEXT PRIMARY KEY,
    profile        TEXT NOT NULL,
    requested_by   TEXT,
    created_at     TIMESTAMPTZ NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL,
    claude_session TEXT,
    state_bytes    BIGINT
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS session_id TEXT REFERENCES sessions (id) ON DELETE SET NULL;
-- The full request (title is its first line) and, for sessions, the change
-- to the repo copy so far as a diff.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS request TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS changes TEXT;
-- One active run per session: a reply can't start while the last one runs.
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active_per_session
    ON runs (session_id) WHERE status IN ('queued', 'running');
-- Sites the agent's egress proxy refused during a run, {host: count}.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS blocked JSONB;
-- The pull request opened from a session's changes (github_app.py).
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS pr_number INTEGER;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS pr_url TEXT;
-- How many pull requests came before the current one (merged or closed), for
-- the next one's branch name; and whether the next run should tag the repo
-- copy as what the pull request was made from.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS pr_round INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS pr_mark BOOLEAN NOT NULL DEFAULT FALSE;
-- The model a person picked for a run, and for a conversation's next turns
-- (NULL: the agent's own).
ALTER TABLE runs ADD COLUMN IF NOT EXISTS model TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS model TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'anthropic';
-- Sites someone approved on a run's page, for that conversation only.
CREATE TABLE IF NOT EXISTS session_sites (
    session_id  TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    host        TEXT NOT NULL,
    approved_by TEXT,
    approved_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (session_id, host)
);
-- Sites someone kept blocked for a conversation: refused without asking.
CREATE TABLE IF NOT EXISTS session_blocked_sites (
    session_id TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    host       TEXT NOT NULL,
    blocked_by TEXT,
    blocked_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (session_id, host)
);
-- Sites the proxy held for a person during a run, and what became of them
-- (holds.py).
ALTER TABLE runs ADD COLUMN IF NOT EXISTS holds JSONB;
-- A session run's change since the repo copy was last applied to the
-- server's checkout (NULL: never applied, or not since the copy was refreshed).
ALTER TABLE runs ADD COLUMN IF NOT EXISTS unapplied TEXT;
-- The last time a session's diff was applied to the server's checkout (the
-- dashboard's Apply to server), and whether the next run should tag the repo
-- copy as what was applied.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS apply_mark BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS applied_sha TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS applied_commit TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS applied_by TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS applied_at TIMESTAMPTZ;
-- What a session run alone changed in the repo copy ('' for nothing; NULL:
-- not known, as for runs from before this was recorded until history.py
-- works it out), and its change since the last pull request was made.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS turn_changes TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS since_pr TEXT;
-- What became of a session's changes between its turns: a pull request
-- opened, updated, merged or closed, or a commit to the server's checkout,
-- after the run named. ``number`` and ``url`` are the pull request's,
-- ``commit`` the server's.
CREATE TABLE IF NOT EXISTS session_events (
    id         BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    after_run  TEXT,
    number     INTEGER,
    url        TEXT,
    commit_sha TEXT,
    by_whom    TEXT,
    at         TIMESTAMPTZ NOT NULL,
    backfilled BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS session_events_session ON session_events (session_id, at);
-- Whether history.py has worked out the per-turn diffs and events of a
-- session from before they were recorded (new sessions don't need it).
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS history_done BOOLEAN NOT NULL DEFAULT FALSE;
-- Someone asked for a newer repo copy (the run page's Update): the next run
-- swaps it in, keeping the conversation's changes, and clears the mark.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS refresh_mark BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS refresh_by TEXT;
-- Where the session's repo copy came from (repos.Snapshot.source_info):
-- {"source": "github" | "server", "head", "base", "state", "edits"}.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS repo_source JSONB;
-- Proving stacks (brokers/proving_log.py), written by the brokers: the files
-- of every up, so a stack's code outlives the stack; what was done to each
-- stack and by whom; and expiries someone moved later (+7 days).
CREATE TABLE IF NOT EXISTS proving_snapshots (
    id      BIGSERIAL PRIMARY KEY,
    stack   TEXT NOT NULL,
    owner   TEXT NOT NULL,
    run_id  TEXT,
    at      TIMESTAMPTZ NOT NULL,
    files   JSONB NOT NULL,
    bytes   BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS proving_snapshots_stack ON proving_snapshots (stack, at);
CREATE TABLE IF NOT EXISTS proving_events (
    id      BIGSERIAL PRIMARY KEY,
    stack   TEXT NOT NULL,
    at      TIMESTAMPTZ NOT NULL,
    who     TEXT NOT NULL,
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT '',
    run_id  TEXT
);
CREATE INDEX IF NOT EXISTS proving_events_stack ON proving_events (stack, at);
CREATE TABLE IF NOT EXISTS proving_expiry (
    stack   TEXT PRIMARY KEY,
    expires TIMESTAMPTZ NOT NULL,
    set_by  TEXT,
    set_at  TIMESTAMPTZ NOT NULL
);
-- Links from a proving stack to a real service's port (proving/links.py):
-- what was asked for, by which run, and what a person answered. A stack's
-- rows go when the stack does.
CREATE TABLE IF NOT EXISTS proving_links (
    id           BIGSERIAL PRIMARY KEY,
    stack        TEXT NOT NULL,
    target       TEXT NOT NULL,
    port         INTEGER NOT NULL,
    state        TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    run_id       TEXT,
    reason       TEXT NOT NULL DEFAULT '',
    info         JSONB,
    requested_at TIMESTAMPTZ NOT NULL,
    answered_by  TEXT,
    answered_at  TIMESTAMPTZ,
    UNIQUE (stack, target, port)
);
CREATE INDEX IF NOT EXISTS proving_links_run ON proving_links (run_id);
-- A proving stack's services' memory and CPUs, set on the dashboard's
-- Settings tab: applied to the running container and kept for later ups,
-- until the stack is taken down.
CREATE TABLE IF NOT EXISTS proving_limits (
    stack   TEXT NOT NULL,
    service TEXT NOT NULL,
    memory  BIGINT,
    cpus    DOUBLE PRECISION,
    set_by  TEXT,
    set_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (stack, service)
);
-- Broker calls that wait for a person's yes (brokers/actions.py): what was
-- asked, by which run, and what a person answered. ``args`` is what the card
-- shows, credentials redacted; the real arguments never leave the brokers'
-- memory.
CREATE TABLE IF NOT EXISTS broker_actions (
    id           BIGSERIAL PRIMARY KEY,
    run_id       TEXT,
    agent        TEXT NOT NULL,
    broker       TEXT NOT NULL,
    tool         TEXT NOT NULL,
    args         TEXT NOT NULL DEFAULT '',
    summary      TEXT NOT NULL DEFAULT '',
    sensitive    BOOLEAN NOT NULL DEFAULT FALSE,
    state        TEXT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL,
    answered_by  TEXT,
    answered_at  TIMESTAMPTZ,
    outcome      TEXT
);
CREATE INDEX IF NOT EXISTS broker_actions_run ON broker_actions (run_id);
-- The brokers' role may keep these, and nothing more of this database
-- (create_brokers_role.sh makes the role; it may not exist yet).
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'claude_brokers') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE
            ON proving_snapshots, proving_events, proving_expiry, proving_links, proving_limits
            TO claude_brokers;
        GRANT USAGE ON SEQUENCE proving_snapshots_id_seq, proving_events_id_seq, proving_links_id_seq
            TO claude_brokers;
        GRANT SELECT, INSERT, UPDATE ON broker_actions TO claude_brokers;
        GRANT USAGE ON SEQUENCE broker_actions_id_seq TO claude_brokers;
    END IF;
END
$$;
"""

# More than this and the timeline says the rest is in SigNoz.
MAX_STEPS = 400

COLUMNS = (
    "id", "profile", "trigger", "task_id", "title", "requested_by", "status", "created_at",
    "started_at", "finished_at", "turns", "cost_usd", "verdict", "result", "repo", "session_id", "request",
    "changes", "blocked", "holds", "model", "unapplied", "turn_changes", "since_pr", "cost_basis", "total_tokens",
)
CHANGES_MAX_CHARS = 1_000_000


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def _iso(v):
    return v.isoformat() if isinstance(v, dt.datetime) else v


@dataclass(frozen=True)
class Run:
    id: str
    profile: str
    trigger: str
    task_id: int | None
    title: str
    requested_by: str | None
    status: str
    created_at: dt.datetime
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    turns: int | None = None
    cost_usd: float | None = None
    verdict: str | None = None
    result: str | None = None
    repo: str | None = None
    session_id: str | None = None
    request: str | None = None
    changes: str | None = None
    blocked: dict[str, int] | None = None
    holds: list[dict] | None = None
    model: str | None = None
    unapplied: str | None = None
    turn_changes: str | None = None
    since_pr: str | None = None
    cost_basis: str | None = None
    total_tokens: int | None = None

    def to_json(self, with_result: bool = True) -> dict:
        d = {k: _iso(v) for k, v in asdict(self).items()}
        if not with_result:
            for k in ("result", "request", "changes", "unapplied", "turn_changes", "since_pr"):
                d.pop(k)
        return d


@dataclass(frozen=True)
class Session:
    id: str
    profile: str
    requested_by: str | None
    created_at: dt.datetime
    updated_at: dt.datetime
    claude_session: str | None = None
    state_bytes: int | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    pr_round: int = 0
    pr_mark: bool = False
    model: str | None = None
    apply_mark: bool = False
    applied_sha: str | None = None
    applied_commit: str | None = None
    applied_by: str | None = None
    applied_at: dt.datetime | None = None
    history_done: bool = True
    provider: str = "anthropic"
    refresh_mark: bool = False
    refresh_by: str | None = None
    repo_source: dict | None = None

    def to_json(self) -> dict:
        d = {k: _iso(v) for k, v in asdict(self).items()}
        d.pop("history_done")
        return d


@dataclass(frozen=True)
class SessionEvent:
    """Something that happened to a session's changes after one of its runs
    (``after_run``): pr-opened, pr-updated, pr-merged, pr-closed, applied, or
    repo-updated (its repo copy was swapped for a newer one, ``commit``)."""

    kind: str
    after_run: str | None
    at: dt.datetime
    number: int | None = None
    url: str | None = None
    commit: str | None = None
    by: str | None = None
    backfilled: bool = False

    def to_json(self) -> dict:
        return {k: _iso(v) for k, v in asdict(self).items()}


EVENT_KINDS = ("pr-opened", "pr-updated", "pr-merged", "pr-closed", "applied", "repo-updated")


def _run(row: dict) -> Run:
    return Run(**{k: row[k] for k in COLUMNS})


@dataclass(frozen=True)
class CostCheck:
    id: str
    started_at: dt.datetime
    finished_at: dt.datetime | None
    cost_usd: float | None
    scanned_at: dt.datetime


# Restart the post-run window even if a provisional lookup is in flight.
_FIRST_COST_CHECK = "cost_due_at = CASE WHEN cost_due_at IS NOT NULL THEN now() + interval '20 seconds' END, "


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn
        # One connection shared by the event loop and the job threads, so
        # every use takes the lock. Postgres restarts are survived by
        # reconnecting once on a broken connection.
        self.lock = threading.Lock()
        self.conn = self._connect()
        with self.lock:
            self.conn.execute(SCHEMA)

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)

    def _execute(self, sql: str, args: tuple = ()) -> psycopg.Cursor:
        with self.lock:
            try:
                return self.conn.execute(sql, args)
            except psycopg.OperationalError:
                if not self.conn.closed:
                    raise
                log.warning("lost the Postgres connection; reconnecting")
                self.conn = self._connect()
                return self.conn.execute(sql, args)

    # ── lifecycle ─────────────────────────────────────────────────────────

    def fail_unfinished(self) -> int:
        """Mark runs left queued or running by a previous process as failed."""
        return self._execute(
            "UPDATE runs SET status = 'failed', finished_at = %s, "
            f"{_FIRST_COST_CHECK}"
            "result = 'The dispatcher restarted before this run finished.' "
            "WHERE status IN ('queued', 'running')",
            (now(),),
        ).rowcount

    def try_create(self, run: Run) -> bool:
        """Insert a queued run, unless its card already has an active one."""
        d = asdict(run)
        cols = ", ".join(d)
        marks = ", ".join(["%s"] * len(d))
        cur = self._execute(
            f"INSERT INTO runs ({cols}) VALUES ({marks}) ON CONFLICT DO NOTHING", tuple(d.values())
        )
        return cur.rowcount == 1

    def start(self, run_id: str) -> None:
        self._execute("UPDATE runs SET status = 'running', started_at = %s WHERE id = %s", (now(), run_id))

    def set_repo(self, run_id: str, repo: str) -> None:
        self._execute("UPDATE runs SET repo = %s WHERE id = %s", (repo, run_id))

    def finish(
        self,
        run_id: str,
        *,
        failed: bool,
        result: str,
        turns: int | None = None,
        cost_usd: float | None = None,
        verdict: str | None = None,
        cost_basis: str | None = None,
        total_tokens: int | None = None,
    ) -> None:
        # Keep any provisional total from the gateway.
        self._execute(
            "UPDATE runs SET status = %s, finished_at = %s, result = %s, turns = %s, "
            f"{_FIRST_COST_CHECK}"
            "cost_basis = COALESCE(cost_basis, %s), total_tokens = GREATEST(total_tokens, %s), "
            "cost_usd = COALESCE(%s, cost_usd), verdict = %s WHERE id = %s",
            ("failed" if failed else "done", now(), result[:RESULT_MAX_CHARS], turns,
             cost_basis, total_tokens, cost_usd, verdict, run_id),
        )

    def mark_cost_pending(self, run_id: str, gateway_url: str) -> None:
        """Persist the obligation before the runner can make a billable call."""
        if not self._execute(
            "UPDATE runs SET gateway_url = %s, cost_due_at = now() + interval '1 minute' "
            "WHERE id = %s AND status = 'running' AND started_at IS NOT NULL",
            (gateway_url, run_id),
        ).rowcount:
            raise RuntimeError(f"could not register gateway accounting for run {run_id}")

    def due_costs(self, gateway_url: str) -> list[CostCheck]:
        """Reading a due run leaves it pending until its result is saved."""
        rows = self._execute(
            "SELECT id, started_at, finished_at, cost_usd, now() AS scanned_at FROM runs "
            "WHERE gateway_url = %s AND cost_due_at <= now() ORDER BY cost_due_at",
            (gateway_url,),
        )
        return [CostCheck(**row) for row in rows.fetchall()]

    def record_cost(self, check: CostCheck, usage: GatewayUsage, next_check: dt.datetime | None) -> None:
        """Save the total and next check together. If the run finished during
        the lookup, keep the new post-run schedule set by finish()."""
        self._execute(
            "UPDATE runs SET cost_usd = COALESCE(%s, cost_usd), "
            "cost_basis = COALESCE(%s, cost_basis), total_tokens = GREATEST(total_tokens, %s), "
            "cost_due_at = CASE WHEN finished_at IS NOT DISTINCT FROM %s THEN %s ELSE cost_due_at END "
            "WHERE id = %s",
            (usage.cost_usd, usage.cost_basis, usage.total_tokens, check.finished_at, next_check, check.id),
        )

    def set_changes(self, run_id: str, changes: str) -> None:
        self._execute("UPDATE runs SET changes = %s WHERE id = %s", (changes[:CHANGES_MAX_CHARS], run_id))

    def set_blocked(self, run_id: str, blocked: dict[str, int]) -> None:
        self._execute("UPDATE runs SET blocked = %s WHERE id = %s", (Jsonb(blocked), run_id))

    def set_holds(self, run_id: str, holds: list[dict]) -> None:
        self._execute("UPDATE runs SET holds = %s WHERE id = %s", (Jsonb(holds), run_id))

    # ── sessions ──────────────────────────────────────────────────────────

    def approve_site(self, session_id: str, host: str, approved_by: str | None) -> None:
        """Approve a site for a session, undoing any keep blocked."""
        self._execute("DELETE FROM session_blocked_sites WHERE session_id = %s AND host = %s", (session_id, host))
        self._execute(
            "INSERT INTO session_sites (session_id, host, approved_by, approved_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (session_id, host, approved_by, now()),
        )

    def block_site(self, session_id: str, host: str, blocked_by: str | None) -> None:
        """Keep a site blocked for a session, undoing any approval."""
        self._execute("DELETE FROM session_sites WHERE session_id = %s AND host = %s", (session_id, host))
        self._execute(
            "INSERT INTO session_blocked_sites (session_id, host, blocked_by, blocked_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (session_id, host, blocked_by, now()),
        )

    def session_blocked_sites(self, session_id: str) -> list[dict]:
        """Sites kept blocked for a session, oldest first."""
        rows = self._execute(
            "SELECT host, blocked_by, blocked_at FROM session_blocked_sites WHERE session_id = %s "
            "ORDER BY blocked_at, host",
            (session_id,),
        ).fetchall()
        return [{k: _iso(v) for k, v in r.items()} for r in rows]

    def session_sites(self, session_id: str) -> list[dict]:
        """Sites approved for a session, oldest first."""
        rows = self._execute(
            "SELECT host, approved_by, approved_at FROM session_sites WHERE session_id = %s ORDER BY approved_at, host",
            (session_id,),
        ).fetchall()
        return [{k: _iso(v) for k, v in r.items()} for r in rows]

    def create_session(self, session: Session) -> None:
        d = asdict(session)
        self._execute(f"INSERT INTO sessions ({', '.join(d)}) VALUES ({', '.join(['%s'] * len(d))})",
                      tuple(d.values()))

    def get_session(self, session_id: str) -> Session | None:
        row = self._execute("SELECT * FROM sessions WHERE id = %s", (session_id,)).fetchone()
        return Session(**row) if row else None

    def save_session(self, session_id: str, claude_session: str | None, state_bytes: int | None) -> None:
        """After a run: the conversation to resume next, and the saved
        workspace's size (None when it couldn't be kept)."""
        self._execute(
            "UPDATE sessions SET updated_at = %s, claude_session = COALESCE(%s, claude_session), state_bytes = %s "
            "WHERE id = %s",
            (now(), claude_session, state_bytes, session_id),
        )

    def set_pull_request(self, session_id: str, number: int, url: str) -> None:
        """A pull request was opened or updated: the next run tags the repo
        copy as what it was made from."""
        self._execute("UPDATE sessions SET pr_number = %s, pr_url = %s, pr_mark = TRUE WHERE id = %s",
                      (number, url, session_id))

    def set_turn_changes(self, run_id: str, turn_changes: str) -> None:
        self._execute("UPDATE runs SET turn_changes = %s WHERE id = %s",
                      (turn_changes[:CHANGES_MAX_CHARS], run_id))

    def set_since_pr(self, run_id: str, since_pr: str) -> None:
        self._execute("UPDATE runs SET since_pr = %s WHERE id = %s", (since_pr[:CHANGES_MAX_CHARS], run_id))

    def add_event(self, session_id: str, event: SessionEvent) -> None:
        if event.kind not in EVENT_KINDS:
            raise ValueError(f"not a session event: {event.kind}")
        self._execute(
            "INSERT INTO session_events (session_id, kind, after_run, number, url, commit_sha, by_whom, at, backfilled) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (session_id, event.kind, event.after_run, event.number, event.url, event.commit, event.by,
             event.at, event.backfilled),
        )

    def session_events(self, session_id: str) -> list[SessionEvent]:
        """What became of a session's changes, oldest first."""
        rows = self._execute(
            "SELECT kind, after_run, at, number, url, commit_sha AS commit, by_whom AS by, backfilled FROM session_events "
            "WHERE session_id = %s ORDER BY at, id", (session_id,)
        ).fetchall()
        return [SessionEvent(**r) for r in rows]

    def sessions_without_history(self, limit: int = 50) -> list[Session]:
        rows = self._execute(
            "SELECT * FROM sessions WHERE NOT history_done ORDER BY created_at LIMIT %s", (limit,)
        ).fetchall()
        return [Session(**r) for r in rows]

    def history_found(self, session_id: str, turn_changes: dict[str, str], events: list[SessionEvent]) -> None:
        """history.py's findings for a session from before they were
        recorded: per-turn diffs where none is known yet, and the events it
        could work out. Done once; a session it's done for is left alone."""
        with self.lock:
            with self.conn.transaction():
                cur = self.conn.cursor()
                done = cur.execute("SELECT history_done FROM sessions WHERE id = %s FOR UPDATE",
                                   (session_id,)).fetchone()
                if done is None or done["history_done"]:
                    return
                for run_id, diff in turn_changes.items():
                    cur.execute("UPDATE runs SET turn_changes = %s WHERE id = %s AND session_id = %s "
                                "AND turn_changes IS NULL", (diff[:CHANGES_MAX_CHARS], run_id, session_id))
                for e in events:
                    cur.execute(
                        "INSERT INTO session_events (session_id, kind, after_run, number, url, commit_sha, by_whom, at, "
                        "backfilled) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)",
                        (session_id, e.kind, e.after_run, e.number, e.url, e.commit, e.by, e.at),
                    )
                cur.execute("UPDATE sessions SET history_done = TRUE WHERE id = %s", (session_id,))

    def set_unapplied(self, run_id: str, unapplied: str) -> None:
        self._execute("UPDATE runs SET unapplied = %s WHERE id = %s", (unapplied[:CHANGES_MAX_CHARS], run_id))

    def set_applied(self, session_id: str, sha: str, commit: str, applied_by: str | None) -> None:
        """A session's diff was applied to the server's checkout: the next run
        tags the repo copy as what was applied."""
        self._execute(
            "UPDATE sessions SET apply_mark = TRUE, applied_sha = %s, applied_commit = %s, applied_by = %s, "
            "applied_at = %s WHERE id = %s",
            (sha, commit, applied_by, now(), session_id),
        )

    def set_refresh(self, session_id: str, by: str | None) -> None:
        """Someone asked for a newer repo copy: the next run gets one."""
        self._execute("UPDATE sessions SET refresh_mark = TRUE, refresh_by = %s WHERE id = %s", (by, session_id))

    def set_repo_source(self, session_id: str, source: dict) -> None:
        self._execute("UPDATE sessions SET repo_source = %s WHERE id = %s", (Jsonb(source), session_id))

    def refresh_done(self, session_id: str) -> None:
        self._execute("UPDATE sessions SET refresh_mark = FALSE, refresh_by = NULL WHERE id = %s", (session_id,))

    def apply_marked(self, session_id: str) -> None:
        self._execute("UPDATE sessions SET apply_mark = FALSE WHERE id = %s", (session_id,))

    def set_session_model(self, session_id: str, model: str | None) -> None:
        self._execute("UPDATE sessions SET model = %s WHERE id = %s", (model, session_id))

    def pull_request_marked(self, session_id: str) -> None:
        self._execute("UPDATE sessions SET pr_mark = FALSE WHERE id = %s", (session_id,))

    def next_pull_request(self, session_id: str) -> None:
        """The pull request was merged or closed: the next one is new."""
        self._execute("UPDATE sessions SET pr_number = NULL, pr_url = NULL, pr_mark = FALSE, "
                      "pr_round = pr_round + 1 WHERE id = %s", (session_id,))

    def session_runs(self, session_id: str) -> list[Run]:
        """A session's runs, oldest first."""
        rows = self._execute(
            "SELECT * FROM runs WHERE session_id = %s ORDER BY created_at, seq", (session_id,)
        ).fetchall()
        return [_run(r) for r in rows]

    def add_step(self, run_id: str, seq: int, at_ms: int, kind: str, text: str, tool: str | None = None) -> None:
        self._execute(
            "INSERT INTO run_steps (run_id, seq, at_ms, kind, tool, text) VALUES (%s, %s, %s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (run_id, seq, at_ms, kind, tool, text),
        )

    # ── reads ─────────────────────────────────────────────────────────────

    def steps(self, run_id: str, after: int = -1) -> list[dict]:
        """A run's steps after ``seq`` ``after``, oldest first."""
        return self._execute(
            "SELECT seq, at_ms, kind, tool, text FROM run_steps WHERE run_id = %s AND seq > %s ORDER BY seq",
            (run_id, after),
        ).fetchall()


    def get(self, run_id: str) -> Run | None:
        row = self._execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()
        return _run(row) if row else None

    def list(self, *, profile: str | None = None, status: str | None = None, limit: int = 50) -> list[Run]:
        where, args = [], []
        if profile:
            where.append("profile = %s")
            args.append(profile)
        if status:
            where.append("status = %s")
            args.append(status)
        sql = "SELECT * FROM runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, seq DESC LIMIT %s"
        args.append(max(1, min(limit, 500)))
        return [_run(r) for r in self._execute(sql, tuple(args)).fetchall()]

    def stats_since(self, since: dt.datetime) -> dict[str, dict]:
        """Per profile since ``since``: runs, failed runs and their cost."""
        rows = self._execute(
            "SELECT profile, COUNT(*) AS runs, COUNT(*) FILTER (WHERE status = 'failed') AS failed, "
            "SUM(cost_usd) FILTER (WHERE gateway_url IS NULL) AS estimate_usd, "
            "SUM(cost_usd) FILTER (WHERE gateway_url IS NOT NULL) AS cost_usd "
            "FROM runs WHERE created_at >= %s GROUP BY profile",
            (since,),
        ).fetchall()
        return {r.pop("profile"): r for r in rows}

    def active(self) -> dict[str, int]:
        """How many runs are queued and running now."""
        rows = self._execute(
            "SELECT status, COUNT(*) AS n FROM runs WHERE status IN ('queued', 'running') GROUP BY status"
        ).fetchall()
        counts = {"queued": 0, "running": 0}
        counts.update({r["status"]: r["n"] for r in rows})
        return counts

    def last_runs(self) -> dict[str, Run]:
        """Each profile's newest run."""
        rows = self._execute(
            "SELECT DISTINCT ON (profile) * FROM runs ORDER BY profile, created_at DESC, seq DESC"
        ).fetchall()
        return {r["profile"]: _run(r) for r in rows}

    def count_since(self, since: dt.datetime, profile: str | None = None) -> int:
        """Runs accepted since ``since``, for daily limits."""
        if profile:
            row = self._execute(
                "SELECT COUNT(*) AS n FROM runs WHERE created_at >= %s AND profile = %s", (since, profile)
            ).fetchone()
        else:
            row = self._execute("SELECT COUNT(*) AS n FROM runs WHERE created_at >= %s", (since,)).fetchone()
        return int(row["n"])
