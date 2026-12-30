from __future__ import annotations

import base64
import io
import json
import tarfile

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from dispatcher.github_app import (
    File,
    GitHubApp,
    GitHubError,
    app_jwt,
    blob_sha,
    changes_against,
    workspace_repo,
)

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def tgz(entries: dict[str, bytes | str | None], modes: dict[str, int] | None = None) -> bytes:
    """A workspace tar: bytes are files, a str is a symlink target, None a folder."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                t.addfile(info)
            elif isinstance(data, str):
                info.type, info.linkname = tarfile.SYMTYPE, data
                t.addfile(info)
            else:
                info.size, info.mode = len(data), (modes or {}).get(name, 0o644)
                t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_app_jwt_is_signed_with_the_apps_key():
    token = app_jwt("12345", PEM, now=1_000_000)
    header, claims, sig = token.split(".")
    assert json.loads(b64d(header)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(b64d(claims)) == {"iat": 999_940, "exp": 1_000_540, "iss": "12345"}
    KEY.public_key().verify(b64d(sig), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_blob_sha_matches_git():
    assert blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_workspace_repo_reads_only_the_repo_copys_regular_files():
    state = tgz({
        "work/repo/": None,
        "work/repo/a.py": b"print(1)\n",
        "work/repo/bin/run": b"#!/bin/sh\n",
        "work/repo/.git/config": b"[core]\n",
        "work/repo/link": "/etc/passwd",
        "work/repo/../escape": b"x",
        "work/notes.txt": b"scratch",
        "home/node/.claude/projects/t.jsonl": b"{}",
    }, modes={"work/repo/bin/run": 0o755})
    files = workspace_repo(state)
    assert files == {"a.py": File(b"print(1)\n", "100644"), "bin/run": File(b"#!/bin/sh\n", "100755")}
    with pytest.raises(GitHubError, match="saved workspace"):
        workspace_repo(b"not a tarball")


def test_changes_against_the_base_tree():
    base = [
        {"path": "a.py", "mode": "100644", "type": "blob", "sha": blob_sha(b"old\n")},
        {"path": "same.txt", "mode": "100644", "type": "blob", "sha": blob_sha(b"same\n")},
        {"path": "gone.txt", "mode": "100644", "type": "blob", "sha": blob_sha(b"bye\n")},
        {"path": "run.sh", "mode": "100644", "type": "blob", "sha": blob_sha(b"#!/bin/sh\n")},
        {"path": "docs", "mode": "040000", "type": "tree", "sha": "t"},
        {"path": "docs/link", "mode": "120000", "type": "blob", "sha": "l"},
        {"path": "vendor/sub", "mode": "160000", "type": "commit", "sha": "c"},
        {"path": "other/x.txt", "mode": "100644", "type": "blob", "sha": blob_sha(b"x\n")},
    ]
    files = {
        "a.py": File(b"new\n", "100644"),
        "same.txt": File(b"same\n", "100644"),
        "run.sh": File(b"#!/bin/sh\n", "100755"),
        "added.md": File(b"# hi\n", "100644"),
        "other/x.txt": File(b"x\n", "100644"),
    }
    got = {c.path: c.file for c in changes_against(base, files)}
    assert set(got) == {"a.py", "run.sh", "added.md", "gone.txt"} and got["gone.txt"] is None
    # Narrowed to some folders: the rest wasn't copied, so it isn't "deleted".
    narrowed = changes_against(base, {"other/x.txt": File(b"y\n", "100644")}, paths=("other",))
    assert [(c.path, c.file.content) for c in narrowed] == [("other/x.txt", b"y\n")]


class FakeGitHub:
    """Enough of GitHub's REST API for one repo, in memory."""

    def __init__(self, installed=True):
        self.installed = installed
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, dict]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.pulls: dict[int, dict] = {}
        self.tokens: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        base_files = {"a.py": b"old\n", "gone.txt": b"bye\n", "keep.txt": b"keep\n"}
        tree = {p: {"path": p, "mode": "100644", "type": "blob", "sha": self._blob(c)} for p, c in base_files.items()}
        self.base_tree = self._tree(tree)
        self.base = self._commit(self.base_tree, [], "base")
        self.refs["main"] = self.base

    def _blob(self, content: bytes) -> str:
        sha = blob_sha(content)
        self.blobs[sha] = content
        return sha

    def _tree(self, entries: dict[str, dict]) -> str:
        # Content-addressed, like git: the same files give the same id.
        import hashlib
        sha = hashlib.sha1(json.dumps(sorted((p, e["mode"], e["sha"]) for p, e in entries.items())).encode()).hexdigest()
        self.trees[sha] = entries
        return sha

    def _commit(self, tree: str, parents: list[str], message: str) -> str:
        sha = f"{len(self.commits) + 1:040x}"
        self.commits[sha] = {"tree": tree, "parents": parents, "message": message}
        return sha

    def _ancestors(self, sha: str) -> set[str]:
        seen, todo = set(), [sha]
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo.extend(self.commits[c]["parents"])
        return seen

    def _only(self, head: str, base: str) -> set[str]:
        """Commits reachable from head but not from base."""
        return self._ancestors(head) - self._ancestors(base)

    def push_main(self, files: dict[str, bytes]) -> str:
        """Someone else's commit on main."""
        tree = {p: {"path": p, "mode": "100644", "type": "blob", "sha": self._blob(c)} for p, c in files.items()}
        self.refs["main"] = self._commit(self._tree(tree), [self.refs["main"]], "upstream")
        return self.refs["main"]

    def files_at(self, ref: str) -> dict[str, bytes]:
        tree = self.trees[self.commits[self.refs[ref]]["tree"]]
        return {p: self.blobs[e["sha"]] for p, e in tree.items()}

    def handler(self, request: httpx.Request) -> httpx.Response:
        m, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((m, path))
        auth = request.headers["authorization"]
        r = "/repos/gizmo385/alpenglow"
        if path == f"{r}/installation":
            assert auth.count(".") == 2  # the App's JWT
            return httpx.Response(200, json={"id": 77}) if self.installed else httpx.Response(404, json={})
        if path == "/app/installations/77/access_tokens":
            self.tokens.append(body)
            return httpx.Response(201, json={"token": "ghs_inst"})
        assert auth == "Bearer ghs_inst"
        if m == "GET" and path.startswith(f"{r}/commits/"):
            ref = path.rsplit("/", 1)[1]
            sha = next(s for s in self.commits if s.startswith(ref))
            return httpx.Response(200, json={"sha": sha, "commit": {"tree": {"sha": self.commits[sha]["tree"]}}})
        if m == "GET" and path.startswith(f"{r}/git/trees/"):
            return httpx.Response(200, json={"tree": list(self.trees[path.rsplit("/", 1)[1]].values()), "truncated": False})
        if m == "POST" and path == f"{r}/git/blobs":
            return httpx.Response(201, json={"sha": self._blob(base64.b64decode(body["content"]))})
        if m == "POST" and path == f"{r}/git/trees":
            entries = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    entries.pop(e["path"], None)
                else:
                    entries[e["path"]] = e
            return httpx.Response(201, json={"sha": self._tree(entries)})
        if m == "GET" and path.startswith(f"{r}/git/ref/heads/"):
            name = path.split("/git/ref/heads/", 1)[1]
            if name not in self.refs:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": self.refs[name]}})
        if m == "GET" and path.startswith(f"{r}/git/commits/"):
            c = self.commits[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"tree": {"sha": c["tree"]}})
        if m == "POST" and path == f"{r}/git/commits":
            return httpx.Response(201, json={"sha": self._commit(body["tree"], body["parents"], body["message"])})
        if m == "POST" and path == f"{r}/git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return httpx.Response(201, json={})
        if m == "PATCH" and path.startswith(f"{r}/git/refs/heads/"):
            self.refs[path.split("/git/refs/heads/", 1)[1]] = body["sha"]
            return httpx.Response(200, json={})
        if m == "GET" and path.startswith(f"{r}/compare/"):
            a, b = (self.refs.get(x, x) for x in path.split("/compare/", 1)[1].split("..."))
            a = next(s for s in self.commits if s.startswith(a))
            b = next(s for s in self.commits if s.startswith(b))
            if a == b:
                return httpx.Response(200, json={"status": "identical", "ahead_by": 0, "behind_by": 0})
            ahead, behind = self._only(b, a), self._only(a, b)
            status = "ahead" if not behind else "behind" if not ahead else "diverged"
            return httpx.Response(200, json={"status": status, "ahead_by": len(ahead), "behind_by": len(behind)})
        if m == "GET" and path == r:
            return httpx.Response(200, json={"default_branch": "main"})
        if m == "POST" and path == f"{r}/pulls":
            n = len(self.pulls) + 1
            self.pulls[n] = {**body, "number": n, "state": "open",
                             "html_url": f"https://github.com/gizmo385/alpenglow/pull/{n}"}
            return httpx.Response(201, json=self.pulls[n])
        if m == "GET" and path.startswith(f"{r}/pulls/"):
            n = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=self.pulls[n]) if n in self.pulls else httpx.Response(404, json={})
        return httpx.Response(500, json={"message": f"unexpected {m} {path}"})


def fake_app(gh: FakeGitHub) -> GitHubApp:
    return GitHubApp("12345", PEM, client=httpx.Client(base_url="https://api.github.com",
                                                        transport=httpx.MockTransport(gh.handler)))


def test_opens_then_updates_a_draft_pull_request():
    gh = FakeGitHub()
    app = fake_app(gh)
    first = tgz({"work/repo/a.py": b"new\n", "work/repo/keep.txt": b"keep\n", "work/repo/added.md": b"# hi\n"})
    pr = app.open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/assistant-abc", first, "Fix a", "body")
    assert pr.created and pr.number == 1 and pr.url.endswith("/pull/1")
    assert gh.pulls[1]["draft"] is True and gh.pulls[1]["base"] == "main" and gh.pulls[1]["head"] == "claude/assistant-abc"
    assert gh.files_at("claude/assistant-abc") == {"a.py": b"new\n", "keep.txt": b"keep\n", "added.md": b"# hi\n"}
    assert gh.files_at("main") == {"a.py": b"old\n", "gone.txt": b"bye\n", "keep.txt": b"keep\n"}
    # The token is for this repo and these two permissions only.
    assert gh.tokens[-1] == {"repositories": ["alpenglow"], "permissions": {"contents": "write", "pull_requests": "write"}}

    # A later click: a new commit on the same branch, the same PR.
    second = tgz({"work/repo/a.py": b"newer\n", "work/repo/keep.txt": b"keep\n", "work/repo/added.md": b"# hi\n"})
    again = app.open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/assistant-abc", second, "Fix a", "body",
                               existing=1)
    assert not again.created and again.number == 1 and len(gh.pulls) == 1
    assert gh.commits[again.commit]["parents"] == [pr.commit]
    assert gh.files_at("claude/assistant-abc")["a.py"] == b"newer\n"
    with pytest.raises(GitHubError, match="already has these changes"):
        app.open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/assistant-abc", second, "Fix a", "body", existing=1)


def test_refuses_when_theres_nothing_to_do_or_no_access():
    gh = FakeGitHub()
    unchanged = tgz({"work/repo/a.py": b"old\n", "work/repo/gone.txt": b"bye\n", "work/repo/keep.txt": b"keep\n"})
    with pytest.raises(GitHubError, match="no changes"):
        fake_app(gh).open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/b", unchanged, "t", "body")
    with pytest.raises(GitHubError, match="isn't installed"):
        fake_app(FakeGitHub(installed=False)).open_or_update("gizmo385/alpenglow", "abc", "claude/b", unchanged, "t", "body")
    with pytest.raises(GitHubError, match="not a repo"):
        fake_app(gh).repo_token("../etc")
    for bad in ("main", "claude/../main", "refs/heads/main", "claude/"):
        with pytest.raises(GitHubError, match="only claude/ branches"):
            fake_app(gh).open_or_update("gizmo385/alpenglow", gh.base[:12], bad, unchanged, "t", "body")


def test_a_repo_copy_updated_since_the_branch_was_made_is_merged_in():
    """After the repo copy was updated to a newer main, the next update to
    the pull request has that commit as a second parent, so the pull request
    shows only the conversation's changes."""
    gh = FakeGitHub()
    app = fake_app(gh)
    first = tgz({"work/repo/a.py": b"new\n", "work/repo/keep.txt": b"keep\n"})
    pr = app.open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/assistant-abc", first, "Fix a", "body")
    assert app.behind("gizmo385/alpenglow", gh.base) == {"behind": 0, "ref": "main"}

    newer = gh.push_main({"a.py": b"old\n", "keep.txt": b"keep\n", "upstream.md": b"theirs\n"})
    assert app.behind("gizmo385/alpenglow", gh.base) == {"behind": 1, "ref": "main"}
    updated = tgz({"work/repo/a.py": b"newer\n", "work/repo/keep.txt": b"keep\n", "work/repo/upstream.md": b"theirs\n"})
    again = app.open_or_update("gizmo385/alpenglow", newer, "claude/assistant-abc", updated, "Fix a", "body",
                               existing=pr.number)
    assert gh.commits[again.commit]["parents"] == [pr.commit, newer]
    assert gh.files_at("claude/assistant-abc") == {"a.py": b"newer\n", "keep.txt": b"keep\n", "upstream.md": b"theirs\n"}

    # From then on the branch has main in it: plain commits again.
    last = tgz({"work/repo/a.py": b"newest\n", "work/repo/keep.txt": b"keep\n", "work/repo/upstream.md": b"theirs\n"})
    third = app.open_or_update("gizmo385/alpenglow", newer, "claude/assistant-abc", last, "Fix a", "body",
                               existing=pr.number)
    assert gh.commits[third.commit]["parents"] == [again.commit]


def test_a_copy_of_the_servers_checkout_opens_only_what_the_conversation_changed():
    """The copy had a local commit (notes.md) and a pending pin (keep.txt) that
    GitHub doesn't: the pull request has only the conversation's a.py."""
    gh = FakeGitHub()
    app = fake_app(gh)
    since = {"a.py": blob_sha(b"old\n"), "gone.txt": blob_sha(b"bye\n"), "keep.txt": blob_sha(b"pinned\n"),
             "notes.md": blob_sha(b"local\n")}
    ws = tgz({"work/repo/a.py": b"mine\n", "work/repo/gone.txt": b"bye\n", "work/repo/keep.txt": b"pinned\n",
              "work/repo/notes.md": b"local\n"})
    app.open_or_update("gizmo385/alpenglow", gh.base[:12], "claude/assistant-srv", ws, "t", "body", since=since)
    assert gh.files_at("claude/assistant-srv") == {"a.py": b"mine\n", "gone.txt": b"bye\n", "keep.txt": b"keep\n"}
