# Proving stacks

Quick, throwaway trials of a service: a compose file runs at
`https://<name>.proving.acbc.house` on the Tailnet, can reach the internet,
can't reach the home network, and is taken down after a week. The assistant
agent can start them itself ("build me a service that tracks the weather in
27 places", "spin up X so I can try it"), and so can you.

```
browser ──▶ main Caddy (TLS, :443 only) ──▶ proving-ingress ──▶ stack's routed service
                                             (proving labels)      └─ its own network: db, cache, ...
assistant ──▶ egress proxy ──▶ proving broker ──▶ docker-proxy (docker-broker) ──▶ main Docker daemon
```

## What a stack can and can't do

A stack can reach the internet (except outgoing mail ports), resolve names
through Pi-hole, talk to the other services in its own stack by name, and be
reached from the Tailnet at its hostname.

It can't reach the LAN, Tailnet devices or the server itself (so no internal
sites and no published ports like MQTT), your real services' containers, or
the main Caddy, and it can't be reached from the internet.

What it still could do: anything on the internet from your IP, and, since it
runs on the main daemon, try to escape its container through a kernel bug.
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

  A second site in the same stack can be `http://<word>-<name>.proving.acbc.house`.
  `caddy` labels are refused.
- **Volumes:** named volumes declared at the top level, with no settings.
  Bind mounts (`./data:/data`, `/var/run/docker.sock`), `driver_opts` and
  `external` are refused. To add a config file, bake it into an image with a
  `build`.
- **Images:** need a tag or digest. `build:` works with a context inside the
  stack's files (`context`, `dockerfile` and `args` only). Builds run on the
  proving network, so the firewall covers them.
- **Refused:** `env_file` (put variables under `environment`), `privileged`,
  `cap_add`, `devices`, `network_mode`, `security_opt`, `volumes_from`,
  `extends`, top-level `include`, `secrets` and `configs`, and any other key
  not listed here.
- **Dropped with a note:** `ports`, `expose`, `restart`, `networks`,
  `deploy`, `healthcheck` and a few more. `container_name` and `hostname`
  become names the other services can reach it by.
- **Limits:** at most 8 services; each gets 512 MB and 1 CPU unless
  `mem_limit` and `cpus` ask for more (up to 2g and 2), 512 processes, 30 MB
  of logs, Docker's default capabilities minus NET_RAW, MKNOD and
  AUDIT_WRITE, and no-new-privileges.
- `${VAR}` is never expanded: values are used as written.

Each stack gets its own network (`proving-<name>`, a /24 from
172.30.0.0/16), and only its routed services also join the shared `proving`
network the ingress uses. Volumes survive an `up` of a new version and go
with `down`.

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

1. **Network and firewall:** `sudo proving/setup-network-and-firewall.sh`.
   It creates the shared `proving` network (172.30.0.0/24) and installs
   `firewall/proving-firewall.sh` as `proving-firewall.service`, which adds
   the iptables rules after Docker starts. Rerun it after changing anything
   in `firewall/`. To turn the firewall off:
   `sudo systemctl disable --now proving-firewall`.
2. **Test the firewall** from a throwaway container on the network. The
   first should print 200 and the rest should time out:

   ```sh
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 -o /dev/null -w '%{http_code}\n' https://example.com
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 -k https://<server LAN IP>
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 http://<router IP>
   docker run --rm --network proving curlimages/curl:8.11.1 -sS -m 5 http://<a Tailnet IP>
   ```

   `sudo journalctl -k -g proving-drop` shows what it dropped.
3. **Ingress:** `sudo docker compose up -d --build` here, then reload the
   main Caddy (`caddy/reload.sh`), whose Caddyfile forwards
   `*.proving.acbc.house` to it. `dig test.proving.acbc.house` should
   return the same address as your other services (an existing
   `*.acbc.house` DNS wildcard covers it).
4. **Broker:** set `PROVING_DNS` in `claude-dispatcher/.brokers_env` to the
   server's LAN IP (for Pi-hole), then `sudo docker compose up -d --build` in
   `claude-dispatcher/` (the brokers and dispatcher read the assistant's new
   grant on start).
5. Try `example/`: `cd proving/example && sudo ../proving up`, open
   `https://example.proving.acbc.house`, then `sudo ../proving down example`.

## What's been tested

Before the first deploy, this ran against Docker Engine 29.9.3 (not this
server): `up` with a built and a pulled service, both networks on the routed
service, the container settings above, `logs`, a second `up`, `restart` and
`down` leaving nothing behind; the ingress (caddy-docker-proxy 2.9 with this
`ingress.Caddyfile`) routing `demo.proving.acbc.house` and answering 404 for
anything else; and the firewall's INPUT rules (the server blocked, DNS
allowed, other Docker networks untouched, `start` safe to rerun, `stop`
removing everything). Not tested: the DOCKER-USER rules against a real LAN,
and the ingress built from `../caddy` rather than the upstream image. The
setup steps' firewall test covers the first.

The firewall assumes Docker's default iptables backend, not its newer
nftables one.
