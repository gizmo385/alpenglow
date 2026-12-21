#!/bin/sh
# Sends opted-in services' internet traffic through the egress gateway
# (../README.md). Each service listed in egress.yaml has a subnet of its own,
# which is its default route, so everything it sends to the internet comes
# from that subnet. For those subnets, and nothing else:
#
#   nat PREROUTING  -> EGRESS-NAT   TCP 443 and 80 to a public address are
#                                   redirected to the gateway on this host
#                                   (modes watch and listed)
#   DOCKER-USER     -> EGRESS-FWD   anything else to a public address is
#                                   logged, and dropped (modes listed, none)
#                                   or let through (mode watch)
#   INPUT           -> EGRESS-IN    the gateway's ports take connections from
#                                   the egress block only
#
# A container's packets are routed through the host, not sent by a process
# on it, so unlike proving/firewall/proving-firewall.sh (which matches the
# rootless daemon's user in OUTPUT) these rules match on source subnets.
# Private destinations (other containers, Caddy, Postgres, Pi-hole, the LAN)
# are never touched: a service's traffic to them doesn't use the default
# route anyway, and the rules RETURN for them first.
#
#   egress-firewall start   add the rules from CONF (safe to run again)
#   egress-firewall stop    take every rule out: opted-in services go
#                           straight to the internet again
#
# CONF is written by `egress-gateway/egress apply` and installed by
# install.sh, which also copies this script to /usr/local/sbin.
set -eu

CONF=${EGRESS_FIREWALL_CONF:-/etc/egress-firewall.conf}
TLS_PORT=15443
HTTP_PORT=15080
PRIVATE=127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16

unhook() {
  table=$1 parent=$2 chain=$3
  while iptables -t "$table" -D "$parent" -j "$chain" 2>/dev/null; do :; done
  iptables -t "$table" -F "$chain" 2>/dev/null || true
  iptables -t "$table" -X "$chain" 2>/dev/null || true
}

stop() {
  unhook nat PREROUTING EGRESS-NAT
  unhook filter DOCKER-USER EGRESS-FWD
  unhook filter INPUT EGRESS-IN
}

start() {
  [ -r "$CONF" ] || { echo "egress-firewall: no $CONF; run egress apply, then install.sh" >&2; exit 1; }
  iptables -n -L DOCKER-USER >/dev/null 2>&1 || {
    echo "egress-firewall: no DOCKER-USER chain; is Docker running with its iptables backend?" >&2; exit 1; }
  block=$(sed -n 's/^BLOCK=//p' "$CONF")
  [ -n "$block" ] || { echo "egress-firewall: no BLOCK= in $CONF" >&2; exit 1; }
  stop

  iptables -t nat -N EGRESS-NAT
  iptables -t nat -A EGRESS-NAT -d "$PRIVATE" -j RETURN
  iptables -N EGRESS-FWD
  # Replies on connections that were let in or out already.
  iptables -A EGRESS-FWD -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  iptables -A EGRESS-FWD -d "$PRIVATE" -j RETURN

  grep -v '^[[:space:]]*\(#\|$\|BLOCK=\)' "$CONF" | while read -r subnet mode; do
    case "$mode" in
      watch|listed)
        iptables -t nat -A EGRESS-NAT -s "$subnet" -p tcp --dport 443 -j REDIRECT --to-ports "$TLS_PORT"
        iptables -t nat -A EGRESS-NAT -s "$subnet" -p tcp --dport 80 -j REDIRECT --to-ports "$HTTP_PORT"
        ;;
      none) ;;
      *) echo "egress-firewall: $subnet: unknown mode $mode" >&2; exit 1 ;;
    esac
    if [ "$mode" = watch ]; then
      iptables -A EGRESS-FWD -s "$subnet" -m limit --limit 10/min -j LOG --log-prefix "egress-watch "
    else
      iptables -A EGRESS-FWD -s "$subnet" -m limit --limit 10/min -j LOG --log-prefix "egress-drop "
      iptables -A EGRESS-FWD -s "$subnet" -j DROP
    fi
  done

  iptables -N EGRESS-IN
  iptables -A EGRESS-IN -s "$block" -p tcp -m multiport --dports "$HTTP_PORT,$TLS_PORT" -j ACCEPT
  iptables -A EGRESS-IN -p tcp -m multiport --dports "$HTTP_PORT,$TLS_PORT" -j DROP

  iptables -t nat -I PREROUTING -j EGRESS-NAT
  iptables -I DOCKER-USER -j EGRESS-FWD
  iptables -I INPUT -j EGRESS-IN
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
