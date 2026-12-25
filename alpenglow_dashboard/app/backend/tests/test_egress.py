"""Exercise the service tab and agent against the same temporary checkout."""
import json
from pathlib import Path
import shutil

import pytest


AUTH = {"Authorization": "Bearer test-broker"}
PATH = "/api/services/feeds/egress"
INTERNAL = "/internal/brokers/egress"


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("SERVICES_ROOT", str(tmp_path))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("BROKERS_API_TOKEN", "test-broker")
    folder = tmp_path / "egress-gateway"
    (folder / "state/policy").mkdir(parents=True)
    (folder / "state/history").mkdir()
    src = Path(__file__).resolve().parents[4] / "egress-gateway"
    shutil.copyfile(src / "egress", folder / "egress")
    (folder / "egress.yaml").write_text("block: 172.31.0.0/16\nservices:\n  reader: {mode: watch, subnet: 172.31.1.0/24}\n")
    (folder / "state/policy/gateway.json").write_text(json.dumps({"services": {
        "reader": {"mode": "watch", "subnet": "172.31.1.0/24", "sites": []}}}))
    (folder / "state/history/seen.json").write_text(json.dumps({
        "reader": {"example.org": {"count": 3, "last": "2026-12-25T10:00:00Z"}}}))
    (tmp_path / "feeds").mkdir()
    (tmp_path / "feeds/compose.yaml").write_text("""
services:
  sidecar:
    image: example
  reader:
    image: example
    volumes:
      - type: bind
        source: /run/egress-firewall/block-172.31.0.0-16.ready
        target: /run/egress-firewall.ready
        read_only: true
        bind: {create_host_path: false}
    networks:
      egress-reader: {gw_priority: 10}
networks:
  egress-reader:
    name: egress-reader
    ipam:
      config: [{subnet: 172.31.1.0/24}]
""")
    return tmp_path


def test_roundtrip(checkout, client):
    headers = {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}
    response = client.get(PATH)
    assert response.status_code == 200, response.text
    members = {item["name"]: item["policy"] for item in response.json()["services"]}
    assert members["sidecar"] is None
    assert members["reader"]["observed"]["recent"]["example.org"]["count"] == 3
    edit = {"service": "reader", "op": "add_site", "site": "example.org"}
    assert client.post(PATH, json=edit).status_code == 403
    assert client.post(PATH, json=edit, headers=headers).status_code == 200
    assert client.post(INTERNAL, json={"op": "list_services"}, headers=AUTH).json()["result"] == ["reader"]
    policy = client.post(INTERNAL, json={"op": "get_policy", "service": "reader"}, headers=AUTH)
    assert policy.json()["result"]["sites"] == ["example.org"]
    change = {"op": "set_mode", "mode": "listed", "service": "reader", "by": "chris", "agent": "assistant"}
    assert client.post(INTERNAL, json=change, headers=AUTH).status_code == 200
    assert client.get(PATH).json()["services"][1]["policy"]["mode"] == "listed"
    assert "allowed for the assistant agent" in (checkout / "audit.jsonl").read_text()


def test_boundaries(checkout, client):
    headers = {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}
    assert client.get("/api/services/missing/egress").status_code == 404
    assert client.post(PATH, json={"service": "other", "op": "detach"}, headers=headers).status_code == 404
    assert client.post(PATH, json={"service": "sidecar", "op": "enroll"}, headers=headers).status_code == 409
    assert client.post(INTERNAL, json={"op": "list_services"}).status_code == 401
    for op in ("enroll", "detach", "detail"):
        assert client.post(INTERNAL, json={"op": op, "service": "reader"}, headers=AUTH).status_code == 422
    mode = {"op": "set_mode", "mode": "watch", "service": "reader"}
    assert client.post(INTERNAL, json=mode, headers=AUTH).status_code == 422
    assert client.post(INTERNAL, json={**mode, "service": "sidecar", "by": "chris", "agent": "assistant"},
                       headers=AUTH).status_code == 409
