"""Repin a pinned image before Update pulls it.

For an image in ``versions.yaml``, ``docker compose pull`` alone does nothing:
the compose file names an exact ``tag@digest``. So for those images Update
first runs the repo's own pin tool, ``./pin set IMAGE TAG``, with the tracker's
new release's image tag. The tracker reports the tag it found in the registry
(``latest_tag``); without one, the release is written the way the image is
tagged now (a leading ``v`` and a suffix such as ``-alpine`` are kept). pin
looks up the digest, which also proves the tag exists, so the next spelling is
tried when one doesn't, and it rewrites the compose files.

Nothing is committed: the edited ``versions.yaml`` and compose files are left
in the server's checkout for a person to commit. Every repin edits the same
``versions.yaml``, so they run one at a time: :func:`repo_lock` orders the
dashboard's own repins, and pin itself holds a ``flock`` on ``versions.yaml``
while it writes, so a ``./pin`` run at a shell at the same moment waits too. A failed
pull or recreate is not rolled back: an older version isn't always safe to go
back to once a new one has migrated its data.

The repo is the host's ``/services`` checkout, so pin runs as the user who
owns it rather than as root. Images not in ``versions.yaml``, or with
``policy: float``, skip all of this and are pulled as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import pwd
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from . import inventory

log = logging.getLogger("alpenglow.repin")

LOCK_NAME = "versions.yaml"

# pin looks up digests from the registry, and its first run installs its one
# dependency, so give it a few minutes.
_TIMEOUT_PIN = 180

# pin's exit code for a tag the registry doesn't have (tools/pin/src/pin/cli.py).
_EXIT_NO_SUCH_TAG = 3

_repo_lock: Optional[asyncio.Lock] = None


class RepinError(Exception):
    """The repin couldn't be done; nothing was changed."""


class TagNotPublished(RepinError):
    """The registry has no image for the release yet.

    A GitHub release often comes out before its image (Docker official images
    can lag by days). The tracker holds such a release back, so this is rare:
    it's raised when the tracker couldn't check. Trying again later is the fix,
    so automatic updates wait on it instead of pausing.
    """


def repo_lock() -> asyncio.Lock:
    """The one lock around every edit of ``versions.yaml``."""
    global _repo_lock
    if _repo_lock is None:
        _repo_lock = asyncio.Lock()
    return _repo_lock


def repo_root() -> Path:
    return inventory.services_root()


# ── what to pin ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Target:
    """A pending upgrade of a pinned image."""

    name: str  # versions.yaml key
    current_tag: str
    current_version: str  # the tracker's release names
    latest_version: str
    repo: str = ""  # owner/repo, which ties it to its Upgrades card
    exact: bool = False  # latest_version is the tag itself (a followed sha-* tag)
    # The image tag the tracker found in the registry for latest_version
    # (its ``latest_tag``). Empty from an older tracker, or when it couldn't check.
    verified_tag: str = ""

    def tags(self) -> list[str]:
        if self.exact:
            return [self.latest_version]
        guessed = candidate_tags(self.current_tag, self.current_version, self.latest_version)
        # The tracker's tag first; our own guesses stay as a fallback.
        return list(dict.fromkeys(([self.verified_tag] if self.verified_tag else []) + guessed))


def _release(version: str) -> str:
    """A release name without its monorepo component (``twenty/v2.56.1``), which
    image tags don't carry: they can't contain a slash."""
    return version.rsplit("/", 1)[-1]


# Release-channel suffixes some projects put on every release name, such as
# ClickHouse's ``v26.10.10.3-stable``. The image tag (``26.10.10.3``) leaves
# them off. The tracker drops the same ones to compare versions.
_CHANNEL_SUFFIXES = ("-stable", "-lts")

_TAG_VERSION_RE = re.compile(r"^(v?)(\d+(?:\.\d+)*)(.*)$")


def _bare(version: str) -> str:
    version = _release(version)
    if version[:1] in ("v", "V") and version[1:2].isdigit():
        version = version[1:]
    for suffix in _CHANNEL_SUFFIXES:
        if version.lower().endswith(suffix):
            return version[: -len(suffix)]
    return version


def _short_tag(current_tag: str, cur_bare: str, bare: str) -> str | None:
    """``bare`` cut to as many parts as a shortened pin has.

    ClickHouse is pinned as ``26.10.9`` while running ``26.10.9.12``, so
    ``26.10.10.3`` is tried as ``26.10.10`` first. ``None`` when the tag isn't
    a shortened version, or when cutting gives the current tag back (a pin on a
    release line, ``17`` for ``17.4``, moves to the full version as before).
    """
    m = _TAG_VERSION_RE.match(current_tag)
    if not m or not cur_bare.startswith(m.group(2) + "."):
        return None
    n = m.group(2).count(".") + 1
    parts = bare.split(".")
    if len(parts) <= n or not all(p.isdigit() for p in parts[:n]):
        return None
    short = ".".join(parts[:n])
    return None if short == m.group(2) else f"{m.group(1)}{short}{m.group(3)}"


def candidate_tags(current_tag: str, current_version: str, latest_version: str) -> list[str]:
    """Image tags to try for ``latest_version``, the likeliest first.

    Release names and image tags often differ by a leading ``v``, and some
    images add a suffix (``0.21.1-alpine``). Match the current tag's spelling
    first, then fall back to the plain release name with and without ``v``. A
    release-channel suffix (``-stable``) is dropped; the name as released is
    still the last one tried.
    """
    bare = _bare(latest_version)
    out: list[str] = []
    cur_bare = _bare(current_version)
    if current_tag and cur_bare:
        for spelled in (current_version, cur_bare, f"v{cur_bare}"):
            if spelled and current_tag.startswith(spelled):
                prefix = "v" if spelled.startswith("v") else ""
                out.append(f"{prefix}{bare}{current_tag[len(spelled):]}")
                break
        else:
            short = _short_tag(current_tag, cur_bare, bare)
            if short:
                out.append(short)
    if current_tag[:1] == "v":
        out += [f"v{bare}", bare]
    else:
        out += [bare, f"v{bare}"]
    out.append(_release(latest_version))
    return list(dict.fromkeys(t for t in out if t))


def image_key(image: str) -> str:
    from .upgrades.cards import image_key as key  # keep one definition

    return key(image)


def load_pins(root: Path) -> dict[str, dict]:
    """``versions.yaml`` entries that are pinned (have a tag and don't float)."""
    path = root / LOCK_NAME
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    pins = {}
    for name, raw in (data.get("images") or {}).items():
        raw = raw or {}
        if raw.get("tag") and raw.get("policy") != "float":
            pins[image_key(str(name))] = {"name": str(name), **raw}
    return pins


def target_for(entry: dict, pins: dict[str, dict]) -> Target | None:
    """The repin for a tracker entry, or ``None`` when its image isn't pinned."""
    from .integrations._common import tracker_pending

    if not tracker_pending(entry) or not entry.get("latest_version"):
        return None
    pin = pins.get(image_key(str(entry.get("image") or "")))
    if pin is None:
        return None
    owner, repo = str(entry.get("owner") or ""), str(entry.get("repo") or "")
    t = Target(
        name=pin["name"],
        current_tag=str(pin["tag"]),
        current_version=str(entry.get("current_version") or ""),
        latest_version=str(entry["latest_version"]),
        repo=f"{owner}/{repo}" if owner and repo else "",
        verified_tag=str(entry.get("latest_tag") or ""),
    )
    # Already pinned to it (the tracker hasn't rescanned since): just pull.
    return None if t.current_tag in t.tags() else t


async def targets(service_id: str) -> list[Target]:
    """The pending upgrades of this service's pinned images (signoz has two),
    from the tracker's releases, followed tags' new builds, and rebuilt tags
    (the same tag, repinned so pin looks its digest up again)."""
    from .integrations import updates  # avoids an import cycle

    from .integrations import follows

    out = [
        # A followed sha-* tag is the exact tag to pin; there's no spelling to guess.
        Target(name=f.name, current_tag=f.current, current_version=f.current,
               latest_version=f.latest, exact=True)
        for f in updates._match_follows(await follows.pending()).get(service_id, [])
    ]
    payload = await updates._tracker_cached()
    if not payload:
        return out
    matched, _ = updates._match_entries(payload)
    pins = load_pins(repo_root())
    found = [t for t in (target_for(entry, pins) for entry in matched.get(service_id, [])) if t is not None]
    # A new release supersedes a rebuild of the current tag (see follows.py).
    released = {t.name for t in found}
    return [t for t in out if t.name not in released] + found


def blocked(service_id: str, entry: dict, pins: dict[str, dict]) -> str | None:
    """Why Update can't apply a tracker entry for an image this service
    builds itself, or None. That's a Dockerfile's base image that
    versions.yaml doesn't pin, or the service's own built image
    (``caddy-caddy``): pulling and recreating leaves either as it was, since
    the FROM line still names the old version."""
    if not (entry.get("_base_image") or entry.get("_built_image")):
        return None
    if pins.get(image_key(str(entry.get("image") or ""))):
        return None
    image = str(entry.get("image") or "").split("@", 1)[0]
    latest = entry.get("latest_tag") or entry.get("latest_version") or "a newer release"
    if entry.get("_built_image"):
        return (f"{service_id} runs {image}, built here from its Dockerfile, so Update can't move it to {latest}: "
                f"pin the Dockerfile's base image in versions.yaml (./pin set) so Update can, or edit the "
                f"Dockerfile and use Rebuild")
    return (f"{service_id}'s Dockerfile builds FROM {image}, which versions.yaml doesn't pin, so Update can't "
            f"move it to {latest}: pin it (./pin set {image_key(image)} TAG) so Update can, or edit the "
            f"Dockerfile and use Rebuild")


async def unpinned_builds(service_id: str) -> list[str]:
    """Why Update can't apply each of this service's pending releases of
    images it builds itself (:func:`blocked`), so Update reports them rather
    than pulling, which would change nothing and claim success."""
    from .integrations import updates  # avoids an import cycle

    payload = await updates._tracker_cached()
    if not payload:
        return []
    matched, _ = updates._match_entries(payload)
    pins = load_pins(repo_root())
    return [why for entry in matched.get(service_id, []) if (why := blocked(service_id, entry, pins))]


# ── running pin as the repo's owner ───────────────────────────────────


def _owner(root: Path) -> tuple[int, int] | None:
    """(uid, gid) to run as: the repo's owner when we're root and they aren't."""
    if os.geteuid() != 0:
        return None
    st = (root / LOCK_NAME).stat()
    return None if st.st_uid == 0 else (st.st_uid, st.st_gid)


def _secret(key: str) -> bool:
    return any(word in key.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "KEY", "WEBHOOK"))


def _env(owner: tuple[int, int] | None) -> dict[str, str]:
    home = Path("/tmp/alpenglow-repin") / str(owner[0] if owner else os.geteuid())
    if not home.exists():
        home.mkdir(parents=True, exist_ok=True)
        if owner:
            os.chown(home, *owner)
    try:
        name = pwd.getpwuid(owner[0]).pw_name if owner else ""
    except KeyError:
        name = ""
    # Keep the container's own settings (PATH, proxies, CA bundles) but not its
    # secrets: pin needs no token.
    # GIT_CONFIG_COUNT/KEY_n/VALUE_n come as a set: dropping the KEYs as
    # "secrets" would leave git unable to parse its config, so drop them all.
    env = {k: v for k, v in os.environ.items() if not _secret(k) and not k.startswith("GIT_CONFIG_")}
    return env | {
        "HOME": str(home),
        "USER": name or "alpenglow",
        # Keep pin's environment out of the checkout: the host's tools/pin/.venv
        # points at the host's Python.
        "UV_CACHE_DIR": str(home / "uv-cache"),
        "UV_PROJECT_ENVIRONMENT": str(home / "pin-venv"),
    }


async def _run(argv: list[str], root: Path, timeout: float,
               env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run as the repo's owner in ``root``; return (returncode, stdout+stderr).
    ``env`` adds to the environment (a ``GIT_INDEX_FILE``, say).

    In a worker thread with ``subprocess.run``, because the server runs on
    uvloop, whose ``create_subprocess_exec`` refuses user, group and extra_groups.
    """
    owner = _owner(root)
    # Keep the repo directory's group (service-owners), which lets a person write
    # compose files another member owns. The container can't look up the owner's
    # host groups by name.
    kw = {"user": owner[0], "group": owner[1], "extra_groups": [root.stat().st_gid]} if owner else {}
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            argv,
            cwd=str(root),
            env=_env(owner) | (env or {}),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            **kw,
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s: {' '.join(argv)}"
    return proc.returncode or 0, (proc.stdout or b"").decode("utf-8", "replace").strip()


async def _pin_set(root: Path, name: str, tag: str) -> tuple[int, str]:
    return await _run([str(root / "pin"), "set", name, tag], root, _TIMEOUT_PIN)


async def resolve_follow(name: str, moving: str) -> str:
    """The per-build tag (``sha-...``) that ``name:moving`` points at now."""
    root = repo_root()
    rc, out = await _run([str(root / "pin"), "resolve", name, moving], root, _TIMEOUT_PIN)
    lines = out.splitlines()
    if rc != 0 or not lines:
        raise RepinError((lines or [f"pin resolve exited {rc}"])[-1].removeprefix("error: "))
    return lines[-1].strip()


# ── the repin ─────────────────────────────────────────────────────────────────


async def pin(t: Target) -> str:
    """Pin ``t`` to its new release; return the tag used. Hold :func:`repo_lock`."""
    return (await pin_with_files(t))[0]


# pin set prints one "path:line: old -> new" line per reference it rewrote.
_CHANGE_RE = re.compile(r"^(?P<path>[^\s:][^:]*):\d+: .+ -> .+$")


def changed_files(output: str) -> list[str]:
    """The repo files a ``pin set`` rewrote, from its output (versions.yaml aside)."""
    return list(dict.fromkeys(m.group("path") for line in output.splitlines()
                              if (m := _CHANGE_RE.match(line.strip()))))


async def pin_with_files(t: Target) -> tuple[str, list[str]]:
    """Like :func:`pin`, and also the files pin rewrote besides versions.yaml.

    Tries each of :meth:`Target.tags` until the registry has one. Any other
    failure stops there, since another spelling wouldn't help. pin writes all
    of its files or none, so a failure leaves them as they were.
    """
    root = repo_root()
    tried: list[str] = []
    for candidate in t.tags():
        rc, out = await _pin_set(root, t.name, candidate)
        if rc == 0:
            log.info("repin: %s %s -> %s", t.name, t.current_tag, candidate)
            return candidate, changed_files(out)
        reason = out.splitlines()[-1] if out else f"exit {rc}"
        if rc != _EXIT_NO_SUCH_TAG:
            raise RepinError(f"couldn't pin {t.name} to {candidate}: {reason}")
        tried.append(candidate)
    raise TagNotPublished(
        f"{t.name} {t.latest_version} is released but its image isn't published yet "
        f"(no tag {', '.join(tried)})"
    )
