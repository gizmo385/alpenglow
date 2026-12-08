#!/bin/sh
# One-time host setup for proving stacks, safe to rerun after changing
# anything in firewall/:
#
#   1. the shared `proving` Docker network (172.30.0.0/24), where the proving
#      ingress reaches stacks and image builds run;
#   2. the proving firewall: firewall/proving-firewall.sh is copied to
#      /usr/local/sbin (owned by root, so nobody who can write to this repo
#      can change what root runs at boot) and proving-firewall.service is
#      installed, enabled and restarted.
#
# Run from anywhere: sudo proving/setup-network-and-firewall.sh
# Undo: sudo systemctl disable --now proving-firewall (which removes the
# rules), then delete the two installed files.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo." >&2
  exit 1
fi

if docker network inspect proving >/dev/null 2>&1; then
  subnet=$(docker network inspect proving --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}')
  if [ "$subnet" != "172.30.0.0/24" ]; then
    echo "The proving network exists with subnet $subnet, not 172.30.0.0/24; remove it and rerun." >&2
    exit 1
  fi
  echo "proving network: already there"
else
  docker network create --driver bridge --subnet 172.30.0.0/24 --label house.acbc.proving.shared=true proving >/dev/null
  echo "proving network: created (172.30.0.0/24)"
fi

install -m 0755 -o root -g root "$HERE/firewall/proving-firewall.sh" /usr/local/sbin/proving-firewall
install -m 0644 -o root -g root "$HERE/firewall/proving-firewall.service" /etc/systemd/system/proving-firewall.service
systemctl daemon-reload
systemctl enable proving-firewall >/dev/null 2>&1
systemctl restart proving-firewall
echo "proving firewall: installed and running"
iptables -S PROVING
