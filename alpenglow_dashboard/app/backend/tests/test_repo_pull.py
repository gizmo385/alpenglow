"""Pull from GitHub: fast-forward or a clean rebase, never a merge, never half-done."""

from __future__ import annotations

import json
import subprocess

import pytest

from alpenglow_dashboard import repo_pull


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@x", *args],
                          check=True, capture_output=True, text=True).stdout


def commit(root, path, text, message):
    f = root / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(root, "add", path)
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD").strip()


def post(client, url, body=None):
    token = client.get("/api/csrf").json()["token"]
    return client.post(url, json=body or {}, headers={"X-CSRF-Token": token})


@pytest.fixture()
def repos(tmp_path, monkeypatch):
    """(server checkout, a clone standing in for GitHub's main)."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit(seed, "uptime_kuma/compose.yaml", "services:\n  kuma:\n    image: kuma:1\n", "init")
    commit(seed, "freshrss/compose.yaml", "services:\n  rss:\n    image: rss:1\n", "rss")
    (seed / "versions.yaml").write_text("kuma: 1\nrss: 1\n")
    git(seed, "add", "versions.yaml")
    git(seed, "commit", "-qm", "versions")
    remote = tmp_path / "github.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(remote)], check=True)
    server = tmp_path / "services"
    subprocess.run(["git", "clone", "-q", str(remote), str(server)], check=True)
    upstream = tmp_path / "upstream"
    subprocess.run(["git", "clone", "-q", str(remote), str(upstream)], check=True)
    monkeypatch.setenv("SERVICES_ROOT", str(server))
    monkeypatch.setenv("REPO_PULL_URL", str(remote))
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    return server, upstream


def push(upstream, path, text, message):
    sha = commit(upstream, path, text, message)
    git(upstream, "push", "-q", "origin", "main")
    return sha


def merges(root):
    return git(root, "rev-list", "--merges", "HEAD").strip()


def clean_state(root):
    """No rebase or merge left behind, no scratch worktree."""
    gitdir = root / ".git"
    assert not (gitdir / "rebase-merge").exists() and not (gitdir / "MERGE_HEAD").exists()
    assert git(root, "worktree", "list").strip().count("\n") == 0


def test_up_to_date(client, repos):
    server, _ = repos
    got = post(client, "/api/repo/check").json()
    assert got["mode"] == "up-to-date" and got["canPull"] is False


def test_fast_forward_keeps_unrelated_pins(client, repos):
    server, upstream = repos
    new = push(upstream, "uptime_kuma/compose.yaml", "services:\n  kuma:\n    image: kuma:2\n", "Bump kuma (#5)")
    (server / "freshrss" / "compose.yaml").write_text("services:\n  rss:\n    image: rss:9\n")  # an Update's pin
    plan = post(client, "/api/repo/check").json()
    assert plan["mode"] == "fast-forward" and plan["canPull"], plan["problems"]
    assert [c["subject"] for c in plan["incoming"]] == ["Bump kuma (#5)"]
    assert plan["services"] == ["uptime_kuma"]
    assert plan["uncommitted"] == ["freshrss/compose.yaml"]
    assert "+    image: kuma:2" in plan["patch"]
    # Checking changed nothing in the checkout.
    assert git(server, "rev-parse", "HEAD").strip() == plan["head"]

    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]})
    assert got.status_code == 200, got.text
    assert got.json()["now"] == new == git(server, "rev-parse", "HEAD").strip()
    assert "kuma:2" in (server / "uptime_kuma" / "compose.yaml").read_text()
    assert "rss:9" in (server / "freshrss" / "compose.yaml").read_text()
    assert git(server, "rev-parse", "origin/main").strip() == new
    assert merges(server) == ""
    clean_state(server)


def test_uncommitted_edit_in_the_way_refuses(client, repos):
    server, upstream = repos
    push(upstream, "versions.yaml", "kuma: 2\nrss: 1\n", "Bump kuma")
    (server / "versions.yaml").write_text("kuma: 1\nrss: 9\n")
    head = git(server, "rev-parse", "HEAD").strip()
    plan = post(client, "/api/repo/check").json()
    assert not plan["canPull"]
    assert any("versions.yaml has conflicting uncommitted edits" in p for p in plan["problems"])
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]})
    assert got.status_code == 409
    assert git(server, "rev-parse", "HEAD").strip() == head
    assert (server / "versions.yaml").read_text() == "kuma: 1\nrss: 9\n"


def test_untracked_file_in_the_way_refuses(client, repos):
    server, upstream = repos
    push(upstream, "docs/new.md", "from github\n", "Add docs")
    (server / "docs").mkdir()
    (server / "docs" / "new.md").write_text("mine\n")
    plan = post(client, "/api/repo/check").json()
    assert any("docs/new.md is untracked" in p for p in plan["problems"]), plan["problems"]


def test_rebase_replays_local_commits_on_top(client, repos, tmp_path):
    server, upstream = repos
    new = push(upstream, "uptime_kuma/compose.yaml", "services:\n  kuma:\n    image: kuma:2\n", "Bump kuma (#5)")
    mine = commit(server, "freshrss/compose.yaml", "services:\n  rss:\n    image: rss:1\n    restart: always\n",
                  "Restart rss always")
    (server / "versions.yaml").write_text("kuma: 1\nrss: 9\n")  # uncommitted, untouched by GitHub
    plan = post(client, "/api/repo/check").json()
    assert plan["mode"] == "rebase" and plan["canPull"], plan["problems"]
    assert [c["subject"] for c in plan["local"]] == ["Restart rss always"]
    assert git(server, "rev-parse", "HEAD").strip() == mine  # the trial left it alone
    clean_state(server)

    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]}).json()
    assert got["mode"] == "rebase"
    log = git(server, "log", "--format=%s", "-3").splitlines()
    assert log[:2] == ["Restart rss always", "Bump kuma (#5)"]
    assert git(server, "rev-parse", "HEAD~1").strip() == new
    assert merges(server) == ""
    assert got["rebased"][0]["old"] == mine and got["rebased"][0]["new"] == got["now"]
    assert (server / "versions.yaml").read_text() == "kuma: 1\nrss: 9\n"
    assert "kuma:2" in (server / "uptime_kuma" / "compose.yaml").read_text()
    clean_state(server)
    lines = [json.loads(ln) for ln in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [ln["action"] for ln in lines] == ["repo-pull", "repo-pull-rebased"]
    assert lines[1]["jobId"] == f"{mine[:12]}->{got['now'][:12]}"


def test_rebase_drops_commits_github_already_has(client, repos):
    server, upstream = repos
    text = "services:\n  rss:\n    image: rss:2\n"
    push(upstream, "freshrss/compose.yaml", text, "Bump rss (#6)")
    commit(server, "freshrss/compose.yaml", text, "Pin rss to 2")  # same change, made on the server
    plan = post(client, "/api/repo/check").json()
    assert plan["local"][0]["upstreamed"] is True
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]}).json()
    assert got["now"] == plan["upstream"]
    assert got["rebased"] == [{"old": plan["head"], "new": None, "subject": "Pin rss to 2"}]


def test_conflict_changes_nothing(client, repos):
    server, upstream = repos
    push(upstream, "uptime_kuma/compose.yaml", "services:\n  kuma:\n    image: kuma:2\n", "Bump kuma")
    mine = commit(server, "uptime_kuma/compose.yaml", "services:\n  kuma:\n    image: kuma:3\n", "Try kuma 3")
    plan = post(client, "/api/repo/check").json()
    assert not plan["canPull"]
    assert any("Try kuma 3 conflicts" in p and "uptime_kuma/compose.yaml" in p for p in plan["problems"])
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]})
    assert got.status_code == 409
    assert git(server, "rev-parse", "HEAD").strip() == mine
    assert git(server, "status", "--porcelain").strip() == ""
    clean_state(server)


def test_refuses_if_github_moved_since_the_check(client, repos):
    server, upstream = repos
    push(upstream, "docs/a.md", "a\n", "A")
    plan = post(client, "/api/repo/check").json()
    push(upstream, "docs/b.md", "b\n", "B")
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]})
    assert got.status_code == 409 and "moved" in got.json()["detail"]
    assert git(server, "rev-parse", "HEAD").strip() == plan["head"]


def test_refuses_off_main_and_mid_rebase(client, repos):
    server, upstream = repos
    push(upstream, "docs/a.md", "a\n", "A")
    git(server, "checkout", "-q", "-b", "other")
    plan = post(client, "/api/repo/check").json()
    assert any("on other, not main" in p for p in plan["problems"])
    git(server, "checkout", "-q", "main")
    (server / ".git" / "MERGE_HEAD").write_text(plan["head"] + "\n")
    plan = post(client, "/api/repo/check").json()
    assert any("a merge is in progress" in p for p in plan["problems"])


def test_bad_ids_rejected(client, repos):
    assert post(client, "/api/repo/pull", {"head": "HEAD", "upstream": "main"}).status_code == 422


def test_same_repo():
    url = "https://github.com/gizmo385/alpenglow.git"
    assert repo_pull._same_repo("git@github.com:gizmo385/alpenglow.git", url)
    assert repo_pull._same_repo("https://github.com/Gizmo385/alpenglow", url)
    assert not repo_pull._same_repo("https://github.com/someone/alpenglow", url)


def test_mock(client, monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "1")
    plan = post(client, "/api/repo/check").json()
    assert plan["mode"] == "rebase" and plan["canPull"]
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]}).json()
    assert got["services"] == plan["services"]


@pytest.mark.parametrize("rebase", [False, True])
@pytest.mark.parametrize("untracked", [False, True])
def test_git_itself_refuses_to_overwrite_local_files(client, repos, monkeypatch, rebase, untracked):
    """Even if the check missed it, git's own ff-only merge and reset --keep
    refuse to touch a local file, and leave the checkout as it was."""
    server, upstream = repos
    monkeypatch.setattr(repo_pull, "_blocked_by_local_files", lambda *a: [])
    if untracked:
        push(upstream, "docs/new.md", "from github\n", "Add docs")
        (server / "docs").mkdir()
        (server / "docs" / "new.md").write_text("mine\n")
    else:
        push(upstream, "versions.yaml", "kuma: 2\nrss: 1\n", "Bump kuma")
        (server / "versions.yaml").write_text("kuma: 1\nrss: 9\n")
    if rebase:
        commit(server, "freshrss/compose.yaml", "services:\n  rss:\n    image: rss:3\n", "Mine")
    head = git(server, "rev-parse", "HEAD").strip()
    plan = post(client, "/api/repo/check").json()
    assert plan["canPull"]  # the check was fooled
    got = post(client, "/api/repo/pull", {"head": plan["head"], "upstream": plan["upstream"]})
    assert got.status_code == 409, got.text
    assert git(server, "rev-parse", "HEAD").strip() == head
    if untracked:
        assert (server / "docs" / "new.md").read_text() == "mine\n"
    else:
        assert (server / "versions.yaml").read_text() == "kuma: 1\nrss: 9\n"
    clean_state(server)
