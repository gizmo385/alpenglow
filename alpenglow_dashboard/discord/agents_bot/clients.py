"""The services the bot talks to: the dispatcher's runs API (the same one the
dashboard's Agents pages use), the dashboard's Discord identity lookup, and,
with DISCORD_APPLY_TOKEN, the dashboard's Apply to server."""

from __future__ import annotations

from dataclasses import dataclass

import httpx


class DispatcherError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body.get("detail"), str):
            return body["detail"]
    except ValueError:
        pass
    return resp.reason_phrase or f"HTTP {resp.status_code}"


class Dispatcher:
    def __init__(self, url: str, token: str, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url=url, timeout=15)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _call(self, method: str, path: str, **kw) -> dict:
        resp = await self.http.request(method, path, headers=self.headers, **kw)
        if resp.status_code >= 400:
            raise DispatcherError(resp.status_code, _detail(resp))
        return resp.json()

    async def agents(self) -> list[dict]:
        """Agents a person can start (``triggers.manual``), each with its
        name, description and whether it keeps sessions."""
        body = await self._call("GET", "/agents")
        return [a for a in body.get("agents", []) if (a.get("triggers") or {}).get("manual")]

    async def limits(self) -> dict:
        return (await self._call("GET", "/agents")).get("limits", {})

    async def start(self, agent: str, request: str, requested_by: str, session: str | None = None,
                    model: str | None = None) -> str:
        """Start a run; with ``session``, a reply in that conversation. With
        ``model``, one of the agent's ``models`` (in a conversation it sticks
        for the turns after)."""
        payload = {"agent": agent, "request": request, "requested_by": requested_by}
        if session:
            payload["session"] = session
        if model:
            payload["model"] = model
        body = await self._call("POST", "/runs", json=payload)
        return body["id"]

    async def route(self, request: str) -> dict:
        """Which agent should answer a question, for a mention of the bot:
        ``{agent, confident, candidates, reason, request}``. ``agent`` is None
        when nothing fits; ``request`` is the question without an ``agent:``
        prefix. It only picks: nothing starts until ``start``."""
        return await self._call("POST", "/route", json={"request": request}, timeout=90)

    async def session(self, session_id: str) -> dict:
        """A conversation: ``session`` (with ``pr_number``/``pr_url``), its
        ``runs`` oldest first, and whether ``pull_requests`` can work for it."""
        return await self._call("GET", f"/sessions/{session_id}")

    async def answer_permission(self, session_id: str, kind: str, subject: str, allow: bool, by: str,
                                carry_on: bool = False) -> dict:
        """Allow or refuse something an agent asked for, of any kind (``site``
        is a host its egress proxy held), for the rest of the conversation. A
        held request is answered at once. With ``carry_on`` on an allow and
        nothing running, the conversation continues, and ``run`` is the new
        turn's id."""
        payload = {"kind": kind, "subject": subject, "answer": "allow" if allow else "block", "by": by}
        if allow and carry_on:
            payload["continue"] = True
        return await self._call("POST", f"/sessions/{session_id}/permissions", json=payload)

    async def pull_request(self, session_id: str, requested_by: str, title: str | None = None,
                           description: str | None = None, link: str | None = None) -> dict:
        """Open a draft pull request from the conversation's changes, or add
        them to the one it has: ``{number, url, created}``."""
        payload = {"requested_by": requested_by, "title": title, "description": description, "link": link}
        return await self._call("POST", f"/sessions/{session_id}/pull-request",
                                json={k: v for k, v in payload.items() if v}, timeout=120)

    async def run(self, run_id: str) -> dict:
        return await self._call("GET", f"/runs/{run_id}")

    async def steps(self, run_id: str, after: int = -1) -> list[dict]:
        return (await self._call("GET", f"/runs/{run_id}/steps", params={"after": after})).get("steps", [])


@dataclass(frozen=True)
class Person:
    user: str  # the dashboard (Keycloak) login, e.g. chris@acbc.house
    is_admin: bool
    discord_name: str | None = None


class Identities:
    """Who a Discord user is on the server, from the dashboard. Nothing is
    cached: unlinking on the dashboard takes effect on the next click."""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url=url, timeout=10)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def lookup(self, discord_id: int) -> Person | None:
        """The linked person, or None (not linked, link gone stale, or the
        dashboard unreachable: the bot fails closed)."""
        try:
            resp = await self.http.get(f"/internal/discord/identity/{int(discord_id)}", headers=self.headers)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        body = resp.json()
        return Person(user=str(body["user"]), is_admin=bool(body.get("isAdmin")), discord_name=body.get("discordName"))


class Applier:
    """The dashboard's Apply to server, for the bot. The dashboard checks the
    clicker's Discord link and admin group itself on every call, so this
    token alone can't apply anything for someone who isn't an admin."""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient | None = None):
        self.http = client or httpx.AsyncClient(base_url=url, timeout=60)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _call(self, method: str, path: str, **kw) -> dict:
        try:
            resp = await self.http.request(method, path, headers=self.headers, **kw)
        except httpx.HTTPError as err:
            raise DispatcherError(502, f"the dashboard isn't reachable ({type(err).__name__})") from err
        if resp.status_code >= 400:
            raise DispatcherError(resp.status_code, _detail(resp))
        return resp.json()

    async def preview(self, session_id: str, discord_id: int) -> dict:
        return await self._call("GET", f"/internal/agents/sessions/{session_id}/apply",
                                params={"discordId": str(int(discord_id))})

    async def apply(self, session_id: str, discord_id: int, sha256: str, message: str | None,
                    link: str | None) -> dict:
        return await self._call("POST", f"/internal/agents/sessions/{session_id}/apply", json={
            "discordId": str(int(discord_id)), "sha256": sha256, "message": message, "link": link,
        })
