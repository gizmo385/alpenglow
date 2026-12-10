#!/bin/sh
# One-time host setup for the job daemon: the rootless Docker daemon, owned by
# the claude-jobs user, that every agent's jobs run on (README.md, "What
# contains a job"). Safe to rerun; it only does what's missing.
#
#   1. installs the packages a rootless Docker needs, if any are missing;
#   2. creates the claude-jobs user, which gets a range of sub-uids for its
#      containers;
#   3. lets that user's services run without a login (linger), so the daemon
#      starts at boot;
#   4. installs and starts a rootless Docker for that user;
#   5. checks the daemon answers and is rootless, and prints the JOBS_UID and
#      JOBS_GID lines for .env.
#
# For Debian/Ubuntu with Docker's apt repo. Run from anywhere:
#   sudo claude-dispatcher/setup-job-daemon.sh
#
# Undo: sudo loginctl disable-linger claude-jobs, sudo systemctl stop
# user@$(id -u claude-jobs), then sudo userdel -r claude-jobs (which deletes
# the daemon's images and the agents' session data kept in that user's home).
set -eu

WHO=claude-jobs

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo." >&2
  exit 1
fi

# 1. packages: newuidmap (uidmap), the rootless installer
# (docker-ce-rootless-extras) and machinectl (systemd-container)
missing=
command -v newuidmap >/dev/null 2>&1 || missing="$missing uidmap"
command -v dockerd-rootless-setuptool.sh >/dev/null 2>&1 || missing="$missing docker-ce-rootless-extras"
command -v machinectl >/dev/null 2>&1 || missing="$missing systemd-container"
if [ -n "$missing" ]; then
  echo "packages: installing$missing"
  # shellcheck disable=SC2086  # a list of package names
  apt-get install -y $missing
else
  echo "packages: already there"
fi

# 2. the user
if getent passwd "$WHO" >/dev/null; then
  echo "$WHO user: already there"
else
  useradd --create-home --shell /usr/sbin/nologin "$WHO"
  echo "$WHO user: created"
fi
# useradd assigns one range in each file. A second range would be a mistake,
# so a missing one is reported, not added.
for file in /etc/subuid /etc/subgid; do
  count=$(grep -c "^$WHO:" "$file" 2>/dev/null || true)
  if [ "$count" != 1 ]; then
    echo "$file has $count ranges for $WHO; it needs exactly one, like '$WHO:100000:65536'." >&2
    echo "Fix that file by hand (pick a range no other user has) and rerun." >&2
    exit 1
  fi
done

uid=$(id -u "$WHO")
gid=$(id -g "$WHO")
socket=/run/user/$uid/docker.sock

# 3. start at boot, without a login
loginctl enable-linger "$WHO"

# 4. the rootless daemon. The installer skips what's already installed.
machinectl shell "$WHO@" /bin/bash -c \
  'dockerd-rootless-setuptool.sh install && systemctl --user enable --now docker'

# 5. check it
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  [ -S "$socket" ] && break
  sleep 1
done
if [ ! -S "$socket" ]; then
  echo "$socket didn't appear. Look at the daemon's log:" >&2
  echo "  sudo machinectl shell $WHO@ /bin/bash -c 'journalctl --user -u docker -n 50'" >&2
  exit 1
fi
if ! DOCKER_HOST="unix://$socket" docker info --format '{{.SecurityOptions}}' | grep -q 'name=rootless'; then
  echo "The daemon at $socket isn't answering as a rootless one." >&2
  exit 1
fi

echo
echo "job daemon: running, rootless, at $socket"
echo "In claude-dispatcher/.env:"
echo "  JOBS_UID=$uid"
echo "  JOBS_GID=$gid"
