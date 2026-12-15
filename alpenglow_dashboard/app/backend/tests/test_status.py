"""GET /status: the read-only summary for widgets and scripts (status.py)."""

import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from alpenglow_dashboard import mock, models, status
from alpenglow_dashboard.main import create_app
from alpenglow_dashboard.security import _mock_summary

COMPOSE = Path(__file__).resolve().parents[3] / "compose.yaml"


def test_serves_the_contract(client):
    resp = client.get("/status")
    assert resp.status_code == 200
    body = models.Status.model_validate(resp.json())
    assert body.version == 1
    assert body.host
    assert body.health.services.total > 0


def test_agrees_with_the_pages(client):
    body = client.get("/status").json()
    security = client.get("/api/security").json()
    updates = client.get("/api/updates").json()
    assert body["security"]["counts"] == security["counts"]
    assert [s["id"] for s in body["security"]["services"]] == [s["id"] for s in security["services"]]
    pending = [u for u in updates["services"] if not u["updated"]]
    assert body["updates"]["count"] == len({u["id"] for u in pending})
    assert len(body["updates"]["services"]) == len(pending)


def test_reasons_are_claudes_stored_sentence(client):
    rows = {s["id"]: s for s in client.get("/status").json()["security"]["services"]}
    assert rows["freshrss"]["verdict"] == "Act now"
    assert rows["freshrss"]["reason"].startswith("The known-exploited Brotli decoder bug")
    assert rows["freshrss"]["url"].endswith("/services/freshrss")
    assert rows["immich"]["verdict"] == "Waiting for assessment"
    assert rows["immich"]["reason"] is None


def test_needs_no_identity(monkeypatch):
    """Outside /api: the middleware asks for nothing. Caddy is the gate."""
    monkeypatch.setenv("DEV_NO_AUTH", "0")
    monkeypatch.setenv("PROXY_AUTH_SECRET", "secret")
    strict = TestClient(create_app())
    assert strict.get("/api/security").status_code == 401
    assert strict.get("/status").status_code == 200


def test_is_read_only(client):
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/status").status_code == 405


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_leaves_out_findings_and_cards(client):
    body = client.get("/status").json()
    assert not {"findings", "open_findings", "aliases", "package", "cardUrl", "securityCardUrl",
                "changelogUrl", "updateError"} & _keys(body)
    text = json.dumps(body)
    assert "CVE-" not in text and "GHSA-" not in text


def test_drops_rows_already_updated():
    updates = mock.mock_updates()
    first = updates.services[0]
    updates.services[0] = first.model_copy(update={"updated": True})
    built = status.build(mock.mock_overview(), _mock_summary(), updates)
    ids = [u.id for u in built.updates.services]
    assert len(ids) == len(updates.services) - 1


def test_tracker_down_is_said():
    updates = models.Updates(services=[], lastUpdated=None, refreshing=False, trackerUnavailable=True)
    built = status.build(mock.mock_overview(), _mock_summary(), updates)
    assert built.updates.trackerAvailable is False
    assert built.updates.count == 0


@pytest.mark.skipif(not COMPOSE.is_file(), reason="service compose.yaml not in this checkout")
def test_caddy_routes_it_from_the_tailnet_only():
    labels = yaml.safe_load(COMPOSE.read_text())["services"]["dashboard"]["labels"]
    assert labels["caddy"] == "acbc.house"  # :443 only; the public sites are :10443
    assert labels["caddy.@status.path"] == "/status"
    assert labels["caddy.@status.remote_ip"] == "100.64.0.0/10"
    assert labels["caddy.handle"] == "@status"
    assert not any("10443" in str(v) for v in labels.values())
