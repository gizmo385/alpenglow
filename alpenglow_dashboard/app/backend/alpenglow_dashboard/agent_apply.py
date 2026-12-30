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
   write a ``.env``), none of them may have staged changes, and it must apply
   both to the last commit and to the files on disk. Uncommitted edits (an
   Update button's pins) are fine unless the diff touches the same lines.
3. Builds the commit from the last commit in a staging area of its own
   (``git apply --cached`` with a scratch ``GIT_INDEX_FILE``), so it holds
   only the agent's change, as the checkout's owner. Never pushed, like
   ``AUTO_UPDATE_COMMIT``'s commits. ``main`` moves only if it hasn't since.
4. ``git apply`` to the files on disk, which keeps uncommitted edits as they
   were. Then, if ``versions.yaml`` changed, it must still parse with no key
   twice, and ``pin check`` must pass if it passed before. If any step
   fails, the branch and the files go back as they were.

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
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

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


async def _head(root: Path) -> str:
    return (await _git_ok(root, "rev-parse", "--verify", "HEAD")).strip()


class _ScratchIndex:
    """A staging area of its own, in ``.git``, filled from ``head``: the diff
    goes on the last commit here, never on the real index, so whatever the
    checkout has staged or edited stays out of the commit."""

    def __init__(self, root: Path, head: str):
        self.root, self.head = root, head

    async def __aenter__(self) -> dict[str, str]:
        git_dir = (await _git_ok(self.root, "rev-parse", "--absolute-git-dir")).strip()
        self.path = os.path.join(git_dir, "alpenglow-apply.index")
        self.env = {"GIT_INDEX_FILE": self.path}
        rc, out = await repin._run(_git(self.root, "read-tree", self.head), self.root, 60, env=self.env)
        if rc != 0:
            raise ApplyError(409, (out.strip().splitlines() or ["git read-tree failed"])[-1][:300])
        return self.env

    async def __aexit__(self, *exc) -> None:
        for p in (self.path, self.path + ".lock"):
            try:
                os.unlink(p)
            except OSError:
                pass


async def _uncommitted(root: Path, paths: list[str]) -> list[str]:
    """Which of ``paths`` differ on disk from the last commit (an Update button's pins)."""
    rc, out = await repin._run(_git(root, "diff", "HEAD", "--name-only", "-z", "--", *paths), root, 30)
    return sorted(set(filter(None, out.split("\0")))) if rc == 0 else []


def _last_lines(out: str) -> str:
    return "; ".join([ln for ln in out.strip().splitlines() if ln.strip()][-3:])[:400]


async def checkout_problems(root: Path, files: list[FilePatch], patch: str) -> list[str]:
    """Why the diff can't go on the checkout as it stands. Hold :func:`repin.repo_lock`.

    It has to apply twice: to the last commit (what gets committed) and to the
    files on disk (what services read), which may carry uncommitted edits such
    as an Update button's pins. Those edits are kept, so it only refuses when
    the diff touches the same lines (or lines within git's 3 lines of context)."""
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
    # Staged edits would be left half in, half out of the commit: there's no
    # good answer, so ask for them to be committed or unstaged first.
    rc, staged = await repin._run(_git(root, "diff", "--cached", "--name-only", "-z", "--", *paths), root, 30)
    staged_paths = sorted(set(filter(None, staged.split("\0"))))
    if staged_paths:
        return [f"{', '.join(staged_paths)} has staged changes on the server: commit or unstage them first"]
    try:
        head = await _head(root)
    except ApplyError as err:
        return [f"couldn't read the checkout: {err.detail}"]
    with _PatchFile(patch) as path:
        async with _ScratchIndex(root, head) as env:
            rc, why = await repin._run(_git(root, "apply", "--cached", "--check", path), root, 60, env=env)
        if rc != 0:
            out.append("it doesn't apply to the server's last commit (the files moved on since the agent "
                       "started): " + _last_lines(why))
            return out
        rc, why = await repin._run(_git(root, "apply", "--check", path), root, 60)
    if rc != 0:
        edited = await _uncommitted(root, paths)
        where = ", ".join(edited) if edited else "the files"
        out.append(f"it overlaps uncommitted edits on the server in {where} (an Update button's pins?): "
                   "commit or discard those, or open a pull request. " + _last_lines(why))
    return out


async def _pin_check(root: Path) -> tuple[bool, str] | None:
    """``pin check`` on the files on disk, or None where there's no pin."""
    if not os.access(root / "pin", os.X_OK):
        return None
    rc, out = await repin._run([str(root / "pin"), "check", "--quiet"], root, repin._TIMEOUT_PIN)
    return rc == 0, out


def _versions_problem(root: Path) -> str | None:
    """versions.yaml must still parse, with no key twice (a clean textual merge
    of two edits can still add the same image twice)."""
    try:
        YAML(typ="rt").load((root / "versions.yaml").read_text(encoding="utf-8"))
    except (YAMLError, OSError, UnicodeDecodeError) as exc:  # DuplicateKeyError is a YAMLError
        return f"versions.yaml doesn't read as YAML afterwards: {str(exc).strip().splitlines()[0][:200]}"
    return None


async def commit_patch(root: Path, files: list[FilePatch], patch: str, message: str,
                       name: str, email: str) -> str:
    """Commit ``patch`` on the last commit and put it on the files on disk,
    keeping uncommitted edits as they are. All or nothing: if any step fails,
    the branch and the files go back as they were. Hold :func:`repin.repo_lock`.
    Return the new commit."""
    found = await checkout_problems(root, files, patch)
    if found:
        raise ApplyError(409, "; ".join(found))
    paths = list(dict.fromkeys(p for f in files for p in f.paths()))
    checks_versions = "versions.yaml" in paths
    pin_before = await _pin_check(root)
    head = await _head(root)
    with _PatchFile(patch) as path:
        # 1. The commit, built in a staging area of its own from the last commit.
        async with _ScratchIndex(root, head) as env:
            await _git_ok_env(root, env, "apply", "--cached", path)
            tree = (await _git_ok_env(root, env, "write-tree")).strip()
        commit = (await _git_ok(root, "-c", f"user.name={name}", "-c", f"user.email={email}",
                                "commit-tree", tree, "-p", head, "-m", message)).strip()
        # 2. The branch moves only if it's still where it was.
        await _git_ok(root, "update-ref", "-m", "alpenglow: apply an agent's diff", "HEAD", commit, head)
        await _git_ok(root, "reset", "-q", "--", *paths)  # the real index follows, for these files only

        async def undo(disk: bool) -> None:
            steps = ([_git(root, "apply", "-R", path)] if disk else []) + [
                _git(root, "update-ref", "-m", "alpenglow: undo an agent's diff", "HEAD", head, commit),
                _git(root, "reset", "-q", "--", *paths)]
            for argv in steps:
                rc, out = await repin._run(argv, root, 60)
                if rc != 0:
                    log.error("agent apply: undoing %s failed at %s: %s", commit[:12], argv[3:5], out)

        # 3. The files on disk, with whatever uncommitted edits they had.
        rc, out = await repin._run(_git(root, "apply", path), root, 60)
        if rc != 0:
            await undo(disk=False)
            raise ApplyError(409, "couldn't write it to the files on disk, so it was undone: " + _last_lines(out))
        # 4. Still a working versions.yaml?
        why = _versions_problem(root) if checks_versions else None
        if why is None and pin_before is not None and pin_before[0]:
            after = await _pin_check(root)
            if after is not None and not after[0]:
                why = "pin check fails afterwards: " + _last_lines(after[1])
        if why:
            await undo(disk=True)
            raise ApplyError(409, why + "; so it was undone")
    return commit


async def _git_ok_env(root: Path, env: dict[str, str], *args: str) -> str:
    rc, out = await repin._run(_git(root, *args), root, 60, env=env)
    if rc != 0:
        raise ApplyError(409, (out.strip().splitlines() or ["git failed"])[-1][:300])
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
    name, email = _author(pending.get("agent") or "assistant")
    async with repin.repo_lock():
        commit = await commit_patch(root, files, patch, commit_message(message, pending, session_id, user, link),
                                    name, email)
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
