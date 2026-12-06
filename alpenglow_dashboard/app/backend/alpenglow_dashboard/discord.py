"""Discord account links for the agents bot (alpenglow_dashboard/discord).

The bot only answers people whose Discord account is linked to a dashboard
login. Linking starts here, behind oauth2-proxy and Keycloak, and proves the
Discord side with Discord's own OAuth2 (scope ``identify``):

- ``GET /api/discord``: the signed-in user's links, and whether linking is set up.
- ``GET /api/discord/connect``: sends the browser to Discord's consent screen
  with a random ``state`` kept in a short-lived cookie.
- ``GET /api/discord/callback``: checks ``state`` against the cookie, swaps the
  code for a token, reads the Discord user id from ``/users/@me`` and throws the
  token away. The link is to whoever oauth2-proxy says is signed in.
- ``POST /api/discord/unlink``: removes one of your links.
- ``GET /internal/discord/identity/{discord_id}``: for the bot, with
  ``DISCORD_IDENTITY_TOKEN`` as a bearer token. The linked user and groups, or
  404 (unlinked, or not refreshed for ``DISCORD_LINK_DAYS``).

Starting from the signed-in dashboard is the point: a link code the bot hands
out and you click could be sent to you by someone else, linking their Discord
account to your login. The ``state`` check closes the OAuth2 version of that.

Groups are copied from oauth2-proxy's headers when you link and again on every
``/api/me`` (each dashboard page load), so leaving the admin group in Keycloak
reaches the bot the next time you open the dashboard, and a link nobody has
refreshed for ``DISCORD_LINK_DAYS`` (default 30) stops working. Unlinking is
immediate.

Links live in ``/data-store/discord_links.json`` (``DISCORD_LINKS_PATH``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import json
import logging
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from .auth import Identity

log = logging.getLogger(__name__)

router = APIRouter(tags=["discord"])

DISCORD_API = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
STATE_COOKIE = "alpenglow_discord_state"
STATE_MAX_AGE = 600  # seconds to finish Discord's consent screen
SETTINGS_PAGE = "/settings/discord"
DISCORD_ID = re.compile(r"\d{5,25}")

_lock = asyncio.Lock()


# ── settings ────────────────────────────────────────────────────────────


def client_id() -> str:
    return os.environ.get("DISCORD_CLIENT_ID", "").strip()


def client_secret() -> str:
    return os.environ.get("DISCORD_CLIENT_SECRET", "").strip()


def redirect_uri() -> str:
    explicit = os.environ.get("DISCORD_REDIRECT_URI", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("DASHBOARD_PUBLIC_URL", "https://acbc.house").rstrip("/")
    return f"{base}/api/discord/callback"


def identity_token() -> str:
    return os.environ.get("DISCORD_IDENTITY_TOKEN", "").strip()


def link_days() -> int:
    try:
        return max(1, int(os.environ.get("DISCORD_LINK_DAYS", "30")))
    except ValueError:
        return 30


def configured() -> bool:
    return bool(client_id() and client_secret())


def links_path() -> Path:
    return Path(os.environ.get("DISCORD_LINKS_PATH", "/data-store/discord_links.json"))


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


# ── store ───────────────────────────────────────────────────────────────
# {discord_id: {"user", "groups", "discordName", "linkedAt", "refreshedAt"}}


def _read() -> dict[str, dict]:
    try:
        data = json.loads(links_path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("discord links: couldn't read %s", links_path())
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and DISCORD_ID.fullmatch(k)} if isinstance(data, dict) else {}


def _write(links: dict[str, dict]) -> None:
    path = links_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(links, indent=2, sort_keys=True))
    tmp.replace(path)


async def link(identity: Identity, discord_id: str, discord_name: str) -> None:
    """Link ``discord_id`` to ``identity``, replacing any other Discord account
    that user had linked (one each) and any login that Discord account had."""
    stamp = now().isoformat()
    async with _lock:
        links = {k: v for k, v in _read().items() if v.get("user") != identity.user and k != discord_id}
        links[discord_id] = {
            "user": identity.user, "groups": list(identity.groups), "discordName": discord_name[:100],
            "linkedAt": stamp, "refreshedAt": stamp,
        }
        _write(links)


async def unlink(identity: Identity, discord_id: str) -> bool:
    async with _lock:
        links = _read()
        if links.get(discord_id, {}).get("user") != identity.user:
            return False
        del links[discord_id]
        _write(links)
        return True


async def touch(identity: Identity) -> None:
    """Refresh the groups and timestamp of ``identity``'s link, if any. Called
    on /api/me, so on every dashboard page load."""
    links = _read()
    if not any(v.get("user") == identity.user for v in links.values()):
        return
    async with _lock:
        links = _read()
        for v in links.values():
            if v.get("user") == identity.user:
                v["groups"] = list(identity.groups)
                v["refreshedAt"] = now().isoformat()
        _write(links)


def current(discord_id: str) -> dict | None:
    """The link for ``discord_id`` if it exists and has been refreshed recently."""
    entry = _read().get(discord_id)
    if not entry:
        return None
    try:
        refreshed = dt.datetime.fromisoformat(entry["refreshedAt"])
    except (KeyError, TypeError, ValueError):
        return None
    if now() - refreshed > dt.timedelta(days=link_days()):
        return None
    return entry


def mine(identity: Identity) -> list[dict]:
    return [
        {"discordId": k, "discordName": v.get("discordName"), "linkedAt": v.get("linkedAt"),
         "refreshedAt": v.get("refreshedAt")}
        for k, v in _read().items() if v.get("user") == identity.user
    ]


# ── Discord OAuth2 ──────────────────────────────────────────────────────


async def discord_user(code: str) -> tuple[str, str]:
    """Swap an authorization code for the Discord user's (id, name). The
    access token is used for this one call and not kept."""
    async with httpx.AsyncClient(timeout=10) as client:
        tok = await client.post(
            f"{DISCORD_API}/oauth2/token",
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()},
            auth=(client_id(), client_secret()),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        tok.raise_for_status()
        access = tok.json()["access_token"]
        me = await client.get(f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {access}"})
        me.raise_for_status()
        body = me.json()
    discord_id = str(body["id"])
    if not DISCORD_ID.fullmatch(discord_id):
        raise ValueError("Discord returned an odd user id")
    return discord_id, str(body.get("global_name") or body.get("username") or discord_id)


def _back(**params: str) -> RedirectResponse:
    resp = RedirectResponse(f"{SETTINGS_PAGE}?{urlencode(params)}", status_code=303)
    resp.delete_cookie(STATE_COOKIE, path="/api/discord")
    return resp


# ── routes ──────────────────────────────────────────────────────────────


@router.get("/api/discord")
async def get_links(request: Request) -> dict:
    identity: Identity = request.state.identity
    return {"configured": configured(), "links": mine(identity), "linkDays": link_days(),
            "isAdmin": identity.is_admin}


@router.get("/api/discord/connect")
async def connect(request: Request) -> RedirectResponse:
    if not configured():
        raise HTTPException(409, "Discord linking isn't set up: DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET are needed")
    state = secrets.token_urlsafe(32)
    query = urlencode({
        "response_type": "code", "client_id": client_id(), "scope": "identify",
        "redirect_uri": redirect_uri(), "state": state, "prompt": "consent",
    })
    resp = RedirectResponse(f"{AUTHORIZE_URL}?{query}", status_code=303)
    # Lax, not Strict: Discord sends the browser back with a top-level GET,
    # which Strict would strip the cookie from.
    resp.set_cookie(
        STATE_COOKIE, state, max_age=STATE_MAX_AGE, httponly=True, samesite="lax",
        secure=os.environ.get("COOKIE_SECURE", "1") == "1", path="/api/discord",
    )
    return resp


@router.get("/api/discord/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
    identity: Identity = request.state.identity
    expected = request.cookies.get(STATE_COOKIE, "")
    if not expected or not state or not hmac.compare_digest(expected, state):
        log.warning("discord link for %s refused: state missing or mismatched", identity.user)
        return _back(error="That link attempt expired or didn't start here. Try Connect Discord again.")
    if error or not code:
        return _back(error="Discord didn't approve the link.")
    if not configured():
        return _back(error="Discord linking isn't set up.")
    try:
        discord_id, name = await discord_user(code)
    except (httpx.HTTPError, KeyError, ValueError) as err:
        log.warning("discord link for %s failed: %s", identity.user, err)
        return _back(error="Couldn't confirm your Discord account with Discord. Try again.")
    await link(identity, discord_id, name)
    log.info("discord: %s linked Discord account %s (%s)", identity.user, discord_id, name)
    return _back(linked=name)


@router.post("/api/discord/unlink")
async def post_unlink(request: Request) -> dict:
    identity: Identity = request.state.identity
    try:
        body = await request.json()
    except ValueError:
        body = None
    discord_id = body.get("discordId") if isinstance(body, dict) else None
    if not isinstance(discord_id, str) or not await unlink(identity, discord_id):
        raise HTTPException(404, "no such link")
    log.info("discord: %s unlinked Discord account %s", identity.user, discord_id)
    return {"links": mine(identity)}


@router.get("/internal/discord/identity/{discord_id}")
async def get_identity(discord_id: str, request: Request) -> dict:
    """For the bot: who a Discord user is here. Off (404) without
    ``DISCORD_IDENTITY_TOKEN``."""
    token = identity_token()
    if not token:
        raise HTTPException(404)
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
        raise HTTPException(401)
    entry = current(discord_id) if DISCORD_ID.fullmatch(discord_id) else None
    if entry is None:
        raise HTTPException(404, "not linked")
    identity = Identity(user=entry["user"], groups=list(entry.get("groups") or []))
    return {"user": identity.user, "groups": identity.groups, "isAdmin": identity.is_admin,
            "discordName": entry.get("discordName"), "refreshedAt": entry.get("refreshedAt")}
