#!/usr/bin/env bash
# Rebuild the job image (claude-job:local) and the egress proxy image
# (claude-egress:local) on the rootless jobs daemon. Run after changing
# anything in job/ (e.g. CLAUDE_CODE_VERSION) or egress/.
#
# Nothing else to do afterwards: the next job runs from the new job image,
# and the dispatcher replaces each profile's proxy when it sees the proxy
# image changed, once no job of that profile is still using the old one.
set -euo pipefail

cd "$(dirname "$0")"
JOBS_DOCKER="unix:///run/user/$(id -u claude-jobs)/docker.sock"
jobs_docker() { sudo -u claude-jobs env DOCKER_HOST="$JOBS_DOCKER" docker "$@"; }

tar -C job -c . | jobs_docker build -t claude-job:local -
tar -C egress -c . | jobs_docker build -t claude-egress:local -
echo "Job and egress proxy images rebuilt."
