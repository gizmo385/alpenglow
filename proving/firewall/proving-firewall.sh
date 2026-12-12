#!/bin/sh
# Keeps the proving daemon off the home network. Proving stacks run on a
# rootless Docker daemon owned by the `proving` user, and everything that
# daemon sends (its containers' traffic, image builds, `ADD <url>`, image
# pulls) leaves the server from a process of that user. So one rule on that
# user covers all of it: the internet is fine; the LAN, the Tailnet, the
# server's own addresses and localhost are not, and neither is outgoing mail.
#
#   proving-firewall start   add the rules (safe to run again)
#   proving-firewall stop    take them out
#
# Installed to /usr/local/sbin by setup-host.sh and run by
# proving-firewall.service before the proving user's services start; they
# don't start without it (the drop-in setup-host.sh installs). Edit the copy
# in the repo and rerun the setup script; the installed copy is root's.
#
# PROVING_DNS (from /etc/default/proving-firewall, which the setup script
# writes) is where stacks may send DNS: comma-separated addresses, normally
# the server's LAN IP for Pi-hole. The server's own resolver on localhost is
# always allowed (the daemon looks up registries through it). Empty allows
# DNS to anywhere.
set -eu

WHO=proving
PRIVATE=127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16
DNS=$(echo "${PROVING_DNS:-}" | tr ',' ' ')

have6() { command -v ip6tables >/dev/null 2>&1 && ip6tables -L OUTPUT -n >/dev/null 2>&1; }

stop() {
  uid=$(id -u "$WHO" 2>/dev/null) || uid=
  for ipt in iptables ip6tables; do
    [ "$ipt" = iptables ] || have6 || continue
    if [ -n "$uid" ]; then
      while "$ipt" -D OUTPUT -m owner --uid-owner "$uid" -j PROVING-OUT 2>/dev/null; do :; done
    fi
    "$ipt" -F PROVING-OUT 2>/dev/null || true
    "$ipt" -X PROVING-OUT 2>/dev/null || true
  done
}

start() {
  uid=$(id -u "$WHO") || { echo "proving-firewall: no $WHO user; run proving/setup-host.sh" >&2; exit 1; }
  stop
  iptables -N PROVING-OUT
  # DNS is matched on the address the process asked for (--ctorigdst), not
  # the packet's destination: a Pi-hole container with a published port 53
  # has the query rewritten to its container address before this chain
  # sees it.
  for ip in 127.0.0.0/8 $DNS; do
    for proto in udp tcp; do
      iptables -A PROVING-OUT -p "$proto" -m conntrack --ctproto "$proto" \
        --ctorigdst "$ip" --ctorigdstport 53 -j RETURN
    done
  done
  if [ -z "$DNS" ]; then
    iptables -A PROVING-OUT -p udp --dport 53 -j RETURN
    iptables -A PROVING-OUT -p tcp --dport 53 -j RETURN
  fi
  iptables -A PROVING-OUT -p tcp -m multiport --dports 25,465,587 -j REJECT
  iptables -A PROVING-OUT -d "$PRIVATE" -m limit --limit 10/min -j LOG --log-prefix "proving-drop "
  iptables -A PROVING-OUT -d "$PRIVATE" -j REJECT
  iptables -I OUTPUT -m owner --uid-owner "$uid" -j PROVING-OUT
  # No IPv6 at all: the daemon's network has none, and this keeps it so.
  if have6; then
    ip6tables -N PROVING-OUT
    ip6tables -A PROVING-OUT -j REJECT
    ip6tables -I OUTPUT -m owner --uid-owner "$uid" -j PROVING-OUT
  fi
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
