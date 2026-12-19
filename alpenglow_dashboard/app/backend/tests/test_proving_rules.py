"""The Proving rules page: proving/rules.yaml from the dashboard, and the
stack Settings and Files tabs' routes."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alpenglow_dashboard import proving, proving_rules

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "claude-dispatcher" / "app"))
from dispatcher.proving import rules as d_rules  # noqa: E402


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def post(client, url, body):
    token = client.get("/api/csrf").json()["token"]
    return client.post(url, json=body, headers={"X-CSRF-Token": token})


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "services"
    (root / "proving").mkdir(parents=True)
    shutil.copy(REPO / "proving" / "rules.yaml", root / "proving" / "rules.yaml")
    for name in ("audiobookshelf", "home_assistant"):
        (root / name).mkdir()
        (root / name / "compose.yaml").write_text("services: {}\n")
    (root / "versions.yaml").write_text("{}\n")
    git(root, "init", "-q")
    git(root, "-c", "user.name=t", "-c", "user.email=t@x", "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "init")
    monkeypatch.setenv("SERVICES_ROOT", str(root))
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("CLAUDE_DISPATCHER_TOKEN", "t0k")
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    return root


@pytest.fixture()
def brokers(monkeypatch, checkout):
    """Brokers that judge with the real rules loader."""
    told: list = []

    async def fake_call(method, path, params=None, body=None):
        told.append((method, path, body))
        if path == "/rules":
            return {"error": None, "grants": {"assistant": {"max_stacks": 3, "ttl_days": 7}}}
        if path == "/rules/validate":
            try:
                d_rules.parse(body["text"])
                return {"ok": True, "problems": []}
            except d_rules.RulesError as err:
                return {"ok": False, "problems": err.problems}
        return {"detail": "ok", "expires": (body or {}).get("expires")}

    monkeypatch.setattr(proving, "_call", fake_call)
    return told


def test_the_defaults_match_the_dispatchers():
    text = proving_rules.render(None, proving_rules.DEFAULTS)
    assert d_rules.parse(text) == d_rules.DEFAULT
    assert proving_rules.values_from((REPO / "proving" / "rules.yaml").read_text()) == proving_rules.DEFAULTS


def test_render_changes_only_what_changed_and_keeps_comments():
    text = (REPO / "proving" / "rules.yaml").read_text()
    values = proving_rules.values_from(text)
    values["build"]["timeout_minutes"] = 20
    values["links"]["never"] = [n for n in values["links"]["never"] if n != "redis"] + ["home_assistant"]
    new = proving_rules.render(text, values)
    assert "# Stopped when it prints nothing for this long." in new
    diff = proving_rules.patch_for(text, new)
    changed = [ln for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    assert "-  timeout_minutes: 15" in changed and "+  timeout_minutes: 20" in changed
    assert any("home_assistant" in ln for ln in changed) and len(changed) <= 6
    assert d_rules.parse(new).build_minutes == 20 and "redis" not in d_rules.parse(new).never_link
    assert proving_rules.changes(proving_rules.values_from(text), proving_rules.values_from(new)) == [
        {"label": "Build timeout (min)", "before": "15", "after": "20", "kind": "changed"},
        {"label": "Can't link to", "before": None, "after": "home_assistant", "kind": "added"},
        {"label": "Can't link to", "before": "redis", "after": None, "kind": "removed"},
    ]


def test_get_preview_and_save_to_the_server(client, checkout, brokers):
    got = client.get("/api/proving/rules").json()
    assert got["values"]["links"]["max_per_stack"] == 3 and got["grants"]["assistant"]["max_stacks"] == 3
    assert "audiobookshelf" in got["projects"] and "proving" not in got["projects"]
    values = got["values"]
    values["expiry"]["keep_files_days"] = 60
    pre = post(client, "/api/proving/rules/preview", {"values": values, "version": got["version"]}).json()
    assert pre["ok"] and pre["changes"][0]["label"] == "Keep files after takedown (days)"
    saved = post(client, "/api/proving/rules/save", {"values": values, "version": got["version"],
                                                     "sha256": pre["sha256"], "mode": "server"})
    assert saved.status_code == 200, saved.text
    assert "keep_files_days: 60" in (checkout / "proving" / "rules.yaml").read_text()
    assert "Proving: change the rules" in git(checkout, "log", "-1", "--format=%s")
    history = client.get("/api/proving/rules/history").json()["commits"]
    assert history[0]["subject"] == "Proving: change the rules"
    assert "+  keep_files_days: 60" in client.get(f"/api/proving/rules/history/{history[0]['commit']}").json()["patch"]
    # The old version is stale now.
    again = post(client, "/api/proving/rules/preview", {"values": values, "version": got["version"]})
    assert again.status_code == 409


def test_a_bad_value_is_refused_by_the_brokers(client, checkout, brokers):
    got = client.get("/api/proving/rules").json()
    values = got["values"]
    values["service"]["memory"] = "4g"  # over the max
    pre = post(client, "/api/proving/rules/preview", {"values": values, "version": got["version"]}).json()
    assert not pre["ok"] and "service.memory can't be more than service.max_memory" in pre["problems"]
    saved = post(client, "/api/proving/rules/save", {"values": values, "version": got["version"],
                                                     "sha256": pre["sha256"], "mode": "server"})
    assert saved.status_code == 422
    values["links"]["never"] = ["no way"]
    assert post(client, "/api/proving/rules/preview", {"values": values, "version": got["version"]}).status_code == 422


def test_stack_settings_routes_relay_who(client, checkout, brokers):
    assert post(client, "/api/proving/stacks/one/expiry", {"expires": 1_900_000_000}).json()["expires"] == 1_900_000_000
    assert post(client, "/api/proving/stacks/one/limits",
                {"services": {"web": {"memory": 1 << 30, "cpus": 1.5}}}).status_code == 200
    assert post(client, "/api/proving/stacks/one/link", {"target": "audiobookshelf", "port": 80}).status_code == 200
    assert post(client, "/api/proving/stacks/one/deploy", {"files": {"compose.yaml": "services: {}\n"}}).status_code == 200
    paths = [(m, p) for m, p, _ in brokers]
    assert ("POST", "/stacks/one/limits") in paths and ("POST", "/stacks/one/deploy") in paths
    sent = dict((p, b) for _, p, b in brokers)
    assert sent["/stacks/one/limits"]["services"] == {"web": {"memory": 1 << 30, "cpus": 1.5}}
    assert sent["/stacks/one/link"]["by"] and sent["/stacks/one/link"]["port"] == 80
    assert post(client, "/api/proving/stacks/one/link", {"target": "bad name", "port": 80}).status_code == 422
