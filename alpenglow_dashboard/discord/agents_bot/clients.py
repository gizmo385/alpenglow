"""The two services the bot talks to: the dispatcher's runs API (the same one
the dashboard's Agents pages use) and the dashboard's Discord identity lookup."""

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

    async def start(self, agent: str, request: str, requested_by: str) -> str:
        body = await self._call("POST", "/runs", json={"agent": agent, "request": request, "requested_by": requested_by})
        return body["id"]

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
