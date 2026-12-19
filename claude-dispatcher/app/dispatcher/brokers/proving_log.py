"""What the proving broker remembers about stacks, in Postgres: the files of
every ``up`` (so a stack's code outlives the stack), what was done to each
stack and by whom, and expiries someone moved later.

The proving daemon holds only what's running, and a stack's network (its
record there) can't be relabelled, so this is where those things live. The
tables are the dispatcher's (``store.py`` creates them and grants the
``claude_brokers`` role what it needs here); the broker writes them.

Nothing here may stop a stack from starting or going away: a failed write
is logged, and the action goes ahead.
"""

from __future__ import annotations

import base64
import datetime as dt
import logging
import threading

from ..proving import rules as rules_mod

log = logging.getLogger("brokers.proving_log")

# How many ups of one stack are kept. How long the files of a stack that's
# gone are kept is in the proving rules (keep_files_days).
KEEP_UPS = 10
MAX_FILE_BYTES = 512 * 1024


def keep_days() -> int:
    return rules_mod.current().keep_files_days


def encode_files(files: dict[str, bytes]) -> list[dict]:
    """Text as text, anything else as base64, by path."""
    out = []
    for path, content in sorted(files.items()):
        entry: dict = {"path": path, "size": len(content)}
        if len(content) > MAX_FILE_BYTES:
            entry["omitted"] = True
        else:
            try:
                text = content.decode()
                if "\x00" in text:
                    raise ValueError
                entry["text"] = text
            except ValueError:
                entry["b64"] = base64.b64encode(content).decode()
        out.append(entry)
    return out


def decode_files(entries: list[dict]) -> dict[str, bytes]:
    files = {}
    for e in entries:
        if "text" in e:
            files[e["path"]] = e["text"].encode()
        elif "b64" in e:
            files[e["path"]] = base64.b64decode(e["b64"])
    return files


class ProvingLog:
    def __init__(self, dsn: str = ""):
        self.dsn = dsn
        self.lock = threading.Lock()
        self.conn = None

    def _run(self, sql: str, params: tuple = (), fetch: str | None = None):
        import psycopg
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb

        # JSON for the files; any other list is an array (stack names).
        params = tuple(Jsonb(p.value) if isinstance(p, _Json) else p for p in params)
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.conn is None or self.conn.closed:
                        self.conn = psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)
                    cur = self.conn.execute(sql, params)
                    if fetch == "one":
                        return cur.fetchone()
                    if fetch == "all":
                        return cur.fetchall()
                    return None
                except psycopg.OperationalError:
                    self.conn = None
                    if attempt == 2:
                        raise

    def _try(self, what: str, sql: str, params: tuple = ()) -> None:
        try:
            self._run(sql, params)
        except Exception:
            log.exception("couldn't record %s", what)

    # ── writing ─────────────────────────────────────────────────────────

    def up(self, stack: str, owner: str, who: str, run_id: str | None, files: dict[str, bytes], text: str) -> None:
        """An up went through: its files, and the event."""
        self._try("the files of an up", "INSERT INTO proving_snapshots (stack, owner, run_id, at, files, bytes) "
                  "VALUES (%s, %s, %s, now(), %s, %s)",
                  (stack, owner, run_id, _Json(encode_files(files)), sum(len(v) for v in files.values())))
        # A new up starts a new expiry.
        self._try("an expiry", "DELETE FROM proving_expiry WHERE stack = %s", (stack,))
        self.event(stack, who, "up", text, run_id)

    def event(self, stack: str, who: str, action: str, detail: str = "", run_id: str | None = None) -> None:
        self._try(f"{action} of {stack}", "INSERT INTO proving_events (stack, at, who, action, detail, run_id) "
                  "VALUES (%s, now(), %s, %s, %s, %s)", (stack, who, action, detail[:4000], run_id))

    def gone(self, stack: str, who: str, action: str, detail: str = "") -> None:
        """Taken down (``down``) or expired (``expired``)."""
        self._try("an expiry", "DELETE FROM proving_expiry WHERE stack = %s", (stack,))
        self._try("limits", "DELETE FROM proving_limits WHERE stack = %s", (stack,))
        self.event(stack, who, action, detail)

    def extend(self, stack: str, until: int, who: str) -> None:
        self._run("INSERT INTO proving_expiry (stack, expires, set_by, set_at) VALUES (%s, to_timestamp(%s), %s, now()) "
                  "ON CONFLICT (stack) DO UPDATE SET expires = EXCLUDED.expires, set_by = EXCLUDED.set_by, "
                  "set_at = EXCLUDED.set_at", (stack, until, who))

    def set_limits(self, stack: str, service: str, memory: int, cpus: float, who: str) -> None:
        self._run("INSERT INTO proving_limits (stack, service, memory, cpus, set_by, set_at) "
                  "VALUES (%s, %s, %s, %s, %s, now()) ON CONFLICT (stack, service) DO UPDATE SET "
                  "memory = EXCLUDED.memory, cpus = EXCLUDED.cpus, set_by = EXCLUDED.set_by, set_at = EXCLUDED.set_at",
                  (stack, service, memory, cpus, who))

    def limits(self, stack: str) -> dict[str, tuple[int | None, float | None]]:
        """Memory and CPUs set on the Settings tab, by service. Empty if the
        table can't be read: the compose file's own limits stand."""
        try:
            rows = self._run("SELECT service, memory, cpus FROM proving_limits WHERE stack = %s", (stack,),
                             fetch="all") or []
        except Exception:
            log.exception("couldn't read %s's limits", stack)
            return {}
        return {r["service"]: (r["memory"], r["cpus"]) for r in rows}

    def forget(self, stack: str) -> None:
        """Delete everything kept about a stack that's gone: files, history,
        moved expiry and links. Unlike the writes above, a failure is an error."""
        for table in ("proving_snapshots", "proving_events", "proving_expiry", "proving_links", "proving_limits"):
            self._run(f"DELETE FROM {table} WHERE stack = %s", (stack,))

    def prune(self, live: set[str]) -> None:
        """Drop the files of stacks gone for the rules' keep_files_days, and all but the last
        KEEP_UPS ups of any stack."""
        self._try("pruning", "DELETE FROM proving_snapshots s WHERE NOT (stack = ANY(%s::text[])) AND at < now() - %s * interval '1 day' "
                  "AND NOT EXISTS (SELECT 1 FROM proving_snapshots n WHERE n.stack = s.stack "
                  "AND n.at >= now() - %s * interval '1 day')", (sorted(live), keep_days(), keep_days()))
        self._try("pruning", "DELETE FROM proving_snapshots WHERE id IN (SELECT id FROM (SELECT id, row_number() "
                  "OVER (PARTITION BY stack ORDER BY at DESC) AS n FROM proving_snapshots) x WHERE n > %s)",
                  (KEEP_UPS,))
        self._try("pruning", "DELETE FROM proving_events WHERE at < now() - %s * interval '1 day' "
                  "AND NOT (stack = ANY(%s::text[]))", (keep_days() * 3, sorted(live)))

    # ── reading ─────────────────────────────────────────────────────────

    def expiry(self) -> dict[str, int]:
        """Expiries someone moved, by stack, in unix seconds. Empty if the
        table can't be read, so the labels' expiry stands."""
        try:
            rows = self._run("SELECT stack, extract(epoch FROM expires)::bigint AS e FROM proving_expiry", fetch="all")
            return {r["stack"]: int(r["e"]) for r in rows or ()}
        except Exception:
            log.exception("couldn't read moved expiries")
            return {}

    def ups(self, stack: str) -> list[dict]:
        """The ups whose files are kept, newest first, without the files."""
        rows = self._run("SELECT id, owner, run_id, at, bytes, jsonb_array_length(files) AS files "
                         "FROM proving_snapshots WHERE stack = %s ORDER BY at DESC", (stack,), fetch="all")
        return [_row(r) for r in rows or ()]

    def snapshot(self, stack: str, snapshot_id: int | None = None) -> dict | None:
        if snapshot_id is None:
            row = self._run("SELECT id, owner, run_id, at, bytes, files FROM proving_snapshots WHERE stack = %s "
                            "ORDER BY at DESC LIMIT 1", (stack,), fetch="one")
        else:
            row = self._run("SELECT id, owner, run_id, at, bytes, files FROM proving_snapshots WHERE stack = %s "
                            "AND id = %s", (stack, snapshot_id), fetch="one")
        return _row(row) if row else None

    def events(self, stack: str, limit: int = 100) -> list[dict]:
        rows = self._run("SELECT at, who, action, detail, run_id FROM proving_events WHERE stack = %s "
                         "ORDER BY at DESC, id DESC LIMIT %s", (stack, limit), fetch="all")
        return [_row(r) for r in rows or ()]

    def past(self, live: set[str]) -> list[dict]:
        """Stacks that aren't running but whose files are kept: when they went,
        how, and until when their files stay."""
        rows = self._run(
            "SELECT s.stack, s.owner, s.run_id, s.at AS last_up, jsonb_array_length(s.files) AS files, "
            "e.at AS gone_at, e.action AS how, e.who "
            "FROM (SELECT DISTINCT ON (stack) * FROM proving_snapshots ORDER BY stack, at DESC) s "
            "LEFT JOIN LATERAL (SELECT at, action, who FROM proving_events WHERE stack = s.stack "
            "AND action IN ('down', 'expired') ORDER BY at DESC LIMIT 1) e ON true "
            "WHERE NOT (s.stack = ANY(%s::text[])) ORDER BY coalesce(e.at, s.at) DESC LIMIT 50",
            (sorted(live),), fetch="all")
        out = []
        for r in rows or ():
            r = _row(r)
            base = r.get("gone_at") or r["last_up"]
            r["kept_until"] = (dt.datetime.fromisoformat(base) + dt.timedelta(days=keep_days())).isoformat()
            out.append(r)
        return out


    # ── links (proving/links.py) ────────────────────────────────────────
    # Unlike the history above, these decide what a stack may reach, so a
    # failed read or write is an error, never a guess.

    _LINK = ("id, stack, target, port, state, requested_by, run_id, reason, info, requested_at, "
             "answered_by, answered_at")

    def link_request(self, stack: str, target: str, port: int, requested_by: str, run_id: str | None,
                     reason: str, info: dict | None, state: str = "waiting") -> dict:
        """Ask for a link (or, for a person, state ``allowed`` outright). An
        existing row for the same link is returned as it is, never changed:
        asking again doesn't undo an answer."""
        row = self._run(
            f"INSERT INTO proving_links (stack, target, port, state, requested_by, run_id, reason, info, "
            f"requested_at, answered_by, answered_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now(), %s, %s) "
            f"ON CONFLICT (stack, target, port) DO NOTHING RETURNING {self._LINK}",
            (stack, target, port, state, requested_by, run_id, reason[:500], _Json(info or {}),
             requested_by if state != "waiting" else None,
             dt.datetime.now(dt.UTC) if state != "waiting" else None), fetch="one")
        if row is None:
            row = self._run(f"SELECT {self._LINK} FROM proving_links WHERE stack = %s AND target = %s AND port = %s",
                            (stack, target, port), fetch="one")
        return _row(row)

    def links(self, stack: str | None = None, run_ids: list[str] | None = None,
              state: str | None = None) -> list[dict]:
        """Links asked for, oldest first; of one stack, some runs or one state."""
        where, params = [], []
        for column, value in (("stack", stack), ("state", state)):
            if value is not None:
                where.append(f"{column} = %s")
                params.append(value)
        if run_ids is not None:
            where.append("run_id = ANY(%s::text[])")
            params.append(list(run_ids))
        rows = self._run(f"SELECT {self._LINK} FROM proving_links" + (" WHERE " + " AND ".join(where) if where else "")
                         + " ORDER BY requested_at, id", tuple(params), fetch="all")
        return [_row(r) for r in rows or ()]

    def link(self, link_id: int) -> dict | None:
        row = self._run(f"SELECT {self._LINK} FROM proving_links WHERE id = %s", (link_id,), fetch="one")
        return _row(row) if row else None

    def link_answer(self, link_id: int, state: str, who: str) -> dict | None:
        """A person's answer: ``allowed`` or ``blocked``."""
        row = self._run(f"UPDATE proving_links SET state = %s, answered_by = %s, answered_at = now() "
                        f"WHERE id = %s RETURNING {self._LINK}", (state, who, link_id), fetch="one")
        return _row(row) if row else None

    def links_keep(self, live: set[str]) -> int:
        """Forget the links of stacks that are gone. Returns how many went."""
        rows = self._run("DELETE FROM proving_links WHERE NOT (stack = ANY(%s::text[])) RETURNING id",
                         (sorted(live),), fetch="all")
        return len(rows or ())


class _Json:
    def __init__(self, value):
        self.value = value


def _row(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, dt.datetime) else v) for k, v in row.items()}
