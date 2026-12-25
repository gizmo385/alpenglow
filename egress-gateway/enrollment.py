"""Dashboard-only enrollment. Hold the gateway lock through Compose recreation."""
import io
import json
import subprocess

import network_check

TARGET = "/run/egress-firewall.ready"


def render(cli, doc):
    stream = io.StringIO()
    cli.yaml().dump(doc, stream)
    return stream.getvalue()


def edit(cli, doc, data, name, enroll):
    svc = doc["services"][name]
    net = cli.network(name)
    if svc.get("network_mode") or svc.get("extends"):
        raise cli.Problem("This service needs manual network configuration")
    links = svc.get("networks") or {"default": None}
    if isinstance(links, list):
        links = dict.fromkeys(links)
    volumes = list(svc.get("volumes") or [])
    networks = dict(doc.get("networks") or {})
    if enroll:
        if name in data["services"] or net in networks or net in links:
            raise cli.Problem("Already configured. Refresh this page.")
        if any(TARGET in str(v) for v in volumes):
            raise cli.Problem("Readiness mount already configured")
        if any((networks.get(key) or {}).get("enable_ipv6") for key in links):
            raise cli.Problem("IPv6 networks require manual review")
        subnet = str(cli.free_subnet(data))
        data["services"][name] = {"subnet": subnet, "mode": "watch"}
        links = {**links, net: {"gw_priority": max([0] + [int((v or {}).get("gw_priority", 0))
                                                          for v in links.values()]) + 10}}
        networks[net] = {"name": net, "ipam": {"config": [{"subnet": subnet}]}}
        volumes.append({"type": "bind", "source": cli.marker_path(data["block"]), "target": TARGET,
                        "read_only": True, "bind": {"create_host_path": False}})
    else:
        if name not in data["services"] or net not in links or net not in networks:
            raise cli.Problem("No managed network to remove")
        if any(net in (v.get("networks") or {}) for k, v in doc["services"].items() if k != name):
            raise cli.Problem("Other services share this network")
        del data["services"][name]
        links = {k: v for k, v in links.items() if k != net}
        del networks[net]
        volumes = [v for v in volumes if not isinstance(v, dict) or v.get("target") != TARGET]
    for node, key, value in [(svc, "volumes", volumes), (svc, "networks", links), (doc, "networks", networks)]:
        if value:
            node[key] = value
        else:
            node.pop(key, None)


def change(cli, request):
    project, name = request["project"], request["service"]
    enroll = request["op"] == "enroll"
    if not cli.NAME.fullmatch(name) or not cli.NAME.fullmatch(project):
        raise cli.Problem("Invalid project or service")
    path = cli.ROOT / project / "compose.yaml"
    if project == "egress-gateway" or path != cli.find_service(name)[0]:
        raise cli.Problem("Select a unique Compose service outside the gateway")
    if path.is_symlink() or path.parent.is_symlink():
        raise cli.Problem("Use a regular checkout")
    data = cli.read_policy()
    if issues := cli.check(data):
        raise cli.Problem("; ".join(issues))
    inventory = network_check.inspect(data["block"], data["services"])
    net = cli.network(name)
    if enroll and any(n["Name"] == net for n in inventory):
        raise cli.Problem(f"Docker network {net} already exists")
    # The gateway is keyed by Compose service name, never project name.
    for other in cli.compose_files():
        if other == path:
            continue
        try:
            other_doc = cli.yaml().load(other.read_text()) or {}
        except Exception:
            continue
        if name in (other_doc.get("services") or {}):
            raise cli.Problem("Service name is shared by multiple projects")
    compose = ["docker", "compose", "--project-directory", str(path.parent)]

    def run(*args):
        return subprocess.run([*compose, *args], cwd=path.parent, capture_output=True, text=True,
                              timeout=90, check=True).stdout

    if name not in run("ps", "--status", "running", "--services").splitlines():
        raise cli.Problem("Start the service before changing network membership")
    original = {p: p.read_text() for p in (path, cli.CONFIG, cli.live_policy())}
    doc = cli.yaml().load(original[path])
    before = cli.yaml().load(original[path])
    subnet = None if enroll else data["services"][name]["subnet"]
    edit(cli, doc, data, name, enroll)
    if enroll:
        subnet = data["services"][name]["subnet"]

    def cleanup():
        try:
            if net not in network_check.docker("network", "ls", "--format", "{{.Name}}").splitlines():
                return True
            bridge, = json.loads(network_check.docker("network", "inspect", net))
            if (bridge["Name"] != net or bridge["Driver"] != "bridge"
                    or (bridge.get("Labels") or {}).get("com.docker.compose.network") != net
                    or [c.get("Subnet") for c in bridge["IPAM"]["Config"]] != [subnet]):
                return False
            network_check.docker("network", "rm", bridge["Id"])
            return True
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return False

    if any(v != before["services"][k] for k, v in doc["services"].items() if k != name):
        raise cli.Problem("Shared YAML aliases require manual configuration")
    new = {path: render(cli, doc), cli.CONFIG: render(cli, data),
           cli.live_policy(): json.dumps(cli.gateway_config(data), indent=1) + "\n"}
    recreate = ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", name]
    started = False
    written = []
    try:
        for p, text in new.items():
            if p.read_text() != original[p]:
                raise cli.Problem("Files changed concurrently. Refresh and retry.")
            cli.write(p, text)
            written.append(p)
            if p == path:
                run("config", "--quiet")
                if issues := cli.check(data):
                    raise cli.Problem("; ".join(issues))
        started = True
        run(*recreate)
    except Exception:
        for p in reversed(written):
            if p.read_text() == new[p]:
                cli.write(p, original[p])
        if started:
            try:
                run(*recreate)
            except subprocess.SubprocessError:
                raise cli.Problem("Recreation and recovery failed. Check Compose on the host.") from None
            if enroll and not cleanup():
                raise cli.Problem(f"Restored service. Check unused Docker network {net} before retrying.") from None
        raise
    if not enroll and not cleanup():
        return {"warning": f"Check unused Docker network {net} before enrolling again."}
    return {"updated": name}
