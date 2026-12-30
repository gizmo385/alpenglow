"""The server's checkout as an agent's repo copy, for the claude-dispatcher.

A session agent's ``/work/repo`` can come from the server's own checkout
(``/services``) instead of GitHub, so it sees what the server runs: local
commits from Commit to server, and edits to tracked files that aren't
committed yet (an Update button's pins). Never an untracked or ignored file:
``.env`` files and the like stay out, as with GitHub's copy.

- ``GET /internal/checkout/snapshot?repo=owner/name``: a ``.tar.gz`` like
  GitHub's archive (``git archive HEAD``, one top folder, the commit in the
  pax header) with each tracked file that has uncommitted edits replaced by
  the file on disk, and each deleted one left out. Headers: ``X-Head`` (the
  checkout's HEAD), ``X-Base`` (the newest commit in HEAD's history that's on
  GitHub, which pull requests are based on), ``X-State`` (an id for HEAD plus
  those edits, to tell later whether anything changed).
- ``GET /internal/checkout/status?repo=&head=&state=``: what a snapshot would
  be now: ``{"head", "state", "behind"}``, where ``behind`` counts the
  commits since ``head`` (None if the checkout doesn't have it) and
  ``changed`` says whether the state differs at all.

Both need the dispatcher's runs token (``CLAUDE_DISPATCHER_TOKEN`` here,
``RUNS_API_TOKEN`` there) as a bearer token, and answer 404 without one and
for any repo other than the checkout's own. Nothing in the checkout changes:
no index, ref or object is written.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import io
import re
import subprocess
import tarfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

from . import repin, repo_pull
from .agents import dispatcher_token

router = APIRouter(prefix="/internal/checkout", tags=["checkout"])

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
# The same cap as the dispatcher's copy from GitHub (repos.MAX_BYTES).
MAX_BYTES = 200 * 1024 * 1024
_TIMEOUT = 60


def _check(request: Request) -> None:
    expected = dispatcher_token()
    if not expected:
        raise HTTPException(404)
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
        raise HTTPException(401)


async def _git(root: Path, *args: str) -> bytes:
    """Run git in the checkout as its owner, as repins do; its stdout as bytes."""
    owner = repin._owner(root)
    kw = {"user": owner[0], "group": owner[1], "extra_groups": [root.stat().st_gid]} if owner else {}
    try:
        proc = await asyncio.to_thread(
            subprocess.run, repo_pull._git(root, *args), cwd=str(root), env=repin._env(owner),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_TIMEOUT, **kw,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, f"git {args[0]} timed out") from None
    if proc.returncode != 0:
        why = (proc.stderr.decode(errors="replace").strip().splitlines() or [f"git {args[0]} failed"])[-1]
        raise HTTPException(409, why[:300])
    return proc.stdout


async def _checkout_repo(root: Path) -> str | None:
    """owner/name of the GitHub repo the checkout is a clone of."""
    try:
        url = (await _git(root, "remote", "get-url", "origin")).decode().strip()
    except HTTPException:
        url = repo_pull.remote_url()
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


async def _root_for(repo: str) -> Path:
    if not _REPO.fullmatch(repo):
        raise HTTPException(404)
    root = repin.repo_root()
    mine = await _checkout_repo(root)
    if not mine or mine.lower() != repo.lower():
        raise HTTPException(404, f"the server's checkout isn't {repo}")
    return root


async def _edits(root: Path) -> tuple[list[str], list[str]]:
    """Tracked files whose contents on disk differ from HEAD: (changed,
    deleted). Untracked and ignored files never count."""
    out = await _git(root, "diff", "--no-renames", "--name-status", "-z", "HEAD")
    fields = out.decode(errors="surrogateescape").split("\0")
    changed, deleted = [], []
    for status, path in zip(fields[::2], fields[1::2]):
        if not path:
            continue
        (deleted if status.startswith("D") else changed).append(path)
    return changed, deleted


def _state(head: str, root: Path, changed: list[str], deleted: list[str]) -> str:
    h = hashlib.sha256(head.encode())
    for path in sorted(changed):
        p = root / path
        h.update(b"\0C" + path.encode(errors="surrogateescape") + b"\0")
        h.update(p.read_bytes() if p.is_file() and not p.is_symlink() else b"")
    for path in sorted(deleted):
        h.update(b"\0D" + path.encode(errors="surrogateescape"))
    return h.hexdigest()[:40]


async def _base(root: Path, head: str) -> str:
    """The newest commit in HEAD's history that GitHub has: HEAD itself
    unless there are local commits. From the last fetch (a Pull from GitHub
    check fetches), so it may be older than GitHub's newest."""
    ref = f"refs/remotes/origin/{repo_pull.branch()}"
    try:
        upstream = (await _git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")).decode().strip()
        return (await _git(root, "merge-base", head, upstream)).decode().strip()
    except HTTPException:
        return head


def _overlay(archive: bytes, root: Path, changed: list[str], deleted: list[str]) -> bytes:
    """GitHub-style tarball: git's archive with edited files swapped for the
    ones on disk, deleted ones dropped, and nothing else added."""
    src = tarfile.open(fileobj=io.BytesIO(archive), mode="r:")
    swap, drop = set(changed), set(deleted)
    out = io.BytesIO()
    total = 0
    with src, tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT,
                           pax_headers=dict(src.pax_headers)) as dst:
        for member in src:
            _top, _, rel = member.name.partition("/")
            if rel in drop:
                continue
            if member.isfile() and rel in swap:
                p = root / rel
                if p.is_symlink() or not p.is_file():
                    continue
                data = p.read_bytes()
                info = tarfile.TarInfo(member.name)
                info.size, info.mtime = len(data), int(p.stat().st_mtime)
                info.mode = 0o755 if p.stat().st_mode & 0o111 else 0o644
                total += len(data)
                if total > MAX_BYTES:
                    raise HTTPException(413, "the checkout is too big to copy")
                dst.addfile(info, io.BytesIO(data))
                continue
            if member.isfile():
                total += member.size
                if total > MAX_BYTES:
                    raise HTTPException(413, "the checkout is too big to copy")
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
    return gzip.compress(out.getvalue(), compresslevel=1)


@router.get("/snapshot")
async def snapshot(request: Request, repo: str) -> Response:
    _check(request)
    root = await _root_for(repo)
    async with repin.repo_lock():
        head = (await _git(root, "rev-parse", "HEAD")).decode().strip()
        changed, deleted = await _edits(root)
        archive = await _git(root, "archive", "--format=tar", "--prefix=repo/", head)
        body = await asyncio.to_thread(_overlay, archive, root, changed, deleted)
        state = _state(head, root, changed, deleted)
    base = await _base(root, head)
    return Response(body, media_type="application/gzip",
                    headers={"X-Head": head, "X-Base": base, "X-State": state, "X-Edits": str(len(changed) + len(deleted))})


@router.get("/status")
async def status(request: Request, repo: str, head: str = "", state: str = "") -> dict:
    _check(request)
    root = await _root_for(repo)
    async with repin.repo_lock():
        now = (await _git(root, "rev-parse", "HEAD")).decode().strip()
        changed, deleted = await _edits(root)
        current = _state(now, root, changed, deleted)
    behind = None
    if _SHA.fullmatch(head):
        try:
            behind = int((await _git(root, "rev-list", "--count", f"{head}..{now}")).decode().strip() or 0)
        except HTTPException:
            behind = None
    return {"head": now, "state": current, "behind": behind, "changed": current != state,
            "edits": len(changed) + len(deleted)}
