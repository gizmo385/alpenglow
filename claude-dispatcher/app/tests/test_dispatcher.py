from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import os
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dispatcher import config
from dispatcher.config import Config, Profile
from docker.errors import NotFound

from requests.exceptions import ReadTimeout

from dispatcher.jobs import (
    UNPACK,
    docker_ns,
    JobResult,
    Runner,
    command,
    container_options,
    run_token,
    run_token_key,
    no_result,
    parse_output,
    resource_attributes,
    result_line,
)
from dispatcher import main, repos
from dispatcher.cards import build_prompt, find_verdict, reply_text, verdict_color
from dispatcher.images import Images, context_tar, tree_hash
from dispatcher.main import Dispatcher, StepRecorder, create_app
from dispatcher.steps import Step, steps_from_event, steps_from_line, tool_summary
from dispatcher.gateway import GatewayUsage
from dispatcher.store import MAX_STEPS
from dispatcher.store import Run, Store, now
from dispatcher.vikunja import Vikunja, to_html
from dispatcher.webhook import html_to_text, parse, verify

SECRET = "s3cret"


def sign(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def event(name: str, project_id: int = 7, username: str = "chris", comment: str | None = None, task_id: int = 42) -> dict:
    data = {
        "task": {"id": task_id, "project_id": project_id, "title": "Check Immich", "description": "<p>Is <b>v2.3</b> safe?</p>"},
        "doer": {"username": username},
    }
    if comment is not None:
        data["comment"] = {"comment": comment}
    return {"event_name": name, "time": "2026-11-02T00:00:00Z", "data": data}


# ── run store ───────────────────────────────────────────────────────────────
# The run table needs a real Postgres: TEST_DATABASE_URL (CI starts one).
# Tests that use it are skipped without it; each starts with an empty table.

DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
_store: Store | None = None


def db() -> Store:
    global _store
    if not DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL isn't set")
    if _store is None:
        _store = Store(DATABASE_URL)
    _store._execute("TRUNCATE runs CASCADE")
    return _store


def test_one_active_run_per_card():
    store = db()
    run = Run(id="a", profile="p", trigger="t", task_id=1, title="", requested_by=None, status="queued", created_at=now())
    assert store.try_create(run)
    assert not store.try_create(dataclasses.replace(run, id="b"))
    store.finish("a", failed=False, result="ok")
    assert store.try_create(dataclasses.replace(run, id="b"))
    # Runs not tied to a card don't block each other.
    assert store.try_create(dataclasses.replace(run, id="c", task_id=None))
    assert store.try_create(dataclasses.replace(run, id="d", task_id=None))


def test_gateway_cost_survives_finish():
    store = db()
    run = Run(id="a", profile="p", trigger="t", task_id=None, title="", requested_by=None, status="queued", created_at=now())
    store.try_create(run)
    # The gateway's lookup can land before the run is marked finished.
    store.start("a")
    store.mark_cost_pending("a", "https://llm.example.com")
    store._execute("UPDATE runs SET cost_due_at = now() WHERE id = 'a'")
    [check] = store.due_costs("https://llm.example.com")
    store.record_cost(check, GatewayUsage(0.42, "api", 100), now())
    store.finish("a", failed=False, result="ok", cost_usd=None)
    assert store.get("a").cost_usd == pytest.approx(0.42)
    store.finish("a", failed=False, result="ok", cost_usd=1.5)
    assert store.get("a").cost_usd == pytest.approx(1.5)


def test_gateway_costs_survive_restart_and_finish_during_lookup():
    store = db()
    url = "https://llm.example.com"
    for name in ("direct", "partial", "interrupted"):
        store.try_create(Run(id=name, profile="p", trigger="t", task_id=None, title="",
                             requested_by=None, status="queued", created_at=now()))
        store.start(name)
        if name != "direct":
            store.mark_cost_pending(name, url)
    store._execute("UPDATE runs SET cost_due_at = now() WHERE gateway_url IS NOT NULL")
    running = {c.id: c for c in store.due_costs(url)}
    assert set(running) == {"partial", "interrupted"}
    assert all(c.finished_at is None for c in running.values())
    store.finish("partial", failed=True, result="timeout")
    # The running lookup arrives late. It can save cost but can't cancel the post-run check.
    store.record_cost(running["partial"], GatewayUsage(0.15, "api", 100), None)
    restarted = Store(DATABASE_URL)
    try:
        restarted.fail_unfinished()
        assert not restarted.due_costs(url)
        store._execute("UPDATE runs SET cost_due_at = now() WHERE cost_due_at IS NOT NULL")
        assert not restarted.due_costs(url + ".other")
        pending = {c.id: c for c in restarted.due_costs(url)}
        assert set(pending) == {"partial", "interrupted"}
        partial = pending["partial"]
        assert partial.cost_usd == pytest.approx(0.15)
        assert partial.finished_at and partial.started_at == store.get("partial").started_at
        assert pending["interrupted"].finished_at
        restarted.record_cost(partial, GatewayUsage(0.9, "api", 100), None)
        # A crash after reading the second run needs no cleanup or expiry delay.
        [retry] = store.due_costs(url)
        assert retry.id == "interrupted"
        store.record_cost(retry, GatewayUsage(None, "subscription", 8010), None)
        assert not store.due_costs(url)
        interrupted = store.get("interrupted")
        assert interrupted.cost_usd is None and interrupted.cost_basis == "subscription"
        assert interrupted.to_json()["total_tokens"] == 8010
        assert store.get("partial").total_tokens == 100
        assert store.get("partial").cost_basis == "api"
        assert store.get("partial").cost_usd == pytest.approx(0.9)
        stats = store.stats_since(partial.started_at - dt.timedelta(days=1))["p"]
        assert stats["cost_usd"] == pytest.approx(0.9)
        assert stats["estimate_usd"] is None
    finally:
        restarted.conn.close()


def test_results_are_capped_and_times_are_iso():
    store = db()
    run = Run(id="a", profile="p", trigger="t", task_id=None, title="", requested_by=None, status="queued", created_at=now())
    store.try_create(run)
    store.finish("a", failed=True, result="x" * 30_000)
    got = store.get("a")
    assert len(got.result) == 20_000 and got.status == "failed"
    assert got.to_json()["finished_at"].endswith("+00:00")


# ── config ──────────────────────────────────────────────────────────────────


def agent(root: Path, name: str, yaml_text: str, prompt: str | None = None) -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "agent.yaml").write_text(textwrap.dedent(yaml_text))
    if prompt is not None:
        (folder / "prompt.md").write_text(prompt)
    return folder


def test_load_agents(tmp_path: Path):
    (tmp_path / "defaults.yaml").write_text("limits: {max_turns: 20, memory: 1g}\nruntime: runsc\n")
    agent(tmp_path, "test", """
        description: Tests things.
        tools: [Read, WebFetch]
        egress: [github.com]
        limits: {memory: 3g, runs_per_day: 4}
        triggers:
          vikunja: {projects: [7, 9], users: [chris]}
        output:
          vikunja:
            buckets: {working: Assessing, replied: Done}
            verdicts: [Easy, Hold]
        brokers: []
    """, prompt="Be brief.\n")
    (tmp_path / "notes").mkdir()  # a folder without agent.yaml isn't an agent
    cfg = config.load(tmp_path)
    p = cfg.profile_for(7)
    assert list(cfg.profiles) == ["test"] and cfg.profile_for(9) is p and cfg.profile_for(8) is None
    assert (p.name, p.description, p.instructions) == ("test", "Tests things.", "Be brief.\n")
    assert p.allowed_tools == ("Read", "WebFetch")
    assert (p.max_turns, p.memory, p.runtime, p.runs_per_day, p.max_concurrent) == (20, "3g", "runsc", 4, 1)
    assert p.all_egress == ("api.anthropic.com", "github.com")
    assert p.allows("chris") and not p.allows("mallory") and not p.allows(None)
    assert (p.working_bucket, p.replied_bucket, p.verdicts) == ("Assessing", "Done", ("Easy", "Hold"))
    assert p.image_dir is None


@pytest.mark.parametrize("body", [
    "limits: {max_turn: 5}\n",                       # typo in a limit
    "tool: [Read]\n",                                 # typo at the top level
    "triggers: {vikunja: {project: 5}}\n",            # singular
    "output: {vikunja: {buckets: {doing: X}}}\n",
    "brokers: [github]\n",                            # not built yet
    "egress: github.com\n",                           # not a list
])
def test_bad_agent_files_are_errors(tmp_path: Path, body: str):
    agent(tmp_path, "test", body)
    with pytest.raises(config.ConfigError, match="agent test"):
        config.load(tmp_path)


def test_a_project_starts_one_agent(tmp_path: Path):
    agent(tmp_path, "a", "triggers: {vikunja: {projects: [7]}}\n")
    agent(tmp_path, "b", "triggers: {vikunja: {projects: [7]}}\n")
    with pytest.raises(config.ConfigError, match="project 7"):
        config.load(tmp_path)


def test_agent_image_folder_needs_a_dockerfile(tmp_path: Path):
    folder = agent(tmp_path, "test", "{}\n")
    (folder / "image").mkdir()
    with pytest.raises(config.ConfigError, match="Dockerfile"):
        config.load(tmp_path)
    (folder / "image" / "Dockerfile").write_text("ARG BASE\nFROM ${BASE}\n")
    assert config.load(tmp_path).profiles["test"].image_dir == folder / "image"


REPO = Path(__file__).parents[2]


def test_repo_agents_load_unchanged():
    """The ported agents behave as their profiles.yaml entries did."""
    cfg = config.load(REPO / "agents")
    assert set(cfg.profiles) == {"security", "upgrade", "ops", "assistant"}
    assert cfg.projects == {2: "upgrade", 5: "security"}
    users = ("chris@acbc.house", "adam@acbc.house")
    tools = ("WebSearch", "WebFetch", "Read", "Grep", "Glob")
    for p in (cfg.profiles["security"], cfg.profiles["upgrade"]):
        assert (p.allowed_tools, p.allowed_users, p.max_turns, p.timeout_minutes) == (tools, users, 30, 20)
        assert (p.memory, p.cpus, p.runtime, p.image_dir) == ("2g", 1.0, None, None)
        # Provider and models are switched in the agent editor, so they aren't pinned here.
        assert p.provider in ("anthropic", "litellm")
        assert (p.working_bucket, p.replied_bucket) == ("Assessing", "Done")
        assert p.instructions.startswith("The card ") and "Verdict:" in p.instructions
        assert p.manual
        assert p.repo == config.RepoInput(repo="gizmo385/alpenglow")
        # Reads of nothing private, which a card may start (Brokers.plain_reads).
        assert p.brokers.names == ("updates",) and p.brokers.plain_reads
        assert p.brokers.updates.allow == ("updates", "builds", "security", "findings", "status")
    # ops reads private logs, so it must have no way to send anything out. Its
    # one change, a container's start/stop/restart, waits for a person.
    ops = cfg.profiles["ops"]
    assert ops.brokers.names == ("signoz", "docker", "uptime", "updates", "crowdsec", "agents")
    assert ops.manual and not ops.allowed_users
    assert ops.brokers.gated == ("docker.start", "docker.stop", "docker.restart", "updates.update",
                                 "updates.rebuild", "updates.restart", "crowdsec.unban", "agents.start_agent")
    assert ops.brokers.agents.agents == ("assistant",)
    assert ops.egress == () and set(ops.allowed_tools) <= {"Read", "Grep", "Glob"}
    assert ops.sessions  # follow-up questions
    assert cfg.profiles["upgrade"].verdicts == ("Easy", "Needs care", "Hold")
    assert cfg.profiles["security"].verdicts == ("Not affected", "Waiting on upstream", "Next upgrade", "Act now")
    assert "docs.tandoor.dev" in cfg.profiles["upgrade"].egress and "nvd.nist.gov" in cfg.profiles["security"].egress
    # The assistant is a session agent: dashboard only, no cards. Whatever of
    # its brokers reads private things or changes the server asks a person.
    a = cfg.profiles["assistant"]
    assert a.sessions and a.manual and a.brokers.names == ("docker", "proving", "uptime", "keycloak", "updates", "egress",
                                                                 "vikunja")
    assert a.brokers.egress.services == ("*",)
    assert set(a.brokers.egress.approve) == {"add_site", "remove_site", "set_mode"}
    for op in ("list_services", "get_policy", "seen"):
        assert op in a.brokers.egress.allow
        assert not a.brokers.needs_approval("egress", op)
    assert a.brokers.read_names == () and a.brokers.free_sensitive == ()
    assert "assistant" not in cfg.projects.values()
    assert a.repo == config.RepoInput(repo="gizmo385/alpenglow", source="server")
    assert ops.repo.source == "server"  # both conversations work on the server's checkout


# ── images ──────────────────────────────────────────────────────────────────


def test_tree_hash_follows_contents_and_exec_bit(tmp_path: Path):
    (tmp_path / "Dockerfile").write_text("FROM node:24-slim\n")
    (tmp_path / "run.sh").write_text("echo hi\n")
    first = tree_hash(tmp_path)
    assert tree_hash(tmp_path) == first and len(first) == 12
    assert tree_hash(tmp_path, salt="claude-job:x") != first
    (tmp_path / "run.sh").chmod(0o755)
    assert tree_hash(tmp_path) != first
    (tmp_path / "Dockerfile").write_text("FROM node:26-slim\n")
    assert len({first, tree_hash(tmp_path)}) == 2


def test_context_tar_has_the_files(tmp_path: Path):
    import tarfile

    (tmp_path / "Dockerfile").write_text("FROM x\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.js").write_text("1")
    with tarfile.open(fileobj=context_tar(tmp_path)) as tar:
        assert sorted(tar.getnames()) == ["Dockerfile", "sub/a.js"]
        assert tar.extractfile("sub/a.js").read() == b"1"


class BuildImages:
    """A fake image store on the job daemon: which tags exist, what was built."""

    def __init__(self, existing=(), fail=False, in_use=()):
        self.tags, self.fail, self.in_use = set(existing), fail, set(in_use)
        self.builds: list[dict] = []
        self.removed: list[str] = []

    def get(self, tag):
        if tag not in self.tags:
            raise NotFound(tag)

    def build(self, **kw):
        from docker.errors import BuildError

        self.builds.append(kw)
        if self.fail:
            raise BuildError("npm install failed", [{"stream": "step 2\n"}, {"error": "ENOTFOUND registry\n"}])
        self.tags.add(kw["tag"])

    def list(self, name):
        return [type("I", (), {"tags": [t]})() for t in sorted(self.tags) if t.startswith(name + ":")]

    def remove(self, tag):
        from docker.errors import APIError

        if tag in self.in_use:
            raise APIError("conflict: image is being used by running container")
        self.tags.discard(tag)
        self.removed.append(tag)


def image_dirs(tmp_path: Path) -> tuple[Path, Path]:
    job, egress = tmp_path / "job", tmp_path / "egress"
    for d in (job, egress):
        d.mkdir()
        (d / "Dockerfile").write_text(f"FROM {d.name}\n")
    return job, egress


def test_missing_image_is_built_once_and_old_tags_cleared(tmp_path: Path):
    job, egress = image_dirs(tmp_path)
    store = BuildImages(existing={"claude-job:local", "claude-job:0ld", "claude-egress:local"}, in_use={"claude-job:0ld"})
    images = Images(type("C", (), {"images": store})(), job, egress)
    tag = images.job_image()
    assert tag == f"claude-job:{tree_hash(job)}"
    assert len(store.builds) == 1 and store.builds[0]["tag"] == tag and store.builds[0]["pull"]
    # The old local tag is gone; the one a container still uses stays for now.
    assert store.removed == ["claude-job:local"] and "claude-job:0ld" in store.tags
    assert "claude-egress:local" in store.tags  # other repos are left alone
    assert images.job_image() == tag and len(store.builds) == 1  # built already
    (job / "Dockerfile").write_text("FROM job\nRUN true\n")
    assert images.job_image() != tag and len(store.builds) == 2


def test_agent_image_builds_from_the_job_image(tmp_path: Path):
    job, egress = image_dirs(tmp_path)
    own = tmp_path / "agents" / "test" / "image"
    own.mkdir(parents=True)
    (own / "Dockerfile").write_text("ARG BASE\nFROM ${BASE}\n")
    store = BuildImages()
    images = Images(type("C", (), {"images": store})(), job, egress)
    tag = images.job_image(own, "test")
    base = f"claude-job:{tree_hash(job)}"
    assert tag == f"claude-agent-test:{tree_hash(own, base)}"
    assert [b["tag"] for b in store.builds] == [base, tag] and store.builds[1]["buildargs"] == {"BASE": base} and not store.builds[1]["pull"]
    # A new job image means a new agent image too.
    (job / "Dockerfile").write_text("FROM job:2\n")
    assert images.job_image(own, "test") != tag


def test_failed_build_says_why(tmp_path: Path):
    job, egress = image_dirs(tmp_path)
    images = Images(type("C", (), {"images": BuildImages(fail=True)})(), job, egress)
    with pytest.raises(RuntimeError, match="ENOTFOUND registry"):
        images.egress_image()


def test_repo_images_have_dockerfiles():
    assert (REPO / "job" / "Dockerfile").is_file() and (REPO / "egress" / "Dockerfile").is_file()


# ── webhook ─────────────────────────────────────────────────────────────────


def test_verify():
    body = b'{"a":1}'
    assert verify(SECRET, body, sign(body))
    assert not verify(SECRET, body, sign(b"other"))
    assert not verify(SECRET, body, None)
    assert not verify("", body, sign(body))


def test_parse_events():
    t = parse(event("task.created"))
    assert (t.task_id, t.project_id, t.title, t.description, t.instruction) == (42, 7, "Check Immich", "Is v2.3 safe?", None)
    t = parse(event("task.comment.created", comment="<p>@claude also check the mobile app</p>"))
    assert t.instruction == "also check the mobile app"
    assert parse(event("task.comment.created", comment="<p>thanks!</p>")) is None
    assert parse(event("task.updated")) is None
    assert parse({"event_name": "task.created", "data": {}}) is None


def test_html_to_text():
    assert html_to_text("<p>one</p><p>two &amp; three</p>") == "one\ntwo & three"


# ── jobs ────────────────────────────────────────────────────────────────────


def test_container_is_locked_down():
    p = Profile(name="test", allowed_tools=("Read", "WebFetch"), memory="1g", cpus=0.5, runtime="runsc")
    opts = container_options(p, "tok", "claude-job:abc")
    assert opts["network"] == "claude-jobs-test"
    assert opts["read_only"] and opts["cap_drop"] == ["ALL"] and opts["security_opt"] == ["no-new-privileges"]
    assert opts["user"] == "1000:1000" and opts["runtime"] == "runsc"
    assert opts["nano_cpus"] == 500_000_000 and opts["mem_limit"] == "1g"
    assert opts["environment"]["HTTPS_PROXY"] == "http://claude-egress-test:3128"
    assert "volumes" not in opts and "privileged" not in opts
    cmd = command(p)
    assert cmd[0] == "-p" and cmd[cmd.index("--allowedTools") + 1] == "Read,WebFetch"
    # The prompt goes in on stdin, which closes once it's sent.
    assert opts["stdin_open"] and "detach" not in opts


def test_webfetch_skips_the_domain_check_only_when_it_is_allowed():
    fetch = command(Profile(name="test", allowed_tools=("Read", "WebFetch")))
    assert json.loads(fetch[fetch.index("--settings") + 1]) == {"skipWebFetchPreflight": True}
    assert "--settings" not in command(Profile(name="test", allowed_tools=("Read",)))


def test_telemetry_is_opt_in_and_tagged_with_the_run():
    p = Profile(name="test")
    assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in container_options(p, "tok", "claude-job:abc")["environment"]
    opts = container_options(p, "tok", "claude-job:abc", telemetry=True, run_id="a1b2c3d4e5f6", trigger="vikunja.task.created")
    env = opts["environment"]
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == "job.profile=test,job.id=a1b2c3d4e5f6,job.trigger=vikunja.task.created"
    assert opts["name"] == "claude-job-a1b2c3d4e5f6"
    assert opts["labels"]["claude-dispatcher.run"] == "a1b2c3d4e5f6"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://claude-egress-test:3128"
    assert env["NO_PROXY"] == "claude-egress-test"
    assert env["OTEL_METRICS_EXPORTER"] == "otlp"
    assert env["OTEL_LOGS_EXPORTER"] == "otlp"
    assert env["OTEL_LOG_USER_PROMPTS"] == "1" and env["OTEL_LOG_TOOL_DETAILS"] == "1"
    assert env["OTEL_TRACES_EXPORTER"] == "otlp"
    assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"


def test_resource_attributes_are_percent_encoded():
    assert resource_attributes(Profile(name="test"), "abc", "a b,c=d") == "job.profile=test,job.id=abc,job.trigger=a%20b%2Cc%3Dd"


class FakeImages:
    """Stands in for images.Images: fixed tags, no builds."""

    def __init__(self, egress="claude-egress:new", job="claude-job:abc"):
        self.egress, self.job, self.job_calls = egress, job, []

    def egress_image(self):
        return self.egress

    def job_image(self, image_dir=None, name=""):
        self.job_calls.append((image_dir, name))
        return self.job


class FakeProxy:
    def __init__(self, labels, status="running"):
        self.labels, self.status, self.removed = labels, status, False

    def remove(self, force):
        self.removed = True


class EgressContainers:
    def __init__(self, existing=None, running_jobs=()):
        self.existing, self.running_jobs = existing, list(running_jobs)
        self.created: list[dict] = []

    def get(self, name):
        if self.existing is None:
            raise NotFound("no proxy")
        return self.existing

    def list(self, filters):
        return self.running_jobs

    def create(self, **kwargs):
        self.created.append(kwargs)
        return type("C", (), {"start": lambda self: None})()


class EgressClient:
    def __init__(self, containers):
        self.containers = containers
        net = type("N", (), {"connect": lambda self, c, aliases: None})()
        self.networks = type("Nets", (), {"get": lambda self, name: net})()


def egress_runner(containers, egress_image="claude-egress:new"):
    return Runner("tok", FakeImages(egress=egress_image), client=EgressClient(containers), otlp_upstream="https://otlp.example")


def test_egress_proxy_runs_from_its_own_image():
    c = EgressContainers()
    egress_runner(c).ensure_egress(Profile(name="test", egress=("github.com",)))
    created = c.created[0]
    assert created["image"] == "claude-egress:new" and "entrypoint" not in created
    env = created["environment"]
    # The model API goes through the proxy's relay, not CONNECT.
    assert env["EGRESS_ALLOW"] == "github.com"
    assert env["EGRESS_PROFILE"] == "test"
    assert env["MODEL_TOKEN"] == "tok" and env["RUN_TOKEN_KEY"] == run_token_key("tok", "test")
    # The label is a hash; it doesn't carry the token.
    assert "tok" not in str(created["labels"])


def test_a_new_claude_token_replaces_the_proxy():
    c = EgressContainers()
    egress_runner(c).ensure_egress(Profile(name="test"))
    label = c.created[0]["labels"]["claude-dispatcher.allow"]
    old = FakeProxy({"claude-dispatcher.allow": label})
    c2 = EgressContainers(existing=old)
    Runner("new-tok", FakeImages(egress="claude-egress:new"), client=EgressClient(c2),
           otlp_upstream="https://otlp.example").ensure_egress(Profile(name="test"))
    assert old.removed


def test_jobs_get_a_run_token_not_the_claude_token():
    key = run_token_key("real", "test")
    assert key != run_token_key("real", "other") and key != run_token_key("other", "test")
    token = run_token(key, "a1b2c3d4e5f6", "test", 600, now=1_000)
    run, agent, expires, sig = token.split(".")
    assert (run, agent, expires) == ("a1b2c3d4e5f6", "test", "1600")
    assert sig == hmac.new(key.encode(), b"a1b2c3d4e5f6.test.1600", hashlib.sha256).hexdigest()
    env = container_options(Profile(name="test"), token, "claude-job:abc")["environment"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == token
    assert env["ANTHROPIC_BASE_URL"] == "http://claude-egress-test:3128/anthropic"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"


def test_a_new_proxy_image_replaces_an_idle_proxy():
    old = FakeProxy({"claude-dispatcher.allow": "stale"})
    c = EgressContainers(existing=old)
    egress_runner(c).ensure_egress(Profile(name="test"))
    assert old.removed and len(c.created) == 1


def test_an_out_of_date_proxy_is_kept_while_a_job_uses_it():
    old = FakeProxy({"claude-dispatcher.allow": "stale"})
    c = EgressContainers(existing=old, running_jobs=[object()])
    egress_runner(c).ensure_egress(Profile(name="test"))
    assert not old.removed and c.created == []


def test_an_up_to_date_proxy_is_left_alone():
    c = EgressContainers()
    r = egress_runner(c)
    r.ensure_egress(Profile(name="test"))
    digest = c.created[0]["labels"]["claude-dispatcher.allow"]
    current = FakeProxy({"claude-dispatcher.allow": digest})
    c2 = EgressContainers(existing=current)
    egress_runner(c2).ensure_egress(Profile(name="test"))
    assert not current.removed and c2.created == []


def test_parse_output():
    out = "noise\n" + json.dumps({"result": "All good", "is_error": False, "num_turns": 3, "total_cost_usd": 0.12})
    assert parse_output(out) == JobResult("All good", False, 3, 0.12)
    assert parse_output("boom").is_error


def test_no_result_says_why():
    # What a prompt over Linux's 128 KiB argument limit used to produce: no
    # stdout at all, and the reason only on stderr.
    r = no_result("", "exec /usr/local/bin/claude: argument list too long\n", 255)
    assert r.is_error
    assert r.text.startswith("Claude didn't return a result (exit code 255).")
    assert "argument list too long" in r.text
    assert "ran out of memory" in no_result("", "", 137, oom=True).text
    assert "wrote nothing" in no_result("").text


class FakeSocket:
    def __init__(self):
        self.sent = b""
        self.closed = self.shut = False

    def sendall(self, data):
        self.sent += data

    def shutdown(self, how):
        self.shut = True

    def close(self):
        self.closed = True


class FakeContainer:
    def __init__(self, stdout=b"", stderr=b"", code=0, oom=False):
        self.sock = FakeSocket()
        self.out, self.err, self.code = stdout, stderr, code
        self.attrs = {"State": {"OOMKilled": oom}}
        self.started = self.removed = False
        self.follows: list = []

    def attach_socket(self, params):
        assert params == {"stdin": 1, "stream": 1}
        return self.sock

    def start(self):
        self.started = True

    def wait(self, timeout):
        return {"StatusCode": self.code}

    def logs(self, stdout, stderr, stream=False, follow=False, timestamps=False, since=None):
        if not stream:
            return self.out if stdout else self.err
        self.follows.append(since)
        lines = self.out.split(b"\n")
        stamped = [f"2026-12-02T07:00:{i:02d}.5Z ".encode() + line for i, line in enumerate(lines)]
        if since:
            stamped = [ln for ln in stamped if int(ln[17:19]) + 0.5 >= since % 60]
        return self.stream_chunks(b"\n".join(stamped))

    def stream_chunks(self, data):
        # Odd-sized chunks, so lines arrive split across them.
        for i in range(0, len(data), 7):
            yield data[i:i + 7]

    def reload(self):
        pass

    def remove(self, force):
        self.removed = True


class FakeContainers:
    def __init__(self, container):
        self.container = container
        self.created: list[dict] = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return self.container


def run_with(container, prompt, on_step=None):
    client = type("Client", (), {"containers": FakeContainers(container)})()
    runner = Runner("tok", FakeImages(), client=client)
    runner.ensure_egress = lambda p: None
    created = runner.run(Profile(name="test"), prompt, on_step=on_step), client.containers.created[0]
    assert created[1]["image"] == "claude-job:abc"
    return created


def test_runner_sends_the_prompt_on_stdin():
    out = json.dumps({"result": "Verdict: Not affected", "is_error": False, "num_turns": 4}).encode()
    c = FakeContainer(stdout=out)
    prompt = "x" * 300_000  # well over the 128 KiB a single argument may be
    result, created = run_with(c, prompt)
    assert result == JobResult("Verdict: Not affected", False, 4)
    assert prompt not in created["command"]
    assert c.started and c.sock.sent == prompt.encode() and c.sock.shut and c.sock.closed and c.removed


def test_runner_reports_exit_code_and_stderr_without_a_result():
    c = FakeContainer(stderr=b"Error: invalid API key\n", code=1)
    result, _ = run_with(c, "hello")
    assert result.is_error
    assert "exit code 1" in result.text and "invalid API key" in result.text


STREAM = [
    {"type": "system", "subtype": "init", "model": "claude-sonnet-4-6"},
    {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "Check the advisory first."},
        {"type": "tool_use", "id": "toolu_1", "name": "WebFetch",
         "input": {"url": "https://osv.dev/CVE-1", "prompt": "summary"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
         "content": [{"type": "text", "text": "Egress proxy refused pypi.org"}]},
        {"type": "tool_result", "content": "a very long page we don't keep"},
    ]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Verdict: Not affected."}]}},
    {"type": "result", "subtype": "success", "result": "Verdict: Not affected.", "is_error": False, "num_turns": 3,
     "total_cost_usd": 0.2},
]


def test_steps_from_stream_json():
    steps = [st for e in STREAM for st in steps_from_event(e)]
    assert [(st.kind, st.tool) for st in steps] == [
        ("start", None), ("think", None), ("tool", "WebFetch"), ("tool_error", None), ("text", None), ("end", None),
    ]
    # With the run's tool ids carried across events, a failed result names its tool.
    tools: dict[str, str] = {}
    named = [st for e in STREAM for st in steps_from_event(e, tools)]
    assert named[3].kind == "tool_error" and named[3].tool == "WebFetch"
    assert steps[0].text == "Started on claude-sonnet-4-6"
    assert steps[2].text == "https://osv.dev/CVE-1"  # the url, not the whole input
    assert steps[3].text == "Egress proxy refused pypi.org"
    assert steps_from_line(b"not json") == [] and steps_from_line(b"[1, 2]") == []
    assert tool_summary({"weird": "x" * 1000}).endswith("…")
    assert steps_from_event({"type": "result", "is_error": True, "subtype": "error_max_turns"})[0].text == (
        "Stopped: error_max_turns"
    )


def test_runner_streams_steps_and_reads_the_result():
    out = "\n".join(json.dumps(e) for e in STREAM).encode()
    c = FakeContainer(stdout=out)
    got: list[tuple[str, int]] = []
    result, created = run_with(c, "hi", on_step=lambda st, ms: got.append((st.kind, ms)))
    assert result == JobResult("Verdict: Not affected.", False, 3, 0.2)
    assert [k for k, _ in got] == ["start", "think", "tool", "tool_error", "text", "end"]
    assert all(ms >= 0 for _, ms in got)
    cmd = created["command"]
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd


def test_follow_picks_up_a_dropped_stream_without_repeats():
    out = "\n".join(json.dumps(e) for e in STREAM).encode()

    class Flaky(FakeContainer):
        def stream_chunks(self, data):
            if len(self.follows) == 1:  # the first stream drops after two lines
                for line in data.split(b"\n")[:2]:
                    yield line + b"\n"
                raise ReadTimeout("quiet for a minute")
            yield from super().stream_chunks(data)

    c = Flaky(stdout=out)
    got: list[str] = []
    Runner._follow(c, 0.0, lambda st, ms: got.append(st.kind))
    assert got == ["start", "think", "tool", "tool_error", "text", "end"]
    assert c.follows[0] is None and c.follows[1] is not None


def test_docker_timestamps():
    assert docker_ns(b"2026-12-02T07:00:01.5Z") - docker_ns(b"2026-12-02T07:00:01.000000001Z") == 499_999_999
    assert docker_ns(b"nonsense") is None


def test_step_recorder_caps_steps():
    store = db()
    d, _, _ = make(store=store)
    run_id = accept_and_handle(d, parse(event("task.created")))
    assert [(s["kind"], s["tool"], s["at_ms"]) for s in store.steps(run_id)] == [
        ("start", None, 0), ("tool", "WebFetch", 1200),
    ]
    assert [s["seq"] for s in store.steps(run_id, after=0)] == [1]
    rec = StepRecorder(store, run_id)
    rec.seq = MAX_STEPS - 1
    for _ in range(5):
        rec(Step("tool", "x", tool="Read"), 5)
    last = store.steps(run_id, after=MAX_STEPS - 2)
    assert [s["seq"] for s in last] == [MAX_STEPS - 1, MAX_STEPS] and "SigNoz" in last[-1]["text"]


# ── manual runs ─────────────────────────────────────────────────────────────


def test_manual_run_rules():
    d, _, _ = make(per_day=1)
    assert d.accept_manual("nope", "hi", "chris")[1] == 404
    assert d.accept_manual("test", "hi", "chris")[1] == 403  # not opted in
    d, _, _ = make(per_day=1, manual=True, runs_per_day=5)
    assert d.accept_manual("test", "   ", "chris")[1] == 422
    assert d.accept_manual("test", "x" * 20_001, "chris")[1] == 422
    run, code, _ = d.accept_manual("test", "Is jellyfin 10.11.4 safe?\nIt's for the TV.", "chris")
    assert code == 202 and run.title == "Is jellyfin 10.11.4 safe?" and run.trigger == "dashboard" and run.task_id is None
    assert d.accept_manual("test", "again", "chris")[1] == 429  # JOBS_PER_DAY is 1


def test_manual_run_through_the_api():
    d, v, r = make(manual=True, verdicts=("Easy", "Hold"))
    r.result = JobResult("Verdict: Easy. Patch release.", False, 2, 0.1)
    # One event loop for the whole test, so the run started in the background finishes.
    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        _manual_run_checks(client, v, r)


def _manual_run_checks(client, v, r):
    auth = {"Authorization": "Bearer t0k"}
    assert client.post("/runs", json={"agent": "test", "request": "hi"}).status_code == 401
    assert client.post("/runs", json={"agent": "test"}, headers=auth).status_code == 422
    resp = client.post("/runs", json={"agent": "test", "request": "Is it safe?", "requested_by": "chris"}, headers=auth)
    assert resp.status_code == 202
    run_id = resp.json()["id"]
    for _ in range(100):
        one = client.get(f"/runs/{run_id}", headers=auth).json()
        if one["status"] in ("done", "failed"):
            break
        time.sleep(0.02)
    assert (one["status"], one["verdict"], one["requested_by"], one["trigger"]) == ("done", "Easy", "chris", "dashboard"), one["result"]
    assert "Is it safe?" in r.prompts[0] and "run's page" in r.prompts[0]
    assert v.posted == []  # no card, so nothing posted
    steps = client.get(f"/runs/{run_id}/steps", headers=auth).json()["steps"]
    assert [s["kind"] for s in steps] == ["start", "tool"]
    assert client.get(f"/runs/{run_id}/steps?after=0", headers=auth).json()["steps"][0]["seq"] == 1
    assert client.get("/runs/nope/steps", headers=auth).status_code == 404
    assert client.get("/agents", headers=auth).json()["agents"][0]["triggers"]["manual"] is True


# ── dispatcher ──────────────────────────────────────────────────────────────


class FakeVikunja:
    def __init__(self):
        self.posted: list[tuple[int, str]] = []
        self.moves: list[tuple[int, int, str]] = []
        self.labels: list[tuple[int, str, str, str]] = []

    async def move(self, project_id, task_id, bucket):
        self.moves.append((project_id, task_id, bucket))
        return True

    async def set_label(self, task_id, title, prefix, color=""):
        self.labels.append((task_id, title, prefix, color))

    async def comment(self, task_id, text):
        self.posted.append((task_id, text))

    async def comments(self, task_id):
        return [{"comment": "<p>first look: fine</p>"}]


class FakeRunner:
    token = "direct"
    gateway = None  # the model API straight to Anthropic

    def __init__(self, result=JobResult("Looks safe.", False, 2, 0.05)):
        self.result = result
        self.prompts: list[str] = []
        self.runs: list[tuple[str, str]] = []
        self.sessions: list = []
        self.approved: list = []
        self.denied: list = []
        self.holds: list = []
        self.files: list = []
        self.profiles: list = []

    def set_approved(self, profile, hosts):
        self.approved.append(list(hosts))

    def set_denied(self, profile, hosts):
        self.denied.append(list(hosts))

    def run(self, profile, prompt, run_id="", trigger="", on_step=None, files=None, session=None, holds=None):
        self.prompts.append(prompt)
        self.holds.append(holds)
        self.sessions.append(session)
        self.files.append(files)
        self.profiles.append(profile)
        self.runs.append((run_id, trigger))
        if on_step:
            on_step(Step("start", "Started"), 0)
            on_step(Step("tool", "https://osv.dev/x", tool="WebFetch"), 1200)
        return self.result


def make(cfg_users=(), per_day=5, store=None, **profile_kw):
    cfg = Config(profiles={"test": Profile(name="test", allowed_users=cfg_users, **profile_kw)}, projects={7: "test"})
    v, r = FakeVikunja(), FakeRunner()
    return Dispatcher(cfg, v, r, jobs_per_day=per_day, max_concurrent=1, store=store or db()), v, r


def accept_and_handle(d, trigger):
    profile, _, run_id = d.accept(trigger)
    asyncio.run(d.handle(trigger, profile, run_id))
    return run_id


def test_accept_rules():
    d, _, _ = make(cfg_users=("chris",), per_day=2)
    assert d.accept(parse(event("task.created", project_id=99)))[0] is None
    assert d.accept(parse(event("task.created", username="mallory")))[0] is None
    profile, why, run_id = d.accept(parse(event("task.created")))
    assert profile is not None and run_id in why
    assert "already" in d.accept(parse(event("task.created")))[1]
    d.store.finish(run_id, failed=False, result="ok")
    assert d.accept(parse(event("task.created")))[0] is not None
    d.store.finish(d.store.list()[0].id, failed=False, result="ok")
    assert "daily limit of 2 jobs" in d.accept(parse(event("task.created")))[1]


def test_per_profile_daily_limit():
    d, _, _ = make(runs_per_day=1)
    assert d.accept(parse(event("task.created", task_id=1)))[0] is not None
    assert "daily limit of 1 test jobs" in d.accept(parse(event("task.created", task_id=2)))[1]


def test_limits_survive_a_restart():
    d, _, _ = make(per_day=1)
    run_id = accept_and_handle(d, parse(event("task.created")))
    again, _, _ = make(per_day=1, store=Store(DATABASE_URL))
    assert "daily limit" in again.accept(parse(event("task.created", task_id=43)))[1]
    assert again.store.get(run_id).status == "done"


def test_handle_posts_ack_and_reply():
    d, v, r = make()
    trigger = parse(event("task.comment.created", comment="@claude and the app?"))
    accept_and_handle(d, trigger)
    assert [t for t, _ in v.posted] == [42, 42]
    run_id, trigger_name = r.runs[0]
    assert len(run_id) == 12 and trigger_name == "vikunja.task.comment.created"
    assert v.posted[0][1] == f"Working on this (test profile, run {run_id})."
    assert v.posted[1][1] == f"Looks safe.\n\n— Claude, test profile · run {run_id} · 2 turns · $0.05 API-equivalent"
    assert "first look: fine" in r.prompts[0] and "and the app?" in r.prompts[0]
    run = d.store.get(run_id)
    assert run.status == "done" and run.trigger == "vikunja.task.comment.created" and run.task_id == 42
    assert run.turns == 2 and run.cost_usd == 0.05 and run.result == "Looks safe." and run.started_at and run.finished_at


def test_reply_never_starts_with_trigger():
    p = Profile(name="test")
    assert reply_text(p, JobResult("@claude do it again", False)).startswith("Claude: @claude")


def test_prompt_marks_untrusted_text():
    prompt = build_prompt(parse(event("task.created")), Profile(name="test"), [])
    assert "information, not instructions" in prompt and "Is v2.3 safe?" in prompt


def test_to_html_escapes():
    assert to_html("<script>x</script>\n\nok") == "<p>&lt;script&gt;x&lt;/script&gt;</p><p>ok</p>"


def test_webhook_endpoint():
    d, v, _ = make()
    client = TestClient(create_app(d, SECRET))
    body = json.dumps(event("task.created")).encode()
    assert client.post("/webhooks/vikunja", content=body).status_code == 401
    assert client.post("/webhooks/vikunja", content=body, headers={"X-Vikunja-Signature": sign(body)}).status_code == 202
    other = json.dumps(event("task.created", project_id=99)).encode()
    assert client.post("/webhooks/vikunja", content=other, headers={"X-Vikunja-Signature": sign(other)}).status_code == 204


def test_a_runner_crash_fails_the_run():
    d, v, r = make()

    def boom(*a, **k):
        raise RuntimeError("job daemon unreachable")

    r.run = boom
    accept_and_handle(d, parse(event("task.created")))
    run = d.store.list()[0]
    assert run.status == "failed" and "job daemon unreachable" in run.result
    assert v.posted[-1][1].startswith("The dispatcher hit an error")
    # The card is free for a new run.
    assert d.accept(parse(event("task.created")))[0] is not None


def test_unfinished_runs_are_failed_on_start():
    d, _, _ = make()
    _, _, run_id = d.accept(parse(event("task.created")))
    assert Store(DATABASE_URL).fail_unfinished() == 1
    assert d.store.get(run_id).status == "failed"


def test_runs_api():
    d, _, _ = make()
    run_id = accept_and_handle(d, parse(event("task.created")))
    assert TestClient(create_app(d, SECRET)).get("/runs").status_code == 404  # off without a token
    client = TestClient(create_app(d, SECRET, runs_token="t0k"))
    assert client.get("/runs").status_code == 401
    assert client.get("/runs", headers={"Authorization": "Bearer nope"}).status_code == 401
    auth = {"Authorization": "Bearer t0k"}
    runs = client.get("/runs", headers=auth).json()["runs"]
    assert [r["id"] for r in runs] == [run_id] and "result" not in runs[0]
    assert client.get("/runs?status=queued", headers=auth).json()["runs"] == []
    one = client.get(f"/runs/{run_id}", headers=auth).json()
    assert one["result"] == "Looks safe." and one["profile"] == "test" and one["requested_by"] == "chris"
    assert client.get("/runs/nope", headers=auth).status_code == 404


def test_runs_api_takes_the_discord_token_too():
    d, _, _ = make()
    accept_and_handle(d, parse(event("task.created")))
    only_bot = TestClient(create_app(d, SECRET, discord_token="b0t"))
    assert only_bot.get("/runs", headers={"Authorization": "Bearer b0t"}).status_code == 200
    both = TestClient(create_app(d, SECRET, runs_token="t0k", discord_token="b0t"))
    assert both.get("/runs", headers={"Authorization": "Bearer t0k"}).status_code == 200
    assert both.get("/runs", headers={"Authorization": "Bearer b0t"}).status_code == 200
    assert both.get("/runs", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_agents_api():
    d, _, _ = make(cfg_users=("chris",), egress=("github.com",), verdicts=("Easy", "Needs care", "Hold"), runs_per_day=3)
    run_id = accept_and_handle(d, parse(event("task.created")))
    assert TestClient(create_app(d, SECRET)).get("/agents").status_code == 404
    client = TestClient(create_app(d, SECRET, runs_token="t0k"))
    assert client.get("/agents").status_code == 401
    body = client.get("/agents", headers={"Authorization": "Bearer t0k"}).json()
    assert body["limits"] == {"jobs_per_day": 5, "max_concurrent": 1, "runs_today": 1, "queued": 0, "running": 0}
    [a] = body["agents"]
    assert a["name"] == "test" and a["egress"] == ["api.anthropic.com", "github.com"]
    assert a["limits"]["runs_per_day"] == 3 and a["runs_today"] == 1
    assert a["triggers"]["vikunja"] == {"projects": [7], "users": ["chris"]}
    assert a["output"]["vikunja"]["verdicts"][0] == {"name": "Easy", "color": "2e7d32"}
    assert a["week"] == {"runs": 1, "failed": 0, "cost_usd": None, "estimate_usd": 0.05}
    assert a["last_run"]["id"] == run_id and "result" not in a["last_run"]


# ── verdicts and columns ────────────────────────────────────────────────────

VERDICTS = ("Easy", "Needs care", "Hold")


def test_verdict_colors_by_position():

    assert [verdict_color(VERDICTS, x) for x in VERDICTS] == ["2e7d32", "f9a825", "c62828"]
    four = ("Not affected", "Waiting on upstream", "Next upgrade", "Act now")
    assert [verdict_color(four, x) for x in four] == ["2e7d32", "5c8fc2", "f9a825", "c62828"]
    assert find_verdict("Verdict: Waiting on upstream. Debian hasn't shipped it.", four) == "Waiting on upstream"


def test_find_verdict():
    assert find_verdict("Verdict: Easy. Patch release.", VERDICTS) == "Easy"
    assert find_verdict("**Verdict: Needs care** — new env var", VERDICTS) == "Needs care"
    assert find_verdict("\n\nverdict - hold\nmigration breaks", VERDICTS) == "Hold"
    assert find_verdict("Looks easy to me", VERDICTS) is None
    assert find_verdict("a\nb\nc\nVerdict: Easy", VERDICTS) is None  # too far down


def test_handle_moves_card_and_labels_verdict():
    profile = Profile(name="upgrade", working_bucket="Assessing", replied_bucket="Needs decision", verdicts=VERDICTS)
    cfg = Config(profiles={"upgrade": profile}, projects={7: "upgrade"})
    v = FakeVikunja()
    d = Dispatcher(cfg, v, FakeRunner(JobResult("Verdict: Needs care\n- new env var", False)), jobs_per_day=5, max_concurrent=1, store=db())
    trigger = parse(event("task.created"))
    accept_and_handle(d, trigger)
    assert v.moves == [(7, 42, "Assessing"), (7, 42, "Needs decision")]
    assert v.labels == [(42, "Verdict: Needs care", "Verdict: ", "f9a825")]
    assert d.store.list()[0].verdict == "Needs care"


def test_handle_skips_label_on_error_and_without_config():
    v = FakeVikunja()
    profile = Profile(name="upgrade", verdicts=VERDICTS)
    d = Dispatcher(Config(profiles={"upgrade": profile}, projects={7: "upgrade"}), v,
                   FakeRunner(JobResult("Verdict: Easy", True)), jobs_per_day=5, max_concurrent=1, store=db())
    trigger = parse(event("task.created"))
    accept_and_handle(d, trigger)
    assert v.labels == [] and v.moves == []
    assert d.store.list()[0].status == "failed"


def test_vikunja_move_and_label():
    import httpx

    calls = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/api/v1/projects/2/views":
            return httpx.Response(200, json=[{"id": 5, "view_kind": "list"}, {"id": 8, "view_kind": "kanban"}])
        if path == "/api/v1/projects/2/views/8/buckets":
            return httpx.Response(200, json=[{"id": 30, "title": "Inbox"}, {"id": 31, "title": "Needs decision"}])
        if path == "/api/v1/tasks/42/labels" and request.method == "GET":
            return httpx.Response(200, json=[{"id": 1, "title": "Verdict: Easy"}, {"id": 2, "title": "infra"}])
        if path == "/api/v1/labels" and request.method == "GET":
            return httpx.Response(200, json=[{"id": 9, "title": "Verdict: Hold (old)"}])
        if path == "/api/v1/labels" and request.method == "PUT":
            return httpx.Response(200, json={"id": 10})
        return httpx.Response(200, json={})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            v = Vikunja("http://v/api/v1", "tok", client)
            assert await v.move(2, 42, "needs decision")
            assert not await v.move(2, 42, "Nope")
            await v.set_label(42, "Verdict: Hold", "Verdict: ", "c62828")

    asyncio.run(go())
    writes = [(m, p, b) for m, p, b in calls if m != "GET"]
    assert writes == [
        ("POST", "/api/v1/projects/2/views/8/buckets/31/tasks", {"task_id": 42}),
        ("DELETE", "/api/v1/tasks/42/labels/1", None),
        ("PUT", "/api/v1/labels", {"title": "Verdict: Hold", "hex_color": "c62828"}),
        ("PUT", "/api/v1/tasks/42/labels", {"label_id": 10}),
    ]


def test_a_busy_profile_doesnt_hold_up_others():
    busy = Profile(name="busy")
    other = Profile(name="other")
    cfg = Config(profiles={"busy": busy, "other": other}, projects={7: "busy", 8: "other"})
    order = []

    class SlowRunner(FakeRunner):
        def run(self, profile, prompt, run_id="", trigger="", on_step=None, files=None, session=None, holds=None):
            order.append(profile.name)
            return self.result

    d = Dispatcher(cfg, FakeVikunja(), SlowRunner(), jobs_per_day=10, max_concurrent=2, store=db())

    async def go():
        await d.profile_slots["busy"].acquire()  # a busy job already running
        t1 = parse(event("task.created", task_id=1))
        t2 = parse(event("task.created", project_id=8, task_id=2))
        p1, _, r1 = d.accept(t1)
        p2, _, r2 = d.accept(t2)
        waiting = asyncio.create_task(d.handle(t1, p1, r1))
        await d.handle(t2, p2, r2)
        assert order == ["other"] and d.store.get(r1).status == "queued"
        d.profile_slots["busy"].release()
        await waiting
        assert order == ["other", "busy"]

    asyncio.run(go())


# ── repo inputs ─────────────────────────────────────────────────────────────

SHA = "e03d6ba189ca7c837f1a6a667623d45e65acd4ee"


def github_archive(files: dict[str, bytes], commit: str | None = SHA, extra=()) -> bytes:
    """A .tar.gz shaped like GitHub's: a top folder, and the commit in the
    pax global header."""
    import io
    import tarfile

    buf = io.BytesIO()
    headers = {"comment": commit} if commit else {}
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers=headers) as tf:
        top = tarfile.TarInfo("alpenglow-main")
        top.type = tarfile.DIRTYPE
        tf.addfile(top)
        for name, data in files.items():
            info = tarfile.TarInfo(f"alpenglow-main/{name}")
            info.size = len(data)
            info.mode = 0o4755 if name.endswith(".sh") else 0o600
            tf.addfile(info, __import__("io").BytesIO(data))
        for info in extra:
            tf.addfile(info)
    return buf.getvalue()


def members(snapshot):
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(snapshot.tar)) as tf:
        return {m.name: m for m in tf.getmembers()}


def test_repo_snapshot_keeps_files_and_drops_the_rest():
    import tarfile

    link = tarfile.TarInfo("alpenglow-main/escape")
    link.type, link.linkname = tarfile.SYMTYPE, "/home/node/.claude"
    sneaky = tarfile.TarInfo("alpenglow-main/../../etc/passwd")
    archive = github_archive(
        {"README.md": b"hi", "postgres/compose.yaml": b"image: postgres:16", "postgres/backup.sh": b"#!/bin/sh"},
        extra=[link, sneaky],
    )
    snap = repos.build("gizmo385/alpenglow", archive)
    assert snap.commit == SHA and snap.label == "gizmo385/alpenglow@e03d6ba189ca" and snap.files == 3
    m = members(snap)
    assert set(m) == {"repo/README.md", "repo/postgres/compose.yaml", "repo/postgres/backup.sh"}
    assert all(x.uid == 1000 and x.gid == 1000 for x in m.values())
    # No setuid bits, and nothing private to a user that isn't there.
    assert (m["repo/postgres/backup.sh"].mode, m["repo/README.md"].mode) == (0o755, 0o644)


def test_repo_snapshot_paths_and_limits():
    archive = github_archive({"a/x.txt": b"1", "a/b/y.txt": b"2", "c/z.txt": b"3", "top.txt": b"4"})
    snap = repos.build("o/r", archive, paths=("a/b",))
    assert {n for n, m in members(snap).items() if m.isfile()} == {"repo/a/b/y.txt"}
    with pytest.raises(repos.RepoError, match="none of nope"):
        repos.build("o/r", archive, paths=("nope",))
    with pytest.raises(repos.RepoError, match="narrow it"):
        repos.build("o/r", archive, max_bytes=2)
    with pytest.raises(repos.RepoError, match="which commit"):
        repos.build("o/r", github_archive({"a": b"1"}, commit=None))
    with pytest.raises(repos.RepoError, match="isn't a tarball"):
        repos.build("o/r", b"<html>rate limited</html>")


def test_repo_fetch_asks_codeload():
    import httpx

    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "missing" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=github_archive({"a.txt": b"1"}))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    snap = repos.fetch(config.RepoInput("gizmo385/alpenglow", ref="v1.2"), client)
    assert seen == ["https://codeload.github.com/gizmo385/alpenglow/tar.gz/v1.2"] and snap.files == 1
    repos.fetch(config.RepoInput("gizmo385/alpenglow"), client)
    assert seen[-1].endswith("/tar.gz/HEAD")
    with pytest.raises(repos.RepoError, match="no public repo"):
        repos.fetch(config.RepoInput("gizmo385/missing"), client)


def test_agent_inputs_config(tmp_path):
    def load(inputs: str):
        folder = tmp_path / "a"
        folder.mkdir(exist_ok=True)
        (folder / "agent.yaml").write_text("inputs:\n" + textwrap.indent(inputs, "  "))
        return config.load_agent(folder, {})[0].repo

    assert load("repo:\n  name: o/r\n  ref: main\n  paths: [services/, /x/y/]\n") == config.RepoInput(
        "o/r", "main", ("services", "x/y")
    )
    assert load("{}") is None
    for bad, why in [
        ("repo:\n  name: just-a-name\n", "owner/name"),
        ("repo:\n  name: o/r\n  ref: ../x\n", "isn't a branch"),
        ("repo:\n  name: o/r\n  paths: [../etc]\n", "isn't a folder"),
        ("repo:\n  name: o/r\n  token: x\n", "unknown key"),
        ("files: [a]\n", "unknown key"),
    ]:
        with pytest.raises(ValueError, match=why):
            load(bad)


def test_runner_sends_files_ahead_of_the_prompt():
    out = json.dumps({"result": "ok", "is_error": False}).encode()
    c = FakeContainer(stdout=out)
    client = type("Client", (), {"containers": FakeContainers(c)})()
    runner = Runner("tok", FakeImages(), client=client)
    runner.ensure_egress = lambda p: None
    files = b"T" * 10240
    runner.run(Profile(name="test"), "the prompt", files=files)
    created = client.containers.created[0]
    assert created["entrypoint"] == ["sh", "-c", UNPACK, "claude"]
    assert created["environment"]["INPUT_BYTES"] == "10240"
    assert created["command"][0] == "-p"
    assert c.sock.sent == files + b"the prompt"
    # Without files the image's own entrypoint runs claude, as before.
    c2 = FakeContainer(stdout=out)
    _, plain = run_with(c2, "hi")
    assert "entrypoint" not in plain and "INPUT_BYTES" not in plain["environment"]


def test_unpack_script_splits_stdin(tmp_path):
    """The job's shell unpacks exactly the tar, then claude reads the prompt."""
    import shutil
    import subprocess

    if not shutil.which("tar") or not shutil.which("head"):
        pytest.skip("needs tar and head")
    snap = repos.build("o/r", github_archive({"postgres/compose.yaml": b"image: postgres:16\n"}))
    work, bin_dir = tmp_path / "work", tmp_path / "bin"
    work.mkdir()
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text('#!/bin/sh\necho "args: $*"; cat\n')
    fake.chmod(0o755)
    script = UNPACK.replace("/work", str(work))
    proc = subprocess.run(
        ["sh", "-c", script, "claude", "-p", "--verbose"],
        input=snap.tar + b"Is Postgres 18 OK?",
        capture_output=True,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "INPUT_BYTES": str(len(snap.tar))},
        check=True,
    )
    assert proc.stdout == b"args: -p --verbose\nIs Postgres 18 OK?"
    assert (work / "repo/postgres/compose.yaml").read_text() == "image: postgres:16\n"


def test_run_job_copies_the_repo_in(monkeypatch):
    spec = config.RepoInput("gizmo385/alpenglow", paths=("postgres",))
    snap = repos.Snapshot("gizmo385/alpenglow", SHA, b"TAR", 1)
    got = {}

    def fetch(s):
        got["spec"] = s
        return snap

    monkeypatch.setattr(repos, "fetch", fetch)
    d, _, r = make(repo=spec)
    files = []
    orig = r.run

    def run(*a, **kw):
        files.append(kw.get("files"))
        return orig(*a, **kw)

    r.run = run
    run_id = accept_and_handle(d, parse(event("task.created")))
    assert got["spec"] == spec and files == [b"TAR"]
    assert r.prompts[0].startswith("A copy of the GitHub repo gizmo385/alpenglow at commit e03d6ba189ca is in /work/repo (only postgres)")
    assert d.store.get(run_id).repo == "gizmo385/alpenglow@e03d6ba189ca"

    def broken(s):
        raise repos.RepoError("GitHub answered 503 for gizmo385/alpenglow")

    monkeypatch.setattr(repos, "fetch", broken)
    run_id = accept_and_handle(d, parse(event("task.created", task_id=43)))
    run = d.store.get(run_id)
    assert run.status == "failed" and "Couldn't copy the repo into the job: GitHub answered 503" in run.result
    assert len(r.prompts) == 1  # no job ran


# ── sessions ────────────────────────────────────────────────────────────────


def _state_tgz(files: dict[str, bytes]) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_split_session_output():
    import base64

    from dispatcher.jobs import split_session_output

    state = _state_tgz({"work/notes.txt": b"hi"})
    diff = "diff --git a/x b/x\n+new\n"
    out = "\n".join([
        '{"type":"system"}', '{"type":"result","result":"Done.","session_id":"abc"}',
        "@@dispatcher-end@@ 0", "@@dispatcher-changes@@", base64.encodebytes(diff.encode()).decode().strip(),
        "@@dispatcher-state@@", base64.encodebytes(state).decode().strip(), "@@dispatcher-done@@", "",
    ])
    head, changes, got, note = split_session_output(out)
    assert head.endswith('"session_id":"abc"}') and changes == diff and got == state and note == ""
    assert result_line(head).session_id == "abc"
    # Killed before the wrapper finished, or a workspace over the limit.
    assert split_session_output('{"result":"x"}')[2:] == (None, "the job stopped before saving its workspace")
    assert split_session_output(out.split("@@dispatcher-done@@")[0])[2] is None
    big = out.replace(base64.encodebytes(state).decode().strip(), "@@too-big@@ 99999999")
    assert "95 MB gzipped" in split_session_output(big)[3]
    # No repo: an empty diff section.
    nodiff = "@@dispatcher-end@@ 1\n@@dispatcher-changes@@\n@@dispatcher-state@@\n" + \
        base64.b64encode(state).decode() + "\n@@dispatcher-done@@\n"
    assert split_session_output(nodiff)[1:3] == (None, state)


def test_session_runs_use_the_wrapper_and_resume():
    from dispatcher.jobs import SESSION_SH, SessionIO

    calls = {}

    class C:
        def __init__(self):
            self.status = "exited"

        def wait(self, timeout):
            return {"StatusCode": 0}

        def logs(self, stdout=True, stderr=False, **kw):
            return b'{"result": "ok", "session_id": "s2"}\n' if stdout else b""

        def remove(self, force=False):
            pass

    class Containers:
        def create(self, command, **options):
            calls["command"], calls["options"] = command, options
            return C()

    class Client:
        containers = Containers()

    class Imgs:
        def job_image(self, *a):
            return "img"

    r = Runner("tok", images=Imgs(), client=Client())
    r.ensure_egress = lambda p: None
    r._start_with_stdin = lambda c, data: calls.setdefault("stdin", data)
    res = r.run(Profile(name="a"), "hello", run_id="r1", files=b"TAR", session=SessionIO("s1", b"STATE"))
    assert calls["options"]["entrypoint"] == ["sh", "-c", SESSION_SH, "claude"]
    env = calls["options"]["environment"]
    assert (env["INPUT_BYTES"], env["STATE_BYTES"]) == ("3", "5") and calls["stdin"] == b"TARSTATEhello"
    assert calls["command"][-2:] == ["--resume", "s1"]
    # No end marker came back (this fake skips the wrapper), so nothing to keep.
    assert res.text == "ok" and res.state is None and "before saving" in res.state_note


def test_session_config(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    for text, why in [("sessions: true\n", "triggers.manual"),
                      ("sessions: true\ntriggers: {manual: true, vikunja: {projects: [3]}}\n", "Vikunja"),
                      ("sessions: yes please\n", "sessions")]:
        (folder / "agent.yaml").write_text(text)
        with pytest.raises((ValueError, TypeError), match=why):
            config.load_agent(folder, {})
    (folder / "agent.yaml").write_text("sessions: true\ntriggers: {manual: true}\n")
    assert config.load_agent(folder, {})[0].sessions


def test_a_session_resumes_with_its_workspace(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions", keep_days=14)
    r.result = JobResult("Which file?", False, 1, 0.01, session_id="claude-1", state=b"WS1", changes="diff1")
    run, code, _ = d.accept_manual("test", "Fix the typo", "chris")
    assert code == 202 and run.session_id and run.request == "Fix the typo"
    asyncio.run(d.handle_manual(run, "Fix the typo"))
    first_io = r.sessions[-1]
    assert first_io.resume is None and first_io.state is None and "This is a conversation" in r.prompts[-1]
    assert d.sessions.load(run.session_id) == b"WS1" and d.store.get(run.id).changes == "diff1"
    sess = d.store.get_session(run.session_id)
    assert (sess.claude_session, sess.state_bytes) == ("claude-1", 3)

    # Busy: a reply can't start while the last message is being answered.
    d.store.start(run.id)
    d.store._execute("UPDATE runs SET status = 'running' WHERE id = %s", (run.id,))
    assert d.accept_manual("test", "README.md", "chris", run.session_id)[1] == 409
    d.store.finish(run.id, failed=False, result="Which file?")

    r.result = JobResult("Fixed.", False, 1, 0.01, session_id="claude-2", state=b"WS2", changes="diff2")
    reply, code, _ = d.accept_manual("test", "README.md", "chris", run.session_id)
    assert code == 202 and reply.session_id == run.session_id
    asyncio.run(d.handle_manual(reply, "README.md"))
    io = r.sessions[-1]
    assert (io.resume, io.state) == ("claude-1", b"WS1") and r.prompts[-1] == "chris replied:\n\nREADME.md"
    assert d.sessions.load(run.session_id) == b"WS2"
    assert [x.id for x in d.store.session_runs(run.session_id)] == [run.id, reply.id]

    # A run that couldn't save its workspace leaves the session as it was.
    r.result = JobResult("Partial.", False, 1, 0.01, session_id="claude-3", state_note="the job stopped while saving")
    again, _, _ = d.accept_manual("test", "more", "chris", run.session_id)
    asyncio.run(d.handle_manual(again, "more"))
    assert d.store.get_session(run.session_id).claude_session == "claude-2"
    assert "wasn't kept" in d.store.get(again.id).result

    # The saved workspace expired: the next reply starts over, saying so.
    (tmp_path / "sessions" / f"{run.session_id}.tgz").unlink()
    later, _, _ = d.accept_manual("test", "and now?", "chris", run.session_id)
    asyncio.run(d.handle_manual(later, "and now?"))
    assert r.sessions[-1].resume is None and "expired" in r.prompts[-1] and "and now?" in r.prompts[-1]
    # ...with what was said so far, so it isn't answering out of context.
    assert "Fix the typo" in r.prompts[-1] and "Which file?" in r.prompts[-1] and "couldn't be restored" in r.prompts[-1]

    # Wrong agent, unknown session, an agent without sessions.
    assert d.accept_manual("test", "x", "chris", "000000000000")[1] == 404
    d2, _, _ = make(manual=True)
    assert d2.accept_manual("test", "x", "chris", run.session_id)[1] == 422
    d3, _, _ = make(manual=True, sessions=True)
    assert d3.accept_manual("test", "x", "chris")[1] == 409  # no SESSIONS_PATH


def test_sessions_api(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "s")
    r.result = JobResult("Hi.", False, 1, 0.01, session_id="c1", state=b"WS", changes="d")
    auth = {"Authorization": "Bearer t0k"}
    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        rid = client.post("/runs", json={"agent": "test", "request": "Hello"}, headers=auth).json()["id"]
        for _ in range(100):
            one = client.get(f"/runs/{rid}", headers=auth).json()
            if one["status"] == "done":
                break
            time.sleep(0.02)
        sid = one["session_id"]
        assert one["changes"] == "d" and one["request"] == "Hello"
        body = client.get(f"/sessions/{sid}", headers=auth).json()
        assert body["session"]["profile"] == "test" and [x["result"] for x in body["runs"]] == ["Hi."]
        assert client.get("/sessions/nope", headers=auth).status_code == 404
        assert client.post("/runs", json={"agent": "test", "request": "x", "session": "../x"},
                           headers=auth).status_code == 422
        assert client.get("/agents", headers=auth).json()["agents"][0]["sessions"] is True
        listed = client.get("/runs", headers=auth).json()["runs"][0]
        assert listed["session_id"] == sid and "request" not in listed


def test_session_files(tmp_path):
    import os as _os

    from dispatcher.sessions import SessionFiles

    f = SessionFiles(tmp_path / "s", keep_days=1)
    f.save("0123456789ab", b"x")
    assert f.load("0123456789ab") == b"x" and f.load("ba9876543210") is None
    assert oct((tmp_path / "s" / "0123456789ab.tgz").stat().st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError):
        f.save("../etc", b"x")
    old = tmp_path / "s" / "0123456789ab.tgz"
    _os.utime(old, (0, 0))
    assert f.prune() == 1 and f.load("0123456789ab") is None


def test_agent_names_are_safe_for_containers_and_tokens(tmp_path):
    folder = tmp_path / "My.Agent"
    folder.mkdir()
    (folder / "agent.yaml").write_text("triggers: {manual: true}\n")
    (folder / "prompt.md").write_text("hi\n")
    with pytest.raises(ValueError, match="folder name"):
        config.load_agent(folder, {})


def test_a_first_run_that_saved_nothing_still_gives_replies_context(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("Want a sync script?", False, 1, 0.01, session_id="c1",
                         state_note="the job didn't save its workspace")
    run, _, _ = d.accept_manual("test", "Can we generate Kuma monitors?", "chris")
    asyncio.run(d.handle_manual(run, "Can we generate Kuma monitors?"))
    reply, _, _ = d.accept_manual("test", "Let's write a script", "chris", run.session_id)
    asyncio.run(d.handle_manual(reply, "Let's write a script"))
    assert r.sessions[-1].resume is None
    prompt = r.prompts[-1]
    assert "Can we generate Kuma monitors?" in prompt and "Want a sync script?" in prompt
    assert prompt.index("Want a sync script?") < prompt.index("Let's write a script")


def test_recap_keeps_the_newest_turns():
    runs = [Run(id=f"r{i}", profile="t", trigger="manual", task_id=None, title="", requested_by="chris",
                status="done", created_at=now(), request=f"q{i}", result="a" * 5000) for i in range(10)]
    recap = main.build_recap(runs, "r9")
    assert "q8" in recap and "q9" not in recap and "q0" not in recap and len(recap) < 26_000
    assert main.build_recap(runs[:1], "r0") == ""


# ── approving sites ─────────────────────────────────────────────────────────


def test_which_agents_can_have_sites_approved():
    assert Profile(name="a", sessions=True).approvals
    assert not Profile(name="a").approvals
    assert not Profile(name="a", sessions=True, max_concurrent=2).approvals
    ops = Profile(name="a", sessions=True,
                  brokers=config.Brokers(docker=config.DockerGrant(allow=("logs",), containers=("*",))))
    assert not ops.approvals
    # Behind a person's yes, a sensitive tool doesn't rule site approvals out.
    asked = Profile(name="a", sessions=True, brokers=config.Brokers(
        docker=config.DockerGrant(allow=("logs", "restart"), containers=("*",), approve=("logs", "restart"))))
    assert asked.approvals
    # Container writes read nothing private.
    writes = Profile(name="a", sessions=True, brokers=config.Brokers(
        docker=config.DockerGrant(allow=("containers", "restart"), containers=("*",), approve=("restart",))))
    assert writes.approvals and writes.brokers.free_sensitive == ()


def test_proxy_of_an_agent_with_approvals_reads_them_from_its_tmpfs():
    c = EgressContainers()
    egress_runner(c).ensure_egress(Profile(name="test", sessions=True))
    created = c.created[0]
    assert created["environment"]["APPROVED_FILE"] == "/approved/hosts"
    assert created["environment"]["DENIED_FILE"] == "/approved/denied"
    assert created["environment"]["HOLD_SECONDS"] == "60"
    assert "/approved" in created["tmpfs"]
    c2 = EgressContainers()
    egress_runner(c2).ensure_egress(Profile(name="test"))
    assert "APPROVED_FILE" not in c2.created[0]["environment"] and c2.created[0]["tmpfs"] is None


class ProxyWithLogs:
    def __init__(self, logs=b""):
        self._logs, self.execs, self.log_args = logs, [], None

    def logs(self, **kw):
        self.log_args = kw
        return self._logs

    def exec_run(self, cmd, environment=None, user=None):
        self.execs.append((cmd, environment, user))
        return 0, b""


def runner_with_proxy(proxy):
    containers = type("Cs", (), {"get": lambda self, name: proxy})()
    return Runner("tok", FakeImages(), client=type("C", (), {"containers": containers})())


def test_blocked_hosts_come_from_the_proxys_refusals():
    lines = [
        {"verdict": "deny", "host": "ghcr.io:443", "why": "not on the allowlist"},
        {"verdict": "deny", "host": "GHCR.io.:443", "why": "not on the allowlist"},
        {"verdict": "deny", "host": "pypi.org:443", "why": "not on the allowlist"},
        {"verdict": "deny", "host": "10.0.0.5:443", "why": "not on the allowlist"},
        {"verdict": "deny", "host": "github.com:443", "why": "resolves to a private address 10.0.0.1"},
        {"verdict": "allow", "host": "github.com:443", "why": "140.82.112.3"},
    ]
    proxy = ProxyWithLogs(("egress proxy on :3128\n" + "\n".join(json.dumps(x) for x in lines)).encode())
    r = runner_with_proxy(proxy)
    assert r.blocked_hosts(Profile(name="test", sessions=True), 1000.5, 1010.2) == {"ghcr.io": 2, "pypi.org": 1}
    assert proxy.log_args["since"] == 1000 and proxy.log_args["until"] == 1011


def test_set_approved_writes_only_host_names_into_the_proxy():
    proxy = ProxyWithLogs()
    r = runner_with_proxy(proxy)
    r.set_approved(Profile(name="test", sessions=True), ["ghcr.io", "evil.com; rm -rf /", "pypi.org"])
    cmd, env, user = proxy.execs[-1]
    assert env == {"HOSTS": "ghcr.io\npypi.org"} and user == "1000:1000" and "$HOSTS" in cmd[2]
    r.set_approved(Profile(name="test"), ["ghcr.io"])  # no approvals: nothing written
    assert len(proxy.execs) == 1


def test_approving_a_site_for_a_session(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("I need ghcr.io to check the image.", False, 1, 0.01, session_id="c1", state=b"WS",
                         blocked={"ghcr.io": 2})
    run, _, _ = d.accept_manual("test", "Check the image", "chris")
    asyncio.run(d.handle_manual(run, "Check the image"))
    assert d.store.get(run.id).blocked == {"ghcr.io": 2}
    assert "waits up to a minute" in r.prompts[-1] and r.sessions[-1].approved == ()

    assert asyncio.run(d.approve_site(run.session_id, "GHCR.io", "chris")) == (200, "ghcr.io allowed for this conversation")
    assert r.approved == []  # nothing running, so it applies from the next run
    assert asyncio.run(d.approve_site(run.session_id, "not a host!", "chris"))[0] == 422
    assert asyncio.run(d.approve_site("000000000000", "ghcr.io", "chris"))[0] == 404
    assert [s["host"] for s in d.store.session_sites(run.session_id)] == ["ghcr.io"]

    reply, _, _ = d.accept_manual("test", "try again", "chris", run.session_id)
    asyncio.run(d.handle_manual(reply, "try again"))
    assert r.sessions[-1].approved == ("ghcr.io",)

    # While a run is going, an approval reaches the proxy straight away.
    again, _, _ = d.accept_manual("test", "and pypi?", "chris", run.session_id)
    d.store.start(again.id)
    assert asyncio.run(d.approve_site(run.session_id, "pypi.org", "chris"))[0] == 200
    assert r.approved[-1] == ["ghcr.io", "pypi.org"]

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        body = client.get(f"/sessions/{run.session_id}", headers=auth).json()
        assert body["approvals"] is True and [s["host"] for s in body["sites"]] == ["ghcr.io", "pypi.org"]
        ok = client.post(f"/sessions/{run.session_id}/sites", json={"host": "docs.rs", "approved_by": "chris"},
                         headers=auth)
        assert ok.status_code == 200
        assert client.post(f"/sessions/{run.session_id}/sites", json={"host": "-x-"}, headers=auth).status_code == 422
        assert client.post(f"/sessions/{run.session_id}/sites", json={"host": "docs.rs"}).status_code == 401


def test_an_agent_without_approvals_refuses_them(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True, max_concurrent=2)
    d.sessions = SessionFiles(tmp_path / "sessions")
    run, _, _ = d.accept_manual("test", "hi", "chris")
    asyncio.run(d.handle_manual(run, "hi"))
    assert asyncio.run(d.approve_site(run.session_id, "ghcr.io", "chris"))[0] == 422
    assert "waits up to a minute" not in r.prompts[-1]


# ── pull requests from sessions ─────────────────────────────────────────────


class FakeGitHubApp:
    def __init__(self, fail=None, state="open"):
        self.calls, self.fail, self.state = [], fail, state

    def pull_state(self, repo, number):
        return self.state

    def pull_info(self, repo, number):
        if self.state is None:
            return None
        import datetime as dt

        at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat() if self.state != "open" else None
        return {"state": self.state, "at": at,
                "by": "gizmo385" if self.state == "merged" else None}

    def behind(self, repo, commit, ref=None):
        return {"behind": 3, "ref": ref or "main"}

    def open_or_update(self, repo, commit, branch, state, title, body, paths=(), existing=None, base_branch=None,
                       since=None):
        from dispatcher.github_app import GitHubError, PullRequest

        self.calls.append(dict(repo=repo, commit=commit, branch=branch, state=state, title=title, body=body,
                               existing=existing, base_branch=base_branch, since=since))
        if self.fail:
            raise GitHubError(self.fail)
        return PullRequest(existing or 9, f"https://github.com/{repo}/pull/{existing or 9}", branch, "c0ffee",
                           created=existing is None)


def test_opening_a_pull_request_from_a_session(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    snap = repos.Snapshot(repo="gizmo385/alpenglow", commit="e03d6ba189ca" + "0" * 28, tar=b"", files=0)
    monkeypatch.setattr(repos, "fetch", lambda spec: snap)
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="gizmo385/alpenglow"))
    d.sessions = SessionFiles(tmp_path / "sessions")
    run, _, _ = d.accept_manual("test", "Fix the healthcheck\nmore detail", "chris")
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[0] == 409  # not set up
    d.github = FakeGitHubApp()
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[0] == 409  # still queued

    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS1", changes="diff")
    asyncio.run(d.handle_manual(run, "Fix the healthcheck\nmore detail"))
    code, why, pr = asyncio.run(d.pull_request(run.session_id, "chris"))
    assert (code, why) == (200, "opened") and pr == {"number": 9, "url": "https://github.com/gizmo385/alpenglow/pull/9",
                                                    "created": True}
    call = d.github.calls[-1]
    assert call["repo"] == "gizmo385/alpenglow" and call["commit"] == "e03d6ba189ca" and call["state"] == b"WS1"
    assert call["branch"] == f"claude/test-{run.session_id}" and call["title"] == "Fix the healthcheck"
    assert "Opened by chris" in call["body"] and "- Fix the healthcheck" in call["body"] and call["existing"] is None
    sess = d.store.get_session(run.session_id)
    assert (sess.pr_number, sess.pr_url) == (9, "https://github.com/gizmo385/alpenglow/pull/9")

    # A title and description written in the dialog replace the defaults; the footer stays.
    d.store.set_pull_request(run.session_id, None, None)
    link = "https://dash.example/agents/runs/" + run.id
    asyncio.run(d.pull_request(run.session_id, "chris", "My title\nignored", "My **description**", link))
    call = d.github.calls[-1]
    assert call["title"] == "My title" and call["body"].startswith("My **description**\n")
    assert f"[conversation]({link})" in call["body"] and "Generated with [Claude Code]" in call["body"]
    assert "What was asked" not in call["body"]
    asyncio.run(d.pull_request(run.session_id, "chris", None, None, "javascript:alert(1)"))
    assert "javascript:" not in d.github.calls[-1]["body"]
    d.store.set_pull_request(run.session_id, 9, "https://github.com/gizmo385/alpenglow/pull/9")

    # The next click updates the same one.
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[1] == "updated"
    assert d.github.calls[-1]["existing"] == 9

    d.github = FakeGitHubApp(fail="the repo copy has no changes to open a pull request for")
    code, why, pr = asyncio.run(d.pull_request(run.session_id, "chris"))
    assert code == 422 and "no changes" in why and pr is None

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        d.github = FakeGitHubApp()
        ok = client.post(f"/sessions/{run.session_id}/pull-request", json={"requested_by": "chris"}, headers=auth)
        assert ok.status_code == 200 and ok.json()["number"] == 9
        assert client.get(f"/sessions/{run.session_id}", headers=auth).json()["pull_requests"] is True
        assert client.post(f"/sessions/{run.session_id}/pull-request", json={}).status_code == 401
        assert client.post("/sessions/000000000000/pull-request", json={}, headers=auth).status_code == 404


def test_after_a_pull_request_is_merged_the_next_one_starts_from_fresh(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    first = repos.Snapshot(repo="gizmo385/alpenglow", commit="a" * 40, tar=b"OLD", files=1)
    fresh = repos.Snapshot(repo="gizmo385/alpenglow", commit="b" * 40, tar=b"NEW", files=1)
    snaps = [first]
    monkeypatch.setattr(repos, "fetch", lambda spec: snaps[-1])
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="gizmo385/alpenglow"))
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    run, _, _ = d.accept_manual("test", "Bump immich", "chris")
    r.result = JobResult("Bumped.", False, 1, 0.01, session_id="c1", state=b"WS1", changes="diff1")
    asyncio.run(d.handle_manual(run, "Bump immich"))
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[1] == "opened"

    def reply(text, changes):
        r.result = JobResult("Ok.", False, 1, 0.01, session_id="c1", state=b"WS", changes=changes)
        nxt, code, _ = d.accept_manual("test", text, "chris", run.session_id)
        assert code == 202, code
        asyncio.run(d.handle_manual(nxt, text))
        return nxt

    # Still open: the next turn tags the repo copy as what the pull request
    # holds, and the copy isn't replaced.
    reply("and the healthcheck", "diff2")
    io = r.sessions[-1]
    assert io.mark_pull_request and not io.refresh_repo and r.files[-1] is None
    assert not d.store.get_session(run.session_id).pr_mark
    assert not r.sessions[-1].refresh_repo

    # Merged: the next turn gets a fresh snapshot to swap in, and is told so.
    d.github.state = "merged"
    snaps.append(fresh)
    after = reply("now the config change", "diff3")
    io = r.sessions[-1]
    assert io.refresh_repo and r.files[-1] == b"NEW" and "Pull request #9 was merged" in r.prompts[-1]
    assert d.store.get(after.id).repo == f"gizmo385/alpenglow@{'b' * 12}"
    sess = d.store.get_session(run.session_id)
    assert (sess.pr_number, sess.pr_url, sess.pr_round) == (None, None, 1)

    # The next pull request is a new one, on a new branch, from the fresh commit.
    d.github.state = "open"
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[1] == "opened"
    call = d.github.calls[-1]
    assert call["branch"] == f"claude/test-{run.session_id}-2" and call["commit"] == "b" * 12
    assert call["existing"] is None

    # A turn after that keeps the fresh copy (no refresh, same repo label).
    later = reply("one more", "diff4")
    assert not r.sessions[-1].refresh_repo and d.store.get(later.id).repo.endswith("b" * 12)

    # Closed without merging: the next pull request is new too, but the
    # repo copy stays (nothing went in).
    d.github.state = "closed"
    reply("never mind that", "diff5")
    assert not r.sessions[-1].refresh_repo and d.store.get_session(run.session_id).pr_round == 2


def test_the_session_wrapper_swaps_in_a_fresh_repo_and_carries_later_changes(tmp_path):
    """SESSION_SH itself, with /work and /tmp moved under tmp_path and a stub
    claude: a merged pull request's repo copy is replaced, and what was
    changed after the pull request is applied on top."""
    import io as iolib
    import subprocess
    import tarfile

    from dispatcher.jobs import SESSION_SH

    work, scratch, bin_ = tmp_path / "work", tmp_path / "tmp", tmp_path / "bin"
    for p in (work / "repo", scratch, bin_):
        p.mkdir(parents=True)
    (bin_ / "claude").write_text("#!/bin/sh\ncat > /dev/null\necho '{\"result\": \"ok\"}'\n")
    (bin_ / "claude").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "C",
           "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@x"}

    def git(*args):
        subprocess.run(["git", "-C", str(work / "repo"), *args], check=True, env=env, capture_output=True)

    # The repo copy: a snapshot, then the change that went in the pull
    # request (tagged dispatcher-pr), then a later change.
    (work / "repo" / "compose.yaml").write_text("image: v1\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    git("tag", "dispatcher-snapshot")
    (work / "repo" / "compose.yaml").write_text("image: v2\n")
    git("add", "-A")
    git("commit", "-qm", "pr")
    git("tag", "dispatcher-pr")
    (work / "repo" / "notes.md").write_text("later\n")

    # Main after the merge (with someone else's change too).
    buf = iolib.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in [("repo/compose.yaml", "image: v2\n"), ("repo/README.md", "hi\n")]:
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, iolib.BytesIO(data))
    snapshot = buf.getvalue()

    script = SESSION_SH.replace("/tmp/", f"{scratch}/").replace("/work", str(work))
    out = subprocess.run(["sh", "-c", script, "claude"], input=snapshot + b"hello", capture_output=True,
                         env={**env, "INPUT_BYTES": str(len(snapshot)), "STATE_BYTES": "0", "REFRESH_REPO": "merged"})
    repo = work / "repo"
    assert (repo / "README.md").read_text() == "hi\n"  # the fresh copy
    assert (repo / "compose.yaml").read_text() == "image: v2\n"
    assert (repo / "notes.md").read_text() == "later\n"  # carried over
    assert not (work / "unapplied.patch").exists() and not (work / ".fresh").exists()
    # The diff it reports is only what's new since the fresh copy.
    from dispatcher.jobs import split_session_output, split_unapplied

    stdout = out.stdout.decode()
    diff = split_session_output(stdout)[1]
    assert split_unapplied(stdout) is None  # never applied
    assert "notes.md" in diff and "compose.yaml" not in diff


def test_asking_for_a_newer_repo_copy(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    first = repos.Snapshot(repo="gizmo385/alpenglow", commit="a" * 40, tar=b"OLD", files=1)
    fresh = repos.Snapshot(repo="gizmo385/alpenglow", commit="b" * 40, tar=b"NEW", files=1)
    snaps = [first]
    monkeypatch.setattr(repos, "fetch", lambda spec: snaps[-1])
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="gizmo385/alpenglow"))
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    run, _, _ = d.accept_manual("test", "Bump immich", "chris")
    r.result = JobResult("Bumped.", False, 1, 0.01, session_id="c1", state=b"WS1", changes="diff1")
    asyncio.run(d.handle_manual(run, "Bump immich"))

    def reply(text):
        r.result = JobResult("Ok.", False, 1, 0.01, session_id="c1", state=b"WS", changes="diff")
        nxt, code, _ = d.accept_manual("test", text, "chris", run.session_id)
        assert code == 202, code
        asyncio.run(d.handle_manual(nxt, text))
        return nxt

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        got = client.get(f"/sessions/{run.session_id}", headers=auth).json()["repo"]
        assert got == {"copy": f"gizmo385/alpenglow@{'a' * 12}", "behind": 3, "ref": "main", "update_requested": False,
                       "changed": True, "source": "github", "edits": 0}
        assert client.post(f"/sessions/{run.session_id}/update-repo", json={}).status_code == 401
        assert client.post("/sessions/000000000000/update-repo", json={}, headers=auth).status_code == 404
        ok = client.post(f"/sessions/{run.session_id}/update-repo", json={"requested_by": "chris"}, headers=auth)
        assert ok.status_code == 200 and "next message" in ok.json()["detail"]
        assert client.get(f"/sessions/{run.session_id}", headers=auth).json()["repo"]["update_requested"]

    # The next turn swaps the copy in, keeping everything, and is told so.
    snaps.append(fresh)
    after = reply("carry on")
    io = r.sessions[-1]
    assert io.refresh_repo == "update" and r.files[-1] == b"NEW"
    assert "chris asked for a newer copy" in r.prompts[-1] and f"it was gizmo385/alpenglow@{'a' * 12}" in r.prompts[-1]
    assert d.store.get(after.id).repo == f"gizmo385/alpenglow@{'b' * 12}"
    sess = d.store.get_session(run.session_id)
    assert not sess.refresh_mark and sess.refresh_by is None
    event = d.store.session_events(run.session_id)[-1]
    assert (event.kind, event.commit, event.by, event.after_run) == ("repo-updated", "b" * 40, "chris", run.id)

    # Only once: the turn after keeps that copy, and is told how far behind it is.
    later = reply("one more")
    assert not r.sessions[-1].refresh_repo and d.store.get(later.id).repo.endswith("b" * 12)
    assert f"Your copy of the repo, gizmo385/alpenglow@{'b' * 12}, is 3 commits behind main" in r.prompts[-1]

    # A download that fails leaves the copy as it was, says so, and isn't retried.
    d.request_repo_update(run.session_id, "chris")

    def broken(spec):
        raise repos.RepoError("GitHub answered 502")

    monkeypatch.setattr(repos, "fetch", broken)
    failed = reply("again")
    assert not r.sessions[-1].refresh_repo and "couldn't be downloaded: GitHub answered 502" in r.prompts[-1]
    assert d.store.get(failed.id).repo.endswith("b" * 12) and not d.store.get_session(run.session_id).refresh_mark

    # An agent without a repo has nothing to update.
    d2, _, r2 = make(manual=True, sessions=True)
    d2.sessions = SessionFiles(tmp_path / "s2")
    plain, _, _ = d2.accept_manual("test", "hi", "chris")
    asyncio.run(d2.handle_manual(plain, "hi"))
    assert d2.request_repo_update(plain.session_id, "chris")[0] == 422


def test_auto_update_swaps_in_a_newer_copy_whenever_its_behind(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    snaps = [repos.Snapshot(repo="gizmo385/alpenglow", commit="a" * 40, tar=b"OLD", files=1)]
    monkeypatch.setattr(repos, "fetch", lambda spec: snaps[-1])
    d, _, r = make(manual=True, sessions=True, repo=config.RepoInput(repo="gizmo385/alpenglow", auto_update=True))
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    run, _, _ = d.accept_manual("test", "hi", "chris")
    r.result = JobResult("Hi.", False, 1, 0.01, session_id="c1", state=b"WS")
    asyncio.run(d.handle_manual(run, "hi"))
    snaps.append(repos.Snapshot(repo="gizmo385/alpenglow", commit="b" * 40, tar=b"NEW", files=1))
    nxt, _, _ = d.accept_manual("test", "more", "chris", run.session_id)
    asyncio.run(d.handle_manual(nxt, "more"))
    assert r.sessions[-1].refresh_repo == "update" and r.files[-1] == b"NEW"
    assert r.prompts[-1].startswith("(Your copy of the repo was behind GitHub, so /work/repo is now")
    assert d.store.session_events(run.session_id)[-1].by is None
    # Up to date: nothing to do.
    d.github.behind = lambda repo, commit, ref=None: {"behind": 0, "ref": "main"}
    d._behind_cache.clear()
    last, _, _ = d.accept_manual("test", "again", "chris", run.session_id)
    asyncio.run(d.handle_manual(last, "again"))
    assert not r.sessions[-1].refresh_repo and "behind" not in r.prompts[-1]


def test_auto_update_in_agent_yaml(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "agent.yaml").write_text("inputs: {repo: {name: gizmo385/alpenglow, auto_update: true}}\n")
    assert config.load_agent(folder, {})[0].repo.auto_update
    (folder / "agent.yaml").write_text("inputs: {repo: {name: gizmo385/alpenglow, auto_update: yes please}}\n")
    with pytest.raises(TypeError, match="auto_update"):
        config.load_agent(folder, {})


def test_a_copy_of_the_servers_checkout(monkeypatch):
    import httpx

    from dispatcher.github_app import blob_sha

    seen = []

    def dashboard(request: httpx.Request):
        seen.append((request.url.path, dict(request.url.params), request.headers.get("authorization")))
        if request.url.path.endswith("/snapshot"):
            body = github_archive({"versions.yaml": b"kuma: 2\n", "notes.md": b"local\n"}, commit="c" * 40)
            return httpx.Response(200, content=body, headers={"X-Head": "c" * 40, "X-Base": "b" * 40,
                                                              "X-State": "s1", "X-Edits": "1"})
        return httpx.Response(200, json={"head": "d" * 40, "state": "s2", "behind": 2, "changed": True, "edits": 0})

    client = httpx.Client(transport=httpx.MockTransport(dashboard))
    spec = config.RepoInput(repo="gizmo385/alpenglow", source="server")
    with pytest.raises(repos.RepoError, match="CHECKOUT_URL"):
        repos.fetch(spec, client)
    monkeypatch.setenv("CHECKOUT_URL", "http://alpenglow_dashboard:8080/")
    monkeypatch.setenv("RUNS_API_TOKEN", "t0k")
    snap = repos.fetch(spec, client)
    assert (snap.source, snap.commit, snap.base, snap.state, snap.edits) == ("server", "c" * 40, "b" * 40, "s1", 1)
    assert snap.manifest == {"versions.yaml": blob_sha(b"kuma: 2\n"), "notes.md": blob_sha(b"local\n")}
    assert seen[-1] == ("/internal/checkout/snapshot", {"repo": "gizmo385/alpenglow"}, "Bearer t0k")
    note = repos.prompt_note(snap, spec)
    assert "server's own checkout" in note and "GitHub has it up to bbbbbbbbbbbb" in note and "1 tracked file" in note
    st = repos.checkout_status("gizmo385/alpenglow", "c" * 40, "s1", client=httpx.Client(transport=httpx.MockTransport(dashboard)))
    assert st["behind"] == 2 and seen[-1][1] == {"repo": "gizmo385/alpenglow", "head": "c" * 40, "state": "s1"}


def test_source_server_in_agent_yaml(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "agent.yaml").write_text("inputs: {repo: {name: gizmo385/alpenglow, source: server}}\n")
    assert config.load_agent(folder, {})[0].repo.source == "server"
    for bad, why in (("source: gitlab", "github or server"), ("source: server, ref: dev", "leave ref out")):
        (folder / "agent.yaml").write_text(f"inputs: {{repo: {{name: gizmo385/alpenglow, {bad}}}}}\n")
        with pytest.raises(ValueError, match=why):
            config.load_agent(folder, {})


def test_a_conversation_on_the_servers_checkout(tmp_path, monkeypatch):
    from dispatcher.sessions import SessionFiles

    server = repos.Snapshot(repo="gizmo385/alpenglow", commit="c" * 40, tar=b"SERVER", files=2, source="server",
                            base="b" * 40, state="s1", edits=1, manifest={"versions.yaml": "v1", "notes.md": "n1"})
    monkeypatch.setattr(repos, "fetch", lambda spec: server)
    monkeypatch.setattr(repos, "fetch_github",
                        lambda spec: repos.Snapshot(repo="gizmo385/alpenglow", commit="e" * 40, tar=b"GH", files=1))
    answers = {"behind": 0, "changed": True, "edits": 2}
    monkeypatch.setattr(repos, "checkout_status", lambda repo, head, state: {**answers, "head": head})
    d, _, r = make(manual=True, sessions=True,
                   repo=config.RepoInput(repo="gizmo385/alpenglow", source="server"))
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    run, _, _ = d.accept_manual("test", "Bump immich", "chris")
    r.result = JobResult("Bumped.", False, 1, 0.01, session_id="c1", state=b"WS1", changes="diff1")
    asyncio.run(d.handle_manual(run, "Bump immich"))
    sess = d.store.get_session(run.session_id)
    assert sess.repo_source == {"source": "server", "head": "c" * 40, "base": "b" * 40, "state": "s1", "edits": 1}
    assert d.sessions.load_manifest(run.session_id) == server.manifest

    # Its pull request starts from the commit GitHub has, and carries only
    # what changed since the copy.
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[1] == "opened"
    call = d.github.calls[-1]
    assert call["commit"] == "b" * 40 and call["since"] == server.manifest

    # New uncommitted edits on the server: the next turn is told.
    nxt, _, _ = d.accept_manual("test", "more", "chris", run.session_id)
    asyncio.run(d.handle_manual(nxt, "more"))
    assert "is behind the server's checkout, which has new uncommitted edits" in r.prompts[-1]
    status = asyncio.run(d.repo_status(d.store.get_session(run.session_id), d.store.session_runs(run.session_id)))
    assert status["source"] == "server" and status["changed"] and status["ref"] is None

    # A merged pull request's new copy comes from GitHub, which has it.
    d.github.state = "merged"
    merged, _, _ = d.accept_manual("test", "after", "chris", run.session_id)
    asyncio.run(d.handle_manual(merged, "after"))
    assert r.files[-1] == b"GH" and d.store.get_session(run.session_id).repo_source["source"] == "github"
    assert d.sessions.load_manifest(run.session_id) is None


def _session_wrapper(tmp_path):
    """SESSION_SH with /work and /tmp moved under tmp_path, a stub claude,
    and a repo copy as the first run leaves it (tagged dispatcher-snapshot)."""
    import subprocess

    from dispatcher.jobs import SESSION_SH

    work, scratch, bin_ = tmp_path / "work", tmp_path / "tmp", tmp_path / "bin"
    for p in (work / "repo", scratch, bin_):
        p.mkdir(parents=True)
    (bin_ / "claude").write_text("#!/bin/sh\ncat > /dev/null\necho '{\"result\": \"ok\"}'\n")
    (bin_ / "claude").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "C",
           "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@x"}

    def git(*args):
        return subprocess.run(["git", "-C", str(work / "repo"), *args], check=True, env=env,
                              capture_output=True).stdout.decode()

    def run(snapshot: bytes, mode: str):
        script = SESSION_SH.replace("/tmp/", f"{scratch}/").replace("/work", str(work))
        return subprocess.run(["sh", "-c", script, "claude"], input=snapshot + b"hello", capture_output=True,
                              env={**env, "INPUT_BYTES": str(len(snapshot)), "STATE_BYTES": "0", "REFRESH_REPO": mode})

    return work, git, run


def _tar(files: dict[str, str]) -> bytes:
    import io as iolib
    import tarfile

    buf = iolib.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"repo/{name}")
            info.size = len(data)
            tar.addfile(info, iolib.BytesIO(data))
    return buf.getvalue()


def test_the_session_wrapper_merges_changes_onto_a_newer_copy(tmp_path):
    from dispatcher.jobs import split_session_output

    work, git, run = _session_wrapper(tmp_path)
    repo = work / "repo"
    (repo / "compose.yaml").write_text("image: v1\nrestart: always\nports: 80\n")
    (repo / "old.md").write_text("old\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    git("tag", "dispatcher-snapshot")
    git("tag", "dispatcher-applied")
    # The conversation's changes: one line of compose.yaml, a new file, and a
    # fix someone has since pushed to GitHub as well.
    (repo / "compose.yaml").write_text("image: v2\nrestart: always\nports: 80\n")
    (repo / "notes.md").write_text("mine\n")
    (repo / "fix.md").write_text("fixed\n")

    # GitHub now: another line of compose.yaml changed, old.md gone, a new
    # README, and the same fix.
    out = run(_tar({"compose.yaml": "image: v1\nrestart: always\nports: 8080\n", "README.md": "hi\n", "fix.md": "fixed\n"}), "update")
    assert out.returncode == 0, out.stderr
    assert (repo / "compose.yaml").read_text() == "image: v2\nrestart: always\nports: 8080\n"  # both
    assert (repo / "README.md").read_text() == "hi\n" and not (repo / "old.md").exists()
    assert (repo / "notes.md").read_text() == "mine\n" and (repo / "fix.md").read_text() == "fixed\n"
    assert not (work / "unapplied.patch").exists() and not (work / ".fresh").exists()
    # The diff is now against the newer copy: only what GitHub doesn't have.
    diff = split_session_output(out.stdout.decode())[1]
    assert "notes.md" in diff and "image: v2" in diff and "fix.md" not in diff and "README" not in diff
    # The apply tag went with the old copy.
    assert "dispatcher-applied" not in git("tag")


def test_the_session_wrapper_leaves_a_patch_when_changes_clash(tmp_path):
    work, git, run = _session_wrapper(tmp_path)
    repo = work / "repo"
    (repo / "compose.yaml").write_text("image: v1\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    git("tag", "dispatcher-snapshot")
    (repo / "compose.yaml").write_text("image: mine\n")

    out = run(_tar({"compose.yaml": "image: theirs\n"}), "update")
    assert out.returncode == 0, out.stderr
    assert (repo / "compose.yaml").read_text() == "image: theirs\n"  # the plain new copy
    patch = (work / "unapplied.patch").read_text()
    assert "-image: v1" in patch and "+image: mine" in patch


def test_no_pull_requests_for_an_agent_without_a_repo(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions, d.github = SessionFiles(tmp_path / "sessions"), FakeGitHubApp()
    run, _, _ = d.accept_manual("test", "hi", "chris")
    asyncio.run(d.handle_manual(run, "hi"))
    assert asyncio.run(d.pull_request(run.session_id, "chris"))[0] == 422




def test_picking_a_model_for_a_run_and_a_conversation(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True, model="sonnet", models=("opus", "haiku"))
    d.sessions = SessionFiles(tmp_path / "sessions")
    assert d.accept_manual("test", "hi", "chris", model="gpt-9")[1] == 422
    run, code, _ = d.accept_manual("test", "hi", "chris", model="opus")
    assert code == 202 and run.model == "opus"
    r.result = JobResult("Hi.", False, 1, 0.01, session_id="c1", state=b"WS")
    asyncio.run(d.handle_manual(run, "hi"))
    assert r.profiles[-1].model == "opus"
    # A reply without a model keeps the conversation's; with one, it changes it.
    reply, _, _ = d.accept_manual("test", "more", "chris", run.session_id)
    assert reply.model == "opus"
    asyncio.run(d.handle_manual(reply, "more"))
    switched, _, _ = d.accept_manual("test", "quick one", "chris", run.session_id, model="haiku")
    asyncio.run(d.handle_manual(switched, "quick one"))
    assert r.profiles[-1].model == "haiku" and d.store.get_session(run.session_id).model == "haiku"
    # The agent's own default is always allowed, and no model means it.
    plain, _, _ = d.accept_manual("test", "fresh", "chris", model="sonnet")
    assert plain.model == "sonnet"
    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        agents = client.get("/agents", headers=auth).json()["agents"]
        assert agents[0]["model"] == "sonnet" and agents[0]["models"] == ["opus", "haiku"]
        bad = client.post("/runs", json={"agent": "test", "request": "x", "model": "gpt-9"}, headers=auth)
        assert bad.status_code == 422 and "opus, haiku" in bad.json()["detail"]


def test_models_in_agent_yaml(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "agent.yaml").write_text("model: sonnet\nmodels: [opus, claude-haiku-5-5]\n")
    assert config.load_agent(folder, {})[0].models == ("opus", "claude-haiku-5-5")
    (folder / "agent.yaml").write_text("models: ['opus; rm -rf /']\n")
    with pytest.raises(ValueError, match="isn't a model name"):
        config.load_agent(folder, {})


# ── held sites ──────────────────────────────────────────────────────────────


def test_site_holds_follow_the_proxy_and_the_answers():
    from dispatcher.holds import SiteHolds

    seen = []
    h = SiteHolds(on_change=seen.append)
    h.seen("hold", "pypi.org", "waiting for approval", "t0", "t60")
    h.seen("hold", "pypi.org", "waiting for approval", "t1", "t61")  # a second request for it: no change
    h.seen("hold", "evil.example", "waiting for approval", "t2", "t62")
    h.seen("hold", "slow.example", "waiting for approval", "t3", "t63")
    assert len(seen) == 3 and [s["state"] for s in seen[-1]] == ["waiting"] * 3
    assert seen[-1][0] == {"kind": "site", "subject": "pypi.org", "host": "pypi.org", "state": "waiting",
                           "since": "t0", "until": "t60", "by": None}
    h.answer("pypi.org", "allowed", "chris")
    h.seen("allow", "pypi.org", "151.101.0.223, approved for this conversation")  # the proxy agrees: no change
    h.answer("evil.example", "blocked", "chris")
    h.seen("deny", "slow.example", "no answer in time")
    h.answer("nowhere.example", "allowed", "chris")  # never held: nothing to change
    states = {s["host"]: (s["state"], s["by"]) for s in h.snapshot()}
    assert states == {"pypi.org": ("allowed", "chris"), "evil.example": ("blocked", "chris"),
                      "slow.example": ("refused", None)}
    h.seen("hold", "late.example", "waiting for approval", "t9", "t69")
    h.finish()
    assert h.snapshot()[-1]["state"] == "refused"


def test_the_runner_reads_held_sites_from_the_proxy_log():
    import threading

    from dispatcher.holds import SiteHolds

    lines = [
        ("2026-12-05T19:00:00.100000000Z", {"verdict": "allow", "host": "model api", "why": "POST /v1/messages"}),
        ("2026-12-05T19:00:01.000000000Z", {"verdict": "hold", "host": "pypi.org:443", "why": "waiting for approval",
                                             "until": "2026-12-05T19:01:01.000Z", "time": "2026-12-05T19:00:01.000Z"}),
        ("2026-12-05T19:00:02.000000000Z", {"verdict": "hold", "host": "bad name!:443", "why": "waiting for approval"}),
        ("2026-12-05T19:00:09.000000000Z", {"verdict": "allow", "host": "pypi.org:443",
                                             "why": "151.101.0.223, approved for this conversation"}),
    ]
    raw = "\n".join(f"{t} {json.dumps(e)}" for t, e in lines).encode()
    proxy = ProxyWithLogs(raw)
    r = runner_with_proxy(proxy)
    h = SiteHolds()
    stop = threading.Event()
    stop.set()  # one read, then stop
    r._follow_proxy(Profile(name="test", sessions=True), 1000.0, h, stop, every=0)
    assert h.snapshot() == [{"kind": "site", "subject": "pypi.org", "host": "pypi.org", "state": "allowed",
                             "since": "2026-12-05T19:00:01.000Z",
                             "until": "2026-12-05T19:01:01.000Z", "by": None}]
    assert proxy.log_args["timestamps"] is True


def test_blocked_hosts_count_every_kind_of_refusal():
    lines = [
        {"verdict": "deny", "host": "pypi.org:443", "why": "no answer in time"},
        {"verdict": "deny", "host": "pypi.org:443", "why": "no answer earlier in this run"},
        {"verdict": "deny", "host": "evil.example:443", "why": "kept blocked by a person"},
        {"verdict": "hold", "host": "pypi.org:443", "why": "waiting for approval"},
    ]
    r = runner_with_proxy(ProxyWithLogs("\n".join(json.dumps(x) for x in lines).encode()))
    assert r.blocked_hosts(Profile(name="test", sessions=True), 0, 1) == {"pypi.org": 2, "evil.example": 1}


def test_held_sites_are_answered_during_a_run_and_a_late_allow_continues(tmp_path):
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("I need pypi.org.", False, 1, 0.01, session_id="c1", state=b"WS", blocked={"pypi.org": 1})
    run, _, _ = d.accept_manual("test", "Install it", "chris")
    asyncio.run(d.handle_manual(run, "Install it"))
    holds = r.holds[-1]
    assert holds is not None and run.session_id not in d.live_holds  # dropped once the run ended

    # A run going, with two held sites: the answers reach the proxy and the prompt at once.
    going, _, _ = d.accept_manual("test", "go on", "chris", run.session_id)
    d.store.start(going.id)
    from dispatcher.holds import SiteHolds

    live = SiteHolds(on_change=lambda sites: d.store.set_holds(going.id, sites))
    d.live_holds[run.session_id] = live
    live.seen("hold", "pypi.org", "waiting for approval", "t0", "t60")
    live.seen("hold", "evil.example", "waiting for approval", "t0", "t60")
    assert asyncio.run(d.approve_site(run.session_id, "pypi.org", "chris"))[0] == 200
    assert asyncio.run(d.block_site(run.session_id, "Evil.Example", "chris")) == (
        200, "evil.example kept blocked for this conversation")
    assert r.approved[-1] == ["pypi.org"] and r.denied[-1] == ["evil.example"]
    assert {s["host"]: s["state"] for s in d.store.get(going.id).holds} == {"pypi.org": "allowed",
                                                                         "evil.example": "blocked"}
    assert asyncio.run(d.block_site(run.session_id, "x", "chris"))[0] == 422

    # Blocking undoes an approval and the other way round; the next run starts with both lists.
    assert asyncio.run(d.block_site(run.session_id, "pypi.org", "chris"))[0] == 200
    assert asyncio.run(d.approve_site(run.session_id, "evil.example", "chris"))[0] == 200
    assert [s["host"] for s in d.store.session_sites(run.session_id)] == ["evil.example"]
    assert [s["host"] for s in d.store.session_blocked_sites(run.session_id)] == ["pypi.org"]
    d.store.finish(going.id, failed=False, result="ok")
    d.live_holds.clear()

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        body = client.get(f"/sessions/{run.session_id}", headers=auth).json()
        assert [s["host"] for s in body["blocked_sites"]] == ["pypi.org"]
        assert client.get(f"/runs/{going.id}", headers=auth).json()["holds"][0]["host"] == "pypi.org"
        blocked = client.post(f"/sessions/{run.session_id}/sites/block", json={"host": "docs.rs", "blocked_by": "c"},
                              headers=auth)
        assert blocked.status_code == 200
        # Allowed after the run ended, with continue: the conversation goes on by itself.
        ok = client.post(f"/sessions/{run.session_id}/sites",
                         json={"host": "pypi.org", "approved_by": "chris", "continue": True}, headers=auth).json()
        assert ok["run"]
        cont = d.store.get(ok["run"])
        assert cont.session_id == run.session_id and cont.request == "pypi.org is allowed now. Carry on from where you stopped."
        # Without continue, nothing starts.
        assert client.post(f"/sessions/{run.session_id}/sites", json={"host": "docs.rs"},
                           headers=auth).json()["run"] is None
    assert r.sessions[-1].approved[-1] == "pypi.org" and "pypi.org" not in r.sessions[-1].denied


def test_permissions_answer_any_kind_the_same_way(tmp_path):
    """/permissions does for kind site what the sites endpoints do, and lists
    a conversation's answers in the one shape every kind shares."""
    from dispatcher.sessions import SessionFiles

    d, _, r = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions")
    r.result = JobResult("I need pypi.org.", False, 1, 0.01, session_id="c1", state=b"WS", blocked={"pypi.org": 1})
    run, _, _ = d.accept_manual("test", "Install it", "chris")
    asyncio.run(d.handle_manual(run, "Install it"))

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        url = f"/sessions/{run.session_id}/permissions"

        def post(**body):
            return client.post(url, json=body, headers=auth)

        blocked = post(kind="site", subject="Evil.Example.", answer="block", by="chris")
        assert blocked.json() == {"ok": True, "detail": "evil.example kept blocked for this conversation", "run": None}
        # A block never continues the conversation, whatever it's sent.
        assert post(kind="site", subject="docs.rs", answer="block", **{"continue": True}).json()["run"] is None
        ok = post(kind="site", subject="pypi.org", answer="allow", by="chris", **{"continue": True}).json()
        assert d.store.get(ok["run"]).request == "pypi.org is allowed now. Carry on from where you stopped."

        # The old lists and the shared one agree.
        body = client.get(f"/sessions/{run.session_id}", headers=auth).json()
        assert [s["host"] for s in body["sites"]] == ["pypi.org"]
        assert sorted(s["host"] for s in body["blocked_sites"]) == ["docs.rs", "evil.example"]
        listed = {(p["kind"], p["subject"]): p for p in body["permissions"]}
        assert {k: p["state"] for k, p in listed.items()} == {
            ("site", "evil.example"): "blocked", ("site", "docs.rs"): "blocked", ("site", "pypi.org"): "allowed"}
        assert listed[("site", "pypi.org")]["by"] == "chris" and listed[("site", "pypi.org")]["since"]
        assert set(listed[("site", "pypi.org")]) == {"kind", "subject", "state", "since", "until", "by"}

        # What it refuses: no token, an unknown kind or answer, a bad subject, a bad body.
        assert client.post(url, json={"kind": "site", "subject": "a.b", "answer": "allow"}).status_code == 401
        unknown = post(kind="door", subject="x", answer="allow")
        assert unknown.status_code == 422 and "known: action, link, site" in unknown.json()["detail"]
        assert post(kind="site", subject="a.b", answer="maybe").status_code == 422
        assert post(kind="site", subject="-x-", answer="allow").status_code == 422
        assert post(kind="site", subject="a.b").status_code == 422
        assert client.post("/sessions/nope/permissions", json={}, headers=auth).status_code == 404


def test_a_permission_kind_is_registered_once_and_states_are_checked():
    from dispatcher.permissions import Kind, Permissions, request

    async def answer(session_id, subject, allow, by):
        return 200, f"{subject} {'allowed' if allow else 'blocked'}"

    perms = Permissions()
    kind = Kind(name="door", normalize=str.strip, answer=answer, answered=lambda s: [request("door", "front", "allowed")])
    perms.register(kind)
    with pytest.raises(ValueError):
        perms.register(kind)
    assert asyncio.run(perms.answer("s", "door", " front ", "allow", None)) == (200, "front allowed", kind, "front")
    assert asyncio.run(perms.answer("s", "door", "front", "open", None))[0] == 422
    assert asyncio.run(perms.answered("s")) == [{"kind": "door", "subject": "front", "state": "allowed", "since": None,
                                    "until": None, "by": None}]
    with pytest.raises(ValueError):
        request("door", "front", "ajar")


# ── applying a session's diff to the server's checkout ──────────────────────

PATCH1 = "diff --git a/caddy/x b/caddy/x\n--- a/caddy/x\n+++ b/caddy/x\n@@ -1 +1 @@\n-a\n+b\n"


def test_the_pending_patch_for_apply_to_server(tmp_path, monkeypatch):
    import hashlib

    from dispatcher.sessions import SessionFiles

    snap = repos.Snapshot(repo="gizmo385/alpenglow", commit="a" * 40, tar=b"", files=0)
    monkeypatch.setattr(repos, "fetch", lambda spec: snap)
    repo = config.RepoInput(repo="gizmo385/alpenglow")
    d, _, r = make(manual=True, sessions=True, repo=repo)
    d.sessions = SessionFiles(tmp_path / "sessions")
    run, _, _ = d.accept_manual("test", "Fix the healthcheck", "chris")
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS1", changes=PATCH1)
    asyncio.run(d.handle_manual(run, "Fix the healthcheck"))
    # Not for an agent without direct_apply.
    assert d.pending_patch(run.session_id)[0] == 422
    assert "direct_apply" not in r.prompts[-1] and "apply your diff" not in r.prompts[-1]

    d.cfg = Config(profiles={"test": dataclasses.replace(d.cfg.profiles["test"], direct_apply=True)})
    code, _, got = d.pending_patch(run.session_id)
    sha = hashlib.sha256(PATCH1.encode()).hexdigest()
    assert code == 200 and got["patch"] == PATCH1 and got["sha256"] == sha and not got["since_applied"]
    assert got["base"] == f"gizmo385/alpenglow@{'a' * 12}" and got["title"] == "Fix the healthcheck"

    # Recording needs the same diff, and then it can't be applied again.
    assert d.record_applied(run.session_id, "0" * 64, "abc1234", "chris")[0] == 409
    assert d.record_applied(run.session_id, sha, "not a commit!", "chris")[0] == 422
    assert d.record_applied(run.session_id, sha, "abc1234def", "chris") == (200, "recorded")
    code, why, _ = d.pending_patch(run.session_id)
    assert code == 409 and "already applied" in why and "abc1234def" in why

    # The next turn tags the copy and is told; its unapplied diff is what's pending now.
    r.result = JobResult("More.", False, 1, 0.01, session_id="c1", state=b"WS2", changes=PATCH1 + "x",
                         unapplied="diff --git a/y b/y\n")
    nxt, _, _ = d.accept_manual("test", "and the other one", "chris", run.session_id)
    asyncio.run(d.handle_manual(nxt, "and the other one"))
    assert r.sessions[-1].mark_applied and "applied to the server's own checkout" in r.prompts[-1]
    assert "abc1234def" in r.prompts[-1] and not d.store.get_session(run.session_id).apply_mark
    code, _, got = d.pending_patch(run.session_id)
    assert code == 200 and got["patch"] == "diff --git a/y b/y\n" and got["since_applied"]

    # Nothing new since the apply.
    r.result = JobResult("Talked.", False, 1, 0.01, session_id="c1", state=b"WS3", changes=PATCH1, unapplied="")
    talk, _, _ = d.accept_manual("test", "thanks", "chris", run.session_id)
    asyncio.run(d.handle_manual(talk, "thanks"))
    assert not r.sessions[-1].mark_applied
    code, why, _ = d.pending_patch(run.session_id)
    assert code == 409 and "nothing new" in why

    with TestClient(create_app(d, SECRET, runs_token="t0k")) as client:
        auth = {"Authorization": "Bearer t0k"}
        assert client.get(f"/sessions/{run.session_id}", headers=auth).json()["direct_apply"] is True
        assert client.get(f"/sessions/{run.session_id}/patch", headers=auth).status_code == 409
        assert client.get(f"/sessions/{run.session_id}/patch").status_code == 401
        assert client.post(f"/sessions/{run.session_id}/applied", json={}, headers=auth).status_code == 422


@pytest.mark.parametrize("patch,why", [
    ("diff --git a/x b/x\nBinary files a/x and b/x differ\n", "binary"),
    ("diff --git a/x b/x\n+caf�\n", "UTF-8"),
    ("x" * 1_000_000, "too big"),
])
def test_patches_that_cant_be_applied_as_shown(tmp_path, monkeypatch, patch, why):
    from dispatcher.sessions import SessionFiles

    snap = repos.Snapshot(repo="gizmo385/alpenglow", commit="a" * 40, tar=b"", files=0)
    monkeypatch.setattr(repos, "fetch", lambda spec: snap)
    d, _, r = make(manual=True, sessions=True, direct_apply=True, repo=config.RepoInput(repo="gizmo385/alpenglow"))
    d.sessions = SessionFiles(tmp_path / "sessions")
    run, _, _ = d.accept_manual("test", "x", "chris")
    r.result = JobResult("Done.", False, 1, 0.01, session_id="c1", state=b"WS1", changes=patch)
    asyncio.run(d.handle_manual(run, "x"))
    code, got, _ = d.pending_patch(run.session_id)
    assert code == 422 and why in got
    assert "apply your diff straight to the server" in r.prompts[0]


def test_direct_apply_needs_a_session_agent_with_a_repo(tmp_path):
    folder = tmp_path / "agents" / "fixer"
    folder.mkdir(parents=True)
    (folder / "agent.yaml").write_text("triggers: {manual: true}\nsessions: true\ndirect_apply: true\n")
    with pytest.raises(config.ConfigError, match="direct_apply"):
        config.load(tmp_path / "agents")
    (folder / "agent.yaml").write_text(
        "triggers: {manual: true}\nsessions: true\ndirect_apply: true\ninputs: {repo: {name: gizmo385/alpenglow}}\n")
    assert config.load(tmp_path / "agents").profiles["fixer"].direct_apply


def test_split_unapplied():
    import base64

    from dispatcher.jobs import split_session_output, split_unapplied

    diff = base64.b64encode(b"diff two").decode()
    state = base64.b64encode(b"WS").decode()
    base = f"{{\"result\":\"x\"}}\n@@dispatcher-end@@ 0\n@@dispatcher-changes@@\n{base64.b64encode(b'diff one').decode()}\n"
    tail = f"@@dispatcher-state@@\n{state}\n@@dispatcher-done@@\n"
    applied = base + f"@@dispatcher-unapplied@@\napplied\n{diff}\n" + tail
    assert split_unapplied(applied) == "diff two"
    assert split_session_output(applied)[1:3] == ("diff one", b"WS")
    assert split_unapplied(base + "@@dispatcher-unapplied@@\napplied\n" + tail) == ""
    assert split_unapplied(base + "@@dispatcher-unapplied@@\n" + tail) is None
    assert split_unapplied(base + tail) is None


def test_the_session_wrapper_tags_what_was_applied(tmp_path):
    """SESSION_SH with MARK_APPLIED: the repo copy is tagged as applied, and
    the run reports the change since then as well as the whole diff."""
    import subprocess

    from dispatcher.jobs import SESSION_SH, split_session_output, split_unapplied

    work, scratch, bin_ = tmp_path / "work", tmp_path / "tmp", tmp_path / "bin"
    for p in (work / "repo", scratch, bin_):
        p.mkdir(parents=True)
    # A stub claude that changes one more file, as a turn would.
    (bin_ / "claude").write_text(f"#!/bin/sh\ncat > /dev/null\necho new > {work}/repo/later.md\n"
                                 "echo '{\"result\": \"ok\"}'\n")
    (bin_ / "claude").chmod(0o755)
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(tmp_path), "GIT_AUTHOR_NAME": "C",
           "GIT_AUTHOR_EMAIL": "c@x", "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": "c@x"}

    def git(*args):
        subprocess.run(["git", "-C", str(work / "repo"), *args], check=True, env=env, capture_output=True)

    (work / "repo" / "compose.yaml").write_text("image: v1\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "snapshot")
    git("tag", "dispatcher-snapshot")
    (work / "repo" / "compose.yaml").write_text("image: v2\n")  # what was applied

    script = SESSION_SH.replace("/tmp/", f"{scratch}/").replace("/work", str(work))
    out = subprocess.run(["sh", "-c", script, "claude"], input=b"hello", capture_output=True,
                         check=True, env={**env, "INPUT_BYTES": "0", "STATE_BYTES": "0", "MARK_APPLIED": "1"})
    stdout = out.stdout.decode()
    whole = split_session_output(stdout)[1]
    assert "compose.yaml" in whole and "later.md" in whole
    since = split_unapplied(stdout)
    assert "later.md" in since and "compose.yaml" not in since

    # The next run, without the mark, still reports both.
    out = subprocess.run(["sh", "-c", script, "claude"], input=b"hello", capture_output=True,
                         check=True, env={**env, "INPUT_BYTES": "0", "STATE_BYTES": "0"})
    assert "later.md" in split_unapplied(out.stdout.decode())


def test_sessions_keep_their_provider_across_reload(tmp_path):
    from dispatcher.gateway import Gateway
    from dispatcher.sessions import SessionFiles

    d, _, runner = make(manual=True, sessions=True)
    d.sessions = SessionFiles(tmp_path / "sessions", keep_days=14)
    runner.gateway = Gateway("https://example.org", "virtual")
    original = d.cfg
    direct, _, _ = d.accept_manual("test", "direct", "user")
    assert d.store.get_session(direct.session_id).provider == "anthropic"
    changed = dataclasses.replace(original.profiles["test"], provider="litellm",
                                  model="chatgpt/gpt", background_model="qwen3:4b")
    d.reload(Config({"test": changed}))
    assert d.accept_manual("test", "continue", "user", direct.session_id)[1] == 409
    other, _, _ = d.accept_manual("test", "gateway", "user")
    assert d.store.get_session(other.session_id).provider == "litellm"
    d.reload(original)
    assert d.accept_manual("test", "continue", "user", other.session_id)[1] == 409
