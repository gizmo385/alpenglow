#!/bin/sh
# Keeps proving stacks off the home network: they reach the internet, Pi-hole
# for DNS and each other, but not the LAN, the Tailnet, or the server itself
# (so no internal sites through Caddy and no published ports). Also no
# outgoing mail.
#
#   proving-firewall start   add the rules (safe to run again)
#   proving-firewall stop    take them out
#
# Installed to /usr/local/sbin by setup-network-and-firewall.sh and run by
# proving-firewall.service after Docker starts. Edit the copy in the repo and
# rerun the setup script; the installed copy is root's.
#
# Traffic from a container to another host goes through Docker's DOCKER-USER
# chain; traffic to the server's own addresses goes through INPUT instead, so
# both are covered. Docker networks are IPv4 unless IPv6 is turned on for
# them, and the proving runner never does, so there's no IPv6 to filter.
set -eu

# Every proving network: the shared one (172.30.0.0/24) and each stack's.
NET=172.30.0.0/16
PRIVATE=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16

stop() {
  while iptables -D DOCKER-USER -s "$NET" -j PROVING 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -m conntrack --ctstate NEW -j DROP 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -p udp --dport 53 -j ACCEPT 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -p tcp --dport 53 -j ACCEPT 2>/dev/null; do :; done
  iptables -F PROVING 2>/dev/null || true
  iptables -X PROVING 2>/dev/null || true
}

start() {
  if ! iptables -L DOCKER-USER -n >/dev/null 2>&1; then
    echo "proving-firewall: no DOCKER-USER chain; is Docker running (with its iptables backend)?" >&2
    exit 1
  fi
  stop
  iptables -N PROVING
  iptables -A PROVING -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  iptables -A PROVING -d "$NET" -j RETURN                       # its own stack, the proving ingress
  iptables -A PROVING -p udp --dport 53 -j RETURN               # DNS (Pi-hole)
  iptables -A PROVING -p tcp --dport 53 -j RETURN
  iptables -A PROVING -p tcp -m multiport --dports 25,465,587 -j DROP
  iptables -A PROVING -d "$PRIVATE" -m limit --limit 10/min -j LOG --log-prefix "proving-drop "
  iptables -A PROVING -d "$PRIVATE" -j DROP
  iptables -I DOCKER-USER -s "$NET" -j PROVING
  # INPUT: DNS to the server is fine, any other new connection to it isn't.
  iptables -I INPUT -s "$NET" -m conntrack --ctstate NEW -j DROP
  iptables -I INPUT -s "$NET" -p tcp --dport 53 -j ACCEPT
  iptables -I INPUT -s "$NET" -p udp --dport 53 -j ACCEPT
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
