# Proving stacks

Quick, throwaway trials of a service: a compose file runs at
`https://<name>.proving.acbc.house` on the Tailnet, can reach the internet,
can't reach the home network, and is taken down after a week. The assistant
agent can start them itself ("build me a service that tracks the weather in
27 places", "spin up X so I can try it"), and so can you.

They don't run next to the real services. Proving stacks have a Docker
daemon of their own: a rootless one, run by an unprivileged `proving` user.
It's the same kind of daemon the agents' jobs run on (the `claude-jobs`
user), but a separate one: a stack runs software nobody has read, with the
whole internet open to it, and one that got out of its container must not
find the agents' sandboxes and their egress proxies there.

```
browser ──▶ main Caddy (TLS, :443 only) ──unix socket──▶ proving-ingress ──▶ stack's routed service
                                                          (proving labels)     └─ its own network: db, cache, ...
           main Docker daemon             │             proving daemon (rootless, user `proving`)
assistant ──▶ egress proxy ──▶ brokers ──▶ proving-api ──▶ the proving daemon's socket
```

## What a stack can and can't do

A stack can reach the internet (except outgoing mail ports), resolve names
through Pi-hole, talk to the other services in its own stack by name, and be
reached from the Tailnet at its hostname.

It can't reach the LAN, Tailnet devices or the server itself (so no internal
sites and no published ports like MQTT), your real services' containers, the
main Caddy, or another stack, and it can't be reached from the internet.

Why the separate daemon matters:

- **Escapes.** A stack that breaks out of its container lands as the
  `proving` user, not as root. On the main daemon it would be root.
- **The firewall covers everything.** All the proving daemon's traffic
  leaves the server from that one user, so one rule covers the containers,
  image builds, `ADD <url>` in a Dockerfile and image pulls alike.
- **Nothing of the real services is in reach.** The main Caddy and
  docker-proxy never see a stack's containers or labels, a build can't read
  the real services' images, and the brokers no longer need write access to
  the main daemon.
- **The disk is its own.** Images, volumes and containers live under
  `/var/lib/proving`, which can sit on its own filesystem with a size limit
  (Setup, step 2).

What a stack still could do:

- Anything on the internet from your IP.
- Fill `/var/lib/proving`, and with it the disk it's on, unless you give it
  a quota. Memory, CPU, processes, logs and image size are capped, but
  Docker can't cap what a volume or a container's own filesystem holds.
- In a browser, its pages are on the same site (`acbc.house`) as the real
  services. Two rules in the main Caddy cover most of that (below); a real
  service that changes something on a plain GET link is still exposed.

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
- **Images:** need a tag or digest. `build:` works with a context inside the
  stack's files (`context`, `dockerfile` and `args` only), and the
  Dockerfile can do what any Dockerfile does. A build gets 2 GB, 2 CPUs and
  15 minutes (5 without printing anything).
- **Image checks:** an image is looked at before anything runs from it, and
  the container is made from exactly the image that was looked at. One that
  carries `proving` or `caddy` labels is refused, because Docker copies an
  image's labels onto its containers and the proving ingress would read
  them as its config. So is one over 4 GB.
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
- **Names:** containers are named `proving-<stack>_<service>`, and no
  service name, `container_name` or `hostname` may start with `proving-`.
  The ingress finds a routed service by that name, so no other stack may
  answer to it.
- `${VAR}` is never expanded: values are used as written.

`up` refuses to run on a daemon that isn't rootless, or that can't enforce
the memory, CPU and process limits, so a wrong setting can't put a stack on
the main daemon or run it uncapped.

Each stack gets its own network (`proving-<name>`). The proving ingress is
attached to the network of every stack with a routed service and reaches
that service by its container name. It listens on a unix socket only, so a
stack has nothing of the ingress to connect to, and stacks can't see each
other's networks.

Volumes survive an `up` of a new version and go with `down`. So do the
images built for the stack, and the ones pulled for it that weren't there
before and that nothing else uses. Every ten minutes the broker takes down
expired stacks, removes anything labelled for a stack that no longer exists
(what a failed `up` left behind), and re-attaches the ingress where it's
missing. Different stacks can be changed at the same time; one stack
changes one step at a time.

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

`sudo proving/docker ...` is plain `docker` pointed at the proving daemon,
for looking around: `sudo proving/docker ps`, `sudo proving/docker stats`.
The main daemon's `docker ps` and the ops agent don't show proving stacks or
the proving ingress.

### On the dashboard

The dashboard's **Proving** page lists every stack (who started it, when it
expires, each service's state), with its logs, and Restart, +7 days and Take
down. Admins can manage every stack there, the assistant's included. It
never talks to the proving daemon itself: the dispatcher passes the page
through to the brokers' `/proving` routes on their socket, with a key only
the dispatcher and the brokers can make, and the brokers do the work with
the same runner as above.

The files of every `up` are kept in the dispatcher's database (from the
broker, and from this command when it runs with the brokers' database
settings, as `proving/proving` does), so a stack's code outlives the stack:
its Files tab shows them, and for 30 days after it's taken down it stays
under Recently taken down, to download or run again (with empty volumes,
for whoever started it, within that agent's limit). The Activity tab is
who did what to it. +7 days can move an expiry up to 30 days from now; a
moved expiry is kept in the database, since a stack's network can't be
relabelled, and the reaper honours it. The ingress's compose file is
`ingress.compose.yaml`, not `compose.yaml`, so the dashboard doesn't list it
as a service, never offers to restart or update it, and a plain
`docker compose up` in this folder can't start it on the main daemon. Manage
it with `sudo proving/docker compose -f proving/ingress.compose.yaml ...`.

For something that needs your real services (joining `postgres`, mounting a
folder), use plain `docker compose` the way you would for any new service.
If you keep a trial, make it a real service with `create_service.sh`: change
the labels to `caddy` ones and pin its images. Its data doesn't come along.

## Setup

Once, in this order:

1. **Packages and DNS setting:**
   `sudo apt install docker-ce-rootless-extras uidmap systemd-container`
   (already there if the agents' job daemon is set up), and set
   `PROVING_DNS` in `claude-dispatcher/.brokers_env` to the server's LAN IP
   (for Pi-hole). The broker gives it to stacks as their DNS server, and the
   firewall then allows DNS to that address only.
2. **A size limit (optional, do it first):** everything the proving daemon
   stores goes under `/var/lib/proving`. To cap it, make that a filesystem of
   its own before the next step. On ZFS, a zvol formatted as ext4 is the
   safe choice, because Docker's layered storage works on ext4 in every
   setup (`zpool list` names your pool):

   ```sh
   sudo zfs create -V 50G <pool>/proving
   sudo mkfs.ext4 /dev/zvol/<pool>/proving
   sudo mkdir -p /var/lib/proving
   echo '/dev/zvol/<pool>/proving /var/lib/proving ext4 defaults,nofail,x-systemd.requires=zfs-volumes.target 0 2' | sudo tee -a /etc/fstab
   sudo systemctl daemon-reload && sudo mount /var/lib/proving
   ```

   To grow it later: `sudo zfs set volsize=100G <pool>/proving`, then
   `sudo resize2fs /dev/zvol/<pool>/proving`. A plain dataset
   (`sudo zfs create -o quota=50G -o mountpoint=/var/lib/proving <pool>/proving`)
   is simpler but untested here with rootless Docker. Either way, after
   setup `sudo proving/docker info` should name `overlay2` or `overlayfs`
   as the storage driver; `vfs` means the filesystem doesn't support
   Docker's layers and will use far more space. `setup-host.sh` gives the
   mounted folder to the `proving` user, and the proving daemon waits for
   the mount at boot.
3. **The proving user, firewall and daemon:** `sudo proving/setup-host.sh`.
   It creates the `proving` user (uid 7300), installs
   `firewall/proving-firewall.sh` as `proving-firewall.service`, lets that
   user's services set memory, CPU and process limits, and installs a
   rootless Docker for it that starts at boot. The proving daemon doesn't
   start unless the firewall rules went in. It ends by checking the daemon
   is rootless and enforces limits. If the rootless installer stops with an
   AppArmor or `newuidmap` instruction, follow it and rerun. Rerun the script
   after changing anything in `firewall/` or `PROVING_DNS`.
4. **Test the firewall** from a throwaway container on the proving daemon.
   The first should print 200 and the rest should fail:

   ```sh
   sudo proving/docker run --rm curlimages/curl:8.11.1 -sS -m 5 -o /dev/null -w '%{http_code}\n' https://example.com
   sudo proving/docker run --rm curlimages/curl:8.11.1 -sS -m 5 -k https://<server LAN IP>
   sudo proving/docker run --rm curlimages/curl:8.11.1 -sS -m 5 http://<router IP>
   sudo proving/docker run --rm curlimages/curl:8.11.1 -sS -m 5 http://<a Tailnet IP>
   ```

   `sudo journalctl -k -g proving-drop` shows what it refused.
5. **Ingress:** `sudo proving/docker compose -f proving/ingress.compose.yaml up -d --build`
   (on the proving daemon; it builds the same Caddy image as `caddy/`).
   `/var/lib/proving/ingress/http.sock` should appear.
6. **Main Caddy:** `sudo docker compose up -d` in `caddy/`, which mounts that
   folder and loads the proving rules. `dig test.proving.acbc.house` should
   return the same address as your other services (an existing
   `*.acbc.house` DNS wildcard covers it), and
   `https://test.proving.acbc.house` should say there's no proving stack at
   this address.
7. **Broker:** `sudo docker compose up -d --build` in `claude-dispatcher/`.
   It starts `proving-api`, the brokers' filtered way to the proving daemon,
   and the brokers and dispatcher read the assistant's new grant.
8. Try `example/`: `cd proving/example && sudo ../proving up`, open
   `https://example.proving.acbc.house`, then `sudo ../proving down example`.
9. **Test the browser rule:** this should print 403, and the service's usual
   answer without the `Origin` header:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'Origin: https://x.proving.acbc.house' https://<a real service>.acbc.house/
   ```

To turn it all off, see the top of `setup-host.sh`.

## What's been tested

This ran against a rootless Docker Engine 29.9.3 beside a normal one (not
this server), through the same runner the broker uses and a `proving-api`
proxy with the allow-list from `claude-dispatcher/compose.yaml` (nothing
refused):

- `up` with a built and a pulled service, `logs`, `restart`, a second `up`,
  and `down` leaving no container, network, volume or built image behind.
- `up` refusing the main (rootful) daemon, and refusing a rootless daemon
  that can't enforce limits.
- An image built with `LABEL proving=...` is refused and removed.
- `ingress.compose.yaml` on the rootless daemon (with the upstream
  caddy-docker-proxy 2.9 image): the socket appears, two stacks are routed
  and anything else gets 404, through a Caddy on the main daemon that mounts
  the socket's folder. Nothing the ingress asks of `ingress-docker` is
  refused.
- A stack's container can't resolve or reach another stack's, and can't
  connect to the ingress; it reaches its own stack by name.
- `proving-firewall.sh`: the rule on the `proving` user stops both a
  container's request and a Dockerfile's `ADD <url>` to a blocked address,
  while root on the host still gets through; `start` is safe to run twice.
- A build that never ends is stopped at its deadline with nothing left
  running, and the build CPU cap applies (both on a rootful daemon).
- The two Caddy rules, in Caddy 2.9: a proving `Origin` gets 403, a
  look-alike origin and no origin pass, and `Domain` is stripped from a
  stack's cookies.

Not tested, because it needs systemd and a real server: `setup-host.sh`
itself (the user, linger, the drop-ins, the rootless installer), the memory,
CPU and process limits on the rootless daemon (the test machine had no
cgroups for it, which is the case `up` refuses), the private-range rules
against a real LAN, the main Caddyfile as a whole, and the ingress built
from `../caddy`. Setup steps 3 to 9 check each of these.

Image builds use Docker's classic builder API, which Docker has marked as
deprecated. If a future Docker removes it, `build:` in a stack stops working
until the runner is moved to BuildKit; pulled images are unaffected.
