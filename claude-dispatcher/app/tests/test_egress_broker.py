"""Gateway broker grants, approvals and transport."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import pytest
from test_new_brokers import SESSION, allowed, load

from dispatcher.brokers import egress, server

GRANT = """
brokers:
  egress:
    services: [egress-test]
    allow: [list_services, get_policy, seen, add_site, remove_site, set_mode]
    approve: [add_site, remove_site, set_mode]
"""


def test_scope_and_approvals(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="explicitly"):
        load(tmp_path, SESSION + GRANT.replace("[egress-test]", "['*', other]"))
    with pytest.raises(ValueError, match="approval"):
        load(tmp_path, SESSION + GRANT.replace("approve: [add_site,", "approve: ["))
    profile = load(tmp_path, SESSION + GRANT)
    tools = server.build_brokers("egress")["egress"]
    sent = []

    def send(request):
        sent.append(request)
        return {"result": ["egress-test", "unrelated"]}

    monkeypatch.setattr(egress, "exchange", send)
    assert json.loads(tools["list_services"].run(profile, {})) == ["egress-test"]
    for op in ("get_policy", "seen", "add_site", "remove_site", "set_mode"):
        with pytest.raises(server.ToolError, match="outside"):
            tools[op].run(profile, {"service": "unrelated"})
    for op in ("add_site", "remove_site", "set_mode"):
        args = {"service": "egress-test"}
        args.update({"mode": "listed"} if op == "set_mode" else {"site": "example.com"})
        with pytest.raises(server.ToolError, match="allowed"):
            tools[op].run(profile, args)
        allowed(lambda: tools[op].run(profile, args))
        assert sent[-1] == {"op": op, **args}
    assert len(sent) == 4


def test_roundtrip_through_real_control_socket(tmp_path, monkeypatch):
    # Use the CLI's own uv environment, the disposable Compose definition
    # and a short socket path, independent of the live checkout and Docker.
    src = Path(__file__).resolve().parents[3] / "egress-gateway"
    profile = load(tmp_path, SESSION + GRANT)
    tools = server.build_brokers("egress")["egress"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "egress-gateway"
        (root / "test").mkdir(parents=True)
        for name in ("egress", "egress.yaml", "test/compose.yaml"):
            shutil.copyfile(src / name, root / name)
        command = ["uv", "run", "--script", "egress"]
        subprocess.run([*command, "apply"], cwd=root, check=True)
        control = root / "state/control"
        control.mkdir()
        control.chmod(0o2750)
        sock = control / "policy.sock"
        monkeypatch.setattr(egress, "SOCKET", str(sock))
        proc = subprocess.Popen([*command, "serve", "--service", "egress-test"],
                                cwd=root, start_new_session=True)
        try:
            for _ in range(100):
                if sock.exists() or proc.poll() is not None:
                    break
                time.sleep(.05)
            assert sock.is_socket()
            assert json.loads(tools["list_services"].run(profile, {})) == ["egress-test"]
            args = {"service": "egress-test"}
            allowed(lambda: tools["add_site"].run(profile, {**args, "site": "example.com"}))
            allowed(lambda: tools["set_mode"].run(profile, {**args, "mode": "listed"}))
            policy = json.loads(tools["get_policy"].run(profile, args))
            assert policy["mode"] == "listed" and policy["sites"] == ["example.com"]
            assert "example.com" in (root / "egress.yaml").read_text()
            assert json.loads(tools["seen"].run(profile, args))["total"] == 0
            allowed(lambda: tools["remove_site"].run(profile, {**args, "site": "example.com"}))
            assert json.loads(tools["get_policy"].run(profile, args))["sites"] == []
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, 15)
            proc.wait(timeout=5)


def test_all_managed_uses_dashboard_and_requires_approval(tmp_path, monkeypatch):
    profile = load(tmp_path, SESSION + GRANT.replace("[egress-test]", "['*']"))
    tools = server.build_brokers("egress")["egress"]
    sent = []

    class Dashboard:
        def call(self, method, path, body):
            assert (method, path) == ("POST", "/egress")
            sent.append(body)
            return {"result": ["egress-test", "new-service"]}

    monkeypatch.setattr(egress.updates, "dashboard", Dashboard)
    assert json.loads(tools["list_services"].run(profile, {})) == ["egress-test", "new-service"]
    for op in ("get_policy", "seen"):
        assert not profile.brokers.needs_approval("egress", op)
        tools[op].run(profile, {"service": "new-service"})
        assert sent[-1] == {"op": op, "service": "new-service"}
    for op in ("add_site", "remove_site", "set_mode"):
        args = {"service": "new-service", **({"mode": "listed"} if op == "set_mode" else {"site": "example.com"})}
        with pytest.raises(server.ToolError, match="allowed"):
            tools[op].run(profile, args)
        allowed(lambda: tools[op].run(profile, args))
        assert sent[-1] == {**args, "op": op, "agent": profile.name, "by": "chris (dashboard)"}
    assert len(sent) == 6
