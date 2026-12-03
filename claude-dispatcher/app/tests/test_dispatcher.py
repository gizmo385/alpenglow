from __future__ import annotations

import asyncio
import dataclasses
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
    no_result,
    parse_output,
    resource_attributes,
)
from dispatcher import repos
from dispatcher.cards import build_prompt, find_verdict, reply_text, verdict_color
from dispatcher.images import Images, context_tar, tree_hash
from dispatcher.main import Dispatcher, StepRecorder, create_app
from dispatcher.steps import Step, steps_from_event, steps_from_line, tool_summary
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
    assert set(cfg.profiles) == {"security", "upgrade", "ops"}
    assert cfg.projects == {2: "upgrade", 5: "security"}
    users = ("chris@acbc.house", "adam@acbc.house")
    tools = ("WebSearch", "WebFetch", "Read", "Grep", "Glob")
    for p in (cfg.profiles["security"], cfg.profiles["upgrade"]):
        assert (p.allowed_tools, p.allowed_users, p.max_turns, p.timeout_minutes) == (tools, users, 30, 20)
        assert (p.memory, p.cpus, p.runtime, p.model, p.image_dir) == ("2g", 1.0, None, None, None)
        assert (p.working_bucket, p.replied_bucket) == ("Assessing", "Done")
        assert p.instructions.startswith("The card ") and "Verdict:" in p.instructions
        assert p.manual
        assert p.repo == config.RepoInput(repo="gizmo385/alpenglow")
        assert p.brokers.names == ()
    # ops reads private logs, so it must have no way to send anything out.
    ops = cfg.profiles["ops"]
    assert ops.brokers.names == ("signoz", "docker") and ops.manual and not ops.allowed_users
    assert ops.egress == () and set(ops.allowed_tools) <= {"Read", "Grep", "Glob"}
    assert cfg.profiles["upgrade"].verdicts == ("Easy", "Needs care", "Hold")
    assert cfg.profiles["security"].verdicts == ("Not affected", "Waiting on upstream", "Next upgrade", "Act now")
    assert "docs.tandoor.dev" in cfg.profiles["upgrade"].egress and "nvd.nist.gov" in cfg.profiles["security"].egress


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
    assert created["environment"]["EGRESS_ALLOW"] == "api.anthropic.com,github.com"
    assert created["environment"]["EGRESS_PROFILE"] == "test"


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
        {"type": "tool_use", "name": "WebFetch", "input": {"url": "https://osv.dev/CVE-1", "prompt": "summary"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "Egress proxy refused pypi.org"}]},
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
    def __init__(self, result=JobResult("Looks safe.", False, 2, 0.05)):
        self.result = result
        self.prompts: list[str] = []
        self.runs: list[tuple[str, str]] = []

    def run(self, profile, prompt, run_id="", trigger="", on_step=None, files=None):
        self.prompts.append(prompt)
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
    assert a["week"] == {"runs": 1, "failed": 0, "cost_usd": 0.05}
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
        def run(self, profile, prompt, run_id="", trigger="", on_step=None, files=None):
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
