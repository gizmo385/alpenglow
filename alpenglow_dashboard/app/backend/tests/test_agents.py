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
    "triggers": {"vikunja": {"projects": [5], "users": ["chris"]}, "manual": True},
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
    assert body["enabled"] and {a["name"] for a in body["agents"]} == {"security", "upgrade", "ops", "assistant"}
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

    async def fake_call(method, path, params=None, body=None):
        asked.append((path, params) if method == "GET" else (method, path, body))
        if method == "POST":
            if body.get("agent") == "busy":
                raise agents_mod.HTTPException(status_code=429, detail="daily limit of 3 busy jobs reached")
            return {"id": "abc123"}
        if path == f"/runs/{RUN['id']}/steps":
            return {"steps": [{"seq": 0, "at_ms": 0, "kind": "start", "tool": None, "text": "Started"}]}
        if path == "/agents":
            return {"agents": [AGENT], "limits": {"jobs_per_day": 20, "max_concurrent": 1, "runs_today": 1}}
        if path == "/runs":
            return {"runs": [RUN]}
        if path == f"/runs/{RUN['id']}":
            return {**RUN, "result": "Verdict: Act now"}
        if path == "/runs/5a1b2c3d4e02":
            return {**RUN, "id": "5a1b2c3d4e02", "session_id": "5e55a1b2c3d4", "result": "Done.", "changes": "diff"}
        if path == "/runs/5a1b2c3d4e02/steps":
            return {"steps": []}
        if path == "/sessions/5e55a1b2c3d4":
            return {"session": {"id": "5e55a1b2c3d4", "profile": "assistant"},
                    "runs": [{**RUN, "id": "5a1b2c3d4e01", "session_id": "5e55a1b2c3d4", "result": "Want me to?"}]}
        raise agents_mod.HTTPException(status_code=404)

    monkeypatch.setattr(agents_mod, "_call", fake_call)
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
    assert body["steps"] == [{"seq": 0, "atMs": 0, "kind": "start", "tool": None, "text": "Started"}]
    assert body["cardUrl"] == "https://board.example/tasks/42"
    url = urlparse(body["logsUrl"])
    assert (url.netloc, url.path) == ("signoz.example", "/logs/logs-explorer")
    q = parse_qs(url.query)
    assert "job.id = 'dcdeee175c3c'" in unquote(q["compositeQuery"][0])
    assert int(q["startTime"][0]) < int(q["endTime"][0])
    assert client.get("/api/agents/runs/../../etc").status_code == 404
    assert client.get("/api/agents/runs/ABC").status_code == 404  # not a run id; never sent on


def test_conversation_logs_link_covers_every_run(monkeypatch):
    monkeypatch.setenv("SIGNOZ_PUBLIC_URL", "https://signoz.example")
    from alpenglow_dashboard.agents import signoz_logs_link

    a = {"id": "aaa111", "created_at": "2026-01-01T10:00:00+00:00", "finished_at": "2026-01-01T10:05:00+00:00"}
    b = {"id": "bbb222", "created_at": "2026-01-01T11:00:00+00:00", "finished_at": "2026-01-01T11:05:00+00:00"}
    q = parse_qs(urlparse(signoz_logs_link(b, [a, b])).query)
    assert "job.id IN ('aaa111', 'bbb222')" in unquote(q["compositeQuery"][0])
    assert int(q["endTime"][0]) - int(q["startTime"][0]) == (65 + 10) * 60 * 1000


def test_off_without_a_token(client, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.delenv("CLAUDE_DISPATCHER_TOKEN", raising=False)
    assert client.get("/api/agents").json() == {"enabled": False}
    assert client.get("/api/agents/runs/abc").json() == {"enabled": False}


def csrf(client) -> dict:
    token = client.get("/api/csrf").json()["token"]
    return {"X-CSRF-Token": token}


def test_start_a_run(client, live):
    headers = csrf(client)
    resp = client.post("/api/agents/security/runs", json={"request": "Is Servo safe?"}, headers=headers)
    assert resp.status_code == 202 and resp.json() == {"id": "abc123"}
    assert live[-1] == ("POST", "/runs", {"agent": "security", "request": "Is Servo safe?", "requested_by": "dev@localhost"})
    refused = client.post("/api/agents/busy/runs", json={"request": "x"}, headers=headers)
    assert refused.status_code == 429 and "daily limit" in refused.json()["detail"]
    assert client.post("/api/agents/Bad Name/runs", json={"request": "x"}, headers=headers).status_code == 404
    assert client.post("/api/agents/security/runs", json={"request": "x"}).status_code == 403  # no CSRF token


def test_sessions_pass_through(client, live):
    headers = csrf(client)
    resp = client.post("/api/agents/assistant/runs", json={"request": "Yes please", "session": "5e55a1b2c3d4"},
                       headers=headers)
    assert resp.status_code == 202
    assert live[-1] == ("POST", "/runs", {"agent": "assistant", "request": "Yes please", "requested_by": "dev@localhost",
                                          "session": "5e55a1b2c3d4"})
    assert client.post("/api/agents/assistant/runs", json={"request": "x", "session": "../etc"},
                       headers=headers).status_code == 422
    body = client.get("/api/agents/runs/5a1b2c3d4e02").json()
    assert body["run"]["sessionId"] == "5e55a1b2c3d4" and body["run"]["changes"] == "diff"
    assert body["session"]["runs"][0]["result"] == "Want me to?"
    # Mock mode has a session too, for the screenshots.
    import os
    os.environ["MOCK_DATA"] = "1"
    try:
        one = client.get("/api/agents/runs/5a1b2c3d4e02").json()
    finally:
        os.environ["MOCK_DATA"] = "0"
    assert [r["id"] for r in one["session"]["runs"]] == ["5a1b2c3d4e01", "5a1b2c3d4e02", "5a1b2c3d4e03", "5a1b2c3d4e04"]
    assert one["run"]["changes"].startswith("diff --git") and one["agent"]["sessions"] is True


def test_approving_a_site_passes_through(client, live):
    headers = csrf(client)
    resp = client.post("/api/agents/sessions/5e55a1b2c3d4/sites", json={"host": "ghcr.io"}, headers=headers)
    assert resp.status_code == 200
    assert live[-1] == ("POST", "/sessions/5e55a1b2c3d4/sites",
                        {"host": "ghcr.io", "approved_by": "dev@localhost", "continue": False})
    client.post("/api/agents/sessions/5e55a1b2c3d4/sites", json={"host": "ghcr.io", "continue": True}, headers=headers)
    assert live[-1][2]["continue"] is True
    resp = client.post("/api/agents/sessions/5e55a1b2c3d4/sites/block", json={"host": "evil.example"}, headers=headers)
    assert resp.status_code == 200
    assert live[-1] == ("POST", "/sessions/5e55a1b2c3d4/sites/block",
                        {"host": "evil.example", "blocked_by": "dev@localhost"})
    assert client.post("/api/agents/sessions/5e55a1b2c3d4/sites/block", json={"host": "a.b"}).status_code == 403
    assert client.post("/api/agents/sessions/../x/sites", json={"host": "a.b"}, headers=headers).status_code in (404, 405)
    assert client.post("/api/agents/sessions/5e55a1b2c3d4/sites", json={"host": "ghcr.io"}).status_code == 403


def test_answering_a_permission_passes_through(client, live):
    headers = csrf(client)
    url = "/api/agents/sessions/5e55a1b2c3d4/permissions"
    resp = client.post(url, json={"kind": "site", "subject": "ghcr.io", "answer": "allow", "continue": True},
                       headers=headers)
    assert resp.status_code == 200
    assert live[-1] == ("POST", "/sessions/5e55a1b2c3d4/permissions",
                        {"kind": "site", "subject": "ghcr.io", "answer": "allow", "by": "dev@localhost",
                         "continue": True})
    client.post(url, json={"kind": "site", "subject": "evil.example", "answer": "block"}, headers=headers)
    assert live[-1][2] == {"kind": "site", "subject": "evil.example", "answer": "block", "by": "dev@localhost",
                           "continue": False}
    # Who answered is the signed-in user, whatever the body says.
    client.post(url, json={"kind": "site", "subject": "a.b", "answer": "allow", "by": "someone"}, headers=headers)
    assert live[-1][2]["by"] == "dev@localhost"
    assert client.post(url, json={"kind": "site", "subject": "a.b", "answer": "maybe"}, headers=headers).status_code == 422
    assert client.post(url, json={"kind": "site", "subject": "a.b", "answer": "allow"}).status_code == 403
    assert client.post("/api/agents/sessions/nope/permissions",
                       json={"kind": "site", "subject": "a.b", "answer": "allow"}, headers=headers).status_code == 404


def test_asking_for_a_newer_repo_copy_passes_through(client, live):
    headers = csrf(client)
    resp = client.post("/api/agents/sessions/5e55a1b2c3d4/update-repo", json={}, headers=headers)
    assert resp.status_code == 200
    assert live[-1] == ("POST", "/sessions/5e55a1b2c3d4/update-repo", {"requested_by": "dev@localhost"})
    assert client.post("/api/agents/sessions/5e55a1b2c3d4/update-repo", json={}).status_code == 403
    assert client.post("/api/agents/sessions/nope/update-repo", json={}, headers=headers).status_code == 404


def test_opening_a_pull_request_passes_through(client, live):
    headers = csrf(client)
    resp = client.post("/api/agents/sessions/5e55a1b2c3d4/pull-request", json={}, headers=headers)
    assert resp.status_code == 200
    # Blank title and description: the dispatcher writes them from what was asked.
    assert live[-1] == ("POST", "/sessions/5e55a1b2c3d4/pull-request",
                        {"requested_by": "dev@localhost", "title": None, "description": None, "link": None})
    assert client.post("/api/agents/sessions/5e55a1b2c3d4/pull-request", json={}).status_code == 403
