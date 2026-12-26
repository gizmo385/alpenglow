"""The agent editor's side of the dispatcher (dispatcher/editing.py and the
/agents/* routes the dashboard calls)."""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from dispatcher import config, editing
from dispatcher.gateway import Gateway
from dispatcher.main import create_app

from test_dispatcher import SECRET, make

REPO_AGENTS = Path(__file__).resolve().parents[2] / "agents"
AUTH = {"Authorization": "Bearer t0k"}


def files_of(name: str) -> dict[str, str]:
    folder = REPO_AGENTS / name
    return {f: (folder / f).read_text() for f in ("agent.yaml", "prompt.md")}


def test_validate_accepts_the_agents_as_they_are():
    for name in ("assistant", "ops", "security", "upgrade"):
        profile, why = editing.validate(REPO_AGENTS, name, files_of(name))
        assert why is None and profile is not None and profile.name == name


def test_validate_refuses_what_the_loader_refuses():
    f = files_of("ops")
    # A free private read with web access: the loader's broker rule.
    f["agent.yaml"] = f["agent.yaml"].replace("tools: [Read, Grep, Glob]", "tools: [Read, Grep, Glob, WebSearch]")
    profile, why = editing.validate(REPO_AGENTS, "ops", f)
    assert profile is None and "WebSearch" in why
    # A write tool that doesn't ask.
    f = files_of("assistant")
    f["agent.yaml"] = f["agent.yaml"].replace(
        "approve: [add_monitor, edit_monitor, pause_monitor, resume_monitor, delete_monitor]",
        "approve: [add_monitor, edit_monitor, pause_monitor, resume_monitor]")
    profile, why = editing.validate(REPO_AGENTS, "assistant", f)
    assert profile is None and "delete_monitor" in why


def test_validate_checks_clashes_with_other_agents_and_names():
    yaml_text = "description: x\ntriggers:\n  vikunja:\n    projects: [5]\n"
    profile, why = editing.validate(REPO_AGENTS, "newbie", {"agent.yaml": yaml_text})
    assert profile is None and "project 5" in why
    assert editing.validate(REPO_AGENTS, "Bad Name", {"agent.yaml": "description: x\n"})[1]
    assert "only agent.yaml" in editing.validate(REPO_AGENTS, "x", {"agent.yaml": "", "image/Dockerfile": ""})[1]
    profile, why = editing.validate(REPO_AGENTS, "newbie", {"agent.yaml": "description: x\ntools: [Read]\n"})
    assert why is None and profile.allowed_tools == ("Read",)


def test_validate_writes_nothing(tmp_path: Path):
    root = tmp_path / "agents"
    shutil.copytree(REPO_AGENTS, root)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    editing.validate(root, "ops", {"agent.yaml": "description: changed\n"})
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_permissions_list_every_grant():
    cfg = config.load(REPO_AGENTS)
    perms = {p["key"]: p["value"] for p in editing.permissions(cfg.profiles["ops"])}
    assert perms["tool: Read"] == "Allowed" and "tool: WebFetch" not in perms
    assert perms["docker.logs"] == "Allowed" and perms["uptime.monitor"] == "Allowed"
    assert perms["docker containers"] == "*"
    assert perms["start: Run button"] == "Allowed"
    assistant = {p["key"]: p["value"] for p in editing.permissions(cfg.profiles["assistant"])}
    assert assistant["site: github.com"] == "Allowed" and assistant["uptime.delete_monitor"] == "Ask each time"


def test_catalogue_marks_write_and_private_tools():
    cat = editing.catalogue()
    by = {b["name"]: b for b in cat["brokers"]}
    assert by["docker"]["writeTools"] == ["restart", "start", "stop"]
    assert by["docker"]["sensitiveTools"] == ["inspect", "logs"]
    assert by["keycloak"]["writeTools"] == ["create_client"]
    assert "delete_monitor" in by["uptime"]["writeTools"]
    assert by["uptime"]["outboundTools"] == ["add_monitor", "edit_monitor"]
    assert cat["models"] == ["haiku", "sonnet", "opus"]
    assert cat["sendingTools"] == ["WebSearch"]
    assert by["vikunja"]["sensitiveTools"] == []


def editor_client(tmp_path: Path, monkeypatch, brokers_handler=None):
    root = tmp_path / "agents"
    shutil.copytree(REPO_AGENTS, root)
    monkeypatch.setenv("AGENTS_PATH", str(root))
    d, _, _ = make()
    transport = httpx.MockTransport(brokers_handler or (lambda req: httpx.Response(200, json={"ok": True})))
    app = create_app(d, SECRET, runs_token="t0k", discord_token="b0t", brokers_transport=transport,
                     broker_secret="s3cret")
    return d, root, TestClient(app)


def test_editor_routes_need_the_dashboards_token(tmp_path: Path, monkeypatch):
    _, _, client = editor_client(tmp_path, monkeypatch)
    for method, path in (("GET", "/agents/catalogue"), ("POST", "/agents/validate"), ("POST", "/agents/reload"),
                         ("POST", "/agents/pull-request")):
        assert client.request(method, path).status_code == 401
        # The Discord bot's token reads runs, but never edits agents.
        assert client.request(method, path, headers={"Authorization": "Bearer b0t"}).status_code == 401


def test_catalogue_route_lists_the_registry(tmp_path: Path, monkeypatch):
    _, _, client = editor_client(tmp_path, monkeypatch)
    resp = client.get("/agents/catalogue", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert "uptime" in {b["name"] for b in body["brokers"]} and body["models"] == ["haiku", "sonnet", "opus"]


def test_validate_route_returns_both_sides(tmp_path: Path, monkeypatch):
    d, _, client = editor_client(tmp_path, monkeypatch)
    f = files_of("ops")
    f["agent.yaml"] = f["agent.yaml"].replace("allow: [monitors, monitor]", "allow: [monitors]")
    body = client.post("/agents/validate", headers=AUTH, json={"name": "ops", "files": f}).json()
    assert body["ok"] and body["error"] is None
    keys = {p["key"] for p in body["permissions"]}
    assert "uptime.monitors" in keys and "uptime.monitor" not in keys
    assert body["current"] == []  # make()'s config has only a "test" agent, so ops is new to it
    bad = client.post("/agents/validate", headers=AUTH, json={"name": "ops", "files": {"agent.yaml": "nope: 1\n"}}).json()
    assert not bad["ok"] and "unknown key" in bad["error"]
    assert client.post("/agents/validate", headers=AUTH, json={"name": "ops"}).status_code == 422


def test_reload_swaps_the_config_and_tells_the_brokers(tmp_path: Path, monkeypatch):
    seen = []

    def brokers(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("x-dispatcher-key")))
        return httpx.Response(200, json={"ok": True})

    d, root, client = editor_client(tmp_path, monkeypatch, brokers)
    # Agents set to LiteLLM need a gateway to load.
    d.runner.gateway = Gateway("https://example.org", "virtual-key")
    body = client.post("/agents/reload", headers=AUTH).json()
    assert set(d.cfg.profiles) == {"assistant", "ops", "security", "upgrade"}
    assert "assistant" in body["changed"] and body["brokers"]["ok"]
    assert seen and seen[0][:2] == ("POST", "/agents/reload") and seen[0][2]
    # A folder that doesn't load changes nothing.
    (root / "ops" / "agent.yaml").write_text("nope: 1\n")
    resp = client.post("/agents/reload", headers=AUTH)
    assert resp.status_code == 422 and "nothing changed" in resp.json()["detail"]
    assert d.cfg.profiles["ops"].brokers.docker is not None


def test_pull_request_route_is_checked_first(tmp_path: Path, monkeypatch):
    d, _, client = editor_client(tmp_path, monkeypatch)
    bad = client.post("/agents/pull-request", headers=AUTH, json={"name": "ops", "files": {"agent.yaml": "nope: 1\n"}})
    assert bad.status_code == 422

    class FakeGitHub:
        def __init__(self):
            self.calls = []

        def open_files(self, repo, branch, files, title, body):
            self.calls.append((repo, branch, files, title, body))
            from dispatcher.github_app import PullRequest
            return PullRequest(7, "https://github.com/gizmo385/alpenglow/pull/7", branch, "abc", True)

    d.github = FakeGitHub()
    resp = client.post("/agents/pull-request", headers=AUTH, json={
        "name": "ops", "files": files_of("ops"), "title": "Agents: ops", "requested_by": "chris"}).json()
    assert resp["number"] == 7
    [(repo, branch, files, title, body)] = d.github.calls
    assert repo == "gizmo385/alpenglow" and branch.startswith("claude/agent-ops-")
    assert set(files) == {"claude-dispatcher/agents/ops/agent.yaml", "claude-dispatcher/agents/ops/prompt.md"}
    assert title == "Agents: ops" and "chris" in body


def test_brokers_reload_only_for_the_dispatcher(tmp_path: Path, monkeypatch):
    from dispatcher.brokers import policy, server, tokens
    from dispatcher.config import Config

    root = tmp_path / "agents"
    shutil.copytree(REPO_AGENTS, root)
    monkeypatch.setenv("AGENTS_PATH", str(root))
    st = server.State(cfg=Config(profiles={}), secret=SECRET, run_lookup=lambda _r: None,
                      brokers=server.build_brokers("docker"), budgets=policy.Budgets())
    with TestClient(server.create_app(st)) as c:
        assert c.post("/agents/reload").status_code == 401
        assert c.post("/agents/reload", headers={"x-dispatcher-key": tokens.dispatcher_key(SECRET)}).json() == {"ok": True}
    assert "ops" in st.cfg.profiles
    # The grants a run's token carries follow the new copy.
    assert st.cfg.profiles["ops"].brokers.digest() == config.load(root).profiles["ops"].brokers.digest()


def test_provider_catalogue_and_selection_validation(tmp_path, monkeypatch):
    from dispatcher.gateway import Gateway

    d, root, client = editor_client(tmp_path, monkeypatch)
    gateway = Gateway("https://example.org", "virtual-key", "spend-key")
    selected = {"name": "upgrade", "files": {"agent.yaml": (
        "provider: litellm\nmodel: chatgpt/gpt\nmodels: [other/model]\nbackground_model: qwen3:4b\n"
        "triggers: {manual: true}\n"
    )}}

    def validate():
        return client.post("/agents/validate", headers=AUTH, json=selected).json()

    assert not validate()["ok"]
    d.runner.gateway = gateway
    names = ["chatgpt/gpt", "qwen3:4b", "other/model"]

    async def available(self):
        return names

    monkeypatch.setattr(Gateway, "available_models", available)
    catalogue = client.get("/agents/catalogue", headers=AUTH)
    assert catalogue.json()["litellmModels"] == names
    assert "virtual-key" not in catalogue.text and "spend-key" not in catalogue.text
    assert validate()["ok"]
    for model in list(names):
        names.remove(model)
        assert model in validate()["error"]
        names.append(model)

    async def unavailable(self):
        raise config.ConfigError("Cannot load LiteLLM models")

    monkeypatch.setattr(Gateway, "available_models", unavailable)
    catalogue = client.get("/agents/catalogue", headers=AUTH).json()
    assert catalogue["litellmModels"] == [] and catalogue["litellmError"]
    assert not validate()["ok"]
    # An agent on Anthropic still saves while LiteLLM is down.
    selected["files"] = {"agent.yaml": "provider: anthropic\ntriggers: {manual: true}\n"}
    assert validate()["ok"]
