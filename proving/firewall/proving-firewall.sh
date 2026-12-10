#!/bin/sh
# Keeps proving stacks off the home network: they reach the internet, Pi-hole
# for DNS and the other services of their own stack, but not the LAN, the
# Tailnet, the server itself (so no internal sites through Caddy and no
# published ports) or another stack. Also no outgoing mail.
#
#   proving-firewall start   add the rules (safe to run again)
#   proving-firewall stop    take them out
#
# Installed to /usr/local/sbin by setup-network-and-firewall.sh and run by
# proving-firewall.service BEFORE Docker starts, so the rules are there when
# Docker brings the stacks' containers back up at boot. Edit the copy in the
# repo and rerun the setup script; the installed copy is root's.
#
# Traffic from a container to another host goes through Docker's DOCKER-USER
# chain; traffic to the server's own addresses goes through INPUT instead, so
# both are covered. DOCKER-USER is made here if Docker hasn't made it yet:
# Docker keeps a chain of that name and what's in it. Docker networks are
# IPv4 unless IPv6 is turned on for them, and the proving runner turns it
# off, so there's no IPv6 to filter.
#
# PROVING_DNS (from /etc/default/proving-firewall, which the setup script
# writes) is where stacks may send DNS: comma-separated addresses, normally
# the server's LAN IP for Pi-hole. Empty allows DNS to anywhere.
set -eu

# Every proving network: the shared one, each stack's and the build one.
NET=172.30.0.0/16
# The shared network, where the proving ingress (always $INGRESS, see
# ../compose.yaml) reaches routed services. Docker drops traffic between
# containers on it (the network is made with enable_icc=false), so stacks
# can't reach each other there; the ingress is the one exception.
SHARED_BRIDGE=br-proving
INGRESS=172.30.0.2
PRIVATE=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,169.254.0.0/16
DNS=$(echo "${PROVING_DNS:-}" | tr ',' ' ')

stop() {
  while iptables -D DOCKER-USER -s "$NET" -j PROVING 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -j PROVING-INPUT 2>/dev/null; do :; done
  for chain in PROVING PROVING-INPUT; do
    iptables -F "$chain" 2>/dev/null || true
    iptables -X "$chain" 2>/dev/null || true
  done
  # What the first version of this script put straight into INPUT.
  while iptables -D INPUT -s "$NET" -m conntrack --ctstate NEW -j DROP 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -p udp --dport 53 -j ACCEPT 2>/dev/null; do :; done
  while iptables -D INPUT -s "$NET" -p tcp --dport 53 -j ACCEPT 2>/dev/null; do :; done
}

start() {
  iptables -N DOCKER-USER 2>/dev/null || true
  stop
  iptables -N PROVING
  iptables -A PROVING -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  # The ingress to a routed service, and nothing else on the shared network.
  iptables -A PROVING -i "$SHARED_BRIDGE" -o "$SHARED_BRIDGE" -s "$INGRESS" -j ACCEPT
  # Inside the proving range Docker's own rules decide: a stack's network
  # talks to itself, and to no other network.
  iptables -A PROVING -d "$NET" -j RETURN
  if [ -n "$DNS" ]; then
    for ip in $DNS; do
      iptables -A PROVING -d "$ip" -p udp --dport 53 -j RETURN
      iptables -A PROVING -d "$ip" -p tcp --dport 53 -j RETURN
    done
  else
    iptables -A PROVING -p udp --dport 53 -j RETURN
    iptables -A PROVING -p tcp --dport 53 -j RETURN
  fi
  iptables -A PROVING -p tcp -m multiport --dports 25,465,587 -j DROP
  iptables -A PROVING -d "$PRIVATE" -m limit --limit 10/min -j LOG --log-prefix "proving-drop "
  iptables -A PROVING -d "$PRIVATE" -j DROP
  iptables -I DOCKER-USER -s "$NET" -j PROVING
  # INPUT: DNS to the server is fine, any other new connection to it isn't.
  iptables -N PROVING-INPUT
  if [ -n "$DNS" ]; then
    for ip in $DNS; do
      iptables -A PROVING-INPUT -d "$ip" -p udp --dport 53 -j ACCEPT
      iptables -A PROVING-INPUT -d "$ip" -p tcp --dport 53 -j ACCEPT
    done
  else
    iptables -A PROVING-INPUT -p udp --dport 53 -j ACCEPT
    iptables -A PROVING-INPUT -p tcp --dport 53 -j ACCEPT
  fi
  iptables -A PROVING-INPUT -m conntrack --ctstate NEW -j DROP
  iptables -I INPUT -s "$NET" -j PROVING-INPUT
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac
