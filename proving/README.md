# Proving stacks

Quick, throwaway trials of a service: a compose file runs at
`https://<name>.proving.acbc.house` on the Tailnet, can reach the internet,
can't reach the home network, and is taken down after a week. The assistant
agent can start them itself ("build me a service that tracks the weather in
27 places", "spin up X so I can try it"), and so can you.

```
browser ──▶ main Caddy (TLS, :443 only) ──▶ proving-ingress ──▶ stack's routed service
                            (proving-edge)   (proving labels)      └─ its own network: db, cache, ...
assistant ──▶ egress proxy ──▶ proving broker ──▶ docker-proxy (docker-broker) ──▶ main Docker daemon
```

## What a stack can and can't do

A stack can reach the internet (except outgoing mail ports), resolve names
through Pi-hole, talk to the other services in its own stack by name, and be
reached from the Tailnet at its hostname.

It can't reach the LAN, Tailnet devices or the server itself (so no internal
sites and no published ports like MQTT), your real services' containers, the
main Caddy, or another stack (not directly, and not through the proving
ingress), and it can't be reached from the internet.

What it still could do:

- Anything on the internet from your IP.
- Try to escape its container through a kernel bug. It runs on the main
  daemon, so an escape is root on the server.
- Fill the disk. Memory, CPU, processes, logs and image size are capped, but
  Docker can't cap what a volume or a container's own filesystem holds, and
  stacks share the disk with the real services. A failed build can also
  leave unnamed layers behind, which `docker image prune` clears.
- In a browser, its pages are on the same site (`acbc.house`) as the real
  services. Two rules in the main Caddy cover most of that (below); a real
  service that changes something on a plain GET link is still exposed.

Proving stacks are for things you'd try anyway, not for software you
actually distrust.

## The rules for a compose file

The compose file is never handed to Docker. It's read into a plan
(`claude-dispatcher/app/dispatcher/proving/spec.py`) and every container's
settings are built from that (`runner.py`), so nothing the rules don't know
about can get through.

- **Routing:** label the service people open:

  ```yaml
  labels:
    proving: "http://<name>.proving.acbc.house"
    proving.reverse_proxy: "{{upstreams 8080}}"
  ```

  A second site in the same stack can be `http://<word>-<name>.proving.acbc.house`,
  unless another stack already has that address. `caddy` labels are refused.
- **Volumes:** named volumes declared at the top level, with no settings.
  Bind mounts (`./data:/data`, `/var/run/docker.sock`), `driver_opts` and
  `external` are refused. To add a config file, bake it into an image with a
  `build`.
- **Images:** need a tag or digest, and come from an allowed registry:
  docker.io, ghcr.io, quay.io, lscr.io, gcr.io, registry.k8s.io,
  mcr.microsoft.com, public.ecr.aws, registry.gitlab.com or codeberg.org
  (`PROVING_REGISTRIES` in `claude-dispatcher/.brokers_env` replaces the
  list). Docker pulls images itself, from the server's own network, so a
  registry is never an IP address or a LAN name.
- **Image checks:** an image is looked at before anything runs from it, and
  the container is made from exactly the image that was looked at. One that
  carries labels the server reads as config (`caddy`, `proving`,
  `socket-proxy.`, `prometheus.io/`, `com.docker.compose.`) is refused,
  because Docker copies an image's labels onto its containers and the main
  Caddy would act on them. So is one over 4 GB.
- **Builds:** `build:` works with a context inside the stack's files
  (`context`, `dockerfile` and `args` only). The Dockerfile is read first
  (`dockerfile.py`):
  - `ADD` is refused. Docker itself fetches an `ADD <url>`, from the
    server's network and past the firewall. Use `COPY` for files and
    `RUN curl` for downloads.
  - Every image named by `FROM` and `COPY --from` must come from an allowed
    registry, written out (no `$VAR`). The runner pulls and checks each one,
    and the build never pulls for itself, so it can't use an image that's
    only on this server (a real service's).
  - `ONBUILD`, `FROM --platform` and `# escape=` are refused, and so is a
    base image with `ONBUILD` steps of its own.

  A build runs on the `proving-build` network, behind the firewall, with
  2 GB, 2 CPUs and 15 minutes (5 without printing anything). Its `RUN` steps
  are not as locked down as a stack's containers: Docker gives them its
  default capabilities and no process limit.
- **Refused:** `env_file` (put variables under `environment`), `privileged`,
  `cap_add`, `devices`, `network_mode`, `security_opt`, `volumes_from`,
  `extends`, top-level `include`, `secrets` and `configs`, and any other key
  not listed here.
- **Dropped with a note:** `ports`, `expose`, `restart`, `networks`,
  `deploy`, `healthcheck` and a few more. `container_name` and `hostname`
  become names the other services can reach it by.
- **Limits:** at most 8 services; each gets 512 MB and 1 CPU unless
  `mem_limit` and `cpus` ask for more (up to 2g and 2), no swap on top,
  512 processes, 30 MB of logs, Docker's default capabilities minus NET_RAW,
  MKNOD and AUDIT_WRITE, and no-new-privileges.
- **Names:** a stack's or service's name can't contain `docker-proxy` (the
  real docker-proxy finds itself by that piece of its container's name).
  Containers are named `proving-<stack>_<service>`.
- `${VAR}` is never expanded: values are used as written.

Each stack gets its own network (`proving-<name>`, a /24 from
172.30.0.0/16), and only its routed services also join the shared `proving`
network the ingress uses. Containers on that shared network can't talk to
each other: Docker drops traffic between them, and the firewall lets only
the ingress (always 172.30.0.2) through to them.

Volumes survive an `up` of a new version and go with `down`. So do the
images built for the stack, and the ones pulled for it that weren't on the
server before and that nothing else uses. Every ten minutes the broker takes
down expired stacks and removes anything labelled for a stack that no longer
exists (what a failed `up` left behind). Different stacks can be changed at
the same time; one stack changes one step at a time.

## In the browser

A stack's pages are served from `*.proving.acbc.house`, the same site as the
real services, so a browser would send a real service's cookies with
requests those pages make. Two rules in `caddy/conf/Caddyfile` deal with it:

- Any request to a real service with a proving address in its `Origin`
  header gets a 403. Browsers send `Origin` on every cross-origin POST, PUT,
  DELETE and WebSocket, so a stack's page can't submit anything to the
  dashboard or Home Assistant.
- `Set-Cookie` headers from a stack lose their `Domain`, so its cookies stay
  on its own hostname.

Not covered: a script in a stack's page can still set a cookie for all of
`acbc.house`, and GET requests carry no `Origin`.

## Using it

The assistant writes the files under `proving/stacks/<name>/` in its repo
copy (gitignored, so trials don't end up in pull requests) and calls `up`.
It can have three stacks at once, and only manages the ones it started.

You can run the same thing from the server, in a folder with a `compose.yaml`
(the stack is named after the folder):

```sh
sudo ~/alpenglow/proving/proving check     # what would run, or every reason it can't
sudo ~/alpenglow/proving/proving up        # --ttl-days 7, --name NAME
sudo ~/alpenglow/proving/proving ls
sudo ~/alpenglow/proving/proving logs NAME SERVICE
sudo ~/alpenglow/proving/proving down NAME
```

`example/` is a stack to copy. The command line can manage every stack,
including the assistant's.

For something that needs your real services (joining `postgres`, mounting a
folder), use plain `docker compose` the way you would for any new service.
If you keep a trial, make it a real service with `create_service.sh`: change
the labels to `caddy` ones and pin its images. Its data doesn't come along.

## Setup

Once, in this order:

1. **DNS setting:** set `PROVING_DNS` in `claude-dispatcher/.brokers_env` to
   the server's LAN IP (for Pi-hole). The broker gives it to stacks as their
   DNS server, and the firewall then allows DNS to that address only.
2. **Networks and firewall:** `sudo proving/setup-network-and-firewall.sh`.
   It creates three networks: `proving` (172.30.0.0/24, shared with the
   ingress), `proving-build` (172.30.255.0/24, for image builds) and
   `proving-edge` (only the main Caddy and the ingress). It installs
   `firewall/proving-firewall.sh` as `proving-firewall.service`, which adds
   the iptables rules before Docker starts, so they're in place when Docker
   brings stacks back up at boot. It refuses to set up if Docker uses its
   nftables firewall backend, which the rules wouldn't cover. Rerun it after
   changing anything in `firewall/` or `PROVING_DNS`. To turn the firewall
   off: `sudo systemctl disable --now proving-firewall`.

   If the unit ever fails, Docker still starts and stacks run without the
   firewall: `systemctl status proving-firewall` should say active.
3. **Test the firewall** from a throwaway container on the network. The
   first should print 200 and the rest should time out:

   ```sh
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 -o /dev/null -w '%{http_code}\n' https://example.com
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 -k https://<server LAN IP>
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 http://<router IP>
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 http://<a Tailnet IP>
   ```

   `sudo journalctl -k -g proving-drop` shows what it dropped.
4. **Main Caddy and ingress:** recreate the main Caddy so it joins
   `proving-edge` (`sudo docker compose up -d` in `caddy/`; its Caddyfile
   also gains the proving rules), then `sudo docker compose up -d --build`
   here. `dig test.proving.acbc.house` should return the same address as
   your other services (an existing `*.acbc.house` DNS wildcard covers it).
   `sudo docker logs docker-proxy 2>&1 | grep blocked` should show nothing
   from the ingress, which has the `docker-labels` profile: lists and
   events, no inspect.
5. **Broker:** `sudo docker compose up -d --build` in `claude-dispatcher/`
   (the brokers and dispatcher read the assistant's new grant on start).
6. Try `example/`: `cd proving/example && sudo ../proving up`, open
   `https://example.proving.acbc.house`, then `sudo ../proving down example`.
7. **Test the browser rule:** this should print 403, and 200 (or the
   service's usual answer) without the `Origin` header:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Origin: https://x.proving.acbc.house' https://<a real service>.acbc.house/
   ```

## What's been tested

This ran against Docker Engine 29.9.3 with its iptables backend (not this
server), through the same runner the broker uses:

- `up` with a built and a pulled service, the container settings above
  (`docker inspect`), `logs`, a second `up`, `restart`, and `down` leaving no
  container, network, volume (named or unnamed) or built image behind.
- The image checks: a Dockerfile with `LABEL caddy=...` builds, is refused
  and is removed. Without the checks, Docker did copy that label onto the
  container, did fetch an `ADD` URL from the host's own localhost, and did
  let `COPY --from` read an image that was only local.
- The build limits: the CPU cap applies, and a build that never ends is
  stopped at its deadline with no container left running.
- The networks from `setup-network-and-firewall.sh` with the firewall on:
  the ingress (caddy-docker-proxy 2.9 with this `ingress.Caddyfile`, behind
  wollomatic/socket-proxy with the `docker-labels` profile, nothing
  refused) routes two stacks and answers 404 for anything else. A stack's
  container can't reach another stack's routed service, the ingress, or
  another stack's network, and can reach its own stack by name.
- The firewall: `start` before Docker starts (Docker keeps the chain and
  the rules), `start` twice, and the DNS rule limited to `PROVING_DNS`.
- The two Caddy rules, in Caddy 2.9: a proving `Origin` gets 403, a
  look-alike origin and no origin pass, and `Domain` is stripped from a
  stack's cookies.

Not tested: the private-range rules against a real LAN (step 3 above covers
that), the systemd unit's ordering on a real boot, the main Caddyfile as a
whole (the rules were tested in a small one), and the ingress built from
`../caddy` rather than the upstream image.
