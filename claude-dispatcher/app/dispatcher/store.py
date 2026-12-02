"""The run table: every job the dispatcher accepts, in SQLite.

It's the record of what ran, who asked, and how it went, and it's what the
limits are counted from, so they survive a restart. The dashboard reads it
through ``GET /runs``.

A run goes queued → running → done or failed. A run that was still queued or
running when the dispatcher stopped is marked failed on the next start: its
container died with the job daemon's connection, and nothing will finish it.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

ACTIVE = ("queued", "running")
RESULT_MAX_CHARS = 20_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id           TEXT PRIMARY KEY,
    profile      TEXT NOT NULL,
    trigger      TEXT NOT NULL,
    task_id      INTEGER,
    title        TEXT NOT NULL DEFAULT '',
    requested_by TEXT,
    status       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    started_at   TEXT,
    finished_at  TEXT,
    turns        INTEGER,
    cost_usd     REAL,
    verdict      TEXT,
    result       TEXT
);
CREATE INDEX IF NOT EXISTS runs_created ON runs (created_at);
CREATE INDEX IF NOT EXISTS runs_task ON runs (task_id, status);
"""


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Run:
    id: str
    profile: str
    trigger: str
    task_id: int | None
    title: str
    requested_by: str | None
    status: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    turns: int | None = None
    cost_usd: float | None = None
    verdict: str | None = None
    result: str | None = None

    def to_json(self, with_result: bool = True) -> dict:
        d = asdict(self)
        if not with_result:
            d.pop("result")
        return d


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # One connection shared by the event loop and the job threads, so
        # every use takes the lock.
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def _exec(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            return self.db.execute(sql, args).rowcount

    # ── lifecycle ─────────────────────────────────────────────────────────

    def fail_unfinished(self) -> int:
        """Mark runs left queued or running by a previous process as failed."""
        return self._exec(
            "UPDATE runs SET status = 'failed', finished_at = ?, result = 'The dispatcher restarted before this run finished.' "
            "WHERE status IN ('queued', 'running')",
            (now(),),
        )

    def try_create(self, run: Run) -> bool:
        """Insert a queued run, unless its card already has an active one.

        The check and the insert happen under one lock, so two webhooks for
        the same card can't both get through."""
        with self.lock:
            if run.task_id is not None:
                busy = self.db.execute(
                    "SELECT 1 FROM runs WHERE task_id = ? AND status IN ('queued', 'running')", (run.task_id,)
                ).fetchone()
                if busy:
                    return False
            d = run.to_json()
            cols = ", ".join(d)
            self.db.execute(f"INSERT INTO runs ({cols}) VALUES ({', '.join('?' * len(d))})", tuple(d.values()))
            return True

    def start(self, run_id: str) -> None:
        self._exec("UPDATE runs SET status = 'running', started_at = ? WHERE id = ?", (now(), run_id))

    def finish(
        self,
        run_id: str,
        *,
        failed: bool,
        result: str,
        turns: int | None = None,
        cost_usd: float | None = None,
        verdict: str | None = None,
    ) -> None:
        self._exec(
            "UPDATE runs SET status = ?, finished_at = ?, result = ?, turns = ?, cost_usd = ?, verdict = ? WHERE id = ?",
            ("failed" if failed else "done", now(), result[:RESULT_MAX_CHARS], turns, cost_usd, verdict, run_id),
        )

    # ── reads ─────────────────────────────────────────────────────────────

    def get(self, run_id: str) -> Run | None:
        row = self._one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return Run(**dict(row)) if row else None

    def list(self, *, profile: str | None = None, status: str | None = None, limit: int = 50) -> list[Run]:
        where, args = [], []
        if profile:
            where.append("profile = ?")
            args.append(profile)
        if status:
            where.append("status = ?")
            args.append(status)
        sql = "SELECT * FROM runs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        with self.lock:
            rows = self.db.execute(sql, tuple(args)).fetchall()
        return [Run(**dict(r)) for r in rows]

    def count_since(self, since: str, profile: str | None = None) -> int:
        """Runs accepted since ``since`` (an ISO timestamp), for daily limits."""
        if profile:
            row = self._one("SELECT COUNT(*) FROM runs WHERE created_at >= ? AND profile = ?", (since, profile))
        else:
            row = self._one("SELECT COUNT(*) FROM runs WHERE created_at >= ?", (since,))
        return int(row[0])

    def active_count(self, profile: str | None = None) -> int:
        if profile:
            row = self._one("SELECT COUNT(*) FROM runs WHERE status IN ('queued', 'running') AND profile = ?", (profile,))
        else:
            row = self._one("SELECT COUNT(*) FROM runs WHERE status IN ('queued', 'running')")
        return int(row[0])
