"""Where session agents' workspaces wait between runs.

After each run of an agent with ``sessions: true``, the job hands back its
workspace (``/work`` and Claude Code's transcript in ``~/.claude``) as a
gzipped tar (``jobs.SESSION_SH``). It's kept here, one file per session, and
sent into the next run of that session. The dispatcher never unpacks it: it
was written by the job, so only the next job reads it.

Files not touched for ``keep_days`` are deleted; replying to that session
then starts over with a fresh copy of the repo.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

log = logging.getLogger("dispatcher.sessions")

SESSION_ID = re.compile(r"[0-9a-f]{12}")


class SessionFiles:
    def __init__(self, path: Path, keep_days: int = 14):
        self.path = path
        self.keep_days = keep_days
        path.mkdir(parents=True, exist_ok=True)

    def _file(self, session_id: str) -> Path:
        if not SESSION_ID.fullmatch(session_id):
            raise ValueError(f"not a session id: {session_id!r}")
        return self.path / f"{session_id}.tgz"

    def load(self, session_id: str) -> bytes | None:
        try:
            return self._file(session_id).read_bytes()
        except FileNotFoundError:
            return None

    def save(self, session_id: str, data: bytes) -> None:
        """Replace the session's workspace, atomically."""
        final = self._file(session_id)
        tmp = final.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        tmp.replace(final)

    def prune(self) -> int:
        """Delete workspaces untouched for ``keep_days``."""
        cutoff = time.time() - self.keep_days * 86_400
        n = 0
        for f in self.path.glob("*.tgz"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except FileNotFoundError:
                pass
        if n:
            log.info("deleted %d session workspace(s) older than %d days", n, self.keep_days)
        return n
