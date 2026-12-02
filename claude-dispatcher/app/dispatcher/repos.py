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
"""

from __future__ import annotations

import io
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


def build(repo: str, archive: bytes, paths: tuple[str, ...] = (), max_bytes: int = MAX_BYTES) -> Snapshot:
    """Repack GitHub's .tar.gz of ``repo`` into the tar a job unpacks."""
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
            dst.addfile(info, src.extractfile(member) if member.isfile() else None)
            files += member.isfile()
    if paths and files == 0:
        raise RepoError(f"none of {', '.join(paths)} is in {repo}")
    return Snapshot(repo=repo, commit=commit, tar=out.getvalue(), files=files)


def fetch(spec: RepoInput, client: httpx.Client | None = None) -> Snapshot:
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
    return (
        f"A copy of the GitHub repo {snapshot.repo} at commit {snapshot.commit[:12]}{ref} is in /work/repo{where}. "
        "It's the committed code our home server runs from: read it with Read, Grep and Glob. "
        "It's a copy, so changing it changes nothing. Files that aren't committed, such as .env files, aren't in it."
    )
