# Egress gateway

Puts chosen services behind a transparent egress proxy: their internet
traffic goes only where `egress.yaml` says, without the service needing
any proxy settings. A service that isn't listed in `egress.yaml` is not
affected at all.

```
FreshRSS ──default route──▶ egress-freshrss bridge ──▶ host firewall
                                                        ├─ TCP 443/80 to a public address ─▶ REDIRECT ─▶ egress gateway ─▶ the site
                                                        └─ anything else to a public address ─▶ dropped (mode listed/none)
FreshRSS ──caddy, postgres networks──▶ unchanged
```

## How it works

1. **A subnet per service.** An opted-in service joins one extra network,
   `egress-<service>`, with a fixed subnet from the block in `egress.yaml`
   and the highest `gw_priority` (Docker Engine 28+). That network gives the
   container its default route. Its other networks still have direct routes
   to their own addresses, so Caddy, Postgres and the other containers are
   reached exactly as before. Everything bound for the internet takes the
   default route, so it leaves from a subnet that only this service uses.
2. **The host firewall** (`firewall/egress-firewall.sh`) matches those
   subnets and nothing else. TCP 443 and 80 to a public address are
   `REDIRECT`ed to the gateway on this host. Anything else to a public
   address (other ports, UDP, QUIC) is logged as `egress-drop` and dropped.
   In watch mode it's logged as `egress-watch` and let through. Private
   destinations are never touched.
3. **The gateway** (`gateway.js`) reads the site's name from the client's
   first bytes: the server name (SNI) in the TLS ClientHello, or the `Host`
   header for plain HTTP. It finds the service from the source address and
   checks the name against its mode. If the connection is allowed, the
   gateway connects to that name itself (refusing names that resolve to a
   private address) and copies bytes both ways. TLS stays end to end:
   nothing is decrypted, and the service sees the site's real certificate.
   The gateway's own connections start on the host, not from an egress
   subnet, so the rules don't apply to them.

Modes, per service:

| mode | web (TCP 443, 80) | anything else to the internet |
|---|---|---|
| `watch` | allowed; each site is recorded for `egress seen` | allowed, logged |
| `listed` | only `sites` (a site also allows its subdomains) | dropped, logged |
| `none` | dropped | dropped, logged |

Every decision is a JSON line in `docker logs egress-gateway`. Alloy collects
these logs into SigNoz.

## Using it

```sh
egress-gateway/egress add freshrss            # picks a subnet, prints the compose lines
# paste those lines into freshrss/compose.yaml, then:
egress-gateway/egress apply                   # checks, writes state/
sudo egress-gateway/firewall/install.sh       # loads the firewall rules
docker compose -f freshrss/compose.yaml up -d # joins the new network
```

New services start in `watch` mode. After a few days of normal use,
`egress-gateway/egress seen freshrss` shows recent successful web connections by site, and
`egress seen freshrss --add` puts them on its list. Then set `mode: listed`
and run `apply` and `install.sh` again.

The gateway retains the 10,000 most recently used service and hostname pairs
across all services. It saves changes every five seconds and on clean shutdown.
Eviction resets that pair's count. Review the proposed sites before switching
modes, especially for services that contact many different feeds.

`apply` writes `state/gateway.json`, which the gateway re-reads by itself,
so a change to a service's `sites` needs nothing more. A new service or a
changed mode also changes `state/firewall.conf`, and `apply` says when to
run `install.sh`.

CI runs `egress check`, which fails when an opted-in service's compose file
doesn't match `egress.yaml`: missing network, wrong subnet, `gw_priority`
not the highest, or IPv6 turned on.

To undo:

- **One service:** remove its network lines from its compose file and its
  entry from `egress.yaml`, then run `apply` and `install.sh`.
- **Everything:** run the following in order. Disable the Docker dependency
  before stopping the unit so Docker stays running. Stopping the unit alone
  leaves the rules installed. The last command restores direct internet access.

```sh
sudo systemctl disable egress-firewall
sudo systemctl stop egress-firewall
sudo /usr/local/sbin/egress-firewall stop
```

## Setup

Once, in this order:

1. **Check the block.** `172.31.0.0/16` must not overlap Docker's address
   pools (`default-address-pools` in `/etc/docker/daemon.json`), your LAN or
   your VPN. Change `block:` in `egress.yaml` if it does. `egress add` also
   skips any subnet a Docker network already uses.
2. **The gateway:** `egress-gateway/egress apply`, then
   `docker compose up -d --build` in `egress-gateway/`. It runs as uid/gid
   1000 and writes `state/seen.json`; set `EGRESS_UID`/`EGRESS_GID` in
   `egress-gateway/.env` if the checkout belongs to another user.
3. **The firewall:** `sudo egress-gateway/firewall/install.sh`. It installs
   `egress-firewall.service`, which runs before Docker on boot and on Docker
   restarts. **If the firewall fails to start, the whole Docker daemon cannot
   start**, including services outside the gateway. Fix the config and run
   `install.sh`, then start Docker. For emergency removal use the steps above.
4. **Try it with the test container** (next section) before opting in a
   real service.

Use Docker Engine 28 or later (for `gw_priority`) with Docker's iptables
backend, `iptables-restore`, and `flock`. Use the host's existing iptables
selection. No native nftables service or change to UFW is needed.

On a cold start the script creates DOCKER-USER if necessary. It preserves
other rules in that chain and in the shared INPUT, FORWARD and PREROUTING
chains. EGRESS-IN admits the egress block to TCP 15080 and 15443 and drops
other sources on those ports before UFW. Reserve those two ports for the
gateway. After any external firewall reset, reload with
`sudo systemctl reload egress-firewall` and verify the hooks.

Updates use `systemctl reload` on an active unit. Both tables are checked
first. Each table commits separately with `iptables-restore --noflush`.
If the filter commit fails, the script restores the previous egress NAT
rules and the installer restores the previous configuration. A hard
interruption between commits can leave mixed versions. Re-run the installer
after an interrupted update.

## Testing

Run `sudo unshare -n sh egress-gateway/firewall/test.sh` on Linux for
isolated checks of cold start, repeated updates, rollback and removal.
On a test host, verify `systemctl show docker -p Requires -p After` includes
`egress-firewall.service` in both lists. Repeat the traffic checks below
after a reboot, a Docker restart and a UFW reload. Confirm startup ordering
with `journalctl -b -u egress-firewall -u docker`.

`test/compose.yaml` is a curl container that's the only thing on
`egress-egress-test`, which is already listed in `egress.yaml` in watch
mode. It's also on a second network, standing in for `caddy`.

```sh
docker compose -f egress-gateway/test/compose.yaml up -d
docker exec egress-test ip route                    # default via 172.31.1.1, the egress network
docker exec egress-test curl -sS -o /dev/null -w '%{http_code}\n' https://example.com   # 200
docker logs egress-gateway | tail -1                # "verdict":"watch","host":"example.com"
```

Then put it in `listed` mode with `sites: [example.com]`, run `apply` and
`install.sh`, and check:

```sh
docker exec egress-test curl -sS -m 5 https://example.com -o /dev/null -w '%{http_code}\n'   # 200
docker exec egress-test curl -sS -m 5 https://github.com                  # fails: not listed
docker exec egress-test sh -c 'echo x | nc -u -w2 1.1.1.1 53'             # no answer: dropped
sudo journalctl -k -g egress-drop | tail -1                               # the UDP packet
```

`docker compose -f egress-gateway/test/compose.yaml down` removes it.

## Original traffic tests (before the firewall reload changes)

This was run against Docker Engine 29.9.3 with its iptables backend. A
network namespace on the host stood in for the internet: a TEST-NET address
running HTTPS with its own certificate, plain HTTP, a server on 8443 and a
UDP echo.

- `gw_priority: 10` made the egress network the test container's default
  route, with the other network still reached directly.
- **Watch mode:** HTTPS and HTTP went through the gateway and were recorded
  in `seen.json`. Port 8443 and UDP still got through.
- **Listed mode:**
  - A listed site and its subdomain went through, with curl checking the
    server's real certificate (`--cacert`), so TLS was end to end.
  - An unlisted site was closed over both HTTPS and HTTP, without its name
    ever being looked up.
  - Port 8443 and UDP were dropped and logged.
  - A container on the other network was still reachable.
- **None mode:** HTTPS was dropped too, and the other network was still
  reachable.
- **`stop`:** removed every rule, and direct access came back. Running
  `start` twice left one hook in each chain.
- **Gateway stopped in listed mode:** connections were refused (fail
  closed). After it was restarted, they worked again.
- **Gateway ports:** they refused connections from outside the block.

Not tested here: the systemd unit and `install.sh` (no systemd in the test
machine), and the real FreshRSS.

## Limits

- **DNS isn't filtered.** Docker's DNS server forwards lookups from the
  host, not from the service's subnet, so the rules don't see them. A
  service can still resolve any name, which leaves a small channel for
  leaking data. Filtering lookups is a later stage.
- **No hold-and-approve yet.** A site that's not listed is closed at once,
  and gets no Allow / Keep blocked prompt. Watch mode then `seen --add` is
  how a list gets built for now.
- **Only named web traffic.** TLS without SNI, and protocols other than
  HTTP on port 80 or 443, are refused in `listed` mode. Encrypted Client
  Hello hides the real name behind the provider's, which would then need
  listing.
- **Not for every container.** Services with `network_mode: host` (Caddy,
  Beszel, SigNoz's agent) can't use it. Proving stacks run on their own
  rootless daemon and need a different approach.
- **IPv4 only.** Egress networks must not enable IPv6, and `egress check`
  enforces that.
- **The gateway is a single point.** If it's down, opted-in services in
  `watch` or `listed` mode can't reach the web. Use the removal steps above for direct access.
