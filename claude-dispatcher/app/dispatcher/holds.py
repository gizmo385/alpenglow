"""Sites a running conversation's egress proxy is holding for a person.

For an agent with approvals, the proxy doesn't refuse an unknown host at once:
it holds the request for up to ``jobs.HOLD_SECONDS`` and logs a ``hold``
decision. The runner reads the proxy's log while the run goes
(``Runner._follow_proxy``) and feeds each decision here; the dashboard and the
Discord bot read the result as the run's ``holds`` and answer with the
sites API (allow, or keep blocked), which is fed here too, so the prompt
changes at once rather than when the proxy next logs.

Each site is one entry, in the order they were first held:

    {"kind": "site", "subject": "pypi.org", "host": "pypi.org", "state": "waiting",
     "since": "...", "until": "...", "by": null}

That's the shape every kind of permission request has (permissions.py);
``host`` repeats ``subject`` for readers that came before it.

``state`` is ``waiting`` (held, nobody has answered), ``allowed``, ``blocked``
(a person kept it blocked) or ``refused`` (nobody answered in time, or the run
ended first). ``until`` is when the proxy gives up waiting; ``by`` is who
answered.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .permissions import request

log = logging.getLogger("dispatcher.holds")

# Why the proxy refuses a host for not being allowed (egress-proxy.js WHY).
NOT_ALLOWED = {
    "not on the allowlist": "refused",
    "kept blocked by a person": "blocked",
    "no answer in time": "refused",
    "no answer earlier in this run": "refused",
    "too many requests waiting for approval": "refused",
}
KIND = "site"  # these requests' kind, in permissions.py's shape
APPROVED_SUFFIX = "approved for this conversation"  # the proxy's allow reason for an approved host


class SiteHolds:
    """One run's held sites. Thread-safe: the proxy-log reader and the API
    both write to it. ``on_change`` gets the whole list after each change."""

    def __init__(self, on_change: Callable[[list[dict]], None] | None = None):
        self._lock = threading.Lock()
        self._sites: dict[str, dict] = {}
        self._on_change = on_change

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(s) for s in self._sites.values()]

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change(self.snapshot())
            except Exception:  # a broken store never affects the run
                log.exception("couldn't save held sites")

    def seen(self, verdict: str, host: str, why: str = "", time: str | None = None, until: str | None = None) -> None:
        """A decision from the proxy's log, for a host (no port)."""
        changed = False
        with self._lock:
            site = self._sites.get(host)
            if verdict == "hold":
                if site is None or site["state"] != "waiting":
                    self._sites[host] = {**request(KIND, host, "waiting", time, until), "host": host}
                    changed = True
            elif site is not None and site["state"] == "waiting":
                if verdict == "allow" and why.endswith(APPROVED_SUFFIX):
                    site["state"] = "allowed"
                    changed = True
                elif verdict == "deny" and why in NOT_ALLOWED:
                    site["state"] = NOT_ALLOWED[why]
                    changed = True
        if changed:
            self._changed()

    def answer(self, host: str, state: str, by: str | None) -> None:
        """A person allowed (``allowed``) or kept blocked (``blocked``) a host
        that was held in this run. Others are left alone: the answer is in the
        session's sites either way."""
        with self._lock:
            site = self._sites.get(host)
            if site is None or (site["state"] == state and site["by"] == by):
                return
            site["state"], site["by"] = state, by
        self._changed()

    def finish(self) -> None:
        """The run ended: anything still waiting was refused."""
        changed = False
        with self._lock:
            for site in self._sites.values():
                if site["state"] == "waiting":
                    site["state"] = "refused"
                    changed = True
        if changed:
            self._changed()
