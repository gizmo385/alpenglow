"""Build the job and egress proxy images on the job daemon, from the repo.

There's no manual rebuild step. Each image is tagged with a hash of the files
it's built from (``claude-job:<hash>`` from ``job/``, ``claude-egress:<hash>``
from ``egress/``), and before every run the dispatcher hashes those folders
again and builds whatever tag is missing. So after a ``git pull`` that bumps
``CLAUDE_CODE_VERSION`` or edits the proxy, the next run builds and uses the
new image; nothing has to be restarted.

An agent with its own ``image/`` folder gets ``claude-agent-<name>:<hash>``,
built ``FROM`` the current job image (passed as the ``BASE`` build arg), and
rebuilt whenever either changes.

Swapping is safe by construction: a running job keeps the image it started
with, and the egress proxy is only replaced once no job of its profile is
running (``jobs.Runner.ensure_egress``). Older tags are removed after a build
when nothing uses them.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tarfile
import threading
from pathlib import Path

from docker.errors import APIError, BuildError, NotFound

log = logging.getLogger("dispatcher.images")

LABEL = "claude-dispatcher"
JOB_REPO = "claude-job"
EGRESS_REPO = "claude-egress"
AGENT_REPO = "claude-agent-{name}"
BUILD_TIMEOUT = 15 * 60
HASH_CHARS = 12


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def tree_hash(root: Path, salt: str = "") -> str:
    """A hash of every file's path, executable bit and contents under ``root``."""
    h = hashlib.sha256(salt.encode())
    for p in _files(root):
        rel = p.relative_to(root).as_posix()
        h.update(f"\0{rel}\0{int(os.access(p, os.X_OK))}\0".encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:HASH_CHARS]


def context_tar(root: Path) -> io.BytesIO:
    """``root`` as a build context, with fixed owners and times so only the
    contents matter."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for p in _files(root):
            info = tarfile.TarInfo(p.relative_to(root).as_posix())
            data = p.read_bytes()
            info.size = len(data)
            info.mode = 0o755 if os.access(p, os.X_OK) else 0o644
            tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


class Images:
    def __init__(self, client, job_dir: Path, egress_dir: Path):
        self.client = client
        self.job_dir = job_dir
        self.egress_dir = egress_dir
        # Builds are rare and slow; one at a time, and a second run waiting
        # for the same tag finds it built.
        self.lock = threading.Lock()

    def job_image(self, image_dir: Path | None = None, name: str = "") -> str:
        """The image a run of this agent uses, built if it's missing."""
        base = self._ensure(JOB_REPO, self.job_dir)
        if image_dir is None:
            return base
        return self._ensure(AGENT_REPO.format(name=name), image_dir, buildargs={"BASE": base}, salt=base)

    def egress_image(self) -> str:
        return self._ensure(EGRESS_REPO, self.egress_dir)

    def _ensure(self, repo: str, root: Path, buildargs: dict | None = None, salt: str = "") -> str:
        if not (root / "Dockerfile").is_file():
            raise RuntimeError(f"{root} has no Dockerfile")
        tag = f"{repo}:{tree_hash(root, salt)}"
        with self.lock:
            try:
                self.client.images.get(tag)
                return tag
            except NotFound:
                pass
            log.info("building %s from %s", tag, root)
            try:
                self.client.images.build(
                    fileobj=context_tar(root),
                    custom_context=True,
                    tag=tag,
                    buildargs=buildargs or {},
                    labels={LABEL: "image"},
                    # A new tag also picks up base image fixes. Not for an
                    # agent image: its base is the local job image.
                    pull=not buildargs,
                    rm=True,
                    forcerm=True,
                    timeout=BUILD_TIMEOUT,
                )
            except BuildError as err:
                lines = [c.get("stream") or c.get("error") or "" for c in err.build_log if isinstance(c, dict)]
                tail = "".join(lines).strip().splitlines()[-10:]
                raise RuntimeError(f"building {tag} failed: {err.msg}\n" + "\n".join(tail)) from err
            log.info("built %s", tag)
            self._remove_old(repo, tag)
            return tag

    def _remove_old(self, repo: str, keep: str) -> None:
        """Untag older builds of ``repo``. One that a container still uses
        (a running job, or a proxy waiting to be replaced) is refused by the
        daemon and left for the next build to clear."""
        try:
            images = self.client.images.list(name=repo)
        except APIError:
            return
        for image in images:
            for t in image.tags:
                if t.split(":", 1)[0] == repo and t != keep:
                    try:
                        self.client.images.remove(t)
                        log.info("removed old image %s", t)
                    except APIError:
                        pass
