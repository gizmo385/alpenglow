"""Live checks for the disposable container. Never edit egress.yaml."""
import contextlib
from datetime import datetime, timezone
import ipaddress
import json
import signal
import subprocess
import time


@contextlib.contextmanager
def temporary_modes(path, write, all_modes):
    original = path.read_text()
    policy = json.loads(original)
    test = policy["services"]["egress-test"]
    last = original

    def switch(mode):
        nonlocal last
        if path.read_text() != last:
            raise RuntimeError("concurrent policy change; stopping")
        test.update(mode=mode, sites=["example.com"])
        last = json.dumps(policy, indent=1) + "\n"
        write(path, last)

    def interrupt(*_):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield test, switch if all_modes else None
    finally:
        signal.signal(signal.SIGTERM, previous)
        if last != original:
            if path.read_text() != last:
                raise RuntimeError("policy changed externally; review and run egress apply")
            write(path, original)
            print("Restored original policy")


def run(path, history, write, all_modes, sudo):
    def docker(*args, check=True):
        return subprocess.run([*(["sudo"] if sudo else []), "docker", *args],
                              capture_output=True, text=True, timeout=20, check=check)

    def count():
        data = json.loads(history.read_text()) if history.exists() else {}
        return data.get("egress-test", {}).get("example.com", {}).get("count", 0)

    def probe(mode, sites, host, kind):
        listed = any(host == site or host.endswith("." + site) for site in sites)
        expected = "watch" if mode == "watch" else "allow" if mode == "listed" and listed else "deny"
        since = datetime.now(timezone.utc).isoformat()
        scheme = "https" if kind == "tls" else "http"
        result = docker("exec", "egress-test", "curl", "--noproxy", "*", "-sS", "-m", "8",
                        "-o", "/dev/null", f"{scheme}://{host}", check=False)
        logs = docker("logs", "--since", since, "egress-gateway").stdout
        records = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
        reason = "mode none" if mode == "none" else "not on the list"
        if (result.returncode == 0) != (expected != "deny") or not any(
            row.get("service") == "egress-test" and row.get("host") == host
            and row.get("kind") == kind and row.get("verdict") == expected
            and (expected != "deny" or row.get("why") == reason) for row in records
        ):
            raise RuntimeError(f"{mode}: expected {expected} for {scheme}://{host}, curl={result.returncode}; check gateway logs")
        print(f"PASS {mode} {scheme}://{host} {expected}")

    with temporary_modes(path, write, all_modes) as (test, switch):
        net = json.loads(docker("network", "inspect", "egress-egress-test").stdout)[0]
        peers = list(net["Containers"].values())
        if (len(peers) != 1 or peers[0]["Name"] != "egress-test"
                or ipaddress.ip_interface(peers[0]["IPv4Address"]).network != ipaddress.ip_network(test["subnet"])):
            raise RuntimeError("expected only egress-test on its configured network")
        for mode in (["watch", "listed", "none"] if switch else [test["mode"]]):
            if switch:
                switch(mode)
            before = count()
            for host in ("example.com", "github.com"):
                for kind in ("tls", "http"):
                    probe(mode, test["sites"], host, kind)
            if mode == "watch":
                for _ in range(15):
                    if count() > before:
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError("watch history did not advance")
                print("PASS history persisted")
