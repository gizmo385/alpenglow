"""Apply to server: a conversation's reviewed diff, applied to the server's checkout.

An agent with ``direct_apply: true`` in its ``agent.yaml`` works on a copy of
the repo downloaded from GitHub, like any session agent. Instead of opening a
pull request, an admin can read its diff and apply it straight to the
server's own checkout (``/services``), which the dashboard already holds
read-write for repins. The dispatcher never touches the host: it only serves
the diff (``GET /sessions/<id>/patch``), exactly as the run page and Discord
showed it, and is told afterwards (``POST /sessions/<id>/applied``).

- ``GET /api/agents/sessions/{id}/apply``: what would be applied, the files,
  the services they belong to, and anything that stops it.
- ``POST /api/agents/sessions/{id}/apply`` (admins): apply it, with
  ``{"sha256", "message"?, "link"?}``. ``sha256`` is the diff the person
  read; if the pending diff is any other, nothing happens.
- ``GET``/``POST /internal/agents/sessions/{id}/apply``: the same for the
  Discord bot, with ``DISCORD_APPLY_TOKEN`` as a bearer token and the
  clicker's ``discordId``, which must be linked to an admin here.

What it does, under the same lock as repins:

1. Checks the diff is plain text changes to plain files inside the repo (no
   links, submodules, binaries or paths outside it). There's no policy on
   which files: the person who read the diff decides.
2. Checks it against the checkout: files it changes or deletes must be
   tracked, files it adds must not exist or be gitignored (so it can never
   write a ``.env``), and ``git apply --index --check`` must pass, which also
   fails if those files have uncommitted edits (an Update button's pins).
3. ``git apply --index``, then a local commit of just those files, as the
   checkout's owner. Never pushed, like ``AUTO_UPDATE_COMMIT``'s commits.
   If the commit fails the patch is reversed.

Nothing is restarted: the answer lists the services whose files changed, and
the page offers their Restart. Files a service reads live (a Caddyfile, Home
Assistant's config) take effect at once.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import posixpath
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import agents, audit, discord, mock, repin
from .auth import Identity

log = logging.getLogger("alpenglow.agent_apply")
router = APIRouter(tags=["agents"])

SESSION_ID = re.compile(r"[0-9a-f]{12}")

# Links and submodules: git apply would write them, but they aren't text a
# person reads in a diff, so they go through a pull request.
MODES_REFUSED = ("120000", "160000")


class ApplyError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass
class FilePatch:
    old: str | None  # None: a new file
    new: str | None  # None: deleted
    added: int = 0
    removed: int = 0
    added_lines: list[str] = field(default_factory=list)
    modes: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.old is None:
            return "added"
        if self.new is None:
            return "deleted"
        return "renamed" if self.old != self.new else "modified"

    @property
    def path(self) -> str:
        return self.new or self.old or ""

    def paths(self) -> list[str]:
        return list(dict.fromkeys(p for p in (self.old, self.new) if p))

    def to_json(self) -> dict:
        d = {"path": self.path, "status": self.status, "added": self.added, "removed": self.removed}
        if self.status == "renamed":
            d["from"] = self.old
        return d


def _strip(raw: str, prefix: str) -> str | None:
    raw = raw.rstrip("\n").split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    if raw.startswith('"'):
        raise ApplyError(422, "the diff names a file with unusual characters; open a pull request instead")
    if not raw.startswith(prefix):
        raise ApplyError(422, f"the diff names a file oddly ({raw[:80]!r})")
    return raw[len(prefix):]


def parse(patch: str) -> list[FilePatch]:
    """The files a `git diff` changes. Strict: anything it doesn't
    recognise is refused, since git apply might read it differently."""
    files: list[FilePatch] = []
    cur: FilePatch | None = None
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            head = line[len("diff --git "):]
            if '"' in head:
                raise ApplyError(422, "the diff names a file with unusual characters; open a pull request instead")
            # "a/P b/P": both halves are the same length when the path is unchanged.
            half = (len(head) - 1) // 2
            same = head[:half].removeprefix("a/") if head[half] == " " and head[:half][2:] == head[half + 1:][2:] else None
            cur = FilePatch(old=same, new=same)
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            raise ApplyError(422, "that doesn't look like a git diff")
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            cur.added += 1
            cur.added_lines.append(line[1:])
        elif in_hunk and line.startswith("-"):
            cur.removed += 1
        elif in_hunk and (line.startswith((" ", "\\")) or line == ""):
            pass
        elif line.startswith("--- "):
            cur.old = _strip(line[4:], "a/")
        elif line.startswith("+++ "):
            cur.new = _strip(line[4:], "b/")
        elif line.startswith("new file mode "):
            cur.old = None
            cur.modes.append(line.split()[-1])
        elif line.startswith("deleted file mode "):
            cur.new = None
            cur.modes.append(line.split()[-1])
        elif line.startswith(("old mode ", "new mode ")):
            cur.modes.append(line.split()[-1])
        elif line.startswith("rename from "):
            cur.old = line[len("rename from "):]
        elif line.startswith("rename to "):
            cur.new = line[len("rename to "):]
        elif line.startswith(("index ", "similarity index ")):
            pass
        elif line.startswith(("copy from ", "copy to ", "GIT binary patch", "Binary files ")):
            raise ApplyError(422, "the diff copies or changes a binary file; open a pull request instead")
        else:
            raise ApplyError(422, f"the diff has a line it doesn't expect ({line[:60]!r})")
    for f in files:
        if f.old is None and f.new is None:
            raise ApplyError(422, "the diff has an entry without a file name")
    return files


def problems(patch: str, files: list[FilePatch]) -> list[str]:
    """Why this diff can't be applied as text to plain files in the repo.
    There's no policy on which files: what lands is up to the person who
    read it."""
    if not files:
        return ["the diff changes nothing"]
    out: list[str] = []
    for f in files:
        for path in f.paths():
            clean = posixpath.normpath(path)
            parts = path.split("/")
            if clean != path or path.startswith("/") or ".." in parts or "\\" in path or any(
                    p in (".git", "") for p in parts):
                out.append(f"{path}: not a plain path inside the repo")
        if any(m in MODES_REFUSED for m in f.modes):
            out.append(f"{f.path}: links and submodules only change through a pull request")
    return list(dict.fromkeys(out))


AGENTS_DIR = "claude-dispatcher/agents/"
EDITABLE = re.compile(r"claude-dispatcher/agents/([a-z0-9][a-z0-9_-]{0,63})/(agent\.yaml|prompt\.md)")
# What decides what agents may do: their sandbox, brokers and egress proxy,
# and the Docker socket proxy. A diff here only lands through a pull request.
SANDBOX_DIRS = ("claude-dispatcher/", "docker-proxy/")


def agent_definitions(files: list[FilePatch]) -> list[str]:
    """The agents whose agent.yaml or prompt.md the diff changes, which the
    agent editor can open with the change loaded. A diff that widens an agent
    (maybe its own) isn't applied in one click: it goes through the editor's
    review, which lists the permissions it adds, or through a pull request."""
    return sorted({m.group(1) for f in files for p in f.paths() if (m := EDITABLE.fullmatch(p))})


def definition_problems(files: list[FilePatch]) -> list[str]:
    out = []
    names = agent_definitions(files)
    if names:
        out.append(f"it changes agent definitions ({', '.join(names)}): review those in the agent editor, which "
                   "shows the permissions they add, or open a pull request")
    other = sorted({p for f in files for p in f.paths()
                    if p.startswith(SANDBOX_DIRS) and not EDITABLE.fullmatch(p)})
    if other:
        shown = ", ".join(other[:4]) + (f" and {len(other) - 4} more" if len(other) > 4 else "")
        out.append(f"it changes what agents may do or how they're held ({shown}): that only lands through a "
                   "pull request")
    return out


def services_for(files: list[FilePatch], root: Path) -> list[str]:
    """The services (top-level folders with a compose.yaml) whose files change."""
    tops = {p.split("/", 1)[0] for f in files for p in f.paths() if "/" in p}
    return sorted(t for t in tops if (root / t / "compose.yaml").is_file())


# ── git in the checkout ─────────────────────────────────────────────────


def _author(agent: str) -> tuple[str, str]:
    raw = os.environ.get("AGENT_APPLY_GIT_AUTHOR") or f"Claude ({agent} agent) <claude@alpenglow.local>"
    name, _, email = raw.partition("<")
    return name.strip() or "Claude", email.rstrip(">").strip() or "claude@alpenglow.local"


def _git(root: Path, *args: str) -> list[str]:
    # safe.directory: .git may belong to someone other than the file owner pin runs as.
    return ["git", "-c", f"safe.directory={root}", *args]


async def _git_ok(root: Path, *args: str, timeout: float = 60) -> str:
    rc, out = await repin._run(_git(root, *args), root, timeout)
    if rc != 0:
        raise ApplyError(409, (out.strip().splitlines() or ["git failed"])[-1][:300])
    return out


class _PatchFile:
    """The patch in a file the checkout's owner can read, for git apply."""

    def __init__(self, patch: str):
        self.patch = patch

    def __enter__(self) -> str:
        fd, self.path = tempfile.mkstemp(prefix="agent-apply-", suffix=".patch")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(self.patch)
        os.chmod(self.path, 0o644)
        return self.path

    def __exit__(self, *exc) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass


async def checkout_problems(root: Path, files: list[FilePatch], patch: str) -> list[str]:
    """Why the diff can't go on the checkout as it stands."""
    out: list[str] = []
    paths = list(dict.fromkeys(p for f in files for p in f.paths()))
    rc, listed = await repin._run(_git(root, "ls-files", "-z", "--", *paths), root, 30)
    if rc != 0:
        return [f"couldn't read the checkout: {listed.strip()[-200:]}"]
    tracked = set(filter(None, listed.split("\0")))
    rc, ignored_out = await repin._run(_git(root, "check-ignore", "--no-index", "--", *paths), root, 30)
    ignored = set(ignored_out.splitlines()) if rc == 0 else set()
    for f in files:
        if f.old is not None and f.old not in tracked:
            out.append(f"{f.old} isn't a tracked file in the server's checkout")
        if f.new is not None and f.new != f.old and ((root / f.new).exists() or (root / f.new).is_symlink()):
            out.append(f"{f.new} already exists in the server's checkout")
        for p in f.paths():
            if p in ignored:
                out.append(f"{p} is gitignored in the server's checkout, so it isn't the agent's to write")
    if out:
        return out
    with _PatchFile(patch) as path:
        rc, why = await repin._run(_git(root, "apply", "--index", "--check", path), root, 60)
    if rc != 0:
        lines = [ln for ln in why.strip().splitlines() if ln.strip()]
        out.append("it doesn't apply to the server's checkout as it stands (local edits, or the files moved on): "
                   + "; ".join(lines[-3:])[:400])
    return out


# ── the two steps ───────────────────────────────────────────────────────


async def preview(session_id: str) -> dict:
    """What Apply to server would do, and whether it can."""
    pending = await agents._call("GET", f"/sessions/{session_id}/patch")
    patch = pending["patch"]
    try:
        files = parse(patch)
    except ApplyError as err:
        return {**_pending_json(pending), "files": [], "services": [], "agentDefinitions": [],
                "problems": [err.detail], "canApply": False}
    root = repin.repo_root()
    found = problems(patch, files) + definition_problems(files)
    if not found:
        async with repin.repo_lock():
            found = await checkout_problems(root, files, patch)
    return {
        **_pending_json(pending),
        "files": [f.to_json() for f in files],
        "services": services_for(files, root),
        "agentDefinitions": agent_definitions(files),
        "problems": found,
        "canApply": not found,
    }


def _pending_json(pending: dict) -> dict:
    return {
        "patch": pending["patch"], "sha256": pending["sha256"], "agent": pending.get("agent"),
        "base": pending.get("base"), "title": pending.get("title") or "",
        "sinceApplied": bool(pending.get("since_applied")),
    }


def commit_message(message: str | None, pending: dict, session_id: str, user: str, link: str | None) -> str:
    subject = (message or "").strip().splitlines()[0][:100] if (message or "").strip() else ""
    subject = subject or pending.get("title") or "Fix from the assistant"
    where = link if link and re.fullmatch(r"https?://[^\s()<>]+", link) else f"session {session_id}"
    started = pending.get("base") or "an unknown commit"
    return "\n".join([
        subject,
        "",
        (f"Written by Claude (the {pending.get('agent')} agent) in a sandbox and applied to the server's checkout "
         f"by {user} from {where}, without a pull request. Started from {started}."),
        "",
        f"Applied-by: {user}",
        f"Agent-session: {session_id}",
    ])


async def apply(session_id: str, sha256: str, user: str, message: str | None = None,
                link: str | None = None) -> dict:
    """Apply the pending diff, if it's the one with ``sha256``."""
    pending = await agents._call("GET", f"/sessions/{session_id}/patch")
    patch = pending["patch"]
    if not hmac.compare_digest(pending["sha256"], sha256) or hashlib.sha256(patch.encode()).hexdigest() != sha256:
        raise ApplyError(409, "the diff changed since you read it (a newer turn?): look again before applying")
    files = parse(patch)
    found = problems(patch, files) + definition_problems(files)
    if found:
        raise ApplyError(422, "; ".join(found))
    root = repin.repo_root()
    paths = list(dict.fromkeys(p for f in files for p in f.paths()))
    name, email = _author(pending.get("agent") or "assistant")
    async with repin.repo_lock():
        found = await checkout_problems(root, files, patch)
        if found:
            raise ApplyError(409, "; ".join(found))
        with _PatchFile(patch) as path:
            await _git_ok(root, "apply", "--index", path)
            rc, out = await repin._run(_git(
                root, "-c", f"user.name={name}", "-c", f"user.email={email}",
                "commit", "--quiet", "-m", commit_message(message, pending, session_id, user, link), "--", *paths,
            ), root, 60)
            if rc != 0:
                # Put the checkout back as it was.
                undo_rc, undo = await repin._run(_git(root, "apply", "-R", "--index", path), root, 60)
                if undo_rc != 0:
                    log.error("agent apply: commit failed and undoing it failed too: %s / %s", out, undo)
                raise ApplyError(409, "couldn't commit it, so it was undone: "
                                 + (out.strip().splitlines() or ["git failed"])[-1][:300])
        commit = (await _git_ok(root, "rev-parse", "HEAD")).strip()
    services = services_for(files, root)
    log.info("agent apply: session %s applied as %s by %s (%s)", session_id, commit[:12], user,
             ", ".join(f.path for f in files))
    await audit.record(user, ",".join(services) or "repo", "agent-apply", "succeeded", job_id=commit)
    try:
        await agents._call("POST", f"/sessions/{session_id}/applied",
                           body={"sha256": sha256, "commit": commit, "applied_by": user})
    except HTTPException as err:
        # Applied all the same; the dispatcher just won't know to tag the copy.
        log.warning("agent apply: couldn't tell the dispatcher about %s: %s", commit[:12], err.detail)
    return {"commit": commit, "files": [f.to_json() for f in files], "services": services}


# ── routes ──────────────────────────────────────────────────────────────


class ApplyBody(BaseModel):
    sha256: str
    message: str | None = None
    link: str | None = None


class BotApplyBody(ApplyBody):
    discordId: str  # the bot's JSON


def _check_session(session_id: str) -> None:
    if not SESSION_ID.fullmatch(session_id):
        raise HTTPException(status_code=404, detail="Not found.")
    if not mock.mock_enabled() and not agents.dispatcher_token():
        raise HTTPException(status_code=409, detail="Not connected to the claude-dispatcher.")


def _mock_preview() -> dict:
    """The mock conversation's last diff, through the real parser and policy."""
    patch = mock._MOCK_CHANGES["5a1b2c3d4e02"]
    files = parse(patch)
    found = problems(patch, files)
    return {"patch": patch, "sha256": hashlib.sha256(patch.encode()).hexdigest(), "agent": "assistant",
            "base": "gizmo385/alpenglow@e03d6ba189ca", "title": "Why does Linkwarden's healthcheck use wget?",
            "sinceApplied": False, "files": [f.to_json() for f in files], "services": ["linkwarden"],
            "agentDefinitions": agent_definitions(files), "problems": found, "canApply": not found}


async def _preview(session_id: str) -> dict:
    _check_session(session_id)
    if mock.mock_enabled():
        return _mock_preview()
    try:
        return await preview(session_id)
    except ApplyError as err:
        raise HTTPException(status_code=err.status, detail=err.detail) from err


async def _apply(session_id: str, body: ApplyBody, user: str) -> dict:
    _check_session(session_id)
    if mock.mock_enabled():
        return {"commit": "4b825dc642cb6eb9a060e54bf8d69288fbee4904", "files": _mock_preview()["files"],
                "services": ["linkwarden"]}
    try:
        return await apply(session_id, body.sha256, user, body.message, body.link)
    except ApplyError as err:
        log.warning("agent apply: session %s refused for %s: %s", session_id, user, err.detail)
        raise HTTPException(status_code=err.status, detail=err.detail) from err


@router.get("/api/agents/sessions/{session_id}/apply")
async def get_apply(session_id: str) -> dict:
    return await _preview(session_id)


@router.post("/api/agents/sessions/{session_id}/apply")
async def post_apply(session_id: str, body: ApplyBody, request: Request) -> dict:
    identity: Identity | None = getattr(request.state, "identity", None)
    return await _apply(session_id, body, identity.user if identity else "unknown")


def bot_token() -> str:
    return os.environ.get("DISCORD_APPLY_TOKEN", "").strip()


def _bot_person(request: Request, discord_id: str) -> Identity:
    """The admin behind a bot request. Off (404) without DISCORD_APPLY_TOKEN."""
    token = bot_token()
    if not token:
        raise HTTPException(404)
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode()):
        raise HTTPException(401)
    entry = discord.current(discord_id) if discord.DISCORD_ID.fullmatch(discord_id) else None
    if entry is None:
        raise HTTPException(403, "that Discord account isn't linked to a dashboard login")
    identity = Identity(user=entry["user"], groups=list(entry.get("groups") or []))
    if not identity.is_admin:
        raise HTTPException(403, f"{identity.user} isn't in the dashboard's admin group")
    return identity


@router.get("/internal/agents/sessions/{session_id}/apply")
async def bot_get_apply(session_id: str, request: Request, discordId: str = "") -> dict:
    _bot_person(request, discordId)
    return await _preview(session_id)


@router.post("/internal/agents/sessions/{session_id}/apply")
async def bot_post_apply(session_id: str, body: BotApplyBody, request: Request) -> dict:
    person = _bot_person(request, body.discordId)
    return await _apply(session_id, body, person.user)
