"""Discord account links: the OAuth2 flow, the state check, and the bot's
identity lookup."""

import base64
import datetime as dt
import json
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from alpenglow_dashboard import discord
from alpenglow_dashboard.main import create_app

SECRET = "test-proxy-secret"
BOT = {"Authorization": "Bearer bot-token"}


def proxied(user: str, groups: str = "/Admin") -> dict[str, str]:
    return {
        "Authorization": "Basic " + base64.b64encode(f"x:{SECRET}".encode()).decode(),
        "X-Forwarded-User": user,
        "X-Forwarded-Groups": groups,
    }


@pytest.fixture()
def client(monkeypatch, tmp_path) -> TestClient:
    monkeypatch.setenv("DEV_NO_AUTH", "0")
    monkeypatch.setenv("PROXY_AUTH_SECRET", SECRET)
    monkeypatch.setenv("ADMIN_GROUP", "Admin")
    monkeypatch.setenv("DISCORD_CLIENT_ID", "1234567")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "shh")
    monkeypatch.setenv("DISCORD_IDENTITY_TOKEN", "bot-token")
    monkeypatch.setenv("DISCORD_LINKS_PATH", str(tmp_path / "links.json"))
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://dash.example")

    async def fake_user(code: str):
        assert code == "good-code"
        return "111111111111111111", "Chris"

    monkeypatch.setattr(discord, "discord_user", fake_user)
    return TestClient(create_app(), follow_redirects=False)


def start(client, user="chris@acbc.house") -> str:
    resp = client.get("/api/discord/connect", headers=proxied(user))
    assert resp.status_code == 303
    url = urlparse(resp.headers["location"])
    q = parse_qs(url.query)
    assert url.netloc == "discord.com" and q["scope"] == ["identify"]
    assert q["redirect_uri"] == ["https://dash.example/api/discord/callback"]
    assert q["client_id"] == ["1234567"]
    return q["state"][0]


def test_link_lookup_and_unlink(client):
    state = start(client)
    resp = client.get(f"/api/discord/callback?code=good-code&state={state}", headers=proxied("chris@acbc.house"))
    assert resp.status_code == 303 and resp.headers["location"].startswith("/settings/discord?linked=Chris")

    who = client.get("/internal/discord/identity/111111111111111111", headers=BOT).json()
    assert who["user"] == "chris@acbc.house" and who["isAdmin"] is True and who["discordName"] == "Chris"

    mine = client.get("/api/discord", headers=proxied("chris@acbc.house")).json()
    assert mine["configured"] and [link["discordId"] for link in mine["links"]] == ["111111111111111111"]
    # Someone else can't see or remove it.
    assert client.get("/api/discord", headers=proxied("adam@acbc.house")).json()["links"] == []

    csrf = client.get("/api/csrf", headers=proxied("adam@acbc.house")).json()["token"]
    other = client.post("/api/discord/unlink", json={"discordId": "111111111111111111"},
                        headers={**proxied("adam@acbc.house"), "X-CSRF-Token": csrf})
    assert other.status_code == 404
    gone = client.post("/api/discord/unlink", json={"discordId": "111111111111111111"},
                       headers={**proxied("chris@acbc.house"), "X-CSRF-Token": csrf})
    assert gone.status_code == 200 and gone.json()["links"] == []
    assert client.get("/internal/discord/identity/111111111111111111", headers=BOT).status_code == 404


def test_callback_refuses_a_missing_or_wrong_state(client):
    start(client)
    # A callback someone else started (their state, not the one in this browser's cookie).
    resp = client.get("/api/discord/callback?code=good-code&state=attackers-state", headers=proxied("chris@acbc.house"))
    assert "error=" in resp.headers["location"]
    client.cookies.clear()
    resp = client.get("/api/discord/callback?code=good-code&state=whatever", headers=proxied("chris@acbc.house"))
    assert "error=" in resp.headers["location"]
    assert client.get("/internal/discord/identity/111111111111111111", headers=BOT).status_code == 404


def test_identity_needs_the_bot_token(client, monkeypatch):
    assert client.get("/internal/discord/identity/111111111111111111").status_code == 401
    assert client.get("/internal/discord/identity/111111111111111111",
                      headers={"Authorization": "Bearer nope"}).status_code == 401
    monkeypatch.delenv("DISCORD_IDENTITY_TOKEN")
    assert client.get("/internal/discord/identity/111111111111111111", headers=BOT).status_code == 404


def test_groups_refresh_on_page_load_and_stale_links_expire(client, tmp_path):
    state = start(client)
    client.get(f"/api/discord/callback?code=good-code&state={state}", headers=proxied("chris@acbc.house"))
    # Dropped from Admin in Keycloak: the next page load carries the new groups.
    client.get("/api/me", headers=proxied("chris@acbc.house", groups="/Users"))
    who = client.get("/internal/discord/identity/111111111111111111", headers=BOT).json()
    assert who["isAdmin"] is False

    path = tmp_path / "links.json"
    links = json.loads(path.read_text())
    links["111111111111111111"]["refreshedAt"] = (dt.datetime.now(dt.UTC) - dt.timedelta(days=31)).isoformat()
    path.write_text(json.dumps(links))
    assert client.get("/internal/discord/identity/111111111111111111", headers=BOT).status_code == 404


def test_relinking_replaces_the_old_account(client, monkeypatch):
    state = start(client)
    client.get(f"/api/discord/callback?code=good-code&state={state}", headers=proxied("chris@acbc.house"))

    async def second(code):
        return "222222222222222222", "Chris alt"

    monkeypatch.setattr(discord, "discord_user", second)
    state = start(client)
    client.get(f"/api/discord/callback?code=x&state={state}", headers=proxied("chris@acbc.house"))
    assert client.get("/internal/discord/identity/111111111111111111", headers=BOT).status_code == 404
    assert client.get("/internal/discord/identity/222222222222222222", headers=BOT).status_code == 200


def test_connect_without_settings(client, monkeypatch):
    monkeypatch.delenv("DISCORD_CLIENT_SECRET")
    assert client.get("/api/discord/connect", headers=proxied("chris@acbc.house")).status_code == 409
    assert client.get("/api/discord", headers=proxied("chris@acbc.house")).json()["configured"] is False
