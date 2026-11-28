"""Custom builds (builds.py): the scan, the FROM parser and the rebuild route."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alpenglow_dashboard import actions, builds
from alpenglow_dashboard.main import create_app

BUILD_SERVICES = Path(__file__).parent / "fixtures" / "build_services"


@pytest.fixture()
def real_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("DEV_NO_AUTH", "1")
    monkeypatch.setenv("COOKIE_SECURE", "0")
    monkeypatch.setenv("SERVICES_ROOT", str(BUILD_SERVICES))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))

    async def no_date(images):
        return None

    monkeypatch.setattr(builds, "_built_at", no_date)
    for registry in (actions._BUSY, actions._SERVICE_LOCKS, builds._REBUILDING, builds._REBUILD_ERRORS):
        registry.clear()
    actions._semaphore = None
    yield tmp_path
    for registry in (actions._BUSY, actions._SERVICE_LOCKS, builds._REBUILDING, builds._REBUILD_ERRORS):
        registry.clear()
    actions._semaphore = None


@pytest.fixture()
def client(real_env) -> TestClient:
    return TestClient(create_app())


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}


def test_dockerfile_bases_skips_stages_and_flags():
    assert builds.dockerfile_bases(BUILD_SERVICES / "cve-scanner" / "app" / "Dockerfile") == [
        "anchore/syft:v1.57.2", "anchore/grype:v0.122.1", "python:3.13-slim",
    ]
    assert builds.dockerfile_bases(BUILD_SERVICES / "caddy" / "Dockerfile") == [
        "caddy:2.11.9-builder", "caddy:2.11.9",
    ]


def test_dockerfile_bases_missing_file(tmp_path):
    assert builds.dockerfile_bases(tmp_path / "Dockerfile") == []


def test_lists_only_built_services(client):
    res = client.get("/api/builds").json()["builds"]
    assert [b["id"] for b in res] == ["caddy", "cve-scanner"]
    caddy, scanner = res
    assert caddy["services"] == ["caddy", "caddy-edge"]
    assert caddy["context"] == "."
    assert scanner["services"] == ["scanner"]  # not the pulled redis
    assert scanner["context"] == "./app"
    assert scanner["bases"][-1] == "python:3.13-slim"


def test_image_name_defaults_to_project_service():
    from alpenglow_dashboard import inventory

    repo = inventory.scan_repo(BUILD_SERVICES)["caddy"]
    assert builds._image_name(repo, "caddy", {"build": "."}) == "caddy-caddy"
    assert builds._image_name(repo, "caddy", {"build": ".", "image": "me/caddy"}) == "me/caddy"


@pytest.mark.parametrize("no_cache,build_args", [
    (False, ["build", "scanner"]),
    (True, ["build", "--pull", "--no-cache", "scanner"]),
])
def test_rebuild_runs_build_then_up_for_built_services(client, monkeypatch, no_cache, build_args):
    calls: list = []

    async def fake_run(cmd, timeout):
        calls.append(cmd)
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    res = client.post("/api/builds/cve-scanner/rebuild", json={"noCache": no_cache}, headers=_csrf(client))
    assert res.status_code == 200 and res.json()["accepted"]
    assert [c[c.index("--project-directory") + 2:] for c in calls] == [build_args, ["up", "-d", "scanner"]]
    assert "cve-scanner" not in builds._REBUILDING
    assert "cve-scanner" not in actions._BUSY


def test_failed_rebuild_is_reported(client, monkeypatch):
    async def fake_run(cmd, timeout):
        return 1, "failed to solve: python:3.13-slim: not found"

    monkeypatch.setattr(actions, "_run", fake_run)
    client.post("/api/builds/cve-scanner/rebuild", json={}, headers=_csrf(client))
    build = next(b for b in client.get("/api/builds").json()["builds"] if b["id"] == "cve-scanner")
    assert "not found" in build["rebuildError"]
    assert build["rebuilding"] is None


def test_guarded_service_needs_confirm(client, monkeypatch):
    async def fake_run(cmd, timeout):
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    res = client.post("/api/builds/caddy/rebuild", json={}, headers=_csrf(client))
    assert res.status_code == 409 and "confirm" in res.json()["detail"]
    res = client.post("/api/builds/caddy/rebuild", json={"confirm": True}, headers=_csrf(client))
    assert res.status_code == 200


def test_pulled_service_cannot_be_rebuilt(client):
    res = client.post("/api/builds/glances/rebuild", json={}, headers=_csrf(client))
    assert res.status_code == 404


def test_rebuild_rejected_while_busy(client):
    actions._BUSY["cve-scanner"] = "updating"
    res = client.post("/api/builds/cve-scanner/rebuild", json={}, headers=_csrf(client))
    assert res.status_code == 409
