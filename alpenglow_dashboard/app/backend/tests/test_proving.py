"""Proving stacks: the dispatcher's /proving routes, passed through."""

from __future__ import annotations

import httpx
import pytest

from alpenglow_dashboard import proving as proving_mod
from test_agents import csrf


def test_mock_mode_serves_fixtures(client):
    body = client.get("/api/proving").json()
    assert body["daemon"]["rootless"] and {s["name"] for s in body["stacks"]} >= {"paperless-trial"}
    assert body["stacks"][0]["services"][0]["exitCode"] == 0 and body["past"][0]["keptUntil"]
    one = client.get("/api/proving/stacks/paperless-trial").json()
    assert one["stack"]["owner"] == "agent:assistant" and one["ups"][0]["runId"]
    files = client.get("/api/proving/stacks/paperless-trial/files").json()
    assert files["files"][0]["path"] == "compose.yaml"
    assert "password authentication" in client.get("/api/proving/stacks/paperless-trial/logs?service=webserver").json()["text"]
    assert client.get("/api/proving/stacks/nope").status_code == 409
    assert client.get("/api/proving/stacks/Bad_Name").status_code == 404
    assert client.post("/api/proving/stacks/paperless-trial/explode", headers=csrf(client)).status_code == 404


@pytest.fixture()
def live(monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("CLAUDE_DISPATCHER_TOKEN", "t0k")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/down"):
            return httpx.Response(409, json={"detail": "there's no proving stack called gone"})
        if request.url.path == "/proving":
            return httpx.Response(200, json={"daemon": {"reachable": True}, "stacks": [], "past": [],
                                             "reaped_at": None, "limits": {}})
        return httpx.Response(200, json={"detail": "ok", "kept_until": "x"})

    real = httpx.AsyncClient

    def fake_client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(proving_mod.httpx, "AsyncClient", fake_client)
    return seen


def test_live_passes_through_with_who_did_it(client, live):
    body = client.get("/api/proving").json()
    assert body["enabled"] and body["reapedAt"] is None
    assert live[-1].headers["authorization"] == "Bearer t0k" and live[-1].url.path == "/proving"
    h = csrf(client)
    r = client.post("/api/proving/stacks/one/run-again", json={"snapshot": 3}, headers=h)
    assert r.status_code == 200 and r.json() == {"detail": "ok", "keptUntil": "x"}
    import json

    assert live[-1].url.path == "/proving/stacks/one/run-again"
    assert json.loads(live[-1].content) == {"by": "dev@localhost", "snapshot": 3}
    r = client.post("/api/proving/stacks/gone/down", headers=h)
    assert r.status_code == 409 and "no proving stack" in r.json()["detail"]
    client.get("/api/proving/stacks/one/logs?service=web&lines=9999")
    assert live[-1].url.params["lines"] == "300"


def test_without_a_token(client, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.delenv("CLAUDE_DISPATCHER_TOKEN", raising=False)
    assert client.get("/api/proving").json() == {"enabled": False}
