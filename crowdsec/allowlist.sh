#!/usr/bin/env bash
# Creates or refreshes the `home` allowlist in CrowdSec's Local API: the LAN,
# docker and tailnet ranges that must never be banned. The whitelist parsers
# (crowdsecurity/whitelists and parsers/tailnet-whitelist.yaml) already stop
# these ranges from raising alerts, but they don't apply to the community
# blocklist or to decisions added by hand. The allowlist covers those too.
#
# Allowlists live in CrowdSec's database (the `data` volume), so this only
# needs re-running if the volume is recreated or the ranges below change.
# Safe to run repeatedly: values already present are skipped with a warning.
set -euo pipefail

ranges=(
    # crowdsecurity/whitelists: loopback and RFC 1918 (LAN, docker networks).
    127.0.0.0/8
    ::1/128
    10.0.0.0/8
    172.16.0.0/12
    192.168.0.0/16
    # parsers/tailnet-whitelist.yaml: Tailscale.
    100.64.0.0/10
    fd7a:115c:a1e0::/48
)

cscli() { sudo docker exec crowdsec cscli "$@"; }

cscli allowlists inspect home >/dev/null 2>&1 \
    || cscli allowlists create home -d "LAN, docker and tailnet: never ban"
cscli allowlists add home "${ranges[@]}" -d "LAN/docker/tailnet"
cscli allowlists inspect home
