#!/bin/sh
# Use the test service's real bind options with an isolated temporary source.
# Never start or stop the host's Docker daemon or change host firewall rules.
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp -d)
project="egress-start-test-$$"
compose() { docker compose -p "$project" -f "$tmp/compose.yaml" "$@"; }
cleanup() {
  compose down >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT
# Only the gated service gets the bind. Avoid any real egress networks.
cat > "$tmp/compose.yaml" <<'EOF'
services:
  ordinary:
    image: curlimages/curl:8.11.1
    network_mode: none
    entrypoint: ["sleep", "infinity"]
  gated:
    image: curlimages/curl:8.11.1
    network_mode: none
    entrypoint: ["sleep", "infinity"]
EOF
sed -n '/^    volumes:/,$p' compose.yaml | sed '/^    networks:/,$d' |
  sed "s|source: .*|source: $tmp/marker|" >> "$tmp/compose.yaml"
compose up -d ordinary
if compose up -d gated >"$tmp/log" 2>&1; then
  echo "started without a readiness file" >&2
  exit 1
fi
grep -F "$tmp/marker" "$tmp/log"
test ! -e "$tmp/marker"
compose exec -T ordinary true
touch "$tmp/marker"
compose up -d gated
compose exec -T gated test -f /run/egress-firewall.ready
compose stop gated
rm "$tmp/marker"
if docker start "$(compose ps -aq gated)" >"$tmp/log" 2>&1; then
  echo "existing container restarted without readiness" >&2
  exit 1
fi
grep -F "$tmp/marker" "$tmp/log"
compose exec -T ordinary true
touch "$tmp/marker"
compose start gated
compose exec -T gated test -f /run/egress-firewall.ready
