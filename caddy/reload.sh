#!/usr/bin/env bash
set -euo pipefail

rc=0
for id in $(sudo docker ps -q --filter name=caddy); do
    name=$(sudo docker inspect -f '{{.Name}}' "$id" | sed 's|^/||')
    echo "Reloading $name ($id)..."
    if ! sudo docker exec -w /etc/caddy "$id" caddy reload; then
        echo "FAILED: $name" >&2
        rc=1
    fi
done
exit $rc
