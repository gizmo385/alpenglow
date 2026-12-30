"""The server's checkout as an agent's repo copy: committed files plus edits
to tracked files, never untracked or ignored ones."""

from __future__ import annotations

import gzip
import io
import subprocess
import tarfile

import pytest
from test_repo_pull import commit, git, repos  # noqa: F401  (fixture)

AUTH = {"Authorization": "Bearer t0k"}
REPO = "gizmo385/alpenglow"


@pytest.fixture()
def server(repos, monkeypatch):  # noqa: F811
    root, upstream = repos
    git(root, "remote", "set-url", "origin", "https://github.com/gizmo385/alpenglow.git")
    monkeypatch.setenv("CLAUDE_DISPATCHER_TOKEN", "t0k")
    return root, upstream


def files(body: bytes) -> tuple[dict[str, str], str]:
    tar = tarfile.open(fileobj=io.BytesIO(gzip.decompress(body)), mode="r:")
    out = {m.name: tar.extractfile(m).read().decode() for m in tar if m.isfile()}
    return out, tar.pax_headers.get("comment", "")


def test_a_snapshot_has_tracked_edits_but_nothing_untracked(client, server):
    root, _ = server
    base = git(root, "rev-parse", "HEAD").strip()
    local = commit(root, "notes.md", "local\n", "Commit to server")
    (root / "versions.yaml").write_text("kuma: 2\nrss: 1\n")  # a pending pin
    (root / "freshrss" / "compose.yaml").unlink()
    (root / "uptime_kuma" / ".env").write_text("SECRET=1\n")  # untracked
    (root / ".gitignore").write_text("ignored.txt\n")
    (root / "ignored.txt").write_text("nope\n")

    resp = client.get(f"/internal/checkout/snapshot?repo={REPO}", headers=AUTH)
    assert resp.status_code == 200, resp.text
    got, commit_id = files(resp.content)
    assert got == {"repo/uptime_kuma/compose.yaml": "services:\n  kuma:\n    image: kuma:1\n",
                   "repo/versions.yaml": "kuma: 2\nrss: 1\n", "repo/notes.md": "local\n"}
    assert commit_id == local and resp.headers["x-head"] == local and resp.headers["x-base"] == base
    assert resp.headers["x-edits"] == "2"
    state = resp.headers["x-state"]

    # Nothing changed: the same state, nothing behind.
    st = client.get(f"/internal/checkout/status?repo={REPO}&head={local}&state={state}", headers=AUTH).json()
    assert st == {"head": local, "state": state, "behind": 0, "changed": False, "edits": 2}
    # A new pin and a new commit both show.
    (root / "versions.yaml").write_text("kuma: 3\nrss: 1\n")
    st = client.get(f"/internal/checkout/status?repo={REPO}&head={local}&state={state}", headers=AUTH).json()
    assert st["changed"] and st["behind"] == 0
    git(root, "checkout", "-q", "--", "versions.yaml", "freshrss/compose.yaml")
    newer = commit(root, "more.md", "x\n", "another")
    st = client.get(f"/internal/checkout/status?repo={REPO}&head={local}&state={state}", headers=AUTH).json()
    assert st["head"] == newer and st["behind"] == 1 and st["changed"] and st["edits"] == 0
    # The checkout is untouched.
    assert "versions.yaml" not in git(root, "status", "--porcelain")


def test_only_the_dispatcher_and_only_the_checkouts_repo(client, server, monkeypatch):
    assert client.get(f"/internal/checkout/snapshot?repo={REPO}").status_code == 401
    assert client.get(f"/internal/checkout/snapshot?repo={REPO}", headers={"Authorization": "Bearer no"}).status_code == 401
    assert client.get("/internal/checkout/snapshot?repo=someone/else", headers=AUTH).status_code == 404
    assert client.get("/internal/checkout/status?repo=../x", headers=AUTH).status_code == 404
    monkeypatch.delenv("CLAUDE_DISPATCHER_TOKEN")
    assert client.get(f"/internal/checkout/snapshot?repo={REPO}", headers=AUTH).status_code == 404
