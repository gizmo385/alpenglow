#!/bin/sh
# Installs or updates the egress firewall from this checkout: the script to
# /usr/local/sbin, the rules `egress apply` wrote to /etc/egress-firewall.conf,
# and the unit, then (re)starts it. Run with sudo, after `egress apply`.
#
# To turn it all off: sudo systemctl disable --now egress-firewall
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
CONF="$HERE/../state/firewall.conf"
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -r "$CONF" ] || { echo "no $CONF: run egress-gateway/egress apply first" >&2; exit 1; }

install -m 0755 -o root -g root "$HERE/egress-firewall.sh" /usr/local/sbin/egress-firewall
install -m 0644 -o root -g root "$CONF" /etc/egress-firewall.conf
install -m 0644 -o root -g root "$HERE/egress-firewall.service" /etc/systemd/system/egress-firewall.service
systemctl daemon-reload
systemctl enable egress-firewall >/dev/null
systemctl restart egress-firewall
echo "egress firewall loaded:"
grep -v '^#' /etc/egress-firewall.conf
