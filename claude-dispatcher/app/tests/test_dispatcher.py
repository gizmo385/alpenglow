from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import json
import os
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dispatcher import config
from dispatcher.config import Config, Profile
from docker.errors import NotFound

from dispatcher.jobs import (
    JobResult,
    Runner,
    command,
    container_options,
    no_result,
    parse_output,
    resource_attributes,
)
from dispatcher.main import Dispatcher, build_prompt, create_app, find_verdict, reply_text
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
    _store._execute("TRUNCATE runs")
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


def test_load_profiles(tmp_path: Path):
    path = tmp_path / "profiles.yaml"
    path.write_text(textwrap.dedent("""
        defaults:
          max_turns: 20
        profiles:
          test:
            egress: [github.com]
            allowed_users: [chris]
        projects:
          7: test
    """))
    cfg = config.load(path)
    p = cfg.profile_for(7)
    assert p.name == "test" and p.max_turns == 20
    assert p.all_egress == ("api.anthropic.com", "github.com")
    assert cfg.profile_for(8) is None
    assert p.allows("chris") and not p.allows("mallory") and not p.allows(None)


def test_unknown_profile_is_an_error(tmp_path: Path):
    path = tmp_path / "profiles.yaml"
    path.write_text("profiles: {}\nprojects:\n  7: nope\n")
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_repo_profiles_file_loads():
    cfg = config.load(Path(__file__).parents[2] / "profiles.yaml")
    assert "upgrade" in cfg.profiles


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
    opts = container_options(p, "tok")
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
    assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in container_options(p, "tok")["environment"]
    opts = container_options(p, "tok", telemetry=True, run_id="a1b2c3d4e5f6", trigger="vikunja.task.created")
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


class FakeImage:
    def __init__(self, id):
        self.id = id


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
    def __init__(self, containers, image_id="sha256:new"):
        self.containers = containers
        net = type("N", (), {"connect": lambda self, c, aliases: None})()
        self.networks = type("Nets", (), {"get": lambda self, name: net})()
        self.images = type("Imgs", (), {"get": lambda self, name: FakeImage(image_id)})()


def egress_runner(containers, image_id="sha256:new"):
    return Runner("tok", client=EgressClient(containers, image_id), otlp_upstream="https://otlp.example")


def test_egress_proxy_runs_from_its_own_image():
    c = EgressContainers()
    egress_runner(c).ensure_egress(Profile(name="test", egress=("github.com",)))
    created = c.created[0]
    assert created["image"] == "claude-egress:local" and "entrypoint" not in created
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

    def attach_socket(self, params):
        assert params == {"stdin": 1, "stream": 1}
        return self.sock

    def start(self):
        self.started = True

    def wait(self, timeout):
        return {"StatusCode": self.code}

    def logs(self, stdout, stderr):
        return self.out if stdout else self.err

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


def run_with(container, prompt):
    client = type("Client", (), {"containers": FakeContainers(container)})()
    runner = Runner("tok", client=client)
    runner.ensure_egress = lambda p: None
    return runner.run(Profile(name="test"), prompt), client.containers.created[0]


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

    def run(self, profile, prompt, run_id="", trigger=""):
        self.prompts.append(prompt)
        self.runs.append((run_id, trigger))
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


# ── verdicts and columns ────────────────────────────────────────────────────

VERDICTS = ("Easy", "Needs care", "Hold")


def test_verdict_colors_by_position():
    from dispatcher.main import verdict_color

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


def test_load_buckets_and_verdicts(tmp_path: Path):
    path = tmp_path / "profiles.yaml"
    path.write_text("profiles:\n  u:\n    buckets: {working: Assessing, replied: Needs decision}\n"
                    "    verdicts: [Easy, Hold]\n")
    p = config.load(path).profiles["u"]
    assert (p.working_bucket, p.replied_bucket, p.verdicts) == ("Assessing", "Needs decision", ("Easy", "Hold"))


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
        def run(self, profile, prompt, run_id="", trigger=""):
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
