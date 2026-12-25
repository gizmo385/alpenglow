"""Live preflight for the reserved block. Standard library only for install.sh."""
import ipaddress
import json
from pathlib import Path
import subprocess
import sys


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True,
                          text=True, timeout=30).stdout


def conflicts(block, services, networks, pools):
    reserved = ipaddress.IPv4Network(block)
    if not any(reserved.subnet_of(ipaddress.IPv4Network(cidr))
               for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("the reserved block must be RFC1918")
    expected = {"egress-" + name: entry["subnet"] for name, entry in services.items()}
    errors = []
    for pool in pools:
        if reserved.overlaps(ipaddress.ip_network(pool["Base"])):
            errors.append(f"Docker pool {pool['Base']} overlaps {block}")
    for net in networks:
        name = net["Name"]
        subnets = [c["Subnet"] for c in net["IPAM"].get("Config") or [] if c.get("Subnet")]
        if name in expected:
            if (subnets != [expected[name]] or net["Driver"] != "bridge"
                    or (net.get("Labels") or {}).get("com.docker.compose.network") != name):
                errors.append(f"{name} is not the expected Compose bridge {expected[name]}: {subnets}")
        elif any(reserved.overlaps(ipaddress.ip_network(c)) for c in subnets):
            errors.append(f"unrelated Docker network {name} {subnets} overlaps {block}")
    return errors


def inspect(block, services):
    ids = docker("network", "ls", "-q").split()
    if not ids:
        raise ValueError("Docker returned no networks")
    nets = json.loads(docker("network", "inspect", *ids))
    if len(nets) != len(ids):
        raise ValueError("incomplete Docker network inventory")
    pools = json.loads(docker("info", "--format", "{{json .DefaultAddressPools}}"))
    if not pools:
        raise ValueError("cannot verify Docker default address pools")
    errors = conflicts(block, services, nets, pools)
    if errors:
        raise ValueError("\n".join(errors))
    return nets


if __name__ == "__main__":
    try:
        _, conf, policy = sys.argv
        block, = [line[6:] for line in Path(conf).read_text().splitlines() if line.startswith("BLOCK=")]
        inspect(block, json.loads(Path(policy).read_text())["services"])
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as err:
        sys.exit(f"Firewall installation stopped. Check the local Docker daemon and address pools: {err}")
