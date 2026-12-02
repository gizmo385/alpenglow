"""Agents: the claude-dispatcher's agents and runs, passed through."""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

import pytest

from alpenglow_dashboard import agents as agents_mod

AGENT = {
    "name": "security",
    "description": "Assesses findings.",
    "tools": ["Read"],
    "egress": ["api.anthropic.com"],
    "model": None,
    "runtime": None,
    "custom_image": False,
    "limits": {"max_turns": 30, "timeout_minutes": 20, "memory": "2g", "cpus": 1.0, "runs_per_day": None,
               "max_concurrent": 1},
    "triggers": {"vikunja": {"projects": [5], "users": ["chris"]}},
    "output": {"vikunja": {"buckets": {"working": "Assessing", "replied": "Done"},
                           "verdicts": [{"name": "Act now", "color": "c62828"}]}},
    "week": {"runs": 1, "failed": 0, "cost_usd": 0.5},
    "runs_today": 1,
    "last_run": None,
}
RUN = {
    "id": "dcdeee175c3c", "profile": "security", "trigger": "vikunja.task.created", "task_id": 42,
    "title": "Servo", "requested_by": "chris", "status": "done", "created_at": "2026-12-02T06:29:00+00:00",
    "started_at": "2026-12-02T06:29:04+00:00", "finished_at": "2026-12-02T06:32:30+00:00", "turns": 14,
    "cost_usd": 0.61, "verdict": "Act now",
}


def test_mock_mode_serves_fixtures(client):
    body = client.get("/api/agents").json()
    assert body["enabled"] and {a["name"] for a in body["agents"]} == {"security", "upgrade"}
    assert all("result" not in r for r in body["runs"])
    assert {r["profile"] for r in client.get("/api/agents?agent=upgrade").json()["runs"]} == {"upgrade"}
    assert {r["status"] for r in client.get("/api/agents?status=failed").json()["runs"]} == {"failed"}
    one = client.get("/api/agents/runs/dcdeee175c3c").json()
    assert one["run"]["result"].startswith("Verdict: Waiting on upstream") and one["agent"]["name"] == "security"
    assert client.get("/api/agents/runs/nope").status_code == 404


@pytest.fixture()
def live(monkeypatch):
    """Real mode against a fake dispatcher; returns the paths it was asked for."""
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("CLAUDE_DISPATCHER_TOKEN", "t0k")
    monkeypatch.setenv("VIKUNJA_PUBLIC_URL", "https://board.example/")
    monkeypatch.setenv("SIGNOZ_PUBLIC_URL", "https://signoz.example")
    asked: list[tuple[str, dict | None]] = []

    async def fake_get(path, params=None):
        asked.append((path, params))
        if path == "/agents":
            return {"agents": [AGENT], "limits": {"jobs_per_day": 20, "max_concurrent": 1, "runs_today": 1}}
        if path == "/runs":
            return {"runs": [RUN]}
        if path == f"/runs/{RUN['id']}":
            return {**RUN, "result": "Verdict: Act now"}
        raise agents_mod.HTTPException(status_code=404)

    monkeypatch.setattr(agents_mod, "_get", fake_get)
    return asked


def test_agents_are_passed_through_in_camel_case(client, live):
    body = client.get("/api/agents?agent=security&status=done&limit=9999").json()
    assert body["enabled"] and body["signozUrl"] == "https://signoz.example"
    assert body["limits"] == {"jobsPerDay": 20, "maxConcurrent": 1, "runsToday": 1}
    assert body["agents"][0]["limits"]["timeoutMinutes"] == 20 and body["agents"][0]["week"]["costUsd"] == 0.5
    assert body["runs"][0]["costUsd"] == 0.61 and body["runs"][0]["taskId"] == 42
    assert ("/runs", {"limit": 500, "profile": "security", "status": "done"}) in live
    client.get("/api/agents?status=bogus")
    assert live[-1] == ("/runs", {"limit": 100})


def test_run_links_to_its_card_and_logs(client, live):
    body = client.get(f"/api/agents/runs/{RUN['id']}").json()
    assert body["run"]["result"] == "Verdict: Act now" and body["agent"]["name"] == "security"
    assert body["cardUrl"] == "https://board.example/tasks/42"
    url = urlparse(body["logsUrl"])
    assert (url.netloc, url.path) == ("signoz.example", "/logs/logs-explorer")
    q = parse_qs(url.query)
    assert "job.id = 'dcdeee175c3c'" in unquote(q["compositeQuery"][0])
    assert int(q["startTime"][0]) < int(q["endTime"][0])
    assert client.get("/api/agents/runs/../../etc").status_code == 404
    assert client.get("/api/agents/runs/ABC").status_code == 404  # not a run id; never sent on


def test_off_without_a_token(client, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.delenv("CLAUDE_DISPATCHER_TOKEN", raising=False)
    assert client.get("/api/agents").json() == {"enabled": False}
    assert client.get("/api/agents/runs/abc").json() == {"enabled": False}
