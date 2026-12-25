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

# Restore only our chains. Never flush a shared table, DOCKER-USER or UFW.
ipt() { iptables -w 10 "$@"; }
restore() { iptables-restore --wait 10 --noflush "$@"; }

hook() {
  if ! ipt -t "$1" -C "$2" -j "$3" 2>/dev/null; then
    echo "-I $2 1 -j $3"
  fi
}

start() {
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  # Work from a single snapshot. Only numeric addresses enter restore input.
  cp "$CONF" "$tmp/config"
  block=$(sed -n 's/^BLOCK=//p' "$tmp/config")
  cidr='^[0-9]+[.][0-9]+[.][0-9]+[.][0-9]+/[0-9]+$'
  awk -v cidr="$cidr" '
    /^BLOCK=/ { if (substr($0, 7) !~ cidr) exit 1; blocks++; next }
    /^[[:space:]]*(#|$)/ { next }
    NF != 2 || $1 !~ cidr || $2 !~ /^(watch|listed|none)$/ { exit 1 }
    { print $1, $2 }
    END { if (blocks != 1) exit 1 }
  ' "$tmp/config" > "$tmp/services"

  # Legacy iptables commits per table. Keep an inverse for the first commit.
  ipt -t nat -S > "$tmp/current"
  {
    echo '*nat'
    if grep -qx -- '-N EGRESS-NAT' "$tmp/current"; then
      echo '-F EGRESS-NAT'
      sed -n '/^-A EGRESS-NAT /p' "$tmp/current"
    fi
    if ! grep -qx -- '-A PREROUTING -j EGRESS-NAT' "$tmp/current"; then
      echo '-D PREROUTING -j EGRESS-NAT'
    fi
    if ! grep -qx -- '-N EGRESS-NAT' "$tmp/current"; then
      echo '-F EGRESS-NAT'
      echo '-X EGRESS-NAT'
    fi
    echo COMMIT
  } > "$tmp/undo"
  {
    echo '*nat'
    echo ':EGRESS-NAT - [0:0]'
    echo "-A EGRESS-NAT -d $PRIVATE -j RETURN"
    while read -r subnet mode; do
      [ "$mode" != none ] || continue
      echo "-A EGRESS-NAT -s $subnet -p tcp --dport 443 -j REDIRECT --to-ports $TLS_PORT"
      echo "-A EGRESS-NAT -s $subnet -p tcp --dport 80 -j REDIRECT --to-ports $HTTP_PORT"
    done < "$tmp/services"
    hook nat PREROUTING EGRESS-NAT
    echo COMMIT
  } > "$tmp/nat"
  {
    echo '*filter'
    echo ':EGRESS-FWD - [0:0]'
    echo ':EGRESS-IN - [0:0]'
    # Bootstrap Docker's user chain on cold boot, before containers start.
    if ! ipt -S DOCKER-USER >/dev/null 2>&1; then echo '-N DOCKER-USER'; fi
    echo '-A EGRESS-FWD -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN'
    echo "-A EGRESS-FWD -d $PRIVATE -j RETURN"
    while read -r subnet mode; do
      action=drop
      if [ "$mode" = watch ]; then action=watch; fi
      echo "-A EGRESS-FWD -s $subnet -m limit --limit 10/min -j LOG --log-prefix \"egress-$action \""
      if [ "$action" = drop ]; then echo "-A EGRESS-FWD -s $subnet -j DROP"; fi
    done < "$tmp/services"
    ports="-p tcp -m multiport --dports $HTTP_PORT,$TLS_PORT"
    echo "-A EGRESS-IN -s $block $ports -j ACCEPT"
    echo "-A EGRESS-IN $ports -j DROP"
    hook filter DOCKER-USER EGRESS-FWD
    hook filter FORWARD DOCKER-USER
    hook filter INPUT EGRESS-IN
    echo COMMIT
  } > "$tmp/filter"

  restore --test < "$tmp/nat"
  restore --test < "$tmp/filter"
  [ "$1" != check ] || return 0
  # systemd owns this volatile directory. A failed cold start must never
  # leave readiness files behind. A failed reload keeps the previous set.
  ready=${EGRESS_READY_DIR:-/run/egress-firewall}
  [ -d "$ready" ] || { echo "missing runtime directory: $ready" >&2; exit 1; }
  restore < "$tmp/nat"
  if ! restore < "$tmp/filter"; then
    restore < "$tmp/undo" || echo 'CRITICAL: egress NAT rollback failed' >&2
    exit 1
  fi

  # Compose requires the matching file to exist before starting a container.
  # Publish only after both commits. Existing bind mounts survive unlink.
  rm -f "$ready"/*.ready
  while read -r subnet mode; do
    : > "$ready/${subnet%/*}-${subnet#*/}.ready"
  done < "$tmp/services"
}

case "${1:-start}" in
  start|check) start "${1:-start}" ;;
  stop) rm -f "${EGRESS_READY_DIR:-/run/egress-firewall}"/*.ready; stop ;;
  *) echo "usage: $0 start|check|stop" >&2; exit 2 ;;
esac
