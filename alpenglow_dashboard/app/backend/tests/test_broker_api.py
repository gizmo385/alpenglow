"""The updates broker's routes (broker_api.py): off without the token, the
token checked, and Update and Rebuild started as the person who allowed them."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alpenglow_dashboard import actions, builds
from alpenglow_dashboard.main import create_app

BUILD_SERVICES = Path(__file__).parent / "fixtures" / "build_services"

AUTH = {"Authorization": "Bearer s3cret"}


@pytest.fixture()
def client(monkeypatch, tmp_path) -> TestClient:
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("SERVICES_ROOT", str(BUILD_SERVICES))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("BROKERS_API_TOKEN", "s3cret")
    monkeypatch.delenv("DEV_NO_AUTH", raising=False)

    async def no_date(images):
        return None

    monkeypatch.setattr(builds, "_built_at", no_date)
    registries = (actions._BUSY, actions._SERVICE_LOCKS, builds._REBUILDING, builds._REBUILD_ERRORS)
    for registry in registries:
        registry.clear()
    actions._semaphore = None
    yield TestClient(create_app())
    for registry in registries:
        registry.clear()
    actions._semaphore = None


def test_off_without_a_token(client, monkeypatch):
    monkeypatch.delenv("BROKERS_API_TOKEN")
    assert client.get("/internal/brokers/builds", headers=AUTH).status_code == 404


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic s3cret"}])
def test_a_wrong_token_is_refused(client, headers):
    assert client.get("/internal/brokers/builds", headers=headers).status_code == 401


def test_builds(client):
    res = client.get("/internal/brokers/builds", headers=AUTH)
    assert res.status_code == 200
    assert [b["id"] for b in res.json()["builds"]] == ["caddy", "cve-scanner"]


def test_update_starts_as_the_person_who_allowed_it(client, monkeypatch):
    started = []

    async def fake_update_job(jobs, user):
        started.append((jobs, user))

    monkeypatch.setattr(actions, "_update_job", fake_update_job)
    res = client.post("/internal/brokers/services/caddy/update", headers=AUTH,
                      json={"by": "chris", "agent": "ops"})
    assert res.status_code == 200, res.text
    # caddy is guarded, and a person's yes on the call stands in for confirm.
    [(jobs, user)] = started
    assert jobs[0][0] == "caddy" and user == "chris (allowed for the ops agent)"
    # It's busy now: a second one is refused.
    again = client.post("/internal/brokers/services/caddy/update", headers=AUTH, json={"by": "chris", "agent": "ops"})
    assert again.status_code == 409


def test_rebuild(client, monkeypatch):
    started = []

    async def fake_rebuild_job(sid, services, action, user, job_id):
        started.append((sid, services, action, user))

    monkeypatch.setattr(builds, "_rebuild_job", fake_rebuild_job)
    res = client.post("/internal/brokers/services/cve-scanner/rebuild", headers=AUTH,
                      json={"by": "chris", "agent": "assistant", "noCache": True})
    assert res.status_code == 200, res.text
    assert started == [("cve-scanner", ["scanner"], "build-nocache", "chris (allowed for the assistant agent)")]
    status = client.get("/internal/brokers/services/cve-scanner/status", headers=AUTH).json()
    assert status["busy"] == "updating" and status["rebuilding"] == "nocache"
    assert status["audit"][0]["outcome"] == "accepted"


def test_restart(client, monkeypatch):
    started = []

    async def fake_run_job(sid, action, user, job_id):
        started.append((sid, action, user))

    monkeypatch.setattr(actions, "_run_job", fake_run_job)
    res = client.post("/internal/brokers/services/caddy/restart", headers=AUTH,
                      json={"by": "chris", "agent": "ops"})
    assert res.status_code == 200, res.text
    assert res.json()["jobId"].startswith("restart-caddy-")
    # caddy is guarded, and a person's yes on the call stands in for confirm.
    assert started == [("caddy", "restart", "chris (allowed for the ops agent)")]
    status = client.get("/internal/brokers/services/caddy/status", headers=AUTH).json()
    assert status["busy"] == "restarting" and status["audit"][0]["action"] == "restart"
    again = client.post("/internal/brokers/services/caddy/restart", headers=AUTH, json={"by": "chris", "agent": "ops"})
    assert again.status_code == 409
    assert client.post("/internal/brokers/services/nope/restart", headers=AUTH,
                       json={"by": "chris", "agent": "ops"}).status_code == 404


def test_unknown_service_and_bad_caller(client):
    assert client.post("/internal/brokers/services/nope/update", headers=AUTH,
                       json={"by": "chris", "agent": "ops"}).status_code == 404
    assert client.post("/internal/brokers/services/caddy/update", headers=AUTH,
                       json={"by": "chris\nfake line", "agent": "ops"}).status_code == 422
    assert client.post("/internal/brokers/services/glances/rebuild", headers=AUTH,
                       json={"by": "chris", "agent": "ops"}).status_code == 404
