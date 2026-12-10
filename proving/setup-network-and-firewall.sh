#!/bin/sh
# One-time host setup for proving stacks, safe to rerun after changing
# anything in firewall/:
#
#   1. three Docker networks:
#      - `proving` (172.30.0.0/24), where the proving ingress (172.30.0.2)
#        reaches routed services. Containers on it can't talk to each other
#        (enable_icc=false); the firewall lets the ingress through.
#      - `proving-build` (172.30.255.0/24), where image builds run, also with
#        no traffic between containers.
#      - `proving-edge`, an internal network with only the main Caddy and the
#        proving ingress on it, so the ingress isn't on the `caddy` network
#        with every real service.
#   2. the proving firewall: firewall/proving-firewall.sh is copied to
#      /usr/local/sbin (owned by root, so nobody who can write to this repo
#      can change what root runs at boot), its DNS setting is written to
#      /etc/default/proving-firewall, and proving-firewall.service is
#      installed, enabled and restarted.
#
# Run from anywhere: sudo proving/setup-network-and-firewall.sh
# PROVING_DNS (where stacks may send DNS, normally the server's LAN IP for
# Pi-hole) is taken from the environment, or from PROVING_DNS in
# claude-dispatcher/.brokers_env; without either, DNS to anywhere is allowed.
# Undo: sudo systemctl disable --now proving-firewall (which removes the
# rules), then delete the three installed files and the three networks.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo." >&2
  exit 1
fi

# The rules go in iptables' DOCKER-USER chain, which Docker only uses with
# its iptables backend.
if docker info 2>/dev/null | grep -i 'firewall backend' | grep -qi nftables; then
  echo "Docker is using its nftables firewall backend, which doesn't read the DOCKER-USER chain the" >&2
  echo "proving firewall uses. Proving stacks would have no firewall; not setting up." >&2
  exit 1
fi

# network NAME SUBNET [docker network create options...]
network() {
  name=$1 subnet=$2
  shift 2
  if docker network inspect "$name" >/dev/null 2>&1; then
    have=$(docker network inspect "$name" --format \
      '{{range .IPAM.Config}}{{.Subnet}}{{end}} icc={{index .Options "com.docker.network.bridge.enable_icc"}}')
    if [ "$have" != "$subnet icc=false" ]; then
      echo "The $name network exists as '$have', not '$subnet icc=false'." >&2
      echo "Take down any proving stacks and the proving ingress, run: docker network rm $name, and rerun." >&2
      exit 1
    fi
    echo "$name network: already there"
  else
    docker network create --driver bridge --subnet "$subnet" \
      -o com.docker.network.bridge.enable_icc=false "$@" "$name" >/dev/null
    echo "$name network: created ($subnet)"
  fi
}

# Docker hands out addresses from the top half only, so the ingress's fixed
# 172.30.0.2 is never given to a stack. The bridge's name is fixed because
# the firewall's ingress rule names it.
network proving 172.30.0.0/24 --ip-range 172.30.0.128/25 \
  -o com.docker.network.bridge.name=br-proving --label house.acbc.proving.shared=true
network proving-build 172.30.255.0/24 -o com.docker.network.bridge.name=br-proving-bld \
  --label house.acbc.proving.shared=true

if docker network inspect proving-edge >/dev/null 2>&1; then
  echo "proving-edge network: already there"
else
  docker network create --driver bridge --internal --label house.acbc.proving.shared=true proving-edge >/dev/null
  echo "proving-edge network: created"
fi

dns=${PROVING_DNS:-}
env_file="$HERE/../claude-dispatcher/.brokers_env"
if [ -z "$dns" ] && [ -f "$env_file" ]; then
  dns=$(sed -n 's/^PROVING_DNS=//p' "$env_file" | tail -n 1 | tr -d "\"' ")
fi
case "$dns" in
  *[!0-9.,]*) echo "PROVING_DNS must be IPv4 addresses separated by commas, not '$dns'." >&2; exit 1 ;;
esac
printf '# Written by proving/setup-network-and-firewall.sh.\nPROVING_DNS=%s\n' "$dns" > /etc/default/proving-firewall
if [ -n "$dns" ]; then
  echo "proving DNS: stacks may send DNS to $dns only"
else
  echo "proving DNS: PROVING_DNS isn't set, so stacks may send DNS (port 53) to any address"
fi

install -m 0755 -o root -g root "$HERE/firewall/proving-firewall.sh" /usr/local/sbin/proving-firewall
install -m 0644 -o root -g root "$HERE/firewall/proving-firewall.service" /etc/systemd/system/proving-firewall.service
systemctl daemon-reload
systemctl enable proving-firewall >/dev/null 2>&1
systemctl restart proving-firewall
echo "proving firewall: installed and running"
iptables -S PROVING
iptables -S PROVING-INPUT
