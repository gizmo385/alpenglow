"""The Proving rules page: edit ``proving/rules.yaml``, the limits every
proving stack runs under and the services a stack may never be linked to.

It works like the agent editor (agent_edit.py): the file stays in the repo,
a save is a commit on the server's checkout or a draft pull request, and the
brokers are the judge of what loads. They re-read the file when it changes,
so a save needs no restart.

- ``GET /api/proving/rules``: the form's values, the defaults, the file's
  ``version`` (a hash a save must match), why the brokers aren't using the
  file if they aren't, each agent's own share (from its grant), and the
  compose projects in the repo, for suggestions.
- ``POST /api/proving/rules/preview`` (admins): ``{values, version}`` in;
  the new file, its diff, the changes as rows, and whether it loads.
- ``POST /api/proving/rules/save`` (admins): ``{values, version, sha256,
  mode, message}``; ``sha256`` is the diff that was reviewed.
- ``GET /api/proving/rules/history`` and ``/history/{commit}``.

Only the keys whose values changed are rewritten; comments are kept.
"""

from __future__ import annotations

import difflib
import hashlib
import hmac
import io
import logging
import re
import sys
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import agent_apply, agent_edit, agents, audit, mock, proving, repin

log = logging.getLogger("alpenglow.proving_rules")
router = APIRouter(prefix="/api/proving/rules", tags=["proving"])

RULES_FILE = "proving/rules.yaml"

# The file's layout and defaults (claude-dispatcher's proving/rules.py has
# the same; a test keeps them in step). Section -> key -> default.
DEFAULTS: dict[str, dict[str, Any]] = {
    "service": {"memory": "512m", "max_memory": "2g", "cpus": 1, "max_cpus": 2, "processes": 512, "logs_mb": 30},
    "stack": {"max_services": 8, "max_files": 200, "max_image": "4g"},
    "build": {"memory": "2g", "cpus": 2, "timeout_minutes": 15, "idle_minutes": 5},
    "expiry": {"lifetime_days": 7, "extend_days": 7, "max_days": 30, "keep_files_days": 30},
    "links": {"max_per_stack": 3, "never": ["caddy", "keycloak", "alpenglow_dashboard", "crowdsec", "kopia", "pihole",
                                            "signoz", "docker-proxy", "postgres", "redis", "claude-dispatcher"]},
}
LABELS = {
    ("service", "memory"): "Default memory", ("service", "max_memory"): "Max memory",
    ("service", "cpus"): "Default CPUs", ("service", "max_cpus"): "Max CPUs",
    ("service", "processes"): "Processes", ("service", "logs_mb"): "Logs (MB)",
    ("stack", "max_services"): "Services per stack", ("stack", "max_files"): "Files per stack",
    ("stack", "max_image"): "Image size",
    ("build", "memory"): "Build memory", ("build", "cpus"): "Build CPUs",
    ("build", "timeout_minutes"): "Build timeout (min)", ("build", "idle_minutes"): "Build idle timeout (min)",
    ("expiry", "lifetime_days"): "Lifetime (days)", ("expiry", "extend_days"): "Extend by (days)",
    ("expiry", "max_days"): "Max expiry (days)", ("expiry", "keep_files_days"): "Keep files after takedown (days)",
    ("links", "max_per_stack"): "Links per stack", ("links", "never"): "Can't link to",
}
SIZE_KEYS = {("service", "memory"), ("service", "max_memory"), ("stack", "max_image"), ("build", "memory")}
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")


class RulesEditError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ── the file ⇄ the form ─────────────────────────────────────────────────


def path() -> Path:
    return repin.repo_root() / RULES_FILE


def read_text() -> str | None:
    try:
        return path().read_text()
    except OSError:
        return None


def version_of(text: str | None) -> str:
    return "new" if text is None else hashlib.sha256(text.encode()).hexdigest()


def values_from(text: str | None) -> dict:
    """The form's values: the file's, or the default where it says nothing."""
    try:
        raw = yaml.safe_load(text or "") or {}
    except yaml.YAMLError:
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for section, keys in DEFAULTS.items():
        body = raw.get(section) if isinstance(raw.get(section), dict) else {}
        out[section] = {k: body.get(k, default) if body.get(k) is not None else default
                        for k, default in keys.items()}
    return out


def _clean(values: dict) -> dict:
    """The form's values as the file writes them, or 422."""
    if not isinstance(values, dict):
        raise RulesEditError(422, "values: {section: {key: value}}")
    out: dict = {}
    for section, keys in DEFAULTS.items():
        body = values.get(section) or {}
        if not isinstance(body, dict):
            raise RulesEditError(422, f"{section} must be a mapping")
        out[section] = {}
        for key, default in keys.items():
            v = body.get(key, default)
            if (section, key) == ("links", "never"):
                if not isinstance(v, list) or not all(isinstance(x, str) and NAME.fullmatch(x) for x in v):
                    raise RulesEditError(422, "links.never: a list of service names")
                v = list(dict.fromkeys(v))
            elif (section, key) in SIZE_KEYS:
                v = str(v).strip().lower().replace(" ", "")
            elif isinstance(v, str):
                try:
                    v = float(v) if "." in v else int(v)
                except ValueError:
                    raise RulesEditError(422, f"{section}.{key}: {v!r} isn't a number") from None
            if isinstance(v, float) and v.is_integer() and key != "cpus":
                v = int(v)
            out[section][key] = v
        unknown = set(body) - set(keys)
        if unknown:
            raise RulesEditError(422, f"{section}: {', '.join(sorted(unknown))} isn't a setting")
    return out


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 120
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def render(text: str | None, values: dict) -> str:
    """The file with ``values``: only keys whose value changed are written,
    comments and layout kept."""
    y = _yaml()
    doc = y.load(text) if text and text.strip() else None
    if not isinstance(doc, CommentedMap):
        doc = CommentedMap()
    current = values_from(text)
    for section, keys in values.items():
        if section not in doc or not isinstance(doc[section], CommentedMap):
            doc[section] = CommentedMap()
        body = doc[section]
        for key, value in keys.items():
            if key in body and current[section][key] == value:
                continue
            if isinstance(value, list):
                seq = CommentedSeq(value)
                seq.fa.set_flow_style()
                body[key] = seq
            else:
                body[key] = value
    out = io.StringIO()
    y.dump(doc, out)
    return out.getvalue()


def patch_for(old: str | None, new: str) -> str:
    if old == new:
        return ""
    head = [f"diff --git a/{RULES_FILE} b/{RULES_FILE}\n"]
    if old is None:
        head += ["new file mode 100644\n", "--- /dev/null\n", f"+++ b/{RULES_FILE}\n"]
    else:
        head += [f"--- a/{RULES_FILE}\n", f"+++ b/{RULES_FILE}\n"]
    body = list(difflib.unified_diff((old or "").splitlines(True), new.splitlines(True), n=3))[2:]
    body = [ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n" for ln in body]
    return "".join(head + body)


def changes(before: dict, after: dict) -> list[dict]:
    """The review's rows: one per value that changed; for the never list,
    one per name added or removed."""
    rows = []
    for section, keys in DEFAULTS.items():
        for key in keys:
            a, b = before[section][key], after[section][key]
            if a == b:
                continue
            label = LABELS[(section, key)]
            if isinstance(a, list):
                for name in [n for n in b if n not in a]:
                    rows.append({"label": label, "before": None, "after": name, "kind": "added"})
                for name in [n for n in a if n not in b]:
                    rows.append({"label": label, "before": name, "after": None, "kind": "removed"})
            else:
                rows.append({"label": label, "before": str(a), "after": str(b), "kind": "changed"})
    return rows


def projects() -> list[str]:
    """Compose projects in the repo (folders with a compose file), for the
    never list's suggestions."""
    root = repin.repo_root()
    if mock.mock_enabled() and not root.is_dir():
        root = Path(__file__).resolve().parents[4]  # the checkout this runs from
    try:
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
                      and any((p / f).is_file() for f in ("compose.yaml", "compose.yml", "docker-compose.yml")))
    except OSError:
        return []


# ── the brokers ─────────────────────────────────────────────────────────


def _local_rules():
    """The dispatcher's rules module, from the checkout, for mock mode; None
    if there's no checkout of it here (the mock image)."""
    for root in (repin.repo_root(), Path(__file__).resolve().parents[4]):
        app = root / "claude-dispatcher" / "app"
        if (app / "dispatcher" / "proving" / "rules.py").is_file():
            if str(app) not in sys.path:
                sys.path.insert(0, str(app))
            from dispatcher.proving import rules  # type: ignore[import-not-found]

            return rules
    return None


async def _validate(text: str) -> dict:
    if mock.mock_enabled():
        rules = _local_rules()
        if rules is None:
            return {"ok": True, "problems": []}
        try:
            rules.parse(text)
            return {"ok": True, "problems": []}
        except rules.RulesError as err:
            return {"ok": False, "problems": err.problems}
    if not agents.dispatcher_token():
        raise RulesEditError(409, "Not connected to the claude-dispatcher.")
    return await proving._call("POST", "/rules/validate", body={"text": text})


async def _brokers_state() -> dict:
    if mock.mock_enabled():
        return {"error": None, "grants": {"assistant": {"max_stacks": 3, "ttl_days": 7}}}
    if not agents.dispatcher_token():
        return {"error": None, "grants": {}}
    try:
        got = await proving._call("GET", "/rules")
    except HTTPException as err:
        return {"error": f"couldn't ask the brokers: {err.detail}", "grants": {}}
    return {"error": got.get("error"), "grants": got.get("grants") or {}}


# ── what the routes do ──────────────────────────────────────────────────


async def definition() -> dict:
    text = read_text()
    state = await _brokers_state()
    return {"values": values_from(text), "defaults": DEFAULTS, "version": version_of(text),
            "exists": text is not None, "error": state["error"], "grants": agents.camel(state["grants"]),
            "projects": projects()}


async def preview(values: dict, version: str) -> dict:
    text = read_text()
    if version_of(text) != version:
        raise RulesEditError(409, "the rules changed on the server since you opened them: reload to see them")
    after = _clean(values)
    new = render(text, after)
    patch = patch_for(text, new)
    checked = await _validate(new)
    return {"text": new, "diff": patch, "sha256": hashlib.sha256(patch.encode()).hexdigest(),
            "changes": changes(values_from(text), after), "ok": bool(checked.get("ok")),
            "problems": checked.get("problems") or [], "empty": not patch}


def _message(message: str | None, user: str) -> str:
    text = (message or "").strip() or "Proving: change the rules"
    return f"{text}\n\nSaved from the dashboard's Proving rules page by {user}.\n"


async def save(values: dict, version: str, sha256: str, mode: str, message: str | None, user: str) -> dict:
    async with repin.repo_lock():
        text = read_text()
        if version_of(text) != version:
            raise RulesEditError(409, "the rules changed on the server since you opened them: reload to see them")
        new = render(text, _clean(values))
        patch = patch_for(text, new)
        if not patch:
            raise RulesEditError(422, "nothing changed")
        if not hmac.compare_digest(hashlib.sha256(patch.encode()).hexdigest(), sha256):
            raise RulesEditError(409, "the change isn't the one you reviewed: review it again")
        checked = await _validate(new)
        if not checked.get("ok"):
            raise RulesEditError(422, "the brokers wouldn't load it: " + "; ".join(checked.get("problems") or []))
        if mode == "pr":
            title, _, rest = _message(message, user).partition("\n")
            if mock.mock_enabled():
                pr = {"number": 121, "url": "https://github.com/gizmo385/alpenglow/pull/121",
                      "branch": "claude/proving-rules-mock"}
            else:
                pr = await agent_edit._dispatcher("POST", "/proving-rules/pull-request", {
                    "text": new, "title": title, "description": rest.strip(), "requested_by": user})
            await audit.record(user, "proving", "rules-edit-pr", "succeeded", job_id=str(pr.get("number")))
            return {"mode": "pr", "pullRequest": pr}
        if mock.mock_enabled():
            return {"mode": "server", "commit": "4b825dc642cb6eb9a060e54bf8d69288fbee4904"}
        try:
            commit = await agent_edit._commit(repin.repo_root(), "proving", patch, _message(message, user), user)
        except agent_edit.EditError as err:
            raise RulesEditError(err.status, err.detail) from err
    log.info("proving rules saved as %s by %s", commit[:12], user)
    await audit.record(user, "proving", "rules-edit", "succeeded", job_id=commit)
    return {"mode": "server", "commit": commit}


async def history(limit: int = 30) -> list[dict]:
    root = repin.repo_root()
    rc, out = await repin._run(agent_apply._git(
        root, "log", f"-{limit}", "--format=%x02%H%x03%an%x03%aI%x03%s", "--numstat", "--", RULES_FILE), root, 30)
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


async def diff_of(commit: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise RulesEditError(404, "Not found.")
    root = repin.repo_root()
    rc, out = await repin._run(agent_apply._git(root, "show", "--format=", "--no-color", commit, "--", RULES_FILE),
                               root, 30)
    if rc != 0:
        raise RulesEditError(404, "Not found.")
    return out


# ── routes ──────────────────────────────────────────────────────────────


class PreviewBody(BaseModel):
    values: dict
    version: str


class SaveBody(PreviewBody):
    sha256: str
    message: str | None = None
    mode: Literal["server", "pr"] = "server"


def _http(err: RulesEditError) -> HTTPException:
    return HTTPException(status_code=err.status, detail=err.detail)


@router.get("")
async def get_rules() -> dict:
    return await definition()


@router.post("/preview")
async def post_preview(body: PreviewBody) -> dict:
    try:
        return await preview(body.values, body.version)
    except RulesEditError as err:
        raise _http(err) from err


@router.post("/save")
async def post_save(body: SaveBody, request: Request) -> dict:
    user = agent_edit._user(request)
    try:
        return await save(body.values, body.version, body.sha256, body.mode, body.message, user)
    except RulesEditError as err:
        log.warning("proving rules edit refused for %s: %s", user, err.detail)
        raise _http(err) from err


@router.get("/history")
async def get_history() -> dict:
    return {"commits": await history()}


@router.get("/history/{commit}")
async def get_history_diff(commit: str) -> dict:
    try:
        return {"patch": await diff_of(commit)}
    except RulesEditError as err:
        raise _http(err) from err
