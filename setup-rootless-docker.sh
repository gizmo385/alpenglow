#!/bin/sh
# Sets up a rootless Docker daemon owned by a user of its own: a second Docker,
# beside the main one, whose containers have no root on the host. Safe to
# rerun; it only does what's missing.
#
# Why a separate rootless daemon
# ------------------------------
# The main Docker daemon runs as root, and so does "root" inside its
# containers. Anything that can talk to that daemon, or break out of one of
# its containers, has root on the server and can reach every service's
# containers, volumes and secrets. That's fine for the services in this repo,
# which we chose and configured. It's the wrong place for code we didn't
# write or can't predict: an agent's job, or an image someone asked to try.
#
# A rootless daemon runs entirely as an ordinary user, and gives that kind of
# code a Docker of its own:
#
#   - No root on the host. Root in one of its containers is really that
#     unprivileged user (uid 0 maps to the user, the rest to its sub-uid
#     range), so a container escape or a careless bind mount lands in an
#     account that owns nothing but its own home.
#   - Nothing shared with the main daemon. It has its own containers, images,
#     volumes and networks. Its containers can't see or join the real
#     services' networks, and whoever holds its socket can't list, stop or
#     exec into them.
#   - A socket that's safe to hand out. Giving a program the main daemon's
#     socket gives it root. Giving it this one gives it only what this user
#     can do, which is why the dispatcher can hold the job daemon's socket.
#   - One identity to put rules on. Everything the daemon does (containers,
#     builds, image pulls) runs as this user, so a firewall rule or a resource
#     limit on the user covers all of it.
#   - Cheap to throw away. Deleting the user removes everything it ever ran.
#
# What it costs: containers can't bind ports below 1024, networking goes
# through a userspace layer and is slower, and CPU, memory and pid limits only
# work on cgroup v2 with those controllers delegated to the user. It's a
# second daemon to keep updated (the same apt packages) and its images are
# stored separately, so they're pulled twice.
#
# It's containment, not a guarantee: the containers still share the host's
# kernel, so a kernel bug can cross it. For more, add gVisor (runsc) on top.
#
# Usage
# -----
#   sudo ./setup-rootless-docker.sh USER [--uid N] [--home DIR]
#
#   --uid N     uid and gid for the user if it has to be created (default: the
#               next free ones)
#   --home DIR  its home if it has to be created (default: /home/USER). The
#               daemon keeps its images and volumes there.
#
#   1. installs the packages a rootless Docker needs, if any are missing;
#   2. creates USER, which gets a range of sub-uids for its containers;
#   3. lets that user's services run without a login (linger), so the daemon
#      starts at boot;
#   4. installs and starts a rootless Docker for that user;
#   5. checks the daemon answers and is rootless, and prints its socket, uid
#      and gid.
#
# For Debian/Ubuntu with Docker's apt repo. Callers that need more (a firewall,
# limits, a daemon.json) add it around this; see
# claude-dispatcher/setup-job-daemon.sh for the simplest one.
#
# Undo: sudo loginctl disable-linger USER, sudo systemctl stop
# user@$(id -u USER), then sudo userdel -r USER (which deletes everything the
# daemon stored in that user's home).
set -eu

usage() {
  echo "usage: sudo $0 USER [--uid N] [--home DIR]" >&2
  exit 2
}

who=
want_uid=
home=
while [ $# -gt 0 ]; do
  case "$1" in
    --uid) [ $# -ge 2 ] || usage; want_uid=$2; shift 2 ;;
    --home) [ $# -ge 2 ] || usage; home=$2; shift 2 ;;
    -*) usage ;;
    *) [ -z "$who" ] || usage; who=$1; shift ;;
  esac
done
[ -n "$who" ] || usage
case "$who" in
  *[!a-z0-9_-]* | -*) echo "'$who' isn't a plain user name." >&2; exit 2 ;;
esac
case "$want_uid" in
  *[!0-9]*) echo "--uid takes a number." >&2; exit 2 ;;
esac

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
if getent passwd "$who" >/dev/null; then
  echo "$who user: already there"
  if [ -n "$want_uid" ] && [ "$(id -u "$who")" != "$want_uid" ]; then
    echo "$who already exists with uid $(id -u "$who"), not $want_uid." >&2
    exit 1
  fi
else
  set -- --create-home --shell /usr/sbin/nologin
  [ -z "$home" ] || set -- "$@" --home-dir "$home"
  if [ -n "$want_uid" ]; then
    groupadd --gid "$want_uid" "$who"
    set -- "$@" --uid "$want_uid" --gid "$want_uid"
  fi
  useradd "$@" "$who"
  echo "$who user: created"
fi
# useradd assigns one range in each file. A second range would be a mistake,
# so a missing one is reported, not added.
for file in /etc/subuid /etc/subgid; do
  count=$(grep -c "^$who:" "$file" 2>/dev/null || true)
  if [ "$count" != 1 ]; then
    echo "$file has $count ranges for $who; it needs exactly one, like '$who:100000:65536'." >&2
    echo "Fix that file by hand (pick a range no other user has) and rerun." >&2
    exit 1
  fi
done

uid=$(id -u "$who")
gid=$(id -g "$who")
socket=/run/user/$uid/docker.sock

# 3. start at boot, without a login
loginctl enable-linger "$who"

# 4. the rootless daemon. The installer skips what's already installed.
machinectl shell "$who@" /bin/bash -c \
  'dockerd-rootless-setuptool.sh install && systemctl --user enable --now docker'

# 5. check it
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  [ -S "$socket" ] && break
  sleep 1
done
if [ ! -S "$socket" ]; then
  echo "$socket didn't appear. Look at the daemon's log:" >&2
  echo "  sudo machinectl shell $who@ /bin/bash -c 'journalctl --user -u docker -n 50'" >&2
  exit 1
fi
if ! DOCKER_HOST="unix://$socket" docker info --format '{{.SecurityOptions}}' | grep -q 'name=rootless'; then
  echo "The daemon at $socket isn't answering as a rootless one." >&2
  exit 1
fi

echo
echo "$who daemon: running, rootless"
echo "  socket: $socket"
echo "  uid:    $uid"
echo "  gid:    $gid"
