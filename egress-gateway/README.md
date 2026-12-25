# Egress gateway

Puts chosen services behind a transparent egress proxy: their internet
traffic goes only where `egress.yaml` says, without the service needing
any proxy settings. Keep the entire reserved IPv4 block exclusive to the gateway.
An unknown source inside that block is denied public access. Other Docker
networks keep their normal routes.

```
FreshRSS ──default route──▶ egress-freshrss bridge ──▶ host firewall
                                                        ├─ TCP 443/80 to a public address ─▶ REDIRECT ─▶ egress gateway ─▶ the site
                                                        └─ anything else to a public address ─▶ dropped (every mode)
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
2. **The host firewall** (`firewall/egress-firewall.sh`) matches the full
   reserved block. TCP 443 and 80 to a public address are
   `REDIRECT`ed to the gateway on this host. Anything else to a public
   address (other ports, UDP, QUIC) is logged as `egress-drop` and dropped.
   Private destinations remain direct. Watch learns named web traffic only.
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
| `watch` | allowed; each site is recorded for `egress seen` | dropped, logged |
| `listed` | only `sites` (a site also allows its subdomains) | dropped, logged |
| `none` | dropped | dropped, logged |

Every decision is a JSON line in `docker logs egress-gateway`. Alloy collects
these logs into SigNoz.

## Using it

```sh
egress-gateway/egress add freshrss            # picks a subnet, prints the compose lines
# paste those lines into freshrss/compose.yaml, then:
egress-gateway/egress apply                   # checks, writes state/
docker compose -f freshrss/compose.yaml up -d # joins the new network
```

New services start in `watch` mode. After a few days of normal use,
`egress-gateway/egress seen freshrss` shows recent successful web connections by site, and
`egress seen freshrss --add` puts them on its list. Then set `mode: listed`
and run `apply` again.

The gateway retains the 10,000 most recently used service and hostname pairs
across all services. It saves changes every five seconds and on clean shutdown.
Eviction resets that pair's count. Review the proposed sites before switching
modes, especially for services that contact many different feeds.

`apply` writes `state/policy/gateway.json`, which the gateway re-reads by itself,
so adding a service or changing a mode or site list requires no firewall
reload. The firewall only needs reinstalling on first setup, a block
change or a change to the firewall implementation. Existing connections
are unaffected by policy edits. Docker operations still need normal
Docker permissions.

CI runs `egress check`, which fails when an opted-in service's compose file
doesn't match `egress.yaml`: missing network, wrong subnet, `gw_priority`
not the highest, IPv6 turned on, or missing readiness mount.

## Startup and recovery

Docker requests the firewall at boot and waits for the attempt to finish
(45 second start timeout). The dependency is optional. If loading fails,
Docker starts and unrelated containers can run normally.

Each opted-in service mounts a file named for the shared block, for example
`/run/egress-firewall/block-172.31.0.0-16.ready`. The unit owns the runtime
directory. The firewall publishes files after both rule tables load.
The read-only bind uses `create_host_path: false` so a missing file prevents
both new and previously created containers from starting. Keep existing
volumes when adding the mount printed by `egress add`.

If the firewall fails, inspect the logs, correct the configuration, and
start the affected services explicitly. Docker may have skipped their
automatic restart. For example, from the checkout root:

```sh
sudo journalctl -b -u egress-firewall
egress-gateway/egress apply
sudo egress-gateway/firewall/install.sh
docker compose -f egress-gateway/test/compose.yaml up -d egress-test
```

The file controls startup only. Removing it does not stop running containers,
including those kept alive by Docker live restore. A failed reload retains
the previous markers and rules if rollback succeeds. An external firewall
flush requires reloading and checking the rules.

## Rollback

- **One service:** remove its readiness mount and egress network from Compose,
  recreate it with `docker compose up -d SERVICE` in its directory, then
  remove the entry from `egress.yaml` and run `apply`.
- **Everything:** the commands below leave Docker running. Stopping the
  unit removes readiness files. The last command removes filtering and gives
  running services direct access. To let opted-in containers start again
  without the firewall, remove their mounts and egress networks and recreate
  them as above. Never create readiness files by hand.

```sh
sudo systemctl disable egress-firewall
sudo systemctl stop egress-firewall
sudo /usr/local/sbin/egress-firewall stop
```

## Gateway account and storage

For a new install or an upgrade from the original shared state directory,
run these commands as the checkout owner. Remove any local Compose override
that mounts the old `state/` directory before proceeding.

```sh
cd egress-gateway
./setup-account.sh
./egress apply
sudo docker compose up -d --build --force-recreate
sudo docker compose exec -T egress-gateway id
cd ..
```

The script reuses the local `egress-gateway` account or creates a non-login
system account with sudo. It updates only the UID and GID settings in
`.env` and prepares two directories. The gateway requires these settings
and directories before it can start. On an existing installation with
unchanged firewall rules, no firewall reload or Docker restart is needed.

| Host path | Owner | Container access |
| --- | --- | --- |
| `state/policy/gateway.json` | Checkout owner | Read-only at `/policy/gateway.json` |
| `state/history/seen.json` | Gateway account | Read-write under `/history` |
| `state/firewall.conf` | Checkout owner | Outside both mounts |

The directories use mode 2750. New files inherit the directory group and
are published with mode 0640. This lets the gateway read policy and the
checkout owner's primary group read history. Only the owner of each
directory can replace its files. Mounting directories lets `egress apply`
replace the policy without restarting the gateway and lets the gateway
rename `seen.json.tmp` to `seen.json` after a complete write.

The old `state/seen.json` is ignored. No history is migrated or deleted.
Run a fresh watch-mode request, wait at least five seconds and run
`egress-gateway/egress seen` to check the new history.

## Upgrade from per-service rules

From the checkout root, change any existing opted-in mounts to the block
filename shown above. The test Compose file is already updated. Run once:

```sh
cd egress-gateway
./egress apply
sudo ./firewall/install.sh
sudo docker compose up -d --build
sudo docker compose -f test/compose.yaml up -d --force-recreate
./egress test --all --sudo-docker
```

Recreate any other opted-in containers with their new readiness mounts.
No Docker restart is needed. Watch no longer permits non-web internet
traffic. Check existing watch-mode services before upgrading.

The installer checks the staged block against the running Docker daemon's
automatic pools and every network before changing installed files. It stops
on inspection errors or overlap, except for a configured Compose bridge with
the expected name, Compose network label and subnet. Use `./egress check --docker`
to repeat this check with Docker access. Without socket access, use
`sudo python3 -I network_check.py state/firewall.conf state/policy/gateway.json`
after applying. These checks are snapshots. Docker does not reserve the
range, and the boot unit cannot query Docker before it starts. Do not
manually allocate other networks in this range.

## Setup

Once, in this order:

1. **Check the block.** `172.31.0.0/16` must not overlap Docker's address
   pools (`default-address-pools` in `/etc/docker/daemon.json`), your LAN or
   your VPN. Docker's built-in pools include this range. If it overlaps,
   change the block and test subnet in `egress.yaml` and update the subnet
   and readiness filename in `test/compose.yaml`. `egress add` also
   skips any subnet a Docker network already uses.
2. **The gateway** — follow [Gateway account and storage](#gateway-account-and-storage).
3. **The firewall:** `sudo egress-gateway/firewall/install.sh`. It installs
   `egress-firewall.service`, which runs before Docker on boot and on Docker
   restarts. Only containers with the readiness mount depend on success.
   When upgrading from the earlier required unit, add the mounts and
   recreate opted-in containers before restarting Docker. The installer
   replaces the old required dependency with an optional one.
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
Run `sh egress-gateway/test/startup.sh` with a local Linux Docker daemon
to exercise missing files, recovery and container restarts.
Verify `systemctl show docker -p Wants -p After -p Requires` includes
`egress-firewall.service` in Wants and After only. Repeat the traffic checks below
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

### Automated live checks

From `egress-gateway/`, use `./egress test --current` for the applied mode or
`./egress test --all` for watch, listed (example.com only), then none.
Append `--sudo-docker` if Docker commands require sudo. Run the CLI as the
checkout owner. The suite checks the disposable peer and subnet, curls
example.com and github.com over HTTP and HTTPS, matches gateway verdicts
(including the reason for a denial) and checks persisted watch counts.
Use the local Docker daemon with readable container logs.

The all-mode suite temporarily changes only the test entry in generated
policy. It holds the same lock as CLI and broker edits, leaves YAML and
firewall rules alone, and restores the original policy on success, failure,
Ctrl-C or SIGTERM. After power loss or SIGKILL, run `./egress apply`.
Watch observations are retained. The isolated firewall tests above cover
the block-wide forwarding drop independently. Remove the disposable service
with `docker compose -f test/compose.yaml down`.

## Dashboard and Assistant

Open **Services → a project → Egress** as an administrator. Pick a Compose
service if there are several. Try **egress-gateway → Egress → egress-test**
first. Add a site from the Watch history or enter a domain, choose Listed,
and refresh after an Assistant change. Mode and site edits apply to new
connections without restarting containers or reinstalling firewall rules.

**Enable Watch mode** and removal require confirmation. The dashboard checks
the reserved block, edits Compose and the gateway policy, then recreates the
selected running service without pulling or building. Use the host for shared
service names, custom networking, or infrastructure with disabled controls.
Check other network paths such as IPv6 before relying on filtering.
On failure it attempts to restore the files and recreate the previous service.
Check Compose status and run `./egress check --docker` on the host before retrying.
These operations leave local Git changes. Review and commit changes you want to keep.

After the static firewall and gateway setup above, rebuild from /services
(keep any existing Compose overrides):

```bash
sudo docker compose -f alpenglow_dashboard/compose.yaml up -d --build dashboard
sudo docker compose -f claude-dispatcher/compose.yaml up -d --build dispatcher brokers
```

Assistant uses the existing updates broker connection. Match `BROKERS_API_TOKEN`
in the dashboard's .env and dispatcher's .brokers_env. Its `services: ["*"]`
grant follows the managed inventory automatically. Listing names is free.
Reading policy or history and each individual mode or site change require
approval. The broker cannot enroll, detach or recreate containers through
these tools. No Unix listener is needed for Assistant.

## Optional dispatcher broker

For agents with an explicit list of service names, keep the socket setup below.

The trusted dispatcher brokers talk to a local Unix socket. No agent
gets this socket, Docker access, sudo or the checkout. The listener runs as
the checkout owner. It can only edit sites and modes of existing services
named on its command line. Changes update `egress.yaml` and the live policy
and leave a local Git diff for review. It refuses edits when the applied
policy and YAML differ. Review and commit wanted changes before pulling.

For a first test from `egress-gateway/`, prepare a private socket directory
and leave the listener running in a terminal. The dispatcher container
uses BROKERS_UID as both UID and GID. Use that numeric GID below.

```sh
sudo install -d -o "$(id -u)" -g "$(id -u claude-brokers)" -m 2750 state/control
./egress serve --service egress-test
```

Repeat `--service` for additional explicit names. The socket is mode 0660.
Only grant its group to trusted brokers. A process with socket access can
perform the operations in that scope directly. Human approval is enforced
by the dispatcher. Stop the listener to disable control without affecting
the gateway. For persistent use, run the same command in a user service
with uv on its PATH.

In a manual session agent's `agent.yaml`, merge the following grant under
`brokers`. This example grants access to just the test service.

```yaml
brokers:
  egress:
    services: [egress-test]
    allow: [list_services, get_policy, seen, add_site, remove_site, set_mode]
    approve: [get_policy, seen, add_site, remove_site, set_mode]
```

Rebuild the dispatcher and brokers from `claude-dispatcher/` with the optional
override. Keep both files in subsequent deployments or the mount goes away.

```sh
sudo docker compose -f compose.yaml -f compose.egress.yaml up -d --build dispatcher brokers
```

Refresh the agent configuration and its egress proxy as for any new
broker grant (see the dispatcher README). If using the dashboard editor,
rebuild the dashboard too. Enter exact service names under Egress gateway.
In a new session, ask for
`list_services`, then `get_policy` and `seen`. Approve adding example.com
and switching to listed. Run `./egress test --current --sudo-docker` on
the host. Reject a mode change and verify policy is unchanged. Finally
restore the initial mode and sites through approved calls. The broker
cannot change subnets, onboard services or run the test suite.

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
