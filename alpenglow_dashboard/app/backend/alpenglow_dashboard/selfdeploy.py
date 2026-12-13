"""The dashboard rebuilding, updating or restarting itself.

Any compose command that recreates the dashboard (``up -d``) stops this
process partway through. So for its own service the dashboard doesn't run the
commands itself: it hands the whole sequence (build or pull, then ``up -d``)
to a detached one-off container of its own image (``compose run``), which
``up`` leaves alone because it isn't the service's container.

That container writes everything compose prints to a log, and its exit code
to a result file, both under :func:`deploy_dir` (on the ``/data-store``
mount, which it shares):

    <job>.json     who started what (written here before the handoff)
    <job>.log      compose's output, for when something goes wrong
    <job>.result   the exit code, written last

The process that handed off waits for the result: when the build fails, the
old dashboard is still running and reports it as usual. When it succeeds,
``up`` has replaced this process before the result exists, so the new
dashboard's startup (:func:`pending`) picks the job up and finishes it.
Whichever claims ``<job>.result`` first (an atomic rename) reports it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("alpenglow.selfdeploy")

# The dashboard's compose service, whose image carries the docker CLI, the
# proxy access and the /services and /data-store mounts.
COMPOSE_SERVICE = "dashboard"

# How long a new dashboard waits for the helper to finish after it starts
# (``up`` may still be recreating the Discord bot), and how often to look.
RESULT_GRACE = 300.0
POLL = 2.0

# Logs of finished jobs kept for reading later.
KEEP_LOGS = 10


def deploy_dir() -> Path:
    return Path(os.environ.get("SELF_DEPLOY_DIR", "/data-store/self-deploy"))


def _paths(job_id: str) -> tuple[Path, Path, Path]:
    d = deploy_dir()
    return d / f"{job_id}.json", d / f"{job_id}.log", d / f"{job_id}.result"


def handoff_command(cmds: list[list[str]], job_id: str, timeout: float) -> list[str]:
    """The ``compose run`` that runs ``cmds`` in order in a detached helper,
    stopping at the first failure, and records the output and exit code."""
    base = cmds[0][:4]  # docker compose --project-directory <dir>
    _, log_path, result = _paths(job_id)
    script = (
        f"timeout {int(timeout)} sh -c {shlex.quote(' && '.join(shlex.join(c) for c in cmds))}"
        f" > {shlex.quote(str(log_path))} 2>&1; "
        f"echo $? > {shlex.quote(str(result))}.tmp && mv {shlex.quote(str(result))}.tmp {shlex.quote(str(result))}"
    )
    return base + ["run", "--detach", "--rm", "--no-deps", COMPOSE_SERVICE, "sh", "-c", script]


def start(job_id: str, service: str, action: str, user: str) -> None:
    """Note the job before handing off, so a new dashboard can finish it."""
    meta, _, _ = _paths(job_id)
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({
        "jobId": job_id, "service": service, "action": action, "user": user, "started": time.time(),
    }))


def abandon(job_id: str) -> None:
    """Forget a job whose helper never started."""
    _paths(job_id)[0].unlink(missing_ok=True)


def _claim(job_id: str) -> Optional[tuple[bool, str]]:
    """``(ok, output tail)`` if the result is in and nobody else took it."""
    meta, log_path, result = _paths(job_id)
    claimed = result.with_suffix(".claimed")
    try:
        result.rename(claimed)
    except OSError:
        return None
    try:
        rc = int(claimed.read_text().strip() or "1")
    except (OSError, ValueError):
        rc = 1
    try:
        output = log_path.read_text(errors="replace")
    except OSError:
        output = ""
    for p in (claimed, meta):
        p.unlink(missing_ok=True)
    _prune_logs()
    if rc == 124:
        output += "\n[self-deploy] timed out"
    return rc == 0, output


def _prune_logs() -> None:
    try:
        logs = sorted(deploy_dir().glob("*.log"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for p in logs[:-KEEP_LOGS]:
        p.unlink(missing_ok=True)


async def wait(job_id: str, timeout: float) -> tuple[bool, str]:
    """Wait for the helper's result (this process usually ends first)."""
    deadline = time.monotonic() + timeout + 60
    while time.monotonic() < deadline:
        got = _claim(job_id)
        if got is not None:
            return got
        await asyncio.sleep(POLL)
    abandon(job_id)
    return False, f"no result from the self-deploy helper after {timeout:.0f}s; see {_paths(job_id)[1]}"


def pending() -> list[dict]:
    """Jobs handed off by an earlier dashboard and not yet reported."""
    out = []
    try:
        metas = sorted(deploy_dir().glob("*.json"))
    except OSError:
        return []
    for meta in metas:
        try:
            out.append(json.loads(meta.read_text()))
        except (OSError, ValueError):
            meta.unlink(missing_ok=True)
    return out


async def finish_pending(job: dict) -> Optional[tuple[bool, str]]:
    """The outcome of a job from an earlier dashboard, once the helper is done.
    ``None`` if the old dashboard reported it after all."""
    job_id = job["jobId"]
    deadline = time.monotonic() + RESULT_GRACE
    while True:
        got = _claim(job_id)
        if got is not None:
            return got
        meta, log_path, _ = _paths(job_id)
        if not meta.exists():
            return None
        if time.monotonic() >= deadline:
            meta.unlink(missing_ok=True)
            return False, f"the self-deploy helper never reported back; see {log_path}"
        await asyncio.sleep(POLL)
