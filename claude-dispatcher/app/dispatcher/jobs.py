"""Run one Claude job in a locked-down container on the job daemon.

The job daemon is a separate rootless Docker daemon (DOCKER_HOST), so even
full control of it isn't root on the host. Each profile and provider gets:

* an internal network ``<provider>-jobs-<profile>`` with no route out, and
* an egress proxy ``<provider>-egress-<profile>`` on that network and on
  ``claude-egress-out``, allowing HTTPS only to the profile's hosts. It runs
  from its own image (``egress/``), not the job image, and is recreated when
  its allowlist, the OTLP upstream or that image changes.

Both images are built here, on the job daemon, from the repo (``images.py``).

A job container joins only its profile's internal network, so the proxy is
its one way out. It runs as uid 1000 with no capabilities, a read-only root
filesystem, tmpfs for $HOME and /work, no host mounts and no secrets other
than its run tokens. An agent with a repo input gets a snapshot of it in
/work/repo, sent ahead of the prompt on stdin (see ``repos.py``).

An agent with ``brokers:`` gets them as MCP servers behind its egress proxy,
which alone mounts the brokers' socket (``brokers/``). Each run gets its own
token for them, valid for that run only.

A session agent's runs (``sessions: true``) carry the workspace and Claude
Code's transcript from one run to the next: the job prints them, as a
gzipped tar after its result (``SESSION_SH``), the dispatcher keeps it, and
the next run unpacks it before resuming the conversation with ``--resume``.
The repo copy is a git repo from its first run, so the change so far comes
back as a diff too.

Every run has an id. With an OTLP upstream configured, jobs send Claude Code's
telemetry through that proxy (see ``egress-proxy.js``), tagged
``job.profile``, ``job.id`` and ``job.trigger``, so one run can be found in
SigNoz from the id in its card comment.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import logging
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

import docker
from docker.errors import NotFound
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from .brokers import tokens
from .config import Profile
from .gateway import Gateway, gateway_for, provider_basis, token_count
from .holds import NOT_ALLOWED, SiteHolds
from .images import Images
from .steps import Step, steps_from_line

log = logging.getLogger("dispatcher.jobs")

LABEL = "claude-dispatcher"
OUT_NETWORK = "claude-egress-out"
PROXY_PORT = 3128
BROKER_MOUNT = "/brokers"
APPROVED_DIR = "/approved"
APPROVED_FILE = f"{APPROVED_DIR}/hosts"
# Sites a person kept blocked for the conversation: refused without asking.
DENIED_FILE = f"{APPROVED_DIR}/denied"
# How long an agent's proxy holds a request for an unknown site while it
# waits for a person to allow it (agents with approvals only).
HOLD_SECONDS = 60
# How long Claude Code waits on one broker call (MCP_TOOL_TIMEOUT), for agents
# with tools that wait for a person: past brokers/actions.WAIT_SECONDS and the
# proxy's 90 s relay timeout.
ACTION_TOOL_TIMEOUT_MS = 100_000
# Tools in the job that give up on a slow proxy sooner than that, and how long
# they wait instead: pip after 15 s, uv after 30 s, WebFetch after 30 s with no
# data. Without these a held request would fail before anyone could answer.
HOLD_ENV = {
    "PIP_DEFAULT_TIMEOUT": str(HOLD_SECONDS + 30),
    "UV_HTTP_TIMEOUT": str(HOLD_SECONDS + 30),
    "CLAUDE_CODE_WEBFETCH_SILENCE_MS": str((HOLD_SECONDS + 30) * 1000),
}
# A hostname someone may approve: letters, digits and hyphens in dotted labels.
SITE = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# Built-in tools that can write, run commands or send requests. Any an agent
# doesn't list is disallowed outright, not just left unapproved.
# Re-check this list when job/Dockerfile's CLAUDE_CODE_VERSION changes
# (test_risky_tools_checked_for_this_claude_code_version).
RISKY_TOOLS = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent")


def new_run_id() -> str:
    """A short random id for one run, shown in its comment and on its telemetry."""
    return secrets.token_hex(6)


@dataclass(frozen=True)
class JobResult:
    text: str
    is_error: bool
    turns: int | None = None
    cost_usd: float | None = None
    # Sessions: Claude Code's session id to resume, the workspace to carry to
    # the next run (a gzipped tar), why it wasn't kept if it wasn't, and the
    # repo copy's change so far.
    session_id: str | None = None
    state: bytes | None = None
    state_note: str = ""
    changes: str | None = None
    # The change since the repo copy was last applied to the server's
    # checkout (None: never applied, or not since a refresh).
    unapplied: str | None = None
    # What this run alone changed ("" for nothing), and the change since the
    # repo copy was last made into a pull request (None: unknown, or never).
    turn_changes: str | None = None
    since_pr: str | None = None
    # Hosts its egress proxy refused during the run, and how often (agents
    # with approvals only).
    blocked: dict[str, int] | None = None
    total_tokens: int | None = None
    cost_basis: str | None = None


@dataclass(frozen=True)
class SessionIO:
    """What a session run starts from: the conversation to resume (None for
    the first run) and the workspace the last run left (a gzipped tar)."""

    resume: str | None = None
    state: bytes | None = None
    # Sites approved for this conversation, let through while it runs, and
    # the ones a person kept blocked, refused without asking again.
    approved: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()
    # The workspace's repo copy is what a pull request was just made from:
    # tag it, so a later refresh knows what came after.
    mark_pull_request: bool = False
    # Swap the repo copy for the fresh snapshot sent ahead of the workspace:
    # "merged" (its pull request was merged: carry over what came after it)
    # or "update" (someone asked for a newer copy: carry over everything).
    # "" leaves it alone.
    refresh_repo: str = ""
    # The repo copy is what was just applied to the server's checkout: tag
    # it, so later runs can show what came after.
    mark_applied: bool = False


def job_network(profile: Profile) -> str:
    # A reload can switch providers while another job still uses the old proxy.
    prefix = "litellm-jobs" if profile.provider == "litellm" else "claude-jobs"
    return f"{prefix}-{profile.name}"


def proxy_name(profile: Profile) -> str:
    prefix = "litellm-egress" if profile.provider == "litellm" else "claude-egress"
    return f"{prefix}-{profile.name}"


# ── model tokens ─────────────────────────────────────────────────────────
#
# A job never gets the real Claude token. It gets a run token,
# "<run id>.<agent>.<expires>.<hmac>", and talks to the model API through its
# agent's egress proxy at /anthropic. The proxy checks the run token and swaps
# in the real one, so a token copied out of a job is good only through that
# agent's proxy (which the job's network can reach and nothing else can),
# only until the run's time limit, and is useless anywhere on the internet.
# (egress/egress-proxy.js runToken checks the same format.)

MODEL_PATH = "/anthropic"


def run_token_key(secret: str, agent: str) -> str:
    """The key an agent's proxy checks run tokens with, derived from the real
    token so there's nothing new to configure; only that proxy holds it."""
    return hmac.new(secret.encode(), ("run-token:" + agent).encode(), hashlib.sha256).hexdigest()


def run_token(key: str, run_id: str, agent: str, lifetime_s: int, now: float | None = None) -> str:
    expires = int((now if now is not None else time.time()) + lifetime_s)
    payload = f"{run_id}.{agent}.{expires}"
    return f"{payload}.{hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()}"


def mcp_config(profile: Profile, token: str) -> dict:
    """The agent's brokers as HTTP MCP servers, reached through its proxy."""
    base = f"http://{proxy_name(profile)}:{PROXY_PORT}"
    return {
        "mcpServers": {
            name: {"type": "http", "url": f"{base}/broker/{name}/mcp", "headers": {"Authorization": f"Bearer {token}"}}
            for name in profile.brokers.names
        }
    }


def command(profile: Profile, broker_token: str | None = None, resume: str | None = None) -> list[str]:
    """Claude's arguments. The prompt goes in on stdin (see ``Runner.run``):
    Linux refuses to start a program with any one argument over 128 KiB, and
    a card listing hundreds of findings is bigger than that."""
    allowed = list(profile.allowed_tools)
    if broker_token:
        # Each granted tool by name, so Claude Code refuses the rest too.
        allowed += [f"mcp__{name}__{tool}" for name in profile.brokers.names
                    for tool in getattr(profile.brokers, name).allow]
    cmd = [
        "-p",
        # One JSON event per line as it works, ending with the result event:
        # the runner turns them into the run's steps (steps.py).
        "--output-format", "stream-json",
        "--verbose",
        "--max-turns", str(profile.max_turns),
        "--allowedTools", ",".join(allowed),
    ]
    if disallowed := [t for t in RISKY_TOOLS if t not in profile.allowed_tools]:
        cmd += ["--disallowedTools", ",".join(disallowed)]
    if "WebFetch" in profile.allowed_tools:
        # WebFetch asks Anthropic whether a domain is safe before fetching it,
        # which the egress proxy refuses (only the model relay reaches
        # api.anthropic.com), so every fetch would fail. The proxy's allowlist
        # is what limits where a job can go. A flag, because Claude Code
        # ignores this key in settings files inside the launch folder.
        cmd += ["--settings", json.dumps({"skipWebFetchPreflight": True})]
    if broker_token:
        cmd += ["--mcp-config", json.dumps(mcp_config(profile, broker_token)), "--strict-mcp-config"]
    if profile.model:
        cmd += ["--model", profile.model]
    if profile.instructions:
        cmd += ["--append-system-prompt", profile.instructions]
    if resume:
        cmd += ["--resume", resume]
    return cmd


# For a job with files to unpack: stdin holds a tar of INPUT_BYTES bytes, then
# the prompt. head stops at exactly that many bytes, so Claude reads the rest.
UNPACK = (
    'head -c "$INPUT_BYTES" | tar -x -f - -C /work --no-same-owner --no-same-permissions '
    '|| { echo "couldn\'t unpack the job\'s files into /work" >&2; exit 3; }; exec claude "$@"'
)


# Lines the session wrapper prints after Claude exits. Claude's own output is
# stream-json, one JSON object per line, so none of it starts with these.
END_MARK, CHANGES_MARK, STATE_MARK, DONE_MARK, TOO_BIG = (
    "@@dispatcher-end@@", "@@dispatcher-changes@@", "@@dispatcher-state@@", "@@dispatcher-done@@", "@@too-big@@",
)
# The change since the repo copy was last applied to the server's checkout,
# after a line saying it was ("applied"); without that line it never was.
UNAPPLIED_MARK, APPLIED_LINE = "@@dispatcher-unapplied@@", "applied"
# What this run alone changed (since the repo copy as it was just before
# Claude started), and the change since the pull request was last made from
# the repo copy, each after a line saying it's there.
TURN_MARK, SINCE_PR_MARK, PRESENT_LINE = "@@dispatcher-turn@@", "@@dispatcher-since-pr@@", "present"
STATE_MAX_BYTES = 64 * 1024 * 1024  # gzipped
CHANGES_MAX_BYTES = 1_000_000

# For a session run. stdin holds, in order: the repo snapshot (INPUT_BYTES,
# the first run, or a run that updates the copy), the last run's
# workspace (STATE_BYTES, later runs), then the prompt. The first run makes
# the repo copy a git repo, so the change so far is `git diff
# dispatcher-snapshot`. After Claude exits it prints that diff and the
# workspace (/work and ~/.claude, where the transcript is), each base64 after
# a marker line, and exits with Claude's code.
#
# MARK_PR (the first run after a pull request was opened or updated) commits
# the repo copy as it was then and tags it dispatcher-pr. REFRESH_REPO swaps
# the repo copy for the fresh snapshot sent ahead of the workspace, keeping
# the conversation's changes: "merged" (the first run after its pull request
# was merged) keeps what changed since dispatcher-pr, since the rest is in the
# snapshot now; "update" (someone asked for a newer copy) keeps everything
# since dispatcher-snapshot. Either way it's a three-way merge (git
# merge-tree) of those changes with what changed upstream since, so a change
# that's upstream already merges cleanly instead of applying twice. When they
# conflict, the copy is the plain snapshot and the changes are left in
# /work/unapplied.patch. MARK_APPLIED (the first run after
# the diff was applied to the server's checkout) does the same as MARK_PR with
# a dispatcher-applied tag, and from then on each run also prints the change
# since that tag, which is what the next Apply would put on the server. A
# refresh starts the repo copy over, so the tag goes with it.
#
# Just before Claude starts (after any tagging or refresh, so none of that
# counts), the repo copy is written to a git tree, and afterwards the change
# since that tree is printed too: what this turn alone did. While the
# dispatcher-pr tag is there, so is the change since it.
SESSION_SH = f"""
fail() {{ echo "$1" >&2; exit 3; }}
if [ "${{INPUT_BYTES:-0}}" -gt 0 ]; then
  dest=/work
  if [ -n "${{REFRESH_REPO:-}}" ]; then dest=/work/.fresh; mkdir -p "$dest"; fi
  head -c "$INPUT_BYTES" | tar -x -f - -C "$dest" --no-same-owner --no-same-permissions \
    || fail "couldn't unpack the repo into /work"
fi
if [ "${{STATE_BYTES:-0}}" -gt 0 ]; then
  head -c "$STATE_BYTES" | tar -xz -f - -C / --no-same-owner || fail "couldn't restore the session's workspace"
fi
if [ -n "${{MARK_PR:-}}" ] && [ -d /work/repo/.git ]; then
  (cd /work/repo && git add -A && git commit -q --allow-empty -m "in the pull request" \
    && git tag -f dispatcher-pr) >/dev/null 2>&1
fi
if [ -n "${{MARK_APPLIED:-}}" ] && [ -d /work/repo/.git ]; then
  (cd /work/repo && git add -A && git commit -q --allow-empty -m "applied to the server" \
    && git tag -f dispatcher-applied) >/dev/null 2>&1
fi
if [ -n "${{REFRESH_REPO:-}}" ] && [ -d /work/.fresh/repo ]; then
  if git -C /work/repo rev-parse -q --verify dispatcher-snapshot >/dev/null 2>&1; then
    (
      set -e
      cd /work/repo
      base=dispatcher-snapshot
      if [ "$REFRESH_REPO" = merged ] && git rev-parse -q --verify dispatcher-pr >/dev/null 2>&1; then
        base=dispatcher-pr
      fi
      b=$(git rev-parse "$base^{{commit}}")
      git add -A
      w=$(git commit-tree "$(git write-tree)" -p "$b" -m "before the update")
      ft=$(GIT_INDEX_FILE=/tmp/.fresh.idx git --work-tree=/work/.fresh/repo add -A \
        && GIT_INDEX_FILE=/tmp/.fresh.idx git write-tree)
      f=$(git commit-tree "$ft" -p "$b" -m snapshot)
      if t=$(git merge-tree --write-tree "$w" "$f" 2>/dev/null); then
        t=$(echo "$t" | head -n 1)
      else
        t=$ft
        git diff --binary "$b" "$w" > /work/unapplied.patch
      fi
      git read-tree --reset -u "$t"
      git update-ref HEAD "$f"
      git tag -f dispatcher-snapshot "$f"
      git tag -d dispatcher-pr dispatcher-applied 2>/dev/null || true
    ) >/dev/null 2>&1 || fail "couldn't update the repo copy"
  else
    rm -rf /work/repo && mv /work/.fresh/repo /work/repo
  fi
  rm -rf /work/.fresh /tmp/.fresh.idx
fi
if [ -d /work/repo ] && [ ! -d /work/repo/.git ]; then
  (cd /work/repo && git init -q && git add -A && git commit -q --allow-empty -m snapshot \
    && git tag dispatcher-snapshot) >/dev/null 2>&1
fi
turn_tree=""
if [ -d /work/repo/.git ]; then
  turn_tree=$(git -C /work/repo add -A >/dev/null 2>&1 && git -C /work/repo write-tree 2>/dev/null)
fi
# Through cat: claude (Node) sets its stdout non-blocking, and on a shared
# pipe that makes the base64 below fail part way with EAGAIN.
{{ claude "$@"; echo $? > /tmp/.code; }} | cat
code=$(cat /tmp/.code 2>/dev/null || echo 1)
echo "{END_MARK} $code"
echo "{CHANGES_MARK}"
if git -C /work/repo rev-parse -q --verify dispatcher-snapshot >/dev/null 2>&1; then
  git -C /work/repo add -A -N >/dev/null 2>&1
  git -C /work/repo diff dispatcher-snapshot 2>/dev/null | head -c {CHANGES_MAX_BYTES} | base64
fi
echo "{UNAPPLIED_MARK}"
if git -C /work/repo rev-parse -q --verify dispatcher-applied >/dev/null 2>&1; then
  echo "{APPLIED_LINE}"
  git -C /work/repo diff dispatcher-applied 2>/dev/null | head -c {CHANGES_MAX_BYTES} | base64
fi
echo "{TURN_MARK}"
if [ -n "$turn_tree" ]; then
  echo "{PRESENT_LINE}"
  git -C /work/repo add -A -N >/dev/null 2>&1
  git -C /work/repo diff "$turn_tree" 2>/dev/null | head -c {CHANGES_MAX_BYTES} | base64
fi
echo "{SINCE_PR_MARK}"
if git -C /work/repo rev-parse -q --verify dispatcher-pr >/dev/null 2>&1; then
  echo "{PRESENT_LINE}"
  git -C /work/repo diff dispatcher-pr 2>/dev/null | head -c {CHANGES_MAX_BYTES} | base64
fi
echo "{STATE_MARK}"
tar -cz -f /tmp/.state.tgz -C / --exclude=home/node/.claude/.credentials.json work home/node/.claude 2>/dev/null
size=$(wc -c < /tmp/.state.tgz)
if [ "$size" -le {STATE_MAX_BYTES} ]; then base64 /tmp/.state.tgz; else echo "{TOO_BIG} $size"; fi
rm -f /tmp/.state.tgz
echo "{DONE_MARK}"
exit $code
"""


def _sections(rest: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = None
    for line in rest.splitlines():
        if line in (CHANGES_MARK, UNAPPLIED_MARK, TURN_MARK, SINCE_PR_MARK, STATE_MARK, DONE_MARK):
            current = line
            sections[line] = []
        elif current is not None:
            sections[current].append(line)
    return sections


def decode(lines: list[str]) -> bytes | None:
    try:
        return base64.b64decode("".join(lines), validate=True)
    except (binascii.Error, ValueError):
        return None


def split_unapplied(stdout: str) -> str | None:
    """A session run's change since its repo copy was last applied to the
    server's checkout: None if it never was (or not since a refresh), "" if
    nothing changed since."""
    return split_marked(stdout, UNAPPLIED_MARK, APPLIED_LINE)


def split_marked(stdout: str, mark: str, present: str = PRESENT_LINE) -> str | None:
    """A diff printed after ``mark`` and a line saying it's there: None if it
    isn't (or the job stopped before printing it), "" for no change."""
    _, end, rest = stdout.partition(END_MARK)
    if not end or DONE_MARK not in rest:
        return None
    lines = _sections(rest).get(mark, [])
    if not lines or lines[0] != present:
        return None
    raw = decode(lines[1:])
    if raw is None:
        return None
    return raw.decode(errors="replace")


def split_session_output(stdout: str) -> tuple[str, str | None, bytes | None, str]:
    """A session run's stdout as (Claude's output, the diff, the workspace,
    why the workspace wasn't kept). Without the end marker (the job was
    killed or the wrapper failed) there's no diff or workspace."""
    head, mark, rest = stdout.partition("\n" + END_MARK)
    if not mark:
        if stdout.startswith(END_MARK):
            head, rest = "", stdout[len(END_MARK):]
        else:
            return stdout, None, None, "the job stopped before saving its workspace"
    if DONE_MARK not in rest:
        return head, None, None, "the job stopped while saving its workspace"
    sections = _sections(rest)
    raw_changes = decode(sections.get(CHANGES_MARK, []))
    changes = raw_changes.decode(errors="replace") if raw_changes else None
    state_lines = sections.get(STATE_MARK, [])
    if state_lines and state_lines[0].startswith(TOO_BIG):
        size = state_lines[0].split()[-1]
        mb = int(size) // (1024 * 1024) if size.isdigit() else "?"
        return head, changes, None, (f"the workspace was {mb} MB gzipped, over the "
                                     f"{STATE_MAX_BYTES // (1024 * 1024)} MB limit")
    state = decode(state_lines)
    if not state:
        return head, changes, None, "the job didn't save its workspace"
    return head, changes, state, ""


def resource_attributes(profile: Profile, run_id: str, trigger: str = "") -> str:
    """OTEL_RESOURCE_ATTRIBUTES: comma-separated key=value, values percent-encoded."""
    attrs = {"job.profile": profile.name, "job.id": run_id}
    if trigger:
        attrs["job.trigger"] = trigger
    return ",".join(f"{k}={quote(v, safe='')}" for k, v in attrs.items())


def telemetry_env(profile: Profile, proxy: str, run_id: str = "", trigger: str = "") -> dict[str, str]:
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_METRICS_EXPORTER": "otlp",
        # Events (prompts, API calls, tool decisions and results) go to SigNoz
        # too, with full prompt text and tool inputs, so a failed job can be
        # read back afterwards.
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_LOG_USER_PROMPTS": "1",
        "OTEL_LOG_TOOL_DETAILS": "1",
        # Spans (beta) linking each prompt to its API calls and tool runs.
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": proxy,
        "OTEL_RESOURCE_ATTRIBUTES": resource_attributes(profile, run_id, trigger),
        # Otherwise the exporter asks the proxy to CONNECT to itself.
        "NO_PROXY": proxy_name(profile),
    }


def container_options(
    profile: Profile, token: str, image: str, telemetry: bool = False, run_id: str = "", trigger: str = "",
    gateway: Gateway | None = None,
) -> dict:
    proxy = f"http://{proxy_name(profile)}:{PROXY_PORT}"
    run_id = run_id or new_run_id()
    # A run token (see run_token), never the real one. Behind a gateway it's
    # sent as a plain bearer token, as for an API key: a Claude subscription
    # token would have Claude Code ask for features only Anthropic has.
    credential = {"ANTHROPIC_AUTH_TOKEN": token} if gateway else {"CLAUDE_CODE_OAUTH_TOKEN": token}
    return dict(
        image=image,
        name=f"claude-job-{run_id}",
        user="1000:1000",
        environment={
            **credential,
            # Which of the gateway's models opus, sonnet and haiku mean.
            **(gateway.job_env(profile.model, profile.background_model) if gateway else {}),
            "ANTHROPIC_BASE_URL": proxy + MODEL_PATH,
            # Update checks, error reports and feature flags would go straight
            # to api.anthropic.com, which the proxy no longer lets through.
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "HTTPS_PROXY": proxy,
            "HTTP_PROXY": proxy,
            # The proxy itself is reached directly: telemetry and brokers.
            "NO_PROXY": proxy_name(profile),
            **(telemetry_env(profile, proxy, run_id, trigger) if telemetry else {}),
            **(HOLD_ENV if profile.approvals else {}),
            # A broker call that waits for a person holds for up to
            # actions.WAIT_SECONDS; Claude Code mustn't give up on it first.
            **({"MCP_TOOL_TIMEOUT": str(ACTION_TOOL_TIMEOUT_MS)} if profile.brokers.gated else {}),
        },
        network=job_network(profile),
        read_only=True,
        tmpfs={
            "/tmp": "rw,size=256m",
            "/home/node": "rw,size=256m,uid=1000,gid=1000",
            "/work": "rw,size=512m,uid=1000,gid=1000",
        },
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
        pids_limit=256,
        mem_limit=profile.memory,
        nano_cpus=int(profile.cpus * 1e9),
        runtime=profile.runtime,
        labels={LABEL: "job", f"{LABEL}.profile": profile.name, f"{LABEL}.run": run_id},
        # The prompt is written to stdin. Created without detach, docker-py
        # also sets StdinOnce, so stdin closes once the prompt is all sent.
        stdin_open=True,
    )


def docker_ns(stamp: bytes) -> int | None:
    """A Docker log timestamp (RFC 3339 with up to nanoseconds) as
    nanoseconds since the epoch, or None if it isn't one."""
    try:
        text = stamp.decode().rstrip("Z")
        whole, _, frac = text.partition(".")
        secs = int(dt.datetime.fromisoformat(whole).replace(tzinfo=dt.UTC).timestamp())
        return secs * 1_000_000_000 + int((frac + "000000000")[:9])
    except (ValueError, UnicodeDecodeError):
        return None


def tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def result_line(stdout: str) -> JobResult | None:
    """Claude Code's result, from the last JSON line that has one (the
    ``result`` event of ``stream-json``, or ``--output-format json``)."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "result" in data:
            usage = data.get("usage")
            tokens = None
            if isinstance(usage, dict):
                tokens = token_count(usage, "input_tokens", "output_tokens",
                                     *(k for k in ("cache_read_input_tokens", "cache_creation_input_tokens")
                                       if k in usage))
            models = data.get("modelUsage")
            bases = {provider_basis(m) or "unknown" for m in models} if isinstance(models, dict) else set()
            return JobResult(
                total_tokens=tokens,
                cost_basis=next(iter(bases)) if len(bases) == 1 else "mixed" if bases else None,
                text=str(data.get("result") or ""),
                is_error=bool(data.get("is_error")),
                turns=data.get("num_turns"),
                cost_usd=data.get("total_cost_usd"),
                session_id=data.get("session_id") if isinstance(data.get("session_id"), str) else None,
            )
    return None


def no_result(stdout: str, stderr: str = "", exit_code: int | None = None, oom: bool = False) -> JobResult:
    """The failure when Claude printed no result: what there is to go on is the
    exit code, whether the container ran out of memory, and the end of what
    Claude wrote to stderr and stdout."""
    why = "Claude didn't return a result"
    if exit_code is not None:
        why += f" (exit code {exit_code})"
    parts = [why + "."]
    if oom:
        parts.append("The job ran out of memory; raise the profile's memory limit.")
    if stderr.strip():
        parts.append(f"Error output:\n{tail(stderr)}")
    if stdout.strip():
        parts.append(f"Last output:\n{tail(stdout)}")
    if not stderr.strip() and not stdout.strip():
        parts.append("It wrote nothing to stdout or stderr.")
    return JobResult(text="\n\n".join(parts), is_error=True)


def parse_output(stdout: str) -> JobResult:
    return result_line(stdout) or no_result(stdout)


class Runner:
    def __init__(
        self,
        token: str,
        images: Images,
        client: docker.DockerClient | None = None,
        otlp_upstream: str | None = None,
        broker_secret: str = "",
        broker_dir: str = "",
        model_upstream: str = "",
        gateway: Gateway | None = None,
    ):
        # Only direct Anthropic proxies receive this token.
        self.token = token
        # A LiteLLM gateway the model API goes to instead of Anthropic
        # (gateway.py), or None.
        self.gateway = gateway
        # The proxy defaults to api.anthropic.com; tests point it elsewhere.
        self.model_upstream = model_upstream
        self.otlp_upstream = otlp_upstream
        # BROKER_SECRET, and the brokers' socket folder on the host, which
        # proxies of agents with brokers mount read-only.
        self.broker_secret = broker_secret
        self.broker_dir = broker_dir
        self.client = client or docker.from_env()
        self.images = images

    # ── egress ───────────────────────────────────────────────────────────

    def _network(self, name: str, internal: bool):
        try:
            return self.client.networks.get(name)
        except NotFound:
            log.info("creating network %s (internal=%s)", name, internal)
            return self.client.networks.create(name, driver="bridge", internal=internal, labels={LABEL: "network"})

    def _job_running(self, profile: Profile) -> bool:
        running = self.client.containers.list(filters={
            "network": job_network(profile), "label": [f"{LABEL}=job", f"{LABEL}.profile={profile.name}"],
        })
        return bool(running)

    def ensure_egress(self, profile: Profile) -> None:
        """Make sure the profile's network and proxy exist with its current
        allowlist, OTLP upstream and proxy image.

        A proxy that's out of date is replaced, unless a job of this profile is
        still running through it: removing it would cut that job off, so it's
        kept until the next run finds the profile idle."""
        # The model API goes through the proxy's relay, so api.anthropic.com
        # itself isn't on the CONNECT allowlist.
        allow = ",".join(profile.egress)
        upstream = self.otlp_upstream or ""
        image = self.images.egress_image()  # tagged by a hash of egress/
        brokers = self._broker_proxy_env(profile)
        gateway = gateway_for(profile, self.gateway)
        token = gateway.key if gateway else self.token
        model = {"MODEL_TOKEN": token, "RUN_TOKEN_KEY": run_token_key(token, profile.name)}
        if profile.approvals:
            model.update({"APPROVED_FILE": APPROVED_FILE, "DENIED_FILE": DENIED_FILE,
                          "HOLD_SECONDS": str(HOLD_SECONDS)})
        if self.model_upstream:
            model["MODEL_UPSTREAM"] = self.model_upstream
        if gateway:
            model["MODEL_UPSTREAM"] = gateway.url
            # The proxy names each model call's run for LiteLLM's spend logs.
            model["MODEL_GATEWAY"] = "litellm"
        # Hashed, so the label doesn't carry the token; a new token still
        # replaces the proxy.
        digest = hashlib.sha256(
            f"{allow}|{upstream}|{image}|{sorted(brokers.items())}|{sorted(model.items())}".encode()
        ).hexdigest()[:12]
        jobs_net = self._network(job_network(profile), internal=True)
        self._network(OUT_NETWORK, internal=False)
        name = proxy_name(profile)
        try:
            existing = self.client.containers.get(name)
            if existing.labels.get(f"{LABEL}.allow") == digest and existing.status == "running":
                return
            if existing.status == "running" and self._job_running(profile):
                log.info("%s is out of date but a %s job is using it; replacing it after", name, profile.name)
                return
            existing.remove(force=True)
        except NotFound:
            pass
        log.info("starting %s allowing %s", name, allow)
        proxy = self.client.containers.create(
            image=image,
            name=name,
            environment={
                "EGRESS_ALLOW": allow,
                "EGRESS_PORT": str(PROXY_PORT),
                "EGRESS_PROFILE": profile.name,
                "OTLP_UPSTREAM": upstream,
                **model,
                **brokers,
            },
            volumes={self.broker_dir: {"bind": BROKER_MOUNT, "mode": "ro"}} if brokers else None,
            # Where set_approved writes this conversation's approved sites.
            tmpfs={APPROVED_DIR: "rw,size=64k,uid=1000,gid=1000,mode=0700"} if profile.approvals else None,
            user="1000:1000",
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            mem_limit="128m",
            pids_limit=64,
            network=OUT_NETWORK,
            restart_policy={"Name": "unless-stopped"},
            labels={LABEL: "egress", f"{LABEL}.allow": digest},
        )
        jobs_net.connect(proxy, aliases=[name])
        proxy.start()

    def remove_orphans(self) -> int:
        """Remove job containers left by an earlier dispatcher process."""
        n = 0
        for c in self.client.containers.list(all=True, filters={"label": f"{LABEL}=job"}):
            try:
                c.remove(force=True)
                n += 1
            except NotFound:
                pass
        return n

    def set_approved(self, profile: Profile, hosts: tuple[str, ...] | list[str]) -> None:
        """Let the agent's proxy through to these extra hosts (replacing any
        before), or to none. Written into the proxy's own tmpfs, which it
        re-reads on its next CONNECT, and while it holds one."""
        self._write_hosts(profile, APPROVED_FILE, hosts)

    def set_denied(self, profile: Profile, hosts: tuple[str, ...] | list[str]) -> None:
        """Have the agent's proxy refuse these hosts without holding them
        (replacing any before): the ones a person kept blocked. Rewriting it
        also makes the proxy forget the hosts nobody answered for, so it's
        written at the start and end of every run."""
        self._write_hosts(profile, DENIED_FILE, hosts)

    def _write_hosts(self, profile: Profile, path: str, hosts: tuple[str, ...] | list[str]) -> None:
        if not profile.approvals:
            return
        hosts = [h for h in hosts if SITE.fullmatch(h)]
        try:
            proxy = self.client.containers.get(proxy_name(profile))
            code, out = proxy.exec_run(
                ["sh", "-c", f'printf "%s" "$HOSTS" > {path}.new && mv {path}.new {path}'],
                environment={"HOSTS": "\n".join(hosts)},
                user="1000:1000",
            )
            if code != 0:
                log.warning("couldn't write %s's %s: %s", profile.name, path, out.decode(errors="replace")[:200])
        except NotFound:
            pass  # no proxy yet: ensure_egress makes one, and the next run sets them

    def blocked_hosts(self, profile: Profile, since: float, until: float) -> dict[str, int]:
        """Hosts the agent's proxy refused as not allowed between two times,
        with how often, from its log."""
        try:
            raw = self.client.containers.get(proxy_name(profile)).logs(
                stdout=True, stderr=False, since=int(since), until=int(until) + 1
            )
        except NotFound:
            return {}
        counts: dict[str, int] = {}
        for line in raw.decode(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("verdict") != "deny":
                continue
            if entry.get("why") not in NOT_ALLOWED:
                continue
            host = str(entry.get("host", "")).rsplit(":", 1)[0].lower().rstrip(".")
            if SITE.fullmatch(host):
                counts[host] = counts.get(host, 0) + 1
        return counts

    def _broker_proxy_env(self, profile: Profile) -> dict[str, str]:
        """What an agent's proxy needs to relay to the brokers; empty for an
        agent without them, whose proxy doesn't mount the socket at all."""
        if not profile.brokers.names or not self.broker_secret or not self.broker_dir:
            return {}
        return {
            "BROKER_SOCKET": f"{BROKER_MOUNT}/broker.sock",
            "BROKER_NAMES": ",".join(profile.brokers.names),
            "BROKER_PROXY_KEY": tokens.proxy_key(self.broker_secret, profile.name),
        }

    # ── jobs ─────────────────────────────────────────────────────────────

    def run(
        self,
        profile: Profile,
        prompt: str,
        run_id: str = "",
        trigger: str = "",
        on_step: Callable[[Step, int], None] | None = None,
        files: bytes | None = None,
        session: SessionIO | None = None,
        holds: SiteHolds | None = None,
    ) -> JobResult:
        """Run one job and return Claude's result. ``on_step`` gets each step
        as it happens, with the milliseconds since the job started. ``files``
        is a tar unpacked into /work before Claude starts. ``session`` makes
        it a session run, which resumes from it and returns the next one.
        ``holds`` gets the sites the proxy holds for a person while it runs
        (agents with approvals)."""
        run_id = run_id or new_run_id()
        if profile.brokers.names and (not self.broker_secret or not self.broker_dir):
            return JobResult(text=f"{profile.name} has brokers, but BROKER_SECRET or BROKER_SOCKET_DIR isn't set.",
                             is_error=True)
        image = self.images.job_image(profile.image_dir, profile.name)
        self.ensure_egress(profile)
        broker_token = None
        if profile.brokers.names:
            # Minted after any image build, and lives as long as the run may
            # plus slack; the brokers also check the run table, so it stops
            # working when the run finishes.
            broker_token = tokens.mint(self.broker_secret, run_id, profile.name, profile.brokers.digest(),
                                       profile.timeout_minutes * 60 + 300)
        # Good for as long as the run may take, plus slack.
        gateway = gateway_for(profile, self.gateway)
        token = gateway.key if gateway else self.token
        model_token = run_token(run_token_key(token, profile.name), run_id, profile.name,
                                profile.timeout_minutes * 60 + 300)
        options = container_options(
            profile, model_token, image, telemetry=bool(self.otlp_upstream), run_id=run_id, trigger=trigger,
            gateway=gateway,
        )
        stdin = (files or b"") + prompt.encode()
        if session is not None:
            options["entrypoint"] = ["sh", "-c", SESSION_SH, "claude"]
            options["environment"].update({
                "INPUT_BYTES": str(len(files or b"")),
                "STATE_BYTES": str(len(session.state or b"")),
                "GIT_AUTHOR_NAME": "Claude", "GIT_AUTHOR_EMAIL": "claude@localhost",
                "GIT_COMMITTER_NAME": "Claude", "GIT_COMMITTER_EMAIL": "claude@localhost",
            })
            if session.mark_pull_request:
                options["environment"]["MARK_PR"] = "1"
            if session.refresh_repo:
                options["environment"]["REFRESH_REPO"] = session.refresh_repo
            if session.mark_applied:
                options["environment"]["MARK_APPLIED"] = "1"
            stdin = (files or b"") + (session.state or b"") + prompt.encode()
        elif files:
            options["entrypoint"] = ["sh", "-c", UNPACK, "claude"]
            options["environment"]["INPUT_BYTES"] = str(len(files))
        resume = session.resume if session is not None else None
        if profile.approvals:
            self.set_approved(profile, session.approved if session is not None else ())
            self.set_denied(profile, session.denied if session is not None else ())
        wall_start = time.time()
        proxy_stop = threading.Event()
        proxy_follower = None
        container = self.client.containers.create(command=command(profile, broker_token, resume), **options)
        result: JobResult
        try:
            self._start_with_stdin(container, stdin)
            started = time.monotonic()
            # Steps are read on the side; waiting for the exit (and the time
            # limit) works as it always has.
            follower = threading.Thread(target=self._follow, args=(container, started, on_step), daemon=True)
            follower.start()
            if profile.approvals and holds is not None:
                proxy_follower = threading.Thread(
                    target=self._follow_proxy, args=(profile, wall_start, holds, proxy_stop), daemon=True
                )
                proxy_follower.start()
            try:
                status = container.wait(timeout=profile.timeout_minutes * 60)
            except (ReadTimeout, RequestsConnectionError):
                container.kill()
                follower.join(timeout=5)
                result = JobResult(text=f"Stopped after {profile.timeout_minutes} minutes.", is_error=True)
                return self._with_blocked(profile, result, wall_start)
            follower.join(timeout=10)
            stdout = container.logs(stdout=True, stderr=False).decode(errors="replace")
            extra: dict = {}
            if session is not None:
                unapplied = split_unapplied(stdout)
                turn_changes = split_marked(stdout, TURN_MARK)
                since_pr = split_marked(stdout, SINCE_PR_MARK)
                stdout, changes, state, note = split_session_output(stdout)
                extra = {"changes": changes, "unapplied": unapplied, "turn_changes": turn_changes,
                         "since_pr": since_pr, "state": state, "state_note": note}
            result = result_line(stdout)
            if result is None:
                stderr = container.logs(stdout=False, stderr=True).decode(errors="replace")
                try:
                    container.reload()
                    oom = bool(container.attrs.get("State", {}).get("OOMKilled"))
                except NotFound:
                    oom = False
                code = status.get("StatusCode") if isinstance(status, dict) else None
                log.warning("run %s (%s) returned no result (exit %s, oom=%s): %s",
                            run_id, profile.name, code, oom, tail(stderr, 5))
                result = no_result(stdout, stderr, code, oom)
            result = dataclasses.replace(result, **extra) if extra else result
            return self._with_blocked(profile, result, wall_start)
        finally:
            try:
                container.remove(force=True)
            except NotFound:
                pass
            if proxy_follower is not None:
                proxy_stop.set()
                proxy_follower.join(timeout=10)
            if holds is not None:
                holds.finish()
            if profile.approvals:
                self.set_approved(profile, ())  # approvals last only while the conversation runs
                self.set_denied(profile, ())

    def _follow_proxy(self, profile: Profile, since: float, holds: SiteHolds, stop: threading.Event,
                      every: float = 1.0) -> None:
        """Read the agent's proxy log every ``every`` seconds while the run
        goes, passing its decisions about sites to ``holds``, so a held
        request shows up as a prompt within a second or so. One last read
        once ``stop`` is set. Best effort: errors are logged and retried."""
        last = 0  # nanoseconds since the epoch of the last line handled
        final = False
        while not final:
            final = stop.wait(every)
            try:
                raw = self.client.containers.get(proxy_name(profile)).logs(
                    stdout=True, stderr=False, timestamps=True, since=int(max(since, last / 1e9))
                )
            except Exception:  # never affects the run
                log.debug("couldn't read %s's proxy log", profile.name, exc_info=True)
                continue
            for line in raw.splitlines():
                stamp, _, body = line.partition(b" ")
                ns = docker_ns(stamp)
                if ns is None or ns <= last:
                    continue
                last = ns
                try:
                    entry = json.loads(body)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("verdict") not in ("hold", "allow", "deny"):
                    continue
                host = str(entry.get("host", "")).rsplit(":", 1)[0].lower().rstrip(".")
                if not SITE.fullmatch(host):
                    continue
                until = entry.get("until") if isinstance(entry.get("until"), str) else None
                holds.seen(entry["verdict"], host, str(entry.get("why") or ""), str(entry.get("time") or ""), until)

    def _with_blocked(self, profile: Profile, result: JobResult, since: float) -> JobResult:
        if not profile.approvals:
            return result
        try:
            blocked = self.blocked_hosts(profile, since, time.time())
        except Exception:
            log.exception("couldn't read %s's refused sites", profile.name)
            return result
        return dataclasses.replace(result, blocked=blocked)

    @staticmethod
    def _follow(container, started: float, on_step: Callable[[Step, int], None] | None) -> None:
        """Read the job's stdout as it's written, until it exits, passing each
        line's steps to ``on_step``.

        The Docker client gives up on a stream that's quiet for a minute,
        which a job thinking hard can be, so a dropped stream is picked up
        again from the last line's timestamp, skipping lines already seen.
        Best effort: a broken callback or stream never affects the job."""
        if on_step is None:
            return
        last = 0  # nanoseconds since the epoch of the last line handled
        done = False
        tools: dict[str, str] = {}  # tool_use id → name, so a failed call says which tool

        def emit(raw: bytes) -> None:
            nonlocal last, done
            stamp, _, line = raw.partition(b" ")
            ns = docker_ns(stamp)
            if ns is not None:
                if ns <= last:
                    return
                last = ns
            if not line.strip() or done:
                return
            if line.startswith(END_MARK.encode()):
                done = True  # the rest is the session's diff and workspace
                return
            for step in steps_from_line(line, tools):
                try:
                    on_step(step, int((time.monotonic() - started) * 1000))
                except Exception:
                    log.exception("couldn't record a step")

        for _attempt in range(1000):
            buf = b""
            try:
                since = last / 1e9 if last else None
                stream = container.logs(stdout=True, stderr=False, stream=True, follow=True, timestamps=True, since=since)
                for chunk in stream:
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        emit(line)
                emit(buf)
                return  # the job exited
            except (ReadTimeout, RequestsConnectionError):
                continue
            except NotFound:
                return
            except Exception:
                log.exception("stopped reading the job's steps")
                return

    def _start_with_stdin(self, container, data: bytes) -> None:
        """Start the container and write ``data`` to its stdin, then close it."""
        sock = container.attach_socket(params={"stdin": 1, "stream": 1})
        raw = getattr(sock, "_sock", sock)
        try:
            container.start()
            raw.sendall(data)
            raw.shutdown(socket.SHUT_WR)
        except OSError as err:
            # Claude exited before reading it all; its exit code and stderr say why.
            log.warning("couldn't write the prompt to the job's stdin: %s", err)
        finally:
            raw.close()  # not sock.close(): its HTTP response flushes it again when collected
