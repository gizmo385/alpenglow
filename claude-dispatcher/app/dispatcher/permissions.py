"""Things an agent may only have once a person says yes.

A *kind* of permission is one sort of thing a person can allow or keep
blocked for a conversation: ``site`` (a host outside an agent's egress
allowlist, see holds.py) and ``link`` (a proving stack reaching a real
service's port, see proving/links.py). Each kind knows how to apply an answer
and how to list what's been answered; this module is the part every kind
shares:

* one shape for a request that's waiting or answered, so the run page and the
  bot can show any kind on the same card::

      {"kind": "site", "subject": "pypi.org", "state": "waiting",
       "since": "...", "until": "...", "by": null}

  ``state`` is ``waiting``, ``allowed``, ``blocked`` (a person kept it
  blocked) or ``refused`` (nobody answered). ``until`` is when a waiting one
  gives up, or null if it waits for as long as it takes.

* one way to answer, ``POST /sessions/{id}/permissions``, which only a
  person's tap reaches (it needs the runs token; agents don't hold it).

What stays with each kind: where its answers are stored, how long a request
waits, and how an answer is enforced. Those differ too much to share.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

STATES = ("waiting", "allowed", "blocked", "refused")
ANSWERS = ("allow", "block")


def request(kind: str, subject: str, state: str, since: str | None = None, until: str | None = None,
            by: str | None = None) -> dict:
    """A permission request, in the shape every kind uses."""
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    return {"kind": kind, "subject": subject, "state": state, "since": since, "until": until, "by": by}


@dataclass(frozen=True)
class Kind:
    name: str
    # Tidy what a person sent into the subject as it's stored ("PyPI.org." ->
    # "pypi.org").
    normalize: Callable[[str], str]
    # Apply an answer for a session: (session_id, subject, allow, by) ->
    # (http status, what to tell the person).
    answer: Callable[[str, str, bool, str | None], Awaitable[tuple[int, str]]]
    # What's been answered for a session, as requests in state ``allowed`` or
    # ``blocked`` (``since`` is when), oldest first. May be async.
    answered: Callable[[str], list[dict] | Awaitable[list[dict]]]
    # The reply that continues a conversation after a late allow, or None if
    # this kind can't continue one.
    continue_reply: Callable[[str], str] | None = None


class Permissions:
    """The kinds a dispatcher knows, by name."""

    def __init__(self) -> None:
        self._kinds: dict[str, Kind] = {}

    def register(self, kind: Kind) -> None:
        if kind.name in self._kinds:
            raise ValueError(f"permission kind {kind.name} is already registered")
        self._kinds[kind.name] = kind

    def get(self, name: str) -> Kind | None:
        return self._kinds.get(name)

    def names(self) -> list[str]:
        return sorted(self._kinds)

    async def answer(self, session_id: str, kind: str, subject: str, answer: str, by: str | None
                     ) -> tuple[int, str, Kind | None, str]:
        """Apply a person's answer. Returns (status, detail, kind, subject as stored)."""
        k = self._kinds.get(kind)
        if k is None:
            return 422, f"unknown kind {kind!r} (known: {', '.join(self.names())})", None, subject
        if answer not in ANSWERS:
            return 422, "answer must be allow or block", None, subject
        subject = k.normalize(subject)
        code, why = await k.answer(session_id, subject, answer == "allow", by)
        return code, why, k, subject

    async def answered(self, session_id: str) -> list[dict]:
        """Every kind's answers for a session."""
        out: list[dict] = []
        for name in self.names():
            found = self._kinds[name].answered(session_id)
            out += await found if inspect.isawaitable(found) else found
        return out
