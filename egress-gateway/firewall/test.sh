#!/bin/sh
# Run with: unshare -Urn sh egress-gateway/firewall/test.sh
set -eu
if [ "$(readlink /proc/self/ns/net)" = "$(readlink /proc/1/ns/net)" ]; then
  echo "Run this test inside a disposable network namespace" >&2
  exit 1
fi
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export EGRESS_READY_DIR="$tmp"
marker="$tmp/172.31.1.0-24.ready"
export EGRESS_FIREWALL_CONF="$tmp/config"
rules() { iptables -t nat -S; iptables -S; }
apply() { sh egress-firewall.sh start; }
config() { printf 'BLOCK=172.31.0.0/16\n%s\n' "$1" > "$EGRESS_FIREWALL_CONF"; }

iptables -N ufw-test
iptables -A INPUT -j ufw-test
config '172.31.1.0/24 invalid'
if apply 2>/dev/null; then exit 1; fi
test ! -e "$marker"
config '172.31.1.0/24 listed'
sh egress-firewall.sh check
test ! -e "$marker"
apply
test -f "$marker"
before=$(rules)
apply
test "$before" = "$(rules)"
iptables -C INPUT -j ufw-test
iptables -C FORWARD -j DOCKER-USER
iptables -C DOCKER-USER -j EGRESS-FWD
iptables -C EGRESS-FWD -s 172.31.1.0/24 -j DROP
for invalid in '172.31.1.0/24 typo' '172.31.1.0/99 listed'; do
  config "$invalid"
  if apply 2>/dev/null; then exit 1; fi
  test "$before" = "$(rules)"
done

# Fail the real filter commit after both dry runs and the NAT commit.
export REAL_RESTORE=$(command -v iptables-restore)
cat > "$tmp/iptables-restore" <<'EOF'
#!/bin/sh
file="$EGRESS_FIREWALL_CONF.batch"
cat > "$file"
case "$*" in
  *--test*) ;;
  *) if grep -q '^\*filter' "$file"; then touch "$file.failed"; exit 1; fi ;;
esac
exec "$REAL_RESTORE" "$@" < "$file"
EOF
chmod +x "$tmp/iptables-restore"
config '172.31.2.0/24 none'
if PATH="$tmp:$PATH" sh egress-firewall.sh start; then exit 1; fi
test -e "$tmp/config.batch.failed"
test -f "$marker"
test ! -e "$tmp/172.31.2.0-24.ready"
test "$before" = "$(rules)"
apply
test ! -e "$marker"
test -f "$tmp/172.31.2.0-24.ready"
if rules | grep -q REDIRECT; then exit 1; fi
config '172.31.1.0/24 watch'
apply
rules | grep -q egress-watch
sh egress-firewall.sh stop
sh egress-firewall.sh stop
test ! -e "$marker"
if rules | grep -q EGRESS; then exit 1; fi
iptables -C INPUT -j ufw-test
