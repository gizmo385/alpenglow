#!/bin/sh
# One-time host setup for the job daemon: the rootless Docker daemon, owned by
# the claude-jobs user, that every agent's jobs run on (README.md, "What
# contains a job"). Safe to rerun. The work is in ../setup-rootless-docker.sh;
# this names the user and prints the JOBS_UID and JOBS_GID lines for .env.
#
# Run from anywhere:
#   sudo claude-dispatcher/setup-job-daemon.sh
set -eu

WHO=claude-jobs
here=$(cd "$(dirname "$0")" && pwd)

"$here/../setup-rootless-docker.sh" "$WHO"

echo
echo "In claude-dispatcher/.env:"
echo "  JOBS_UID=$(id -u "$WHO")"
echo "  JOBS_GID=$(id -g "$WHO")"
