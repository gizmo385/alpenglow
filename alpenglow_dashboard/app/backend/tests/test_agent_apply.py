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


PINS = "".join(f"img{i}:\n  tag: '1.{i}'\n" for i in range(12))


def _pins(root, text=PINS):
    (root / "versions.yaml").write_text(text)
    git(root, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "pins")


def test_uncommitted_pins_elsewhere_in_the_file_are_kept(client, checkout, dispatcher):
    """An Update button's pin, left uncommitted, no longer stops an agent's diff
    to other lines of versions.yaml: the commit holds only the agent's change and
    the pin stays uncommitted on top."""
    _pins(checkout)
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "versions.yaml").write_text(
        PINS.replace("'1.10'", "'2.0'")))
    (checkout / "versions.yaml").write_text(PINS.replace("'1.0'", "'1.0.1'"))  # the Update button's pin
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()

    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert got["canApply"], got["problems"]
    ok = post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha})
    assert ok.status_code == 200, ok.text

    on_disk = (checkout / "versions.yaml").read_text()
    assert "'2.0'" in on_disk and "'1.0.1'" in on_disk
    committed = git(checkout, "show", "HEAD:versions.yaml")
    assert "'2.0'" in committed and "'1.0.1'" not in committed
    assert git(checkout, "diff", "--cached") == ""  # nothing left staged
    assert git(checkout, "diff", "--name-only") == "versions.yaml\n"  # the pin, still uncommitted
    assert git(checkout, "show", "--stat", "--format=", "HEAD").count("|") == 1


def test_overlapping_uncommitted_edits_stop_it(client, checkout, dispatcher):
    _pins(checkout)
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "versions.yaml").write_text(
        PINS.replace("'1.5'", "'2.0'")))
    pinned = PINS.replace("'1.5'", "'1.5.1'")
    (checkout / "versions.yaml").write_text(pinned)
    head = git(checkout, "rev-parse", "HEAD")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and "overlaps uncommitted edits on the server in versions.yaml" in got["problems"][0]
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()
    assert post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha}).status_code == 409
    assert (checkout / "versions.yaml").read_text() == pinned and git(checkout, "rev-parse", "HEAD") == head


def test_a_file_that_moved_on_stops_it(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("two\n"))
    (checkout / "docs" / "a.md").write_text("committed on the server\n")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "moved")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and "doesn't apply to the server's last commit" in got["problems"][0]


def test_staged_changes_stop_it(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("one\ntwo\n"))
    (checkout / "docs" / "a.md").write_text("zero\none\n")
    git(checkout, "add", "docs/a.md")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and "staged changes" in got["problems"][0]


def test_a_versions_file_with_a_key_twice_is_undone(client, checkout, dispatcher):
    """Two edits that don't overlap can still add the same image twice."""
    _pins(checkout)
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "versions.yaml").write_text(
        PINS + "new:\n  tag: '1'\n"))
    pinned = "new:\n  tag: '1'\n" + PINS
    (checkout / "versions.yaml").write_text(pinned)
    head = git(checkout, "rev-parse", "HEAD")
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()
    got = post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha})
    assert got.status_code == 409 and "doesn't read as YAML" in got.json()["detail"] and "undone" in got.json()["detail"]
    assert (checkout / "versions.yaml").read_text() == pinned
    assert git(checkout, "rev-parse", "HEAD") == head and git(checkout, "diff", "--cached") == ""


def test_a_pin_check_it_breaks_is_undone(client, checkout, dispatcher):
    """pin check passed before, fails after: put everything back."""
    pin = checkout / "pin"
    pin.write_text("#!/bin/sh\ngrep -q broken docs/a.md && { echo 'error: docs disagree'; exit 1; }; exit 0\n")
    pin.chmod(0o755)
    git(checkout, "add", "pin")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "pin")
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("broken\n"))
    head = git(checkout, "rev-parse", "HEAD")
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()
    got = post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha})
    assert got.status_code == 409 and "pin check fails afterwards" in got.json()["detail"], got.text
    assert (checkout / "docs" / "a.md").read_text() == "one\n"
    assert git(checkout, "rev-parse", "HEAD") == head and git(checkout, "status", "--porcelain") == ""


def test_local_edits_on_those_lines_stop_it(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "docs" / "a.md").write_text("two\n"))
    (checkout / "docs" / "a.md").write_text("edited on the server\n")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and "overlaps uncommitted edits" in got["problems"][0]
    sha = hashlib.sha256(dispatcher["patch"].encode()).hexdigest()
    assert post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": sha}).status_code == 409
    assert (checkout / "docs" / "a.md").read_text() == "edited on the server\n"


def test_it_never_writes_an_ignored_file(client, checkout, dispatcher):
    dispatcher["patch"] = diff_of(checkout, lambda r: (r / "uptime_kuma" / ".envrc").write_text("x\n"))
    (checkout / ".gitignore").write_text(".env*\n")
    git(checkout, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "ignore")
    got = client.get("/api/agents/sessions/abcdef012345/apply").json()
    assert not got["canApply"] and any("gitignored" in p for p in got["problems"])


def _diff(path, added, *, new=False):
    head = f"diff --git a/{path} b/{path}\n"
    if new:
        head += "new file mode 100644\n--- /dev/null\n"
    else:
        head += f"--- a/{path}\n"
    return head + f"+++ b/{path}\n@@ -1 +1,{len(added)} @@\n" + "".join(f"+{a}\n" for a in added)


@pytest.mark.parametrize("patch,why", [
    (_diff("immich/../caddy/Caddyfile", ["x"]), "not a plain path"),
    (_diff(".git/config", ["x"]), "not a plain path"),
    ("diff --git a/x/link b/x/link\nnew file mode 120000\n--- /dev/null\n+++ b/x/link\n@@ -0,0 +1 @@\n+/etc\n",
     "links"),
])
def test_only_plain_files_inside_the_repo(patch, why):
    found = agent_apply.problems(patch, agent_apply.parse(patch))
    assert any(why in p for p in found), found


def test_no_policy_on_which_files():
    """The person who read the diff decides: the sandbox, the dashboard,
    pins and compose settings all apply."""
    patch = "".join([
        _diff("claude-dispatcher/agents/assistant/agent.yaml", ["egress: [pypi.org]"]),
        _diff("alpenglow_dashboard/discord/agents_bot/bot.py", ["x = 1"]),
        _diff("versions.yaml", ["x: 1"]),
        _diff("immich/compose.yaml", ["    privileged: true"]),
        *[_diff(f"docs/{i}.md", ["x"]) for i in range(25)],
    ])
    assert agent_apply.problems(patch, agent_apply.parse(patch)) == []
    assert agent_apply.problems("x" * 10, []) == ["the diff changes nothing"]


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
    assert post(client, "/api/agents/sessions/abcdef012345/apply", {"sha256": got["sha256"]}).status_code == 200
    assert client.get("/api/agents/sessions/nope/apply").status_code == 404
