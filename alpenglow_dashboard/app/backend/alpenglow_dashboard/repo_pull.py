"""Pull from GitHub: bring the server's checkout (``/services``) up to date with
``main`` on GitHub, the way ``git pull`` by hand would, but never with a merge
commit and never leaving the checkout half-changed.

- ``POST /api/repo/check`` (admins): fetch GitHub's ``main`` and say what a
  pull would do: the commits coming in, the server's own local commits that
  would be replayed on top, the files and services that change, and anything
  that stops it. Nothing in the checkout changes.
- ``POST /api/repo/pull`` (admins) with ``{"head", "upstream"}`` from the
  check: do it, only if the checkout's HEAD and GitHub's ``main`` are still
  the commits the person read. Otherwise nothing happens (409).

How it moves the checkout, under the same lock as repins and Commit to server:

1. **Fast-forward** when the server has no commits of its own: ``git merge
   --ff-only``, which moves ``main`` forward or refuses. It never merges.
2. **Rebase** when it does (Commit to server, ``AUTO_UPDATE_COMMIT``): the
   local commits are replayed onto GitHub's ``main`` in a scratch worktree, so
   the real checkout never holds a half-done rebase. Commits GitHub already
   has (a Commit to server fix later merged as a pull request) are dropped.
   If any commit conflicts, the scratch copy is thrown away and nothing
   changes. Otherwise ``main`` moves to the result with ``git reset --keep``.
3. Both refuse, changing nothing, if a file with uncommitted edits (an Update
   button's pins) would be changed, or an untracked file would be overwritten.
   Uncommitted edits to other files are left as they are.

The checkout must be on ``main`` with no merge, rebase or cherry-pick in
progress. Fetching needs no credentials (the repo is public); git hooks are
off for every command, and nothing is ever pushed. Nothing is restarted: the
answer lists the services whose files changed.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import audit, mock, repin
from .auth import Identity

log = logging.getLogger("alpenglow.repo_pull")
router = APIRouter(prefix="/api/repo", tags=["repo"])

SELF_SERVICE = "alpenglow_dashboard"
SHA = re.compile(r"[0-9a-f]{40}")
_MAX_LISTED = 50  # commits listed per side
_MAX_PATCH = 400_000  # characters of the incoming diff sent to the page
_TIMEOUT_FETCH = 120
_TIMEOUT_REBASE = 180


class PullError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def remote_url() -> str:
    return os.environ.get("REPO_PULL_URL", "https://github.com/gizmo385/alpenglow.git").strip()


def branch() -> str:
    return os.environ.get("REPO_PULL_BRANCH", "main").strip() or "main"


def _committer() -> tuple[str, str]:
    raw = os.environ.get("REPO_PULL_GIT_COMMITTER") or "Alpenglow dashboard <dashboard@alpenglow.local>"
    name, _, email = raw.partition("<")
    return name.strip() or "Alpenglow dashboard", email.rstrip(">").strip() or "dashboard@alpenglow.local"


# ── git ─────────────────────────────────────────────────────────────────


def _git(where: Path, *args: str) -> list[str]:
    # safe.directory: .git may belong to someone other than the file owner we
    # run as. Hooks off: nothing in .git/hooks runs on the dashboard's behalf.
    # No credential helper or prompt: GitHub is read anonymously.
    return ["git", "-c", f"safe.directory={where}", "-c", "core.hooksPath=/dev/null",
            "-c", "credential.helper=", "-c", "protocol.ext.allow=never", "-c", "rerere.enabled=false", *args]


async def _run(where: Path, *args: str, timeout: float = 60) -> tuple[int, str]:
    return await repin._run(_git(where, *args), where, timeout)


async def _ok(where: Path, *args: str, timeout: float = 60) -> str:
    rc, out = await _run(where, *args, timeout=timeout)
    if rc != 0:
        raise PullError(409, (out.strip().splitlines() or [f"git {args[0]} failed"])[-1][:300])
    return out


async def _is_ancestor(root: Path, a: str, b: str) -> bool:
    rc, _ = await _run(root, "merge-base", "--is-ancestor", a, b)
    return rc == 0


def _same_repo(a: str, b: str) -> bool:
    """Whether two remote URLs name the same GitHub repo (https or ssh)."""
    def norm(u: str) -> str:
        u = u.strip().removesuffix("/").removesuffix(".git").lower()
        u = re.sub(r"^(git@|ssh://git@)github\.com[:/]", "github.com/", u)
        return re.sub(r"^https?://(www\.)?", "", u)
    return norm(a) == norm(b)


async def _state_problems(root: Path) -> list[str]:
    """Why the checkout isn't in a state to pull into, whatever GitHub has."""
    rc, ref = await _run(root, "symbolic-ref", "-q", "HEAD")
    want = f"refs/heads/{branch()}"
    if rc != 0:
        return [f"the server's checkout isn't on a branch (detached HEAD); check out {branch()} first"]
    if ref.strip() != want:
        return [f"the server's checkout is on {ref.strip().removeprefix('refs/heads/')}, not {branch()}"]
    out = []
    for marker, what in (("MERGE_HEAD", "a merge"), ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase"),
                         ("CHERRY_PICK_HEAD", "a cherry-pick"), ("REVERT_HEAD", "a revert")):
        rc, path = await _run(root, "rev-parse", "--git-path", marker)
        p = Path(path.strip())
        if rc == 0 and (p if p.is_absolute() else root / p).exists():
            out.append(f"the server's checkout is in the middle of {what}; finish or abort it first")
    return list(dict.fromkeys(out))


async def _fetch(root: Path) -> str:
    """Fetch GitHub's branch; return its commit. Updates ``origin/<branch>`` too
    when origin is the same repo, so ``git status`` on the server agrees."""
    url, br = remote_url(), branch()
    rc, origin = await _run(root, "remote", "get-url", "origin")
    if rc == 0 and _same_repo(origin, url):
        spec, ref = f"+refs/heads/{br}:refs/remotes/origin/{br}", f"refs/remotes/origin/{br}"
    else:
        spec, ref = f"refs/heads/{br}", "FETCH_HEAD"
    rc, out = await _run(root, "fetch", "--quiet", "--no-tags", url, spec, timeout=_TIMEOUT_FETCH)
    if rc != 0:
        raise PullError(502, "couldn't fetch from GitHub: " + (out.strip().splitlines() or ["git fetch failed"])[-1][:300])
    return (await _ok(root, "rev-parse", f"{ref}^{{commit}}")).strip()


_FMT = "%H%x1f%s%x1f%an%x1f%aI"


def _commits(out: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        mark = ""
        if line[:1] in "=+-<>" and line[1:2] == " ":
            mark, line = line[0], line[2:]
        parts = line.split("\x1f")
        if len(parts) == 4:
            rows.append({"sha": parts[0], "subject": parts[1], "author": parts[2], "date": parts[3],
                         "upstreamed": mark == "="})
    return rows


def _z(out: str) -> list[str]:
    return [p for p in out.split("\0") if p]


async def _changed_files(root: Path, base: str, upstream: str) -> list[dict]:
    status: dict[str, str] = {}
    entries = _z(await _ok(root, "diff", "--no-renames", "--name-status", "-z", base, upstream))
    for code, path in zip(entries[::2], entries[1::2]):
        status[path] = {"A": "added", "D": "deleted"}.get(code[:1], "modified")
    files = []
    for entry in _z(await _ok(root, "diff", "--no-renames", "--numstat", "-z", base, upstream)):
        added, removed, path = (entry.split("\t", 2) + ["", ""])[:3]
        files.append({"path": path, "status": status.get(path, "modified"),
                      "added": int(added) if added.isdigit() else 0,
                      "removed": int(removed) if removed.isdigit() else 0})
    return files


async def _uncommitted(root: Path) -> tuple[list[str], list[str]]:
    """(tracked files with uncommitted edits, untracked paths)."""
    edited = _z(await _ok(root, "diff", "--name-only", "--no-renames", "-z", "HEAD"))
    untracked = _z(await _ok(root, "ls-files", "--others", "--exclude-standard", "--directory", "-z"))
    return edited, untracked


def _blocked_by_local_files(files: list[dict], edited: list[str], untracked: list[str]) -> list[str]:
    out = []
    edited_set = set(edited)
    for f in files:
        if f["path"] in edited_set:
            out.append(f"{f['path']} has uncommitted edits on the server and GitHub changed it too: "
                       "commit or discard them first")
        if f["status"] == "added" and any(f["path"] == u or (u.endswith("/") and f["path"].startswith(u))
                                          for u in untracked):
            out.append(f"{f['path']} exists on the server but isn't tracked, and GitHub adds it: move it aside first")
    return out


def services_for(paths: list[str], root: Path) -> list[str]:
    tops = {p.split("/", 1)[0] for p in paths if "/" in p}
    return sorted(t for t in tops if (root / t / "compose.yaml").is_file())


# ── the scratch rebase ──────────────────────────────────────────────────


class _Scratch:
    """A throwaway worktree of the checkout's HEAD, owned by the checkout's owner."""

    def __init__(self, root: Path):
        self.root = root

    async def __aenter__(self) -> Path:
        await _run(self.root, "worktree", "prune")
        self.dir = Path(tempfile.mkdtemp(prefix="alpenglow-pull-"))
        owner = repin._owner(self.root)
        if owner:
            os.chown(self.dir, *owner)
        self.path = self.dir / "wt"
        await _ok(self.root, "worktree", "add", "--detach", "--quiet", str(self.path), "HEAD")
        return self.path

    async def __aexit__(self, *exc) -> None:
        rc, out = await _run(self.root, "worktree", "remove", "--force", str(self.path))
        if rc != 0:
            log.warning("repo pull: couldn't remove the scratch worktree: %s", out.strip()[-200:])
        shutil.rmtree(self.dir, ignore_errors=True)
        await _run(self.root, "worktree", "prune")


async def _rebase(root: Path, upstream: str) -> tuple[str | None, str]:
    """Replay HEAD's own commits onto ``upstream`` in a scratch worktree.

    Returns (new tip, "") or (None, why it conflicted). The checkout itself
    isn't touched either way; the new commits are left in the object store
    for :func:`pull` to move ``main`` to.
    """
    name, email = _committer()
    async with _Scratch(root) as wt:
        rc, out = await _run(wt, "-c", f"user.name={name}", "-c", f"user.email={email}",
                             "rebase", "--no-autostash", "--no-autosquash", "--empty=drop", "--no-update-refs",
                             upstream, timeout=_TIMEOUT_REBASE)
        if rc == 0:
            return (await _ok(wt, "rev-parse", "HEAD")).strip(), ""
        rc_head, stopped = await _run(wt, "log", "-1", "--format=%h %s", "REBASE_HEAD")
        conflicted = _z((await _run(wt, "diff", "--name-only", "-z", "--diff-filter=U"))[1])
        await _run(wt, "rebase", "--abort")
        if rc_head == 0 and stopped.strip():
            where = f" in {', '.join(conflicted[:5])}" if conflicted else ""
            return None, (f"the server's commit {stopped.strip()[:120]} conflicts with GitHub's {branch()}{where}: "
                          "rebase it by hand")
        return None, "couldn't replay the server's commits: " + (out.strip().splitlines() or ["rebase failed"])[-1][:300]


# ── the two steps ───────────────────────────────────────────────────────


async def _plan(root: Path) -> dict:
    """What a pull would do now. Call holding :func:`repin.repo_lock`."""
    found = await _state_problems(root)
    upstream = await _fetch(root)
    head = (await _ok(root, "rev-parse", "HEAD")).strip()
    plan: dict = {"remote": remote_url(), "branch": branch(), "head": head, "upstream": upstream,
                  "incoming": [], "incomingTotal": 0, "local": [], "files": [], "services": [],
                  "selfUpdate": False, "uncommitted": [], "patch": "", "patchTruncated": False}
    if head == upstream or await _is_ancestor(root, upstream, head):
        local = _commits(await _ok(root, "log", f"--format={_FMT}", f"{upstream}..{head}"))
        return {**plan, "mode": "up-to-date" if head == upstream else "local-only", "local": local,
                "problems": found, "canPull": False}
    base = (await _ok(root, "merge-base", head, upstream)).strip()
    mode = "fast-forward" if base == head else "rebase"
    total = int((await _ok(root, "rev-list", "--count", f"{base}..{upstream}")).strip() or 0)
    incoming = _commits(await _ok(root, "log", f"--max-count={_MAX_LISTED}", f"--format={_FMT}", f"{base}..{upstream}"))
    local: list[dict] = []
    if mode == "rebase":
        local = _commits(await _ok(root, "log", "--reverse", "--cherry-mark", "--right-only", "--no-merges",
                                   f"--format=%m {_FMT}", f"{upstream}...{head}"))
        if (await _ok(root, "rev-list", "--merges", f"{base}..{head}")).strip():
            found.append("the server's checkout has merge commits of its own; a rebase would flatten them, "
                         "so pull by hand")
    files = await _changed_files(root, base, upstream)
    edited, untracked = await _uncommitted(root)
    found += _blocked_by_local_files(files, edited, untracked)
    patch = await _ok(root, "diff", "--no-renames", "--no-color", base, upstream)
    services = services_for([f["path"] for f in files], root)
    return {
        **plan, "mode": mode, "base": base, "incoming": incoming, "incomingTotal": total, "local": local,
        "files": files, "services": services, "selfUpdate": SELF_SERVICE in services,
        "uncommitted": edited, "patch": patch[:_MAX_PATCH], "patchTruncated": len(patch) > _MAX_PATCH,
        "problems": list(dict.fromkeys(found)), "canPull": not found,
    }


async def check() -> dict:
    root = repin.repo_root()
    async with repin.repo_lock():
        plan = await _plan(root)
        if plan["canPull"] and plan["mode"] == "rebase":
            # Try it now, so a conflict shows before anyone clicks.
            tip, why = await _rebase(root, plan["upstream"])
            if tip is None:
                plan["problems"].append(why)
                plan["canPull"] = False
    return plan


def _key(c: dict) -> tuple[str, str, str]:
    return (c["subject"], c["author"], c["date"])


async def pull(head: str, upstream: str, user: str) -> dict:
    """Move the checkout to GitHub's ``upstream``, if it's still the plan the person read."""
    root = repin.repo_root()
    async with repin.repo_lock():
        plan = await _plan(root)
        if plan["upstream"] != upstream:
            raise PullError(409, f"GitHub's {branch()} moved since you checked: check again")
        if plan["head"] != head:
            raise PullError(409, "the server's checkout changed since you checked: check again")
        if plan["mode"] in ("up-to-date", "local-only"):
            raise PullError(409, "there's nothing new on GitHub to pull")
        if not plan["canPull"]:
            raise PullError(409, "; ".join(plan["problems"]))
        rebased: list[dict] = []
        if plan["mode"] == "fast-forward":
            await _ok(root, "merge", "--ff-only", "--quiet", upstream)
        else:
            tip, why = await _rebase(root, upstream)
            if tip is None:
                raise PullError(409, why)
            new = _commits(await _ok(root, "log", "--reverse", f"--format={_FMT}", f"{upstream}..{tip}"))
            by_key = {_key(c): c["sha"] for c in new}
            rebased = [{"old": c["sha"], "new": by_key.get(_key(c)), "subject": c["subject"]} for c in plan["local"]]
            # Moves main and the files it changes; refuses, changing nothing,
            # if one of those has uncommitted edits.
            await _ok(root, "reset", "--keep", tip)
        now = (await _ok(root, "rev-parse", "HEAD")).strip()
    log.info("repo pull: %s %s..%s by %s (%s)", plan["mode"], head[:12], now[:12], user,
             ", ".join(f["path"] for f in plan["files"][:20]))
    await audit.record(user, ",".join(plan["services"]) or "repo", "repo-pull", "succeeded",
                       job_id=f"{head[:12]}..{now[:12]}")
    for r in rebased:
        # Commit to server's audit lines name the old commit: say where it went.
        await audit.record(user, "repo", "repo-pull-rebased", "succeeded",
                           job_id=f"{r['old'][:12]}->{(r['new'] or 'dropped')[:12]}")
    return {"mode": plan["mode"], "from": head, "now": now, "incoming": plan["incomingTotal"],
            "rebased": rebased, "files": plan["files"], "services": plan["services"],
            "selfUpdate": plan["selfUpdate"]}


# ── routes ──────────────────────────────────────────────────────────────


class PullBody(BaseModel):
    head: str
    upstream: str


def _user(request: Request) -> str:
    identity: Identity | None = getattr(request.state, "identity", None)
    return identity.user if identity else "unknown"


@router.post("/check")
async def post_check() -> dict:
    if mock.mock_enabled():
        return mock.mock_repo_check()
    try:
        return await check()
    except PullError as err:
        raise HTTPException(status_code=err.status, detail=err.detail) from err


@router.post("/pull")
async def post_pull(body: PullBody, request: Request) -> dict:
    if not (SHA.fullmatch(body.head) and SHA.fullmatch(body.upstream)):
        raise HTTPException(status_code=422, detail="head and upstream must be full commit ids")
    if mock.mock_enabled():
        return mock.mock_repo_pull()
    user = _user(request)
    try:
        return await pull(body.head, body.upstream, user)
    except PullError as err:
        log.warning("repo pull: refused for %s: %s", user, err.detail)
        await audit.record(user, "repo", "repo-pull", "rejected", stderr_tail=err.detail)
        raise HTTPException(status_code=err.status, detail=err.detail) from err
