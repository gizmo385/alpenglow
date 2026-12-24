"""The agent editor: change an agent's ``agent.yaml`` and ``prompt.md`` from
the dashboard.

Agents stay files in the repo (``claude-dispatcher/agents/<name>/``): the
editor is a form over them, and every save is a commit or a pull request,
like any other change to what Claude may do. The dispatcher stays the judge
of what an agent may be. Before showing a change, and again before saving
it, the dashboard asks the dispatcher to load the proposed files with its
own loader (``POST /agents/validate``), which also lists what the result
would allow, so the review shows permissions added and removed.

- ``GET /api/agents/{name}/definition``: the agent's files, the form's
  values parsed from them, the dispatcher's catalogue of tools, and a
  ``version`` (a hash of the files) that a save must match. A name with no
  folder yet is a new agent, from a template.
- ``POST /api/agents/{name}/preview`` (admins): ``{spec | files, version}``
  in, the new files, their diff against the checkout, the permission
  changes and whether the dispatcher would load them.
- ``POST /api/agents/{name}/save`` (admins): ``{spec | files, version,
  sha256, message, mode}``. ``sha256`` is the diff the person read: if the
  result differs (someone else saved since), nothing happens. ``mode``
  ``server`` commits the files on the server's checkout, under the same lock
  and in the same way as Apply to server, then has the dispatcher (and the
  brokers) read agents/ again. ``pr`` opens a draft pull request through the
  dispatcher's GitHub App instead.
- ``GET /api/agents/{name}/history``: the commits that touched its folder.
- ``GET /api/agents/sessions/{id}/agent-files?name=``: a conversation's
  changes to one agent's files, applied to the checkout's copy, so a change
  an agent made to an agent definition is reviewed here rather than applied
  in one click (Apply to server refuses diffs that touch agents/).

Only ``agent.yaml`` and ``prompt.md`` are written. An agent's ``image/``
folder, its Vikunja trigger and output, and its runtime are kept as they are
and go through pull requests. Comments and layout in ``agent.yaml`` are kept:
only the keys whose values changed are rewritten.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import io
import logging
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import FoldedScalarString

from . import agent_apply, agents, audit, mock, repin
from .auth import Identity

log = logging.getLogger("alpenglow.agent_edit")
router = APIRouter(prefix="/api/agents", tags=["agents"])

AGENTS_DIR = "claude-dispatcher/agents"
AGENT_FILE = "agent.yaml"
PROMPT_FILE = "prompt.md"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# Order the form shows broker tools in and writes them back in.
BROKER_ORDER = ("docker", "uptime", "keycloak", "proving", "signoz")
LIMIT_KEYS = ("max_turns", "timeout_minutes", "memory", "cpus", "runs_per_day", "max_concurrent")
# Lists written one item per line; every other list is written [a, b, c].
BLOCK_LISTS = {"egress", "examples", "paths"}

NEW_AGENT_YAML = """\
# {name}: {description}
description: {description}
tools: [Read, Grep, Glob]
models: [haiku, sonnet, opus]
egress: []
triggers:
  # The dashboard's Run button.
  manual: true
"""
NEW_AGENT_PROMPT = "You help the people who run the home server.\n"


class EditError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ── the form's values ⇄ agent.yaml ──────────────────────────────────────


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def spec_from(agent_yaml: str, prompt: str) -> dict:
    """The form's values, from an agent's files."""
    raw = yaml.safe_load(agent_yaml) or {}
    if not isinstance(raw, dict):
        raise EditError(422, f"{AGENT_FILE} isn't a mapping")
    triggers = raw.get("triggers") or {}
    limits = raw.get("limits") or {}
    repo = (raw.get("inputs") or {}).get("repo")
    routing = raw.get("routing")
    brokers = raw.get("brokers") or {}
    if brokers == []:
        brokers = {}
    return {
        "description": str(raw.get("description") or ""),
        "provider": raw.get("provider", "anthropic"),
        "backgroundModel": raw.get("background_model"),
        "model": raw.get("model"),
        "models": [str(m) for m in raw.get("models") or []],
        "tools": [str(t) for t in raw["tools"]] if "tools" in raw else ["Read", "Grep", "Glob", "WebSearch"],
        "egress": [str(h) for h in raw.get("egress") or []],
        "limits": {k: limits.get(k) for k in LIMIT_KEYS},
        "manual": bool(triggers.get("manual", False)),
        "sessions": bool(raw.get("sessions", False)),
        "directApply": bool(raw.get("direct_apply", False)),
        "repo": ({"name": str(repo.get("name") or ""), "ref": str(repo.get("ref") or ""),
                  "paths": [str(p) for p in repo.get("paths") or []]} if isinstance(repo, dict) else None),
        "brokers": {name: _broker_spec(g) for name, g in brokers.items() if isinstance(g, dict)},
        "routing": ({"when": " ".join(str(routing.get("when") or "").split()),
                     "examples": [str(e) for e in routing.get("examples") or []]} if isinstance(routing, dict) else None),
        # Kept as they are; shown so the form can say why something's greyed out.
        "vikunja": bool((triggers.get("vikunja") or {}).get("projects")),
        "prompt": prompt,
    }


def _broker_spec(g: dict) -> dict:
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in g.items()}
    out.setdefault("allow", [])
    out.setdefault("approve", [])
    return out


def _seq(key: str, items: list) -> CommentedSeq:
    s = CommentedSeq(items)
    if key in BLOCK_LISTS:
        s.fa.set_block_style()
    else:
        s.fa.set_flow_style()
    return s


def _folded(text: str) -> FoldedScalarString | str:
    if len(text) <= 70:
        return text
    f = FoldedScalarString(text)
    pos, off = [], 0
    lines = textwrap.wrap(text, 72, break_long_words=False, break_on_hyphens=False)
    for line in lines[:-1]:
        off += len(line)
        pos.append(off)
        off += 1
    f.fold_pos = pos
    return f


def _plain(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return str(v) if isinstance(v, str) else v


def _set(m: CommentedMap, key: str, value: Any) -> None:
    """Set ``key`` to ``value`` in place, changing nothing if it's already
    that: unchanged keys keep their comments and layout. ``None`` removes
    the key. Lists change item by item, so the comments on the items that
    stay are kept."""
    if value is None:
        if key in m:
            del m[key]
        return
    old = m.get(key)
    if key in m and _plain(old) == _plain(value):
        return
    if isinstance(value, dict):
        if not isinstance(old, CommentedMap):
            old = CommentedMap()
            m[key] = old
        for k in [k for k in old if k not in value]:
            del old[k]
        for k, v in value.items():
            _set(old, k, v)
        return
    if isinstance(value, list):
        if isinstance(old, CommentedSeq) and all(isinstance(x, str) for x in value):
            for i in range(len(old) - 1, -1, -1):
                if old[i] not in value:
                    del old[i]
            for i, item in enumerate(value):
                if i >= len(old) or old[i] != item:
                    old.insert(i, item)
            if list(old) == value:
                return
        m[key] = _seq(key, list(value))
        return
    if key == "when" and isinstance(value, str):
        value = _folded(value)
    m[key] = value


def render(agent_yaml: str, spec: dict) -> str:
    """``agent_yaml`` with the form's values written into it."""
    y = _yaml()
    doc = y.load(agent_yaml) if agent_yaml.strip() else CommentedMap()
    if not isinstance(doc, CommentedMap):
        raise EditError(422, f"{AGENT_FILE} isn't a mapping")
    _set(doc, "description", spec.get("description") or "")
    tools = list(spec.get("tools") or [])
    _set(doc, "tools", tools)
    provider = spec.get("provider", doc.get("provider", "anthropic"))
    if provider == "litellm" and (not spec.get("model") or not spec.get("backgroundModel")):
        raise EditError(422, "Choose a LiteLLM default model and background model.")
    if provider != doc.get("provider", "anthropic"):
        _set(doc, "provider", None if provider == "anthropic" else provider)
    _set(doc, "background_model", spec.get("backgroundModel") or None)
    _set(doc, "models", list(spec.get("models") or []) or None)
    _set(doc, "model", spec.get("model") or None)
    _set(doc, "egress", list(spec.get("egress") or []) if (spec.get("egress") or "egress" in doc) else None)
    limits = {k: v for k, v in (spec.get("limits") or {}).items() if k in LIMIT_KEYS and v not in (None, "")}
    _set(doc, "limits", limits or None)

    triggers = doc.get("triggers")
    if spec.get("manual"):
        if not isinstance(triggers, CommentedMap):
            triggers = CommentedMap()
            doc["triggers"] = triggers
        _set(triggers, "manual", True)
    elif isinstance(triggers, CommentedMap):
        _set(triggers, "manual", None)
        if not triggers:
            del doc["triggers"]

    _set(doc, "sessions", True if spec.get("sessions") else None)
    _set(doc, "direct_apply", True if spec.get("directApply") else None)

    repo = spec.get("repo")
    if repo and repo.get("name"):
        r: dict = {"name": repo["name"]}
        if repo.get("ref"):
            r["ref"] = repo["ref"]
        if repo.get("paths"):
            r["paths"] = list(repo["paths"])
        inputs = doc.get("inputs") if isinstance(doc.get("inputs"), CommentedMap) else None
        if inputs is None:
            doc["inputs"] = inputs = CommentedMap()
        _set(inputs, "repo", r)
    elif isinstance(doc.get("inputs"), CommentedMap):
        _set(doc["inputs"], "repo", None)
        if not doc["inputs"]:
            del doc["inputs"]

    brokers_in = spec.get("brokers") or {}
    brokers: dict = {}
    for name in [*BROKER_ORDER, *sorted(set(brokers_in) - set(BROKER_ORDER))]:
        g = brokers_in.get(name)
        if not isinstance(g, dict) or not g.get("allow"):
            continue
        out = {k: v for k, v in g.items() if v not in (None, "", [])}
        out["allow"] = list(g["allow"])
        if g.get("approve"):
            out["approve"] = list(g["approve"])
        brokers[name] = out
    if brokers:
        existing = doc.get("brokers")
        if not isinstance(existing, CommentedMap):
            existing = CommentedMap()
            doc["brokers"] = existing
        for k in [k for k in existing if k not in brokers]:
            del existing[k]
        for k, v in brokers.items():
            _set(existing, k, v)
    elif doc.get("brokers") not in (None, []):
        del doc["brokers"]

    routing = spec.get("routing")
    if routing and (routing.get("when") or "").strip():
        _set(doc, "routing", {"when": " ".join(routing["when"].split()),
                              **({"examples": [e for e in routing.get("examples") or [] if e.strip()]}
                                 if routing.get("examples") else {})})
    else:
        _set(doc, "routing", None)

    out = io.StringIO()
    y.dump(doc, out)
    return out.getvalue()


# ── files on the checkout ───────────────────────────────────────────────


def agents_root() -> Path:
    return repin.repo_root() / AGENTS_DIR


def _check_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise EditError(404, "Not found.")


def read_files(name: str) -> dict[str, str] | None:
    folder = agents_root() / name
    if not (folder / AGENT_FILE).is_file():
        return None
    return {AGENT_FILE: (folder / AGENT_FILE).read_text(),
            PROMPT_FILE: (folder / PROMPT_FILE).read_text() if (folder / PROMPT_FILE).is_file() else ""}


def version_of(files: dict[str, str] | None) -> str:
    if files is None:
        return "new"
    h = hashlib.sha256()
    for k in sorted(files):
        h.update(k.encode() + b"\0" + files[k].encode() + b"\0")
    return h.hexdigest()


def defaults() -> dict:
    try:
        raw = yaml.safe_load((agents_root() / "defaults.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return dict(raw.get("limits") or {})


def new_files(name: str, spec: dict | None, files: dict[str, str] | None) -> tuple[dict[str, str] | None, dict[str, str]]:
    """The agent's files now, and as the form (or a conversation) has them."""
    current = read_files(name)
    if files is not None:
        if set(files) - {AGENT_FILE, PROMPT_FILE} or AGENT_FILE not in files:
            raise EditError(422, f"only {AGENT_FILE} and {PROMPT_FILE} can be edited here")
        proposed = {AGENT_FILE: files[AGENT_FILE], PROMPT_FILE: files.get(PROMPT_FILE, "")}
    elif spec is not None:
        base = current[AGENT_FILE] if current else ""
        proposed = {AGENT_FILE: render(base, spec), PROMPT_FILE: str(spec.get("prompt") or "")}
    else:
        raise EditError(422, "send spec or files")
    if proposed[PROMPT_FILE] and not proposed[PROMPT_FILE].endswith("\n"):
        proposed[PROMPT_FILE] += "\n"
    return current, proposed


def patch_for(name: str, current: dict[str, str] | None, proposed: dict[str, str]) -> str:
    """A git diff from the checkout's files to ``proposed``, as Apply to
    server takes it."""
    parts = []
    for f in (AGENT_FILE, PROMPT_FILE):
        old = (current or {}).get(f)
        new = proposed.get(f)
        if current is not None and f == PROMPT_FILE and not (agents_root() / name / PROMPT_FILE).is_file():
            old = None
        if old == new or (old is None and not new):
            continue
        path = f"{AGENTS_DIR}/{name}/{f}"
        head = [f"diff --git a/{path} b/{path}\n"]
        if old is None:
            head += ["new file mode 100644\n", "--- /dev/null\n", f"+++ b/{path}\n"]
        else:
            head += [f"--- a/{path}\n", f"+++ b/{path}\n"]
        body = list(difflib.unified_diff((old or "").splitlines(True), (new or "").splitlines(True), n=3))[2:]
        body = [line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in body]
        parts.append("".join(head + body))
    return "".join(parts)


def file_diffs(patch: str) -> list[dict]:
    out = []
    for chunk in re.split(r"(?m)^(?=diff --git )", patch):
        if not chunk.strip():
            continue
        path = chunk.split("\n", 1)[0].split(" b/", 1)[1]
        lines = chunk.splitlines()
        hunk = next((i for i, l in enumerate(lines) if l.startswith("@@")), len(lines))
        added = sum(1 for l in lines[hunk:] if l.startswith("+"))
        removed = sum(1 for l in lines[hunk:] if l.startswith("-"))
        out.append({"path": path, "file": path.rsplit("/", 1)[1], "added": added, "removed": removed,
                    "patch": chunk})
    return out


def permission_changes(before: list[dict], after: list[dict]) -> list[dict]:
    """Rows for the review: each permission whose value differs."""
    b = {p["key"]: p["value"] for p in before}
    a = {p["key"]: p["value"] for p in after}
    rows = []
    for key in [*b, *[k for k in a if k not in b]]:
        if b.get(key) == a.get(key):
            continue
        if key not in b:
            change = "added"
        elif key not in a:
            change = "removed"
        elif a[key] == "Allowed" and b[key] == "Ask each time":
            change = "added"  # asks less: wider
        elif a[key] == "Ask each time" and b[key] == "Allowed":
            change = "removed"
        else:
            change = "changed"
        rows.append({"key": key, "before": b.get(key), "after": a.get(key), "change": change})
    return rows


# ── the dispatcher ──────────────────────────────────────────────────────


async def _dispatcher(method: str, path: str, body: dict | None = None) -> dict:
    if mock.mock_enabled():
        return _mock_dispatcher(method, path, body)
    if not agents.dispatcher_token():
        raise EditError(409, "Not connected to the claude-dispatcher.")
    return await agents._call(method, path, body=body)


def _local_editing():
    """The dispatcher's own editing module, from the checkout, for mock mode
    (no dispatcher to ask)."""
    app = str(repin.repo_root() / "claude-dispatcher" / "app")
    if app not in sys.path:
        sys.path.insert(0, app)
    from dispatcher import config, editing  # type: ignore[import-not-found]

    return config, editing


def _mock_dispatcher(method: str, path: str, body: dict | None) -> dict:
    config, editing = _local_editing()
    if path == "/agents/catalogue":
        return editing.catalogue()
    if path == "/agents/validate":
        profile, why = editing.validate(agents_root(), body["name"], body["files"])
        try:
            cur = config.load(agents_root()).profiles.get(body["name"])
        except config.ConfigError:
            cur = None
        return {"ok": profile is not None, "error": why,
                "permissions": editing.permissions(profile) if profile else None,
                "current": editing.permissions(cur) if cur else []}
    if path == "/agents/reload":
        return {"changed": [], "brokers": {"ok": True, "detail": None}}
    if path == "/agents/pull-request":
        return {"number": 120, "url": "https://github.com/gizmo385/alpenglow/pull/120", "branch": "claude/agent-mock"}
    raise EditError(404, "Not found.")


# ── what the routes do ──────────────────────────────────────────────────


async def definition(name: str) -> dict:
    _check_name(name)
    files = read_files(name)
    exists = files is not None
    shown = files or {AGENT_FILE: NEW_AGENT_YAML.format(name=name, description="What it's for, in a line."),
                      PROMPT_FILE: NEW_AGENT_PROMPT}
    return {
        "name": name,
        "exists": exists,
        "version": version_of(files),
        "spec": spec_from(shown[AGENT_FILE], shown[PROMPT_FILE]),
        "files": shown,
        "defaults": defaults(),
        "customImage": (agents_root() / name / "image" / "Dockerfile").is_file(),
        "catalogue": await _dispatcher("GET", "/agents/catalogue"),
    }


async def preview(name: str, spec: dict | None, files: dict | None, version: str) -> dict:
    _check_name(name)
    current, proposed = new_files(name, spec, files)
    if version_of(current) != version:
        raise EditError(409, f"{name} changed on the server since you opened it: reload to see the new version")
    patch = patch_for(name, current, proposed)
    checked = await _dispatcher("POST", "/agents/validate", {"name": name, "files": proposed})
    return {
        "files": proposed,
        "diffs": file_diffs(patch),
        "sha256": hashlib.sha256(patch.encode()).hexdigest(),
        "ok": bool(checked.get("ok")),
        "error": checked.get("error"),
        "permissions": permission_changes(checked.get("current") or [], checked.get("permissions") or [])
        if checked.get("ok") else [],
        "empty": not patch,
    }


def _commit_message(message: str | None, name: str, user: str) -> str:
    text = (message or "").strip() or f"Agents: change {name}"
    return f"{text}\n\nSaved from the dashboard's agent editor by {user}.\n"


async def save(name: str, spec: dict | None, files: dict | None, version: str, sha256: str, message: str | None,
               mode: str, user: str) -> dict:
    _check_name(name)
    root = repin.repo_root()
    async with repin.repo_lock():
        current, proposed = new_files(name, spec, files)
        if version_of(current) != version:
            raise EditError(409, f"{name} changed on the server since you opened it: reload to see the new version")
        patch = patch_for(name, current, proposed)
        if not patch:
            raise EditError(422, "nothing changed")
        if not hmac.compare_digest(hashlib.sha256(patch.encode()).hexdigest(), sha256):
            raise EditError(409, "the change isn't the one you reviewed: review it again")
        checked = await _dispatcher("POST", "/agents/validate", {"name": name, "files": proposed})
        if not checked.get("ok"):
            raise EditError(422, f"the dispatcher wouldn't load it: {checked.get('error')}")
        if mode == "pr":
            title, _, rest = _commit_message(message, name, user).partition("\n")
            pr = await _dispatcher("POST", "/agents/pull-request", {
                "name": name, "files": proposed, "title": title, "description": rest.strip(), "requested_by": user})
            await audit.record(user, "claude-dispatcher", "agent-edit-pr", "succeeded", job_id=str(pr.get("number")))
            return {"mode": "pr", "pullRequest": pr}
        if mock.mock_enabled():
            return {"mode": "server", "commit": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
                    "reload": {"changed": [name], "brokers": {"ok": True, "detail": None}}}
        commit = await _commit(root, name, patch, _commit_message(message, name, user), user)
    log.info("agent edit: %s saved as %s by %s", name, commit[:12], user)
    await audit.record(user, "claude-dispatcher", "agent-edit", "succeeded", job_id=commit)
    try:
        reload = await _dispatcher("POST", "/agents/reload")
    except HTTPException as err:
        reload = {"error": err.detail}
    return {"mode": "server", "commit": commit, "reload": reload}


def _email(user: str) -> str:
    return user if "@" in user else f"{user}@alpenglow.local"


async def _commit(root: Path, name: str, patch: str, message: str, author: str) -> str:
    files = agent_apply.parse(patch)
    found = agent_apply.problems(patch, files) + await agent_apply.checkout_problems(root, files, patch)
    if found:
        raise EditError(409, "; ".join(found))
    paths = [p for f in files for p in f.paths()]
    with agent_apply._PatchFile(patch) as path:
        await agent_apply._git_ok(root, "apply", "--index", path)
        rc, out = await repin._run(agent_apply._git(
            root, "-c", f"user.name={author}", "-c", f"user.email={_email(author)}",
            "commit", "--quiet", "-m", message, "--", *paths), root, 60)
        if rc != 0:
            undo_rc, undo = await repin._run(agent_apply._git(root, "apply", "-R", "--index", path), root, 60)
            if undo_rc != 0:
                log.error("agent edit: commit failed and undoing it failed too: %s / %s", out, undo)
            raise EditError(409, "couldn't commit it, so it was undone: "
                            + (out.strip().splitlines() or ["git failed"])[-1][:300])
    return (await agent_apply._git_ok(root, "rev-parse", "HEAD")).strip()


async def history(name: str, limit: int = 30) -> list[dict]:
    _check_name(name)
    root = repin.repo_root()
    rc, out = await repin._run(agent_apply._git(
        root, "log", f"-{limit}", "--format=%x02%H%x03%an%x03%aI%x03%s", "--numstat", "--", f"{AGENTS_DIR}/{name}/",
    ), root, 30)
    if rc != 0:
        return []
    commits = []
    for block in out.split("\x02")[1:]:
        head, _, stats = block.partition("\n")
        sha, author, when, subject = (head.split("\x03") + ["", "", "", ""])[:4]
        added = removed = 0
        for line in stats.splitlines():
            a, _, rest = line.partition("\t")
            r = rest.partition("\t")[0]
            if a.isdigit() and r.isdigit():
                added, removed = added + int(a), removed + int(r)
        commits.append({"commit": sha, "author": author, "date": when, "subject": subject,
                        "added": added, "removed": removed})
    return commits


async def diff_of(name: str, commit: str) -> str:
    _check_name(name)
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise EditError(404, "Not found.")
    root = repin.repo_root()
    rc, out = await repin._run(agent_apply._git(
        root, "show", "--format=", "--no-color", commit, "--", f"{AGENTS_DIR}/{name}/"), root, 30)
    if rc != 0:
        raise EditError(404, "Not found.")
    return out


async def session_files(session_id: str, name: str) -> dict:
    """A conversation's pending changes to ``name``'s files, applied to the
    checkout's copy of them."""
    _check_name(name)
    if not agent_apply.SESSION_ID.fullmatch(session_id):
        raise EditError(404, "Not found.")
    if mock.mock_enabled():
        pending = {"patch": _mock_session_patch()}
    else:
        pending = await agents._call("GET", f"/sessions/{session_id}/patch")
    prefix = f"{AGENTS_DIR}/{name}/"
    wanted = re.compile(rf"diff --git a/{re.escape(prefix)}(agent\.yaml|prompt\.md) ")
    mine = [c for c in re.split(r"(?m)^(?=diff --git )", pending.get("patch") or "") if wanted.match(c)]
    if not mine:
        raise EditError(404, f"that conversation doesn't change {name}'s {AGENT_FILE} or {PROMPT_FILE}")
    current = read_files(name) or {}
    with tempfile.TemporaryDirectory(prefix="agent-edit-") as tmp:
        base = Path(tmp)
        for f, text in current.items():
            (base / prefix).mkdir(parents=True, exist_ok=True)
            (base / prefix / f).write_text(text)
        (base / "change.patch").write_text("".join(mine))
        proc = subprocess.run(["git", "apply", "change.patch"], cwd=base,
                              capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise EditError(409, "the conversation's change doesn't apply to the server's copy: "
                            + (proc.stderr.strip().splitlines() or ["git apply failed"])[-1][:200])
        files = {f: (base / prefix / f).read_text() for f in (AGENT_FILE, PROMPT_FILE) if (base / prefix / f).is_file()}
    return {"files": files, "spec": spec_from(files.get(AGENT_FILE, ""), files.get(PROMPT_FILE, ""))}


def _mock_session_patch() -> str:
    cur = read_files("ops") or {AGENT_FILE: "", PROMPT_FILE: ""}
    new = cur[AGENT_FILE].replace("allow: [monitors, monitor]", "allow: [monitors]")
    return patch_for("ops", cur, {AGENT_FILE: new, PROMPT_FILE: cur[PROMPT_FILE]})


# ── routes ──────────────────────────────────────────────────────────────


class EditBody(BaseModel):
    spec: dict | None = None
    files: dict[str, str] | None = None
    version: str


class SaveBody(EditBody):
    sha256: str
    message: str | None = None
    mode: Literal["server", "pr"] = "server"


def _http(err: EditError) -> HTTPException:
    return HTTPException(status_code=err.status, detail=err.detail)


def _user(request: Request) -> str:
    identity: Identity | None = getattr(request.state, "identity", None)
    return identity.user if identity else "unknown"


@router.get("/sessions/{session_id}/agent-files")
async def get_session_files(session_id: str, name: str) -> dict:
    try:
        return await session_files(session_id, name)
    except EditError as err:
        raise _http(err) from err


@router.get("/{name}/definition")
async def get_definition(name: str) -> dict:
    try:
        return await definition(name)
    except EditError as err:
        raise _http(err) from err


@router.post("/{name}/preview")
async def post_preview(name: str, body: EditBody) -> dict:
    try:
        return await preview(name, body.spec, body.files, body.version)
    except EditError as err:
        raise _http(err) from err


@router.post("/{name}/save")
async def post_save(name: str, body: SaveBody, request: Request) -> dict:
    user = _user(request)
    try:
        return await save(name, body.spec, body.files, body.version, body.sha256, body.message, body.mode, user)
    except EditError as err:
        log.warning("agent edit: %s refused for %s: %s", name, user, err.detail)
        raise _http(err) from err


@router.get("/{name}/history")
async def get_history(name: str) -> dict:
    try:
        return {"commits": await history(name)}
    except EditError as err:
        raise _http(err) from err


@router.get("/{name}/history/{commit}")
async def get_history_diff(name: str, commit: str) -> dict:
    try:
        return {"patch": await diff_of(name, commit)}
    except EditError as err:
        raise _http(err) from err
