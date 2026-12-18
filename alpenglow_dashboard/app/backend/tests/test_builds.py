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


# ── Dockerfile base images in the update queue ────────────────────────────────


def test_base_image_dirs(real_env):
    dirs = builds.base_image_dirs()
    assert dirs["anchore/syft"] == ["cve-scanner"]
    assert dirs["caddy"] == ["caddy"]


def test_services_built_from(real_env):
    assert builds.services_built_from("cve-scanner", ["anchore/syft"]) == ["scanner"]
    assert builds.services_built_from("cve-scanner", ["redis"]) == []
    assert builds.services_built_from("caddy", ["caddy"]) == ["caddy", "caddy-edge"]


def test_tracker_entry_for_a_base_image_matches_its_service(real_env):
    from alpenglow_dashboard.integrations import updates

    payload = {"services": [
        {"name": "Syft", "image": "anchore/syft:v1.57.2", "has_updates": True},
        {"name": "Redis", "image": "redis:8", "has_updates": True},
        {"name": "Nobody", "image": "someone/else:1", "has_updates": True},
    ]}
    matched, unmatched = updates._match_entries(payload)
    by_image = {e["image"]: e for e in matched["cve-scanner"]}
    assert set(by_image) == {"redis:8", "anchore/syft:v1.57.2"}
    assert by_image["anchore/syft:v1.57.2"]["_base_image"] is True
    assert "_base_image" not in by_image["redis:8"]
    assert unmatched == ["Nobody (someone/else:1)"]


async def test_update_of_a_base_image_rebuilds_then_pulls(real_env, monkeypatch):
    from alpenglow_dashboard import repin

    calls: list = []

    async def fake_run(cmd, timeout):
        calls.append(cmd[cmd.index("--project-directory") + 2:])
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    target = repin.Target(name="anchore/syft", current_tag="v1.57.2", current_version="v1.57.2",
                          latest_version="v1.58.0")
    ok, _ = await actions._deploy("cve-scanner", {"cve-scanner": [(target, "v1.58.0")]})
    assert ok
    # --pull: the new base is fetched, never a copy already here (a rebuilt
    # tag keeps its FROM line). The pull's own ``up -d`` recreates the rebuilt
    # container as well.
    assert calls == [["build", "--pull", "scanner"], ["pull"], ["up", "-d"]]


async def test_update_of_a_pulled_image_only_pulls(real_env, monkeypatch):
    from alpenglow_dashboard import repin

    calls: list = []

    async def fake_run(cmd, timeout):
        calls.append(cmd[cmd.index("--project-directory") + 2:])
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    target = repin.Target(name="redis", current_tag="8", current_version="8", latest_version="8.2")
    ok, _ = await actions._deploy("cve-scanner", {"cve-scanner": [(target, "8.2")]})
    assert ok and calls == [["pull"], ["up", "-d"]]


def test_a_dirs_own_built_image_matches_it(real_env):
    """The tracker follows caddy-caddy (an override maps it to caddyserver/caddy),
    which no compose file names: it's caddy's own build."""
    from alpenglow_dashboard.integrations import updates

    assert builds.built_image_dirs()["caddy-caddy"] == "caddy"
    payload = {"services": [{"name": "Caddy", "image": "caddy-caddy:latest", "has_updates": True,
                             "current_version": "v2.11.9", "latest_version": "v2.11.10"}]}
    matched, unmatched = updates._match_entries(payload)
    assert unmatched == []
    [entry] = matched["caddy"]
    assert entry["_built_image"] is True


@pytest.mark.parametrize("entry, pinned, why", [
    ({"image": "caddy:2.11.9", "_base_image": True, "latest_version": "2.11.10"}, False,
     "caddy's Dockerfile builds FROM caddy:2.11.9, which versions.yaml doesn't pin"),
    ({"image": "caddy:2.11.9", "_base_image": True, "latest_version": "2.11.10"}, True, None),
    ({"image": "caddy-caddy:latest", "_built_image": True, "latest_version": "v2.11.10"}, False,
     "caddy runs caddy-caddy:latest, built here from its Dockerfile, so Update can't move it to v2.11.10"),
    ({"image": "redis:8", "latest_version": "8.2"}, False, None),
])
def test_why_update_cant_move_an_image_built_here(entry, pinned, why):
    from alpenglow_dashboard import repin

    pins = {"caddy": {"name": "caddy", "tag": "2.11.9"}} if pinned else {}
    got = repin.blocked("caddy", entry, pins)
    assert (got is None) if why is None else got.startswith(why)
