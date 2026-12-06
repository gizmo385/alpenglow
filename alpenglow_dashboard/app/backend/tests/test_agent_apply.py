"""Apply to server: a conversation's diff, applied to the server's checkout."""

from __future__ import annotations

import hashlib
import subprocess

import pytest

from alpenglow_dashboard import agent_apply, agents


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def diff_of(root, edit) -> str:
    """The diff a turn would show: edit a copy of the checkout and diff it."""
    edit(root)
    git(root, "add", "-A", "-N")
    out = git(root, "diff", "HEAD")  # as the job does: against the snapshot commit
    git(root, "reset", "-q")
    git(root, "checkout", "--", ".")
    git(root, "clean", "-fdq")
    return out


def post(client, url, body):
    token = client.get("/api/csrf").json()["token"]
    return client.post(url, json=body, headers={"X-CSRF-Token": token})


@pytest.fixture()
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "services"
    (root / "uptime_kuma").mkdir(parents=True)
    (root / "uptime_kuma" / "compose.yaml").write_text("services:\n  kuma:\n    image: louislam/uptime-kuma\n"
                                                       "    healthcheck:\n      interval: 10s\n")
    (root / "uptime_kuma" / "notes.txt").write_text("hello\n")
    (root / "docs").mkdir()
    (root / "docs" / "a.md").write_text("one\n")
    (root / "versions.yaml").write_text("{}\n")
    (root / ".gitignore").write_text(".env\n")
    git(root, "init", "-q")
    git(root, "-c", "user.name=t", "-c", "user.email=t@x", "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "init")
    monkeypatch.setenv("SERVICES_ROOT", str(root))
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("CLAUDE_DISPATCHER_TOKEN", "t0k")
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    return root


@pytest.fixture()
def dispatcher(monkeypatch):
    """A fake dispatcher serving ``state["patch"]``; records what it's told."""
    state: dict = {"patch": "", "told": []}

    async def fake_call(method, path, params=None, body=None):
        if method == "GET" and path.endswith("/patch"):
            p = state["patch"]
            return {"patch": p, "sha256": hashlib.sha256(p.encode()).hexdigest(), "agent": "assistant",
                    "base": "gizmo385/alpenglow@aaaaaaaaaaaa", "title": "Slow the healthcheck", "since_applied": False}
        if method == "POST" and path.endswith("/applied"):
            state["told"].append(body)
            return {"ok": True}
        raise AssertionError(path)

    monkeypatch.setattr(agents, "_call", fake_call)
    return state


def test_applying_a_reviewed_diff_commits_it_locally(client, checkout, dispatcher):
    def edit(root):
        (root / "uptime_kuma" / "compose.yaml").write_text(
            (root / "uptime_kuma" / "compose.yaml").read_text().replace("10s", "30s"))
        (root / "uptime_kuma" / "README.md").write_text("new\n")
        (root / "uptime_kuma" / "notes.txt").unlink()

    patch = diff_of(checkout, edit)
    dispatcher["patch"] = patch
    sha = hashlib.sha256(patch.encode()).hexdigest()

    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert got["canApply"] and got["problems"] == [] and got["services"] == ["uptime_kuma"]
    assert {f["path"]: f["status"] for f in got["files"]} == {
        "uptime_kuma/compose.yaml": "modified", "uptime_kuma/README.md": "added", "uptime_kuma/notes.txt": "deleted"}

    # A stale hash changes nothing.
    stale = post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": "0" * 64})
    assert stale.status_code == 409 and "changed since you read it" in stale.json()["detail"]

    head_before = git(checkout, "rev-parse", "HEAD").strip()
    ok = post(client, "/api/agents/sessions/abcdef012345/apply",
              {"sha256": sha, "message": "Slow kuma's healthcheck\nignored",
               "link": "https://dash.example/agents/runs/1"})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["services"] == ["uptime_kuma"] and git(checkout, "rev-parse", "HEAD").strip() == body["commit"]
    assert git(checkout, "rev-parse", "HEAD~1").strip() == head_before
    assert "30s" in (checkout / "uptime_kuma" / "compose.yaml").read_text()
    assert not (checkout / "uptime_kuma" / "notes.txt").exists()
    assert git(checkout, "status", "--porcelain") == ""
    log = git(checkout, "log", "-1", "--format=%an%n%B")
    assert log.startswith("Claude (assistant agent)\nSlow kuma's healthcheck\n") and "ignored" not in log
    assert "Applied-by: " in log and "https://dash.example/agents/runs/1" in log
    assert dispatcher["told"] == [{"sha256": sha, "commit": body["commit"], "applied_by": "dev@localhost"}]

    # The same diff again doesn't apply: it's there already.
    again = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not again["canApply"]


def test_local_edits_on_those_files_stop_it(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("two\n"))
    (checkout / "docs" / "a.md").write_text("edited on the server\n")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and "doesn't apply" in got["problems"][0]
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()
    assert post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha}).status_code == 409
    assert (checkout / "docs" / "a.md").read_text() == "edited on the server\n"


def test_it_never_writes_an_ignored_file(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "uptime_kuma" / ".envrc").write_text("x\n"))
    (checkout / ".gitignore").write_text(".env*\n")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "ignore")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and any("secret" in p or "gitignored" in p for p in got["problems"])


def _diff(path, added, *, new=False):
    head = f"diff --git a/{path} b/{path}\n"
    if new:
        head += "new file mode 100644\n--- /dev/null\n"
    else:
        head += f"--- a/{path}\n"
    return head + f"+++ b/{path}\n@@ -1 +1,{len(added)} @@\n" + "".join(f"+{a}\n" for a in added)


@pytest.mark.parametrize("patch,why", [
    (_diff("claude-dispatcher/agents/assistant/agent.yaml", ["egress: ['*']"]), "claude-dispatcher/ only"),
    (_diff("alpenglow_dashboard/compose.yaml", ["x"]), "alpenglow_dashboard/ only"),
    (_diff(".github/workflows/ci.yaml", ["x"]), ".github/ only"),
    (_diff("versions.yaml", ["x"]), "top-level files"),
    (_diff("immich/.env", ["DB_PASSWORD=x"], new=True), "secret"),
    (_diff("immich/compose.yaml", ["    privileged: true"]), "widens host access"),
    (_diff("immich/compose.yaml", ["      - /var/run/docker.sock:/var/run/docker.sock"]), "Docker API"),
    (_diff("immich/compose.yaml", ["      - /:/host"]), "host path"),
    (_diff("immich/compose.yaml", ["    env_file: ../postgres/.env"]), "outside the service"),
    (_diff("immich/compose.yaml", ["    extends: {file: ../docker-proxy/profiles.yaml}"]), "widens host access"),
    (_diff("immich/../caddy/Caddyfile", ["x"]), "not a plain path"),
    ("diff --git a/x/link b/x/link\nnew file mode 120000\n--- /dev/null\n+++ b/x/link\n@@ -0,0 +1 @@\n+/etc\n",
     "links"),
])
def test_the_policy_refuses(patch, why):
    found = agent_apply.problems(patch, agent_apply.parse(patch))
    assert any(why in p for p in found), found


def test_the_policy_allows_an_ordinary_fix():
    patch = _diff("immich/compose.yaml", ["      interval: 30s", "    image: ghcr.io/immich-app/immich-server"])
    assert agent_apply.problems(patch, agent_apply.parse(patch)) == []
    assert agent_apply.problems("x" * 10, []) == ["the diff changes nothing"]
    many = "".join(_diff(f"docs/{i}.md", ["x"]) for i in range(25))
    assert any("25 files" in p for p in agent_apply.problems(many, agent_apply.parse(many)))


@pytest.mark.parametrize("patch", [
    "not a diff\n",
    'diff --git "a/x y" "b/x y"\n',
    "diff --git a/x b/x\nGIT binary patch\n",
    "diff --git a/x b/x\ncopy from y\n",
    "diff --git a/x b/x\n--- a/x\n+++ b/x\nsurprise\n",
])
def test_parse_refuses_what_it_doesnt_know(patch):
    with pytest.raises(agent_apply.ApplyError):
        agent_apply.parse(patch)


def test_the_bot_needs_its_token_and_a_linked_admin(client, checkout, dispatcher, monkeypatch, tmp_path):
    import datetime as dt
    import json

    links = tmp_path / "links.json"
    fresh = dt.datetime.now(dt.UTC).isoformat()
    links.write_text(json.dumps({
        "123456789": {"user": "chris", "groups": ["admin"], "refreshedAt": fresh},
        "987654321": {"user": "guest", "groups": [], "refreshedAt": fresh},
    }))
    monkeypatch.setenv("DISCORD_LINKS_PATH", str(links))
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("two\n"))
    url = "/internal/agents/sessions/abcdef012345/apply"
    assert client.get(url, params={"discordId": "123456789"}).status_code == 404  # off without a token
    monkeypatch.setenv("DISCORD_APPLY_TOKEN", "b0t")
    auth = {"Authorization": "Bearer b0t"}
    assert client.get(url, params={"discordId": "123456789"}).status_code == 401
    assert client.get(url, params={"discordId": "987654321"}, headers=auth).status_code == 403
    assert client.get(url, params={"discordId": "111111111"}, headers=auth).status_code == 403
    got = client.get(url, params={"discordId": "123456789"}, headers=auth).json()
    assert got["canApply"]
    ok = client.post(url, json={"discordId": "123456789", "sha256": got["sha256"]}, headers=auth)
    assert ok.status_code == 200 and "Applied-by: chris" in git(checkout, "log", "-1", "--format=%B")


def test_mock_mode(client):
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert got["canApply"] and got["services"] == ["linkwarden"]
    assert agent_apply.problems(got["patch"], agent_apply.parse(got["patch"])) == []
    assert post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": got["sha256"]}).status_code == 200
    assert client.get("/api/agents/sessions/nope/apply").status_code == 404
