#!/bin/sh
# Run as the checkout owner. Only account and directory setup need sudo.
set -eu
cd "$(dirname "$0")"
account=egress-gateway
owner=$(id -u)
group=$(id -g)
if [ "$owner" -eq 0 ]; then
  echo "Run as the checkout owner, without sudo." >&2
  exit 1
fi
for path in .env state state/policy state/history; do
  if [ -L "$path" ]; then
    echo "Refusing symbolic link: $path" >&2
    exit 1
  fi
done
if ! id "$account" >/dev/null 2>&1; then
  sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$account"
fi
uid=$(id -u "$account")
gid=$(id -g "$account")
if [ "$uid" -eq 0 ] || [ "$gid" -eq 0 ] || [ "$uid" -eq "$owner" ]; then
  echo "Expected a separate non-root service account" >&2
  exit 1
fi

mkdir -p state
# setgid keeps each newly renamed file readable by the other side.
sudo install -d -m 2750 -o "$owner" -g "$gid" state/policy
sudo install -d -m 2750 -o "$uid" -g "$group" state/history

umask 077
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
if [ -f .env ]; then
  awk '!/^[[:space:]]*(export[[:space:]]+)?EGRESS_(UID|GID)[[:space:]]*=/' .env > "$tmp"
fi
printf 'EGRESS_UID=%s\nEGRESS_GID=%s\n' "$uid" "$gid" >> "$tmp"
mv "$tmp" .env
echo "Gateway account $account ($uid:$gid) configured. Run ./egress apply, then docker compose up -d --build."
