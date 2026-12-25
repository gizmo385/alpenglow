#!/bin/sh
# Installs or updates the egress firewall from this checkout: the script to
# /usr/local/sbin, the rules `egress apply` wrote to /etc/egress-firewall.conf,
# and the unit, then reloads it. Run with sudo, after `egress apply`.
#
# See README.md for removal.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
CONF="$HERE/../state/firewall.conf"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -r "$CONF" ] || { echo "no $CONF: run egress-gateway/egress apply first" >&2; exit 1; }

exec 9>/run/egress-firewall.lock
flock 9
target=/etc/egress-firewall.conf
stage=$(mktemp /etc/egress-firewall.XXXXXX)
trap 'rm -f "$stage" "$stage.old"' EXIT
install -m 0644 -o root -g root "$CONF" "$stage"
# The daemon must be available for installation, never for a boot-time load.
python3 -I "$HERE/../network_check.py" "$stage" "$HERE/../state/policy/gateway.json"
EGRESS_FIREWALL_CONF="$stage" sh "$HERE/egress-firewall.sh" check

install -m 0755 -o root -g root "$HERE/egress-firewall.sh" /usr/local/sbin/egress-firewall
install -m 0644 -o root -g root "$HERE/egress-firewall.service" /etc/systemd/system/egress-firewall.service
systemctl daemon-reload
if [ -e "$target" ]; then cp -p "$target" "$stage.old"; fi
mv "$stage" "$target"
if ! systemctl reload-or-restart egress-firewall; then
  if [ -e "$stage.old" ]; then mv "$stage.old" "$target"; else rm -f "$target"; fi
  exit 1
fi
# Replace any docker.service.requires link left by the earlier unit.
systemctl reenable egress-firewall
echo "egress firewall loaded:"
grep -v '^#' "$target"
