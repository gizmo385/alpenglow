"""B2 action-engine tests: compose command construction, the subprocess runner
(with a fake ``create_subprocess_exec`` — no docker socket needed), the busy
registry / concurrency locking, guardrails, service validation, and the audit
log JSONL format.

Route-level tests use the real FastAPI app with ``MOCK_DATA=0`` and
``SERVICES_ROOT`` pointed at on-disk fixtures, so the runner validates against
fixture dirs rather than the live repo.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from alpenglow_dashboard import actions, audit
from alpenglow_dashboard.main import create_app

FIXTURES = Path(__file__).parent / "fixtures"
ACTION_SERVICES = FIXTURES / "action_services"


# ── shared fixtures ───────────────────────────────────────────────────────────


@pytest.fixture()
def real_env(monkeypatch, tmp_path):
    """Non-mock mode, DEV_NO_AUTH admin identity, fixture service dirs, temp
    audit file. Reset the module-global registries so tests don't bleed."""
    monkeypatch.setenv("MOCK_DATA", "0")
    monkeypatch.setenv("DEV_NO_AUTH", "1")
    monkeypatch.setenv("COOKIE_SECURE", "0")
    monkeypatch.setenv("SERVICES_ROOT", str(ACTION_SERVICES))
    monkeypatch.setenv("AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    actions._BUSY.clear()
    actions._SERVICE_LOCKS.clear()
    actions._semaphore = None
    yield tmp_path
    actions._BUSY.clear()
    actions._SERVICE_LOCKS.clear()
    actions._semaphore = None


@pytest.fixture()
def client(real_env) -> TestClient:
    return TestClient(create_app())


def _csrf(client: TestClient) -> dict[str, str]:
    token = client.get("/api/csrf").json()["token"]
    return {"X-CSRF-Token": token}


class _FakeProc:
    """Stand-in for an asyncio subprocess with configurable returncode/stderr."""

    def __init__(self, returncode: int = 0, stderr: bytes = b"", delay: float = 0.0):
        self.returncode = returncode
        self._stderr = stderr
        self._delay = delay
        self.killed = False

    async def communicate(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return b"", self._stderr

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


def _fake_exec_factory(calls: list, returncode: int = 0, stderr: bytes = b"", delay: float = 0.0):
    async def fake_exec(*cmd, **kwargs):
        calls.append(list(cmd))
        return _FakeProc(returncode=returncode, stderr=stderr, delay=delay)

    return fake_exec


# ── compose command construction ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "action,expected_tails",
    [
        ("restart", [["up", "-d", "--build", "--force-recreate"]]),
        ("stop", [["stop"]]),
        ("start", [["up", "-d", "--build"]]),
        ("pull", [["pull"], ["up", "-d"]]),
    ],
)
def test_compose_commands(action, expected_tails, monkeypatch):
    monkeypatch.setenv("SERVICES_ROOT", str(ACTION_SERVICES))
    cmds = actions._compose_commands("glances", action)
    assert len(cmds) == len(expected_tails)
    for cmd, tail in zip(cmds, expected_tails):
        assert cmd[:2] == ["docker", "compose"]
        assert "--project-directory" in cmd
        pd = cmd[cmd.index("--project-directory") + 1]
        assert pd.endswith("/glances")
        assert cmd[len(cmd) - len(tail):] == tail


def test_pull_can_be_limited_to_some_compose_services(monkeypatch):
    monkeypatch.setenv("SERVICES_ROOT", str(ACTION_SERVICES))
    pull, up = actions._compose_commands("glances", "pull", ["app"])
    assert pull[-2:] == ["pull", "app"]
    assert up[-3:] == ["up", "-d", "app"]


def test_compose_commands_rejects_unknown_action():
    with pytest.raises(ValueError):
        actions._compose_commands("glances", "explode")


# ── subprocess runner (fake exec) ─────────────────────────────────────────────


async def test_run_success(monkeypatch):
    calls: list = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec_factory(calls))
    rc, stderr = await actions._run(["docker", "compose", "restart"], timeout=5)
    assert rc == 0 and stderr == ""
    assert calls == [["docker", "compose", "restart"]]


async def test_run_captures_stderr_on_failure(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        _fake_exec_factory(calls, returncode=1, stderr=b"boom: no such service\n"),
    )
    rc, stderr = await actions._run(["docker", "compose", "restart"], timeout=5)
    assert rc == 1
    assert "boom: no such service" in stderr


async def test_run_timeout_kills(monkeypatch):
    proc = _FakeProc(returncode=0, delay=10.0)

    async def fake_exec(*cmd, **kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    rc, stderr = await actions._run(["docker", "compose", "pull"], timeout=0.05)
    assert rc == 124
    assert "timed out" in stderr
    assert proc.killed is True


async def test_pull_runs_both_commands(monkeypatch, real_env):
    calls: list = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec_factory(calls))
    await actions._run_job("glances", "pull", "chris", "job-1")
    # pull then up -d
    assert len(calls) == 2
    assert calls[0][-1] == "pull"
    assert calls[1][-2:] == ["up", "-d"]
    # busy cleared afterwards
    assert actions.busy_status("glances") is None


async def test_run_job_stops_at_first_failure(monkeypatch, real_env):
    calls: list = []
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        _fake_exec_factory(calls, returncode=1, stderr=b"pull failed"),
    )
    await actions._run_job("glances", "pull", "chris", "job-2")
    # second command (up -d) never runs because pull failed
    assert len(calls) == 1
    lines = _read_audit(real_env)
    assert lines[-1]["outcome"] == "failed"
    assert "pull failed" in lines[-1]["stderr"]


async def test_failed_job_is_logged(monkeypatch, real_env, caplog):
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        _fake_exec_factory([], returncode=1, stderr=b"pull failed"),
    )
    with caplog.at_level("ERROR", logger="alpenglow.actions"):
        await actions._run_job("glances", "pull", "chris", "job-3")
    assert "pull of glances failed (job job-3)" in caplog.text
    assert "pull failed" in caplog.text


# ── busy registry / overlay ───────────────────────────────────────────────────


async def test_busy_registry_overlay_values(monkeypatch, real_env):
    # A slow subprocess keeps the service busy while we observe the overlay.
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowProc:
        returncode = 0

        async def communicate(self):
            started.set()
            await release.wait()
            return b"", b""

        def kill(self):
            pass

        async def wait(self):
            return 0

    async def fake_exec(*cmd, **kwargs):
        return _SlowProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    # restart → "restarting"
    actions._BUSY["glances"] = actions._BUSY_STATUS["restart"]
    task = asyncio.create_task(actions._run_job("glances", "restart", "chris", "j"))
    await started.wait()
    assert actions.busy_status("glances") == "restarting"
    assert actions.is_busy("glances") is True
    release.set()
    await task
    assert actions.busy_status("glances") is None


def test_busy_status_unknown_is_none(real_env):
    assert actions.busy_status("nope") is None


# ── route: validation + guardrails ────────────────────────────────────────────


def test_action_unknown_service_404(client):
    resp = client.post(
        "/api/services/does_not_exist/actions", json={"action": "restart"}, headers=_csrf(client)
    )
    assert resp.status_code == 404


def test_action_accepted_returns_job_id(client, monkeypatch, real_env):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec_factory([]))
    resp = client.post(
        "/api/services/glances/actions", json={"action": "restart"}, headers=_csrf(client)
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] is True
    assert body["jobId"].startswith("restart-glances-")


@pytest.mark.parametrize("guarded", ["caddy", "postgres"])
def test_guarded_service_requires_confirm(client, guarded):
    resp = client.post(
        f"/api/services/{guarded}/actions", json={"action": "restart"}, headers=_csrf(client)
    )
    assert resp.status_code == 409
    assert "confirm" in resp.json()["detail"]


def test_guarded_service_with_confirm_accepted(client, monkeypatch, real_env):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec_factory([]))
    resp = client.post(
        "/api/services/caddy/actions",
        json={"action": "restart", "confirm": True},
        headers=_csrf(client),
    )
    assert resp.status_code == 200
    assert resp.json()["accepted"] is True


def test_concurrent_action_rejected_while_busy(client):
    # Pre-seed the in-flight registry to simulate an action already running.
    actions._BUSY["glances"] = "restarting"
    resp = client.post(
        "/api/services/glances/actions", json={"action": "restart"}, headers=_csrf(client)
    )
    assert resp.status_code == 409
    assert "in flight" in resp.json()["detail"]


# ── batch update ──────────────────────────────────────────────────────────────


def _no_update_job(monkeypatch) -> list:
    started: list = []

    async def fake(jobs, user):
        started.append(jobs)

    monkeypatch.setattr(actions, "_update_job", fake)
    return started


def test_batch_update_starts_known_services_and_rejects_the_rest(client, monkeypatch):
    started = _no_update_job(monkeypatch)
    actions._BUSY["postgres"] = "restarting"
    resp = client.post(
        "/api/updates/apply",
        json={"services": ["glances", "nope", "postgres", "glances"], "confirm": True},
        headers=_csrf(client),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [j["service"] for j in body["jobs"]] == ["glances"]
    assert body["jobs"][0]["jobId"].startswith("pull-glances-")
    assert {r["service"]: r["reason"] for r in body["rejected"]} == {
        "nope": "unknown service",
        "postgres": "an action is already in flight",
    }
    assert [[sid for sid, _ in jobs] for jobs in started] == [["glances"]]
    assert actions._BUSY["glances"] == "updating"


def test_batch_update_with_a_guarded_service_needs_confirm(client, monkeypatch):
    started = _no_update_job(monkeypatch)
    resp = client.post(
        "/api/updates/apply", json={"services": ["glances", "caddy"]}, headers=_csrf(client)
    )
    assert resp.status_code == 409
    assert "caddy" in resp.json()["detail"]
    assert started == [] and actions._BUSY == {}


def test_single_pull_goes_through_the_update_job(client, monkeypatch):
    started = _no_update_job(monkeypatch)
    resp = client.post(
        "/api/services/glances/actions", json={"action": "pull"}, headers=_csrf(client)
    )
    assert resp.status_code == 200
    assert [[sid for sid, _ in jobs] for jobs in started] == [["glances"]]


# ── audit log format ──────────────────────────────────────────────────────────


def _read_audit(tmp_path: Path) -> list[dict]:
    path = tmp_path / "audit.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


async def test_audit_accepted_and_final_lines(monkeypatch, real_env):
    calls: list = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec_factory(calls))
    # simulate the route: accepted line, then the job.
    await audit.record("chris", "glances", "restart", "accepted", job_id="job-x")
    await actions._run_job("glances", "restart", "chris", "job-x")
    lines = _read_audit(real_env)
    assert [l["outcome"] for l in lines] == ["accepted", "succeeded"]
    for l in lines:
        assert set(l) == {"ts", "user", "service", "action", "outcome", "jobId", "stderr"}
        assert l["user"] == "chris"
        assert l["service"] == "glances"
        assert l["action"] == "restart"
        assert l["jobId"] == "job-x"
    assert lines[0]["stderr"] == ""


async def test_audit_records_rejected(real_env):
    await audit.record("chris", "glances", "restart", "rejected",
                       stderr_tail="already in flight", job_id="j")
    lines = _read_audit(real_env)
    assert lines[-1]["outcome"] == "rejected"
    assert lines[-1]["stderr"] == "already in flight"


async def test_audit_stderr_tail_truncated(real_env, monkeypatch):
    big = "x" * 5000
    await audit.record("chris", "glances", "pull", "failed", stderr_tail=big)
    lines = _read_audit(real_env)
    assert len(lines[-1]["stderr"]) <= audit._STDERR_TAIL
    assert lines[-1]["stderr"].endswith("x")


async def test_audit_never_raises_on_bad_path(monkeypatch):
    monkeypatch.setenv("AUDIT_PATH", "/proc/nonexistent/cannot/write/audit.jsonl")
    # must not raise even though the dir can't be created / written
    await audit.record("chris", "glances", "restart", "accepted")


def test_audit_ts_is_iso_z(real_env):
    ts = audit._now()
    assert ts.endswith("Z")
    # parseable back to a datetime
    from datetime import datetime

    datetime.fromisoformat(ts.replace("Z", "+00:00"))


# ── the dashboard recreating itself ───────────────────────────────────────────


def _fake_docker(tmp_path: Path, fail_on: str = "") -> Path:
    """A ``docker`` on PATH that logs its arguments and fails on ``fail_on``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {tmp_path / "docker-calls"}\n'
        f'case "$*" in *"{fail_on or "@@never@@"}"*) echo "boom: $*" >&2; exit 3;; esac\n'
    )
    fake.chmod(0o755)
    return bin_dir


@pytest.mark.parametrize("fail_on,rc", [("", 0), ("build", 3)])
def test_self_deploy_helper_runs_every_step_and_records_the_result(tmp_path, monkeypatch, fail_on, rc):
    import os
    import subprocess

    from alpenglow_dashboard import selfdeploy

    monkeypatch.setenv("SERVICES_ROOT", "/services")
    monkeypatch.setenv("SELF_DEPLOY_DIR", str(tmp_path / "sd"))
    (tmp_path / "sd").mkdir()
    cmds = actions._compose_commands("alpenglow_dashboard", "build", ["dashboard", "discord"])
    run = selfdeploy.handoff_command(cmds, "job1", 60)
    project = ["--project-directory", "/services/alpenglow_dashboard"]
    assert run[:9] == ["docker", "compose", *project, "run", "--detach", "--rm", "--no-deps", "dashboard"]
    assert run[9:11] == ["sh", "-c"]

    # What the helper container would run.
    env = {**os.environ, "PATH": f"{_fake_docker(tmp_path, fail_on)}:{os.environ['PATH']}"}
    subprocess.run(["sh", "-c", run[11]], env=env, check=True)
    calls = (tmp_path / "docker-calls").read_text().splitlines()
    build = "compose --project-directory /services/alpenglow_dashboard build dashboard discord"
    up = "compose --project-directory /services/alpenglow_dashboard up -d dashboard discord"
    assert calls == ([build, up] if not fail_on else [build])
    assert (tmp_path / "sd" / "job1.result").read_text().strip() == str(rc)
    if fail_on:
        assert "boom" in (tmp_path / "sd" / "job1.log").read_text()


async def test_dashboard_rebuild_hands_off_and_reports_a_failed_build(real_env, monkeypatch):
    """The build fails, so the old dashboard is still here to report it."""
    from alpenglow_dashboard import selfdeploy

    sd = real_env / "sd"
    monkeypatch.setenv("SELF_DEPLOY_DIR", str(sd))
    monkeypatch.setattr(selfdeploy, "POLL", 0.01)
    ran: list = []

    async def fake_run(cmd, timeout):
        ran.append(cmd)
        # The helper: the build failed.
        (sd / "j1.log").write_text("failed to solve: boom")
        (sd / "j1.result").write_text("1\n")
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    cmds = actions._compose_commands("alpenglow_dashboard", "build", ["dashboard"])
    actions._current_job.set(("chris", "j1"))
    ok, detail = await actions._execute("alpenglow_dashboard", "build", cmds)
    assert not ok and "boom" in detail
    assert len(ran) == 1 and "run" in ran[0]  # one handoff, nothing run in here
    assert list(sd.iterdir()) == [sd / "j1.log"]  # the job is done with


async def test_dashboard_without_a_recreate_runs_in_process(real_env, monkeypatch):
    ran: list = []

    async def fake_run(cmd, timeout):
        ran.append(cmd)
        return 0, ""

    monkeypatch.setattr(actions, "_run", fake_run)
    actions._current_job.set(("chris", "j"))
    ok, _ = await actions._run_commands("alpenglow_dashboard", "stop")
    assert ok and ran[0][-1] == "stop"


def test_restart_and_start_recreate_the_dashboard_through_a_helper(monkeypatch):
    # They run ``up -d`` (to build and create from the checkout), which
    # replaces this process, so they go through selfdeploy like a rebuild.
    monkeypatch.setenv("SERVICES_ROOT", str(ACTION_SERVICES))
    for action in ("restart", "start"):
        assert actions._recreates_self("alpenglow_dashboard", actions._compose_commands("alpenglow_dashboard", action))
    assert not actions._recreates_self("alpenglow_dashboard", actions._compose_commands("alpenglow_dashboard", "stop"))


async def test_new_dashboard_reports_the_job_the_old_one_handed_off(real_env, monkeypatch):
    from alpenglow_dashboard import builds, selfdeploy

    sd = real_env / "sd"
    monkeypatch.setenv("SELF_DEPLOY_DIR", str(sd))
    monkeypatch.setattr(selfdeploy, "POLL", 0.01)
    selfdeploy.start("j2", "alpenglow_dashboard", "build", "chris")

    task = asyncio.create_task(actions._finish_self_deploy(selfdeploy.pending()[0]))
    await asyncio.sleep(0.05)
    # Still waiting on the helper (``up`` restarted us before it finished).
    assert builds._REBUILDING.get("alpenglow_dashboard") == "cache"
    assert actions.is_busy("alpenglow_dashboard")
    (sd / "j2.log").write_text("ok")
    (sd / "j2.result").write_text("0\n")
    await task
    assert "alpenglow_dashboard" not in builds._REBUILDING
    assert not actions.is_busy("alpenglow_dashboard")
    assert selfdeploy.pending() == []
    last = json.loads(audit.audit_path().read_text().splitlines()[-1])
    assert (last["service"], last["outcome"], last["jobId"]) == ("alpenglow_dashboard", "succeeded", "j2")


def test_other_services_recreate_directly(monkeypatch):
    monkeypatch.setenv("SERVICES_ROOT", "/services")
    _, up = actions._compose_commands("caddy", "build", ["caddy"])
    assert up[-3:] == ["up", "-d", "caddy"] and "run" not in up
