#!/bin/sh
# One-time host setup for proving stacks, safe to rerun:
#
#   1. the `proving` user (uid and gid 7300, home /var/lib/proving), with a
#      range of sub-uids for its containers;
#   2. the proving firewall: firewall/proving-firewall.sh is copied to
#      /usr/local/sbin (owned by root, so nobody who can write to this repo
#      can change what root runs at boot), its DNS setting is written to
#      /etc/default/proving-firewall, and proving-firewall.service is
#      installed, enabled and restarted;
#   3. systemd drop-ins: the proving user's services need the firewall and
#      may set memory, CPU and process limits (cgroup delegation), and the
#      main Docker starts after them, so /run/user/7300 exists by then;
#   4. a rootless Docker daemon for that user, started at boot (linger), with
#      no traffic between containers on its default bridge, where image
#      builds run;
#   5. /var/lib/proving/ingress, where the proving ingress puts the unix
#      socket the main Caddy forwards to;
#   6. /var/lib/proving-links, where the link relay puts the unix sockets of
#      the links a person allowed (README.md, Links). It belongs to the
#      relay's uid (7301), with the proving group let in to connect: the
#      proving user can use a link's socket but can't make or replace one.
#      Also the folder the brokers write the relay's list in, if the
#      claude-brokers user exists.
#
# The same kind of daemon the agents' jobs already run on (the claude-jobs
# user, ../claude-dispatcher/README.md), set up the same way, for a second
# user: a stack that got out of its container must not find the agents'
# sandboxes and their egress proxies there. It needs the same packages:
#   sudo apt install docker-ce-rootless-extras uidmap systemd-container
#
# Run from anywhere: sudo proving/setup-host.sh
# PROVING_DNS (where stacks may send DNS, normally the server's LAN IP for
# Pi-hole) is taken from the environment, or from PROVING_DNS in
# claude-dispatcher/.brokers_env; without either, DNS to anywhere is allowed.
#
# Undo: sudo proving/docker compose -f proving/ingress.compose.yaml down; then
#   sudo loginctl disable-linger proving && sudo systemctl stop user@7300
#   sudo systemctl disable --now proving-firewall
#   sudo rm -r /etc/systemd/system/user@7300.service.d /etc/systemd/system/docker.service.d/proving.conf \
#     /etc/systemd/system/proving-firewall.service /usr/local/sbin/proving-firewall /etc/default/proving-firewall
#   sudo userdel -r proving
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
WHO=proving
ID=7300
HOME_DIR=/var/lib/proving
RUNTIME=/run/user/$ID

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo." >&2
  exit 1
fi

for tool in dockerd-rootless-setuptool.sh newuidmap machinectl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "$tool isn't installed. Run: sudo apt install docker-ce-rootless-extras uidmap systemd-container" >&2
    exit 1
  fi
done
if [ ! -f /sys/fs/cgroup/cgroup.controllers ]; then
  echo "This server uses cgroup v1, where a rootless Docker can't limit memory, CPU or processes." >&2
  echo "Proving stacks need those limits; not setting up." >&2
  exit 1
fi

# 1. the user
if ! getent passwd "$WHO" >/dev/null; then
  if getent passwd "$ID" >/dev/null || getent group "$ID" >/dev/null; then
    echo "uid or gid $ID is already taken; proving stacks need it for the $WHO user." >&2
    exit 1
  fi
  groupadd --gid "$ID" "$WHO"
  useradd --uid "$ID" --gid "$ID" --create-home --home-dir "$HOME_DIR" --shell /usr/sbin/nologin "$WHO"
  echo "$WHO user: created"
else
  echo "$WHO user: already there"
fi
# useradd leaves an existing home alone, such as a filesystem mounted there
# first for a size limit (README, Setup step 2), so make sure it's theirs.
chown "$WHO:$WHO" "$HOME_DIR"
if [ "$(id -u "$WHO")" != "$ID" ] || [ "$(id -g "$WHO")" != "$ID" ]; then
  echo "The $WHO user must have uid and gid $ID (the compose files name /run/user/$ID)." >&2
  exit 1
fi
for file in /etc/subuid /etc/subgid; do
  grep -q "^$WHO:" "$file" 2>/dev/null || echo "$WHO:7300000:65536" >> "$file"
done

# 2. the firewall
dns=${PROVING_DNS:-}
env_file="$HERE/../claude-dispatcher/.brokers_env"
if [ -z "$dns" ] && [ -f "$env_file" ]; then
  dns=$(sed -n 's/^PROVING_DNS=//p' "$env_file" | tail -n 1 | tr -d "\"' ")
fi
case "$dns" in
  *[!0-9.,]*) echo "PROVING_DNS must be IPv4 addresses separated by commas, not '$dns'." >&2; exit 1 ;;
esac
printf '# Written by proving/setup-host.sh.\nPROVING_DNS=%s\n' "$dns" > /etc/default/proving-firewall
if [ -n "$dns" ]; then
  echo "proving DNS: stacks may send DNS to $dns only"
else
  echo "proving DNS: PROVING_DNS isn't set, so stacks may send DNS (port 53) to any address"
fi
install -m 0755 -o root -g root "$HERE/firewall/proving-firewall.sh" /usr/local/sbin/proving-firewall
install -m 0644 -o root -g root "$HERE/firewall/proving-firewall.service" /etc/systemd/system/proving-firewall.service

# 3. systemd drop-ins
mkdir -p "/etc/systemd/system/user@$ID.service.d" /etc/systemd/system/docker.service.d
cat > "/etc/systemd/system/user@$ID.service.d/proving.conf" <<UNIT
# Written by proving/setup-host.sh: the proving daemon never runs without
# its firewall, and may limit its containers' memory, CPU and processes.
[Unit]
Requires=proving-firewall.service
After=proving-firewall.service
RequiresMountsFor=$HOME_DIR

[Service]
Delegate=cpu cpuset io memory pids
UNIT
cat > /etc/systemd/system/docker.service.d/proving.conf <<UNIT
# Written by proving/setup-host.sh: $RUNTIME (the proving daemon's socket)
# exists before the main Docker starts proving-api, which mounts it.
[Unit]
Wants=user@$ID.service
After=user@$ID.service
UNIT
systemctl daemon-reload
systemctl enable proving-firewall >/dev/null 2>&1
systemctl restart proving-firewall
echo "proving firewall: installed and running"

# 4. the rootless daemon, installed the way the job daemon was
loginctl enable-linger "$WHO"
systemctl restart "user@$ID.service"
install -d -o "$WHO" -g "$WHO" -m 0755 "$HOME_DIR/.config" "$HOME_DIR/.config/docker"
# icc: containers on the default bridge, where image builds run, can't reach
# each other. Stacks' own networks are separate and unaffected.
printf '{\n  "icc": false\n}\n' > "$HOME_DIR/.config/docker/daemon.json"
chown "$WHO:$WHO" "$HOME_DIR/.config/docker/daemon.json"
machinectl shell "$WHO@" /bin/bash -c \
  'dockerd-rootless-setuptool.sh install && systemctl --user enable docker && systemctl --user restart docker'
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [ -S "$RUNTIME/docker.sock" ] && break
  sleep 1
done

# 5. where the ingress's socket goes
install -d -o "$WHO" -g "$WHO" -m 0755 "$HOME_DIR/ingress"

# 6. where the link relay's sockets go: the relay's, readable by the proving group
install -d -o 7301 -g "$WHO" -m 0750 /var/lib/proving-links
# ...and where the brokers write the relay's list, so the relay's container
# can be created before the brokers have ever started.
if id claude-brokers >/dev/null 2>&1 && [ -d /var/lib/claude-brokers ]; then
  install -d -o claude-brokers -g claude-brokers -m 0755 /var/lib/claude-brokers/proving-links
fi

echo
# Go template fields use the Go names (CPUCfsQuota), not the API's JSON keys
# (CpuCfsQuota, which runner.py reads).
info=$(DOCKER_HOST="unix://$RUNTIME/docker.sock" docker info --format \
  'rootless={{range .SecurityOptions}}{{if eq . "name=rootless"}}yes{{end}}{{end}} memory={{.MemoryLimit}} cpu={{.CPUCfsQuota}} pids={{.PidsLimit}} storage={{.Driver}}')
echo "proving daemon: $info"
case "$info" in
  "rootless=yes memory=true cpu=true pids=true "*) echo "proving daemon: ready" ;;
  *) echo "The proving daemon isn't rootless or can't enforce limits; proving up will refuse to run." >&2; exit 1 ;;
esac
iptables -S PROVING-OUT
