"""What the dashboard's agent editor needs from the dispatcher.

The editor changes ``agents/<name>/agent.yaml`` and ``prompt.md`` on the
server's checkout (or in a pull request). The dispatcher stays the one that
decides what an agent may be: the editor asks it to load a proposed version
(:func:`validate`) before showing the change, and again before saving, with
the same loader the dispatcher starts with. It never writes anything itself.

- :func:`catalogue`: the built-in tools, the brokers and their tools, and
  which of those change the server or read private things, so the editor can
  grey out what the loader would refuse.
- :func:`permissions`: an agent's grants as a flat list, one entry per thing
  it may do, so a change can be shown as permissions added and removed.
- :func:`validate`: load every agent with one agent's files replaced, in a
  copy of the folder, and say what's wrong or what the result allows.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from . import config as config_mod
from .config import (
    AGENT_FILE,
    BROKER_AGENT_REFUSED_TOOLS,
    DEFAULTS_FILE,
    DOCKER_TOOLS,
    PROMPT_FILE,
    PROVING_TOOLS,
    SENSITIVE_TOOLS,
    SIGNOZ_TOOLS,
    UPSTREAM_BROKERS,
    UPTIME_TOOLS,
    WRITE_TOOLS,
    ConfigError,
    Profile,
)

# Claude Code's own tools an agent may be given (agent.yaml `tools`).
BUILTIN_TOOLS = ("Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Bash", "WebSearch", "WebFetch")
# Model aliases, least to most capable. Full model ids are allowed in the
# file; the editor offers these.
MODELS = ("haiku", "sonnet", "opus")

BROKERS = {
    "docker": {"title": "Docker", "description": "Containers: list, inspect, logs, start, stop and restart",
               "tools": DOCKER_TOOLS, "scope": "containers"},
    "uptime": {"title": "Uptime Kuma", "description": "Monitors and their recent checks",
               "tools": UPTIME_TOOLS, "scope": None},
    "keycloak": {"title": "Keycloak", "description": "Users, groups and sessions, through its admin API",
                 "tools": ("*",), "scope": None},
    "proving": {"title": "Proving stacks", "description": "Throwaway trials of a service, its own stacks only",
                "tools": PROVING_TOOLS, "scope": None},
    "signoz": {"title": "SigNoz", "description": "Logs, traces and metrics",
               "tools": SIGNOZ_TOOLS, "scope": "services"},
}
# Files the editor may write in an agent's folder.
EDITABLE_FILES = (AGENT_FILE, PROMPT_FILE)
MAX_FILE_BYTES = 256 * 1024


def catalogue() -> dict:
    return {
        "builtinTools": list(BUILTIN_TOOLS),
        # Tools an agent can't have while it reads private things without asking.
        "sendingTools": sorted(BROKER_AGENT_REFUSED_TOOLS & set(BUILTIN_TOOLS)),
        "models": list(MODELS),
        "brokers": [
            {
                "name": name,
                "title": b["title"],
                "description": b["description"],
                "tools": list(b["tools"]),
                "writeTools": sorted(WRITE_TOOLS.get(name, ())),
                "sensitiveTools": sorted(SENSITIVE_TOOLS.get(name, ())),
                # A relayed MCP server: every call waits for a person.
                "relayed": name in UPSTREAM_BROKERS,
                "scope": b["scope"],
            }
            for name, b in BROKERS.items()
        ],
    }


def permissions(profile: Profile) -> list[dict]:
    """Everything ``profile`` may do, one entry each: ``{key, value}``. Two
    versions of an agent compare entry by entry; a key missing on one side is
    a permission added or removed."""
    out: list[dict] = []
    for t in profile.allowed_tools:
        out.append({"key": f"tool: {t}", "value": "Allowed"})
    for host in profile.egress:
        out.append({"key": f"site: {host}", "value": "Allowed"})
    b = profile.brokers
    for name in b.names:
        grant = getattr(b, name)
        for tool in grant.allow:
            out.append({"key": f"{name}.{tool}", "value": "Ask each time" if b.needs_approval(name, tool) else "Allowed"})
        if name == "docker":
            out.append({"key": "docker containers", "value": ", ".join(grant.containers)})
        if name == "signoz":
            out.append({"key": "signoz services", "value": ", ".join(grant.services)})
            if grant.metrics:
                out.append({"key": "signoz metrics", "value": ", ".join(grant.metrics)})
            out.append({"key": "signoz max hours", "value": str(grant.max_hours)})
        if name == "proving":
            out.append({"key": "proving stacks", "value": f"{grant.max_stacks} at once, {grant.ttl_days} days"})
    if profile.manual:
        out.append({"key": "start: Run button", "value": "Allowed"})
    if profile.routing:
        out.append({"key": "start: Discord mentions", "value": "Allowed"})
    if profile.allowed_users:
        out.append({"key": "start: Vikunja users", "value": ", ".join(profile.allowed_users)})
    if profile.direct_apply:
        out.append({"key": "Apply to server", "value": "Allowed"})
    if profile.repo:
        out.append({"key": "repo copy", "value": profile.repo.repo + (f"@{profile.repo.ref}" if profile.repo.ref else "")})
    return out


def validate(agents_path: Path, name: str, files: dict[str, str]) -> tuple[Profile | None, str | None]:
    """Load every agent, with ``name``'s files replaced by ``files``, the
    way the dispatcher loads them at start. Returns its profile, or why it
    wouldn't load. Works on a copy: nothing here writes to ``agents_path``."""
    if not config_mod._AGENT_NAME.fullmatch(name):
        return None, "an agent's name is lowercase letters, digits, - and _"
    if bad := sorted(set(files) - set(EDITABLE_FILES)):
        return None, f"only {', '.join(EDITABLE_FILES)} can be edited here, not {', '.join(bad)}"
    if AGENT_FILE not in files:
        return None, f"{AGENT_FILE} is needed"
    if any(len(v.encode()) > MAX_FILE_BYTES for v in files.values()):
        return None, f"each file can be at most {MAX_FILE_BYTES // 1024} KB"
    with tempfile.TemporaryDirectory(prefix="agents-") as tmp:
        root = Path(tmp) / "agents"
        root.mkdir()
        if (agents_path / DEFAULTS_FILE).is_file():
            shutil.copy2(agents_path / DEFAULTS_FILE, root / DEFAULTS_FILE)
        for folder in agents_path.iterdir():
            if folder.is_dir() and (folder / AGENT_FILE).is_file() and folder.name != name:
                # The others only matter for clashes (two agents on one
                # Vikunja project), so their files are enough; an image/
                # folder only needs to exist with its Dockerfile.
                dest = root / folder.name
                dest.mkdir()
                for f in EDITABLE_FILES:
                    if (folder / f).is_file():
                        shutil.copy2(folder / f, dest / f)
                if (folder / config_mod.IMAGE_DIR / "Dockerfile").is_file():
                    (dest / config_mod.IMAGE_DIR).mkdir()
                    (dest / config_mod.IMAGE_DIR / "Dockerfile").write_text("")
        dest = root / name
        dest.mkdir()
        for f, text in files.items():
            (dest / f).write_text(text)
        if (agents_path / name / config_mod.IMAGE_DIR / "Dockerfile").is_file():
            (dest / config_mod.IMAGE_DIR).mkdir()
            (dest / config_mod.IMAGE_DIR / "Dockerfile").write_text("")
        try:
            cfg = config_mod.load(root)
        except ConfigError as err:
            return None, str(err).removeprefix(f"agent {name}: ")
    return cfg.profiles[name], None
