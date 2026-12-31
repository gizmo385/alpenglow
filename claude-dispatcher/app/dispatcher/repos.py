"""Repo inputs: a snapshot of a GitHub repo, copied into a job's /work.

An agent whose ``agent.yaml`` has ``inputs.repo`` gets that repo at
``/work/repo``. The dispatcher downloads it from GitHub at the ref it names
(the default branch unless ``ref`` says otherwise), so the job sees only what
is committed: never the server's checkout, its ``.env`` files or anything
else gitignored. ``paths`` narrows it to some folders.

The snapshot never touches a disk. It's built in memory, sent to the job on
its stdin ahead of the prompt (``jobs.py``), and unpacked into /work, which is
a tmpfs inside the container, so it goes when the container does. Copying it
in through stdin rather than Docker's archive API is what makes this work
under gVisor too, where a tmpfs is invisible from outside the sandbox.

Only regular files and folders are kept, with clean relative names, owned by
the job's user. Links are dropped. Public repos only: a private one would
need a token, which belongs with the GitHub broker, not here.

With ``source: server`` the copy comes from the server's own checkout
instead, through the dashboard (``CHECKOUT_URL``, its
``/internal/checkout`` routes, with ``RUNS_API_TOKEN``): HEAD, with edits to
tracked files that aren't committed yet, never untracked or ignored files.
It's the same kind of tarball, so it's repacked the same way. Its ``base``
is the newest commit in its history that GitHub has, for pull requests.
"""

from __future__ import annotations

import dataclasses
import io
import os
import posixpath
import re
import tarfile
from dataclasses import dataclass

import httpx

from .config import RepoInput

CODELOAD = "https://codeload.github.com"
# /work is 512 MB; leave the job room to work.
MAX_BYTES = 200 * 1024 * 1024
DOWNLOAD_TIMEOUT = 60

_SHA = re.compile(r"[0-9a-f]{40}")


class RepoError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    repo: str
    commit: str  # the full commit id, from the archive's header
    tar: bytes  # uncompressed, entries under repo/
    files: int
    # Where it came from: "github", or "server" (the server's checkout), with
    # the commit GitHub has that pull requests start from (the same as
    # ``commit`` from GitHub), an id for the checkout's state including
    # uncommitted edits, and how many tracked files those edits touch.
    source: str = "github"
    base: str = ""
    state: str = ""
    edits: int = 0
    # Each file's git blob id, by path inside the repo (server copies only:
    # a pull request leaves out what the checkout has that GitHub doesn't).
    manifest: dict[str, str] | None = None

    def __post_init__(self):
        if not self.base:
            object.__setattr__(self, "base", self.commit)

    @property
    def source_info(self) -> dict:
        return {"source": self.source, "head": self.commit, "base": self.base, "state": self.state,
                "edits": self.edits}

    @property
    def label(self) -> str:
        """"gizmo385/alpenglow@e03d6ba1", for the run table and the page."""
        return f"{self.repo}@{self.commit[:12]}"


def _inside(path: str, paths: tuple[str, ...]) -> bool:
    return not paths or any(path == p or path.startswith(p + "/") for p in paths)


def _parent_of(path: str, paths: tuple[str, ...]) -> bool:
    return any(p.startswith(path + "/") for p in paths)


def _clean(name: str) -> str | None:
    """A member's path inside the repo, without GitHub's top folder, or None
    for the top folder itself or a name that tries to leave it."""
    _top, _, rest = name.partition("/")
    rest = posixpath.normpath(rest) if rest else ""
    if not rest or rest == "." or rest.startswith(("/", "../")) or rest == "..":
        return None
    return rest


def build(repo: str, archive: bytes, paths: tuple[str, ...] = (), max_bytes: int = MAX_BYTES,
          manifest: bool = False) -> Snapshot:
    """Repack GitHub's .tar.gz of ``repo`` into the tar a job unpacks."""
    from .github_app import blob_sha

    blobs: dict[str, str] = {}
    try:
        src = tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as err:
        raise RepoError(f"GitHub's archive of {repo} isn't a tarball: {err}") from err
    commit = str(src.pax_headers.get("comment", ""))
    if not _SHA.fullmatch(commit):
        raise RepoError(f"GitHub's archive of {repo} doesn't say which commit it is")
    out = io.BytesIO()
    total = files = 0
    with src, tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as dst:
        for member in src:
            path = _clean(member.name)
            if path is None or not (member.isfile() or member.isdir()):
                continue
            # Folders above a wanted one are kept, so it has somewhere to go.
            if not (_inside(path, paths) or (member.isdir() and _parent_of(path, paths))):
                continue
            if member.isfile():
                total += member.size
                if total > max_bytes:
                    raise RepoError(f"{repo} is over {max_bytes // (1024 * 1024)} MB; narrow it with inputs.repo.paths")
            info = tarfile.TarInfo(f"repo/{path}")
            info.type = member.type
            info.size = member.size if member.isfile() else 0
            info.mtime = member.mtime
            info.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
            info.uid = info.gid = 1000
            info.uname = info.gname = "node"
            if member.isfile() and manifest:
                data = src.extractfile(member).read()
                blobs[path] = blob_sha(data)
                dst.addfile(info, io.BytesIO(data))
            else:
                dst.addfile(info, src.extractfile(member) if member.isfile() else None)
            files += member.isfile()
    if paths and files == 0:
        raise RepoError(f"none of {', '.join(paths)} is in {repo}")
    return Snapshot(repo=repo, commit=commit, tar=out.getvalue(), files=files, manifest=blobs if manifest else None)


def checkout_url() -> str:
    return os.environ.get("CHECKOUT_URL", "").strip().rstrip("/")


def _checkout_auth() -> dict:
    return {"Authorization": f"Bearer {os.environ.get('RUNS_API_TOKEN', '')}"}


def fetch(spec: RepoInput, client: httpx.Client | None = None, source: str | None = None) -> Snapshot:
    """The copy ``spec`` asks for: from the server's checkout with ``source:
    server`` (``source`` overrides it), else from GitHub."""
    if (source or spec.source) == "server":
        return fetch_checkout(spec, client)
    return fetch_github(spec, client)


def fetch_checkout(spec: RepoInput, client: httpx.Client | None = None) -> Snapshot:
    """Download the server's checkout of ``spec.repo`` from the dashboard."""
    base = checkout_url()
    if not base or not os.environ.get("RUNS_API_TOKEN"):
        raise RepoError("the server's checkout isn't reachable: CHECKOUT_URL and RUNS_API_TOKEN are needed")
    url = f"{base}/internal/checkout/snapshot"
    try:
        if client is None:
            with httpx.Client(timeout=DOWNLOAD_TIMEOUT) as c:
                resp = c.get(url, params={"repo": spec.repo}, headers=_checkout_auth())
        else:
            resp = client.get(url, params={"repo": spec.repo}, headers=_checkout_auth())
    except httpx.HTTPError as err:
        raise RepoError(f"couldn't copy the server's checkout: {err}") from err
    if resp.status_code >= 400:
        try:
            why = resp.json().get("detail") or resp.status_code
        except ValueError:
            why = resp.status_code
        raise RepoError(f"the dashboard didn't copy the server's checkout of {spec.repo}: {why}")
    snap = build(spec.repo, resp.content, spec.paths, manifest=True)
    base_commit = resp.headers.get("x-base", "")
    try:
        edits = int(resp.headers.get("x-edits", "0"))
    except ValueError:
        edits = 0
    return dataclasses.replace(
        snap, source="server", base=base_commit if _SHA.fullmatch(base_commit) else snap.commit,
        state=resp.headers.get("x-state", "")[:64], edits=edits,
    )


def checkout_status(repo: str, head: str, state: str, client: httpx.Client | None = None) -> dict:
    """The server's checkout now, against a copy of it: its commits since
    ``head`` (None if unknown) and whether anything changed."""
    base = checkout_url()
    if not base:
        raise RepoError("CHECKOUT_URL isn't set")
    params = {"repo": repo, "head": head, "state": state}
    with (client or httpx.Client(timeout=DOWNLOAD_TIMEOUT)) as c:
        resp = c.get(f"{base}/internal/checkout/status", params=params, headers=_checkout_auth())
    if resp.status_code >= 400:
        raise RepoError(f"the dashboard answered {resp.status_code}")
    return resp.json()


def fetch_github(spec: RepoInput, client: httpx.Client | None = None) -> Snapshot:
    """Download ``spec.repo`` at ``spec.ref`` from GitHub and repack it."""
    ref = spec.ref or "HEAD"
    url = f"{CODELOAD}/{spec.repo}/tar.gz/{ref}"
    try:
        if client is None:
            with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as c:
                resp = c.get(url)
        else:
            resp = client.get(url)
    except httpx.HTTPError as err:
        raise RepoError(f"couldn't download {spec.repo} from GitHub: {err}") from err
    if resp.status_code == 404:
        raise RepoError(f"GitHub has no public repo {spec.repo} with a ref {ref!r}")
    if resp.status_code >= 400:
        raise RepoError(f"GitHub answered {resp.status_code} for {spec.repo}")
    return build(spec.repo, resp.content, spec.paths)


def prompt_note(snapshot: Snapshot, spec: RepoInput) -> str:
    """What the job is told about its copy."""
    where = f" (only {', '.join(spec.paths)})" if spec.paths else ""
    ref = f" on {spec.ref}" if spec.ref else ""
    if snapshot.source == "server":
        edits = (f", plus uncommitted edits to {snapshot.edits} tracked file{'' if snapshot.edits == 1 else 's'}"
                 if snapshot.edits else "")
        local = "" if snapshot.base == snapshot.commit else f" (GitHub has it up to {snapshot.base[:12]})"
        return (
            f"A copy of the server's own checkout of {snapshot.repo}, at commit {snapshot.commit[:12]}{local}{edits}, "
            f"is in /work/repo{where}. It's the code our home server runs from: read it with Read, Grep and Glob. "
            "It's a copy, so changing it changes nothing. Files that aren't tracked by git, such as .env files, "
            "aren't in it."
        )
    return (
        f"A copy of the GitHub repo {snapshot.repo} at commit {snapshot.commit[:12]}{ref} is in /work/repo{where}. "
        "It's the committed code our home server runs from: read it with Read, Grep and Glob. "
        "It's a copy, so changing it changes nothing. Files that aren't committed, such as .env files, aren't in it."
    )
