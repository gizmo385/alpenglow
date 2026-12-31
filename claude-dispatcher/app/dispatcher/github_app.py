"""Pull requests from a session's changes, through a GitHub App.

A session agent works on a copy of its repo and can't push: it has no
credentials, and its egress proxy wouldn't let it. When someone has read the
diff on the run page and clicks **Open pull request**, the dispatcher does it
instead:

1. It reads the repo copy out of the session's saved workspace (the gzipped
   tar the job handed back) without unpacking it: only regular files under
   ``work/repo/``, read into memory.
2. It compares them with the commit the session started from, by git blob id,
   to find what was added, changed and deleted.
3. With a short-lived installation token for that one repo (contents and pull
   requests, nothing else), it makes the blobs, a tree on top of that commit,
   a commit, a ``claude/<session>`` branch and a draft pull request. A later
   click adds a new commit to the same branch, so the PR shows each update.

The App's private key is a file only the dispatcher can read
(``GITHUB_APP_KEY_FILE``); no job ever gets it or a token made from it. The
App should be installed on the repos agents may open PRs for and no others.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import posixpath
import re
import tarfile
import time
from dataclasses import dataclass

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

API = "https://api.github.com"
TIMEOUT = 30
# Per file and in all: a PR from a session is a code change, not a data dump.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_FILES = 500
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH = re.compile(r"claude/[A-Za-z0-9_-][A-Za-z0-9_.-]*")


class GitHubError(Exception):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str, private_key_pem: bytes, now: float | None = None) -> str:
    """The App's own token (RS256 JWT), good for nine minutes."""
    t = int(now if now is not None else time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iat": t - 60, "exp": t + 540, "iss": app_id}, separators=(",", ":")).encode())
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    signature = key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64url(signature)}"


def blob_sha(content: bytes) -> str:
    """Git's id for a file's content."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


@dataclass(frozen=True)
class File:
    content: bytes
    mode: str  # "100644" or "100755"


def workspace_repo(state: bytes) -> dict[str, File]:
    """The repo copy's files from a session's saved workspace, by path.
    Read in memory, never extracted; anything but a regular file with a
    clean relative path under work/repo/ is skipped, as is .git/."""
    files: dict[str, File] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(state), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or not member.name.startswith("work/repo/"):
                    continue
                path = member.name[len("work/repo/"):]
                clean = posixpath.normpath(path)
                if clean != path or clean.startswith(("/", "../")) or clean == ".." or "\\" in path:
                    continue
                if clean == ".git" or clean.startswith(".git/"):
                    continue
                if member.size > MAX_FILE_BYTES:
                    raise GitHubError(f"{clean} is {member.size // (1024 * 1024)} MB, over the "
                                      f"{MAX_FILE_BYTES // (1024 * 1024)} MB a pull request may carry per file")
                total += member.size
                if total > 4 * MAX_TOTAL_BYTES:
                    raise GitHubError("the repo copy is too big to read")
                f = tar.extractfile(member)
                if f is None:
                    continue
                files[clean] = File(f.read(), "100755" if member.mode & 0o111 else "100644")
    except (tarfile.TarError, EOFError, OSError) as err:
        raise GitHubError(f"couldn't read the saved workspace: {err}") from err
    return files


@dataclass(frozen=True)
class Change:
    path: str
    file: File | None  # None: deleted


def changes_against(base_tree: list[dict], files: dict[str, File], paths: tuple[str, ...] = ()) -> list[Change]:
    """What differs between a commit's tree (GitHub's recursive tree
    listing) and the repo copy. With ``paths`` (the agent's repo input was
    narrowed to some folders), only those are compared. Links and submodules
    are never copied into a job, so they're left alone."""

    def inside(p: str) -> bool:
        return not paths or any(p == x or p.startswith(x + "/") for x in paths)

    base = {e["path"]: e for e in base_tree if e.get("type") == "blob" and inside(e["path"])}
    skipped = {e["path"] for e in base_tree if e.get("mode") in ("120000", "160000")}
    out: list[Change] = []
    for path, f in sorted(files.items()):
        if path in skipped or not inside(path):
            continue
        old = base.get(path)
        if old is None or old.get("sha") != blob_sha(f.content) or old.get("mode") != f.mode:
            out.append(Change(path, f))
    for path, e in sorted(base.items()):
        if e.get("mode") in ("120000", "160000"):
            continue
        if path not in files:
            out.append(Change(path, None))
    return out


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    branch: str
    commit: str
    created: bool


def _pull_info(pr: dict) -> dict:
    state = "merged" if pr.get("merged_at") else "open" if pr.get("state") == "open" else "closed"
    return {
        "state": state,
        "at": pr.get("merged_at") or pr.get("closed_at"),
        "by": (pr.get("merged_by") or {}).get("login") if state == "merged" else None,
    }


class GitHubApp:
    def __init__(self, app_id: str, private_key_pem: bytes, client: httpx.Client | None = None):
        self.app_id = app_id
        self.key = private_key_pem
        self.client = client or httpx.Client(base_url=API, timeout=TIMEOUT)

    def _call(self, method: str, path: str, token: str, body: dict | None = None, ok404: bool = False) -> dict | None:
        resp = self.client.request(
            method, path, json=body,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "claude-dispatcher"},
        )
        if ok404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            try:
                why = resp.json().get("message", "")
            except ValueError:
                why = resp.text[:200]
            raise GitHubError(f"GitHub said {resp.status_code} to {method} {path.split('?')[0]}: {why}")
        return resp.json() if resp.content else {}

    def repo_token(self, repo: str) -> str:
        """An installation token for this one repo: contents and pull
        requests, an hour at most."""
        if not _REPO.fullmatch(repo) or ".." in repo or repo.startswith("."):
            raise GitHubError(f"not a repo: {repo!r}")
        jwt = app_jwt(self.app_id, self.key)
        inst = self._call("GET", f"/repos/{repo}/installation", jwt, ok404=True)
        if inst is None:
            raise GitHubError(f"the GitHub App isn't installed on {repo}")
        got = self._call("POST", f"/app/installations/{inst['id']}/access_tokens", jwt, {
            "repositories": [repo.split("/")[1]],
            "permissions": {"contents": "write", "pull_requests": "write"},
        })
        return got["token"]

    def pull_state(self, repo: str, number: int) -> str | None:
        """"open", "merged" or "closed" (without merging), or None if it's gone."""
        info = self.pull_info(repo, number)
        return info["state"] if info else None

    def pull_info(self, repo: str, number: int) -> dict | None:
        """A pull request's state ("open", "merged" or "closed"), when it
        was merged or closed, and who merged it; None if it's gone."""
        pr = self._call("GET", f"/repos/{repo}/pulls/{number}", self.repo_token(repo), ok404=True)
        return _pull_info(pr) if pr is not None else None

    def behind(self, repo: str, commit: str, ref: str | None = None) -> dict:
        """How far ``commit`` (a repo copy's) is behind ``ref`` (the default
        branch when None): how many commits it's missing, and that branch."""
        token = self.repo_token(repo)
        ref = ref or self._call("GET", f"/repos/{repo}", token)["default_branch"]
        got = self._call("GET", f"/repos/{repo}/compare/{commit}...{ref}?per_page=1", token)
        return {"behind": int(got.get("ahead_by") or 0), "ref": ref}

    def pulls_for_branch(self, repo: str, branch: str) -> list[dict]:
        """Every pull request from ``branch`` (any state), each with its
        number, url, when it was opened, its state as in pull_info, and when
        each of its commits was made, oldest first (history.py)."""
        if not BRANCH.fullmatch(branch):
            raise GitHubError(f"not a claude/ branch: {branch!r}")
        token = self.repo_token(repo)
        owner = repo.split("/")[0]
        found = self._call("GET", f"/repos/{repo}/pulls?state=all&per_page=20&head={owner}:{branch}", token) or []
        out = []
        for pr in found if isinstance(found, list) else []:
            commits = self._call("GET", f"/repos/{repo}/pulls/{pr['number']}/commits?per_page=100", token) or []
            out.append({
                **_pull_info(pr), "number": pr["number"], "url": pr.get("html_url"), "opened_at": pr.get("created_at"),
                "commits": [c["commit"]["committer"]["date"] for c in commits if isinstance(c, dict)],
            })
        return sorted(out, key=lambda p: p["opened_at"] or "")

    def open_or_update(
        self, repo: str, base_commit: str, branch: str, state: bytes, title: str, body: str,
        paths: tuple[str, ...] = (), existing: int | None = None, base_branch: str | None = None,
        files: dict[str, File] | None = None, since: dict[str, str] | None = None,
    ) -> PullRequest:
        """``since``: the blob id of each file in the copy the workspace
        started from, when that isn't ``base_commit`` (a copy of the server's
        checkout): only files changed since then go in."""
        # The token could push anywhere; this only ever writes claude/ branches.
        if not BRANCH.fullmatch(branch):
            raise GitHubError(f"won't push to {branch!r}: only claude/ branches")
        token = self.repo_token(repo)
        commit = self._call("GET", f"/repos/{repo}/commits/{base_commit}", token)
        base_sha, base_tree_sha = commit["sha"], commit["commit"]["tree"]["sha"]
        tree = self._call("GET", f"/repos/{repo}/git/trees/{base_tree_sha}?recursive=1", token)
        if tree.get("truncated"):
            raise GitHubError(f"{repo} is too big to compare file by file")
        current = files if files is not None else workspace_repo(state)
        changes = changes_against(tree["tree"], current, paths)
        if since is not None:
            changes = [c for c in changes
                       if since.get(c.path) != (blob_sha(c.file.content) if c.file else None)]
        if not changes:
            raise GitHubError("the repo copy has no changes to open a pull request for")
        if len(changes) > MAX_FILES:
            raise GitHubError(f"{len(changes)} files changed, over the {MAX_FILES} a pull request may carry")
        if sum(len(c.file.content) for c in changes if c.file) > MAX_TOTAL_BYTES:
            raise GitHubError(f"the change is over {MAX_TOTAL_BYTES // (1024 * 1024)} MB")

        entries = []
        for c in changes:
            if c.file is None:
                entries.append({"path": c.path, "mode": "100644", "type": "blob", "sha": None})
                continue
            blob = self._call("POST", f"/repos/{repo}/git/blobs", token, {
                "content": base64.b64encode(c.file.content).decode(), "encoding": "base64",
            })
            entries.append({"path": c.path, "mode": c.file.mode, "type": "blob", "sha": blob["sha"]})
        new_tree = self._call("POST", f"/repos/{repo}/git/trees", token, {"base_tree": base_tree_sha, "tree": entries})

        ref = self._call("GET", f"/repos/{repo}/git/ref/heads/{branch}", token, ok404=True)
        parent = ref["object"]["sha"] if ref else base_sha
        parents = [parent]
        if ref:
            head = self._call("GET", f"/repos/{repo}/git/commits/{parent}", token)
            if head["tree"]["sha"] == new_tree["sha"]:
                raise GitHubError("the pull request already has these changes")
            # The repo copy was updated to a newer commit since the branch was
            # made: make that commit a parent too (a merge), so the pull
            # request shows only the conversation's changes, not what came
            # into the base branch meanwhile.
            since = self._call("GET", f"/repos/{repo}/compare/{base_sha}...{parent}?per_page=1", token)
            if since.get("status") not in ("ahead", "identical"):
                parents.append(base_sha)
        message = title if ref is None else f"{title} (update)"
        new_commit = self._call("POST", f"/repos/{repo}/git/commits", token, {
            "message": message, "tree": new_tree["sha"], "parents": parents,
        })
        if ref is None:
            self._call("POST", f"/repos/{repo}/git/refs", token, {"ref": f"refs/heads/{branch}", "sha": new_commit["sha"]})
        else:
            self._call("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", token, {"sha": new_commit["sha"]})

        if existing is not None:
            pr = self._call("GET", f"/repos/{repo}/pulls/{existing}", token, ok404=True)
            if pr is not None and pr.get("state") == "open":
                return PullRequest(pr["number"], pr["html_url"], branch, new_commit["sha"], created=False)
        base_branch = base_branch or self._call("GET", f"/repos/{repo}", token)["default_branch"]
        pr = self._call("POST", f"/repos/{repo}/pulls", token, {
            "title": title, "body": body, "head": branch, "base": base_branch, "draft": True,
        })
        return PullRequest(pr["number"], pr["html_url"], branch, new_commit["sha"], created=True)

    def open_files(self, repo: str, branch: str, files: dict[str, bytes], title: str, body: str) -> PullRequest:
        """A draft pull request against the default branch that sets
        ``files`` (path: content) and touches nothing else (the agent
        editor's Open a pull request)."""
        token = self.repo_token(repo)
        default = self._call("GET", f"/repos/{repo}", token)["default_branch"]
        return self.open_or_update(
            repo, default, branch, b"", title, body, paths=tuple(files), base_branch=default,
            files={p: File(c, "100644") for p, c in files.items()},
        )
