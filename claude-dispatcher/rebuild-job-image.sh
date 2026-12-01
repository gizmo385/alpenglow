#!/usr/bin/env bash
# Rebuild the job image (claude-job:local) on the rootless jobs daemon, then
# remove the egress proxies so the next job starts them from the new image.
# Run after changing anything in job/, e.g. egress-proxy.js or
# CLAUDE_CODE_VERSION. Refuses to touch the proxies while a job is running,
# since removing a proxy cuts off that job's network.
set -euo pipefail

cd "$(dirname "$0")"
JOBS_DOCKER="unix:///run/user/$(id -u claude-jobs)/docker.sock"
jobs_docker() { sudo -u claude-jobs env DOCKER_HOST="$JOBS_DOCKER" docker "$@"; }

tar -C job -c . | jobs_docker build -t claude-job:local -

running=$(jobs_docker ps -q --filter label=claude-dispatcher=job)
if [ -n "$running" ]; then
  echo "A job is running; not removing the egress proxies. Re-run once it finishes." >&2
  exit 1
fi

proxies=$(jobs_docker ps -aq --filter label=claude-dispatcher=egress)
if [ -n "$proxies" ]; then
  # shellcheck disable=SC2086 # one argument per container ID
  jobs_docker rm -f $proxies
fi
echo "Job image rebuilt. The next job starts fresh egress proxies."
