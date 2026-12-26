"""The agent editor: agent.yaml and prompt.md from the dashboard."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alpenglow_dashboard import agent_edit, agents

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "claude-dispatcher" / "app"))
from dispatcher import config as d_config  # noqa: E402
from dispatcher import editing as d_editing  # noqa: E402


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def post(client, url, body):
    token = client.get("/api/csrf").json()["token"]
    return client.post(url, json=body, headers={"X-CSRF-Token": token})


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "services"
    shutil.copytree(REPO / "claude-dispatcher" / "agents", root / "claude-dispatcher" / "agents")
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
def dispatcher(monkeypatch, checkout):
    """A dispatcher that judges with its real loader, on the test checkout."""
    told: list = []
    agents_dir = checkout / "claude-dispatcher" / "agents"

    async def fake_call(method, path, params=None, body=None):
        told.append((method, path, body))
        if path == "/agents/catalogue":
            return d_editing.catalogue()
        if path == "/agents/validate":
            profile, why = d_editing.validate(agents_dir, body["name"], body["files"])
            cur = d_config.load(agents_dir).profiles.get(body["name"])
            return {"ok": profile is not None, "error": why,
                    "permissions": d_editing.permissions(profile) if profile else None,
                    "current": d_editing.permissions(cur) if cur else []}
        if path == "/agents/reload":
            d_config.load(agents_dir)  # must still load
            return {"changed": [], "brokers": {"ok": True, "detail": None}}
        if path == "/agents/pull-request":
            return {"number": 9, "url": "https://github.com/gizmo385/alpenglow/pull/9", "branch": "claude/agent-x"}
        raise AssertionError(path)

    monkeypatch.setattr(agents, "_call", fake_call)
    return told


def edit(client, name, change):
    d = client.get(f"/api/agents/{name}/definition").json()
    spec = d["spec"]
    change(spec)
    prev = post(client, f"/api/agents/{name}/preview", {"spec": spec, "version": d["version"]})
    assert prev.status_code == 200, prev.text
    return d, spec, prev.json()


def test_unchanged_form_changes_nothing(checkout):
    for name in ("assistant", "ops", "security", "upgrade"):
        files = agent_edit.read_files(name)
        spec = agent_edit.spec_from(files["agent.yaml"], files["prompt.md"])
        assert agent_edit.render(files["agent.yaml"], spec) == files["agent.yaml"]


def test_a_change_keeps_comments_and_only_moves_its_lines(client, checkout, dispatcher):
    def change(spec):
        spec["egress"].append("pypi.org")
        spec["brokers"]["uptime"]["allow"].remove("delete_monitor")
        spec["brokers"]["uptime"]["approve"].remove("delete_monitor")

    _, _, prev = edit(client, "assistant", change)
    assert prev["ok"] and not prev["error"]
    [d] = prev["diffs"]
    assert d["file"] == "agent.yaml" and (d["added"], d["removed"]) == (3, 2)
    assert "+  - pypi.org" in d["patch"]
    assert "# release notes, issues, other projects' code" in prev["files"]["agent.yaml"]
    rows = {r["key"]: r for r in prev["permissions"]}
    assert rows["site: pypi.org"]["change"] == "added" and rows["site: pypi.org"]["after"] == "Allowed"
    assert rows["uptime.delete_monitor"] == {"key": "uptime.delete_monitor", "before": "Ask each time",
                                             "after": None, "change": "removed"}
    assert len(rows) == 2


def test_the_dispatchers_refusal_comes_through(client, checkout, dispatcher):
    def change(spec):
        spec["tools"].append("WebFetch")  # ops reads logs without asking

    _, _, prev = edit(client, "ops", change)
    assert not prev["ok"] and "WebFetch" in prev["error"] and prev["permissions"] == []


def test_saving_commits_and_reloads(client, checkout, dispatcher):
    def change(spec):
        spec["limits"]["max_turns"] = 50
        spec["prompt"] += "\nOne more line.\n"

    d, spec, prev = edit(client, "ops", change)
    assert {x["file"] for x in prev["diffs"]} == {"agent.yaml", "prompt.md"}
    resp = post(client, "/api/agents/ops/save", {"spec": spec, "version": d["version"], "sha256": prev["sha256"],
                                                 "message": "Agents: ops gets 50 turns", "mode": "server"})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["mode"] == "server" and len(out["commit"]) == 40
    log = git(checkout, "log", "-1", "--format=%an|%s%n%b")
    assert log.startswith("dev@localhost|Agents: ops gets 50 turns") and "agent editor" in log
    assert git(checkout, "status", "--porcelain") == ""
    assert "max_turns: 50" in (checkout / "claude-dispatcher/agents/ops/agent.yaml").read_text()
    assert ("POST", "/agents/reload", None) in dispatcher
    history = client.get("/api/agents/ops/history").json()["commits"]
    assert history[0]["subject"] == "Agents: ops gets 50 turns" and history[0]["added"] >= 2
    diff = client.get(f"/api/agents/ops/history/{history[0]['commit']}").json()["patch"]
    assert "max_turns: 50" in diff


def test_a_stale_or_different_change_is_refused(client, checkout, dispatcher):
    def change(spec):
        spec["description"] = "Changed."

    d, spec, prev = edit(client, "ops", change)
    other = dict(spec, description="Something else.")
    resp = post(client, "/api/agents/ops/save", {"spec": other, "version": d["version"], "sha256": prev["sha256"]})
    assert resp.status_code == 409 and "reviewed" in resp.json()["detail"]
    # Someone else saved meanwhile.
    path = checkout / "claude-dispatcher/agents/ops/prompt.md"
    path.write_text(path.read_text() + "x\n")
    resp = post(client, "/api/agents/ops/save", {"spec": spec, "version": d["version"], "sha256": prev["sha256"]})
    assert resp.status_code == 409 and "changed on the server" in resp.json()["detail"]


def test_an_invalid_agent_is_never_saved(client, checkout, dispatcher):
    def change(spec):
        # A monitor on any URL beside free reads of logs: the loader refuses it.
        spec["brokers"]["uptime"] = {"allow": ["monitors", "monitor", "add_monitor"], "approve": ["add_monitor"]}

    d, spec, prev = edit(client, "ops", change)
    assert not prev["ok"]
    resp = post(client, "/api/agents/ops/save", {"spec": spec, "version": d["version"], "sha256": prev["sha256"]})
    assert resp.status_code == 422 and "wouldn't load" in resp.json()["detail"]
    assert git(checkout, "status", "--porcelain") == ""


def test_a_pull_request_instead(client, checkout, dispatcher):
    def change(spec):
        spec["description"] = "Changed."

    d, spec, prev = edit(client, "ops", change)
    resp = post(client, "/api/agents/ops/save", {"spec": spec, "version": d["version"], "sha256": prev["sha256"],
                                                 "message": "Agents: reword ops", "mode": "pr"}).json()
    assert resp["pullRequest"]["number"] == 9
    [(_, _, body)] = [c for c in dispatcher if c[1] == "/agents/pull-request"]
    assert body["title"] == "Agents: reword ops" and body["requested_by"] == "dev@localhost"
    assert git(checkout, "status", "--porcelain") == "" and "Changed." not in (
        checkout / "claude-dispatcher/agents/ops/agent.yaml").read_text()


def test_a_new_agent(client, checkout, dispatcher):
    d = client.get("/api/agents/notes/definition").json()
    assert not d["exists"] and d["version"] == "new" and d["spec"]["manual"]
    spec = d["spec"]
    spec["description"] = "Keeps notes."
    prev = post(client, "/api/agents/notes/preview", {"spec": spec, "version": "new"}).json()
    assert prev["ok"], prev["error"]
    assert {x["file"] for x in prev["diffs"]} == {"agent.yaml", "prompt.md"}
    assert {r["key"] for r in prev["permissions"]} >= {"tool: Read", "start: Run button"}
    resp = post(client, "/api/agents/notes/save", {"spec": spec, "version": "new", "sha256": prev["sha256"]})
    assert resp.status_code == 200, resp.text
    assert (checkout / "claude-dispatcher/agents/notes/agent.yaml").is_file()


def test_names_are_checked(client, checkout, dispatcher):
    assert client.get("/api/agents/..%2Fx/definition").status_code == 404
    assert client.get("/api/agents/Bad/definition").status_code == 404


def test_apply_to_server_refuses_agent_definitions(client, checkout, dispatcher, monkeypatch):
    from alpenglow_dashboard import agent_apply

    files = agent_edit.read_files("ops")
    new = files["agent.yaml"].replace("tools: [Read, Grep, Glob]", "tools: [Read, Grep, Glob, Bash]")
    patch = agent_edit.patch_for("ops", files, {"agent.yaml": new, "prompt.md": files["prompt.md"]})
    parsed = agent_apply.parse(patch)
    assert agent_apply.agent_definitions(parsed) == ["ops"]
    assert "agent editor" in agent_apply.definition_problems(parsed)[0]


def _new_file(path: str) -> str:
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n"


def test_apply_to_server_refuses_the_sandbox_and_shared_agent_files():
    from alpenglow_dashboard import agent_apply

    for path in ("claude-dispatcher/agents/mcp-servers.yaml", "claude-dispatcher/agents/defaults.yaml",
                 "claude-dispatcher/agents/ops/image/Dockerfile", "claude-dispatcher/app/dispatcher/config.py",
                 "claude-dispatcher/egress/egress-proxy.js", "claude-dispatcher/compose.yaml",
                 "docker-proxy/profiles.yaml"):
        parsed = agent_apply.parse(_new_file(path))
        assert agent_apply.agent_definitions(parsed) == [], path
        found = agent_apply.definition_problems(parsed)
        assert len(found) == 1 and "pull request" in found[0] and path in found[0], path
    assert agent_apply.definition_problems(agent_apply.parse(_new_file("immich/compose.yaml"))) == []


def test_a_conversations_change_opens_in_the_editor(client, checkout, monkeypatch):
    files = agent_edit.read_files("ops")
    new = files["agent.yaml"].replace("allow: [monitors, monitor]", "allow: [monitors]")
    patch = agent_edit.patch_for("ops", files, {"agent.yaml": new, "prompt.md": files["prompt.md"]})
    patch += "diff --git a/docs/x.md b/docs/x.md\nnew file mode 100644\n--- /dev/null\n+++ b/docs/x.md\n@@ -0,0 +1 @@\n+x\n"

    async def fake_call(method, path, params=None, body=None):
        assert path == "/sessions/0123456789ab/patch"
        return {"patch": patch}

    monkeypatch.setattr(agents, "_call", fake_call)
    out = client.get("/api/agents/sessions/0123456789ab/agent-files?name=ops").json()
    assert out["files"]["agent.yaml"] == new and out["spec"]["brokers"]["uptime"]["allow"] == ["monitors"]
    assert client.get("/api/agents/sessions/0123456789ab/agent-files?name=assistant").status_code == 404


def test_switch_only_upgrade_to_litellm_and_back(client, checkout, dispatcher):
    def select(spec):
        spec.update(provider="litellm", model="chatgpt/gpt-6.2-sol", backgroundModel="qwen3:4b",
                    models=["chatgpt/gpt-6.1-terra"])

    d, spec, prev = edit(client, "upgrade", select)
    assert prev["ok"] and any(p["key"] == "model provider" for p in prev["permissions"])
    response = post(client, "/api/agents/upgrade/save", {
        "spec": spec, "version": d["version"], "sha256": prev["sha256"], "mode": "server",
    })
    assert response.status_code == 200, response.text
    profiles = d_config.load(checkout / "claude-dispatcher/agents").profiles
    assert profiles["upgrade"].provider == "litellm"
    assert profiles["upgrade"].model == "chatgpt/gpt-6.2-sol"
    assert profiles["upgrade"].background_model == "qwen3:4b"
    assert all(p.provider == "anthropic" for name, p in profiles.items() if name != "upgrade")

    def restore(spec):
        assert spec["provider"] == "litellm" and spec["backgroundModel"] == "qwen3:4b"
        spec.update(provider="anthropic", model=None, backgroundModel=None, models=["sonnet", "opus", "haiku"])

    _, _, prev = edit(client, "upgrade", restore)
    assert prev["ok"]
    assert "background_model:" not in prev["files"]["agent.yaml"]
    assert "provider:" not in prev["files"]["agent.yaml"]
